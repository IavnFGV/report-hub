"""SQLite bootstrap and migrations. The database is the source of truth."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Generator

# Each entry is one migration; index + 1 == PRAGMA user_version after it runs.
MIGRATIONS: list[str] = [
    """
    CREATE TABLE apps (
        id TEXT PRIMARY KEY,
        created_utc TEXT NOT NULL
    );

    CREATE TABLE app_tokens (
        id INTEGER PRIMARY KEY,
        app_id TEXT NOT NULL REFERENCES apps(id),
        token_sha256 TEXT NOT NULL UNIQUE,
        label TEXT NOT NULL DEFAULT '',
        created_utc TEXT NOT NULL,
        revoked_utc TEXT
    );

    CREATE TABLE reports (
        id TEXT PRIMARY KEY,
        app_id TEXT NOT NULL REFERENCES apps(id),
        received_utc TEXT NOT NULL,
        kind TEXT NOT NULL,
        app_version TEXT NOT NULL,
        app_build INTEGER,
        envelope_source TEXT NOT NULL CHECK (envelope_source IN ('client', 'derived')),
        envelope_json TEXT NOT NULL,
        attachment_sha256 TEXT,
        attachment_size INTEGER,
        status TEXT NOT NULL DEFAULT 'received'
    );
    CREATE UNIQUE INDEX reports_app_attachment
        ON reports(app_id, attachment_sha256) WHERE attachment_sha256 IS NOT NULL;

    -- Work queue for the worker (stage 3). Intake enqueues 'parse'.
    CREATE TABLE jobs (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        report_id TEXT REFERENCES reports(id),
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'running', 'done', 'failed')),
        attempts INTEGER NOT NULL DEFAULT 0,
        run_after_utc TEXT NOT NULL,
        last_error TEXT,
        created_utc TEXT NOT NULL,
        updated_utc TEXT NOT NULL
    );
    CREATE INDEX jobs_pending ON jobs(status, run_after_utc);
    """,
    """
    ALTER TABLE reports ADD COLUMN parse_error TEXT;

    -- One row per (app, fingerprint): the unit of triage and of a GitHub issue.
    CREATE TABLE problem_groups (
        id INTEGER PRIMARY KEY,
        app_id TEXT NOT NULL REFERENCES apps(id),
        fingerprint TEXT NOT NULL,
        class TEXT NOT NULL,
        rule TEXT,
        title TEXT NOT NULL,
        exc_type TEXT,
        signature_json TEXT NOT NULL,
        occurrence_count INTEGER NOT NULL DEFAULT 0,
        report_count INTEGER NOT NULL DEFAULT 0,
        first_seen_utc TEXT,
        last_seen_utc TEXT,
        status TEXT NOT NULL DEFAULT 'new',
        created_utc TEXT NOT NULL,
        updated_utc TEXT NOT NULL,
        UNIQUE (app_id, fingerprint)
    );

    -- What one report contributed to one group (anonymized sample only).
    CREATE TABLE findings (
        id INTEGER PRIMARY KEY,
        report_id TEXT NOT NULL REFERENCES reports(id),
        group_id INTEGER NOT NULL REFERENCES problem_groups(id),
        occurrences INTEGER NOT NULL,
        sample_json TEXT NOT NULL,
        first_seen_utc TEXT,
        last_seen_utc TEXT,
        UNIQUE (report_id, group_id)
    );
    CREATE INDEX findings_group ON findings(group_id);
    """,
    """
    ALTER TABLE reports ADD COLUMN installation_hash TEXT;
    ALTER TABLE jobs ADD COLUMN group_id INTEGER REFERENCES problem_groups(id);
    ALTER TABLE jobs ADD COLUMN payload_json TEXT;

    ALTER TABLE problem_groups ADD COLUMN installation_count INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE problem_groups ADD COLUMN fixed_in_build INTEGER;
    ALTER TABLE problem_groups ADD COLUMN fixed_utc TEXT;
    ALTER TABLE problem_groups ADD COLUMN issue_number INTEGER;
    ALTER TABLE problem_groups ADD COLUMN duplicate_of INTEGER REFERENCES problem_groups(id);

    -- Unique occurrences: the same job seen again in a later archive counts once.
    CREATE TABLE occurrences (
        id INTEGER PRIMARY KEY,
        group_id INTEGER NOT NULL REFERENCES problem_groups(id),
        key TEXT NOT NULL,
        report_id TEXT NOT NULL REFERENCES reports(id),
        when_utc TEXT,
        report_build INTEGER,
        created_utc TEXT NOT NULL,
        UNIQUE (group_id, key)
    );

    -- Status changes worth telling the author about (Telegram reads them later).
    CREATE TABLE group_events (
        id INTEGER PRIMARY KEY,
        group_id INTEGER NOT NULL REFERENCES problem_groups(id),
        kind TEXT NOT NULL,
        detail_json TEXT NOT NULL DEFAULT '{}',
        created_utc TEXT NOT NULL
    );

    CREATE TABLE triage (
        id INTEGER PRIMARY KEY,
        group_id INTEGER NOT NULL REFERENCES problem_groups(id),
        source TEXT NOT NULL CHECK (source IN ('llm', 'fallback')),
        model TEXT,
        prompt_version TEXT NOT NULL,
        result_json TEXT NOT NULL,
        attempts_json TEXT NOT NULL DEFAULT '[]',
        created_utc TEXT NOT NULL
    );
    CREATE INDEX triage_group ON triage(group_id);

    CREATE TABLE ai_model_stats (
        model TEXT PRIMARY KEY,
        successes INTEGER NOT NULL DEFAULT 0,
        failures INTEGER NOT NULL DEFAULT 0,
        total_success_seconds REAL NOT NULL DEFAULT 0,
        last_success_utc TEXT,
        last_failure_utc TEXT,
        last_error TEXT
    );

    CREATE TABLE settings (
        key TEXT PRIMARY KEY,
        value_json TEXT NOT NULL,
        updated_utc TEXT NOT NULL
    );
    """,
    """
    -- Which code produced the report: {"repo", "ref", "commit"} (envelope or registry).
    ALTER TABLE reports ADD COLUMN source_json TEXT;
    ALTER TABLE reports ADD COLUMN parse_warnings_json TEXT;
    """,
    """
    ALTER TABLE problem_groups ADD COLUMN issue_repo TEXT;
    ALTER TABLE problem_groups ADD COLUMN issue_url TEXT;
    ALTER TABLE problem_groups ADD COLUMN tg_message_id INTEGER;
    """,
    """
    -- Messages without detected problems (questions, ideas): the author sorts
    -- them in Telegram. contact_status: NULL (not sorted), problem, idea, closed.
    ALTER TABLE reports ADD COLUMN contact_status TEXT;
    ALTER TABLE reports ADD COLUMN tg_message_id INTEGER;
    """,
    """
    -- LLM review of the user's own words (kind, tone, suggestion, thoughts,
    -- ticket draft). The draft the author may replace from Telegram lives in
    -- reports.draft_json, an issue is created only by the author button.
    CREATE TABLE report_reviews (
        id INTEGER PRIMARY KEY,
        report_id TEXT NOT NULL REFERENCES reports(id),
        source TEXT NOT NULL,
        model TEXT,
        prompt_version TEXT NOT NULL,
        result_json TEXT NOT NULL,
        attempts_json TEXT NOT NULL,
        created_utc TEXT NOT NULL
    );
    CREATE INDEX report_reviews_report ON report_reviews(report_id);
    ALTER TABLE reports ADD COLUMN draft_json TEXT;
    ALTER TABLE reports ADD COLUMN issue_repo TEXT;
    ALTER TABLE reports ADD COLUMN issue_number INTEGER;
    ALTER TABLE reports ADD COLUMN issue_url TEXT;
    """,
    """
    ALTER TABLE reports ADD COLUMN screenshots_json TEXT;
    """,
]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def migrate(db_path: Path) -> int:
    """Create or upgrade the schema; returns the resulting version."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        for index in range(version, len(MIGRATIONS)):
            conn.execute("BEGIN IMMEDIATE")
            try:
                for statement in _split(MIGRATIONS[index]):
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {index + 1}")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def _split(script: str) -> list[str]:
    # executescript() commits implicitly, so statements run one by one inside
    # our transaction. Migrations must not contain ';' inside literals.
    statements = []
    for chunk in script.split(";"):
        lines = [l for l in chunk.splitlines() if not l.strip().startswith("--")]
        text = "\n".join(lines).strip()
        if text:
            statements.append(text)
    return statements


@contextmanager
def transaction(conn: sqlite3.Connection) -> Generator[sqlite3.Connection, None, None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
