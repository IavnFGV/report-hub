"""Deterministic parse step for a stored report (run by the worker later).

Idempotent: re-parsing a report replaces its findings and recomputes the
counters of every touched group from the findings table.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

from . import archive
from .analysis import Problem, analyze_dir
from .config import Settings
from .db import transaction, utc_now


def extract_and_analyze(settings: Settings, app_id: str, zip_path: Path, work_name: str) -> list[Problem]:
    work = settings.tmp_dir / f"parse-{work_name}"
    shutil.rmtree(work, ignore_errors=True)
    try:
        archive.extract(zip_path, work, settings.archive)
        return analyze_dir(app_id, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def process_report(settings: Settings, conn: sqlite3.Connection, report_id: str) -> list[Problem]:
    report = conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    if report is None:
        raise KeyError(report_id)
    zip_path = settings.reports_dir / report_id / "attachment.zip"
    try:
        problems = (
            extract_and_analyze(settings, report["app_id"], zip_path, report_id)
            if zip_path.is_file() else []
        )
    except archive.ArchiveError as exc:
        with transaction(conn):
            conn.execute(
                "UPDATE reports SET status = 'parse_failed', parse_error = ? WHERE id = ?",
                (str(exc)[:500], report_id),
            )
        return []
    store(conn, report_id, report["app_id"], problems)
    return problems


def store(conn: sqlite3.Connection, report_id: str, app_id: str, problems: list[Problem]) -> None:
    now = utc_now()
    with transaction(conn):
        touched = {
            row["group_id"]
            for row in conn.execute("SELECT group_id FROM findings WHERE report_id = ?", (report_id,))
        }
        conn.execute("DELETE FROM findings WHERE report_id = ?", (report_id,))
        for p in problems:
            conn.execute(
                "INSERT INTO problem_groups(app_id, fingerprint, class, rule, title, exc_type,"
                " signature_json, created_utc, updated_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(app_id, fingerprint) DO NOTHING",
                (app_id, p.fingerprint, p.klass, p.rule, p.title, p.exc_type,
                 json.dumps(p.signature), now, now),
            )
            group_id = conn.execute(
                "SELECT id FROM problem_groups WHERE app_id = ? AND fingerprint = ?",
                (app_id, p.fingerprint),
            ).fetchone()["id"]
            touched.add(group_id)
            conn.execute(
                "INSERT INTO findings(report_id, group_id, occurrences, sample_json,"
                " first_seen_utc, last_seen_utc) VALUES (?, ?, ?, ?, ?, ?)",
                (report_id, group_id, p.count, json.dumps(p.to_dict(), ensure_ascii=False),
                 p.first_seen_utc, p.last_seen_utc),
            )
        for group_id in touched:
            conn.execute(
                "UPDATE problem_groups SET"
                " occurrence_count = (SELECT COALESCE(SUM(occurrences), 0) FROM findings WHERE group_id = :g),"
                " report_count = (SELECT COUNT(*) FROM findings WHERE group_id = :g),"
                " first_seen_utc = (SELECT MIN(first_seen_utc) FROM findings WHERE group_id = :g),"
                " last_seen_utc = (SELECT MAX(last_seen_utc) FROM findings WHERE group_id = :g),"
                " updated_utc = :now WHERE id = :g",
                {"g": group_id, "now": now},
            )
        conn.execute(
            "UPDATE reports SET status = 'parsed', parse_error = NULL WHERE id = ?", (report_id,)
        )
