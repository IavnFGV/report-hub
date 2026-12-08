"""Runtime settings from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw else default


@dataclass(frozen=True)
class ArchiveLimits:
    """Limits for zip attachments; checked before anything is extracted."""

    max_files: int = 5000
    max_total_uncompressed: int = 300 * 1024 * 1024
    max_member_uncompressed: int = 100 * 1024 * 1024
    # Ratio is checked only for members big enough to matter (logs compress well).
    max_ratio: int = 200
    ratio_min_size: int = 1024 * 1024
    max_path_length: int = 400
    max_depth: int = 20


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    max_upload_bytes: int = 20 * 1024 * 1024
    archive: ArchiveLimits = field(default_factory=ArchiveLimits)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "report-hub.sqlite3"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"


def load_settings() -> Settings:
    defaults = ArchiveLimits()
    return Settings(
        data_dir=Path(os.environ.get("REPORT_HUB_DATA_DIR", "/data")),
        max_upload_bytes=_int_env("REPORT_HUB_MAX_UPLOAD_BYTES", 20 * 1024 * 1024),
        archive=ArchiveLimits(
            max_files=_int_env("REPORT_HUB_ARCHIVE_MAX_FILES", defaults.max_files),
            max_total_uncompressed=_int_env(
                "REPORT_HUB_ARCHIVE_MAX_TOTAL", defaults.max_total_uncompressed
            ),
        ),
    )
