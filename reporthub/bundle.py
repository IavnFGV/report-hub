"""The `report-hub/` folder (docs/report-format.md): events model, the generic
adapter for every app, and a validator for app developers."""

from __future__ import annotations

import io
import json
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from . import tracebacks
from .analysis import ArchiveScan, Occurrence
from .anonymize import Anonymizer
from .apps import AppConfig

FOLDER = "report-hub"
ENVELOPE = f"{FOLDER}/envelope.json"
EVENTS = f"{FOLDER}/events.jsonl"
SCREENSHOTS = f"{FOLDER}/screenshots/"
MAX_SCREENSHOTS = 5
MAX_SCREENSHOT_BYTES = 5 * 1024 * 1024
MAX_EVENTS = 20_000
MAX_EVENTS_BYTES = 32 * 1024 * 1024

Scalar = str | int | float | bool | None


class EventError(BaseModel):
    model_config = ConfigDict(extra="ignore")
    type: str | None = Field(default=None, max_length=200)
    message: str | None = Field(default=None, max_length=10_000)
    traceback: str | None = Field(default=None, max_length=65_536)


class Event(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=1, max_length=200)
    time_utc: datetime
    status: Literal["failed", "succeeded"]
    operation: str | None = Field(default=None, max_length=64)
    build: int | None = Field(default=None, ge=0)
    error: EventError | None = None
    user_message: str | None = Field(default=None, max_length=5000)
    attributes: dict[str, Scalar] | None = None

    @field_validator("time_utc")
    @classmethod
    def _tz(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("time_utc must include a timezone")
        return value

    @field_validator("attributes")
    @classmethod
    def _small(cls, value: dict[str, Scalar] | None) -> dict[str, Scalar] | None:
        if value is not None and (len(value) > 20 or any(isinstance(v, str) and len(v) > 200 for v in value.values())):
            raise ValueError("attributes: at most 20 short scalar values")
        return value

    @model_validator(mode="after")
    def _failed_has_error(self) -> "Event":
        if self.status == "failed" and not (
            self.error and (self.error.type or self.error.message or self.error.traceback)
        ):
            raise ValueError("a failed event needs error.type, error.message or error.traceback")
        return self

    @property
    def time_iso(self) -> str:
        return self.time_utc.astimezone(timezone.utc).isoformat(timespec="seconds")


# Lines that tell how the app was run, not that it did a job: a start after a
# failure does not mean the failure is gone.
JOURNAL_LINES = frozenset({"start", "ready", "exit", "state", "place"})


def parse_events(text: str) -> tuple[list[Event], list[str]]:
    """Valid events and human-readable errors ("line N: ...")."""
    events: list[Event] = []
    errors: list[str] = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        if len(events) >= MAX_EVENTS:
            errors.append(f"line {number}: more than {MAX_EVENTS} events, rest ignored")
            break
        try:
            events.append(Event.model_validate(json.loads(line)))
        except (ValueError, ValidationError) as exc:
            errors.append(f"line {number}: {_short(exc)}")
    return events, errors


def _short(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(map(str, e['loc'])) or 'event'}: {e['msg']}" for e in exc.errors())[:300]
    return str(exc)[:300]


def has_bundle(root: Path) -> bool:
    return (root / EVENTS).is_file()


def scan(root: Path, app: AppConfig, anonymizer: Anonymizer) -> tuple[ArchiveScan, list[str]]:
    """Generic adapter: occurrences from report-hub/events.jsonl."""
    envelope = {}
    if (root / ENVELOPE).is_file():
        try:
            envelope = json.loads((root / ENVELOPE).read_text(encoding="utf-8", errors="replace"))
        except ValueError:
            envelope = {}
    with open(root / EVENTS, "rb") as fh:
        text = fh.read(MAX_EVENTS_BYTES).decode("utf-8", "replace")
    events, errors = parse_events(text)
    occurrences: list[Occurrence] = []
    successes: list[str] = []
    for event in events:
        if event.status == "succeeded":
            if event.operation not in JOURNAL_LINES:
                successes.append(event.time_iso)
            continue
        err = event.error or EventError()
        for value in (err.message, err.traceback, event.user_message):
            if value:
                anonymizer.learn(value)
        found = tracebacks.parse(err.traceback or "", app.own_markers)
        tb = found[-1] if found else None
        if tb is not None:
            message = tb.message
        elif err.type and err.message:
            message = f"{err.type}: {err.message}"
        else:
            message = err.message or err.type or ""
        occurrences.append(Occurrence(
            key=event.id, source=f"event:{event.operation or 'event'}", traceback=tb, message=message,
            extra=event.user_message or "", job_id=event.id, when_utc=event.time_iso, build=event.build,
        ))
    installation = envelope.get("installation_id") if isinstance(envelope, dict) else None
    return ArchiveScan(occurrences, str(installation) if installation else None, successes), errors


# --- screenshots ----------------------------------------------------------------

IMAGE_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


def image_type(head: bytes) -> str | None:
    """MIME type by content (names are untrusted); None = not an accepted image."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def screenshots(zip_path: Path) -> tuple[list[dict], list[str]]:
    """Usable screenshots of an inspected archive, in name order, and warnings.
    A bad picture is skipped: it must not cost us the report itself."""
    found: list[dict] = []
    warnings: list[str] = []
    with zipfile.ZipFile(zip_path) as zf:
        members = [i for i in zf.infolist()
                   if not i.is_dir() and i.filename.replace("\\", "/").startswith(SCREENSHOTS)]
        for info in sorted(members, key=lambda i: i.filename):
            if len(found) >= MAX_SCREENSHOTS:
                warnings.append(f"screenshots: more than {MAX_SCREENSHOTS}, rest ignored")
                break
            if info.file_size > MAX_SCREENSHOT_BYTES:
                warnings.append(f"{info.filename}: larger than {MAX_SCREENSHOT_BYTES} bytes, ignored")
                continue
            try:
                with zf.open(info) as src:
                    kind = image_type(src.read(12))
            except (zipfile.BadZipFile, zlib.error, NotImplementedError, OSError, EOFError) as exc:
                warnings.append(f"{info.filename}: unreadable ({type(exc).__name__}), ignored")
                continue
            if kind is None:
                warnings.append(f"{info.filename}: not a PNG, JPEG or WebP image, ignored")
                continue
            found.append({"name": info.filename, "type": kind, "size": info.file_size})
    return found, warnings


# --- building and validating bundles --------------------------------------------

_FIXED_DATE = (2000, 1, 1, 0, 0, 0)


def make_zip(envelope_json: str, events_jsonl: str, images: Sequence[bytes] = ()) -> bytes:
    """Deterministic zip (fixed timestamps) so identical uploads dedupe.
    Images must be of an accepted type (image_type)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in ((ENVELOPE, envelope_json), (EVENTS, events_jsonl)):
            zf.writestr(zipfile.ZipInfo(name, date_time=_FIXED_DATE), data)
        for number, image in enumerate(images, 1):
            name = f"{SCREENSHOTS}{number:02}.{IMAGE_EXTENSIONS[image_type(image[:12])]}"
            zf.writestr(zipfile.ZipInfo(name, date_time=_FIXED_DATE), image)
    return buf.getvalue()


def validate_zip(zip_path: Path) -> dict:
    """What an app developer needs to know about a bundle, without a hub."""
    from .envelope import EnvelopeError, parse_manifest

    report: dict = {"ok": True, "errors": [], "warnings": []}
    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
        if ENVELOPE not in names or EVENTS not in names:
            report["ok"] = False
            report["errors"].append(f"missing {ENVELOPE} and/or {EVENTS}")
            return report
        try:
            env = parse_manifest(zf.read(ENVELOPE))
            report["envelope"] = env.model_dump(mode="json", exclude={"description", "contact"})
        except EnvelopeError as exc:
            report["ok"] = False
            report["errors"].append(f"envelope: {exc}")
            env = None
        events, errors = parse_events(zf.read(EVENTS).decode("utf-8", "replace"))
    shots, bad_shots = screenshots(zip_path)
    report["screenshots"] = len(shots)
    errors += bad_shots
    report["errors"] += errors
    report["ok"] = report["ok"] and not errors
    failed = [e for e in events if e.status == "failed"]
    report["events"] = {"failed": len(failed), "succeeded": len(events) - len(failed)}
    report["failed_with_traceback"] = sum(1 for e in failed if e.error and e.error.traceback)
    ids = [e.id for e in events]
    if len(ids) != len(set(ids)):
        report["warnings"].append("duplicate event ids")
    if any(e.build is None for e in events):
        report["warnings"].append("some events have no build (fine for old jobs)")
    if env is not None:
        if not env.installation_id:
            report["warnings"].append("envelope has no installation_id")
        if not env.source:
            report["warnings"].append("envelope has no source (hub will use its tag template)")
    return report
