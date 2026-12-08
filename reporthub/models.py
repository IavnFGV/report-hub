"""Triage model queue: stored order, per-model stats, sync with the catalog.

Entries: "codex" or "codex:<model>" (Codex CLI on the ChatGPT subscription,
reads the reported version's code) and "openrouter:<model id>" (only ":free"
models, so a model that stops being free fails instead of charging).
Mirrors englishbot/ai_models.py.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import urllib.request

from .db import transaction, utc_now

QUEUE_SETTING = "ai_model_queue"
KNOWN_FREE_SETTING = "ai_known_free_models"
MAX_QUEUE_LENGTH = 10
DEFAULT_QUEUE = (
    "codex",
    "openrouter:nvidia/nemotron-3-ultra-550b-a55b:free",
    "openrouter:nvidia/nemotron-3.5-super-vl:free",
    "openrouter:google/gemma-4-31b-it:free",
)
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
PROVIDERS = ("openrouter", "codex")


def split_entry(entry: str) -> tuple[str, str]:
    provider, _, model = entry.partition(":")
    return provider, model


def is_allowed(entry: str) -> bool:
    if not isinstance(entry, str) or not 0 < len(entry) <= 200:
        return False
    provider, model = split_entry(entry)
    if provider == "codex":  # ChatGPT subscription; optional model name
        return re.fullmatch(r"[A-Za-z0-9._-]{0,60}", model) is not None
    if provider not in PROVIDERS or not model:
        return False
    return model.endswith(":free")


def normalize(entry: str) -> str:
    """Accept bare OpenRouter ids for convenience."""
    entry = entry.strip()
    return entry if split_entry(entry)[0] in PROVIDERS else f"openrouter:{entry}"


def _get(conn: sqlite3.Connection, key: str):
    row = conn.execute("SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value_json"]) if row else None


def _set(conn: sqlite3.Connection, key: str, value) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO settings(key, value_json, updated_utc) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json,"
            " updated_utc = excluded.updated_utc",
            (key, json.dumps(value), utc_now()),
        )


def env_queue() -> list[str]:
    raw = os.environ.get("REPORT_HUB_AI_MODELS", "")
    entries = [normalize(e) for e in raw.split(",") if e.strip()] or list(DEFAULT_QUEUE)
    return [e for e in entries if is_allowed(e)]


def get_queue(conn: sqlite3.Connection) -> list[str]:
    """The saved queue wins; otherwise the env or built-in default applies."""
    saved = _get(conn, QUEUE_SETTING)
    if isinstance(saved, list):
        return [e for e in saved if is_allowed(e)]
    return env_queue()


def set_queue(conn: sqlite3.Connection, entries: list[str]) -> list[str]:
    clean: list[str] = []
    for raw in entries:
        entry = normalize(raw)
        if not is_allowed(entry):
            raise ValueError(f"not an allowed free model: {raw!r}")
        if entry not in clean:
            clean.append(entry)
    if len(clean) > MAX_QUEUE_LENGTH:
        raise ValueError("queue is too long")
    _set(conn, QUEUE_SETTING, clean)
    return clean


def record_result(conn: sqlite3.Connection, entry: str, *, ok: bool, seconds: float,
                  error: str | None = None) -> None:
    now = utc_now()
    with transaction(conn):
        conn.execute("INSERT OR IGNORE INTO ai_model_stats(model) VALUES (?)", (entry,))
        if ok:
            conn.execute(
                "UPDATE ai_model_stats SET successes = successes + 1,"
                " total_success_seconds = total_success_seconds + ?, last_success_utc = ? WHERE model = ?",
                (seconds, now, entry),
            )
        else:
            conn.execute(
                "UPDATE ai_model_stats SET failures = failures + 1, last_failure_utc = ?,"
                " last_error = ? WHERE model = ?",
                (now, (error or "")[:300], entry),
            )


def get_stats(conn: sqlite3.Connection) -> dict[str, dict]:
    return {
        row["model"]: {
            "successes": row["successes"],
            "failures": row["failures"],
            "avg_seconds": round(row["total_success_seconds"] / row["successes"], 1) if row["successes"] else None,
            "last_success_utc": row["last_success_utc"],
            "last_failure_utc": row["last_failure_utc"],
            "last_error": row["last_error"],
        }
        for row in conn.execute("SELECT * FROM ai_model_stats ORDER BY model")
    }


def fetch_free_text_models(timeout: int = 30) -> list[dict]:
    """Free OpenRouter models that answer with text (the catalog needs no key)."""
    with urllib.request.urlopen(OPENROUTER_MODELS_URL, timeout=timeout) as resp:
        catalog = json.load(resp).get("data", [])
    found = []
    for item in catalog:
        model_id = str(item.get("id", ""))
        arch = item.get("architecture") or {}
        if model_id.endswith(":free") and "text" in (arch.get("output_modalities") or ["text"]):
            found.append({
                "entry": f"openrouter:{model_id}",
                "name": str(item.get("name") or model_id),
                "context_length": item.get("context_length"),
            })
    return sorted(found, key=lambda m: m["name"].lower())


def sync_queue(conn: sqlite3.Connection, available: list[str]) -> dict[str, list[str]]:
    """Drop queued models no longer free/available; report free models not seen before."""
    available_set = set(available)
    queue = get_queue(conn)
    removed = [e for e in queue if e not in available_set]
    if removed:
        set_queue(conn, [e for e in queue if e in available_set])
    known = _get(conn, KNOWN_FREE_SETTING)
    new = [] if known is None else sorted(available_set - set(known))
    _set(conn, KNOWN_FREE_SETTING, sorted(available_set))
    return {"removed": removed, "new": new, "queue": get_queue(conn)}
