"""Envelope v1: the common report header every client sends (or we derive)."""

from __future__ import annotations

import json
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from . import archive
from .config import ArchiveLimits


class EnvelopeError(ValueError):
    """The manifest is missing or invalid."""


class Kind(str, Enum):
    bug = "bug"
    feedback = "feedback"
    crash = "crash"


class Source(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    repo: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    ref: str | None = Field(default=None, max_length=200)
    commit: str | None = Field(default=None, pattern=r"^[0-9a-f]{7,40}$")


class Envelope(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    format: Literal[1]
    app: str = Field(min_length=1, max_length=63)
    version: str = Field(min_length=1, max_length=64)
    build: int | None = Field(default=None, ge=0)
    kind: Kind
    description: str = Field(default="", max_length=20_000)
    created_utc: datetime
    contact: str | None = Field(default=None, max_length=200)
    installation_id: str | None = Field(default=None, max_length=64)
    source: Source | None = None
    platform: dict[str, str] | None = None

    @field_validator("platform")
    @classmethod
    def _small_platform(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is not None and (len(value) > 10 or any(len(v) > 100 for v in value.values())):
            raise ValueError("platform must be a few short strings")
        return value

    @field_validator("created_utc")
    @classmethod
    def _require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("created_utc must include a timezone")
        return value


def parse_manifest(raw: str | bytes) -> Envelope:
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise EnvelopeError(f"manifest is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise EnvelopeError("manifest must be a JSON object")
    try:
        return Envelope.model_validate(data)
    except ValidationError as exc:
        raise EnvelopeError(_describe(exc)) from None


def _describe(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "manifest"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)


# --- Derivation from known archive formats (no manifest sent) -----------------

_REPORT_JSON_MAX = 2 * 1024 * 1024


def _derive_video_descriptor(zip_path: Path, limits: ArchiveLimits) -> Envelope:
    try:
        data = json.loads(archive.read_member(zip_path, "report.json", _REPORT_JSON_MAX))
    except archive.ArchiveError as exc:
        raise EnvelopeError(f"cannot derive envelope: {exc}") from None
    except ValueError:
        raise EnvelopeError("cannot derive envelope: report.json is not JSON") from None
    app = data.get("app") if isinstance(data, dict) else None
    if not isinstance(app, dict):
        raise EnvelopeError("cannot derive envelope: report.json has no 'app' object")
    candidate = {
        "format": 1,
        "app": "video-descriptor",
        "version": app.get("version"),
        "build": app.get("build"),
        "kind": "bug",
        "description": data.get("description") or "",
        "created_utc": data.get("created_utc"),
    }
    try:
        return Envelope.model_validate(candidate)
    except ValidationError as exc:
        raise EnvelopeError(f"cannot derive envelope: {_describe(exc)}") from None


DERIVERS: dict[str, Callable[[Path, ArchiveLimits], Envelope]] = {
    "video-descriptor": _derive_video_descriptor,
}


def derive(app_id: str, zip_path: Path, limits: ArchiveLimits) -> Envelope:
    # Any app: report-hub/envelope.json inside the archive (docs/report-format.md).
    try:
        raw = archive.read_member(zip_path, "report-hub/envelope.json", _REPORT_JSON_MAX)
    except archive.ArchiveError:
        raw = None
    if raw is not None:
        return parse_manifest(raw)
    deriver = DERIVERS.get(app_id)
    if deriver is None:
        raise EnvelopeError(f"manifest is required for app {app_id!r}")
    return deriver(zip_path, limits)
