"""Observation gathering for planning (step 8a; refresh modes, freshness and
event invalidation: step 11, docs/plan/step11-drift.md, 09 § Freshness).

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

3. nodes that declare ``adopt`` and have no live row → ``by_ids`` with the
   adopt identifier (01 § Adopt), so the planner can check the object exists
   and whose ownership markers it carries.

Plain providers (05 § observe, tf-aws step 6): ``priors`` (``(address, row)
→ {observed, private} | None``) gives a row's last provider state, which the
fallback layer sends as ``ReadResource``'s current state, as Terraform does
(SDKv2 resources keep from it what no API returns). It travels inside the
engine only (``prior_of`` in the request, keyed by the row's identifier),
for live rows; adopt targets, rebuild, import and owner searches read from
the identity alone. A listed object (complete list objects start from no
state) that lacks a value the row applied and its last state holds is read
again by identifier, with that state.

Result: ``{address: {"properties", "pid", "identifier", "tags", "at", "via",
"etag"?} | {"absent": True}}`` — the ``observations`` input of ``plan()``.

Refresh modes (``refresh``): ``full`` reads as above; ``auto`` (the plan
default) reads types without the ``by_owner`` path only for **stale** rows (no
cached observation, ``observed_at`` older than ``max_age``, pid invalidated by
an event, backend whose event cursor expired) and serves fresh rows from their
cached observation; ``none`` serves every row from the cache and makes no call.
A cached observation carries ``cached: True`` and the row's ``observed_at`` /
``observed_via``. ``report`` (a dict, optional) receives ``partial`` (requests
that lost a page), ``read`` (addresses read) and ``cached`` (addresses served
from the cache).

The (backend instance, type) groups are observed concurrently, at most the
backend kind's ``max_inflight`` at a time (05 § Describe), and merged in
(backend, type) order: the result and the report do not depend on timing.

Lagging reads (02 § observe ``lag``, 09 § Freshness, EN-57): a type whose
reads may trail a write keeps doing so after the apply that wrote it ends —
a run started seconds later can read a stale replica (S3 lifecycle rules,
real AWS 12-19) and would revert it as drift. A row of such a type whose
``applied_at`` is within the type's lag of now, read (not served from the
cache) and found the way a stale replica shows it (``_looks_stale``: absent,
or a property the row applied read with neither the applied value nor the
row's own observation after that write), is read again by identifier with
the executor's settle backoff (``retry_base`` · 2^attempt, capped by
``consistency_cap``) until it agrees or ``applied_at`` + lag passes; the last
read is the observation. Rows outside their window, and types without a lag,
cost nothing more. A real change made out of band within the window is seen
at most a lag later (the engine cannot tell it from a stale replica).

Not observable types (19 § Not observable resources: a project provider's
type without ``read``, registry ``observe.selectors: []``) are never read:
each live row is served ``O := A`` — its applied inputs over the values its
last apply returned (``not_observable_observation``) — so the diff is
desired vs applied, two-way, and never finds drift. No call, whatever the
refresh mode; ``report["unobserved"]`` lists those addresses.

``observe_children`` (step 8c) reads, for every owned parent whose type
declares collections (02 § Collections), its children through the
``children_of`` selector; the planner decides (exclusive → extra children are
drift, additive → ignored).
"""

from __future__ import annotations

import datetime as _dt
import json
import re
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from buldoz_core import canonicalize, digest
from buldoz_core.registry import Bundle

from .backend import BackendClient, ProviderError
from .diff import tags_to_map
from .knowledge import mask_echoes
from .markers import encode
from .normalize import nested_defaults, normalize_property
from .progress import OFF
from .sensitive import (
    MISSING,
    get_at,
    is_marker,
    keep_sealed,
    marker_paths,
    registry_sensitive,
    scrub,
    strip_paths,
)

__all__ = ["DEFAULT_MAX_AGE", "cached_observation", "not_observable", "not_observable_observation",
           "observation_hash", "observe", "observe_children", "parse_duration"]

