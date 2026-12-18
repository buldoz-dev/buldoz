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
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from buldoz_store.api import SUPPORTED_STATE_VERSION, Conflict, Row, VersionTooNew

__all__ = ["ROW_SCHEMA", "UPGRADES", "MigratingStore", "migrate_all", "upgrade"]

# The row schema this engine writes. Version 1 is the first: no upgrade yet.
# One number with the store's: the first write in a new schema raises
# meta.state_version to it, which the store's `open` must then accept.
ROW_SCHEMA = SUPPORTED_STATE_VERSION
# from-version -> function upgrading a row's data from that version to the next
UPGRADES: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] = {}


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
