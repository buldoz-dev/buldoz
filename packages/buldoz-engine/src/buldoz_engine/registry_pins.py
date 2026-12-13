"""Registry pinning at run time (11 § Pinning and distribution, RG-08).

- ``pin_registries(lock, bundles, mode)``: the lock file's ``registries``
  section pins each namespace's bundle ``{version, root}`` under the same
  rules as lookups (06 § Lock file): resolve mode records the bundle the
  run uses; strict mode (``--locked``) refuses a namespace that is not
  pinned, or pinned to another root (``RegistryNotPinned``).
- ``registry_banner(pinned, rows)``: plan warnings when the pinned registry
  differs from the one the stack's rows were last applied under (the row's
  ``registry``, written by the executor), because normalizer or default
  changes can show up as diffs. **(proposal)** The rows carry the revision
  rather than a lookup of the last apply run: the plan already reads every
  row, and a stack applied in parts (``--target``) has rows of several
  revisions.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from buldoz_core.registry import Bundle

from .lock import LockFile

__all__ = ["RegistryNotPinned", "pin_registries", "registry_banner"]

_LIVE = ("live", "partial", "tainted")


class RegistryNotPinned(LookupError):
    """Strict mode: a registry bundle the lock file does not pin."""


def pin_registries(lock: LockFile, bundles: Mapping[str, Bundle], mode: str) -> None:
    for ns in sorted(bundles):
        bundle = bundles[ns]
        pin = lock.registry_pin(ns)
        if pin is not None and pin.get("root") == bundle.root:
            continue
        if mode == "strict":
            what = "is not pinned" if pin is None else f"is pinned to {pin.get('version')} ({pin.get('root')})"
            raise RegistryNotPinned(
                f"registry {ns} {bundle.version} ({bundle.root}) {what} in buldoz.lock "
                "(run without --locked to resolve it)")
        lock.pin_registry(ns, bundle.version, bundle.root)


def registry_banner(pinned: Mapping[str, str], rows: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """``pinned``: ns → root of the IR's ``registries``; ``rows``: address →
    row (wire form ``{data: …}`` or the data itself). One warning per
    (namespace, previous root)."""
    previous: dict[tuple[str, str], int] = {}
    for row in rows.values():
        data = row.get("data", row) if isinstance(row, Mapping) else {}
        if data.get("status") not in _LIVE or not isinstance(data.get("registry"), str):
            continue
        ns = str(data.get("type", "")).split(":", 1)[0]
        if ns in pinned and data["registry"] != pinned[ns]:
            previous[(ns, data["registry"])] = previous.get((ns, data["registry"]), 0) + 1
    return [{"message": f"registry {ns} changed since the last apply: {count} resource(s) were applied under "
                        f"{old}, this plan uses {pinned[ns]}; normalizer or default changes can show up as diffs"}
            for (ns, old), count in sorted(previous.items())]
