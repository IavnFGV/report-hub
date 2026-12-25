"""Source code of the reported version for the code-reading triage agent.

Only the repository registered for the app is fetched (the envelope's source
is untrusted input), from the public GitHub tarball, into a cache shared with
the Codex container. Extraction uses tarfile's "data" filter (no links out,
no absolute paths, no devices) and a size limit.
"""

from __future__ import annotations

import os
import re
import shutil
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from . import apps

MAX_DOWNLOAD = 300 * 1024 * 1024
TIMEOUT = 120
CODELOAD = os.environ.get("REPORT_HUB_CODELOAD_URL", "https://codeload.github.com")


class SourceError(Exception):
    pass


def _safe(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value)[:120]


def resolve(app_id: str, source: dict | None) -> tuple[str, str] | None:
    """(repo, ref-or-commit) if the source points at the app's own repo."""
    if not source:
        return None
    config = apps.get(app_id)
    if not config.repo or source.get("repo") not in (config.repo, *config.former_repos):
        return None
    ref = source.get("commit") or source.get("ref")
    if not ref or not re.fullmatch(r"[A-Za-z0-9._/-]{1,200}", ref) or ".." in ref:
        return None
    return config.repo, ref


def fetch(cache_dir: Path, repo: str, ref: str) -> Path:
    """Path of the extracted tree (cached per repo@ref)."""
    target = cache_dir / f"{_safe(repo)}@{_safe(ref)}"
    if (target / ".complete").is_file():
        return target
    cache_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="src-", dir=cache_dir))
    try:
        archive = work / "src.tar.gz"
        _download(f"{CODELOAD}/{repo}/tar.gz/{ref}", archive)
        tree = work / "tree"
        tree.mkdir()
        with tarfile.open(archive) as tar:
            tar.extractall(tree, filter="data")
        archive.unlink()
        roots = list(tree.iterdir())
        root = roots[0] if len(roots) == 1 and roots[0].is_dir() else tree
        shutil.rmtree(target, ignore_errors=True)
        os.replace(root, target)
        (target / ".complete").write_text(f"{repo}@{ref}\n", encoding="utf-8")
        return target
    except (OSError, tarfile.TarError) as exc:
        raise SourceError(f"cannot fetch {repo}@{ref}: {exc}") from None
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _download(url: str, dest: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "report-hub"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as resp, open(dest, "wb") as out:
            total = 0
            while chunk := resp.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_DOWNLOAD:
                    raise SourceError("source archive is too large")
                out.write(chunk)
    except urllib.error.HTTPError as exc:
        raise SourceError(f"HTTP {exc.code} for {url}") from None
