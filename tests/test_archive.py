from __future__ import annotations

import os
import stat
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from reporthub import archive
from reporthub.config import ArchiveLimits

from conftest import make_zip, vd_report_zip

LIMITS = ArchiveLimits()


def write(tmp_path: Path, data: bytes, name: str = "a.zip") -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def raw_zip(tmp_path: Path, entries: list[tuple[zipfile.ZipInfo | str, bytes]]) -> Path:
    path = tmp_path / "raw.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for info, data in entries:
            zf.writestr(info, data)
    return path


def test_inspect_accepts_vd_layout(tmp_path):
    summary = archive.inspect(write(tmp_path, vd_report_zip()), LIMITS)
    assert summary.files == 5
    assert "report.json" in summary.names


def test_not_a_zip(tmp_path):
    with pytest.raises(archive.ArchiveError, match="not a valid zip"):
        archive.inspect(write(tmp_path, b"hello"), LIMITS)


@pytest.mark.parametrize(
    "name",
    ["../evil.txt", "a/../../evil.txt", "/etc/passwd", "C:/Windows/evil.txt", "..\\evil.txt"],
)
def test_rejects_unsafe_paths(tmp_path, name):
    path = raw_zip(tmp_path, [(zipfile.ZipInfo(name), b"x")])
    with pytest.raises(archive.ArchiveError):
        archive.inspect(path, LIMITS)


def test_rejects_symlink(tmp_path):
    info = zipfile.ZipInfo("link")
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    path = raw_zip(tmp_path, [(info, b"/etc/passwd")])
    with pytest.raises(archive.ArchiveError, match="symlink"):
        archive.inspect(path, LIMITS)


def test_rejects_too_many_files(tmp_path):
    path = write(tmp_path, make_zip({f"f{i}.txt": "x" for i in range(11)}))
    with pytest.raises(archive.ArchiveError, match="too many"):
        archive.inspect(path, replace(LIMITS, max_files=10))


def test_rejects_total_size(tmp_path):
    path = write(tmp_path, make_zip({"a.txt": os.urandom(600), "b.txt": os.urandom(600)}))
    with pytest.raises(archive.ArchiveError, match="too large"):
        archive.inspect(path, replace(LIMITS, max_total_uncompressed=1000))


def test_rejects_zip_bomb_ratio(tmp_path):
    path = write(tmp_path, make_zip({"bomb.txt": b"\0" * (2 * 1024 * 1024)}))
    with pytest.raises(archive.ArchiveError, match="ratio"):
        archive.inspect(path, LIMITS)


def test_rejects_duplicate_members(tmp_path):
    path = raw_zip(tmp_path, [("a.txt", b"1"), ("A.TXT", b"2")])
    with pytest.raises(archive.ArchiveError, match="duplicate"):
        archive.inspect(path, LIMITS)


def test_extract(tmp_path):
    dest = tmp_path / "out"
    archive.extract(write(tmp_path, vd_report_zip()), dest, LIMITS)
    assert (dest / "jobs" / "0000aaaa" / "run.log").read_text().startswith("Traceback")


def test_extract_detects_lying_header(tmp_path):
    path = write(tmp_path, make_zip({"a.txt": b"A" * 5000}))
    # Patch the declared uncompressed size (central directory and local header).
    data = bytearray(path.read_bytes())
    with zipfile.ZipFile(path) as zf:
        info = zf.getinfo("a.txt")
    cd = data.rfind(b"PK\x01\x02")
    data[cd + 24 : cd + 28] = (100).to_bytes(4, "little")
    data[info.header_offset + 22 : info.header_offset + 26] = (100).to_bytes(4, "little")
    path.write_bytes(bytes(data))
    with pytest.raises((archive.ArchiveError, zipfile.BadZipFile)):
        archive.extract(path, tmp_path / "out", LIMITS)


def test_read_member_limit(tmp_path):
    path = write(tmp_path, vd_report_zip())
    assert archive.read_member(path, "logs/app.log", 100) == b"started\n"
    with pytest.raises(archive.ArchiveError):
        archive.read_member(path, "report.json", 10)
    with pytest.raises(archive.ArchiveError, match="not found"):
        archive.read_member(path, "missing.json", 10)
