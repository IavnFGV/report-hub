"""Accepting a report: validate, deduplicate, store, enqueue. No HTTP here."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from . import archive, bundle, envelope
from .config import Settings
from .db import transaction, utc_now


class IntakeError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class Accepted:
    report_id: str
    duplicate: bool
    envelope: envelope.Envelope | None = None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def accept(
    settings: Settings,
    conn: sqlite3.Connection,
    app_id: str,
    manifest_raw: str | None,
    attachment: Path | None,
    events_raw: str | None = None,
    screenshots: Sequence[bytes] = (),
) -> Accepted:
    """Accept one report. `attachment` is a temp file under settings.tmp_dir;
    on success it is moved into storage, otherwise the caller deletes it.
    Server apps may send `events` (events.jsonl) and `screenshots` instead of an
    archive: the hub packs them with the manifest into a report-hub/ bundle itself."""
    if manifest_raw is None and attachment is None:
        raise IntakeError(400, "send a manifest, an attachment, or both")
    if events_raw is not None or screenshots:
        if attachment is not None:
            raise IntakeError(400, "send events and screenshots either inside the archive or as fields, not both")
        if manifest_raw is None:
            raise IntakeError(400, "events and screenshots need a manifest")
        try:
            envelope.parse_manifest(manifest_raw)
        except envelope.EnvelopeError as exc:
            raise IntakeError(422, str(exc)) from None
        events_raw = events_raw or ""
        _, errors = bundle.parse_events(events_raw)
        if errors:
            raise IntakeError(422, "invalid events: " + "; ".join(errors[:5]))
        if len(screenshots) > bundle.MAX_SCREENSHOTS:
            raise IntakeError(422, f"too many screenshots: at most {bundle.MAX_SCREENSHOTS}")
        for number, image in enumerate(screenshots, 1):
            if len(image) > bundle.MAX_SCREENSHOT_BYTES:
                raise IntakeError(422, f"screenshot {number} is larger than {bundle.MAX_SCREENSHOT_BYTES} bytes")
            if bundle.image_type(image[:12]) is None:
                raise IntakeError(422, f"screenshot {number} is not a PNG, JPEG or WebP image")
        fd, name = tempfile.mkstemp(prefix="events-", suffix=".zip", dir=settings.tmp_dir)
        with os.fdopen(fd, "wb") as out:
            out.write(bundle.make_zip(manifest_raw, events_raw, screenshots))
        attachment = Path(name)
        try:
            return accept(settings, conn, app_id, manifest_raw, attachment)
        finally:
            attachment.unlink(missing_ok=True)

    attachment_sha = None
    if attachment is not None:
        try:
            archive.inspect(attachment, settings.archive)
        except archive.ArchiveError as exc:
            raise IntakeError(422, f"attachment rejected: {exc}") from None
        attachment_sha = sha256_file(attachment)
        existing = conn.execute(
            "SELECT id FROM reports WHERE app_id = ? AND attachment_sha256 = ?",
            (app_id, attachment_sha),
        ).fetchone()
        if existing:
            return Accepted(report_id=existing["id"], duplicate=True)

    try:
        if manifest_raw is not None:
            env = envelope.parse_manifest(manifest_raw)
            source = "client"
        else:
            assert attachment is not None
            env = envelope.derive(app_id, attachment, settings.archive)
            source = "derived"
    except envelope.EnvelopeError as exc:
        raise IntakeError(422, str(exc)) from None
    if env.app != app_id:
        raise IntakeError(403, f"token is for app {app_id!r}, manifest says {env.app!r}")

    report_id = uuid.uuid4().hex
    report_dir = settings.reports_dir / report_id
    report_dir.mkdir(parents=True)
    try:
        attachment_size = None
        if attachment is not None:
            attachment_size = attachment.stat().st_size
            shutil.move(attachment, report_dir / "attachment.zip")
        now = utc_now()
        with transaction(conn):
            conn.execute(
                "INSERT INTO reports(id, app_id, received_utc, kind, app_version, app_build,"
                " envelope_source, envelope_json, attachment_sha256, attachment_size)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    report_id, app_id, now, env.kind.value, env.version, env.build,
                    source, env.model_dump_json(), attachment_sha, attachment_size,
                ),
            )
            conn.execute(
                "INSERT INTO jobs(kind, report_id, run_after_utc, created_utc, updated_utc)"
                " VALUES ('parse', ?, ?, ?, ?)",
                (report_id, now, now, now),
            )
    except sqlite3.IntegrityError:
        # Lost a race with an identical concurrent upload.
        shutil.rmtree(report_dir, ignore_errors=True)
        row = conn.execute(
            "SELECT id FROM reports WHERE app_id = ? AND attachment_sha256 = ?",
            (app_id, attachment_sha),
        ).fetchone()
        if row:
            return Accepted(report_id=row["id"], duplicate=True)
        raise
    except BaseException:
        shutil.rmtree(report_dir, ignore_errors=True)
        raise
    return Accepted(report_id=report_id, duplicate=False, envelope=env)
