"""Consistent SQLite snapshots into <data>/backups (gzip), newest KEEP kept.

The host task infra/scheduled-tasks/backup-to-drive-sync.sh copies them,
plus the stored report archives, into the Google Drive sync folder."""

from __future__ import annotations

import gzip
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings

KEEP = 14
PREFIX = "report-hub-"


def backup_dir(settings: Settings) -> Path:
    return settings.data_dir / "backups"


def snapshot(settings: Settings, keep: int = KEEP) -> Path:
    target_dir = backup_dir(settings)
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    raw = target_dir / f".{PREFIX}{stamp}.sqlite3.tmp"
    final = target_dir / f"{PREFIX}{stamp}.sqlite3.gz"
    source = sqlite3.connect(settings.db_path)
    dest = sqlite3.connect(raw)
    try:
        source.backup(dest)  # online, consistent even while the API writes
    finally:
        dest.close()
        source.close()
    partial = final.with_suffix(".gz.tmp")
    with raw.open("rb") as src, gzip.open(partial, "wb") as out:
        shutil.copyfileobj(src, out)
    raw.unlink()
    os.replace(partial, final)
    for old in sorted(target_dir.glob(f"{PREFIX}*.sqlite3.gz"))[:-keep]:
        old.unlink()
    return final
