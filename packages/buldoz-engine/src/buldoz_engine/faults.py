"""Engine-side fault hooks (07 § Fault hooks), honoured only in test builds.

``BULDOZ_TEST_FAULTS=1`` enables ``BULDOZ_FAULT``::

    BULDOZ_FAULT=<point>[@<n>][,<point>[@<n>]…]
      point = C1 | C4 | C5 | X1…X6 | R1…R7 | D1…D4 | Y1 | step:<name>   SIGKILL self the n-th time reached
            | store:renew_fail | store:pause=<s> | store:412@<n>  lease and store faults
            | pause:<point>=<s>                                  sleep <s> seconds at a crash point

Where each point is reached (docs/plan/step9-recover.md § Crash points):

- ``C1`` after the intent (and the transitional row) is written, before the
  call; ``C4`` after the provider answered Done, before the row write;
  ``C5`` after the row write, before the journal entry is closed. Every
  journaled mutation passes them (create, update, composite step, delete);
  ``@n`` picks one. C1 is also reached before each re-send of a lost
  operation, once the re-send is journaled (05 § poll).
- ``R1…R7`` / ``D1…D4``: after the replace step of that number (03 §
  Replace); ``R7``/``D3`` sit between their row write and the journal close.
- ``X1…X6``: after the move step of that number (14 § Move protocol).
- ``Y1``: ``bdz state copy``, after a row is written to the target
  (fix-engine-followups).
- ``step:<name>``: after composite step ``<name>`` is complete (row written,
  entry closed), before the next step's intent.
- ``pause:<point>=<s>``: sleep instead of dying at ``<point>`` (MV-06: the
  run outlives its lease, another process takes it over meanwhile).

The engine kills itself with ``SIGKILL``: no ``finally``, no flush. Without
``BULDOZ_TEST_FAULTS=1`` the variable is ignored.
"""

from __future__ import annotations

import os
import signal
import threading
import time
from typing import Any

from buldoz_store.api import Conflict, LeaseLost

__all__ = ["Faults", "FaultyStore", "faults"]


class Faults:
    def __init__(self, spec: str = "", enabled: bool = False):
        self.enabled = enabled and bool(spec)
        self.points: dict[str, int] = {}
        self.renew_fail = False
        self.pause = 0.0
        self.conflict_at = 0
        self.pauses: dict[str, float] = {}
        self._hits: dict[str, int] = {}
        self._writes = 0
        self._lock = threading.Lock()
        if not self.enabled:
            return
        for item in (p.strip() for p in spec.split(",")):
            if not item:
                continue
            if item == "store:renew_fail":
                self.renew_fail = True
            elif item.startswith("store:pause="):
                self.pause = float(item.split("=", 1)[1])
            elif item.startswith("store:412@"):
                self.conflict_at = int(item.split("@", 1)[1])
            elif item.startswith("pause:"):
                point, _, seconds = item[len("pause:"):].partition("=")
                self.pauses[point] = float(seconds or 1)
            else:
                name, _, nth = item.partition("@")
                self.points[name] = int(nth or 1)

    @classmethod
    def from_env(cls) -> Faults:
        return cls(os.environ.get("BULDOZ_FAULT", ""), os.environ.get("BULDOZ_TEST_FAULTS") == "1")

    @property
    def store_faults(self) -> bool:
        return self.enabled and (self.renew_fail or self.pause > 0 or self.conflict_at > 0)

    def hit(self, point: str) -> None:
        """Crash point reached: SIGKILL self if it is armed for this occurrence."""
        if not self.enabled:
            return
        if point in self.pauses:
            time.sleep(self.pauses.pop(point))
        if point not in self.points:
            return
        with self._lock:
            self._hits[point] = self._hits.get(point, 0) + 1
            fire = self._hits[point] == self.points[point]
        if fire:
            os.kill(os.getpid(), signal.SIGKILL)
            time.sleep(60)  # never returns: the signal is delivered first

    def before_write(self) -> None:
        """Store write hook: ``store:pause`` (once) and ``store:412@n``."""
        with self._lock:
            self._writes += 1
            nth = self._writes
            pause, self.pause = self.pause, 0.0
        if pause:
            time.sleep(pause)
        if self.conflict_at and nth == self.conflict_at:
            raise Conflict(f"injected conflict on store write #{nth} (store:412@{self.conflict_at})")


faults = Faults.from_env()


class FaultyStore:
    """Store proxy applying the store faults of ``faults`` (test builds only)."""

    _WRITES = frozenset({"put_resource", "delete_resource", "append_journal", "update_journal"})

    def __init__(self, store: Any, hooks: Faults):
        self._store = store
        self._hooks = hooks

    def renew(self, lease: Any) -> Any:
        if self._hooks.renew_fail:
            raise LeaseLost("injected renew failure (store:renew_fail)")
        return self._store.renew(lease)

    def __getattr__(self, name: str) -> Any:
        target = getattr(self._store, name)
        if name not in self._WRITES:
            return target

        def write(*args: Any, **kwargs: Any) -> Any:
            self._hooks.before_write()
            return target(*args, **kwargs)

        return write
