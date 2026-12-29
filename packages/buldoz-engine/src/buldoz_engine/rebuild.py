"""``bdz state rebuild`` (03 § Rebuild; docs/plan/step13-rebuild.md).

Reconstructs a stack's ``resources`` rows from the cloud: objects proven ours
by their ownership markers (``by_owner``), children of owned parents'
``exclusive`` collections (``children_of``) and, with the program's IR,
natural-key types (``by_natural_key`` / ``by_ids``). Rebuilt rows have
``applied_unknown = true``: the next plan diffs desired vs observed only and
shows the differences as ``unverified`` (09), never as drift.

Never changes the cloud. Conflicts (two objects with one address) are
reported and never resolved; rows whose object is gone are reported
``vanished`` and kept unless ``prune``. ``dry_run`` writes nothing and only
reports coverage.

The owner sweep (one ``by_owner`` listing per type, thousands of types for a
cloud provider) is narrowed and parallel (03 § Rebuild, proposal): a provider
serving ``owned_types`` (05) names in one call the types holding our objects,
so only those (and the types its index does not cover) are listed; the
listings run concurrently under the backend's in-flight cap and the AIMD rate
of its ``observe`` family, like the executor's calls, and ``Throttled``
listings are retried. Results are taken in (backend, type) order, so the
report is the one a sequential sweep gives.
"""

from __future__ import annotations

import base64
import copy
import datetime as _dt
import hashlib
import json
import os
import re
import socket
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from buldoz_core.registry import Bundle
from buldoz_store.api import Conflict, ReadOnlyStore, Row, Store

from . import perf
from .backend import (
    BackendClient,
    IdentityMismatch,
    ProviderError,
    ReadRetry,
    RegistryMismatch,
    check_registry_entries,
)
from .credentials import CredentialError, PhaseAuth, ProviderResolver, SecretValues
from .crypto import EncryptionError, Keys, SealedStore
from .diff import tags_to_map
from .execute import _Inflight, new_run_id, with_backend_config
from .function_entries import type_refs
from .knowledge import (
    Knowledge,
    KnowledgeResolver,
    UnresolvableRef,
    contains_unknown,
    first_unknown,
    hmac_value,
    mask_echoes,
)
from .lock import LockFile
from .markers import encode
from .migrate import MigratingStore
from .normalize import normalize_property
from .plan import _deps_of, _export_changes
from .progress import progress_of
from .ratelimit import RateLimits
from .resolve import resolve
from .resolver import StaticResolver
from .run import _clients, _entry_file, _run_hmac_key, _SynthKnowledge, run_keys
from .sensitive import (
    MISSING,
    expand,
    get_at,
    is_marker,
    marker_paths,
    registry_covers,
    registry_sensitive,
    set_at,
)
from .state_copy import PartialCopy, refuse_partial
from .synth import run_synth

__all__ = ["RebuildReport", "rebuild"]

_LIVE = ("live", "partial", "tainted")
_DIGEST = re.compile(r"h-[a-z2-7]{52}")
# plan.schema.json `address` (IR address syntax)
_ADDRESS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*(:[A-Za-z0-9_.@+=-]+)?(/[A-Za-z0-9][A-Za-z0-9_.-]*(:[A-Za-z0-9_.@+=-]+)?)*")
_MAX_GENERATION = 64  # autoname generations tried to recover a row's generation
_NATURAL_GENERATIONS = 8  # autoname generations tried in natural-key lookups
_SWEEP_WORKERS = 32  # threads of the owner sweep (the in-flight cap per backend kind is the real bound)


@dataclass
class RebuildReport:
    status: str  # rebuilt | dry_run | refused
    run_id: str | None = None
    rows: list[dict[str, Any]] = field(default_factory=list)  # written (or would be, dry_run)
    kept: list[dict[str, Any]] = field(default_factory=list)  # existing rows left untouched
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    vanished: list[dict[str, Any]] = field(default_factory=list)
    moved: list[dict[str, Any]] = field(default_factory=list)  # moved tombstones recreated
    partial: list[dict[str, Any]] = field(default_factory=list)
    unproven: list[dict[str, Any]] = field(default_factory=list)
    coverage: dict[str, dict[str, Any]] = field(default_factory=dict)
    # export changes the program makes against the stored export set, ``{name,
    # change}``: rebuild never writes exports, the next apply does (16;
    # docs/plan/fix-engine-followups.md)
    exports: list[dict[str, Any]] = field(default_factory=list)
    # how the owner sweep ran (proposal): per backend {owner_index: used |
    # unsupported | disabled | failed, eligible, listed}, plus requests,
    # throttled, retries and peak_inflight per backend kind
    search: dict[str, Any] = field(default_factory=dict)
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _empty_coverage(strategy: str) -> dict[str, Any]:
    return {"strategy": strategy, "found": 0, "rows": 0, "rederived": 0, "unknown_address": 0, "conflicts": 0,
            "not_recoverable": 0, "unsupported": False, "unproven": 0, "not_discoverable": False}


