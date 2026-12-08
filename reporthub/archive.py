"""Safe inspection and extraction of zip attachments.

Nothing is written to disk until the whole central directory passes the
limits. Extraction also re-checks actual decompressed sizes, because header
sizes can lie.
"""

from __future__ import annotations

import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .config import ArchiveLimits

_CHUNK = 64 * 1024


class ArchiveError(ValueError):
    """The attachment is not an acceptable archive."""


@dataclass(frozen=True)
class ArchiveSummary:
    files: int
    total_uncompressed: int
    names: tuple[str, ...]


def _safe_name(raw: str, limits: ArchiveLimits) -> PurePosixPath:
    name = raw.replace("\\", "/")
    if "\x00" in name:
        raise ArchiveError(f"NUL in member name: {raw!r}")
    if len(name) > limits.max_path_length:
        raise ArchiveError(f"member path too long: {raw[:80]!r}...")
    path = PurePosixPath(name)
    if name.startswith("/") or (path.parts and ":" in path.parts[0]):
        raise ArchiveError(f"absolute member path: {raw!r}")
    if any(part == ".." for part in path.parts):
        raise ArchiveError(f"'..' in member path: {raw!r}")
    if len(path.parts) > limits.max_depth:
        raise ArchiveError(f"member path too deep: {raw!r}")
    return path


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    return stat.S_ISLNK(info.external_attr >> 16)


def inspect(zip_path: Path, limits: ArchiveLimits) -> ArchiveSummary:
    """Validate the archive's directory against the limits without extracting."""
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ArchiveError(f"not a valid zip archive: {exc}") from None
    with zf:
        infos = zf.infolist()
        if len(infos) > limits.max_files:
            raise ArchiveError(f"too many members: {len(infos)} > {limits.max_files}")
        total = 0
        names: list[str] = []
        seen: set[str] = set()
        for info in infos:
            path = _safe_name(info.filename, limits)
            if info.flag_bits & 0x1:
                raise ArchiveError(f"encrypted member: {info.filename!r}")
            if _is_symlink(info):
                raise ArchiveError(f"symlink member: {info.filename!r}")
            key = str(path).lower()
            if key in seen:
                raise ArchiveError(f"duplicate member: {info.filename!r}")
            seen.add(key)
            if info.is_dir():
                continue
            if info.file_size > limits.max_member_uncompressed:
                raise ArchiveError(f"member too large: {info.filename!r}")
            if info.file_size >= limits.ratio_min_size:
                ratio = info.file_size / max(info.compress_size, 1)
                if ratio > limits.max_ratio:
                    raise ArchiveError(f"suspicious compression ratio: {info.filename!r}")
            total += info.file_size
            if total > limits.max_total_uncompressed:
                raise ArchiveError("archive too large after extraction")
            names.append(str(path))
        return ArchiveSummary(files=len(names), total_uncompressed=total, names=tuple(names))


def read_member(zip_path: Path, name: str, max_bytes: int) -> bytes:
    """Read one member fully into memory, at most max_bytes."""
    with zipfile.ZipFile(zip_path) as zf:
        try:
            info = zf.getinfo(name)
        except KeyError:
            raise ArchiveError(f"member not found: {name!r}") from None
        if info.file_size > max_bytes:
            raise ArchiveError(f"member too large: {name!r}")
        with zf.open(info) as src:
            data = src.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ArchiveError(f"member too large: {name!r}")
        return data


def extract(zip_path: Path, dest: Path, limits: ArchiveLimits) -> ArchiveSummary:
    """Inspect, then extract regular files into dest (which must not exist)."""
    summary = inspect(zip_path, limits)
    dest.mkdir(parents=True, exist_ok=False)
    root = dest.resolve()
    written_total = 0
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = _safe_name(info.filename, limits)
            target = (root / Path(*rel.parts)).resolve()
            if root not in target.parents:
                raise ArchiveError(f"member escapes destination: {info.filename!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            with zf.open(info) as src, open(target, "xb") as out:
                while chunk := src.read(_CHUNK):
                    written += len(chunk)
                    written_total += len(chunk)
                    if written > info.file_size or written > limits.max_member_uncompressed:
                        raise ArchiveError(f"member larger than declared: {info.filename!r}")
                    if written_total > limits.max_total_uncompressed:
                        raise ArchiveError("archive too large after extraction")
                    out.write(chunk)
    return summary
