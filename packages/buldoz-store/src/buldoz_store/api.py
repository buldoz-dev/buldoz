"""State store contract (docs/specs/m0/04-state-store.md).

Every implementation (SQLite now, S3 next, Postgres later) provides
``Store``; the engine never knows which one it talks to. The conformance
suite drives implementations through ``store-rpc`` (rpc.py), whose method
names and parameters are exactly the methods below.

Conventions
-----------
- Rows, journal entries, runs, exports and readers are JSON objects the store
  mostly treats as opaque. The store reads only: ``pid``, ``status`` and
  ``move`` of rows; ``status`` of journal entries and runs; ``plan_hash`` of runs.
- ``expected_version=None`` means "must not exist" (create); an int means
  "must currently be at this version" (compare-and-set).
- ``fence`` is the integer of the caller's lease covering what it writes.
  A write is rejected with ``LeaseLost`` iff a *newer* exclusive acquisition
  (higher fence) covers the written address, even if that lease has since
  expired: the store keeps, per stack, a fence floor per subtree, raised by
  every exclusive acquisition (04 § Leases and fencing). Shared leases raise
  no floor; their holders do not write.
- The store does not check that the writer currently holds a live lease:
  engines acquire before writing and stop at their deadline; the floors only
  stop writers that a newer acquisition superseded.
- The store is not a policy layer: ``put_meta`` stores what it is given (e.g.
  a ``state_version``); refusing to *read* a newer version is ``open``'s job.
- Subtree coverage is segment-wise: ``""`` covers everything, ``net``
  covers ``net`` and ``net/vpc`` but not ``network``.
- Store time: lease grants and expiry use the store's clock, never the
  caller's (04 § Time).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

__all__ = [
    "SUPPORTED_STATE_VERSION",
    "Conflict",
    "Corrupt",
    "IllegalTransition",
    "Lease",
    "LeaseLost",
    "Locked",
    "NotFound",
    "Row",
    "Store",
    "StoreError",
    "Unavailable",
    "VersionTooNew",
    "check_doc_key",
    "covers",
    "doc_under",
    "new_dev_hmac_key",
    "overlaps",
    "RPC_METHODS",
    "ERRORS",
    "JOURNAL_TERMINAL",
    "JOURNAL_TRANSITIONS",
]

# Highest meta.state_version this code can read and write (03 § Migrations).
# 2: cached observations hide sensitive values below the top level (◆ DX
# audit E1, buldoz_engine.migrate); an engine of version 1 would write them
# in clear again, so it must not write a store version 2 has touched.
# 3: S3 shard chains may hold delta generations (◆ 12-22, 04 § S3 layout),
# which an engine of version 2 would take for whole shards; rows unchanged.
SUPPORTED_STATE_VERSION = 3


# --------------------------------------------------------------------------- errors


class StoreError(Exception):
    """Base of the closed error set (04 § Operations). ``code`` is the name
    used on the wire by store-rpc."""

    code = "StoreError"

    def __init__(self, message: str = "", **details: Any):
        super().__init__(message)
        self.details = details


class NotFound(StoreError):
    code = "NotFound"


class Conflict(StoreError):
    code = "Conflict"


class LeaseLost(StoreError):
    code = "LeaseLost"


class Locked(StoreError):
    """Another lease conflicts; ``details['holder']`` names it."""

    code = "Locked"


class IllegalTransition(StoreError):
    code = "IllegalTransition"


class Unavailable(StoreError):
    code = "Unavailable"


class VersionTooNew(StoreError):
    code = "VersionTooNew"


class Corrupt(StoreError):
    code = "Corrupt"


class Denied(StoreError):
    """The credentials in use may not do this (10: e.g. a write with only
    ``state_read`` credentials)."""

    code = "Denied"


ERRORS: dict[str, type[StoreError]] = {
    cls.code: cls
    for cls in (NotFound, Conflict, LeaseLost, Locked, IllegalTransition, Unavailable, VersionTooNew, Corrupt,
                Denied)
}


# --------------------------------------------------------------------------- types

JOURNAL_TERMINAL = frozenset({"done", "failed", "abandoned"})
# Allowed status transitions of a journal entry: only forward; a non-terminal
# entry may be re-patched in place (e.g. to record an LRO token or identifier).
JOURNAL_TRANSITIONS: dict[str, frozenset[str]] = {
    "intent": frozenset({"intent", "pending", "done", "failed", "abandoned"}),
    "pending": frozenset({"pending", "done", "failed", "abandoned"}),
    "done": frozenset(),
    "failed": frozenset(),
    "abandoned": frozenset(),
}


@dataclass(frozen=True)
class Row:
    stack: str
    address: str
    data: dict[str, Any]
    row_version: int
    content_version: int

    def to_wire(self) -> dict[str, Any]:
        return {
            "stack": self.stack,
            "address": self.address,
            "data": self.data,
            "row_version": self.row_version,
            "content_version": self.content_version,
        }


@dataclass(frozen=True)
class Lease:
    stack: str
    subtree: str
    mode: str  # "exclusive" | "shared"
    fence: int
    holder: dict[str, Any] = field(default_factory=dict)
    granted_at: float = 0.0  # store time, seconds since epoch
    ttl_s: float = 60.0

    def to_wire(self) -> dict[str, Any]:
        return {
            "stack": self.stack,
            "subtree": self.subtree,
            "mode": self.mode,
            "fence": self.fence,
            "holder": self.holder,
            "granted_at": self.granted_at,
            "ttl_s": self.ttl_s,
        }

    @classmethod
    def from_wire(cls, data: dict[str, Any]) -> Lease:
        return cls(**data)


def new_dev_hmac_key() -> dict[str, str]:
    """A random HMAC key for a store without store keys (no KEK, 15 §
    Prototype decisions): ``meta.dev_hmac_key = {key_id, key}``, the key in
    base64. Stored **in clear** in ``meta``: it keeps the HMACs of a store's
    rows, journal and plan files from being checked offline by someone who
    has only those, not by someone who can read ``meta`` (only a KEK does)."""
    import base64
    import os

    return {"key_id": "dev-" + os.urandom(4).hex(), "key": base64.b64encode(os.urandom(32)).decode()}


def covers(subtree: str, address: str) -> bool:
    """Segment-wise prefix: does ``subtree`` cover ``address``?"""
    return subtree == "" or address == subtree or address.startswith(subtree + "/")


def overlaps(a: str, b: str) -> bool:
    return covers(a, b) or covers(b, a)


# --------------------------------------------------------------------------- contract


class Store(Protocol):
    """The operations of 04 § Operations. Raises only ``StoreError`` subclasses."""

    # meta
    def meta(self) -> tuple[dict[str, Any], int]: ...
    def put_meta(self, meta: dict[str, Any], expected_version: int) -> int: ...
    def list_stacks(self) -> list[str]: ...

    # resources
    def list_resources(self, stack: str, subtree: str = "", include_gone: bool = False) -> list[Row]: ...
    def get_resource(self, stack: str, address: str) -> Row: ...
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
        """CAS write. ``row_version`` always increments; ``content_version``
        increments unless ``observation_only`` (03 § resources). ``versions``
        (creates only, ``bdz state copy``, proposal): the ``[row_version,
        content_version]`` the created row takes instead of ``[1, 1]``."""
        ...

    def delete_resource(self, stack: str, address: str, expected_version: int, fence: int) -> None: ...
    def find_by_pid(self, pid: str, include_gone: bool = False) -> list[Row]: ...
    def verify(self, stack: str | None = None) -> list[dict[str, Any]]:
        """Findings ``{code, message, stack, address?}``, one per row involved;
        codes: ``duplicate_pid``, ``moving_without_entry``,
        ``open_entry_of_finished_run`` (a run that ended ``finished``; a
        ``failed`` one may leave entries open for recover, 03)."""
        ...

    # journal
    def append_journal(self, entry: dict[str, Any], fence: int) -> int:
        """Create ``(entry.run_id, entry.seq)``; returns version 1. The run must
        exist and not be ``interrupted`` (else ``LeaseLost``)."""
        ...

    def get_journal(self, run_id: str, seq: int) -> tuple[dict[str, Any], int]: ...
    def update_journal(
        self, run_id: str, seq: int, patch: dict[str, Any], expected_version: int, fence: int,
        writer_run: str | None = None,
    ) -> int:
        """Fenced through ``writer_run`` (default: the entry's run): ``LeaseLost``
        if that run is ``interrupted``. Recover closes the entries of an
        interrupted run as its own run (03 § Recover)."""
        ...
    def open_journal(self, stack: str, subtree: str = "") -> list[dict[str, Any]]:
        """Non-terminal entries under ``subtree``, oldest run first, then by seq."""
        ...

    # leases
    def acquire(
        self, stack: str, subtree: str, mode: str, holder: dict[str, Any], ttl_s: float = 60.0
    ) -> Lease:
        """Atomic check-and-insert in the stack's lease record. Expired
        overlapping leases are taken over: removed, and their holder's run
        (``holder.run_id``) marked ``interrupted``. Every exclusive acquisition raises
        the fence floor of its subtree to its fence."""
        ...

    def renew(self, lease: Lease) -> Lease: ...
    def release(self, lease: Lease) -> None: ...

    # runs
    def begin_run(self, run: dict[str, Any]) -> None: ...
    def end_run(self, run_id: str, status: str, summary: dict[str, Any]) -> None: ...
    def get_run(self, run_id: str) -> dict[str, Any]: ...
    def find_run(self, plan_hash: str) -> dict[str, Any] | None: ...

    # exports / readers (16)
    def get_exports(self, stack: str) -> tuple[dict[str, Any], int | None]: ...
    def put_exports(
        self, stack: str, exports: dict[str, Any], expected_version: int | None, fence: int,
        version: int | None = None,
    ) -> int:
        """Whole export set of a stack; fenced against every floor of the stack.
        ``version`` (creates only, ``bdz state copy``, proposal): the created
        set's version instead of 1."""
        ...

    def put_readers(self, producer: str, consumer: str, entries: list[dict[str, Any]]) -> None: ...
    def list_readers(self, producer: str) -> dict[str, list[dict[str, Any]]]: ...

    # documents (◆ proposal, M6: the reconciler's records, 17 § State additions)
    def get_doc(self, key: str) -> tuple[dict[str, Any], int]:
        """A document and its version; ``NotFound`` if absent (or deleted)."""
        ...

    def put_doc(self, key: str, doc: dict[str, Any], expected_version: int | None) -> int:
        """CAS write of one document (``None``: must not exist); returns its
        new version. Unfenced: documents are not stack rows."""
        ...

    def delete_doc(self, key: str, expected_version: int) -> None: ...
    def list_docs(self, prefix: str) -> list[str]:
        """Keys of the documents under ``prefix`` (segment-wise), sorted."""
        ...

    def close(self) -> None: ...


# Methods exposed by store-rpc (PROTOCOL.md), in the order of 04 § Operations.
RPC_METHODS: tuple[str, ...] = (
    "methods",
    "init",
    "open",
    "meta",
    "put_meta",
    "list_stacks",
    "list_resources",
    "get_resource",
    "put_resource",
    "delete_resource",
    "find_by_pid",
    "verify",
    "append_journal",
    "get_journal",
    "update_journal",
    "open_journal",
    "acquire",
    "renew",
    "release",
    "begin_run",
    "end_run",
    "get_run",
    "find_run",
    "get_exports",
    "put_exports",
    "put_readers",
    "list_readers",
    "get_doc",
    "put_doc",
    "delete_doc",
    "list_docs",
)


_DOC_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9._:-]*"


