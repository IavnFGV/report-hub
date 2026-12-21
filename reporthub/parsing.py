"""Deterministic parse step for a stored report (a worker job).

Idempotent: re-parsing a report replaces its findings; occurrences are unique
per (group, key), so the same job seen in several archives counts once.
New groups that need an LLM get a 'triage' job; a new occurrence in a fixed
group after the fix is a regression.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

from . import archive, bundle, rules
from .analysis import ArchiveScan, Problem, scan_dir
from .config import Settings
from .db import transaction, utc_now

NEEDS_TRIAGE = {rules.CODE_BUG, rules.UNKNOWN}


def extract_and_scan(settings: Settings, app_id: str, zip_path: Path,
                     work_name: str) -> tuple[ArchiveScan, list[Problem]]:
    work = settings.tmp_dir / f"parse-{work_name}"
    shutil.rmtree(work, ignore_errors=True)
    try:
        archive.extract(zip_path, work, settings.archive)
        return scan_dir(app_id, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def extract_and_analyze(settings: Settings, app_id: str, zip_path: Path, work_name: str) -> list[Problem]:
    return extract_and_scan(settings, app_id, zip_path, work_name)[1]


def process_report(settings: Settings, conn: sqlite3.Connection, report_id: str) -> list[Problem]:
    report = conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    if report is None:
        raise KeyError(report_id)
    zip_path = settings.reports_dir / report_id / "attachment.zip"
    try:
        scan, problems = (
            extract_and_scan(settings, report["app_id"], zip_path, report_id)
            if zip_path.is_file() else (ArchiveScan([]), [])
        )
        shots, warnings = bundle.screenshots(zip_path) if zip_path.is_file() else ([], [])
        scan.warnings[:0] = warnings
    except archive.ArchiveError as exc:
        with transaction(conn):
            conn.execute(
                "UPDATE reports SET status = 'parse_failed', parse_error = ? WHERE id = ?",
                (str(exc)[:500], report_id),
            )
        return []
    store(conn, report, scan, problems, shots)
    return problems


def _hash(value: str | None) -> str | None:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16] if value else None


def _event(conn: sqlite3.Connection, group_id: int, kind: str, detail: dict, now: str) -> None:
    conn.execute(
        "INSERT INTO group_events(group_id, kind, detail_json, created_utc) VALUES (?, ?, ?, ?)",
        (group_id, kind, json.dumps(detail, ensure_ascii=False), now),
    )


def store(conn: sqlite3.Connection, report: sqlite3.Row, scan: ArchiveScan, problems: list[Problem],
          screenshots: list[dict] | None = None) -> None:
    report_id, app_id, build = report["id"], report["app_id"], report["app_build"]
    now = utc_now()
    with transaction(conn):
        conn.execute(
            "UPDATE reports SET installation_hash = ?, source_json = ?, parse_warnings_json = ?,"
            " screenshots_json = ? WHERE id = ?",
            (_hash(scan.installation), json.dumps(report_source(report)),
             json.dumps(scan.warnings[:50], ensure_ascii=False) if scan.warnings else None,
             json.dumps(screenshots, ensure_ascii=False) if screenshots else None, report_id),
        )
        touched = {
            row["group_id"]
            for row in conn.execute("SELECT group_id FROM findings WHERE report_id = ?", (report_id,))
        }
        conn.execute("DELETE FROM findings WHERE report_id = ?", (report_id,))
        for p in problems:
            status = "new" if p.klass in NEEDS_TRIAGE else "known"
            created = conn.execute(
                "INSERT INTO problem_groups(app_id, fingerprint, class, rule, title, exc_type,"
                " signature_json, status, created_utc, updated_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(app_id, fingerprint) DO NOTHING",
                (app_id, p.fingerprint, p.klass, p.rule, p.title, p.exc_type,
                 json.dumps(p.signature), status, now, now),
            ).rowcount == 1
            group = conn.execute(
                "SELECT * FROM problem_groups WHERE app_id = ? AND fingerprint = ?",
                (app_id, p.fingerprint),
            ).fetchone()
            group_id = group["id"]
            touched.add(group_id)
            conn.execute(
                "INSERT INTO findings(report_id, group_id, occurrences, sample_json,"
                " first_seen_utc, last_seen_utc) VALUES (?, ?, ?, ?, ?, ?)",
                (report_id, group_id, p.count, json.dumps(p.to_dict(), ensure_ascii=False),
                 p.first_seen_utc, p.last_seen_utc),
            )
            fresh: list[tuple[str, int | None]] = []
            for key, when, occ_build in p.occurrence_keys:
                # The event's own build wins; old jobs without one get the report's.
                effective = occ_build if occ_build is not None else build
                inserted = conn.execute(
                    "INSERT INTO occurrences(group_id, key, report_id, when_utc, report_build, created_utc)"
                    " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(group_id, key) DO NOTHING",
                    (group_id, key, report_id, when, effective, now),
                ).rowcount == 1
                if inserted:
                    fresh.append((when or report["received_utc"], effective))
            if created:
                _event(conn, group_id, "new_group", {"report_id": report_id, "class": p.klass}, now)
                if p.klass in NEEDS_TRIAGE:
                    conn.execute(
                        "INSERT INTO jobs(kind, group_id, run_after_utc, created_utc, updated_utc)"
                        " VALUES ('triage', ?, ?, ?, ?)",
                        (group_id, now, now, now),
                    )
            elif group["status"] == "fixed" and _is_regression(group, fresh):
                conn.execute(
                    "UPDATE problem_groups SET status = 'regression', updated_utc = ? WHERE id = ?",
                    (now, group_id),
                )
                _event(conn, group_id, "regression",
                       {"report_id": report_id, "build": build, "new_occurrences": len(fresh)}, now)
                conn.execute(
                    "INSERT INTO jobs(kind, group_id, payload_json, run_after_utc, created_utc, updated_utc)"
                    " VALUES ('notify', ?, '{\"kind\": \"regression\"}', ?, ?, ?)",
                    (group_id, now, now, now),
                )
        for group_id in touched:
            _recount(conn, group_id, now)
        conn.execute(
            "UPDATE reports SET status = 'parsed', parse_error = NULL WHERE id = ?", (report_id,)
        )


def report_source(report: sqlite3.Row) -> dict | None:
    """Code of the report: the envelope's source, completed from the registry."""
    from . import apps

    envelope = json.loads(report["envelope_json"])
    source = dict(envelope.get("source") or {})
    config = apps.get(report["app_id"])
    source.setdefault("repo", config.repo)
    if not source.get("ref") and not source.get("commit"):
        source["ref"] = config.source_ref(envelope.get("version"), envelope.get("build"))
    source = {k: v for k, v in source.items() if v}
    return source if source.get("repo") and (source.get("ref") or source.get("commit")) else None


