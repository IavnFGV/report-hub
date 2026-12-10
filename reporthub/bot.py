"""Telegram bot: long polling, buttons -> actions on groups.

Only users in TELEGRAM_ALLOWED_USER_IDS, only in TELEGRAM_CHAT_ID; anything
else is ignored. The message with the buttons is edited to show the outcome.
"""

from __future__ import annotations

import json
import logging
import signal
import sqlite3
import time

from . import actions, db, github, notify, review, telegram
from .config import load_settings

log = logging.getLogger("reporthub.bot")
OFFSET_KEY = "telegram_offset"

DONE = {
    "create": "Создать issue",
    "fixed": "Уже исправлено",
    "ignore": "Игнорировать",
    "link": "Привязать",
    "linkissue": "Привязать",
    "reopen": "Переоткрыть",
}


def _allowed(update_from: dict | None, chat: dict | None) -> bool:
    return bool(update_from and chat and update_from.get("id") in telegram.allowed_users()
                and str(chat.get("id")) == telegram.chat_id())


def perform(conn: sqlite3.Connection, action: str, group_id: int) -> str:
    """Run an action; returns the outcome line for the message."""
    if action == "create":
        res = actions.create_issue(conn, group_id)
        word = "уже был" if res.get("existing") else "создан"
        return f"✅ Issue #{res['number']} {word}: {res.get('url') or ''}".strip()
    if action == "link":
        res = actions.link_duplicate(conn, group_id)
        return f"🔗 Привязано к #{res['number']}: {res.get('url') or ''}".strip()
    if action == "linkissue":
        res = actions.link_issue(conn, group_id)
        word = "и переоткрыто" if res.get("reopened") else ""
        return f"🔗 Привязано к #{res['number']} {word}: {res.get('url') or ''}".replace("  ", " ").strip()
    if action == "reopen":
        res = actions.reopen(conn, group_id)
        return f"♻️ Issue #{res['number']} переоткрыт"
    if action == "fixed":
        build = actions.already_fixed(conn, group_id)
        return f"✔️ Отмечено как исправленное (сборка {build}); повторится на новой сборке — сообщу"
    if action == "ignore":
        actions.ignore(conn, group_id)
        return "🔕 Игнорируется"
    raise actions.ActionError(f"unknown action {action}")


def handle(conn: sqlite3.Connection, update: dict) -> None:
    callback = update.get("callback_query")
    if callback:
        message = callback.get("message") or {}
        if not _allowed(callback.get("from"), message.get("chat")):
            telegram.answer_callback(callback["id"], "Нет доступа")
            return
        parts = str(callback.get("data", "")).split(":")
        if len(parts) == 3 and parts[0] == "rr":
            _contact(conn, callback, message, parts[1], parts[2])
            return
        if len(parts) != 3 or parts[0] != "rh" or not parts[2].isdigit():
            telegram.answer_callback(callback["id"])
            return
        action, group_id = parts[1], int(parts[2])
        try:
            outcome = perform(conn, action, group_id)
        except (actions.ActionError, github.GitHubError) as exc:
            log.warning("action %s on group %s failed: %s", action, group_id, exc)
            telegram.answer_callback(callback["id"], f"Не получилось: {exc}"[:190])
            return
        telegram.answer_callback(callback["id"], DONE.get(action, "Готово"))
        text = (message.get("text") or "").split("\n\n— ")[0]
        telegram.edit(message["message_id"], f"{text}\n\n— {outcome}")
        return
    message = update.get("message")
    if message and _allowed(message.get("from"), message.get("chat")):
        reply_to = (message.get("reply_to_message") or {}).get("message_id")
        if reply_to is not None and message.get("text"):
            _edit_draft(conn, reply_to, message["text"])
        elif (message.get("text") or "").startswith("/start"):
            telegram.send("Report Hub на связи. Сюда приходят новые проблемы с кнопками.")


TICKET_LABELS = {"enh": "enhancement", "bug": "bug"}


def _contact(conn: sqlite3.Connection, callback: dict, message: dict, status: str, report_id: str) -> None:
    """Buttons of a report message: a ticket (enhancement / bug) from the draft, or close it.
    problem / idea only set the status (buttons of messages sent before tickets existed)."""
    try:
        if status in TICKET_LABELS:
            res = actions.create_report_issue(conn, report_id, TICKET_LABELS[status])
            word = "уже был" if res.get("existing") else "создан"
            outcome = f"✅ Тикет #{res['number']} {word}: {res.get('url') or ''}".strip()
        else:
            outcome = notify.set_contact_status(conn, report_id, status)
    except (KeyError, ValueError) as exc:
        log.warning("contact %s on report %s failed: %s", status, report_id, exc)
        telegram.answer_callback(callback["id"], "Не получилось: сообщение не найдено")
        return
    except (actions.ActionError, github.GitHubError) as exc:
        log.warning("ticket %s on report %s failed: %s", status, report_id, exc)
        telegram.answer_callback(callback["id"], f"Не получилось: {exc}"[:190])
        return
    telegram.answer_callback(callback["id"], outcome[:190])
    if status in TICKET_LABELS:
        notify.refresh_report(conn, report_id, outcome)
        return
    text = (message.get("text") or "").split("\n\n— ")[0]
    telegram.edit(message["message_id"], f"{text}\n\n— {outcome}")


def _edit_draft(conn: sqlite3.Connection, message_id: int, text: str) -> None:
    """A reply to a report message replaces its ticket draft."""
    r = conn.execute("SELECT id, issue_number FROM reports WHERE tg_message_id = ?", (message_id,)).fetchone()
    if r is None:
        return  # a reply to something else
    if r["issue_number"]:
        telegram.send(f"Тикет #{r['issue_number']} уже создан — правьте его на GitHub.")
        return
    try:
        review.set_draft(conn, r["id"], text)
    except ValueError:
        telegram.send("Заголовок слишком короткий: первая строка ответа — заголовок тикета.")
        return
    notify.refresh_report(conn, r["id"])
    telegram.send("✏️ Черновик обновлён — кнопки в сообщении выше.")


def _get_offset(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT value_json FROM settings WHERE key = ?", (OFFSET_KEY,)).fetchone()
    return json.loads(row["value_json"]) if row else None


def _set_offset(conn: sqlite3.Connection, offset: int) -> None:
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO settings(key, value_json, updated_utc) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_utc = excluded.updated_utc",
            (OFFSET_KEY, json.dumps(offset), db.utc_now()),
        )


def poll_once(conn: sqlite3.Connection, timeout: int = 50) -> int:
    updates = telegram.get_updates(_get_offset(conn), timeout=timeout)
    for update in updates:
        try:
            handle(conn, update)
        except Exception:  # noqa: BLE001 - one bad update must not stop the bot
            log.exception("update %s failed", update.get("update_id"))
        _set_offset(conn, update["update_id"] + 1)
    return len(updates)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if not telegram.configured():
        log.error("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not set; bot idles")
    settings = load_settings()
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info("bot started")
    while not stopping:
        if not telegram.configured():
            time.sleep(60)
            continue
        try:
            poll_once(conn)
        except telegram.TelegramError as exc:
            log.warning("polling failed: %s", exc)
            time.sleep(10)
    conn.close()
