"""Moves between stacks (14, build-order step 15): helpers shared by the
planner, the executor and recover.

- ``acquire_ordered``: the leases of a run, sorted by ``(stack, subtree)`` and
  acquired in that order; on ``Locked`` every lease held is released, the run
  backs off with jitter and retries until ``lock_timeout`` (14 § Locking: no
  hold-and-wait, so opposite moves cannot deadlock).
- ``move_refusal``: the preconditions of 14 § Preconditions, as a reason
  string (``None``: the move is allowed).
- ``moved_dest_row``: the destination row of X4, built from the source row.
- ``purge_tombstones``: tombstone retention (03 § resources), keeping a
  ``moved`` tombstone while its chain of moves ends in a live row (14 § After
  the move).
"""

from __future__ import annotations

import datetime as _dt
import random
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from buldoz_core.hashing import digest
from buldoz_store.api import Lease, Locked, NotFound, Store, covers

__all__ = [
    "LIVE",
    "acquire_ordered",
    "chain_end",
    "child_of",
    "move_refusal",
    "moved_dest_row",
    "purge_tombstones",
    "rewrite_tag_list",
    "source_wants",
]

LIVE = ("live", "partial", "tainted")


# --------------------------------------------------------------------------- leases


def acquire_ordered(store: Store, wants: Iterable[tuple[str, str]], holder: Mapping[str, Any], *,
                    ttl: float, lock_timeout: float, sleep: Callable[[float], None] = time.sleep,
                    clock: Callable[[], float] = time.monotonic) -> tuple[list[Lease], float]:
    """Exclusive leases on every ``(stack, subtree)`` of ``wants``, acquired in
    bytewise ``(stack, subtree)`` order. A want covered by another want of the
    same stack is dropped (a move within the stack whose source lies under the
    run's own subtree). On ``Locked``: release everything, back off with jitter,
    start over — until ``lock_timeout`` seconds, then ``Locked`` is raised.
    Returns the leases and ``clock()`` read before the successful attempt
    (lease deadlines count from it, 04 § Time)."""
    ordered = _minimal(wants)
    deadline = time.monotonic() + max(lock_timeout, 0.0)
    pause = 0.02
    while True:
        held: list[Lease] = []
        attempt = clock()
        try:
            for stack, subtree in ordered:
                held.append(store.acquire(stack, subtree, "exclusive", dict(holder), ttl))
            return held, attempt
        except Locked:
            for lease in held:  # no hold-and-wait
                try:
                    store.release(lease)
                except Exception:  # noqa: BLE001 - expired meanwhile: nothing to release
                    pass
            if time.monotonic() + pause > deadline:
                raise
            sleep(pause * (0.5 + random.random()))
            pause = min(pause * 1.6, 0.5)


