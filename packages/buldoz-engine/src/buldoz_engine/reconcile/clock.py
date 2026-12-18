"""Clocks of the reconciler's queue and scheduler: the system clock, or a
fake one the conformance suite advances by hand (17 § Queue and coalescing)."""

from __future__ import annotations

import datetime as _dt
import threading
import time

__all__ = ["FakeClock", "iso", "parse_iso", "system_clock"]


def system_clock() -> float:
    return time.time()


class FakeClock:
    """Seconds since the epoch, moved only by ``advance``/``set``. Callable,
    like ``time.time``."""

    def __init__(self, start: float = 1_800_000_000.0):
        self._now = float(start)
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> float:
        with self._lock:
            self._now += float(seconds)
            return self._now

    def set(self, when: float) -> None:
        with self._lock:
            self._now = float(when)


def iso(when: float) -> str:
    """``2026-12-13T10:02:11Z`` (whole seconds, UTC)."""
    moment = _dt.datetime.fromtimestamp(when, _dt.UTC).replace(microsecond=0)
    return moment.isoformat().replace("+00:00", "Z")


def parse_iso(text: str | None) -> float | None:
    if not text:
        return None
    try:
        return _dt.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
