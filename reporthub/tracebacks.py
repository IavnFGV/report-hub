"""Extracting Python tracebacks from log text and normalizing them.

Logs can interleave output of several threads, so the parser is best-effort:
a block starts at "Traceback (most recent call last):" and ends at the first
unindented exception line; frames without a header are ignored.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

_HEADER = "Traceback (most recent call last):"
_FRAME = re.compile(r'^\s+File "(?P<path>.+?)", line (?P<line>\d+), in (?P<func>.+?)\s*$')
_EXCEPTION = re.compile(
    r"^(?P<type>[A-Za-z_][\w]*(?:\.[A-Za-z_]\w*)*)(?::\s?(?P<message>.*))?$"
)
# A bare word only counts as an exception type when it looks like one.
_BARE_TYPE = re.compile(r"(Error|Exception|Exit|Interrupt|Warning|Timeout|Failure)$")


@dataclass(frozen=True)
class Frame:
    module: str  # e.g. "video_descriptor.speech_devices", "socketserver"
    function: str
    own: bool
    line: int

    @property
    def key(self) -> str:
        return f"{self.module}:{self.function}"


@dataclass
class Traceback:
    exc_type: str
    message: str
    frames: list[Frame] = field(default_factory=list)
    raw_hash: str = ""  # hash of the block text: identifies a log occurrence

    @property
    def own_frames(self) -> list[Frame]:
        return [f for f in self.frames if f.own]


def module_name(path: str, own_markers: tuple[str, ...]) -> tuple[str, bool]:
    """Map a frame path to a stable module name; strip install locations."""
    norm = path.replace("\\", "/")
    if norm.startswith("<"):
        return norm, False
    for marker in own_markers:
        idx = norm.rfind("/" + marker + "/")
        start = idx + 1 if idx >= 0 else (0 if norm.startswith(marker + "/") else -1)
        if start >= 0:
            rel = norm[start:]
            return _dotted(rel), True
    for anchor in ("site-packages/", "dist-packages/", "/Lib/", "/lib/python3"):
        idx = norm.rfind(anchor)
        if idx >= 0:
            rel = norm[idx + len(anchor):]
            if anchor == "/lib/python3":
                rel = rel.split("/", 1)[-1]
            return _dotted(rel), False
    # Frozen apps print stdlib paths relative ("socketserver.py", "http\\server.py").
    is_absolute = norm.startswith("/") or re.match(r"^[A-Za-z]:/", norm)
    return _dotted(norm.rsplit("/", 1)[-1] if is_absolute else norm), False


def _dotted(rel: str) -> str:
    if rel.endswith(".py"):
        rel = rel[:-3]
    return rel.replace("/", ".")


def parse(text: str, own_markers: tuple[str, ...]) -> list[Traceback]:
    found: list[Traceback] = []
    frames: list[Frame] | None = None
    block: list[str] = []
    for raw in text.splitlines():
        line = raw.rstrip("\r")
        if _HEADER in line:
            frames = []
            block = []
            continue
        if frames is not None:
            block.append(line)
        if frames is None:
            continue
        frame = _FRAME.match(line)
        if frame:
            module, own = module_name(frame.group("path"), own_markers)
            frames.append(Frame(module, frame.group("func"), own, int(frame.group("line"))))
            continue
        if not line or line[0].isspace():
            continue
        exc = _EXCEPTION.match(line)
        if exc and frames and (exc.group("message") is not None or _BARE_TYPE.search(exc.group("type"))):
            digest = hashlib.sha256("\n".join(block).encode("utf-8", "replace")).hexdigest()[:16]
            found.append(Traceback(exc.group("type"), (exc.group("message") or "").strip(), frames, digest))
            frames = None
    return found


def collapse_cycles(keys: list[str]) -> list[str]:
    """Remove adjacent repetitions of any block, so recursion depth does not
    change the signature: a,b,a,b,a,b,c -> a,b,c."""
    seq = list(keys)
    size = 1
    while size <= len(seq) // 2:
        i = 0
        changed = False
        while i + 2 * size <= len(seq):
            if seq[i:i + size] == seq[i + size:i + 2 * size]:
                del seq[i + size:i + 2 * size]
                changed = True
            else:
                i += 1
        size = 1 if changed else size + 1
    return seq
