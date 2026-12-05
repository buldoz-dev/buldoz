"""Rate limiting per op family (05 § describe: the executor owns rate
limiting; backends report `Throttled` and never sleep-retry internally).

Each family declared in ``Describe.concurrency.rates_per_second`` gets a token
bucket whose rate adapts AIMD-style: a success raises the rate additively
(never above the declared rate), a `Throttled` answer halves it (never below
``min_rate``) and holds the family back for its ``retry_after``. Operations
whose family is unknown are not rate limited (the in-flight cap still holds).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

__all__ = ["FamilyLimiter", "RateLimits"]


class FamilyLimiter:
    def __init__(
        self,
        rate: float,
        *,
        min_rate: float = 0.5,
        decrease: float = 0.5,
        increase: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.max_rate = float(rate)
        self.rate = float(rate)
        self.min_rate = min(float(min_rate), self.max_rate)
        self.decrease = decrease
        # Additive step: 5 % of the declared rate per success, at least 0.1/s.
        self.increase = increase if increase is not None else max(0.1, self.max_rate * 0.05)
        self._clock = clock
        self._sleep = sleep
        self._tokens = 1.0
        self._at = clock()
        self._not_before = 0.0
        self._lock = threading.Lock()
        self.throttles = 0
        self.successes = 0

    def acquire(self) -> None:
        """Block until a request may be sent."""
        while True:
            with self._lock:
                now = self._clock()
                self._tokens = min(max(1.0, self.rate), self._tokens + (now - self._at) * self.rate)
                self._at = now
                if now >= self._not_before and self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                wait = max(self._not_before - now, (1.0 - self._tokens) / self.rate)
            self._sleep(min(max(wait, 0.001), 5.0))

    def on_success(self) -> None:
        with self._lock:
            self.successes += 1
            self.rate = min(self.max_rate, self.rate + self.increase)

    def on_throttle(self, retry_after: float | None) -> None:
        with self._lock:
            self.throttles += 1
            self.rate = max(self.min_rate, self.rate * self.decrease)
            self._tokens = min(self._tokens, 0.0)
            if retry_after:
                self._not_before = max(self._not_before, self._clock() + retry_after)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {"rate": round(self.rate, 3), "declared": self.max_rate, "throttles": self.throttles,
                    "successes": self.successes}


class RateLimits:
    """Limiters of every backend kind's op families."""

    def __init__(self) -> None:
        self._families: dict[tuple[str, str], FamilyLimiter] = {}
        self._op_family: dict[str, Mapping[str, Mapping[str, str]]] = {}

    def add_backend(self, kind: str, concurrency: Mapping[str, Any]) -> None:
        for family, rate in (concurrency.get("rates_per_second") or {}).items():
            if rate and rate > 0:
                self._families[(kind, family)] = FamilyLimiter(rate)
        self._op_family[kind] = concurrency.get("op_family") or {}

    def family(self, kind: str, type_name: str, op: str, step: str = "") -> FamilyLimiter | None:
        by_op = self._op_family.get(kind, {}).get(type_name) or {}
        name = (by_op.get(f"step:{step}") if step else None) or by_op.get(op)
        return self._families.get((kind, name)) if name else None

    def stats(self) -> dict[str, Any]:
        return {f"{kind}/{family}": limiter.stats() for (kind, family), limiter in sorted(self._families.items())}
