"""Row schema migrations (03 § Migrations, MG-01; step 14).

- Every row carries ``row_schema``; ``meta.state_version`` is the highest
  row schema any writer used.
- Rows are upgraded **on read** through ``UPGRADES`` (N → N+1 functions,
  pure, applied in order) and written back in the new schema only when the
  engine writes the row anyway (lazy forward migration).
- A row whose ``row_schema`` is newer than ``ROW_SCHEMA`` is readable as is
  but never written: ``VersionTooNew`` ("upgrade Buldoz"). A store whose
  ``meta.state_version`` is newer than the store code supports is refused at
  ``open`` already (ST-12).
- ``bdz state migrate`` (eager rewrite of every row) is ``migrate_all``.

Upgrades:

- **1 → 2** (◆ review of 12-18, DX audit E1): ``observed`` hides the
  echoes of sensitive values below the top level. Engines of row schema 1
  compared and scrubbed sensitive values per top-level property only, so a
  secret sent inside a map or a list (``Environment.Variables.DB_PASSWORD``
  from a secret ref, ``Command[1]``) was cached in clear in ``observed``.
  The upgrade replaces each such value by the HMAC the row's
  ``applied_inputs`` holds at the same path (15 § Storage classes, *echoed*:
  "the same HMAC as the input") — it has no key, so it cannot hash the
  value itself. A list the provider returned in another order than it was
  sent is replaced by the list as sent, so no plaintext survives at another
  index; the next read refreshes it.
- **2 → 3** (◆ 12-22): no change to rows. State version 3 is a store layout
  change: S3 shard chains may hold delta generations (04 § S3 layout), which
  an engine of version 2 cannot fold, so it must refuse such a store.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import Any

from buldoz_store.api import SUPPORTED_STATE_VERSION, Conflict, Row, VersionTooNew

from .sensitive import MISSING, get_at, is_marker, marker_paths, set_at

__all__ = ["ROW_SCHEMA", "UPGRADES", "MigratingStore", "migrate_all", "upgrade"]

def hide_nested_echoes(data: dict[str, Any]) -> dict[str, Any]:
    """Row schema 1 → 2 (module docstring): every plaintext ``observed``
    holds where ``applied_inputs`` holds an HMAC becomes that HMAC. ``data``
    is the caller's copy; changed in place and returned."""
    observed, applied = data.get("observed"), data.get("applied_inputs")
    if not isinstance(observed, dict) or not isinstance(applied, dict):
        return data
    paths = marker_paths(applied, ("hmac",))
    for path in sorted(paths, key=len):
        value, sent = get_at(observed, path), get_at(applied, path)
        if value is MISSING or value is None or is_marker(value) or not sent.get("v"):
            continue
        stored = {"$t": "hmac", "k": sent.get("k"), "v": sent["v"]}
        if sent.get("ref"):
            stored["ref"] = sent["ref"]
        set_at(observed, path, stored)
    for parent in {p[:-1] for p in paths if len(p) > 1 and isinstance(p[-1], int)}:
        items, sent_items = get_at(observed, parent), get_at(applied, parent)
        if isinstance(items, list) and isinstance(sent_items, list) and any(
                not is_marker(item) and (i >= len(sent_items) or item != sent_items[i])
                for i, item in enumerate(items)):
            set_at(observed, parent, copy.deepcopy(sent_items))
    return data


# The row schema this engine writes. One number with the store's: the first
# write in a new schema raises meta.state_version to it, which the store's
# `open` must then accept.
ROW_SCHEMA = SUPPORTED_STATE_VERSION
# from-version -> function upgrading a row's data from that version to the next
UPGRADES: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] = {1: hide_nested_echoes, 2: lambda data: data}


def upgrade(data: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """(data in ``ROW_SCHEMA``, too_new). Rows without ``row_schema`` are version 1."""
    version = int(data.get("row_schema", 1))
    if version > ROW_SCHEMA:
        return data, True
    out = data
    while version < ROW_SCHEMA:
        step = UPGRADES.get(version)
        if step is None:
            raise VersionTooNew(f"no upgrade from row_schema {version} (this engine writes {ROW_SCHEMA})")
        out = step(json.loads(json.dumps(out)))
        version += 1
        out["row_schema"] = version
    return out, False


class MigratingStore:
    """The engine's view of a store: rows upgraded on read, stamped with
    ``ROW_SCHEMA`` on write, rows newer than this engine refused on write;
    the first write of a newer schema raises ``meta.state_version``."""

    def __init__(self, store: Any):
        self._store = store
        self._too_new: dict[tuple[str, str], int] = {}
        self._state_version_checked = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    def _row(self, row: Row) -> Row:
        data, too_new = upgrade(row.data)
        if too_new:
            self._too_new[(row.stack, row.address)] = int(row.data.get("row_schema", 0))
        else:
            self._too_new.pop((row.stack, row.address), None)
        return Row(row.stack, row.address, data, row.row_version, row.content_version)

    def list_resources(self, stack: str, subtree: str = "", include_gone: bool = False) -> list[Row]:
        return [self._row(r) for r in self._store.list_resources(stack, subtree, include_gone)]

    def get_resource(self, stack: str, address: str) -> Row:
        return self._row(self._store.get_resource(stack, address))

    def find_by_pid(self, pid: str, include_gone: bool = False) -> list[Row]:
        return [self._row(r) for r in self._store.find_by_pid(pid, include_gone)]

    def _bump_state_version(self) -> None:
        if self._state_version_checked:
            return
        for _ in range(10):
            meta, version = self._store.meta()
            current = int(meta.get("state_version", 1))
            if current > ROW_SCHEMA:
                raise VersionTooNew(f"store state_version {current} is newer than this engine "
                                    f"(row_schema {ROW_SCHEMA}): upgrade Buldoz before writing")
            if current == ROW_SCHEMA:
                break
            try:
                self._store.put_meta({**meta, "state_version": ROW_SCHEMA}, version)
                break
            except Conflict:
                continue
        self._state_version_checked = True

    def put_resource(self, stack: str, address: str, data: dict[str, Any], expected_version: int | None,
                     fence: int, observation_only: bool = False) -> Row:
        newer = self._too_new.get((stack, address))
        if newer is not None:
            raise VersionTooNew(f"{stack}/{address} has row_schema {newer}, newer than this engine "
                                f"({ROW_SCHEMA}): upgrade Buldoz before writing it")
        self._bump_state_version()
        row = self._store.put_resource(stack, address, {**data, "row_schema": ROW_SCHEMA}, expected_version,
                                       fence, observation_only=observation_only)
        return Row(row.stack, row.address, {**data, "row_schema": ROW_SCHEMA}, row.row_version,
                   row.content_version)


def migrate_all(store: Any, stack: str, fence: int) -> int:
    """``bdz state migrate``: rewrite every row of ``stack`` in ``ROW_SCHEMA``
    (never required). The caller holds an exclusive lease (``fence``).
    ``store``: the engine's view (``state_cmd.keys_session``; in ``mode:
    full`` a ``MigratingStore`` over the ``SealedStore``, so rows are upgraded
    decrypted and written sealed), or a plain store. Returns the number of
    rows rewritten."""
    view = store if isinstance(store, MigratingStore) else MigratingStore(store)
    written = 0
    for row in view._store.list_resources(stack, include_gone=True):  # as stored (decrypted), not upgraded
        if int(row.data.get("row_schema", 1)) == ROW_SCHEMA:
            continue
        upgraded = view._row(row)
        view.put_resource(stack, row.address, upgraded.data, row.row_version, fence, observation_only=True)
        written += 1
    return written
