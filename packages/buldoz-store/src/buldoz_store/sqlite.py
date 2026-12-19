"""SQLite state store (docs/specs/m0/04-state-store.md § SQLite layout).

One database file, WAL, ``synchronous=FULL``. Every write runs in a
``BEGIN IMMEDIATE`` transaction, so writers are serialized across processes
and each compare-and-set, fence check and lease-record update is atomic with
the write it guards. Values are stored as canonical JSON (JCS).

Group commit: the writes of one store object (the executor's threads share
it) go through one write connection; a write that arrives while a commit is
being made to disk waits, and those waiting writes then run one after the
other — each in its own savepoint, so a failed check undoes only that write —
in one transaction, committed (one fsync) by the last of them. A write call
returns only once the transaction holding it is committed. Per call this is
what one transaction per write gives (same checks, same order, durable on
return), with one fsync per batch instead of one per write.

The database file is created owner-only (``0600``) whatever the umask;
SQLite gives its ``-wal`` and ``-shm`` files the database file's mode
(04 § SQLite layout).
"""

from __future__ import annotations

import base64
import functools
import json
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from buldoz_core import canonicalize

from .api import (
    JOURNAL_TERMINAL,
    JOURNAL_TRANSITIONS,
    RPC_METHODS,
    SUPPORTED_STATE_VERSION,
    Conflict,
    Corrupt,
    IllegalTransition,
    Lease,
    LeaseLost,
    Locked,
    NotFound,
    Row,
    Unavailable,
    VersionTooNew,
    check_doc_key,
    covers,
    doc_under,
    new_dev_hmac_key,
    overlaps,
)

__all__ = ["SQLiteStore", "new_store_id"]

BUSY_TIMEOUT_S = 60.0  # how long a connection waits for another process's lock


