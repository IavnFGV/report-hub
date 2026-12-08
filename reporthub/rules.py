"""Deterministic classification without an LLM.

A rule matches the text "<exc_type>: <message>\n<extra>" of an occurrence
(extra = e.g. the job's user-facing error). The first matching rule wins and
its id becomes the group key, so all occurrences of one known non-code
problem land in one group.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from .tracebacks import Traceback

CODE_BUG = "code_bug"
BAD_INPUT = "bad_input"
EXTERNAL = "external_service"
NOISE = "noise"
UNKNOWN = "unknown"

CLASSES = (CODE_BUG, BAD_INPUT, EXTERNAL, NOISE, UNKNOWN)


@dataclass(frozen=True)
class Rule:
    id: str
    klass: str
    title: str
    pattern: re.Pattern[str] | None = None
    exc_types: frozenset[str] = frozenset()
    predicate: Callable[[Traceback | None], bool] | None = None

    def matches(self, text: str, tb: Traceback | None) -> bool:
        if self.exc_types and (tb is None or tb.exc_type.rsplit(".", 1)[-1] not in self.exc_types):
            return False
        if self.pattern is not None and not self.pattern.search(text):
            return False
        if self.predicate is not None and not self.predicate(tb):
            return False
        return True


def _in_http_server(tb: Traceback | None) -> bool:
    # Interleaved logs may cut frames, so any HTTP handler frame (do_GET...) counts.
    return tb is not None and any(
        f.module in ("socketserver", "http.server")
        or f.function in ("handle_one_request", "json_response")
        or re.fullmatch(r"do_[A-Z]+", f.function)
        for f in tb.frames
    )


_PROVIDERS = r"(?:Gemini|OpenAI|OpenRouter|Ollama|LM ?Studio|Anthropic|Claude)"

GENERIC_RULES: tuple[Rule, ...] = (
    Rule("bad-input/moov-atom", BAD_INPUT, "Повреждённый mp4: moov atom not found",
         re.compile(r"moov atom not found", re.I)),
    Rule("bad-input/invalid-media", BAD_INPUT, "Неверные данные медиафайла",
         re.compile(r"Invalid data found when processing input", re.I)),
    Rule("noise/client-disconnect", NOISE, "Клиент закрыл соединение во время ответа",
         exc_types=frozenset({"ConnectionAbortedError", "ConnectionResetError", "BrokenPipeError"}),
         predicate=_in_http_server),
    Rule("external/http-5xx", EXTERNAL, "Внешний сервис вернул HTTP 5xx",
         re.compile(rf"{_PROVIDERS}[^\n]{{0,40}}\bHTTP\s*5\d\d\b|\b(?:HTTP|status(?: code)?)[ :]*5\d\d\b.{{0,40}}{_PROVIDERS}", re.I)),
    Rule("external/timeout", EXTERNAL, "Таймаут запроса к внешнему сервису",
         re.compile(r"HTTPS?ConnectionPool\([^)]*\): Read timed out|\bReadTimeout\b|\bConnectTimeout\b", re.I)),
    Rule("external/connection", EXTERNAL, "Нет соединения с внешним сервисом",
         re.compile(
             rf"{_PROVIDERS}[^\n]{{0,20}}(?:ошибка соединения|connection error)"
             r"|HTTPS?ConnectionPool\([^)]*\): Max retries exceeded"
             r"|Failed to establish a new connection|\[WinError 10061\]|Connection refused",
             re.I)),
)


def classify(text: str, tb: Traceback | None, rules: tuple[Rule, ...]) -> Rule | None:
    for rule in rules:
        if rule.matches(text, tb):
            return rule
    return None
