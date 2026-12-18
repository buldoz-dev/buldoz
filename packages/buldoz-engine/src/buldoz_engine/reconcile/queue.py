"""The queue and scheduler interfaces of the reconciler (17 § Queue and
coalescing), with their local implementation.

``Queue``: ``send``, ``receive_group``, ``ack``, ``extend_visibility`` — the
semantics of an SQS FIFO queue with one message group per stack: a group's
messages are delivered in order, and not while an earlier batch of that
group is in flight (received, neither acked nor visible again); identical
messages within the deduplication window collapse. ``Scheduler``: ``at``,
plus ``fire_due`` (what EventBridge Scheduler does by itself).

``SQLiteQueue`` / ``SQLiteScheduler`` implement both on one SQLite database:
a file (``sqlite:<path>``, several processes share it) or ``:memory:`` (the
in-memory implementation of the conformance suite). Their time is the
``clock`` given (``FakeClock`` in tests). In AWS (M6.6): SQS FIFO and
EventBridge Scheduler behind the same interfaces.

The store serializes, the queue only economizes: losing its ordering or a
message never corrupts state (``resync`` converges)."""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .clock import iso, system_clock
from .triggers import dedup_id, group_id

__all__ = ["DEDUP_WINDOW", "Queue", "Received", "SQLiteQueue", "SQLiteScheduler", "Scheduler", "open_queue"]

DEDUP_WINDOW = 300.0  # seconds: SQS's 5-minute deduplication interval
MAX_BATCH = 10  # SQS ReceiveMessage maximum

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id TEXT NOT NULL,
    body TEXT NOT NULL,
    sent_at REAL NOT NULL,
    visible_at REAL NOT NULL,
    receipt TEXT,
    receive_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS messages_group ON messages (group_id, seq);
