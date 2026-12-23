"""``bdz state copy --to <url>``: a stack's state (or every stack's) into
another store that keeps the same store id (13, proposal;
docs/plan/fix-engine-followups.md).

What travels: the rows (tombstones included) with their ``row_version`` and
``content_version``, the export set with its version, the ``readers``
entries of the copied stacks (as producer), and ``meta`` — the store id, the
HMAC keys and the wrapped data keys, settings and event cursors — so the
copy is the same store for every marker, plan and encrypted field: nothing is
re-encrypted (associated data names the store id, stack and address, which
do not change). Runs and journal entries do not travel (history; a copy
refuses open entries anyway); leases are per store.

Rules (proposal):

- The target is **empty**: not initialised, or initialised with the source's
  store id (``bdz state init --store-id``) and holding no stack at all.
  Another store id or any data → refused.
- The source holds no open journal entry and no transitional row in the
  copied stacks (``bdz recover`` first), and no live lease: the copy takes an
  exclusive lease on each copied stack for its whole duration (renewed), so
  no apply runs meanwhile. The source is never written otherwise and never
  deleted.
- The target's ``meta`` carries ``copy: {status: "in_progress", …}`` from
  its first write until the copy is verified (read back: counts and content
  hashes per stack). A crashed copy leaves the target **partial and
  flagged**: every command refuses a store so flagged, and a new copy
  refuses it (it holds rows). Delete the target (SQLite file, S3 prefix) and
  copy again; the source is intact.
"""

from __future__ import annotations

import datetime as _dt
import os
import socket
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from buldoz_core import digest
from buldoz_store.api import Lease, NotFound, Store

from .execute import new_run_id
from .faults import faults

__all__ = ["CopyError", "CopyReport", "PartialCopy", "copy_state", "refuse_partial"]

# Settings that describe a store's own layout, not its content: the target keeps its own.
_LAYOUT_SETTINGS = ("shards", "history_generations", "snapshot_every", "snapshot_bytes")
# Rows that need `bdz recover` first (03 § Recover: transitional statuses).
_TRANSITIONAL = ("creating", "deleting", "moving")


class CopyError(Exception):
    """The copy is refused (nothing written to the target) or failed (the
    target is left partial and flagged; the message says what to do)."""


class PartialCopy(Exception):
    """The store is the target of a copy that did not finish."""


def refuse_partial(meta: Mapping[str, Any], url: str = "the store") -> None:
    """Every command refuses a store flagged by an unfinished ``state copy``:
    its rows are incomplete, so a plan would recreate what is missing."""
    copy = meta.get("copy") or {}
    if copy.get("status") == "in_progress":
        raise PartialCopy(
            f"{url} is the target of a `bdz state copy` that did not finish (run {copy.get('run_id')}, "
            f"started {copy.get('started_at')}): it is incomplete. Delete it (the SQLite file or the S3 prefix) "
            "and copy again; the source was not changed")