def _enable_wal(db: sqlite3.Connection, timeout: float = BUSY_TIMEOUT_S) -> None:
    """``PRAGMA journal_mode=WAL``, waiting for other processes' locks.

    The switch from the rollback journal (a new, empty file) writes the
    database header. A connection that meets another's write lock there is
    answered ``SQLITE_BUSY`` at once, *without* its busy handler (SQLite's
    deadlock avoidance: the statement already holds a shared lock), so the
    connection ``timeout`` does not cover it: processes opening an empty
    store together (ST-01, ``auto_init``) saw "database is locked". Asked
    again, pausing (1 ms doubling to 100 ms), up to ``timeout``, like the
    busy handler would; a store already in WAL answers at once."""
    deadline = time.monotonic() + timeout
    pause = 0.001
    while True:
        try:
            db.execute("PRAGMA journal_mode=WAL").fetchall()
            return
        except sqlite3.OperationalError as exc:
            busy = (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
            if not busy or time.monotonic() >= deadline:
                raise
        time.sleep(pause)
        pause = min(pause * 2, 0.1)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    version INTEGER NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS resources (
    stack TEXT NOT NULL,
    address TEXT NOT NULL,
    pid TEXT,
    status TEXT,
    row_version INTEGER NOT NULL,
    content_version INTEGER NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (stack, address)
);
CREATE INDEX IF NOT EXISTS resources_pid ON resources (pid);
CREATE TABLE IF NOT EXISTS leases (
    stack TEXT PRIMARY KEY,
    fence_counter INTEGER NOT NULL,
    leases TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fence_floors (
    stack TEXT NOT NULL,
    subtree TEXT NOT NULL,
    floor INTEGER NOT NULL,
    PRIMARY KEY (stack, subtree)
);
CREATE TABLE IF NOT EXISTS journal (
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    stack TEXT NOT NULL,
    address TEXT NOT NULL,
    status TEXT NOT NULL,
    version INTEGER NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (run_id, seq)
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    stack TEXT NOT NULL,
    status TEXT NOT NULL,
    plan_hash TEXT,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS runs_plan_hash ON runs (plan_hash);
CREATE TABLE IF NOT EXISTS exports (
    stack TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS readers (
    producer TEXT NOT NULL,
    consumer TEXT NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (producer, consumer)
);
"""

# Documents (◆ proposal, M6): the table is created by the first put_doc, so
# reading documents never writes to a store (RC-21).
_DOCS_SCHEMA = """
CREATE TABLE IF NOT EXISTS docs (
    key TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    data TEXT NOT NULL
)
"""


def new_store_id() -> str:
    """Random 128-bit id, base32 lowercase, 26 characters (03 § meta)."""
    return base64.b32encode(os.urandom(16)).decode().rstrip("=").lower()


def _create_private(path: Path) -> None:
    """Create the database file ``0600`` (not the umask's mode) if it does not
    exist yet: state rows hold HMACs, encrypted fields and the store keys'
    wrapped forms. An existing file keeps its mode (the owner chose it)."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    os.close(fd)


def _dump(value: Any) -> str:
    return canonicalize(value).decode("utf-8")


class SQLiteStore:
    # Callers may share one object between threads (the executor's pool): one
    # connection per thread, writers serialized by SQLite (BEGIN IMMEDIATE).
    thread_safe = True

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.clock = clock
        # One connection per thread (the executor writes from a thread pool):
        # SQLite serializes the writers (BEGIN IMMEDIATE + busy timeout) and a
        # connection never sees another thread's open transaction.
        self._local = threading.local()
        self._connections: list[sqlite3.Connection] = []
        self._connections_lock = threading.Lock()
        # Group commit (module docstring): the write connection and its state.
        self._wdb: sqlite3.Connection | None = None
        self._cond = threading.Condition(threading.Lock())
        self._waiting = 0  # writes waiting for the commit in progress to end
        self._committing = False
        self._in_tx = False
        self._batch = 0  # number of the open (or last) write transaction
        self._committed = 0  # last batch whose COMMIT finished
        self._commit_errors: dict[int, BaseException] = {}
        _create_private(self.path)
        _enable_wal(self._db)

    @property
    def _db(self) -> sqlite3.Connection:
        db = getattr(self._local, "db", None)
        if db is None:
            db = sqlite3.connect(self.path, isolation_level=None, timeout=BUSY_TIMEOUT_S, check_same_thread=False)
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA secure_delete=ON")  # see _write_db
            self._local.db = db
            with self._connections_lock:
                self._connections.append(db)
        return db

    # ------------------------------------------------------------------ lifecycle

    @classmethod
    def init(
        cls, path: str | Path, options: dict[str, Any] | None = None, *, clock: Callable[[], float] = time.time
    ) -> SQLiteStore:
        """Create ``meta`` (``bdz state init``). ``Conflict`` if already initialized."""
        options = options or {}
        store = cls(path, clock=clock)
        try:
            store._init_meta(path, options)
        except BaseException:
            store.close()
            raise
        return store

    def _init_meta(self, path: str | Path, options: dict[str, Any]) -> None:
        store = self
        with store._tx() as db:
            db.executescript_in_tx(_SCHEMA)
            if db.execute("SELECT 1 FROM meta").fetchone():
                raise Conflict(f"store {path} is already initialized")
            meta = {
                "store_id": options.get("store_id") or new_store_id(),
                "state_version": SUPPORTED_STATE_VERSION,
                "created_at": store.clock(),
                "hmac_keys": [],
                "dev_hmac_key": new_dev_hmac_key(),
                "encryption": options.get("encryption", {"mode": "fields", "keys": []}),
                "settings": {"tombstone_retention_days": 30, **options.get("settings", {})},
            }
            db.execute("INSERT INTO meta (id, version, data) VALUES (1, 1, ?)", (_dump(meta),))

    @classmethod
    def open(
        cls, path: str | Path, *, auto_init: bool = False, clock: Callable[[], float] = time.time
    ) -> SQLiteStore:
        path = Path(path)
        initialized = path.exists() and cls._initialized(path)
        if not initialized:
            if not auto_init:
                raise NotFound(f"no initialized store at {path} (run `bdz state init`)")
            try:
                return cls.init(path, clock=clock)
            except Conflict:
                pass  # another process initialized it meanwhile: open it
        store = cls(path, clock=clock)
        meta, _ = store.meta()
        if meta.get("state_version", 0) > SUPPORTED_STATE_VERSION:
            store.close()
            raise VersionTooNew(
                f"store state_version {meta['state_version']} > supported {SUPPORTED_STATE_VERSION}; "
                "upgrade Buldoz"
            )
        return store

    @staticmethod
    def _initialized(path: Path) -> bool:
        db = sqlite3.connect(path, timeout=BUSY_TIMEOUT_S)
        try:
            row = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
            return bool(row) and db.execute("SELECT 1 FROM meta").fetchone() is not None
        finally:
            db.close()

    def close(self) -> None:
        with self._connections_lock:
            connections, self._connections = self._connections, []
        for db in connections:
            db.close()
        self._local = threading.local()
        self._wdb = None

    def _write_db(self) -> sqlite3.Connection:
        if self._wdb is None:
            db = sqlite3.connect(self.path, isolation_level=None, timeout=BUSY_TIMEOUT_S, check_same_thread=False)
            db.execute("PRAGMA synchronous=FULL")
            # 15 (◆ review of 12-18): what a write replaces or deletes is zeroed,
            # not left in free pages — a row re-scrubbed by a migration, or
            # resealed by `state rekey`, keeps no copy of the plaintext it held
            db.execute("PRAGMA secure_delete=ON")
            with self._connections_lock:
                self._connections.append(db)
            self._wdb = db
        return self._wdb

    @contextmanager
    def _tx(self) -> Iterator[_Tx]:
        """One write, atomic (a savepoint of the group's transaction), durable
        when the context exits (module docstring: group commit)."""
        cond = self._cond
        cond.acquire()
        try:
            if self._committing:  # join the next batch
                self._waiting += 1
                while self._committing:
                    cond.wait()
                self._waiting -= 1
            db = self._write_db()
            if not self._in_tx:
                db.execute("BEGIN IMMEDIATE")
                self._in_tx = True
                self._batch += 1
            batch = self._batch
            db.execute("SAVEPOINT write")
            failed: BaseException | None = None
            try:
                yield _Tx(db)
            except BaseException as exc:
                failed = exc
                db.execute("ROLLBACK TO write")
            db.execute("RELEASE write")
            if self._waiting == 0 and self._in_tx:
                self._commit(db, batch)  # last of the batch (or alone): commit it
            while self._committed < batch:
                cond.wait()
            error = self._commit_errors.get(batch)
        finally:
            cond.release()
        if failed is not None:
            raise failed
        if error is not None:
            raise error

    def _commit(self, db: sqlite3.Connection, batch: int) -> None:
        """COMMIT the open transaction with the lock released, so that writes
        arriving meanwhile queue up for the next batch. Called holding ``_cond``."""
        self._committing = True
        self._in_tx = False
        self._cond.release()
        error: BaseException | None = None
        try:
            db.execute("COMMIT")
        except BaseException as exc:  # every write of the batch fails with it
            error = exc
            try:
                db.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        finally:
            self._cond.acquire()
        if error is not None:
            self._commit_errors[batch] = error
        self._commit_errors.pop(batch - 64, None)
        self._committed = batch
        self._committing = False
        self._cond.notify_all()

    @contextmanager
    def _snapshot(self) -> Iterator[sqlite3.Connection]:
        """Consistent multi-statement read (WAL snapshot)."""
        self._db.execute("BEGIN")
        try:
            yield self._db
        finally:
            self._db.execute("COMMIT")

    # ------------------------------------------------------------------ meta

    def meta(self) -> tuple[dict[str, Any], int]:
        row = self._db.execute("SELECT data, version FROM meta WHERE id = 1").fetchone()
        if row is None:
            raise NotFound("store has no meta")
        return json.loads(row[0]), row[1]

    def put_meta(self, meta: dict[str, Any], expected_version: int) -> int:
        with self._tx() as db:
            row = db.execute("SELECT version FROM meta WHERE id = 1").fetchone()
            if row is None or row[0] != expected_version:
                raise Conflict("meta changed", current_version=row[0] if row else None)
            db.execute("UPDATE meta SET data = ?, version = ? WHERE id = 1", (_dump(meta), expected_version + 1))
            return expected_version + 1

    def list_stacks(self) -> list[str]:
        rows = self._db.execute(
            "SELECT stack FROM resources UNION SELECT stack FROM leases UNION SELECT stack FROM exports "
            "UNION SELECT stack FROM runs UNION SELECT stack FROM journal UNION SELECT producer FROM readers "
            "ORDER BY 1"
        ).fetchall()
        return [r[0] for r in rows]

    # ------------------------------------------------------------------ resources

    def list_resources(self, stack: str, subtree: str = "", include_gone: bool = False) -> list[Row]:
        with self._snapshot() as db:
            rows = db.execute(
                "SELECT address, data, row_version, content_version, status FROM resources "
                "WHERE stack = ? ORDER BY address",
                (stack,),
            ).fetchall()
        return [
            Row(stack, address, json.loads(data), rv, cv)
            for address, data, rv, cv, status in rows
            if covers(subtree, address) and (include_gone or status != "gone")
        ]

    def get_resource(self, stack: str, address: str) -> Row:
        row = self._db.execute(
            "SELECT data, row_version, content_version FROM resources WHERE stack = ? AND address = ?",
            (stack, address),
        ).fetchone()
        if row is None:
            raise NotFound(f"no row {stack}/{address}")
        return Row(stack, address, json.loads(row[0]), row[1], row[2])

    def put_resource(
        self,
        stack: str,
        address: str,
        data: dict[str, Any],
        expected_version: int | None,
        fence: int,
        observation_only: bool = False,
        versions: list[int] | None = None,
    ) -> Row:
        initial = _initial_versions(expected_version, versions)
        with self._tx() as db:
            db.check_fence(stack, address, fence)
            current = db.execute(
                "SELECT row_version, content_version FROM resources WHERE stack = ? AND address = ?",
                (stack, address),
            ).fetchone()
            if expected_version is None:
                if current is not None:
                    raise Conflict(f"row {stack}/{address} exists", current_version=current[0])
                rv, cv = initial
                db.execute(
                    "INSERT INTO resources (stack, address, pid, status, row_version, content_version, data) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (stack, address, data.get("pid"), data.get("status"), rv, cv, _dump(data)),
                )
            else:
                if current is None or current[0] != expected_version:
                    raise Conflict(
                        f"row {stack}/{address} is not at version {expected_version}",
                        current_version=current[0] if current else None,
                    )
                rv = current[0] + 1
                cv = current[1] if observation_only else current[1] + 1
                db.execute(
                    "UPDATE resources SET pid = ?, status = ?, row_version = ?, content_version = ?, data = ? "
                    "WHERE stack = ? AND address = ?",
                    (data.get("pid"), data.get("status"), rv, cv, _dump(data), stack, address),
                )
        return Row(stack, address, data, rv, cv)

    def delete_resource(self, stack: str, address: str, expected_version: int, fence: int) -> None:
        with self._tx() as db:
            db.check_fence(stack, address, fence)
            current = db.execute(
                "SELECT row_version FROM resources WHERE stack = ? AND address = ?", (stack, address)
            ).fetchone()
            if current is None or current[0] != expected_version:
                raise Conflict(
                    f"row {stack}/{address} is not at version {expected_version}",
                    current_version=current[0] if current else None,
                )
            db.execute("DELETE FROM resources WHERE stack = ? AND address = ?", (stack, address))

    def find_by_pid(self, pid: str, include_gone: bool = False) -> list[Row]:
        rows = self._db.execute(
            "SELECT stack, address, data, row_version, content_version, status FROM resources "
            "WHERE pid = ? ORDER BY stack, address",
            (pid,),
        ).fetchall()
        return [
            Row(s, a, json.loads(d), rv, cv) for s, a, d, rv, cv, status in rows if include_gone or status != "gone"
        ]

    def verify(self, stack: str | None = None) -> list[dict[str, Any]]:
        findings: list[dict[str, Any]] = []
        with self._snapshot() as db:
            live = db.execute(
                "SELECT stack, address, pid, status, data FROM resources "
                "WHERE pid IS NOT NULL AND status IS NOT 'gone' ORDER BY pid, stack, address"
            ).fetchall()
            by_pid: dict[str, list[tuple]] = {}
            for row in live:
                by_pid.setdefault(row[2], []).append(row)
            for pid, rows in by_pid.items():
                if len(rows) < 2 or _is_move_pair(rows):
                    continue
                for s, a, *_ in rows:
                    if stack is None or s == stack:
                        findings.append(
                            {
                                "code": "duplicate_pid",
                                "message": f"pid {pid} is claimed by {len(rows)} live rows",
                                "stack": s,
                                "address": a,
                            }
                        )
            for s, a, data in db.execute(
                "SELECT stack, address, data FROM resources WHERE status = 'moving'"
            ).fetchall():
                if stack is not None and s != stack:
                    continue
                move = json.loads(data).get("move") or {}
                entry = db.execute(
                    "SELECT status FROM journal WHERE run_id = ? AND seq = ?", (move.get("run_id"), move.get("seq"))
                ).fetchone()
                if entry is None or entry[0] in JOURNAL_TERMINAL:
                    findings.append(
                        {
                            "code": "moving_without_entry",
                            "message": "row is moving but its move journal entry is missing or closed",
                            "stack": s,
                            "address": a,
                        }
                    )
            # Only a run that *finished* cannot have left an entry open: a failed one
            # may on purpose (an aborted run, a create whose outcome is unknown: 03 §
            # Write protocol), for the next recover.
            for run_id, seq, s, a in db.execute(
                "SELECT j.run_id, j.seq, j.stack, j.address FROM journal j JOIN runs r ON r.run_id = j.run_id "
                "WHERE j.status IN ('intent', 'pending') AND r.status = 'finished'"
            ).fetchall():
                if stack is None or s == stack:
                    findings.append(
                        {
                            "code": "open_entry_of_finished_run",
                            "message": f"journal entry {run_id}#{seq} is open but its run ended",
                            "stack": s,
                            "address": a,
                        }
                    )
        return findings

    # ------------------------------------------------------------------ journal

    def append_journal(self, entry: dict[str, Any], fence: int) -> int:
        for key in ("run_id", "seq", "stack", "address"):
            if key not in entry:
                raise ValueError(f"journal entry needs {key!r}")
        status = entry.setdefault("status", "intent")
        with self._tx() as db:
            db.check_run_alive(entry["run_id"])
            db.check_fence(entry["stack"], entry["address"], fence)
            exists = db.execute(
                "SELECT 1 FROM journal WHERE run_id = ? AND seq = ?", (entry["run_id"], entry["seq"])
            ).fetchone()
            if exists:
                raise Conflict(f"journal entry {entry['run_id']}#{entry['seq']} exists")
            db.execute(
                "INSERT INTO journal (run_id, seq, stack, address, status, version, data) VALUES (?, ?, ?, ?, ?, 1, ?)",
                (entry["run_id"], entry["seq"], entry["stack"], entry["address"], status, _dump(entry)),
            )
        return 1

    def get_journal(self, run_id: str, seq: int) -> tuple[dict[str, Any], int]:
        row = self._db.execute(
            "SELECT data, version FROM journal WHERE run_id = ? AND seq = ?", (run_id, seq)
        ).fetchone()
        if row is None:
            raise NotFound(f"no journal entry {run_id}#{seq}")
        return json.loads(row[0]), row[1]

    def update_journal(
        self, run_id: str, seq: int, patch: dict[str, Any], expected_version: int, fence: int,
        writer_run: str | None = None,
    ) -> int:
        with self._tx() as db:
            row = db.execute(
                "SELECT data, version, status FROM journal WHERE run_id = ? AND seq = ?", (run_id, seq)
            ).fetchone()
            if row is None:
                raise NotFound(f"no journal entry {run_id}#{seq}")
            data, version, status = json.loads(row[0]), row[1], row[2]
            if version != expected_version:
                raise Conflict(f"journal entry {run_id}#{seq} is at version {version}", current_version=version)
            new_status = patch.get("status", status)
            if new_status not in JOURNAL_TRANSITIONS.get(status, frozenset()):
                raise IllegalTransition(f"journal entry {run_id}#{seq}: {status} -> {new_status} is not allowed")
            db.check_run_alive(writer_run or run_id)
            db.check_fence(data["stack"], data["address"], fence)
            data.update(patch)
            data["status"] = new_status
            db.execute(
                "UPDATE journal SET data = ?, status = ?, version = ? WHERE run_id = ? AND seq = ?",
                (_dump(data), new_status, version + 1, run_id, seq),
            )
            return version + 1

    def open_journal(self, stack: str, subtree: str = "") -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT address, data FROM journal WHERE stack = ? AND status IN ('intent', 'pending') "
            "ORDER BY run_id, seq",
            (stack,),
        ).fetchall()
        return [json.loads(data) for address, data in rows if covers(subtree, address)]

    # ------------------------------------------------------------------ leases

    def acquire(
        self, stack: str, subtree: str, mode: str, holder: dict[str, Any], ttl_s: float = 60.0
    ) -> Lease:
        if mode not in ("exclusive", "shared"):
            raise ValueError(f"lease mode {mode!r}")
        with self._tx() as db:
            now = self.clock()
            counter, leases = db.lease_record(stack)
            alive, expired = [], []
            for lease in leases:
                (expired if lease.granted_at + lease.ttl_s <= now else alive).append(lease)
            for lease in alive:
                if overlaps(lease.subtree, subtree) and "exclusive" in (mode, lease.mode):
                    raise Locked(
                        f"{stack}/{lease.subtree or '*'} is held by run {lease.holder.get('run_id')}",
                        holder=lease.holder,
                        subtree=lease.subtree,
                        mode=lease.mode,
                    )
            kept = list(alive)
            for lease in expired:
                if not overlaps(lease.subtree, subtree):
                    # not taken over: it stays (its holder may still renew it)
                    # until an overlapping acquisition takes it over
                    kept.append(lease)
                elif lease.holder.get("run_id"):
                    # Taking over an expired overlapping lease: its run can no
                    # longer append to the journal (04 § Fences in the data).
                    db.execute(
                        "UPDATE runs SET status = 'interrupted' WHERE run_id = ? AND status = 'running'",
                        (lease.holder["run_id"],),
                    )
            counter += 1
            lease = Lease(stack, subtree, mode, counter, dict(holder), now, float(ttl_s))
            db.save_lease_record(stack, counter, [*kept, lease])
            if mode == "exclusive":
                db.execute(
                    "INSERT INTO fence_floors (stack, subtree, floor) VALUES (?, ?, ?) "
                    "ON CONFLICT (stack, subtree) DO UPDATE SET floor = MAX(floor, excluded.floor)",
                    (stack, subtree, counter),
                )
        return lease

    def renew(self, lease: Lease) -> Lease:
        with self._tx() as db:
            counter, leases = db.lease_record(lease.stack)
            for i, current in enumerate(leases):
                if current.fence == lease.fence and current.subtree == lease.subtree:
                    renewed = Lease(
                        current.stack, current.subtree, current.mode, current.fence,
                        current.holder, self.clock(), current.ttl_s,
                    )
                    leases[i] = renewed
                    db.save_lease_record(lease.stack, counter, leases)
                    return renewed
        raise LeaseLost(f"lease {lease.stack}/{lease.subtree or '*'} #{lease.fence} is gone")

    def release(self, lease: Lease) -> None:
        with self._tx() as db:
            counter, leases = db.lease_record(lease.stack)
            kept = [x for x in leases if not (x.fence == lease.fence and x.subtree == lease.subtree)]
            if len(kept) == len(leases):
                raise LeaseLost(f"lease {lease.stack}/{lease.subtree or '*'} #{lease.fence} is gone")
            db.save_lease_record(lease.stack, counter, kept)

    # ------------------------------------------------------------------ runs

    def begin_run(self, run: dict[str, Any]) -> None:
        run = {"status": "running", **run}
        with self._tx() as db:
            if db.execute("SELECT 1 FROM runs WHERE run_id = ?", (run["run_id"],)).fetchone():
                raise Conflict(f"run {run['run_id']} exists")
            db.execute(
                "INSERT INTO runs (run_id, stack, status, plan_hash, data) VALUES (?, ?, ?, ?, ?)",
                (run["run_id"], run["stack"], run["status"], run.get("plan_hash"), _dump(run)),
            )

    def end_run(self, run_id: str, status: str, summary: dict[str, Any]) -> None:
        with self._tx() as db:
            row = db.execute("SELECT data FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                raise NotFound(f"no run {run_id}")
            run = json.loads(row[0])
            run.update(status=status, summary=summary, finished_at=self.clock())
            db.execute("UPDATE runs SET status = ?, data = ? WHERE run_id = ?", (status, _dump(run), run_id))

    def get_run(self, run_id: str) -> dict[str, Any]:
        row = self._db.execute("SELECT data, status FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise NotFound(f"no run {run_id}")
        run = json.loads(row[0])
        run["status"] = row[1]  # may have been set to interrupted by a takeover
        return run

    def find_run(self, plan_hash: str) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT run_id FROM runs WHERE plan_hash = ? ORDER BY run_id DESC LIMIT 1", (plan_hash,)
        ).fetchone()
        return self.get_run(row[0]) if row else None

    # ------------------------------------------------------------------ exports / readers

    def get_exports(self, stack: str) -> tuple[dict[str, Any], int | None]:
        row = self._db.execute("SELECT data, version FROM exports WHERE stack = ?", (stack,)).fetchone()
        return (json.loads(row[0]), row[1]) if row else ({}, None)

    def put_exports(
        self, stack: str, exports: dict[str, Any], expected_version: int | None, fence: int,
        version: int | None = None,
    ) -> int:
        _initial_export_version(expected_version, version)
        with self._tx() as db:
            # Exports need the whole-stack lease: any newer acquisition in the
            # stack supersedes the writer.
            top = db.execute("SELECT MAX(floor) FROM fence_floors WHERE stack = ?", (stack,)).fetchone()[0]
            if top is not None and top > fence:
                raise LeaseLost(f"a newer lease (fence {top}) exists in stack {stack}")
            row = db.execute("SELECT version FROM exports WHERE stack = ?", (stack,)).fetchone()
            current = row[0] if row else None
            if current != expected_version:
                raise Conflict(f"exports of {stack} are at version {current}", current_version=current)
            version = version if version is not None else (current or 0) + 1
            db.execute(
                "INSERT INTO exports (stack, version, data) VALUES (?, ?, ?) "
                "ON CONFLICT (stack) DO UPDATE SET version = excluded.version, data = excluded.data",
                (stack, version, _dump(exports)),
            )
            return version

    def put_readers(self, producer: str, consumer: str, entries: list[dict[str, Any]]) -> None:
        with self._tx() as db:
            if entries:
                db.execute(
                    "INSERT INTO readers (producer, consumer, data) VALUES (?, ?, ?) "
                    "ON CONFLICT (producer, consumer) DO UPDATE SET data = excluded.data",
                    (producer, consumer, _dump(entries)),
                )
            else:
                db.execute("DELETE FROM readers WHERE producer = ? AND consumer = ?", (producer, consumer))

    def list_readers(self, producer: str) -> dict[str, list[dict[str, Any]]]:
        rows = self._db.execute(
            "SELECT consumer, data FROM readers WHERE producer = ? ORDER BY consumer", (producer,)
        ).fetchall()
        return {consumer: json.loads(data) for consumer, data in rows}

    # ------------------------------------------------------------------ documents (◆ proposal, M6)

    def _docs_exist(self) -> bool:
        return self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'docs'").fetchone() is not None

    def get_doc(self, key: str) -> tuple[dict[str, Any], int]:
        check_doc_key(key)
        row = self._db.execute("SELECT data, version FROM docs WHERE key = ?", (key,)).fetchone() \
            if self._docs_exist() else None
        if row is None:
            raise NotFound(f"no document {key}")
        return json.loads(row[0]), row[1]

    def put_doc(self, key: str, doc: dict[str, Any], expected_version: int | None) -> int:
        check_doc_key(key)
        if not isinstance(doc, dict):
            raise ValueError("a document is a JSON object")
        with self._tx() as db:
            db.execute(_DOCS_SCHEMA)
            row = db.execute("SELECT version FROM docs WHERE key = ?", (key,)).fetchone()
            current = row[0] if row else None
            if current != expected_version:
                raise Conflict(f"document {key} is at version {current}", current_version=current)
            version = (current or 0) + 1
            db.execute("INSERT INTO docs (key, version, data) VALUES (?, ?, ?) ON CONFLICT (key) DO UPDATE "
                       "SET version = excluded.version, data = excluded.data", (key, version, _dump(doc)))
            return version

    def delete_doc(self, key: str, expected_version: int) -> None:
        check_doc_key(key)
        with self._tx() as db:
            db.execute(_DOCS_SCHEMA)
            row = db.execute("SELECT version FROM docs WHERE key = ?", (key,)).fetchone()
            if row is None or row[0] != expected_version:
                raise Conflict(f"document {key} is not at version {expected_version}",
                               current_version=row[0] if row else None)
            db.execute("DELETE FROM docs WHERE key = ?", (key,))

    def list_docs(self, prefix: str) -> list[str]:
        check_doc_key(prefix, prefix=True)
        if not self._docs_exist():
            return []
        keys = self._db.execute("SELECT key FROM docs ORDER BY key").fetchall()
        return [k for (k,) in keys if doc_under(prefix, k)]

    # ------------------------------------------------------------------ test support

    def raw_put_resource(self, stack: str, address: str, data: dict[str, Any]) -> Row:
        """Test-only: write a row bypassing CAS and fences."""
        with self._tx() as db:
            current = db.execute(
                "SELECT row_version, content_version FROM resources WHERE stack = ? AND address = ?",
                (stack, address),
            ).fetchone()
            rv, cv = (current[0] + 1, current[1] + 1) if current else (1, 1)
            db.execute(
                "INSERT INTO resources (stack, address, pid, status, row_version, content_version, data) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (stack, address) DO UPDATE SET pid = excluded.pid, "
                "status = excluded.status, row_version = excluded.row_version, "
                "content_version = excluded.content_version, data = excluded.data",
                (stack, address, data.get("pid"), data.get("status"), rv, cv, _dump(data)),
            )
        return Row(stack, address, data, rv, cv)


def _store_errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    """SQLite's own errors as store errors (04 § Operations: a closed set):
    a busy timeout, a full disk or an I/O error is ``Unavailable`` (the
    executor aborts the run, entries stay open for recover), anything else
    from SQLite ``Corrupt``. Never a raw ``sqlite3`` exception, which callers
    would take for an ordinary failure."""
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            raise Unavailable(f"sqlite: {exc}") from exc
        except sqlite3.Error as exc:
            raise Corrupt(f"sqlite: {exc}") from exc
    return wrapper


def _initial_versions(expected_version: int | None, versions: list[int] | None) -> tuple[int, int]:
    """``versions`` (``bdz state copy``, proposal): the ``[row_version,
    content_version]`` a created row takes instead of ``[1, 1]``, so a copy
    keeps the versions plans pin (08 § Preconditions). Creates only."""
    if versions is None:
        return 1, 1
    if expected_version is not None:
        raise ValueError("versions: only for a create (expected_version null)")
    rv, cv = (int(v) for v in versions)
    if rv < 1 or not 1 <= cv <= rv:
        raise ValueError(f"versions {list(versions)}: need 1 <= content_version <= row_version")
    return rv, cv


def _initial_export_version(expected_version: int | None, version: int | None) -> None:
    """``version`` (``bdz state copy``, proposal): the version of a created
    export set instead of 1. Creates only."""
    if version is None:
        return
    if expected_version is not None:
        raise ValueError("version: only when the stack has no export set yet (expected_version null)")
    if int(version) < 1:
        raise ValueError(f"version {version}: must be >= 1")


def _is_move_pair(rows: list[tuple]) -> bool:
    """A moving row and the row its ``move`` names share a pid legitimately."""
    if len(rows) != 2:
        return False
    for a, b in (rows, rows[::-1]):
        if a[3] == "moving":
            move = json.loads(a[4]).get("move") or {}
            if (move.get("to_stack"), move.get("to_address")) == (b[0], b[1]):
                return True
    return False


class _Tx:
    """Helpers available inside a write transaction."""

    def __init__(self, db: sqlite3.Connection):
        self._db = db

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        return self._db.execute(sql, params)

    def executescript_in_tx(self, script: str) -> None:
        for statement in script.split(";"):
            if statement.strip():
                self._db.execute(statement)

    def check_fence(self, stack: str, address: str, fence: int) -> None:
        for subtree, floor in self._db.execute(
            "SELECT subtree, floor FROM fence_floors WHERE stack = ?", (stack,)
        ).fetchall():
            if floor > fence and covers(subtree, address):
                raise LeaseLost(
                    f"a newer lease (fence {floor} on {stack}/{subtree or '*'}) covers {address}",
                    floor=floor,
                )

    def check_run_alive(self, run_id: str) -> None:
        row = self._db.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise NotFound(f"no run {run_id} (begin_run first)")
        if row[0] == "interrupted":
            raise LeaseLost(f"run {run_id} was interrupted by a lease takeover")

    def lease_record(self, stack: str) -> tuple[int, list[Lease]]:
        row = self._db.execute("SELECT fence_counter, leases FROM leases WHERE stack = ?", (stack,)).fetchone()
        if row is None:
            return 0, []
        return row[0], [Lease.from_wire(x) for x in json.loads(row[1])]

    def save_lease_record(self, stack: str, counter: int, leases: list[Lease]) -> None:
        self._db.execute(
            "INSERT INTO leases (stack, fence_counter, leases) VALUES (?, ?, ?) "
            "ON CONFLICT (stack) DO UPDATE SET fence_counter = excluded.fence_counter, leases = excluded.leases",
            (stack, counter, _dump([x.to_wire() for x in leases])),
        )


for _name in (*RPC_METHODS, "raw_put_resource"):
    _attr = SQLiteStore.__dict__.get(_name)
    if isinstance(_attr, classmethod):
        setattr(SQLiteStore, _name, classmethod(_store_errors(_attr.__func__)))
    elif callable(_attr):
        setattr(SQLiteStore, _name, _store_errors(_attr))
del _name, _attr
