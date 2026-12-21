"""Background worker: takes jobs from the SQLite queue.

Kinds without a handler stay pending (e.g. 'notify' until stage 4).
A failing job is retried with backoff, then marked failed.
"""

from __future__ import annotations

import logging
import signal
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

import json
import os

from . import actions, db, notify, parsing, triage
from .config import Settings, load_settings

log = logging.getLogger("reporthub.worker")

MAX_ATTEMPTS = 5
POLL_SECONDS = 2.0

Handler = Callable[[Settings, sqlite3.Connection, sqlite3.Row], None]


def _parse(settings: Settings, conn: sqlite3.Connection, job: sqlite3.Row) -> None:
    problems = parsing.process_report(settings, conn, job["report_id"])
    log.info("parsed report=%s groups=%d", job["report_id"], len(problems))
    if _has_message(conn, job["report_id"]):
        # The user's own words: an idea sent as a "bug" is no less valuable, so
        # every description is reviewed and goes to the author (problems or not).
        # Screenshots alone are a message too.
        now = db.utc_now()
        with db.transaction(conn):
            conn.execute(
                "INSERT INTO jobs(kind, report_id, run_after_utc, created_utc, updated_utc)"
                " VALUES ('notify_report', ?, ?, ?, ?)",
                (job["report_id"], now, now, now),
            )


def _has_message(conn: sqlite3.Connection, report_id: str) -> bool:
    row = conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    if row is None or row["status"] != "parsed":
        return False
    return notify.has_message(row)


def _notify_report(settings: Settings, conn: sqlite3.Connection, job: sqlite3.Row) -> None:
    sent = notify.send_report(conn, job["report_id"])  # reviews by the LLM first
    log.info("notify report=%s sent=%s", job["report_id"], sent)


def _notify_screenshot(settings: Settings, conn: sqlite3.Connection, job: sqlite3.Row) -> None:
    index = json.loads(job["payload_json"])["index"]
    sent = notify.send_screenshot(settings, conn, job["report_id"], index)
    log.info("notify screenshot report=%s index=%d sent=%s", job["report_id"], index, sent)


def _triage(settings: Settings, conn: sqlite3.Connection, job: sqlite3.Row) -> None:
    outcome = triage.run_triage(conn, job["group_id"])
    log.info("triaged group=%s source=%s model=%s", job["group_id"], outcome["source"], outcome["model"])
    enqueue(conn, "notify", group_id=job["group_id"], payload={"kind": "new"})


def _notify(settings: Settings, conn: sqlite3.Connection, job: sqlite3.Row) -> None:
    kind = json.loads(job["payload_json"] or "{}").get("kind", "new")
    sent = notify.send_group(conn, job["group_id"], kind)
    log.info("notify group=%s kind=%s sent=%s", job["group_id"], kind, sent)


def _github_sync(settings: Settings, conn: sqlite3.Connection, job: sqlite3.Row) -> None:
    for change in actions.sync_issues(conn):
        word = "исправлено — проверю на следующей сборке" if change["outcome"] == "fixed" else "не будет исправляться"
        notify.send_text(f"✅ Issue #{change['number']} закрыт: {word}.")
        log.info("issue #%s closed -> %s", change["number"], change["outcome"])


def _backup(settings: Settings, conn: sqlite3.Connection, job: sqlite3.Row) -> None:
    from . import backup

    written = backup.snapshot(settings)
    if written is not None:
        log.info("backup written: %s", written.name)


HANDLERS: dict[str, Handler] = {
    "parse": _parse, "triage": _triage, "notify": _notify, "notify_report": _notify_report,
    "notify_screenshot": _notify_screenshot, "github_sync": _github_sync,
    "backup": _backup,
}
SYNC_INTERVAL_SECONDS = 1800
BACKUP_INTERVAL_SECONDS = 3600  # a check: a snapshot only when data changed


def enqueue(conn: sqlite3.Connection, kind: str, *, group_id: int | None = None,
            payload: dict | None = None, delay: float = 0) -> None:
    now = db.utc_now()
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO jobs(kind, group_id, payload_json, run_after_utc, created_utc, updated_utc)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (kind, group_id, json.dumps(payload) if payload else None, _after(delay), now, now),
        )


def ensure_periodic(conn: sqlite3.Connection, kind: str, interval: float) -> None:
    """Keep exactly one future job of this kind queued."""
    pending = conn.execute(
        "SELECT 1 FROM jobs WHERE kind = ? AND status IN ('pending', 'running')", (kind,)
    ).fetchone()
    if pending is None:
        enqueue(conn, kind, delay=interval)


def _after(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def recover_running(conn: sqlite3.Connection) -> int:
    """Jobs left 'running' by a crashed worker go back to the queue."""
    with db.transaction(conn):
        return conn.execute(
            "UPDATE jobs SET status = 'pending', updated_utc = ? WHERE status = 'running'",
            (db.utc_now(),),
        ).rowcount


def claim(conn: sqlite3.Connection, kinds: list[str]) -> sqlite3.Row | None:
    now = db.utc_now()
    marks = ",".join("?" * len(kinds))
    with db.transaction(conn):
        return conn.execute(
            f"UPDATE jobs SET status = 'running', attempts = attempts + 1, updated_utc = ?"
            f" WHERE id = (SELECT id FROM jobs WHERE status = 'pending' AND run_after_utc <= ?"
            f" AND kind IN ({marks}) ORDER BY id LIMIT 1) RETURNING *",
            (now, now, *kinds),
        ).fetchone()


def run_once(settings: Settings, conn: sqlite3.Connection,
             handlers: dict[str, Handler] | None = None) -> bool:
    handlers = handlers or HANDLERS
    job = claim(conn, list(handlers))
    if job is None:
        return False
    try:
        handlers[job["kind"]](settings, conn, job)
    except Exception as exc:  # noqa: BLE001 - any failure is retried, never kills the worker
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        final = job["attempts"] >= MAX_ATTEMPTS
        log.exception("job %s (%s) failed, attempt %d", job["id"], job["kind"], job["attempts"])
        with db.transaction(conn):
            conn.execute(
                "UPDATE jobs SET status = ?, last_error = ?, run_after_utc = ?, updated_utc = ? WHERE id = ?",
                ("failed" if final else "pending", f"{type(exc).__name__}: {exc}"[:500],
                 _after(min(3600, 30 * 2 ** job["attempts"])), db.utc_now(), job["id"]),
            )
        return True
    with db.transaction(conn):
        conn.execute("UPDATE jobs SET status = 'done', last_error = NULL, updated_utc = ? WHERE id = ?",
                     (db.utc_now(), job["id"]))
    return True


def run_until_idle(settings: Settings, conn: sqlite3.Connection, limit: int = 1000) -> int:
    done = 0
    while done < limit and run_once(settings, conn):
        done += 1
    return done


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = load_settings()
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    recovered = recover_running(conn)
    log.info("worker started, recovered %d running job(s)", recovered)
    while not stopping:
        if os.environ.get("GITHUB_TOKEN"):
            ensure_periodic(conn, "github_sync", SYNC_INTERVAL_SECONDS)
        ensure_periodic(conn, "backup", BACKUP_INTERVAL_SECONDS)
        if not run_once(settings, conn):
            time.sleep(POLL_SECONDS)
    conn.close()
    log.info("worker stopped")
