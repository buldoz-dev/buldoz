"""Minimal observation gathering for planning (step 8a; refresh modes,
freshness and events are build-order step 11).

For every (backend instance, type) the stack touches:

1. types whose ownership strategy writes markers and whose registry ``observe``
   says ``bulk`` with the ``by_owner`` selector → one ``by_owner`` request
   (encoded store id + stack); results are mapped to addresses through the
   encoded address marker (03: the engine compares encoded values only);
2. every state row of that type not found that way → ``by_ids`` (one call per
   batch; types without bulk observe are read one by one by the provider).
   An ``Absent`` answer marks the address deleted outside — but only when the
   request finished without ``Partial`` (05: no absence from an incomplete read).

Sensitive attributes (``sensitive_paths``) are replaced by HMACs before the
planner sees them, so plaintext never leaves this module and the diff compares
like with like (15).

Result: ``{address: {"properties", "pid", "identifier", "tags", "at", "via",
"etag"?} | {"absent": True}}`` — the ``observations`` input of ``plan()``.
"""

from __future__ import annotations

import datetime as _dt
from collections.abc import Mapping
from typing import Any

from buldoz_core.registry import Bundle

from .backend import BackendClient
from .knowledge import hmac_value
from .markers import encode

__all__ = ["observe"]


def _iso(value: Any) -> str:
    if isinstance(value, _dt.datetime):
        return value.astimezone(_dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return _dt.datetime.now(_dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _scrub(props: Mapping[str, Any], sensitive: list[list[Any]], hmac_key: tuple[str, bytes]) -> dict[str, Any]:
    out = dict(props)
    for path in sensitive:
        if path and path[0] in out and out[path[0]] is not None:
            out[path[0]] = hmac_value(*hmac_key, out[path[0]])
    return out


def observe(
    *,
    nodes: Mapping[str, Mapping[str, Any]],
    rows: Mapping[str, Mapping[str, Any]],
    backends: Mapping[str, Mapping[str, Any]],
    clients: Mapping[str, BackendClient],
    registries: Mapping[str, Bundle],
    codecs: Mapping[str, Mapping[str, Any]],
    store_id: str,
    stack: str,
    hmac_key: tuple[str, bytes],
) -> dict[str, dict[str, Any]]:
    """``nodes``: IR nodes by address. ``rows``: row data by address (live
    rows only matter). ``backends``: IR backends ``{id: {kind, config}}`` plus
    the backends of rows. ``codecs``: ownership codec per backend id."""
    # (backend id, type) -> addresses that may have an object
    wanted: dict[tuple[str, str], set[str]] = {}
    for address, node in nodes.items():
        wanted.setdefault((node["backend"], node["type"]), set()).add(address)
    for address, data in rows.items():
        if data.get("status") in ("live", "partial", "tainted") and data.get("type"):
            backend = data["backend"] if isinstance(data.get("backend"), str) else data.get("backend", {}).get("id")
            wanted.setdefault((backend, data["type"]), set()).add(address)

    observations: dict[str, dict[str, Any]] = {}
    for (backend_id, type_name), addresses in sorted(wanted.items()):
        spec = backends.get(backend_id)
        if spec is None:
            continue
        client = clients[spec["kind"]]
        config = spec.get("config", {})
        codec = codecs.get(backend_id) or {}
        entry = registries[type_name.split(":", 1)[0]].entry(type_name)
        ownership = entry.get("ownership") or {}
        observe_meta = entry.get("observe") or {}
        by_marker = {encode(a, codec): a for a in addresses}
        found: set[str] = set()

        def record(address: str, obs: Mapping[str, Any], found: set[str] = found) -> None:
            item = {
                "properties": _scrub(obs["properties"], obs.get("sensitive_paths", []), hmac_key),
                "pid": obs["pid"], "identifier": obs["identifier"], "tags": dict(obs.get("tags", {})),
                "at": _iso(obs.get("observed_at")), "via": obs.get("via", "read"),
            }
            if obs.get("etag"):
                item["etag"] = obs["etag"]
            observations[address] = item
            found.add(address)

        if (ownership.get("strategy") in ("tags", "natural_key") and ownership.get("tag_property")
                and observe_meta.get("bulk") and "by_owner" in (observe_meta.get("selectors") or [])):
            keys = codec.get("keys") or {}
            [result] = client.observe(backend_id, config, [{
                "type": type_name, "by_owner": {"store": encode(store_id, codec), "stack": encode(stack, codec)},
            }])
            for obs in result["observations"]:
                address = by_marker.get(obs.get("tags", {}).get(keys.get("address", "")))
                if address is not None:
                    record(address, obs)

        # rows not seen through their markers: read by identifier
        missing = {a: rows[a]["identifier"] for a in addresses
                   if a not in found and a in rows and rows[a].get("identifier") is not None
                   and rows[a].get("status") in ("live", "partial", "tainted")}
        if missing:
            ids = list(missing.values())
            [result] = client.observe(backend_id, config, [{"type": type_name, "by_ids": ids}])
            by_pid = {rows[a].get("pid"): a for a in missing}
            for obs in result["observations"]:
                address = by_pid.get(obs["pid"])
                if address is None:
                    address = next((a for a, i in missing.items() if i == obs["identifier"]), None)
                if address is not None:
                    record(address, obs)
            if not result["partial"] and result["done"]:
                for absent in result["absent"]:
                    for address, identifier in missing.items():
                        if identifier == absent and address not in found:
                            observations[address] = {"absent": True, "at": _iso(None), "via": "read"}
    return observations
