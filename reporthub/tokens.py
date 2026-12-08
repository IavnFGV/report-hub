"""Per-application upload tokens. Only SHA-256 hashes are stored."""

from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3

from .db import transaction, utc_now

APP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
TOKEN_PREFIX = "rh_"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_token(conn: sqlite3.Connection, app_id: str, label: str = "") -> str:
    """Register the app if needed and return a new plaintext token (shown once)."""
    if not APP_ID_RE.match(app_id):
        raise ValueError(f"invalid app id: {app_id!r}")
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    now = utc_now()
    with transaction(conn):
        conn.execute(
            "INSERT OR IGNORE INTO apps(id, created_utc) VALUES (?, ?)", (app_id, now)
        )
        conn.execute(
            "INSERT INTO app_tokens(app_id, token_sha256, label, created_utc)"
            " VALUES (?, ?, ?, ?)",
            (app_id, hash_token(token), label, now),
        )
    return token


def resolve_app(conn: sqlite3.Connection, token: str) -> str | None:
    row = conn.execute(
        "SELECT app_id FROM app_tokens WHERE token_sha256 = ? AND revoked_utc IS NULL",
        (hash_token(token),),
    ).fetchone()
    return row["app_id"] if row else None


def revoke_token(conn: sqlite3.Connection, token_id: int) -> bool:
    with transaction(conn):
        cur = conn.execute(
            "UPDATE app_tokens SET revoked_utc = ? WHERE id = ? AND revoked_utc IS NULL",
            (utc_now(), token_id),
        )
    return cur.rowcount == 1


def list_tokens(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, app_id, label, created_utc, revoked_utc FROM app_tokens ORDER BY id"
    ).fetchall()
