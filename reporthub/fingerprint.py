"""Group keys. A fingerprint must not depend on the machine, user, install
path, ids, timestamps, line numbers or recursion depth."""

from __future__ import annotations

import hashlib
import re

from .tracebacks import Traceback, collapse_cycles

VERSION = "v1"

_WIN_PATH = re.compile(r"[A-Za-z]:(?:\\{1,4}|/)[^'\"\s]*")
_POSIX_PATH = re.compile(r"(?<![\w<])/(?:[\w.<>@+-]+/)+[\w.<>@+-]*")
_HEX = re.compile(r"\b(?:0x)?[0-9a-fA-F]{8,}\b")
_NUM = re.compile(r"\d+(?:[.,]\d+)?")
_SPACES = re.compile(r"\s+")


def normalize_message(message: str) -> str:
    text = _WIN_PATH.sub("<path>", message)
    text = _POSIX_PATH.sub("<path>", text)
    text = _HEX.sub("<hex>", text)
    text = _NUM.sub("<n>", text)
    return _SPACES.sub(" ", text).strip()[:300]


def signature(tb: Traceback) -> list[str]:
    """Own-code frames (module:function), recursion collapsed. Falls back to
    the last frames when the traceback has no own code."""
    frames = tb.own_frames or tb.frames[-3:]
    return collapse_cycles([f.key for f in frames])


def short_type(exc_type: str) -> str:
    return exc_type.rsplit(".", 1)[-1]


def key_for_traceback(tb: Traceback) -> str:
    return f"tb|{short_type(tb.exc_type)}|{';'.join(signature(tb))}"


def key_for_rule(rule_id: str) -> str:
    return f"rule|{rule_id}"


def key_for_message(message: str) -> str:
    return f"msg|{normalize_message(message)}"


def digest(app_id: str, key: str) -> str:
    return hashlib.sha256(f"{VERSION}|{app_id}|{key}".encode()).hexdigest()[:16]


def label(fingerprint: str) -> str:
    return f"rh:{fingerprint[:12]}"


_WIN_PATH_FULL = re.compile(r"[A-Za-z]:(?:\\{1,4}|/)[^'\"\n]*?(?=['\"]|$)")


def path_lengths(message: str) -> list[int]:
    """Lengths of Windows paths in a message (MAX_PATH = 260 matters)."""
    lengths = []
    for match in _WIN_PATH_FULL.finditer(message):
        path = re.sub(r"\\{2,}", r"\\", match.group(0))
        lengths.append(len(path))
    return lengths
