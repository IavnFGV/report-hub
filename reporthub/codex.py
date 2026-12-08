"""Hub side of the Codex triager (infra/codex-triager).

Protocol over a shared folder (REPORT_HUB_CODEX_DIR):
  jobs/<id>.json      {"id", "prompt", "source", "model", "timeout"}   hub -> triager
  results/<id>.json   {"status": "ok", "output"} | {"status": "failed", "error", "kind"}
  status.json         {"state": ready|busy|auth_required|limited, "updated_utc"}
  sources/<repo@ref>/ source trees (fetched by the hub, read-only for Codex)
The triager container holds the Codex login and nothing else of the hub.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

STATUS_FRESH_SECONDS = 180
POLL_SECONDS = 2.0


class CodexUnavailable(Exception):
    pass


def shared_dir() -> Path | None:
    value = os.environ.get("REPORT_HUB_CODEX_DIR", "").strip()
    return Path(value) if value else None


def job_timeout() -> int:
    return int(os.environ.get("REPORT_HUB_CODEX_TIMEOUT", "900"))


def check_available(root: Path) -> None:
    try:
        status = json.loads((root / "status.json").read_text(encoding="utf-8"))
        updated = datetime.fromisoformat(status["updated_utc"])
    except (OSError, ValueError, KeyError):
        raise CodexUnavailable("codex triager is not running") from None
    age = (datetime.now(timezone.utc) - updated).total_seconds()
    if age > STATUS_FRESH_SECONDS:
        raise CodexUnavailable(f"codex triager is silent for {int(age)} s")
    if status.get("state") not in ("ready", "busy"):
        raise CodexUnavailable(f"codex triager state: {status.get('state')}")


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.partial")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def run(root: Path, prompt: str, source: Path | None, model: str | None,
        timeout: int | None = None, sleep=time.sleep) -> str:
    """Queue one job and wait for its answer text."""
    check_available(root)
    timeout = timeout or job_timeout()
    job_id = uuid.uuid4().hex
    rel = str(source.relative_to(root)) if source is not None else None
    job_path = root / "jobs" / f"{job_id}.json"
    result_path = root / "results" / f"{job_id}.json"
    _atomic_write(job_path, {"id": job_id, "prompt": prompt, "source": rel, "model": model, "timeout": timeout})
    deadline = time.monotonic() + timeout + 120  # queueing + startup
    try:
        while time.monotonic() < deadline:
            if result_path.is_file():
                result = json.loads(result_path.read_text(encoding="utf-8"))
                result_path.unlink(missing_ok=True)
                if result.get("status") == "ok":
                    return str(result.get("output") or "")
                raise CodexUnavailable(f"codex {result.get('kind', 'error')}: {str(result.get('error'))[:300]}")
            sleep(POLL_SECONDS)
        raise CodexUnavailable("codex timed out")
    finally:
        job_path.unlink(missing_ok=True)