CREATE TABLE IF NOT EXISTS dedup (
    dedup_id TEXT PRIMARY KEY,
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS schedule (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE,
    at REAL NOT NULL,
    body TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Received:
    message: dict[str, Any]
    receipt: str
    group: str
    receive_count: int
    message_id: str


class Queue(Protocol):
    def send(self, message: Mapping[str, Any]) -> str | None:
        """Enqueue in the message's group; None when deduplicated."""
        ...

    def receive_group(self, max_messages: int = MAX_BATCH, visibility_timeout: float = 900.0) -> list[Received]:
        """Up to ``max_messages`` messages of one group, in order, now in
        flight for ``visibility_timeout`` seconds; [] if none is available."""
        ...

    def ack(self, receipts: Iterable[str]) -> None:
        """Delete received messages (a receipt superseded by a redelivery is ignored)."""
        ...

    def extend_visibility(self, receipts: Iterable[str], seconds: float) -> None:
        """Visible again ``seconds`` from now (0: at once)."""
        ...


class Scheduler(Protocol):
    def at(self, when: float, message: Mapping[str, Any], name: str | None = None) -> None:
        """Send ``message`` at ``when``. A named entry replaces the pending
        entry of that name (one ``resync`` schedule per stack)."""
        ...


class _Db:
    """One SQLite connection shared by the threads of a process (a lock),
    each operation one ``BEGIN IMMEDIATE`` transaction (processes sharing a
    file are serialized by SQLite)."""

    def __init__(self, path: str | Path):
        target = str(path)
        if target != ":memory:":
            Path(target).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(target, isolation_level=None, timeout=60.0, check_same_thread=False)
        self._lock = threading.RLock()
        with self.tx() as db:
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)

    @contextmanager
    def tx(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def close(self) -> None:
        with self._lock:
            self._db.close()


def _shared(path: str | Path, db: _Db | None) -> _Db:
    return db if db is not None else _Db(path)


class SQLiteQueue:
    def __init__(self, path: str | Path = ":memory:", *, clock: Callable[[], float] = system_clock,
                 dedup_window: float = DEDUP_WINDOW, db: _Db | None = None):
        self.clock = clock
        self.dedup_window = float(dedup_window)
        self._db = _shared(path, db)

    def send(self, message: Mapping[str, Any]) -> str | None:
        now = self.clock()
        digest = dedup_id(message)
        with self._db.tx() as db:
            db.execute("DELETE FROM dedup WHERE at <= ?", (now - self.dedup_window,))
            if db.execute("SELECT 1 FROM dedup WHERE dedup_id = ?", (digest,)).fetchone():
                return None
            db.execute("INSERT INTO dedup (dedup_id, at) VALUES (?, ?)", (digest, now))
            cursor = db.execute("INSERT INTO messages (group_id, body, sent_at, visible_at) VALUES (?, ?, ?, ?)",
                                (group_id(message), json.dumps(dict(message), sort_keys=True), now, now))
            return str(cursor.lastrowid)

    def receive_group(self, max_messages: int = MAX_BATCH, visibility_timeout: float = 900.0) -> list[Received]:
        if not 1 <= max_messages <= MAX_BATCH:
            raise ValueError(f"max_messages: 1…{MAX_BATCH}")
        now = self.clock()
        with self._db.tx() as db:
            row = db.execute(
                "SELECT group_id FROM messages WHERE visible_at <= ? AND group_id NOT IN "
                "(SELECT group_id FROM messages WHERE visible_at > ? AND receipt IS NOT NULL) ORDER BY seq LIMIT 1",
                (now, now)).fetchone()
            if row is None:
                return []
            group = row[0]
            rows = db.execute("SELECT seq, body, receive_count FROM messages WHERE group_id = ? ORDER BY seq LIMIT ?",
                              (group, max_messages)).fetchall()
            out = []
            for seq, body, count in rows:
                receipt = secrets.token_hex(12)
                db.execute("UPDATE messages SET receipt = ?, visible_at = ?, receive_count = ? WHERE seq = ?",
                           (receipt, now + visibility_timeout, count + 1, seq))
                out.append(Received(json.loads(body), receipt, group, count + 1, str(seq)))
            return out

    def ack(self, receipts: Iterable[str]) -> None:
        with self._db.tx() as db:
            for receipt in receipts:
                db.execute("DELETE FROM messages WHERE receipt = ?", (receipt,))

    def extend_visibility(self, receipts: Iterable[str], seconds: float) -> None:
        now = self.clock()
        with self._db.tx() as db:
            for receipt in receipts:
                db.execute("UPDATE messages SET visible_at = ? WHERE receipt = ?", (now + max(0.0, seconds), receipt))

    def messages(self) -> list[dict[str, Any]]:
        """Every message with its delivery state (tests, ``bdz reconcile``'s report)."""
        now = self.clock()
        with self._db.tx() as db:
            rows = db.execute("SELECT seq, group_id, body, visible_at, receipt, receive_count FROM messages "
                              "ORDER BY seq").fetchall()
        return [{"message_id": str(seq), "group": group, "message": json.loads(body),
                 "in_flight": receipt is not None and visible_at > now, "visible_at": visible_at,
                 "receive_count": count} for seq, group, body, visible_at, receipt, count in rows]

    def close(self) -> None:
        self._db.close()


class SQLiteScheduler:
    def __init__(self, path: str | Path = ":memory:", *, clock: Callable[[], float] = system_clock,
                 db: _Db | None = None):
        self.clock = clock
        self._db = _shared(path, db)

    def at(self, when: float, message: Mapping[str, Any], name: str | None = None) -> None:
        with self._db.tx() as db:
            if name is not None:
                db.execute("DELETE FROM schedule WHERE name = ?", (name,))
            db.execute("INSERT INTO schedule (name, at, body) VALUES (?, ?, ?)",
                       (name, float(when), json.dumps(dict(message), sort_keys=True)))

    def fire_due(self, queue: Queue) -> list[dict[str, Any]]:
        """Send every entry whose time has come (oldest first) and drop it;
        returns the messages sent (deduplicated ones included)."""
        now = self.clock()
        with self._db.tx() as db:
            rows = db.execute("SELECT id, body FROM schedule WHERE at <= ? ORDER BY at, id", (now,)).fetchall()
        fired = []
        for entry_id, body in rows:
            message = {**json.loads(body), "at": iso(now)}
            # sent, then dropped: a crash in between sends it again, and the
            # queue's deduplication collapses the copy (`at` is not in its id)
            queue.send(message)
            with self._db.tx() as db:
                db.execute("DELETE FROM schedule WHERE id = ?", (entry_id,))
            fired.append(message)
        return fired

    def entries(self) -> list[dict[str, Any]]:
        with self._db.tx() as db:
            rows = db.execute("SELECT name, at, body FROM schedule ORDER BY at, id").fetchall()
        return [{"name": name, "at": at, "message": json.loads(body)} for name, at, body in rows]

    def close(self) -> None:
        self._db.close()


def open_queue(url: str, *, clock: Callable[[], float] = system_clock) -> tuple[SQLiteQueue, SQLiteScheduler]:
    """``sqlite:<path>`` or ``memory:`` → the queue and the scheduler, on one database."""
    if url == "memory:":
        db = _Db(":memory:")
    elif url.startswith("sqlite:"):
        db = _Db(url.removeprefix("sqlite:"))
    else:
        raise ValueError(f"queue {url!r}: sqlite:<path> (SQS comes with the AWS runtime, M6.6)")
    return SQLiteQueue(clock=clock, db=db), SQLiteScheduler(clock=clock, db=db)
