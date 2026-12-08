"""Minimal Telegram Bot API client (stdlib)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

TIMEOUT = 30


class TelegramError(Exception):
    pass


def configured() -> bool:
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"))


def chat_id() -> str:
    return os.environ.get("TELEGRAM_CHAT_ID", "").strip()


def allowed_users() -> set[int]:
    raw = os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "")
    return {int(x) for x in raw.replace(" ", "").split(",") if x.lstrip("-").isdigit()}


def _api() -> str:
    base = os.environ.get("REPORT_HUB_TELEGRAM_API", "https://api.telegram.org").rstrip("/")
    return f"{base}/bot{os.environ.get('TELEGRAM_BOT_TOKEN', '')}"


def call(method: str, payload: dict, timeout: int = TIMEOUT):
    request = urllib.request.Request(
        f"{_api()}/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        try:
            data = json.load(exc)
        except ValueError:
            raise TelegramError(f"HTTP {exc.code}") from None
    except (OSError, ValueError) as exc:
        # Never include the URL: it carries the bot token.
        raise TelegramError(type(exc).__name__) from None
    if not data.get("ok"):
        raise TelegramError(str(data.get("description"))[:200])
    return data.get("result")


def keyboard(rows: list[list[tuple[str, str]]]) -> dict:
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


def send(text: str, buttons: list[list[tuple[str, str]]] | None = None) -> int:
    payload = {"chat_id": chat_id(), "text": text[:4000], "disable_web_page_preview": True}
    if buttons:
        payload["reply_markup"] = keyboard(buttons)
    return call("sendMessage", payload)["message_id"]


def edit(message_id: int, text: str, buttons: list[list[tuple[str, str]]] | None = None) -> None:
    payload = {"chat_id": chat_id(), "message_id": message_id, "text": text[:4000],
               "disable_web_page_preview": True, "reply_markup": keyboard(buttons or [])}
    try:
        call("editMessageText", payload)
    except TelegramError as exc:
        if "not modified" not in str(exc):
            raise


def answer_callback(callback_id: str, text: str = "") -> None:
    try:
        call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:200]})
    except TelegramError:
        pass  # expired callbacks are harmless


def get_updates(offset: int | None, timeout: int = 50) -> list[dict]:
    payload = {"timeout": timeout, "allowed_updates": ["callback_query", "message"]}
    if offset is not None:
        payload["offset"] = offset
    return call("getUpdates", payload, timeout=timeout + 15) or []