def check_doc_key(key: str, *, prefix: bool = False) -> str:
    """A document key: ``/``-separated segments of ``[A-Za-z0-9._:-]``, each
    starting with a letter or digit (``reconcile/app/status``). A prefix may
    be empty (every document)."""
    import re

    if prefix and key == "":
        return key
    if not isinstance(key, str) or not re.fullmatch(rf"{_DOC_SEGMENT}(/{_DOC_SEGMENT})*", key):
        raise ValueError(f"document key {key!r}: segments of [A-Za-z0-9._:-] separated by '/'")
    return key


def doc_under(prefix: str, key: str) -> bool:
    """Segment-wise prefix of document keys (``covers`` for documents)."""
    return covers(prefix, key)


# --------------------------------------------------------------------------- read-only access

_WRITES = frozenset({
    "put_meta", "put_resource", "delete_resource", "append_journal", "update_journal", "acquire", "renew",
    "release", "begin_run", "end_run", "put_exports", "put_readers", "put_doc", "delete_doc",
})


class ReadOnlyStore:
    """A store seen with ``state_read`` credentials only (10 § Phases): reads
    pass through, every write raises ``Denied`` before reaching the backend.
    ``bdz plan`` runs against this view, so "a plan writes nothing" is a
    property of the code path, not a convention (CR-03)."""

    def __init__(self, store: Any):
        self._store = store

    def __getattr__(self, name: str) -> Any:
        if name in _WRITES:
            def denied(*args: Any, **kwargs: Any) -> Any:
                raise Denied(f"{name}: the store is open read-only (state_read credentials)")
            return denied
        return getattr(self._store, name)

    def close(self) -> None:
        self._store.close()

