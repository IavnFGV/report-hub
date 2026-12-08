"""In-memory sliding-window limits for uploads (one API process).

The upload token ships inside a public desktop app, so anyone can extract it;
limits keep a flood from filling the disk. Behind nginx the client address is
X-Real-IP (set by infra-vps proxy.conf, overwriting any client value)."""

from __future__ import annotations

import os
import threading
import time
from collections import deque


def _env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


class Limiter:
    def __init__(self, per_ip_hour: int | None = None, total_hour: int | None = None, clock=time.monotonic):
        self.per_ip = per_ip_hour if per_ip_hour is not None else _env("REPORT_HUB_RATE_PER_IP_HOUR", 20)
        self.total = total_hour if total_hour is not None else _env("REPORT_HUB_RATE_TOTAL_HOUR", 300)
        self.clock = clock
        self._lock = threading.Lock()
        self._ip: dict[str, deque] = {}
        self._all: deque = deque()

    def check(self, ip: str) -> int:
        """0 when allowed (and counted), else seconds to wait."""
        now = self.clock()
        with self._lock:
            for q in (self._all, *self._ip.values()):
                while q and now - q[0] >= 3600:
                    q.popleft()
            self._ip = {k: v for k, v in self._ip.items() if v}
            mine = self._ip.setdefault(ip, deque())
            for q, limit in ((mine, self.per_ip), (self._all, self.total)):
                if len(q) >= limit:
                    return max(1, int(3600 - (now - q[0])) + 1)
            mine.append(now)
            self._all.append(now)
            return 0