def _is_regression(group: sqlite3.Row, fresh: list[tuple[str, int | None]]) -> bool:
    """A new occurrence after the fix, from a build that should contain it."""
    fixed_utc = group["fixed_utc"] or ""
    fixed_build = group["fixed_in_build"]
    for when, occ_build in fresh:
        if fixed_build is not None and occ_build is not None and occ_build < fixed_build:
            continue
        if when > fixed_utc:
            return True
    return False


def _recount(conn: sqlite3.Connection, group_id: int, now: str) -> None:
    conn.execute(
        "UPDATE problem_groups SET"
        " occurrence_count = (SELECT COUNT(*) FROM occurrences WHERE group_id = :g),"
        " report_count = (SELECT COUNT(DISTINCT report_id) FROM findings WHERE group_id = :g),"
        " installation_count = (SELECT COUNT(DISTINCT r.installation_hash) FROM findings f"
        "   JOIN reports r ON r.id = f.report_id WHERE f.group_id = :g),"
        " first_seen_utc = (SELECT MIN(when_utc) FROM occurrences WHERE group_id = :g),"
        " last_seen_utc = (SELECT MAX(when_utc) FROM occurrences WHERE group_id = :g),"
        " updated_utc = :now WHERE id = :g",
        {"g": group_id, "now": now},
    )


# --- lifecycle actions (CLI now, Telegram/web later) ---------------------------

def latest_build(conn: sqlite3.Connection, app_id: str) -> int | None:
    return conn.execute("SELECT MAX(app_build) FROM reports WHERE app_id = ?", (app_id,)).fetchone()[0]


def mark_fixed(conn: sqlite3.Connection, group_id: int, build: int | None = None,
               already_released: bool = False) -> int | None:
    """Mark a group fixed. Default build: the next one after the latest seen
    (fix just merged), or the latest seen when the fix is already released."""
    group = conn.execute("SELECT * FROM problem_groups WHERE id = ?", (group_id,)).fetchone()
    if group is None:
        raise KeyError(group_id)
    if build is None:
        latest = latest_build(conn, group["app_id"])
        build = latest if already_released or latest is None else latest + 1
    now = utc_now()
    with transaction(conn):
        conn.execute(
            "UPDATE problem_groups SET status = 'fixed', fixed_in_build = ?, fixed_utc = ?,"
            " updated_utc = ? WHERE id = ?",
            (build, now, now, group_id),
        )
        _event(conn, group_id, "fixed", {"build": build}, now)
    return build


def set_status(conn: sqlite3.Connection, group_id: int, status: str) -> None:
    now = utc_now()
    with transaction(conn):
        conn.execute("UPDATE problem_groups SET status = ?, updated_utc = ? WHERE id = ?",
                     (status, now, group_id))
        _event(conn, group_id, status, {}, now)
