"""Scrubbing personal data from text that may leave the hub.

An Anonymizer is built per report: `learn()` harvests user names from profile
paths, then `scrub()` replaces them everywhere (also as bare words).
"""

from __future__ import annotations

import re

_WIN_PROFILE = re.compile(
    r"(?P<prefix>[A-Za-z]:(?:\\{1,4}|/)(?:Users|Documents and Settings)(?:\\{1,4}|/))"
    r"(?P<name>[^\\/'\"\s:*?<>|]+)",
    re.IGNORECASE,
)
_POSIX_PROFILE = re.compile(r"(?P<prefix>/(?:home|Users)/)(?P<name>[^/'\"\s]+)")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_SECRETS = [
    re.compile(r"\bsk-(?:or-|proj-|ant-)?[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),  # Telegram bot token
    re.compile(r"\brh_[A-Za-z0-9_-]{20,}"),  # our own upload tokens
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),  # JWT
]
_BEARER = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}")
_KEY_VALUE = re.compile(
    r"(?i)(?P<key>[\w-]*(?:api[_-]?key|token|secret|password|passwd|authorization)[\w-]*)"
    r"(?P<sep>[\"']?\s*[:=]\s*[\"']?)(?P<value>[^\s\"',;&}]{4,})"
)
_IGNORED_NAMES = {"public", "default", "all users", "<user>", "user"}


class Anonymizer:
    def __init__(self, extra_terms: tuple[str, ...] = ()):
        self.names: set[str] = set()
        self.extra_terms = {t for t in extra_terms if len(t) >= 3}

    def learn(self, text: str) -> None:
        for pattern in (_WIN_PROFILE, _POSIX_PROFILE):
            for match in pattern.finditer(text):
                name = match.group("name")
                if name.lower() not in _IGNORED_NAMES and len(name) >= 2:
                    self.names.add(name)

    def scrub(self, text: str) -> str:
        if not text:
            return text
        text = _WIN_PROFILE.sub(lambda m: m.group("prefix") + "<user>", text)
        text = _POSIX_PROFILE.sub(lambda m: m.group("prefix") + "<user>", text)
        text = _EMAIL.sub("<email>", text)
        text = _BEARER.sub(lambda m: m.group(1) + " <secret>", text)
        for pattern in _SECRETS:
            text = pattern.sub("<secret>", text)
        text = _KEY_VALUE.sub(lambda m: m.group("key") + m.group("sep") + "<secret>", text)
        for term in sorted(self.names | self.extra_terms, key=len, reverse=True):
            if len(term) >= 3:
                text = re.sub(rf"(?<![\w]){re.escape(term)}(?![\w])", "<user>", text, flags=re.I)
        return text