def _minimal(wants: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    unique = sorted(set(wants), key=lambda w: (w[0].encode(), w[1].encode()))
    out = []
    for stack, subtree in unique:
        if any(s == stack and t != subtree and covers(t, subtree) for s, t in unique):
            continue
        out.append((stack, subtree))
    return out


def source_wants(actions: Iterable[Mapping[str, Any]], stack: str) -> list[tuple[str, str]]:
    """Leases a plan's moves need beyond its own subtrees: each source address
    of another stack (14 § Locking: subtree = the exact address)."""
    out = []
    for action in actions:
        if action.get("kind") == "move":
            src = action["from"]
            if src.get("stack", stack) != stack:
                out.append((src["stack"], src["address"]))
    return out


# --------------------------------------------------------------------------- refusals


def move_refusal(*, source: Mapping[str, Any], src_stack: str, src_address: str, node: Mapping[str, Any],
                 entry: Mapping[str, Any], backends: Mapping[str, Mapping[str, Any]],
                 source_rows: Mapping[str, Mapping[str, Any]], claimed: set[tuple[str, str]],
                 stack: str) -> str | None:
    """14 § Preconditions. ``source``: the source row's data. ``source_rows``:
    the rows of the source stack by address (children checks). ``claimed``:
    every ``(stack, address)`` some node of this plan moves. ``backends``: the
    configured instances ``{id: {kind, config}}``."""
    status = source.get("status")
    if status in ("creating", "deleting", "moving"):
        return (f"its source {src_stack}/{src_address} is {status} (open journal entry): run `bdz recover` "
                f"on stack {src_stack} first")
    if status in ("partial", "tainted"):
        return f"its source {src_stack}/{src_address} is {status}: finish or replace it in stack {src_stack} first"
    if source.get("deposed"):
        return f"its source {src_stack}/{src_address} still has old objects to delete: apply stack {src_stack} first"
    if source.get("type") != node["type"]:
        return (f"its source {src_stack}/{src_address} is a {source.get('type')}, not a {node['type']}: "
                "a different type is not a move")
    src_backend = backends.get(source.get("backend") or "")
    dst_backend = backends.get(node["backend"])
    if src_backend is None:
        return (f"the backend {source.get('backend')} of its source {src_stack}/{src_address} is not configured "
                "(pass it in `backends=`)")
    if dst_backend is not None and (src_backend.get("kind") != dst_backend.get("kind")
                                    or digest(dict(src_backend.get("config") or {}))
                                    != digest(dict(dst_backend.get("config") or {}))):
        return (f"its source {src_stack}/{src_address} lives on backend {source.get('backend')} with another "
                "kind or configuration (account, region…): that is a replace, not a move")
    own = entry.get("ownership") or {}
    if own.get("strategy") == "marker":
        field = (own.get("marker_property") or own.get("marker_field") or [None])[0]
        create_only = {p[0] for p in entry.get("create_only") or [] if p}
        if field and field in create_only:
            return f"its ownership marker lives in the create-only field {field}: rewriting it would replace it"
        # X3 rewrites tag markers only (no fake or M2 type has a property marker yet)
        return f"its ownership marker lives in the property {field}: rewriting it is not implemented yet"
    # exclusive collections: every child row of the parent must move with it
    # (only between stacks: within one, the children stay in the parent's stack)
    if src_stack != stack:
        missing = []
        for collection in (entry.get("collections") or {}).values():
            if collection.get("mode") != "exclusive":
                continue
            prop = (collection.get("parent_property") or [None])[0]
            for address, data in sorted(source_rows.items()):
                if (data.get("status") in LIVE and data.get("type") == collection.get("child")
                        and child_of(data, prop, source) and (src_stack, address) not in claimed):
                    missing.append(address)
        if missing:
            return ("it has exclusive collections and these child rows of "
                    f"{src_stack}/{src_address} are not moved with it: {', '.join(sorted(set(missing)))}")
    # a parent_exclusive child moves to another stack only with its parent
    if own.get("strategy") == "parent_exclusive" and src_stack != stack:
        link = own.get("parent") or {}
        prop = (link.get("ref_property") or [None])[0]
        parent = next((a for a, d in sorted(source_rows.items()) if d.get("status") in LIVE
                       and d.get("type") == link.get("type") and child_of(source, prop, d)), None)
        if parent is not None and (src_stack, parent) not in claimed:
            return (f"it is a child of {src_stack}/{parent}, which stays in stack {src_stack}: that stack would "
                    "delete it as an extra child; move the parent with it")
    return None


def child_of(child: Mapping[str, Any], prop: str | None, parent: Mapping[str, Any]) -> bool:
    """Whether ``child``'s parent reference (``prop``) names ``parent``'s object."""
    if not prop:
        return False
    value = (child.get("applied_inputs") or {}).get(prop)
    if value is None:
        value = (child.get("observed") or {}).get(prop)
    if value is None or isinstance(value, Mapping | list):
        return False
    names = {parent.get("pid"), (parent.get("observed") or {}).get("Id")}
    identifier = parent.get("identifier")
    names |= set(identifier.values()) if isinstance(identifier, Mapping) else {identifier}
    return value in {n for n in names if isinstance(n, str | int)}


# --------------------------------------------------------------------------- X4


def rewrite_tag_list(applied: Mapping[str, Any], tag_prop: str | None, before: Mapping[str, str],
                     after: Mapping[str, str]) -> dict[str, Any]:
    """``applied_inputs`` with the marker tags of ``before`` replaced by ``after``."""
    out = dict(applied)
    if tag_prop and isinstance(out.get(tag_prop), list):
        kept = [t for t in out[tag_prop] if t.get("Key") not in before]
        out[tag_prop] = kept + [{"Key": k, "Value": v} for k, v in sorted(after.items())]
    elif tag_prop and isinstance(out.get(tag_prop), dict):
        out[tag_prop] = {**{k: v for k, v in out[tag_prop].items() if k not in before}, **after}
    return out


def moved_dest_row(source: Mapping[str, Any], *, src: tuple[str, str], node: Mapping[str, Any] | None,
                   backend_id: str | None, applied: Mapping[str, Any], observed: Mapping[str, Any]) -> dict[str, Any]:
    """The destination row written at X4 (14): a copy of the source row with
    the markers rewritten (``applied``/``observed``), the backend id of the
    destination node (it may differ, same config — MV-11), ``aliases`` +=
    ``<from.stack>//<from.address>`` and ``deps``/``lifecycle``/``origin``
    from the destination IR when known (rows only list same-stack deps)."""
    data = {k: v for k, v in source.items() if k not in ("move", "tombstone", "replacing")}
    data.update({
        "status": "live", "applied_inputs": dict(applied), "applied_hash": digest(dict(applied)),
        "observed": dict(observed),
        "aliases": [*(source.get("aliases") or []), f"{src[0]}//{src[1]}"],
    })
    if backend_id:
        data["backend"] = backend_id
    if node:
        data["deps"] = list(node.get("deps") or [])
        # the node's copy, even when empty (08 § Artifact nodes omits an empty lifecycle)
        data["lifecycle"] = dict(node.get("lifecycle") or {})
        if node.get("origin"):
            data["origin"] = dict(node["origin"])
    return data


# --------------------------------------------------------------------------- tombstone retention


def chain_end(store: Store, stack: str, address: str, *, limit: int = 32) -> tuple[str, str, str] | None:
    """Follow a ``moved`` tombstone's ``to`` links; returns the last row's
    ``(stack, address, status)`` or None when the chain breaks (row absent)."""
    seen: set[tuple[str, str]] = set()
    current = (stack, address)
    for _ in range(limit):
        if current in seen:
            return None
        seen.add(current)
        try:
            row = store.get_resource(*current)
        except NotFound:
            return None
        data = row.data
        tomb = data.get("tombstone") or {}
        if data.get("status") == "gone" and tomb.get("reason") == "moved" and tomb.get("to"):
            current = (tomb["to"]["stack"], tomb["to"]["address"])
            continue
        return (*current, data.get("status") or "")
    return None


def purge_tombstones(store: Store, stack: str, *, fence: Callable[[str], int | None],
                     retention_days: float, now: _dt.datetime | None = None) -> list[str]:
    """Delete ``gone`` rows of ``stack`` older than the retention (03 §
    resources). A ``moved`` tombstone is kept while its chain of moves ends in
    a non-``gone`` row (A→B→C: kept while C lives). ``fence(address)`` gives
    the fence of the caller's lease covering the address, or None (not
    covered: left alone). Returns the purged addresses."""
    now = now or _dt.datetime.now(_dt.UTC)
    purged = []
    for row in store.list_resources(stack, include_gone=True):
        data = row.data
        if data.get("status") != "gone":
            continue
        tomb = data.get("tombstone") or {}
        at = _parse(tomb.get("at"))
        if at is None or (now - at).total_seconds() < retention_days * 86400:
            continue
        if tomb.get("reason") == "moved":
            end = chain_end(store, stack, row.address)
            if end is not None and end[2] != "gone":
                continue  # the guard of 14 § Source program still declaring the node
        token = fence(row.address)
        if token is None:
            continue
        store.delete_resource(stack, row.address, row.row_version, token)
        purged.append(row.address)
    return purged


def _parse(text: Any) -> _dt.datetime | None:
    if not isinstance(text, str):
        return None
    try:
        moment = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=_dt.UTC)