def _now() -> str:
    return _dt.datetime.now(_dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _iso(value: Any) -> str:
    if isinstance(value, _dt.datetime):
        return value.astimezone(_dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return _now()


def _digest(value: str) -> str:
    """The codec's digest form (03 § Ownership codec), for synthetic addresses."""
    raw = base64.b32encode(hashlib.sha256(value.encode("utf-8")).digest()).decode().rstrip("=").lower()
    return "h-" + raw[:52]


def _backend_id(data: Mapping[str, Any]) -> str | None:
    backend = data.get("backend")
    return backend if isinstance(backend, str) else (backend or {}).get("id")


class _Rebuild:
    def __init__(self, *, store: Store, stack: str, store_id: str, bundles: Mapping[str, Bundle],
                 clients: Mapping[str, BackendClient], backends: Mapping[str, Mapping[str, Any]],
                 codecs: Mapping[str, Mapping[str, Any]], hmac_key: tuple[str, bytes],
                 resolved: dict[str, Any] | None, secrets: Any, report: RebuildReport,
                 keys: Keys | None = None, settings: Mapping[str, Any] | None = None):
        self.settings = dict(settings or {})
        self.store = store
        self.stack = stack
        self.store_id = store_id
        self.bundles = bundles
        self.clients = clients
        self.backends = backends
        self.codecs = codecs
        self.hmac_key = hmac_key
        self.keys = keys
        self.report = report
        self.has_ir = resolved is not None
        self.nodes: dict[str, dict[str, Any]] = {n["address"]: n for n in (resolved or {}).get("resources", [])}
        self.entries = {a: self._entry(n["type"]) for a, n in self.nodes.items()}
        ctx = {}
        for address, node in self.nodes.items():
            config = ((resolved or {}).get("backends", {}).get(node["backend"]) or {}).get("config", {})
            ctx[address] = {k: config.get(k, "") for k in ("partition", "account", "region")}
        self.ctx = ctx
        # rows seen by Knowledge: the rebuilt ones (for refs between natural keys)
        self.know_rows: dict[str, dict[str, Any]] = {}
        self.knowledge = Knowledge(nodes=self.nodes, entries=self.entries, ctx=ctx, rows=self.know_rows,
                                   observations=None, store_id=store_id, stack=stack, secrets=secrets,
                                   hmac_key=hmac_key)
        # discoveries: address -> [found item]; item = {backend, type, obs, how}
        self.found: dict[str, list[dict[str, Any]]] = {}
        self.found_pids: set[str] = set()
        # ours (store and stack markers) but without an address marker: (backend, type, obs)
        self.unaddressed: list[tuple[str, str, Mapping[str, Any]]] = []
        # type -> addresses rebuild cannot recover (state_only: IR nodes and state rows)
        self.unrecoverable: dict[str, set[str]] = {}

    # ------------------------------------------------------------------ helpers

    def _entry(self, type_name: str) -> dict[str, Any]:
        return self.bundles[type_name.split(":", 1)[0]].entry(type_name)

    def _coverage(self, type_name: str) -> dict[str, Any]:
        entry = self._entry(type_name)
        strategy = (entry.get("ownership") or {}).get("strategy", "state_only")
        return self.report.coverage.setdefault(type_name, _empty_coverage(strategy))

    def _scrub(self, obs: Mapping[str, Any], address: str) -> dict[str, Any]:
        """Observed properties as stored (15 § Storage classes). Rebuild does
        not know what was sent (``applied_unknown``), so a sensitive value read
        back is kept as an encrypted field of the row when store keys exist —
        it carries its HMAC, which is what the diff compares, so a given secret
        echoed back still compares equal to its desired HMAC — and as the HMAC
        alone in the legacy mode (no keys)."""
        given = self._sensitive_inputs(address)
        # echoed: a value the program sends as a sensitive value (a secret, a
        # literal it marks, a value derived from one) — HMAC of what came
        # back, at any depth (◆ DX audit E1)
        out = copy.deepcopy(mask_echoes(obs["properties"], given, self.hmac_key))
        marks = [tuple(p) for p in obs.get("sensitive_paths", []) if p]
        if obs.get("type"):
            marks += registry_sensitive(self._entry(obs["type"]))
        for path in sorted({p for pattern in marks for p in expand(pattern, out)}, key=len):
            value = get_at(out, path)
            if value is MISSING or value is None or is_marker(value):
                continue
            if self.keys is not None:
                set_at(out, path, self.keys.encrypt(self.stack, [self.store_id, self.stack, address,
                                                                 ["observed", *path]], value))
            else:
                set_at(out, path, hmac_value(*self.hmac_key, value))
        return out

    def _sensitive_inputs(self, address: str) -> dict[str, Any]:
        """The program's desired values that are sensitive (HMACs) for
        ``address`` — what an apply would have sent as such. Empty without the
        program, or when the value depends on something not found yet."""
        if address not in self.nodes:
            return {}
        try:
            desired = self.knowledge.desired(address)
        except UnresolvableRef:
            return {}
        out: dict[str, Any] = {}
        for k, v in (desired or {}).items():
            if marker_paths(v, ("hmac",)):  # an HMAC at any depth (◆ DX audit E1)
                out[k] = v
                continue
            # a ref to a sensitive attribute this rebuild cannot read (a
            # generated secret a provider returns once): still sensitive
            unk = first_unknown(v)
            if unk is not None and self._sensitive_at(unk["from"]["address"], unk["from"]["path"]):
                out[k] = {"$t": "hmac"}
        return out

    def _sensitive_at(self, address: str, path: list[Any]) -> bool:
        """Whether ``address``'s attribute at ``path`` is sensitive: marked by
        the registry for its type, or by the program on that node."""
        node = self.nodes.get(address)
        if node is None or not path:
            return False
        if any(list(p[:len(path)]) == list(path)[:len(p)] for p in node.get("sensitive_paths") or [] if p):
            return True
        return registry_covers(self.entries.get(address, {}), path)  # at any depth (◆ DX audit E1)

    def _add(self, address: str, backend_id: str, type_name: str, obs: Mapping[str, Any], how: str) -> None:
        if obs["pid"] in self.found_pids:
            # one object, one address (a parent walked twice, a key found twice)
            if any(i["obs"]["pid"] == obs["pid"] for i in self.found.get(address, [])):
                return
        self.found.setdefault(address, []).append({"backend": backend_id, "type": type_name, "obs": dict(obs),
                                                   "how": how})
        self.found_pids.add(obs["pid"])
        if address in self.nodes and not address.startswith("?"):
            self.know_rows[address] = {"status": "live", "pid": obs["pid"], "identifier": obs["identifier"],
                                       "observed": self._scrub(obs, address), "generation": 0}
            self.knowledge.invalidate()

    def _tags(self, entry: Mapping[str, Any], props: Mapping[str, Any]) -> dict[str, str]:
        own = entry.get("ownership") or {}
        tag_prop = (own.get("tag_property") or [None])[0]
        if not tag_prop:
            return {}
        tags = tags_to_map(props.get(tag_prop), own.get("tag_format"))
        return dict(tags) if isinstance(tags, Mapping) else {}

    def _ours(self, backend_id: str, tags: Mapping[str, str]) -> bool | None:
        """True: our markers; False: someone else's; None: no managed-by marker."""
        codec = self.codecs.get(backend_id) or {}
        keys = codec.get("keys") or {}
        if keys.get("managed_by") not in tags:
            return None
        return (tags.get(keys["managed_by"]) == encode(self.store_id, codec)
                and tags.get(keys.get("stack", "")) == encode(self.stack, codec))

    def _address_from_marker(self, backend_id: str, entry: Mapping[str, Any], marker: str,
                             props: Mapping[str, Any]) -> tuple[str, str]:
        codec = self.codecs.get(backend_id) or {}
        for address, node in self.nodes.items():
            if node["backend"] == backend_id and encode(address, codec) == marker:
                return address, "ir"
        field_path = (entry.get("ownership") or {}).get("address_field")
        if field_path:
            value = props.get(field_path[0])
            if isinstance(value, str) and encode(value, codec) == marker:
                return value, "address_field"
        if not _DIGEST.fullmatch(marker) and _ADDRESS.fullmatch(marker):
            return marker, "marker"
        return "?" + marker, "unknown"

    # ------------------------------------------------------------------ discovery

    def discover(self) -> None:
        self._owner_sweep()
        self._children()
        if self.has_ir:
            self._natural_keys()
        self._unaddressed()
        for address, node in self.nodes.items():
            if address in self.found:
                continue
            strategy = (self.entries[address].get("ownership") or {}).get("strategy")
            if strategy == "marker":
                self._coverage(node["type"])["unsupported"] = True
            elif strategy == "state_only":
                self.unrecoverable.setdefault(node["type"], set()).add(address)

    def count_unrecoverable(self) -> None:
        for type_name, addresses in self.unrecoverable.items():
            self._coverage(type_name)["not_recoverable"] = len(addresses)

    def _listable(self, client: BackendClient, type_name: str) -> bool:
        """Whether the owner sweep lists ``type_name`` (a type whose markers
        are tags and whose registry entry has a bulk ``by_owner`` selector)."""
        entry = self._entry(type_name)
        own = entry.get("ownership") or {}
        meta = entry.get("observe") or {}
        strategy = own.get("strategy")
        if strategy == "state_only":
            return False
        if strategy == "marker":
            return False  # no list-all selector yet (docs/plan/step13-rebuild.md § Limits)
        if not (strategy in ("tags", "natural_key") and own.get("tag_property") and meta.get("bulk")
                and "by_owner" in (meta.get("selectors") or [])):
            return False
        if not client.supports(type_name, "by_owner"):
            # WP-05: a plain provider without ListResource for this type cannot
            # list what this stack owns; only rows still in state are read.
            self._coverage(type_name)["not_discoverable"] = True
            return False
        return True

    def _owner_sweep(self) -> None:
        """Every listable type of every backend, listed by owner: narrowed by
        the provider's tag index when it serves one, run concurrently, taken
        in (backend, type) order."""
        limits = RateLimits()
        inflight: dict[str, _Inflight] = {}
        caps = self.settings.get("max_inflight") or {}
        for kind, client in self.clients.items():
            concurrency = (client.description or {}).get("concurrency") or {}
            limit = int(concurrency.get("max_inflight") or 8)
            if kind in caps:  # an engine setting may only lower it (05)
                limit = min(limit, int(caps[kind]))
            inflight[kind] = _Inflight(max(1, limit))
            limits.add_backend(kind, concurrency)
        stats = {"requests": 0, "throttled": 0, "retries": 0}
        lock = threading.Lock()
        jobs: list[tuple[str, Mapping[str, Any], BackendClient, str]] = []
        backends: dict[str, Any] = {}
        for backend_id, spec in sorted(self.backends.items()):
            bundle = self.bundles.get(spec["kind"])
            client = self.clients.get(spec["kind"])
            if bundle is None or client is None:
                continue
            listable = [t for t in type_refs(bundle.index) if self._listable(client, t)]
            index, status, error = self._owned_types(backend_id, spec, client, inflight[spec["kind"]])
            if index is not None:
                owned, complete = set(index["types"]), set(index["complete_for"])
                listed = [t for t in listable if t in owned or t not in complete]
            else:
                listed = listable
            backends[backend_id] = {"owner_index": status, "eligible": len(listable), "listed": len(listed)}
            if error is not None:
                backends[backend_id]["error"] = error
            jobs += [(backend_id, spec, client, t) for t in listed]

        def search(job: tuple[str, Mapping[str, Any], BackendClient, str]) -> dict[str, Any]:
            backend_id, spec, client, type_name = job
            codec = self.codecs.get(backend_id) or {}
            request = {"type": type_name,
                       "by_owner": {"store": encode(self.store_id, codec), "stack": encode(self.stack, codec)}}
            limiter = limits.family(spec["kind"], type_name, "observe")
            attempts = max(1, int(self.settings.get("max_attempts", 8)))
            for attempt in range(1, attempts + 1):
                if limiter is not None:
                    limiter.acquire()
                with inflight[spec["kind"]]:  # retried here, through the family's limiter
                    [result] = client.observe(backend_id, spec.get("config", {}), [request], attempts=1)
                throttled = [e for e in result["partial"] if e.get("class") == "Throttled"]
                transient = bool(result["partial"]) and all(
                    e.get("class") == "Transient" and not e.get("refresh_credentials") for e in result["partial"])
                with lock:
                    stats["requests"] += 1
                    stats["throttled"] += 1 if throttled else 0
                if not (throttled or transient):
                    if limiter is not None:
                        limiter.on_success()
                    return result
                # 05 § Error taxonomy: Throttled → lower the family's rate,
                # wait `retry_after`, list again (the whole selector: a partial
                # answer proves no absence); Transient → backoff, list again
                retry_after = max((e.get("retry_after") or 0.0) for e in result["partial"])
                if throttled and limiter is not None:
                    limiter.on_throttle(retry_after or None)
                if attempt < attempts:
                    with lock:
                        stats["retries"] += 1
                    if not throttled or limiter is None:  # a throttled family: the limiter holds it back
                        time.sleep(client.read_retry.pause(attempt, retry_after, bool(throttled)))
            return result

        workers = max(1, min(_SWEEP_WORKERS, len(jobs), sum(i.limit for i in inflight.values()) or 1))
        if workers == 1:
            results = [search(job) for job in jobs]
        else:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="buldoz-rebuild") as pool:
                results = list(pool.map(search, jobs))
        for (backend_id, _spec, _client, type_name), result in zip(jobs, results, strict=True):
            self._take_owned(backend_id, type_name, result)
        self.report.search = {"backends": backends, **stats,
                              "peak_inflight": {k: i.peak for k, i in sorted(inflight.items()) if i.peak}}

    def _owned_types(self, backend_id: str, spec: Mapping[str, Any], client: BackendClient, inflight: _Inflight
                     ) -> tuple[dict[str, list[str]] | None, str, dict[str, Any] | None]:
        """The provider's tag index for this backend instance (05 § owned_types):
        ``(index or None, status, error)``. Throttled: retried; any other
        error: no index, every type is listed (the answer stays complete)."""
        if not self.settings.get("owner_index", True):
            return None, "disabled", None
        codec = self.codecs.get(backend_id) or {}
        attempts = max(1, int(self.settings.get("max_attempts", 8)))
        attempt = 0
        while True:
            attempt += 1
            try:
                with inflight:
                    index = client.owned_types(backend_id, spec.get("config", {}),
                                               store=encode(self.store_id, codec), stack=encode(self.stack, codec))
            except ProviderError as exc:
                if exc.error_class != "Throttled" or attempt >= attempts:
                    return None, "failed", exc.to_dict()
                time.sleep(client.read_retry.pause(attempt, exc.retry_after or 0.0, throttled=True))
                continue
            return index, "unsupported" if index is None else "used", None

    def _take_owned(self, backend_id: str, type_name: str, result: Mapping[str, Any]) -> None:
        """Record what one by-owner listing found."""
        entry = self._entry(type_name)
        codec = self.codecs.get(backend_id) or {}
        keys = codec.get("keys") or {}
        if result["partial"]:
            self.report.partial.append({"backend": backend_id, "type": type_name, "selector": "by_owner",
                                        "errors": result["partial"]})
        cov = None
        for obs in result["observations"]:
            tags = dict(obs.get("tags") or self._tags(entry, obs["properties"]))
            if self._ours(backend_id, tags) is not True:
                continue  # RB-05: another store or stack (defensive: providers filter already)
            marker = tags.get(keys.get("address", ""))
            if not marker:
                self.unaddressed.append((backend_id, type_name, obs))
                continue
            address, how = self._address_from_marker(backend_id, entry, marker, obs["properties"])
            cov = cov or self._coverage(type_name)
            cov["found"] += 1
            if how == "unknown":
                cov["unknown_address"] += 1
            self._add(address, backend_id, type_name, obs, how)

    def _unaddressed(self) -> None:
        """Objects carrying our store and stack markers but no address marker
        (removed out of band: M4 night of 12-17, a VPC no sweep could delete):
        ours, so never silently dropped. Unless a natural-key lookup placed
        them, they become ``owned, address unknown`` rows (``?`` + the digest
        of their pid), which the plan lists and can delete (03 § Rebuild)."""
        for backend_id, type_name, obs in self.unaddressed:
            if obs["pid"] in self.found_pids:
                continue
            cov = self._coverage(type_name)
            cov["found"] += 1
            cov["unknown_address"] += 1
            self._add("?" + _digest(obs["pid"]), backend_id, type_name, obs, "unknown")

    def _parents(self) -> list[tuple[str, str, str, str]]:
        """(address, backend id, type, pid) of every owned parent: found now or already in state."""
        out = {}
        for address, items in self.found.items():
            if len(items) == 1:
                item = items[0]
                out[item["obs"]["pid"]] = (address, item["backend"], item["type"], item["obs"]["pid"])
        for row in self.store.list_resources(self.stack):
            data = row.data
            if data.get("status") in _LIVE and data.get("pid") and data["pid"] not in out and data.get("type"):
                out[data["pid"]] = (row.address, _backend_id(data), data["type"], data["pid"])
        return sorted(out.values())

    def _children(self) -> None:
        for parent_address, backend_id, parent_type, parent_pid in self._parents():
            spec = self.backends.get(backend_id or "")
            if spec is None or spec["kind"] not in self.clients or parent_type.split(":", 1)[0] not in self.bundles:
                continue
            collections = self._entry(parent_type).get("collections") or {}
            for name, collection in sorted(collections.items()):
                if collection.get("mode") != "exclusive":
                    continue
                child_type = collection["child"]
                child_entry = self._entry(child_type)
                if "children_of" not in ((child_entry.get("observe") or {}).get("selectors") or []):
                    continue
                if not self.clients[spec["kind"]].supports(child_type, "children_of"):
                    self._coverage(child_type)["not_discoverable"] = True
                    continue
                [result] = self.clients[spec["kind"]].observe(backend_id, spec.get("config", {}), [{
                    "type": child_type, "children_of": {"parent_pid": parent_pid, "collection": name},
                }])
                if result["partial"]:
                    self.report.partial.append({"backend": backend_id, "type": child_type,
                                                "selector": "children_of", "errors": result["partial"]})
                for obs in result["observations"]:
                    cov = self._coverage(child_type)
                    cov["found"] += 1
                    address = self._child_address(parent_address, child_type, child_entry, obs)
                    if address is None:
                        continue  # undeclared child: drift for the next plan (09)
                    cov["rederived"] += 1
                    if address.startswith("?"):
                        cov["unknown_address"] += 1
                    self._add(address, backend_id, child_type, obs, "parent")

    def _child_address(self, parent_address: str, child_type: str, child_entry: Mapping[str, Any],
                       obs: Mapping[str, Any]) -> str | None:
        if not self.has_ir:
            return "?" + _digest(obs["pid"])
        natural = [p[0] if isinstance(p, list) else p for p in (child_entry.get("identity") or {}).get("natural_key") or []]
        ref_prop = (((child_entry.get("ownership") or {}).get("parent") or {}).get("ref_property") or [None])[0]
        meta = child_entry.get("properties", {})
        props = obs["properties"]
        for address, node in self.nodes.items():
            if node["type"] != child_type:
                continue
            raw_ref = node.get("properties", {}).get(ref_prop) if ref_prop else None
            if isinstance(raw_ref, Mapping) and raw_ref.get("$t") == "ref" and raw_ref["address"] != parent_address:
                continue
            try:
                desired = self.knowledge.desired(address)
            except UnresolvableRef:
                continue
            if not natural or any(contains_unknown(desired.get(p)) for p in natural):
                continue
            if all(self._same(desired.get(p), props.get(p), meta.get(f"/{p}", {}), address) for p in natural):
                return address
        return None

    def _same(self, desired: Any, observed: Any, meta: Mapping[str, Any], address: str) -> bool:
        ctx = self.ctx.get(address, {})
        try:
            return normalize_property(desired, meta, ctx) == normalize_property(observed, meta, ctx)
        except Exception:  # noqa: BLE001 - a value the normalizer refuses: compare raw
            return desired == observed

    def _natural_keys(self) -> None:
        """IR nodes not found yet whose type has a natural key, repeated until no
        progress (a member's key refers to its group's id, found earlier)."""
        progress = True
        tried: set[str] = set()
        while progress:
            progress = False
            for address in sorted(self.nodes):
                if address in self.found or address in tried:
                    continue
                node = self.nodes[address]
                entry = self.entries[address]
                own = entry.get("ownership") or {}
                if own.get("strategy") in ("state_only", "marker", "parent_exclusive"):
                    continue
                natural = [p[0] if isinstance(p, list) else p
                           for p in (entry.get("identity") or {}).get("natural_key") or []]
                if not natural:
                    continue
                keys = self._candidate_keys(address, natural)
                if keys is None:
                    continue  # refers to something not found yet
                tried.add(address)
                if self._lookup(address, node, entry, natural, keys):
                    progress = True

    def _candidate_keys(self, address: str, natural: list[str]) -> list[dict[str, Any]] | None:
        node = self.nodes[address]
        autonamed = any(isinstance(node.get("properties", {}).get(p), Mapping)
                        and node["properties"][p].get("$t") == "autoname" for p in natural)
        out: list[dict[str, Any]] = []
        for generation in range(_NATURAL_GENERATIONS if autonamed else 1):
            self.know_rows[address] = {"status": "live", "generation": generation}
            self.knowledge.invalidate()
            try:
                desired = self.knowledge.desired(address)
            except UnresolvableRef:
                return None
            finally:
                self.know_rows.pop(address, None)
                self.knowledge.invalidate()
            if any(contains_unknown(desired.get(p)) or desired.get(p) is None for p in natural):
                return None
            key = {p: desired[p] for p in natural}
            if key not in out:
                out.append(key)
        return out

    def _lookup(self, address: str, node: Mapping[str, Any], entry: Mapping[str, Any], natural: list[str],
                keys: list[dict[str, Any]]) -> bool:
        backend_id = node["backend"]
        spec = self.backends.get(backend_id)
        if spec is None or spec["kind"] not in self.clients:
            return False
        selectors = (entry.get("observe") or {}).get("selectors") or []
        primary = [p[0] if isinstance(p, list) else p for p in (entry.get("identity") or {}).get("primary") or []]
        if "by_natural_key" in selectors and self.clients[spec["kind"]].supports(node["type"], "by_natural_key"):
            request = {"type": node["type"], "by_natural_key": keys}
        elif set(natural) == set(primary) and "by_ids" in selectors:
            request = {"type": node["type"], "by_ids": keys}
        else:
            return False
        [result] = self.clients[spec["kind"]].observe(backend_id, spec.get("config", {}), [request])
        if result["partial"]:
            self.report.partial.append({"backend": backend_id, "type": node["type"],
                                        "selector": next(k for k in request if k != "type"),
                                        "errors": result["partial"]})
        codec = self.codecs.get(backend_id) or {}
        keys_of = codec.get("keys") or {}
        strategy = (entry.get("ownership") or {}).get("strategy")
        cov = self._coverage(node["type"])
        added = False
        for obs in result["observations"]:
            if obs["pid"] in self.found_pids:
                continue
            tags = dict(obs.get("tags") or self._tags(entry, obs["properties"]))
            ours = self._ours(backend_id, tags)
            if ours is False:
                continue  # another store's or stack's object with the same key
            marker = tags.get(keys_of.get("address", ""))
            if ours is True and marker and marker != encode(address, codec):
                continue  # ours, but for another address (none: removed out of band, the next plan restores it)
            if ours is None and strategy != "natural_key":
                # a tags type without markers is not proven ours
                cov["unproven"] += 1
                self.report.unproven.append({"address": address, "type": node["type"], "pid": obs["pid"]})
                continue
            cov["found"] += 1
            cov["rederived"] += 1
            self._add(address, backend_id, node["type"], obs, "natural_key")
            added = True
        return added

    # ------------------------------------------------------------------ rows

    def _generation(self, address: str, observed: Mapping[str, Any]) -> int:
        node = self.nodes.get(address)
        if node is None:
            return 0
        autonamed = [(p, v) for p, v in node.get("properties", {}).items()
                     if isinstance(v, Mapping) and v.get("$t") == "autoname"]
        if not autonamed:
            return 0
        for generation in range(_MAX_GENERATION):
            self.know_rows[address] = {"status": "live", "generation": generation}
            try:
                if all(self.knowledge.autoname(address, (p,), v) == observed.get(p) for p, v in autonamed):
                    return generation
            except UnresolvableRef:
                return 0
            finally:
                self.know_rows.pop(address, None)
        return 0

    def _owned_tags(self, address: str, backend_id: str, entry: Mapping[str, Any]) -> list[str]:
        own = entry.get("ownership") or {}
        tag_prop = (own.get("tag_property") or [None])[0]
        if not tag_prop:
            return []
        keys = set(((self.codecs.get(backend_id) or {}).get("keys") or {}).values())
        if address in self.nodes:
            try:
                desired = self.knowledge.desired(address)
            except UnresolvableRef:
                desired = {}
            tags = tags_to_map(desired.get(tag_prop), own.get("tag_format"))
            if isinstance(tags, Mapping) and tags.get("$t") is None:
                keys |= set(tags)
        return sorted(keys)

    def row_data(self, address: str, item: Mapping[str, Any]) -> dict[str, Any]:
        obs = item["obs"]
        entry = self._entry(item["type"])
        node = self.nodes.get(address)
        observed = self._scrub(obs, address)
        data: dict[str, Any] = {
            "type": item["type"],
            "backend": item["backend"],
            "pid": obs["pid"],
            "identifier": obs["identifier"],
            "status": "live",
            "applied_inputs": None,
            "applied_hash": None,
            "applied_unknown": True,
            "observed": observed,
            "observed_at": _iso(obs.get("observed_at")),
            "observed_via": obs.get("via", "bulk"),
            "lifecycle": dict(node.get("lifecycle", {})) if node else {},
            "deps": sorted(_deps_of(node)) if node else [],
            "origin": dict(node.get("origin") or {}) if node else {"file": "<rebuild>", "line": 1},
            "owned_tags": self._owned_tags(address, item["backend"], entry),
            "generation": self._generation(address, obs["properties"]),
            "row_schema": 1,
        }
        if obs.get("etag"):
            data["observed_etag"] = obs["etag"]
        return with_backend_config(data, self.backends)


def rebuild(
    program: str | Path | None,
    *,
    stack: str,
    store: Store,
    providers: Mapping[str, Any],
    registries: Mapping[str, str | Path],
    backends: Mapping[str, Mapping[str, Any]] | None = None,
    project: str = "default",
    config: Mapping[str, Any] | None = None,
    secrets: Mapping[str, Any] | None = None,
    settings: Mapping[str, Any] | None = None,
    answers: Mapping[str, Any] | None = None,
    mode: str = "resolve",
    lock_path: str | Path | None = None,
    synth_timeout: float = 120.0,
    dry_run: bool = False,
    prune: bool = False,
) -> RebuildReport:
    """Rebuild ``stack``'s rows. ``program`` None: rebuild without the IR
    (``backends`` then names the backend instances to search)."""
    settings = dict(settings or {})
    if dry_run:
        store = ReadOnlyStore(store)
    bundles = {ns: Bundle.open(str(path)) for ns, path in registries.items()}
    meta, _ = store.meta()
    store_id = meta["store_id"]
    report = RebuildReport("dry_run" if dry_run else "rebuilt")
    try:
        refuse_partial(meta)  # an unfinished `bdz state copy` target (fix-engine-followups)
    except PartialCopy as exc:
        report.status, report.message = "refused", str(exc)
        return report

    progress = progress_of(settings)
    progress.phase("starting providers")
    with perf.phase("provider.start"):
        clients, started = _clients(providers, registries)  # the bundles the engine uses (05 § describe)
    all_backends: dict[str, Any] = dict(backends or {})
    auth = PhaseAuth(settings.get("credentials"), clients, all_backends)
    for kind, client in clients.items():
        client.refresher = lambda backend_id, phase, kind=kind: auth.refresh(kind, backend_id, phase)
        client.freshener = auth.fresh
        client.read_retry = ReadRetry.from_settings(settings)  # 05 § observe ◆
        client.progress = progress
    try:
        try:  # 05 § describe: a rebuild may read every type of the bundles
            check_registry_entries(clients, {t: h for b in bundles.values() for t, h in b.index.items()})
        except RegistryMismatch as exc:
            report.status, report.message = "refused", str(exc)
            return report
        # 15 § Keys: rebuilt rows use the store's keys like an apply (the
        # HMAC key, encrypted fields, `full` sealing, row migrations).
        keys = run_keys(store, store_id, settings, auth, create=not dry_run, secrets=True)
        try:
            hmac_key = _run_hmac_key(settings, keys, False, plan_only=dry_run, store=store)
        except EncryptionError as exc:
            report.status = "refused"
            report.message = str(exc)
            return report
        hmac_key = hmac_key or ("none", b"")
        if keys is not None and keys.mode == "full":
            store = SealedStore(store, keys, store_id)
        store = MigratingStore(store)
        resolved = None
        secret_values = SecretValues(secrets, auth=auth)
        if program is not None:
            entry = _entry_file(program)
            # a project provider's namespace: the default backend {kind, config: {}} (19, as run.py)
            from .run import project_mark

            project_ns = {kind for kind, spec in providers.items() if isinstance(spec, Mapping) and spec.get("project")}
            hello = {
                "stack": stack, "project": project, "backends": {}, "config": dict(config or {}),
                "registries": {ns: {"root": json.loads((Path(p) / "manifest.json").read_text())["root"],
                                    "path": str(p), **(project_mark(providers[ns]) if ns in project_ns else {})}
                               for ns, p in registries.items()},
            }
            rows = {r.address: r.data for r in store.list_resources(stack, include_gone=True)}
            knowledge = _SynthKnowledge(bundles, rows=rows, store_id=store_id, stack=stack, secrets=secret_values,
                                        hmac_key=hmac_key)
            base = ProviderResolver(StaticResolver(answers=dict(answers or {})), clients=clients, auth=auth)
            lock = LockFile.load(str(lock_path or entry.parent / "buldoz.lock"))
            progress.phase("synthesizing")
            with perf.phase("synth"):
                synth = run_synth(entry, hello=hello, resolver=KnowledgeResolver(base, knowledge), lock=lock,
                                  mode=mode, timeout=synth_timeout)
            all_backends.update(synth.ir.get("backends", {}))
            with perf.phase("resolve"):
                resolved, _ = resolve(synth.ir, bundles)
            report.exports = [{"name": c["name"], "change": c["change"]} for c in
                              _export_changes(resolved.get("outputs") or {}, store.get_exports(stack)[0], {})]
        for data in (r.data for r in store.list_resources(stack)):
            backend_id = _backend_id(data)
            if data.get("status") in _LIVE and backend_id and backend_id not in all_backends:
                report.status = "refused"
                report.message = (f"state rows use backend {backend_id!r}, which is not configured "
                                  "(pass it in `backends=`)")
                return report
        if not all_backends:
            report.status = "refused"
            report.message = "no backend to search: give the program, or `backends=`"
            return report
        codecs = {}
        try:
            for backend_id in sorted(all_backends):
                codecs[backend_id] = auth.ensure(backend_id, "observe")["ownership_codec"]
        except (IdentityMismatch, CredentialError) as exc:
            report.status = "refused"
            report.message = str(exc)
            return report
        codecs = {**codecs, **settings.get("ownership_codecs", {})}
        work = _Rebuild(store=store, stack=stack, store_id=store_id, bundles=bundles, clients=clients,
                        backends=all_backends, codecs=codecs, hmac_key=hmac_key, resolved=resolved,
                        secrets=secret_values, report=report, keys=keys, settings=settings)
        progress.phase("searching backends")
        with perf.phase("rebuild.discover"):
            work.discover()
        progress.phase("writing rows")
        with perf.phase("rebuild.write"):
            _apply(work, store=store, stack=stack, bundles=bundles, clients=clients, backends=all_backends,
                   dry_run=dry_run, prune=prune, settings=settings, report=report)
        return report
    finally:
        with perf.phase("provider.stop"):
            for client in started:
                client.close()


def _apply(work: _Rebuild, *, store: Store, stack: str, bundles: Mapping[str, Bundle],
           clients: Mapping[str, BackendClient], backends: Mapping[str, Mapping[str, Any]], dry_run: bool,
           prune: bool, settings: Mapping[str, Any], report: RebuildReport) -> None:
    """Compare discoveries with the stack's rows, then write (unless dry_run)."""
    existing = {r.address: r for r in store.list_resources(stack, include_gone=True)}
    live_by_pid = {r.data["pid"]: r for r in existing.values()
                   if r.data.get("status") in _LIVE and r.data.get("pid")}
    writes: list[tuple[str, dict[str, Any], Row | None]] = []
    drops: list[Row] = []  # `?<digest>` rows superseded by an addressed row

    for address in sorted(work.found):
        items = work.found[address]
        pids = sorted({i["obs"]["pid"] for i in items})
        if len(pids) > 1:
            report.conflicts.append({"address": address, "type": items[0]["type"], "pids": pids})
            work._coverage(items[0]["type"])["conflicts"] += 1
            continue
        item = items[0]
        pid = pids[0]
        holder = live_by_pid.get(pid)
        if holder is not None and not (holder.address.startswith("?") and not address.startswith("?")):
            report.kept.append({"address": holder.address, "type": item["type"], "pid": pid,
                                "reason": "already tracked"})
            continue
        if holder is not None:
            drops.append(holder)
        row = existing.get(address)
        if row is not None and row.data.get("status") in _LIVE:
            # the address is tracked by another object: state wins, report it
            report.conflicts.append({"address": address, "type": item["type"],
                                     "pids": sorted({pid, row.data.get("pid") or ""}), "reason": "state row"})
            work._coverage(item["type"])["conflicts"] += 1
            continue
        data = work.row_data(address, item)
        writes.append((address, data, row))
        work._coverage(item["type"])["rows"] += 1
        report.rows.append({"address": address, "type": item["type"], "backend": item["backend"], "pid": pid,
                            "how": item["how"]})

    # rows not found: state_only kept; others confirmed absent by identifier → vanished
    vanish: list[Row] = []
    partial_types = {(p["backend"], p["type"]) for p in report.partial}
    for address, row in sorted(existing.items()):
        data = row.data
        if data.get("status") not in _LIVE or not data.get("pid") or data["pid"] in work.found_pids:
            continue
        if row in drops:
            continue
        type_name = data.get("type") or ""
        ns = type_name.split(":", 1)[0]
        if ns not in bundles:
            continue
        strategy = (bundles[ns].entry(type_name).get("ownership") or {}).get("strategy")
        if strategy == "state_only":
            work.unrecoverable.setdefault(type_name, set()).add(address)
            report.kept.append({"address": address, "type": type_name, "pid": data["pid"], "reason": "state_only"})
            continue
        backend_id = _backend_id(data)
        spec = backends.get(backend_id or "")
        if spec is None or spec["kind"] not in clients or data.get("identifier") is None:
            continue
        if (backend_id, type_name) in partial_types:
            continue  # 05: no absence from an incomplete read
        [result] = clients[spec["kind"]].observe(backend_id, spec.get("config", {}),
                                                 [{"type": type_name, "by_ids": [data["identifier"]]}])
        if result["partial"] or not result["done"]:
            report.partial.append({"backend": backend_id, "type": type_name, "selector": "by_ids",
                                   "errors": result["partial"]})
            continue
        if result["observations"]:
            report.kept.append({"address": address, "type": type_name, "pid": data["pid"],
                                "reason": "found by identifier, markers missing"})
            continue
        report.vanished.append({"address": address, "type": type_name, "pid": data["pid"], "pruned": prune})
        if prune:
            vanish.append(row)

    work.count_unrecoverable()

    # moved tombstones (14 § Rebuild): other stacks' live rows that came from here
    tombstones: list[tuple[str, dict[str, Any]]] = []
    written = {a for a, _, _ in writes}
    for other in store.list_stacks():
        if other == stack:
            continue
        for row in store.list_resources(other):
            data = row.data
            if data.get("status") not in _LIVE:
                continue
            for alias in data.get("aliases") or []:
                src_stack, _, src_address = str(alias).partition("//")
                if src_stack != stack or src_address in written:
                    continue
                current = existing.get(src_address)
                if current is not None and current.data.get("status") != "gone":
                    continue
                if current is not None and (current.data.get("tombstone") or {}).get("reason") == "moved":
                    continue
                tombstones.append((src_address, {
                    "type": data.get("type"), "backend": data.get("backend"), "pid": data.get("pid"),
                    "identifier": data.get("identifier"), "status": "gone", "row_schema": 1,
                    "origin": dict(data.get("origin") or {"file": "<rebuild>", "line": 1}),
                    "tombstone": {"at": _now(), "run": None, "reason": "moved",
                                  "to": {"stack": other, "address": row.address}},
                }))
                report.moved.append({"address": src_address, "to": {"stack": other, "address": row.address}})

    if dry_run:
        return

    run_id = new_run_id()
    report.run_id = run_id
    holder = {"run_id": run_id, "host": socket.gethostname(), "pid": os.getpid()}
    lease = store.acquire(stack, "", "exclusive", holder, float(settings.get("lease_ttl", 60.0)))
    try:
        store.begin_run({"run_id": run_id, "stack": stack, "kind": "rebuild", "status": "running",
                         "subtrees": [""], "started_at": _now(),
                         "actor": {"host": holder["host"], "pid": holder["pid"],
                                   "engine": "buldoz-engine (python)"}})
        # Every write is a compare-and-set on the version the decision above
        # was made from (read before the lease): a row an apply changed since
        # is left as it is and reported, never overwritten (03 § Rebuild).
        def guarded(address: str, write: Callable[[], Any]) -> bool:
            try:
                write()
                return True
            except Conflict as exc:
                report.conflicts.append({"address": address, "reason": "changed during rebuild",
                                         "current_version": exc.details.get("current_version")})
                return False

        for row in drops:
            guarded(row.address, lambda row=row: store.delete_resource(stack, row.address, row.row_version,
                                                                       lease.fence))
        for address, data, row in writes:
            data = {**data, "applied_run": run_id}
            if not guarded(address, lambda address=address, data=data, row=row: store.put_resource(
                    stack, address, data, row.row_version if row is not None else None, lease.fence)):
                report.rows = [r for r in report.rows if r["address"] != address]
        for row in vanish:
            data = {**row.data, "status": "gone", "tombstone": {"at": _now(), "run": run_id, "reason": "vanished"}}
            guarded(row.address, lambda row=row, data=data: store.put_resource(stack, row.address, data,
                                                                               row.row_version, lease.fence))
        for address, data in tombstones:
            data["tombstone"]["run"] = run_id
            current = existing.get(address)
            guarded(address, lambda address=address, data=data, current=current: store.put_resource(
                stack, address, data, current.row_version if current is not None else None, lease.fence))
        summary = {"rows": len(writes), "kept": len(report.kept), "conflicts": len(report.conflicts),
                   "vanished": len(report.vanished), "pruned": len(vanish), "moved": len(tombstones),
                   "partial": len(report.partial)}
        store.end_run(run_id, "finished", summary)
    except BaseException:
        try:
            store.end_run(run_id, "failed", {})
        except Exception:  # noqa: BLE001 - the run record may not exist yet
            pass
        raise
    finally:
        try:
            store.release(lease)
        except Exception:  # noqa: BLE001 - expired: nothing to release
            pass
