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

from . import db, parsing, triage
from .config import Settings, load_settings

log = logging.getLogger("reporthub.worker")

MAX_ATTEMPTS = 5
POLL_SECONDS = 2.0

Handler = Callable[[Settings, sqlite3.Connection, sqlite3.Row], None]


def _parse(settings: Settings, conn: sqlite3.Connection, job: sqlite3.Row) -> None:
    problems = parsing.process_report(settings, conn, job["report_id"])
    log.info("parsed report=%s groups=%d", job["report_id"], len(problems))


def _triage(settings: Settings, conn: sqlite3.Connection, job: sqlite3.Row) -> None:
    outcome = triage.run_triage(conn, job["group_id"])
    log.info("triaged group=%s source=%s model=%s", job["group_id"], outcome["source"], outcome["model"])


HANDLERS: dict[str, Handler] = {"parse": _parse, "triage": _triage}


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
        if not run_once(settings, conn):
            time.sleep(POLL_SECONDS)
    conn.close()
    log.info("worker stopped")
