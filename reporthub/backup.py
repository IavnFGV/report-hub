"""Consistent SQLite snapshots into <data>/backups (gzip), newest KEEP kept.

A snapshot is written only when the data changed since the last one: the
worker checks every hour, but activity is low, so most checks write nothing.
"Changed" ignores bookkeeping (the job queue, model stats, the Telegram
offset), which moves even when nothing new arrived.

The host task infra/scheduled-tasks/backup-to-drive-sync.sh copies them,
plus the stored report archives, into the Google Drive sync folder."""

from __future__ import annotations

import gzip
import hashlib
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings

KEEP = 14
PREFIX = "report-hub-"
HASH_FILE = ".content-sha256"
IGNORED_TABLES = {"jobs", "ai_model_stats"}
IGNORED_SETTINGS = {"telegram_offset"}


def backup_dir(settings: Settings) -> Path:
    return settings.data_dir / "backups"


def content_hash(conn: sqlite3.Connection) -> str:
    """SHA-256 of the meaningful data (all rows, bookkeeping excluded)."""
    digest = hashlib.sha256()
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    for table in tables:
        if table in IGNORED_TABLES:
            continue
        digest.update(f"\0{table}\0".encode())
        for row in conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid'):
            if table == "settings" and row[0] in IGNORED_SETTINGS:
                continue
            digest.update(repr(tuple(row)).encode("utf-8"))
    return digest.hexdigest()


def snapshot(settings: Settings, keep: int = KEEP, force: bool = False) -> Path | None:
    """Write a snapshot if the data changed (or force); None when skipped."""
    target_dir = backup_dir(settings)
    target_dir.mkdir(parents=True, exist_ok=True)
    hash_file = target_dir / HASH_FILE
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    raw = target_dir / f".{PREFIX}{stamp}.sqlite3.tmp"
    final = target_dir / f"{PREFIX}{stamp}.sqlite3.gz"
    source = sqlite3.connect(settings.db_path)
    dest = sqlite3.connect(raw)
    try:
        source.backup(dest)  # online, consistent even while the API writes
        current = content_hash(dest)  # of the copy itself: exactly what is saved
    finally:
        dest.close()
        source.close()
    if not force and hash_file.is_file() and hash_file.read_text().strip() == current:
        raw.unlink()
        return None
    partial = final.with_suffix(".gz.tmp")
    with raw.open("rb") as src, gzip.open(partial, "wb") as out:
        shutil.copyfileobj(src, out)
    raw.unlink()
    os.replace(partial, final)
    hash_file.write_text(current)
    for old in sorted(target_dir.glob(f"{PREFIX}*.sqlite3.gz"))[:-keep]:
        old.unlink()
    return final
