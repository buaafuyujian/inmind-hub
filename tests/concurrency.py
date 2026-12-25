"""测试共享的并发计量器（纯测试设施，不进入生产包）。"""

from __future__ import annotations

import threading


class ConcurrencyMeter:
    """在 handler 线程里统计同时在处理的请求数（锁保护）。"""

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self._lock = threading.Lock()
        self.in_flight = 0
        self.max_seen = 0
        self.total = 0

    def observe(self) -> None:
        with self._lock:
            self.in_flight += 1
            self.total += 1
            self.max_seen = max(self.max_seen, self.in_flight)

    def leave(self) -> None:
        with self._lock:
            self.in_flight -= 1
