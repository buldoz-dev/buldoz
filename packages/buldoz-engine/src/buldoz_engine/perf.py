"""Opt-in run timings for the benchmark harness (``bench/``).

``BULDOZ_PERF=<file>`` in the engine's environment turns it on: phases
(``with perf.phase("observe"):``), store calls (``wrap_store``) and provider
RPCs (``wrap_stub``) are timed and counted, and the totals are written to
``<file>`` as JSON when the process exits. The variable is removed from the
environment when read, so the synth front-end and the providers (which
inherit ``BULDOZ_*``) never write the file.

Off (the default), ``phase`` is a shared no-op context manager and the
wrappers return their argument: nothing per resource, nothing per call.
Phases can nest (``synth`` contains the ``known`` answers it serves);
totals are per name, wall time on the calling thread. ``mark`` records the
time since this module was imported (``buldoz_engine/__init__`` imports it
first, so ``mark("main")`` is the import time of the CLI).
"""

from __future__ import annotations

import atexit
import contextlib
import os
import threading
import time
from collections.abc import Iterator
from typing import Any

__all__ = ["enabled", "phase", "wrap_store", "wrap_stub", "count", "mark"]

_PATH = os.environ.pop("BULDOZ_PERF", "") or None
if _PATH is not None:
    _PATH = os.path.abspath(_PATH)  # the CLI may change directory (-C) before exiting
enabled = _PATH is not None

_T0 = time.perf_counter()
_mutex = threading.Lock()
_phases: dict[str, list[float]] = {}  # name -> [seconds, calls]
_store: dict[str, list[float]] = {}
_rpc: dict[str, list[float]] = {}
_counts: dict[str, int] = {}
_marks: dict[str, float] = {}


def _add(table: dict[str, list[float]], name: str, seconds: float) -> None:
    with _mutex:
        slot = table.setdefault(name, [0.0, 0])
        slot[0] += seconds
        slot[1] += 1


@contextlib.contextmanager
def _timed(name: str) -> Iterator[None]:
    start = time.perf_counter()
    try:
        yield
    finally:
        _add(_phases, name, time.perf_counter() - start)


_NOOP = contextlib.nullcontext()


def phase(name: str) -> contextlib.AbstractContextManager[None]:
    """Time a phase of the run (no-op unless enabled)."""
    return _timed(name) if enabled else _NOOP


def count(name: str, n: int = 1) -> None:
    """A free-form counter (resources observed, actions executed…)."""
    if enabled:
        with _mutex:
            _counts[name] = _counts.get(name, 0) + n


def mark(name: str) -> None:
    """Seconds since this module was imported, at the first call per name."""
    if enabled:
        _marks.setdefault(name, round(time.perf_counter() - _T0, 6))


class _Timed:
    """Proxy timing every public method call of ``target`` into ``table``."""

    def __init__(self, target: Any, table: dict[str, list[float]], streams: frozenset[str] = frozenset()):
        self._target = target
        self._table = table
        self._streams = streams

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._target, name)
        if name.startswith("_") or not callable(value):
            return value
        table, streamed = self._table, name in self._streams

        def call(*args: Any, **kwargs: Any) -> Any:
            start = time.perf_counter()
            try:
                result = value(*args, **kwargs)
            finally:
                spent = time.perf_counter() - start
            if streamed:  # a server stream: the time is spent reading it
                return _drained(result, table, name, start)
            _add(table, name, spent)
            return result

        return call


def _drained(stream: Any, table: dict[str, list[float]], name: str, start: float) -> Iterator[Any]:
    try:
        yield from stream
    finally:
        _add(table, name, time.perf_counter() - start)


def wrap_store(store: Any) -> Any:
    return _Timed(store, _store) if enabled else store


def wrap_stub(stub: Any) -> Any:
    return _Timed(stub, _rpc, frozenset({"ObserveBatch"})) if enabled else stub


def _table(table: dict[str, list[float]]) -> dict[str, dict[str, float]]:
    return {k: {"s": round(v[0], 6), "n": int(v[1])} for k, v in sorted(table.items())}


def _write() -> None:
    import json  # here: off, this module imports nothing the CLI would not
    import resource

    self_ru = resource.getrusage(resource.RUSAGE_SELF)
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    report = {
        "since_import_s": round(time.perf_counter() - _T0, 6),
        "marks": dict(_marks),
        "phases": _table(_phases),
        "store": _table(_store),
        "rpc": _table(_rpc),
        "counts": dict(sorted(_counts.items())),
        "maxrss_kb": self_ru.ru_maxrss,
        "cpu_s": round(self_ru.ru_utime + self_ru.ru_stime, 6),
        "children_cpu_s": round(children.ru_utime + children.ru_stime, 6),
        "children_maxrss_kb": children.ru_maxrss,
    }
    with open(_PATH, "w", encoding="utf-8") as fh:  # type: ignore[arg-type]
        json.dump(report, fh, indent=1)


if enabled:
    atexit.register(_write)