_LIVE = ("live", "partial", "tainted")
DEFAULT_MAX_AGE = 600.0  # 09 § Freshness: 10 minutes
_MAX_OBSERVE_THREADS = 64  # threads, not a contract: the per-kind max_inflight bounds the calls
_DURATION = re.compile(r"P(?:(?P<d>\d+(?:\.\d+)?)D)?(?:T(?:(?P<h>\d+(?:\.\d+)?)H)?"
                       r"(?:(?P<m>\d+(?:\.\d+)?)M)?(?:(?P<s>\d+(?:\.\d+)?)S)?)?")


def parse_duration(value: Any) -> float:
    """Seconds from a number or an ISO 8601 duration (``PT10M``, ``P1DT2H``)."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    match = _DURATION.fullmatch(str(value).strip().upper())
    if not match or value in ("P", "PT") or str(value).upper().endswith("T"):
        raise ValueError(f"not a duration: {value!r} (seconds or ISO 8601, e.g. PT10M)")
    d, h, m, sec = (float(match[k] or 0) for k in ("d", "h", "m", "s"))
    return ((d * 24 + h) * 60 + m) * 60 + sec


def _parse_ts(value: Any) -> _dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def not_observable(entry: Mapping[str, Any]) -> bool:
    """19 § Not observable resources: the registry entry declares no observe
    selector (``observe.selectors: []``, a project type without ``read``).
    An entry without ``observe`` is read by identifier, as before."""
    observe_meta = entry.get("observe")
    return isinstance(observe_meta, Mapping) and observe_meta.get("selectors") == []


def not_observable_observation(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """``O := A`` for a live row of a not-observable type: the applied inputs
    (as sent, secrets as HMACs) over the values the last apply returned (the
    outputs). None for a row that is not live."""
    if row.get("status") not in _LIVE:
        return None
    props = {**(row.get("observed") or {}), **(row.get("applied_inputs") or {})}
    return {"properties": props, "pid": row.get("pid"), "identifier": row.get("identifier"), "tags": {},
            "at": row.get("applied_at") or row.get("observed_at") or _iso(None), "via": "apply",
            "not_observable": True}


def cached_observation(row: Mapping[str, Any], entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """The row's cached observation in ``observe``'s shape, or None without one."""
    if row.get("observed") is None or not row.get("pid"):
        return None
    props = dict(row["observed"])
    tag_prop = ((entry.get("ownership") or {}).get("tag_property") or [None])[0]
    fmt = (entry.get("tags") or {}).get("format", "list_kv")
    tags = tags_to_map(props.get(tag_prop), fmt) if tag_prop else None
    item = {"properties": props, "pid": row["pid"], "identifier": row.get("identifier"),
            "tags": dict(tags) if isinstance(tags, Mapping) else {},
            "at": row.get("observed_at") or _iso(None), "via": row.get("observed_via") or "read", "cached": True}
    if row.get("observed_etag"):
        item["etag"] = row["observed_etag"]
    return item


def observation_hash(obs: Mapping[str, Any], stored: Mapping[str, Any] | None = None) -> str:
    """08 § ``observed`` precondition: ``digest({properties, absent})``
    without the properties ``stored`` (the row's cached observation) holds
    encrypted: generated secrets, returned once by the create and kept from
    its response — a read returns them hashed or not at all, so they would
    make a cached observation differ from a read of the same object (◆
    review of 12-18), at any depth. Plan and apply both pass the row's observation."""
    hidden = marker_paths(stored or {}, ("enc",))
    item = {k: v for k, v in obs.items() if k in ("properties", "absent")}
    if hidden and isinstance(item.get("properties"), Mapping):
        item["properties"] = strip_paths(item["properties"], hidden)
    return digest(item)


def _iso(value: Any) -> str:
    if isinstance(value, _dt.datetime):
        return value.astimezone(_dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return _dt.datetime.now(_dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _scrub(props: Mapping[str, Any], sensitive: list[list[Any]], hmac_key: tuple[str, bytes],
           previous: Mapping[str, Any] | None = None, entry: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The provider's ``sensitive_paths`` and the registry's ``sensitive``
    paths replaced by their HMAC at their full path (◆ DX audit E1: a mark
    below the top level hashed its whole top-level property's first segment
    only when that was all — the nested value stayed in clear)."""
    return scrub(props, [*sensitive, *registry_sensitive(entry or {})], hmac_key, previous)


def _program_marks(node: Mapping[str, Any] | None, applied: Mapping[str, Any] | None) -> list[list[Any]]:
    """15 § Sensitivity: the node's ``sensitive_paths`` over what the engine
    did not send (outputs: PP4 open question 4, decided 12-23) — a read never
    stores in clear what the executor sealed. A sent value is the echo rule's
    (``mask_echoes``, with its ref)."""
    out = []
    for path in (node or {}).get("sensitive_paths") or []:
        if path and get_at(applied or {}, tuple(path)) in (MISSING, None):
            out.append(list(path))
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
    refresh: str = "full",
    max_age: Callable[[str], float] | float = DEFAULT_MAX_AGE,
    invalidated: Mapping[str, _dt.datetime] | None = None,
    stale_backends: set[str] | frozenset[str] = frozenset(),
    now: _dt.datetime | None = None,
    report: dict[str, Any] | None = None,
    progress: Any = OFF,
    priors: Callable[[str, Mapping[str, Any]], Mapping[str, Any] | None] | None = None,
    retry_base: float = 0.05,
    consistency_cap: float = 5.0,
) -> dict[str, dict[str, Any]]:
    """``nodes``: IR nodes by address. ``rows``: row data by address (live
    rows only matter). ``backends``: IR backends ``{id: {kind, config}}`` plus
    the backends of rows. ``codecs``: ownership codec per backend id.
    ``max_age``: seconds, or a function of the type. ``invalidated``: pid →
    latest event time (05 § events). ``stale_backends``: backends whose event
    history was lost (every row stale). ``progress``: the status line's
    reporter (13 § Status line): the resources read, a (backend, type)
    group at a time. ``priors``: a row's last provider state for plain
    providers' reads (module docstring). ``retry_base``, ``consistency_cap``:
    the pauses between the reads of a lagging row (the executor's settings
    of the same names, module docstring). ``report["lagging"]``: the
    addresses read again for their type's lag, ``report["lag_waits"]`` the
    pauses taken."""
    if refresh not in ("full", "auto", "none"):
        raise ValueError(f"refresh mode {refresh!r}: auto, full or none")
    now = now or _dt.datetime.now(_dt.UTC)
    invalidated = invalidated or {}
    report = report if report is not None else {}
    report.setdefault("partial", [])
    report.setdefault("read", [])
    report.setdefault("cached", [])
    report.setdefault("lagging", [])
    report.setdefault("lag_waits", 0)
    report.setdefault("unobserved", [])
    age_of = max_age if callable(max_age) else (lambda _type, _v=float(max_age): _v)

    def fresh(row: Mapping[str, Any], backend_id: str, type_name: str) -> bool:
        """09 § Freshness: cached, recent, not invalidated by an event."""
        if row.get("status") != "live" or row.get("observed") is None or backend_id in stale_backends:
            return False
        at = _parse_ts(row.get("observed_at"))
        if at is None or (now - at).total_seconds() >= age_of(type_name):
            return False
        event_at = invalidated.get(row.get("pid") or "")
        # seconds precision on both sides: a change in the same second invalidates
        return event_at is None or event_at.replace(microsecond=0) < at

    # (backend id, type) -> addresses that may have an object
    wanted: dict[tuple[str, str], set[str]] = {}
    for address, node in nodes.items():
        wanted.setdefault((node["backend"], node["type"]), set()).add(address)
    for address, data in rows.items():
        if data.get("status") in ("live", "partial", "tainted") and data.get("type"):
            backend = data["backend"] if isinstance(data.get("backend"), str) else data.get("backend", {}).get("id")
            wanted.setdefault((backend, data["type"]), set()).add(address)

    def one_type(backend_id: str, type_name: str, addresses: set[str]) -> dict[str, Any]:
        """Observe one (backend instance, type): its own observations and
        report entries, merged by the caller in (backend, type) order."""
        observations: dict[str, dict[str, Any]] = {}
        part: dict[str, Any] = {"partial": [], "read": [], "cached": [], "lagging": [], "lag_waits": 0,
                                "unobserved": []}
        spec = backends[backend_id]
        entry = registries[type_name.split(":", 1)[0]].entry(type_name)
        if not_observable(entry):  # 19: never read, O := A (module docstring)
            for address in sorted(addresses):
                item = not_observable_observation(rows.get(address) or {})
                if item is not None:
                    observations[address] = item
                    part["unobserved"].append(address)
            return {"observations": observations, **part}
        client = clients[spec["kind"]]
        config = spec.get("config", {})
        codec = codecs.get(backend_id) or {}
        ownership = entry.get("ownership") or {}
        observe_meta = entry.get("observe") or {}
        by_marker = {encode(a, codec): a for a in addresses}
        found: set[str] = set()
        out = {"observations": observations, **part}

        def serve_cached(address: str) -> bool:
            cached = cached_observation(rows.get(address) or {}, entry)
            if cached is None:
                return False
            observations[address] = cached
            found.add(address)
            part["cached"].append(address)
            return True

        if refresh == "none":
            for address in sorted(addresses):
                if (rows.get(address) or {}).get("status") in _LIVE:
                    serve_cached(address)
            return out

        def record(address: str, obs: Mapping[str, Any]) -> None:
            item = {
                "properties": mask_echoes(_scrub(keep_sealed(obs["properties"],
                                                             (rows.get(address) or {}).get("observed"), hmac_key),
                                                 [*obs.get("sensitive_paths", []),
                                                  *_program_marks(nodes.get(address),
                                                                  (rows.get(address) or {}).get("applied_inputs"))],
                                                 hmac_key,
                                                 (rows.get(address) or {}).get("observed"), entry),
                                          (rows.get(address) or {}).get("applied_inputs"), hmac_key,
                                          previous=(rows.get(address) or {}).get("observed")),
                "pid": obs["pid"], "identifier": obs["identifier"], "tags": dict(obs.get("tags", {})),
                "at": _iso(obs.get("observed_at")), "via": obs.get("via", "read"),
            }
            if obs.get("etag"):
                item["etag"] = obs["etag"]
            if address not in observations or observations[address].get("cached"):
                part["read"].append(address)  # a lagging row read again counts once
            observations[address] = item
            found.add(address)

        prior_of = (_prior_lookup(addresses, rows, priors) if priors is not None and getattr(client, "plain", False)
                    else None)
        owner_path = bool(ownership.get("strategy") in ("tags", "natural_key") and ownership.get("tag_property")
                          and observe_meta.get("bulk") and "by_owner" in (observe_meta.get("selectors") or [])
                          and client.supports(type_name, "by_owner"))  # plain providers: ListResource only
        if owner_path:
            keys = codec.get("keys") or {}
            request: dict[str, Any] = {
                "type": type_name, "by_owner": {"store": encode(store_id, codec), "stack": encode(stack, codec)}}
            if prior_of is not None:
                request["prior_of"] = prior_of
            [result] = client.observe(backend_id, config, [request])
            if result["partial"]:
                part["partial"].append({"backend": backend_id, "type": type_name, "selector": "by_owner",
                                        "errors": result["partial"]})
            for obs in result["observations"]:
                address = by_marker.get(obs.get("tags", {}).get(keys.get("address", "")))
                # An object whose address marker was edited to name another
                # row's address is not that row's object (marker drift, 09):
                # its own row finds it by identifier below.
                known_pid = (rows.get(address) or {}).get("pid") if address is not None else None
                if address is not None and (known_pid is None or known_pid == obs["pid"]
                                            or rows[address].get("status") not in _LIVE):
                    if prior_of is not None and known_pid == obs["pid"] and _lacks_applied(rows[address], obs):
                        continue  # read by identifier below, from its last provider state
                    record(address, obs)

        # rows not seen through their markers: read by identifier; adopt
        # targets without a live row: read by their adopt identifier (01).
        missing = {a: rows[a]["identifier"] for a in addresses
                   if a not in found and a in rows and rows[a].get("identifier") is not None
                   and rows[a].get("status") in _LIVE}
        if refresh == "auto" and not owner_path:
            # 09 § Freshness: no owner list for this type, so fresh rows come
            # from the cache; only stale ones are read.
            for address in sorted(missing):
                if fresh(rows[address], backend_id, type_name) and serve_cached(address):
                    del missing[address]
        for a in addresses:
            adopt = (nodes.get(a) or {}).get("adopt")
            if adopt and a not in found and a not in missing and (rows.get(a) or {}).get("status") not in _LIVE:
                missing[a] = adopt["identifier"]
        if missing:
            # addresses per identifier, in ``missing`` order (dicts, not list scans: M rows, not M²)
            by_identifier: dict[str, list[str]] = {}
            ids = []
            for address, identifier in missing.items():
                key = _identifier_key(identifier)
                if key not in by_identifier:
                    by_identifier[key] = []
                    ids.append(identifier)
                by_identifier[key].append(address)
            request = {"type": type_name, "by_ids": ids}
            if prior_of is not None:
                request["prior_of"] = prior_of
            [result] = client.observe(backend_id, config, [request])
            if result["partial"]:
                part["partial"].append({"backend": backend_id, "type": type_name, "selector": "by_ids",
                                        "errors": result["partial"]})
            by_pid = {rows[a].get("pid"): a for a in missing if (rows.get(a) or {}).get("pid")}
            for obs in result["observations"]:
                address = by_pid.get(obs["pid"])
                if address is None:
                    address = (by_identifier.get(_identifier_key(obs["identifier"])) or [None])[0]
                if address is not None:
                    record(address, obs)
            if not result["partial"] and result["done"]:
                for absent in result["absent"]:
                    for address in by_identifier.get(_identifier_key(absent), ()):
                        if address not in found:
                            observations[address] = {"absent": True, "at": _iso(None), "via": "read"}
        lag = _lag_of(entry)
        if lag:
            settle(backend_id, type_name, entry, lag, observations, part, record, prior_of)
        return out

    def settle(backend_id: str, type_name: str, entry: Mapping[str, Any], lag: float,
               observations: dict[str, dict[str, Any]], part: dict[str, Any],
               record: Callable[[str, Mapping[str, Any]], None],
               prior_of: Callable[[Any], Mapping[str, Any] | None] | None) -> None:
        """EN-57 (module docstring): the rows of a lagging type read within
        their window the way a stale replica shows them are read again until
        they agree or the window closes. Only rows actually read here (not
        served from the cache) and holding an identifier."""
        spec = backends[backend_id]
        config = spec.get("config", {})
        ctx = {k: config.get(k, "") for k in ("partition", "account", "region")}
        wall = time.time()
        until: dict[str, float] = {}  # address -> end of its window (epoch seconds)
        for address, obs in observations.items():
            row = rows.get(address) or {}
            if obs.get("cached") or row.get("status") not in _LIVE or row.get("identifier") is None:
                continue
            end = _window_end(row, lag, wall)
            if end is not None and _looks_stale(row, obs, entry, ctx):
                until[address] = end
        if not until:
            return
        part["lagging"].extend(sorted(until))
        client = clients[spec["kind"]]
        attempt = 0
        while until:
            attempt += 1
            pause = min(consistency_cap, retry_base * (2 ** attempt))
            left = max(until.values()) - time.time()
            if left <= 0:
                return
            part["lag_waits"] += 1
            with progress.waiting((backend_id, type_name, "settle"), "settling",
                                  label=f"{type_name} ({len(until)})"):
                time.sleep(max(0.0, min(pause, left)))
            pending = sorted(until)
            by_identifier = {_identifier_key(rows[a]["identifier"]): a for a in pending}
            by_pid = {rows[a].get("pid"): a for a in pending if rows[a].get("pid")}
            request: dict[str, Any] = {"type": type_name, "by_ids": [rows[a]["identifier"] for a in pending]}
            if prior_of is not None:
                request["prior_of"] = prior_of
            try:
                [result] = client.observe(backend_id, config, [request])
            except ProviderError:
                return  # the read that started the wait stands (it succeeded)
            for obs in result["observations"]:
                address = by_pid.get(obs["pid"]) or by_identifier.get(_identifier_key(obs["identifier"]))
                if address is not None:
                    record(address, obs)
            if not result["partial"] and result["done"]:
                for absent in result["absent"]:
                    address = by_identifier.get(_identifier_key(absent))
                    if address is not None:
                        observations[address] = {"absent": True, "at": _iso(None), "via": "read"}
            now_s = time.time()
            for address in pending:
                if now_s >= until[address] or not _looks_stale(rows[address], observations[address], entry, ctx):
                    del until[address]  # agrees, or its window closed: the last read stands

    groups = [(backend_id, type_name, addresses) for (backend_id, type_name), addresses in sorted(wanted.items())
              if backend_id in backends]
    count = sum(len(addresses) for _, _, addresses in groups)
    if count:
        progress.phase(f"observing {count} resource{'' if count == 1 else 's'}", total=count)

    def counted(backend_id: str, type_name: str, addresses: set[str]) -> dict[str, Any]:
        failed = True
        try:
            out = one_type(backend_id, type_name, addresses)
            failed = False
            return out
        finally:
            progress.end((backend_id, type_name), failed=failed, count=len(addresses))

    observations: dict[str, dict[str, Any]] = {}
    for part in _concurrently(groups, counted, backends, clients):
        observations.update(part["observations"])
        for key in ("partial", "read", "cached", "lagging", "unobserved"):
            report[key].extend(part[key])
        report["lag_waits"] += part["lag_waits"]
    return observations


def _prior_lookup(addresses: set[str], rows: Mapping[str, Mapping[str, Any]],
                  priors: Callable[[str, Mapping[str, Any]], Mapping[str, Any] | None]
                  ) -> Callable[[Any], Mapping[str, Any] | None]:
    """identifier → the last provider state of the live row it names (the
    index and the prior built when the plain backend first reads an object,
    not before: a complete listing reads none)."""
    index: dict[str, str] = {}
    lock = threading.Lock()

    def prior_of(identifier: Any) -> Mapping[str, Any] | None:
        with lock:  # the backend reads in parallel
            if not index:
                index.update({_identifier_key(rows[a]["identifier"]): a for a in addresses
                              if a in rows and rows[a].get("status") in _LIVE
                              and rows[a].get("identifier") is not None and rows[a].get("observed")})
                index.setdefault("", "")  # built (a group whose rows hold no prior)
        address = index.get(_identifier_key(identifier))
        return priors(address, rows[address]) if address else None

    return prior_of


def _lacks_applied(row: Mapping[str, Any], obs: Mapping[str, Any]) -> bool:
    """A listed object without a value the row applied and its last provider
    state holds (an attribute only the provider's state keeps: a listed
    object starts from no state)."""
    props = obs.get("properties") or {}
    stored = row.get("observed") or {}
    for name, value in (row.get("applied_inputs") or {}).items():
        if value is None or props.get(name) is not None or is_marker(value):
            continue
        held = stored.get(name)
        if held is not None and not is_marker(held):
            return True
    return False


def _lag_of(entry: Mapping[str, Any]) -> float:
    """Registry ``observe.lag`` in seconds (0: reads are current, or unreadable)."""
    lag = (entry.get("observe") or {}).get("lag")
    if not lag:
        return 0.0
    try:
        return parse_duration(lag)
    except ValueError:
        return 0.0


def _window_end(row: Mapping[str, Any], lag: float, wall: float) -> float | None:
    """The end (epoch seconds) of the lag window the row's last write opened,
    None once closed or without ``applied_at``. A timestamp ahead of this
    clock (another writer's) never opens more than one lag from now."""
    at = _parse_ts(row.get("applied_at"))
    if at is None:
        return None
    end = min(at.timestamp() + lag, wall + lag)
    return end if wall < end else None


_ABSENT = object()


def _looks_stale(row: Mapping[str, Any], obs: Mapping[str, Any], entry: Mapping[str, Any],
                 ctx: Mapping[str, Any]) -> bool:
    """A read of a row within its lag window that a stale replica would give
    (EN-57): the object absent, or a property the row's last write sent
    (``applied_inputs``) read with neither the value sent nor the value the
    row observed after that write (``observed``, its read-back), both
    normalized as the diff does; an absent property counts as its registry
    default. The value before the write is not kept, so a real change made
    out of band reads the same: it waits the window out. Sensitive and
    write-only properties (never compared, 15) and ignored ones are skipped;
    for the tag property only the keys the row applied. A row after a
    rebuild (``applied_unknown``) has no write to lag behind."""
    if obs.get("absent"):
        return True
    applied = row.get("applied_inputs")
    if not applied or row.get("applied_unknown"):
        return False
    ignore = (row.get("lifecycle") or {}).get("ignore_changes") or []
    if ignore == "all":
        return False
    ignored = {str(p[0]) for p in ignore if isinstance(p, list) and len(p) == 1}  # whole properties
    meta_of = entry.get("properties") or {}
    skip = ({str(p[0]) for p in entry.get("write_only") or []} | {str(p[0]) for p in entry.get("read_only") or []}
            | {k[1:] for k, m in meta_of.items() if isinstance(m, Mapping) and m.get("sensitive")} | ignored)
    tag_prop = ((entry.get("ownership") or {}).get("tag_property") or [None])[0]
    tag_fmt = (entry.get("ownership") or {}).get("tag_format") or (entry.get("tags") or {}).get("format")
    fresh, stored = obs.get("properties") or {}, row.get("observed") or {}
    for prop, sent in applied.items():
        if sent is None or prop in skip or is_marker(sent):
            continue
        if prop == tag_prop:
            sent_map = tags_to_map(sent, tag_fmt)
            if not isinstance(sent_map, Mapping):
                continue
            fresh_map = tags_to_map(fresh.get(prop), tag_fmt)
            stored_map = tags_to_map(stored.get(prop), tag_fmt)
            fresh_map = fresh_map if isinstance(fresh_map, Mapping) else {}
            stored_map = stored_map if isinstance(stored_map, Mapping) else {}
            for key, value in sent_map.items():
                now = fresh_map.get(key, _ABSENT)
                if now != value and now != stored_map.get(key, _ABSENT):
                    return True
            continue
        meta = meta_of.get(f"/{prop}") or {}
        default = meta.get("default", _ABSENT)

        def norm(value: Any, prop: str = prop, meta: Mapping[str, Any] = meta, default: Any = default) -> Any:
            if value is _ABSENT:
                value = default
            if value is _ABSENT or value is None:
                return value
            try:
                return canonicalize(normalize_property(nested_defaults(prop, value, meta_of), meta, ctx))
            except Exception:  # noqa: BLE001 - a value a normalizer refuses compares as it is
                return canonicalize(value)

        now = norm(fresh.get(prop, _ABSENT))
        if now != norm(sent) and now != norm(stored.get(prop, _ABSENT)):
            return True
    return False


def _identifier_key(identifier: Any) -> str:
    """Identifiers are JSON values (a string, or an object of primary
    properties): equal identifiers, equal keys."""
    return json.dumps(identifier, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _concurrently(groups: list[tuple[str, str, set[str]]], one_type: Callable[..., dict[str, Any]],
                  backends: Mapping[str, Mapping[str, Any]],
                  clients: Mapping[str, BackendClient]) -> list[dict[str, Any]]:
    """``one_type`` for every (backend, type) group, concurrently: at most
    ``Describe.concurrency.max_inflight`` groups of one backend kind at a time
    (05; one at a time for a plain provider, whose tfplugin layer is not
    shared between threads). Results in ``groups`` order; the first failure in
    that order is raised, as the sequential loop would."""
    if len(groups) <= 1:
        return [one_type(*group) for group in groups]
    limits: dict[str, threading.Semaphore] = {}
    for backend_id, _, _ in groups:
        kind = backends[backend_id]["kind"]
        if kind not in limits:
            client = clients[kind]
            cap = 1 if getattr(client, "plain", False) else int(
                ((getattr(client, "description", None) or {}).get("concurrency") or {}).get("max_inflight") or 8)
            limits[kind] = threading.Semaphore(max(1, cap))

    def run(group: tuple[str, str, set[str]]) -> dict[str, Any]:
        with limits[backends[group[0]]["kind"]]:
            return one_type(*group)

    with ThreadPoolExecutor(max_workers=min(len(groups), _MAX_OBSERVE_THREADS),
                            thread_name_prefix="buldoz-observe") as pool:
        futures = [pool.submit(run, group) for group in groups]
        return [future.result() for future in futures]


def observe_children(
    *,
    rows: Mapping[str, Mapping[str, Any]],
    backends: Mapping[str, Mapping[str, Any]],
    clients: Mapping[str, BackendClient],
    registries: Mapping[str, Bundle],
    hmac_key: tuple[str, bytes],
    refresh: str = "full",
) -> dict[str, dict[str, dict[str, Any]]]:
    """Children of every live owned parent whose type declares collections
    (``refresh="none"``: nothing is read, no child drift is asserted).

    Returns ``{parent address: {collection: {"child_type", "mode", "complete",
    "items": [observation…]}}}``. ``complete`` is false when the read was
    partial (05): the planner then concludes nothing about extra children."""
    out: dict[str, dict[str, dict[str, Any]]] = {}
    if refresh == "none":
        return out
    for address, data in sorted(rows.items()):
        if data.get("status") not in _LIVE or not data.get("pid") or not data.get("type"):
            continue
        type_name = data["type"]
        entry = registries[type_name.split(":", 1)[0]].entry(type_name)
        collections = entry.get("collections") or {}
        if not collections:
            continue
        backend_id = data["backend"] if isinstance(data.get("backend"), str) else data.get("backend", {}).get("id")
        spec = backends.get(backend_id)
        if spec is None or spec["kind"] not in clients:
            continue
        client = clients[spec["kind"]]
        for name, collection in sorted(collections.items()):
            child_type = collection["child"]
            child_entry = registries[child_type.split(":", 1)[0]].entry(child_type)
            if "children_of" not in ((child_entry.get("observe") or {}).get("selectors") or []) \
                    or not client.supports(child_type, "children_of"):
                continue
            [result] = client.observe(backend_id, spec.get("config", {}), [{
                "type": child_type, "children_of": {"parent_pid": data["pid"], "collection": name},
            }])
            items = []
            for obs in result["observations"]:
                items.append({
                    "properties": _scrub(obs["properties"], obs.get("sensitive_paths", []), hmac_key,
                                         entry=child_entry),
                    "pid": obs["pid"], "identifier": obs["identifier"], "tags": dict(obs.get("tags", {})),
                    "at": _iso(obs.get("observed_at")), "via": obs.get("via", "bulk"),
                })
            out.setdefault(address, {})[name] = {
                "child_type": child_type, "mode": collection.get("mode", "additive"),
                "parent_property": list(collection.get("parent_property") or []),
                "complete": bool(result["done"]) and not result["partial"], "items": items,
            }
    return out