@dataclass
class CopyReport:
    store_id: str
    run_id: str
    to: str
    initialized: bool = False  # the copy created the target's meta
    stacks: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _now() -> str:
    return _dt.datetime.now(_dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _open_target(url: str) -> Store | None:
    """The target store, or None when it is not initialised (never auto-initialised)."""
    try:
        if url.startswith("s3://"):
            from buldoz_store.s3 import S3Store

            return S3Store.open(url)
        from buldoz_store.sqlite import SQLiteStore

        return SQLiteStore.open(Path(url.removeprefix("sqlite:")))
    except NotFound:
        return None


def _init_target(url: str, options: dict[str, Any], test_mode: bool) -> Store:
    if url.startswith("s3://"):
        from buldoz_store.s3 import S3Store

        return S3Store.init(url, options, test_mode=test_mode)
    from buldoz_store.sqlite import SQLiteStore

    path = Path(url.removeprefix("sqlite:"))
    path.parent.mkdir(parents=True, exist_ok=True)
    return SQLiteStore.init(path, options)


def _content(src_meta: Mapping[str, Any], dst_meta: Mapping[str, Any] | None) -> dict[str, Any]:
    """The target's meta: the source's (store id, keys, settings, cursors),
    with the target's own layout settings, and the higher of the two state
    versions (a target's layout may need its own: 03 § Migrations)."""
    settings = {k: v for k, v in (src_meta.get("settings") or {}).items() if k not in _LAYOUT_SETTINGS}
    settings.update({k: v for k, v in ((dst_meta or {}).get("settings") or {}).items() if k in _LAYOUT_SETTINGS})
    out = {k: v for k, v in src_meta.items() if k not in ("copy", "copied")}
    out["settings"] = settings
    versions = [int(m["state_version"]) for m in (src_meta, dst_meta or {}) if "state_version" in m]
    if versions:
        out["state_version"] = max(versions)
    return out


def _snapshot(store: Store, stack: str) -> dict[str, Any]:
    rows = store.list_resources(stack, include_gone=True)
    exports, version = store.get_exports(stack)
    return {
        "rows": [[r.address, r.row_version, r.content_version, r.data] for r in rows],
        "exports": [exports, version],
        "readers": store.list_readers(stack),
    }


def _summary(snap: Mapping[str, Any]) -> dict[str, Any]:
    rows = snap["rows"]
    exports, version = snap["exports"]
    return {"rows": len(rows), "tombstones": sum(1 for r in rows if r[3].get("status") == "gone"),
            "exports": len(exports), "exports_version": version,
            "readers": sum(len(v) for v in snap["readers"].values()), "hash": digest(snap)}


class _Leases:
    """Exclusive leases on the copied stacks of the source, renewed every
    TTL/3 between writes; a lost lease stops the copy."""

    def __init__(self, store: Store, stacks: list[str], holder: dict[str, Any], ttl: float):
        self.store, self.ttl = store, ttl
        self.leases: list[Lease] = []
        try:
            for stack in stacks:  # sorted: the same order as every other multi-stack acquisition
                self.leases.append(store.acquire(stack, "", "exclusive", holder, ttl))
        except BaseException:
            self.release()
            raise
        self.renewed = time.monotonic()

    def keep_alive(self) -> None:
        if time.monotonic() - self.renewed < self.ttl / 3:
            return
        try:
            self.leases = [self.store.renew(lease) for lease in self.leases]
        except Exception as exc:  # noqa: BLE001 - LeaseLost or an unavailable store: stop
            raise CopyError(f"the source lease was lost during the copy ({exc}): the target is partial") from None
        self.renewed = time.monotonic()

    def release(self) -> None:
        for lease in self.leases:
            try:
                self.store.release(lease)
            except Exception:  # noqa: BLE001 - expired: nothing to release
                pass
        self.leases = []


def copy_state(source: Store, to: str, *, stacks: list[str] | None = None, lease_ttl: float = 60.0,
               test_mode: bool = False) -> CopyReport:
    """Copy ``stacks`` (default: every stack of the source) from ``source``
    into the store at ``to`` (see the module docstring for the rules).
    ``test_mode``: an S3 target created by the copy skips the bucket
    encryption check (tests only). Raises ``CopyError`` (refused or failed),
    ``PartialCopy`` (the source is itself an unfinished copy), ``Locked`` (a
    lease is held on a copied stack: exit 5)."""
    src_meta, _ = source.meta()
    refuse_partial(src_meta, "the source")
    store_id = src_meta["store_id"]
    known = source.list_stacks()
    chosen = sorted(set(stacks)) if stacks else known
    missing = [s for s in chosen if s not in known]
    if missing:
        raise CopyError(f"the source has no stack {', '.join(missing)}")

    target = _open_target(to)
    try:
        dst_meta = None
        if target is not None:
            dst_meta, _ = target.meta()
            if dst_meta["store_id"] != store_id:
                raise CopyError(f"{to} is another store (id {dst_meta['store_id']}, the source is {store_id}): "
                                "copy into an empty location, or one initialised with "
                                f"`bdz state init --store-id {store_id}`")
            held = target.list_stacks() or [s for s in chosen if target.list_readers(s)]
            if held:
                hint = (" — a previous copy did not finish: delete the target and copy again"
                        if (dst_meta.get("copy") or {}).get("status") == "in_progress" else "")
                raise CopyError(f"{to} is not empty (stacks: {', '.join(held)}){hint}")

        run_id = new_run_id()
        report = CopyReport(store_id, run_id, to)
        holder = {"run_id": run_id, "host": socket.gethostname(), "pid": os.getpid(), "command": "state copy"}
        leases = _Leases(source, chosen, holder, lease_ttl)
        try:
            snaps: dict[str, dict[str, Any]] = {}
            for stack in chosen:
                blocked = [f"{e['address']} (journal entry {e['run_id']}#{e['seq']}, {e.get('status')})"
                           for e in source.open_journal(stack)]
                snap = _snapshot(source, stack)
                for address, _rv, _cv, data in snap["rows"]:
                    deposed = any(d.get("status") == "deleting" for d in data.get("deposed") or [])
                    if data.get("status") in _TRANSITIONAL or data.get("replacing") or deposed:
                        blocked.append(f"{address} ({data.get('status')})")
                if blocked:
                    raise CopyError(f"stack {stack} has interrupted operations: {'; '.join(sorted(set(blocked)))}. "
                                    f"Run `bdz recover -s {stack}` first")
                snaps[stack] = snap

            # ---- the target: flagged from its first write until verified
            marker = {"status": "in_progress", "run_id": run_id, "stacks": chosen, "started_at": _now()}
            if target is None:
                options = {"store_id": store_id, "encryption": src_meta.get("encryption") or {},
                           "settings": {k: v for k, v in (src_meta.get("settings") or {}).items()
                                        if k not in _LAYOUT_SETTINGS}}
                target = _init_target(to, options, test_mode)
                report.initialized = True
            dst_meta, version = target.meta()
            target.put_meta({**_content(src_meta, dst_meta), "copy": marker}, version)

            for stack in chosen:
                snap = snaps[stack]
                for address, rv, cv, data in snap["rows"]:
                    leases.keep_alive()
                    # fence 0: the target has no lease and no floor (it is new and flagged)
                    target.put_resource(stack, address, data, None, 0, versions=[rv, cv])
                    faults.hit("Y1")  # crash point: after a copied row (07 § Fault hooks)
                exports, exports_version = snap["exports"]
                if exports_version is not None:
                    target.put_exports(stack, exports, None, 0, version=exports_version)
                for consumer, entries in sorted(snap["readers"].items()):
                    target.put_readers(stack, consumer, entries)
                leases.keep_alive()

            # ---- verify: read everything back
            for stack in chosen:
                want, got = _summary(snaps[stack]), _summary(_snapshot(target, stack))
                if want != got:
                    raise CopyError(f"verification failed for stack {stack}: source {want}, target {got}; "
                                    "the target is partial: delete it and copy again")
                report.stacks[stack] = want

            # ---- done: the source's meta (read again: keys may have rotated) without the flag
            src_meta, _ = source.meta()
            dst_meta, version = target.meta()
            target.put_meta({**_content(src_meta, dst_meta),
                             "copied": {"run_id": run_id, "stacks": chosen, "at": _now()}}, version)
        finally:
            leases.release()
        return report
    finally:
        if target is not None:
            target.close()

