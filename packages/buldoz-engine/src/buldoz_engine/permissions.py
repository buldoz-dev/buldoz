"""Permission requirements: the neutral model (18, proposal; M7.1).

What a stack's identities need, per phase, computed without credentials and
without any cloud call:

- **stack mode** (``stack_requirements``): every operation the stack's types
  may need — from the IR (synth), the stack's rows (deletes of rows the
  program dropped, deposed objects) and the lock file (inventories, lookups);
- **plan mode** (``plan_requirements``): exactly what applying a plan file
  needs, from its actions and the registry entries it embeds (08).

Sources, per backend kind and type (18 § Where requirements come from): the
provider's ``permissions`` capability (level 3, M7.2: one ``Permissions``
call per backend instance, every (type, operation) a query carrying the
values the IR or the plan knows, the identifier when the store's row has
one, and the stack's encoded markers — the provider's ``Describe`` codec:
offline, no ``WhoAmI``); a plain provider's overlay ``permissions`` section
(level 2, 05 § Plain-provider overlay); the registry's ``api_calls`` (level
1: every resource ``any``, no condition, certainty ``possible``; also what a
provider answers ``unsupported``); else the type is listed unknown (level
0). A plain Terraform provider makes its own calls, not the ones a Buldoz
provider's registry lists: in plain mode only the overlay counts.

Actions, resources and condition keys are **opaque** strings here: compared
byte for byte, patterns matched with the neutral grammar (``*`` = any run of
characters). ``aggregate`` deduplicates, subsumes and orders (18 §
Aggregation); the output is deterministic (same inputs, same JCS bytes).
The document shape: ``docs/specs/m0/permissions.schema.json``.
"""

from __future__ import annotations

import contextlib
import functools
import json
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from buldoz_core import canonicalize

__all__ = [
    "CHECK_MODES", "PHASES", "KindSource", "PermissionsError", "aggregate", "check", "check_requirements",
    "check_summary", "check_text", "document", "findings", "gate", "open_sources", "permissions_preflight", "plan_field",
    "plan_objects", "pre_apply_check", "check_mode", "field_wanted",
    "plan_requirements", "provider_sources", "refusal_message", "render_documents", "render_text",
    "selector_covers", "settings_of", "source_of", "stack_requirements", "store_requirements", "warnings_of",
]

PHASES = ("resolve", "observe", "secrets", "apply", "state_read", "state_write")
READ_ONLY_PHASES = frozenset({"resolve", "observe"})
WRITE_LABELS = frozenset({"write", "tagging", "permission_management"})
_CERTAINTY = {"always": 0, "conditional": 1, "possible": 2}  # strongest first
_LEVELS = {"none": 0, "registry": 1, "overlay": 2, "provider": 3}
_ROW_LIVE = ("live", "partial", "tainted", "creating", "deleting", "moving")
STORE_BACKEND = "store"


class PermissionsError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- aggregation (18 § Aggregation)


def _jcs(value: Any) -> bytes:
    return canonicalize(value)


def _fast_key(value: Any) -> str:
    """An equality key (sorted-key JSON): the aggregation's dedup and
    condition sets, ~10× cheaper than JCS; the output order stays JCS's."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _canon_condition(cond: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(cond)
    for key in ("values", "keys"):
        if key in out:
            out[key] = sorted(str(v) for v in out[key])
    return out


def _canon(req: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(req)
    out["conditions"] = sorted((_canon_condition(c) for c in req.get("conditions") or []), key=_jcs)
    out["labels"] = sorted(set(req.get("labels") or []))
    out["why"] = list(req.get("why") or [])
    return out


def _cond_keys(req: Mapping[str, Any]) -> frozenset[str]:
    return frozenset(_fast_key(c) for c in req["conditions"])


def _why_key(why: Mapping[str, Any]) -> tuple[str, ...]:
    return (str(why.get("address", "")), str(why.get("operation", "")), str(why.get("action_id", "")),
            str(why.get("type", "")), str(why.get("note", "")))


def _sorted_whys(whys: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    unique = {_fast_key(dict(w)): dict(w) for w in whys}
    return sorted(unique.values(), key=_why_key)


def _merge(into: dict[str, Any], other: Mapping[str, Any]) -> None:
    """``other``'s need is met by ``into``: provenance moves over; certainty
    takes the strongest, contingent stays only if both were, labels unite."""
    into["why"] = into["why"] + list(other["why"])
    if _CERTAINTY[other["certainty"]] < _CERTAINTY[into["certainty"]]:
        into["certainty"] = other["certainty"]
    into["contingent"] = bool(into["contingent"] and other["contingent"])
    into["labels"] = sorted(set(into["labels"]) | set(other["labels"]))


@functools.lru_cache(maxsize=4096)
def _pattern_regex(pattern: str) -> re.Pattern[str]:
    return re.compile(".*".join(re.escape(part) for part in pattern.split("*")), re.DOTALL)


def selector_covers(broad: Mapping[str, Any], narrow: Mapping[str, Any]) -> bool:
    """Does ``broad`` authorize everything ``narrow`` does? ``any`` covers
    all; a pattern covers an exact string it matches and a pattern every
    expansion of which it matches (its literals never match ``narrow``'s
    ``*``: only its own ``*`` can, so the answer is never a false yes)."""
    if broad.get("any"):
        return True
    if narrow.get("any"):
        return False
    target = narrow.get("exact", narrow.get("pattern"))
    if "exact" in broad:
        return "exact" in narrow and narrow["exact"] == broad["exact"]
    return _pattern_regex(str(broad["pattern"])).fullmatch(str(target)) is not None


def _breadth(req: Mapping[str, Any]) -> tuple[Any, ...]:
    """Broadest first: a requirement that covers another always sorts before it
    (fewer literal characters, fewer conditions), so one pass finds survivors."""
    sel = req["resource"]
    if sel.get("any"):
        rank, literals = 0, 0
    elif "pattern" in sel:
        rank, literals = 1, len(str(sel["pattern"]).replace("*", ""))
    else:
        rank, literals = 2, len(str(sel["exact"]))
    return (len(req["conditions"]), rank, literals, _fast_key(req["resource"]), _fast_key(req["conditions"]))


def check_phases(reqs: Iterable[Mapping[str, Any]]) -> None:
    """18 § Operations and phases: read-only phases hold no write."""
    for req in reqs:
        bad = sorted(set(req.get("labels") or []) & WRITE_LABELS)
        if req.get("phase") in READ_ONLY_PHASES and bad:
            raise PermissionsError(
                "permissions.phase_violation",
                f"{req.get('backend')}: {req.get('action')} is labelled {', '.join(bad)} for the read-only phase "
                f"{req.get('phase')} ({', '.join(str(w.get('operation')) for w in req.get('why') or [])})")


def aggregate(reqs: Iterable[Mapping[str, Any]], *, exclude_contingent: bool = False) -> list[dict[str, Any]]:
    """Dedup on ``(backend, phase, action, resource, conditions)``, then drop
    every requirement another one of the same ``(backend, phase, action)``
    covers with a subset of its conditions (its ``why`` moves to the
    survivor; never the other way round), then order. No action wildcard,
    no cross-phase or cross-backend merge. ``exclude_contingent`` drops what
    is still contingent after merging."""
    items = [_canon(r) for r in reqs]
    check_phases(items)
    dedup: dict[tuple[Any, ...], dict[str, Any]] = {}
    for req in items:
        key = (req["backend"], req["phase"], req["action"], _fast_key(req["resource"]), _fast_key(req["conditions"]))
        if key in dedup:
            _merge(dedup[key], req)
        else:
            dedup[key] = req
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for req in dedup.values():
        groups.setdefault((req["backend"], req["phase"], req["action"]), []).append(req)
    out: list[dict[str, Any]] = []
    for group in groups.values():
        # an exact selector covers only itself: survivors are looked up among
        # the broad ones and the same exact string (◆ M7.3: a plan of 1,000
        # creates made this quadratic pass the plan's slowest phase)
        broad: list[tuple[dict[str, Any], frozenset[str]]] = []
        exact: dict[str, list[tuple[dict[str, Any], frozenset[str]]]] = {}
        for req in sorted(group, key=_breadth):
            conds = _cond_keys(req)
            sel = req["resource"]
            candidates = broad + exact.get(str(sel["exact"]), []) if "exact" in sel else broad
            survivor = next((s for s, keys in candidates if keys <= conds
                             and selector_covers(s["resource"], sel)), None)
            if survivor is not None:
                _merge(survivor, req)
            elif "exact" in sel:
                exact.setdefault(str(sel["exact"]), []).append((req, conds))
            else:
                broad.append((req, conds))
        out.extend(r for r, _ in broad + [i for items in exact.values() for i in items])  # sorted below
    for req in out:
        req["why"] = _sorted_whys(req["why"])
    if exclude_contingent:
        out = [r for r in out if not r["contingent"]]
    return sorted(out, key=lambda r: (r["backend"], r["phase"], r["action"], _jcs(r["resource"]),
                                      _jcs(r["conditions"])))


# --------------------------------------------------------------------------- sources


@dataclass
class KindSource:
    """What a backend kind's provider can say. ``plain``: it runs as a plain
    Terraform provider (its overlay's ``permissions`` section is the only
    source); ``capability``: what it serves of the permissions capability
    (18 § describe addition: ``requirements``, ``render_formats``,
    ``check``), with ``client`` the running provider to ask (M7.2);
    ``codec``: its ``Describe`` ownership codec (offline: the default)."""

    kind: str
    plain: bool = False
    overlay: Mapping[str, Any] | None = None
    capability: Mapping[str, Any] | None = None
    codec: Mapping[str, Any] | None = None
    types: frozenset[str] = frozenset()  # the types the provider serves (Describe)
    events: bool = False  # it serves a change feed (05 § events): a plan's refresh reads it (M7.3)
    client: Any = field(default=None, repr=False)
    error: str = ""  # the provider could not start: registry level assumed

    @property
    def answers(self) -> bool:
        """Level 3: the running provider serves ``Permissions``."""
        return bool(self.client is not None and not self.plain and (self.capability or {}).get("requirements"))

    @property
    def checks(self) -> bool:
        """The running provider serves ``CheckPermissions`` (M7.3)."""
        return bool(self.client is not None and not self.plain and (self.capability or {}).get("check"))


def source_of(kind: str, client: Any) -> KindSource:
    """What a started provider (a ``BackendClient``) can say: plain mode and
    overlay, its permissions capability, codec and types (``Describe``)."""
    overlay = client.plain_overlay
    description = client.description or {}
    return KindSource(kind, plain=client.plain, overlay=dict(overlay) if overlay is not None else None,
                      capability=(description.get("capabilities") or {}).get("permissions"),
                      codec=description.get("ownership_codec"),
                      types=frozenset(description.get("types") or ()), client=client,
                      events=bool((description.get("capabilities") or {}).get("events")))


@contextlib.contextmanager
def open_sources(providers: Mapping[str, Any], registries: Mapping[str, Any] | None,
                 kinds: Iterable[str], *, on_warning: Any = None) -> Iterator[dict[str, KindSource]]:
    """Start each kind's provider (``Describe``, or a plain provider's schema
    calls: pure, no credentials) to learn whether it runs plain, what its
    overlay says and what it serves of the permissions capability; a
    provider serving it stays up for the pure ``Permissions`` /
    ``RenderPermissionDocuments`` calls until the block ends, the others are
    stopped at once (one serving only ``CheckPermissions`` stays up too). A
    kind without a configured provider, or whose provider fails to start, is
    taken at registry level (warned)."""
    from .run import _clients

    out: dict[str, KindSource] = {}
    running: list[Any] = []
    try:
        for kind in sorted(set(kinds)):
            if kind not in providers:
                out[kind] = KindSource(kind, error="no provider configured")
            else:
                try:
                    clients, started = _clients({kind: providers[kind]}, registries)
                except Exception as exc:  # noqa: BLE001 - reported, registry level assumed
                    out[kind] = KindSource(kind, error=f"{exc.__class__.__name__}: {exc}")
                else:
                    source = source_of(kind, clients[kind])
                    if source.answers or (source.capability or {}).get("render_formats") or source.checks:
                        running.extend(started)
                    else:
                        source.client = None
                        for c in started:
                            c.close()
                    out[kind] = source
            if out[kind].error and on_warning is not None:
                on_warning(f"provider {kind}: {out[kind].error}; permissions taken from the registry's api_calls")
        yield out
    finally:
        for c in running:
            c.close()


def provider_sources(providers: Mapping[str, Any], registries: Mapping[str, Any] | None,
                     kinds: Iterable[str], *, on_warning: Any = None) -> dict[str, KindSource]:
    """``open_sources`` without the providers kept up: plain mode and
    overlays only (levels 0–2)."""
    with open_sources(providers, registries, kinds, on_warning=on_warning) as sources:
        return {k: KindSource(s.kind, plain=s.plain, overlay=s.overlay, codec=s.codec, error=s.error)
                for k, s in sources.items()}


def _type_table(type_ref: str, entry: Mapping[str, Any] | None, source: KindSource
                ) -> tuple[str, dict[str, dict[str, Any]]]:
    """(level, operation key → {actions, resource?}) for one type."""
    if source.plain:
        table = ((source.overlay or {}).get("permissions") or {}).get(type_ref)
        if isinstance(table, Mapping) and table:
            return "overlay", {str(op): {"actions": [str(a) for a in (spec.get("actions") or [])],
                                         **({"resource": str(spec["resource"])} if spec.get("resource") else {})}
                               for op, spec in table.items() if isinstance(spec, Mapping)}
        return "none", {}
    api = (entry or {}).get("api_calls")
    if isinstance(api, Mapping) and api:
        return "registry", {str(op): {"actions": [str(a) for a in actions]} for op, actions in api.items()}
    return "none", {}


_LIST_OPS = ("identify:recover", "lookup:inventory", "owned_types")


def phase_of(op: str) -> str:
    if op.startswith("observe:") or op in ("identify:recover", "owned_types"):
        return "observe"
    if op.startswith("lookup:"):
        return "resolve"
    return "apply"


def _labels(op: str) -> list[str]:
    """Levels 1–2 do not classify actions: the operation does (◆ M7.1)."""
    if op.startswith(("observe:", "lookup:")) or op in ("identify:recover", "owned_types", "read", "import", "poll"):
        return ["read"]
    if op in ("tag", "untag", "update:tags"):
        return ["tagging"]
    return ["write"]


def _table_keys(op: str, table: Mapping[str, Any], entry: Mapping[str, Any]) -> list[str] | None:
    """The source keys an engine operation reads (02 ``api_calls`` keys are
    ``observe``, ``read``, ``create``, ``update:<s>``, ``delete``,
    ``delete:<s>``); None when the source lists none of them."""
    if op in table:
        return [op]
    if op.startswith("observe:") or op in _LIST_OPS:
        found = [k for k in ("observe", "read") if k in table][:1]  # no list API (fake:Single): reads
        return found or None
    if op in ("tag", "untag"):
        if "update:tags" in table:
            return ["update:tags"]
        if ((entry.get("ownership") or {}).get("tag_api")) == "inline":  # tags ride on the update call
            return sorted(k for k in table if k.startswith("update:")) or None
        return None
    if op in ("import", "poll"):
        return ["read"] if "read" in table else None
    return None


def _scalar(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    return str(value)


_VAR = re.compile(r"\{([A-Za-z_][\w.]*)\}")


def render_resource(template: str, config: Mapping[str, Any], values: Mapping[str, Any] | None) -> dict[str, Any]:
    """An overlay's resource template: ``{config.<key>}`` from the backend
    instance, ``{<Property>}`` from the values the plan or IR knows; anything
    unknown (absent, a ref, a secret) becomes ``*`` and the selector a pattern."""
    def sub(match: re.Match[str]) -> str:
        name = match.group(1)
        if name.startswith("config."):
            value = _scalar(config.get(name.removeprefix("config.")))
        else:
            value = _scalar((values or {}).get(name))
        return "*" if value is None else value

    text = _VAR.sub(sub, template)
    if text in ("", "*"):
        return {"any": True}
    return {"pattern": text} if "*" in text else {"exact": text}


@dataclass
class _Job:
    """One (type, operation) a provider is asked about (level 3)."""

    backend: str
    type_ref: str
    entry: Mapping[str, Any] | None
    op: str
    contingent: bool
    values: Mapping[str, Any] | None
    why: Mapping[str, Any]
    action_kind: str = ""
    identifier: Mapping[str, Any] | None = None
    source_stack: str = ""
    phase: str = ""  # the operation's phase when not ``phase_of(op)`` (check_permissions: ``check_with``)
    uri: str = ""  # untyped operations: the secret or key URI
    context: Mapping[str, str] | None = None  # wrap_key / unwrap_key: the encryption context


class _Collector:
    """Raw requirements and coverage, before aggregation. ``stack`` and
    ``store_id`` make the markers a level-3 query carries (``store_id`` None:
    a store not made yet, only the stack marker); ``codecs`` (backend →
    ownership codec, M7.3): the instances' own codecs (``WhoAmI``, a plan
    run), else the provider's ``Describe`` default."""

    def __init__(self, sources: Mapping[str, KindSource], backends: Mapping[str, Mapping[str, Any]], *,
                 stack: str = "", store_id: str | None = None, codecs: Mapping[str, Any] | None = None):
        self.sources = sources
        self.backends = backends
        self.stack = stack
        self.store_id = store_id
        self.codecs = dict(codecs or {})
        self.reqs: list[dict[str, Any]] = []
        self.coverage: dict[str, dict[str, Any]] = {}
        self._unknown: dict[tuple[str, str], set[str]] = {}
        self._jobs: dict[str, list[_Job]] = {}
        self._levels: dict[tuple[str, str], set[str]] = {}
        self._marker_cache: dict[tuple[str, str], dict[str, str]] = {}

    def kind_of(self, backend: str) -> str:
        spec = self.backends.get(backend) or {}
        return str(spec.get("kind") or backend.split(".", 1)[0])

    def _cov(self, backend: str) -> dict[str, Any]:
        kind = self.kind_of(backend)
        source = self.sources.get(kind) or KindSource(kind)
        return self.coverage.setdefault(backend, {"kind": kind, "plain": source.plain, "types": {},
                                                  "unknown_types": [], "missing": []})

    def missing(self, backend: str, op: str, type_ref: str | None = None) -> None:
        item = {"operation": op, **({"type": type_ref} if type_ref else {})}
        cov = self._cov(backend)
        if item not in cov["missing"]:
            cov["missing"].append(item)

    def add(self, backend: str, type_ref: str, entry: Mapping[str, Any] | None, op: str, *,
            contingent: bool = False, values: Mapping[str, Any] | None = None, why: Mapping[str, Any],
            action_kind: str = "", identifier: Mapping[str, Any] | None = None, source_stack: str = "") -> None:
        kind = self.kind_of(backend)
        source = self.sources.get(kind) or KindSource(kind)
        if source.answers and type_ref in source.types:  # level 3: asked in one batch (resolve)
            self._cov(backend)
            self._jobs.setdefault(backend, []).append(_Job(backend, type_ref, entry, op, contingent, values, why,
                                                           action_kind, identifier, source_stack))
            return
        self._add_table(backend, type_ref, entry, op, contingent=contingent, values=values, why=why)

    def add_untyped(self, backend: str, op: str, *, phase: str, why: Mapping[str, Any], uri: str = "",
                    context: Mapping[str, str] | None = None, contingent: bool = False) -> None:
        """An operation on no registry type (``get_secret``, ``put_secret``,
        ``unwrap_key``, ``wrap_key``, ``check_permissions``): only a provider
        serving ``Permissions`` knows its actions; at levels 0–2 it is listed
        ``missing`` (no registry entry describes it)."""
        kind = self.kind_of(backend)
        source = self.sources.get(kind) or KindSource(kind)
        self._cov(backend)
        if source.answers:
            self._jobs.setdefault(backend, []).append(_Job(backend, "", None, op, contingent, None, why,
                                                           phase=phase, uri=uri, context=context))
        else:
            self.missing(backend, op)

    def _add_table(self, backend: str, type_ref: str, entry: Mapping[str, Any] | None, op: str, *,
                   contingent: bool, values: Mapping[str, Any] | None, why: Mapping[str, Any]) -> None:
        """Levels 0–2: the overlay or the registry's ``api_calls``."""
        kind = self.kind_of(backend)
        source = self.sources.get(kind) or KindSource(kind)
        level, table = _type_table(type_ref, entry, source)
        self._cov(backend)
        self._levels.setdefault((backend, type_ref), set()).add(level)
        if level == "none":
            self._unknown.setdefault((backend, type_ref), set()).add(op)
            return
        keys = _table_keys(op, table, entry or {})
        if keys is None:
            self.missing(backend, op, type_ref)
            return
        config = (self.backends.get(backend) or {}).get("config") or {}
        listing = op.startswith("observe:") or op in _LIST_OPS
        for key in keys:
            spec = table[key]
            template = spec.get("resource")
            # lists read every object of the type: never narrowed by one object's values (18 § Ownership conditions)
            resource = render_resource(template, config, None if listing else values) if template else {"any": True}
            for action in spec["actions"]:
                self.reqs.append({
                    "phase": phase_of(op), "backend": backend, "kind": kind, "action": action,
                    "resource": resource, "conditions": [], "certainty": "possible", "contingent": contingent,
                    "labels": _labels(op), "source": level, "why": [dict(why)],
                })

    # -- level 3 -------------------------------------------------------------------

    def _markers(self, backend: str, stack: str) -> dict[str, str]:
        """The encoded markers a query carries: managed-by (when the store
        exists) and stack, never the address (18 § Ownership conditions)."""
        key = (backend, stack)
        if key not in self._marker_cache:  # one encoding per (instance, stack), not per query
            self._marker_cache[key] = self._encode_markers(backend, stack)
        return self._marker_cache[key]

    def _encode_markers(self, backend: str, stack: str) -> dict[str, str]:
        from .markers import DEFAULT_CODEC, encode

        source = self.sources.get(self.kind_of(backend)) or KindSource(self.kind_of(backend))
        codec = self.codecs.get(backend) or source.codec or DEFAULT_CODEC
        keys = codec.get("keys") or DEFAULT_CODEC["keys"]
        out = {keys["stack"]: encode(stack, codec)}
        if self.store_id:
            out[keys["managed_by"]] = encode(self.store_id, codec)
        return out

    def _query(self, n: int, job: _Job) -> Any:
        from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb

        phases = {"resolve": pb.PHASE_RESOLVE, "observe": pb.PHASE_OBSERVE, "secrets": pb.PHASE_SECRETS,
                  "apply": pb.PHASE_APPLY}
        query = pb.PermissionQuery(query_id=n, phase=phases[job.phase or phase_of(job.op)], type=job.type_ref,
                                   operation=job.op, action_kind=job.action_kind, uri=job.uri,
                                   ownership_tags=self._markers(job.backend, self.stack))
        if job.context:
            query.context.update(dict(job.context))
        if job.values is not None:
            query.desired.json = json.dumps(dict(job.values), ensure_ascii=False, default=str).encode("utf-8")
        if job.identifier is not None:
            query.identifier.json = json.dumps(dict(job.identifier), ensure_ascii=False).encode("utf-8")
        if job.source_stack:
            query.source_ownership_tags.update(self._markers(job.backend, job.source_stack))
        return query

    def resolve(self) -> None:
        """Ask each level-3 backend instance once (``Permissions``, pure);
        answers become requirements with the job's ``why``, ``unsupported``
        falls back to the registry for that (type, operation), an error
        stops the command (``permissions.provider_error``)."""
        from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
        from buldoz_provider.permissions import requirement_from_pb

        from .backend import _backend

        for backend, jobs in sorted(self._jobs.items()):
            source = self.sources[self.kind_of(backend)]
            config = (self.backends.get(backend) or {}).get("config") or {}
            queries = [self._query(n, job) for n, job in enumerate(jobs, 1)]
            try:
                answer = source.client.stub.Permissions(pb.PermissionsRequest(
                    backend=_backend(backend, config), queries=queries), timeout=60)
            except Exception as exc:  # noqa: BLE001 - a gRPC failure: named
                raise PermissionsError("permissions.provider_error",
                                       f"{backend}: Permissions failed: {exc}") from None
            answers = {a.query_id: a for a in answer.answers}
            for n, job in enumerate(jobs, 1):
                got = answers.get(n)
                what = f"{backend}: {' '.join(x for x in (job.type_ref, job.op) if x)}"
                if got is None:
                    raise PermissionsError("permissions.provider_error", f"{what}: no answer from the provider")
                if got.HasField("error"):
                    raise PermissionsError("permissions.provider_error", f"{what}: {got.error.message}")
                if got.unsupported and not job.type_ref:  # an untyped operation the provider does not know
                    self.missing(backend, job.op)
                    continue
                if got.unsupported:
                    self._add_table(backend, job.type_ref, job.entry, job.op, contingent=job.contingent,
                                    values=None if job.op.startswith("observe:") else job.values, why=job.why)
                    continue
                if job.type_ref:
                    self._levels.setdefault((backend, job.type_ref), set()).add("provider")
                for msg in got.requirements:
                    req = requirement_from_pb(msg)
                    note = req.pop("note", "")
                    why = dict(job.why)
                    if note:
                        why["note"] = f"{why['note']}: {note}" if why.get("note") else note
                    self.reqs.append({**req, "phase": req["phase"] or job.phase or phase_of(job.op),
                                      "backend": backend, "kind": source.kind, "contingent": bool(req["contingent"] or job.contingent),
                                      "source": "provider", "why": [why]})
        self._jobs.clear()

    def finish(self) -> dict[str, dict[str, Any]]:
        self.resolve()
        for (backend, type_ref), levels in self._levels.items():
            self._cov(backend)["types"][type_ref] = min(levels, key=_LEVELS.__getitem__)
        for (backend, type_ref), ops in sorted(self._unknown.items()):
            self._cov(backend)["unknown_types"].append({"type": type_ref, "operations": sorted(ops)})
        for backend, cov in self.coverage.items():
            if "provider" in cov["types"].values():  # the instance's codec (a run), else Describe's (offline)
                cov["codec"] = "instance" if backend in self.codecs else "default"
            levels = list(cov["types"].values())
            cov["level"] = min(levels, key=_LEVELS.__getitem__) if levels else (
                "none" if cov["missing"] else "registry")
            cov["missing"] = sorted(cov["missing"], key=lambda m: (m.get("type", ""), m["operation"]))
        return self.coverage


# --------------------------------------------------------------------------- operations per type


def _ownership(entry: Mapping[str, Any]) -> Mapping[str, Any]:
    return entry.get("ownership") or {}


def _tagged(entry: Mapping[str, Any]) -> bool:
    return bool(_ownership(entry).get("tag_property"))


def _lro(entry: Mapping[str, Any]) -> set[str]:
    return {str(op) for op in entry.get("lro") or []}


def _delete_ops(entry: Mapping[str, Any], *, optional: bool = False) -> list[str]:
    """``delete`` and the composite's delete steps; an optional step (``empty``)
    only when asked (no IR field opts a node in yet, 02 § Composites)."""
    ops = ["delete"]
    for step in (entry.get("composite") or {}).get("delete_steps") or []:
        name = str(step.get("name"))
        if name != "delete" and (optional or not step.get("optional")):
            ops.append(f"delete:{name}")
    if "delete" in _lro(entry):
        ops.append("poll")
    return ops


def _update_ops(entry: Mapping[str, Any], table: Mapping[str, Any]) -> list[str]:
    """Composites: one ``update:<step>`` per step but the create step. Other
    types have no covered paths: every ``update:<key>`` their source lists
    (``update:tags`` is the type's tag/untag)."""
    composite = entry.get("composite")
    if composite:
        return [f"update:{s['name']}" for s in composite.get("steps") or [] if s.get("op") != "create"]
    return sorted(k for k in table if k.startswith("update:") and k != "update:tags")


def _lifecycle_ops(entry: Mapping[str, Any], table: Mapping[str, Any], *, adopt: bool) -> list[tuple[str, bool]]:
    """Stack mode, a declared node: (operation, contingent) for everything its
    lifecycle may do (18 § Stack mode and plan mode)."""
    selectors = list((entry.get("observe") or {}).get("selectors") or ["by_ids"])
    ops: list[tuple[str, bool]] = [(f"observe:{s}", s == "unowned_since") for s in selectors]
    ops.append(("identify:recover", True))
    ops += [("read", False), ("create", False)]
    ops += [(op, False) for op in _update_ops(entry, table)]
    if _tagged(entry) and not entry.get("composite"):
        ops += [("tag", False), ("untag", False)]
    if adopt:  # import, then the marker write (tag, or a composite's tags step: listed above)
        ops.append(("import", False))
    if _lro(entry) & {"create", "update"}:
        ops.append(("poll", False))
    ops += [(op, False) for op in _delete_ops(entry)]
    return _unique(ops)


def _unique(ops: list[tuple[str, bool]]) -> list[tuple[str, bool]]:
    out: dict[str, bool] = {}
    for op, contingent in ops:
        out[op] = out.get(op, True) and contingent
    return list(out.items())


def _node_values(node: Mapping[str, Any]) -> dict[str, Any]:
    """The IR's literal property values (``{"v": …}`` wrappers unwrapped;
    refs and other markers stay unknown)."""
    out: dict[str, Any] = {}
    for name, value in (node.get("properties") or {}).items():
        if isinstance(value, Mapping) and set(value) == {"v"}:
            value = value["v"]
        out[name] = value
    return out


# --------------------------------------------------------------------------- secrets, keys, the check (M7.3)


SECRET_SCHEMES = ("ssm", "secretsmanager")


def _sole_aws(backends: Mapping[str, Mapping[str, Any]]) -> str | None:
    found = sorted(b for b, spec in backends.items() if spec.get("kind") == "aws")
    return found[0] if len(found) == 1 else None


def secret_target(ref: str, backends: Mapping[str, Mapping[str, Any]]) -> tuple[str, str] | None:
    """(backend, URI) a store ref is read through (``SecretValues``: 01 §
    Secret refs); None for refs no provider reads (``env:``, other stacks'
    handles: the store and its keys)."""
    scheme, _, rest = ref.partition(":")
    if scheme not in SECRET_SCHEMES:
        return None
    backend, at, path = rest.partition("@")
    if at:
        return backend, f"{scheme}:{path}"
    found = _sole_aws(backends) or ("aws.default" if "aws.default" in backends else None)
    return (found, ref) if found else None


def kek_target(kek: str, backends: Mapping[str, Mapping[str, Any]]) -> tuple[str, str] | None:
    """(backend, key URI) of a ``kms:[<backend>@]<key>`` KEK (``ProviderKek``);
    None for a passphrase KEK (no provider call) or an unnamed backend."""
    scheme, _, rest = kek.partition(":")
    if scheme != "kms":
        return None
    backend, at, uri = rest.partition("@")
    if at:
        return backend, uri
    found = _sole_aws(backends)
    return (found, rest) if found else None


def _sink_target(uri: str, default_backend: str) -> tuple[str, str]:
    """``ssm:[backend@]/path`` → (backend, URI without it): as the executor's sinks."""
    scheme, _, rest = uri.partition(":")
    backend, at, path = rest.partition("@")
    return (backend, f"{scheme}:{path}") if at else (default_backend, uri)


def _add_secrets(col: _Collector, refs: Iterable[str]) -> None:
    """``get_secret`` per store ref the run reads (secrets phase)."""
    for ref in sorted(set(refs)):
        target = secret_target(ref, col.backends)
        if target is not None:
            col.add_untyped(target[0], "get_secret", phase="secrets", uri=target[1],
                            why={"operation": "get_secret", "note": ref})


def _add_sinks(col: _Collector, address: str, backend: str, sinks: Mapping[str, Any], action_id: str = "") -> None:
    """``put_secret`` per sink of a node whose create generates the value (15 § Sinks)."""
    for attr, uri in sorted(sinks.items()):
        target_backend, target = _sink_target(str(uri), backend)
        col.add_untyped(target_backend, "put_secret", phase="apply", uri=target,
                        why={"address": address, "operation": "put_secret", "note": f"sink of {attr}",
                             **({"action_id": action_id} if action_id else {})})


def _add_keys(col: _Collector, meta: Mapping[str, Any] | None, stack: str, store_id: str | None, *,
              create: bool) -> None:
    """The store keys a run unwraps through a ``kms:`` KEK (15 § Keys): the
    HMAC key (context stack ``*``) and the stack's data keys, each an
    ``unwrap_key`` whose encryption context names the store, the stack and
    the purpose (◆ M7.3: not the key id, so a rotation changes no
    document; SC-10's per-stack grant is the stack). ``create`` (an apply):
    the stack's data key when it has none yet (``wrap_key``)."""
    if not meta or not store_id:
        return
    enc = meta.get("encryption") or {}
    found: set[tuple[str, str, str]] = set()
    for record in meta.get("hmac_keys") or []:
        found.add((str(record.get("kek", "")), "*", "hmac-key"))
    data = [r for r in enc.get("keys") or [] if r.get("stack") == stack]
    for record in data:
        found.add((str(record.get("kek", "")), stack, "data-key"))
    wanted = [("unwrap_key", *item) for item in sorted(found)]
    if create and enc.get("kek") and not any(r.get("status") == "active" for r in data):
        wanted.append(("wrap_key", str(enc["kek"]), stack, "data-key"))
    for op, kek, context_stack, purpose in wanted:
        target = kek_target(kek, col.backends)
        if target is None:
            continue
        whose = "the store" if context_stack == "*" else f"stack {context_stack}"
        col.add_untyped(target[0], op, phase="secrets", uri=target[1],
                        context={"store": store_id, "stack": context_stack, "purpose": purpose},
                        why={"operation": op, "note": f"{purpose} of {whose}"})


def _add_events(col: _Collector, backends: Iterable[str]) -> None:
    """A plan's ``refresh auto`` reads each backend's change feed (05 §
    events) under ``observe`` (◆ M7.3: stack mode lacked it, so a read-only
    document refused `bdz plan`); only where the provider serves a feed and
    answers for it."""
    for backend in sorted(set(backends)):
        source = col.sources.get(col.kind_of(backend))
        if source is not None and source.answers and source.events:
            col.add_untyped(backend, "events", phase="observe",
                            why={"operation": "events", "note": "change feed (plan refresh auto)"})


def _add_check(col: _Collector, backends: Iterable[str], phase: str | None) -> None:
    """The pre-apply check itself (18 § Checking, M7.3): ``CheckPermissions``
    runs under ``check_with``'s credentials, so that phase needs the
    provider's checking API (``check_permissions``) wherever it serves one."""
    if not phase:
        return
    for backend in sorted(set(backends)):
        source = col.sources.get(col.kind_of(backend))
        if source is not None and source.answers and source.checks:
            col.add_untyped(backend, "check_permissions", phase=phase,
                            why={"operation": "check_permissions", "note": "pre-apply permissions check"})


# --------------------------------------------------------------------------- engine requirements


def store_requirements(url: str, stack: str = "") -> list[dict[str, Any]]:
    """The state store's own requirements (18 § Engine requirements): the S3
    store's ``state_read`` / ``state_write`` on its bucket and prefix; SQLite:
    none."""
    if not url.startswith("s3://"):
        return []
    from buldoz_store.s3 import S3Store

    return S3Store.permission_requirements(url)


# --------------------------------------------------------------------------- stack mode


def _match_backend(identity: Mapping[str, Any], backends: Mapping[str, Mapping[str, Any]]) -> str:
    """The IR backend instance a lock entry's ``backend`` identity names."""
    kind = identity.get("kind")
    for backend_id, spec in sorted(backends.items()):
        config = spec.get("config") or {}
        if spec.get("kind") == kind and all(str(config.get(k)) == str(v) for k, v in identity.items()
                                            if k != "kind"):
            return backend_id
    return f"{kind}:" + "/".join(str(v) for k, v in sorted(identity.items()) if k != "kind")


def stack_requirements(*, stack: str, ir: Mapping[str, Any], rows: Mapping[str, Mapping[str, Any]],
                       entries: Mapping[str, Mapping[str, Any] | None], sources: Mapping[str, KindSource],
                       store: Sequence[Mapping[str, Any]] = (), lock_entries: Sequence[Mapping[str, Any]] = (),
                       store_id: str | None = None, meta: Mapping[str, Any] | None = None,
                       check_with: str | None = None) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Raw requirements and coverage of a stack (stack mode). ``rows``:
    address → row data; ``entries``: type → registry entry (None: unknown
    type); ``lock_entries``: the lock entries synth consumed; ``store_id``:
    the store's (None: not made yet, queries carry the stack marker only).
    M7.3: the secret refs and sinks of the IR, the store keys ``meta``
    holds (a ``kms:`` KEK), and with ``check_with`` the pre-apply check's
    own requirement under that phase."""
    from .credentials import secret_refs

    backends: dict[str, Mapping[str, Any]] = {}
    for data in rows.values():  # rows of backends the program dropped: the instance they recorded
        record = data.get("backend_config")
        if isinstance(data.get("backend"), str) and isinstance(record, Mapping):
            backends.setdefault(data["backend"], record)
    backends.update(ir.get("backends") or {})
    col = _Collector(sources, backends, stack=stack, store_id=store_id)
    declared: set[str] = set()
    for node in ir.get("resources") or []:
        address, type_ref, backend = str(node["address"]), str(node["type"]), str(node["backend"])
        declared.add(address)
        entry = entries.get(type_ref)
        _, table = _type_table(type_ref, entry, sources.get(col.kind_of(backend)) or KindSource(col.kind_of(backend)))
        # the values the IR knows, not the live row's identifier: a stack-mode
        # document outlives the object (a replace makes one with another id)
        values = _node_values(node)
        adopt = node.get("adopt") if isinstance(node.get("adopt"), Mapping) else None
        for op, contingent in _lifecycle_ops(entry or {}, table, adopt=bool(node.get("adopt"))):
            col.add(backend, type_ref, entry, op, contingent=contingent, values=values,
                    why={"type": type_ref, "address": address, "operation": op})
        if adopt is not None and _tagged(entry or {}):  # the import's object: not ours until its markers
            identifier = adopt.get("identifier") if isinstance(adopt.get("identifier"), Mapping) else None
            for op in ("import", "update:tags" if (entry or {}).get("composite") else "tag"):
                col.add(backend, type_ref, entry, op, values=values, identifier=identifier, action_kind="adopt",
                        why={"type": type_ref, "address": address, "operation": op, "note": "adoption"})
        if isinstance(node.get("sinks"), Mapping):
            _add_sinks(col, address, backend, node["sinks"])
    for address, data in sorted(rows.items()):
        type_ref, backend = data.get("type"), data.get("backend")
        if not isinstance(type_ref, str) or not isinstance(backend, str):
            continue
        entry = entries.get(type_ref) or {}
        # these objects exist: their identifiers narrow what acts on them
        objects: list[tuple[Any, list[str], str, str]] = []
        if address not in declared and data.get("status") in _ROW_LIVE:
            release = (data.get("lifecycle") or {}).get("retain_on_delete")
            untag = "update:tags" if entry.get("composite") else "untag"
            released = [untag] if _tagged(entry) else []  # an untagged object is released without a call
            objects.append((data.get("identifier"), ["observe:by_ids", *(released if release else _delete_ops(entry))],
                            "removed from the program", "release" if release else ""))
        for old in data.get("deposed") or []:
            objects.append((old.get("identifier") if isinstance(old, Mapping) else None,
                            ["observe:by_ids", *_delete_ops(entry)], "deposed object", ""))
        for identifier, ops, note, kind in objects:
            ident = identifier if isinstance(identifier, Mapping) else None
            for op in dict.fromkeys(ops):
                col.add(backend, type_ref, entries.get(type_ref), op, values=ident, identifier=ident,
                        action_kind=kind if op in ("untag", "update:tags") else "",
                        why={"type": type_ref, "address": address, "operation": op, "note": note})
    for item in lock_entries:
        kind = str(item.get("kind", ""))
        identity = item.get("backend")
        if not isinstance(identity, Mapping) or kind.startswith("data:"):
            continue  # the program's own data sources: no provider call
        backend = _match_backend(identity, backends)
        if backend not in backends:
            backends[backend] = {"kind": identity.get("kind"), "config": {}}
        if kind.startswith("inventory:"):
            type_ref = kind.removeprefix("inventory:")
            col.add(backend, type_ref, entries.get(type_ref), "lookup:inventory",
                    why={"type": type_ref, "operation": "lookup:inventory", "note": "inventory lookup in synth"})
        else:  # lookup:<fn>: a provider function the registry does not describe (M7.2: the provider will)
            col.missing(backend, kind if kind.startswith("lookup:") else f"lookup:{kind}")
    _add_secrets(col, secret_refs(ir.get("resources")))
    _add_keys(col, meta, stack, store_id, create=True)
    _add_events(col, (ir.get("backends") or {}).keys())
    _add_check(col, (ir.get("backends") or {}).keys(), check_with)
    col.reqs.extend(dict(r) for r in store)
    return col.reqs, col.finish()


# --------------------------------------------------------------------------- plan mode


def _covered(step: Mapping[str, Any]) -> set[str]:
    return {c[0] if isinstance(c, list) else str(c).strip("/").split("/")[0] for c in step.get("covers") or []}


def _set_in(after: Mapping[str, Any], props: set[str]) -> bool:
    return any(after.get(p) is not None for p in props)


def _tag_map(value: Any) -> dict[str, Any] | None:
    """A tag property's plan value as a map; None when unknown."""
    if isinstance(value, Mapping) and "$t" in value:
        return None
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, list):
        out: dict[str, Any] = {}
        for item in value:
            if not isinstance(item, Mapping) or "$t" in item or "Key" not in item:
                return None
            out[str(item["Key"])] = item.get("Value")
        return out
    return {} if value is None else None


def _tag_ops(action: Mapping[str, Any], tag_prop: str) -> list[str]:
    """``tag`` and/or ``untag`` for a tag diff (◆ M7.2): ``tag`` when a key is
    added or changes value, ``untag`` when one goes; both when the diff does
    not tell."""
    ops: set[str] = set()
    for d in action.get("diff") or []:
        path = d.get("path") or [""]
        if str(path[0]) != tag_prop:
            continue
        if len(path) > 1:  # a member path: not decidable here
            return ["tag", "untag"]
        before, after = _tag_map(d.get("before")), _tag_map(d.get("after"))
        if before is None or after is None:
            return ["tag", "untag"]
        if any(before.get(k) != v or k not in before for k, v in after.items()):
            ops.add("tag")
        if set(before) - set(after):
            ops.add("untag")
    return sorted(ops) or ["tag", "untag"]


def _action_ops(action: Mapping[str, Any], entry: Mapping[str, Any], table: Mapping[str, Any]
                ) -> list[tuple[str, bool]]:
    """(operation, contingent) of one plan action (18 § Stack mode and plan mode)."""
    kind = str(action.get("kind"))
    composite = entry.get("composite") or {}
    tagged = _tagged(entry)
    ops: list[tuple[str, bool]] = []
    if kind in ("create", "replace.create"):
        ops.append(("create", False))
        after = action.get("after") or {}
        tag_on_create = bool(_ownership(entry).get("tag_on_create"))
        for step in composite.get("steps") or []:
            if step.get("op") == "create":
                continue
            if step["name"] == "tags" and tag_on_create:
                continue
            if _set_in(after, _covered(step)):
                ops.append((f"update:{step['name']}", False))
        if "create" in _lro(entry):
            ops.append(("poll", False))
        ops.append(("identify:recover", True))
    elif kind in ("update", "revert"):
        if composite:
            ops += [(f"update:{s}", False) for s in action.get("steps") or []]
        else:
            tag_prop = (_ownership(entry).get("tag_property") or [None])[0]
            paths = {str((d.get("path") or [""])[0]) for d in action.get("diff") or []}
            if tag_prop is not None and tag_prop in paths:
                ops += [(op, False) for op in _tag_ops(action, tag_prop)]
            if paths - {tag_prop}:
                updates = _update_ops(entry, table)
                ops += [(op, False) for op in updates] or [("update", False)]
        if "update" in _lro(entry):
            ops.append(("poll", False))
    elif kind == "resume":
        ops += [("create" if s == "create" else f"update:{s}", False) for s in action.get("steps") or []]
    elif kind in ("delete", "replace.delete"):
        ops += [(op, False) for op in _delete_ops(entry)]
    elif kind == "adopt":  # import, then the update with the markers (untagged types: no marker write)
        ops += [("import", False)] + ([("update:tags" if composite else "tag", False)] if tagged else [])
        tag_prop = (_ownership(entry).get("tag_property") or [None])[0]
        if {str((d.get("path") or [""])[0]) for d in action.get("diff") or []} - {tag_prop}:
            # the object differs from the program beyond its tags (#40): the update changes it
            ops += [(op, False) for op in _update_ops(entry, table)] or [("update", False)]
    elif kind == "move":  # the markers' values change, never their keys: a tag call (◆ M7.2)
        ops += [("update:tags" if composite else "tag", False)] if tagged else []
    elif kind == "release" and tagged:
        ops.append(("update:tags" if composite else "untag", False))
    ops += [(op, False) for op in _reobserve_ops(entry)]  # every action: the re-observation
    return _unique(ops)


def _reobserve_ops(entry: Mapping[str, Any]) -> list[str]:
    """The selectors applying a plan re-observes a type with (observe.py):
    ``by_owner`` when its markers are tags it lists in bulk by owner (◆ M7.2:
    the plan refresh's path, not ``by_ids`` alone), and ``by_ids`` for the
    rest."""
    observe = entry.get("observe") or {}
    owner = (_ownership(entry).get("strategy") in ("tags", "natural_key") and _tagged(entry)
             and observe.get("bulk") and "by_owner" in (observe.get("selectors") or []))
    return ["observe:by_owner", "observe:by_ids"] if owner else ["observe:by_ids"]


def _plan_identifier(artifact: Mapping[str, Any], action: Mapping[str, Any],
                     rows: Mapping[tuple[str, str], Mapping[str, Any]],
                     by_pid: Mapping[str, Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """The identifier of the object an action acts on, when known: an adopt's
    from its node, an existing object's from the store's rows (a move: the
    source row; a replace's old object: by pid), none for a new object."""
    kind = str(action.get("kind"))
    address = str(action.get("address", ""))
    if kind in ("create", "replace.create"):
        return None
    if kind == "adopt":
        adopt = ((artifact.get("nodes") or {}).get(address) or {}).get("adopt") or {}
        return adopt.get("identifier") if isinstance(adopt.get("identifier"), Mapping) else None
    if action.get("pid") and action["pid"] in by_pid:
        return by_pid[action["pid"]]
    if kind == "move":
        src = action.get("from") or {}
        return rows.get((str(src.get("stack") or artifact.get("stack")), str(src.get("address"))))
    return rows.get((str(artifact.get("stack")), address))


def plan_requirements(artifact: Mapping[str, Any], *, sources: Mapping[str, KindSource],
                      store: Sequence[Mapping[str, Any]] = (),
                      rows: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
                      by_pid: Mapping[str, Mapping[str, Any]] | None = None,
                      meta: Mapping[str, Any] | None = None, check_with: str | None = None,
                      codecs: Mapping[str, Any] | None = None,
                      ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Raw requirements and coverage of applying ``artifact`` (plan mode):
    from its actions only, with the registry entries it embeds. ``rows``
    ((stack, address) → identifier) and ``by_pid`` (pid → identifier): what
    the store says of the objects acted on (◆ M7.2: they narrow updates and
    deletes of provider-assigned identities to the object), when read.
    M7.3: the secrets the apply reads (``get_secret``), the sinks its
    creates write (``put_secret``), the store keys ``meta`` holds
    (``unwrap_key``), the pre-apply check under ``check_with``; ``codecs``:
    the instances' own ownership codecs (a plan run's ``WhoAmI``)."""
    from .credentials import secret_refs

    backends = dict(artifact.get("backends") or {})
    stack = str(artifact.get("stack") or "")
    store_id = artifact.get("store_id") or None
    col = _Collector(sources, backends, stack=stack, store_id=store_id, codecs=codecs)
    nodes = artifact.get("nodes") or {}
    embedded = artifact.get("registry") or {}
    for action in artifact.get("actions") or []:
        type_ref, backend = str(action.get("type", "")), str(action.get("backend", ""))
        entry = (embedded.get(type_ref) or {}).get("entry")
        kind = col.kind_of(backend)
        _, table = _type_table(type_ref, entry, sources.get(kind) or KindSource(kind))
        identifier = _plan_identifier(artifact, action, rows or {}, by_pid or {})
        source_stack = ""
        if action.get("kind") == "move":
            source_stack = str((action.get("from") or {}).get("stack") or stack)
        for op, contingent in _action_ops(action, entry or {}, table):
            if op == "update":  # a non-composite update its source lists no update:<key> for
                col.missing(backend, op, type_ref)
                continue
            col.add(backend, type_ref, entry, op, contingent=contingent, values=action.get("after"),
                    why={"type": type_ref, "address": str(action.get("address", "")), "operation": op,
                         "action_id": str(action.get("id", ""))},
                    action_kind=str(action.get("kind", "")), identifier=identifier, source_stack=source_stack)
        sinks = (nodes.get(str(action.get("address", ""))) or {}).get("sinks")
        if action.get("kind") in ("create", "replace.create") and isinstance(sinks, Mapping):
            _add_sinks(col, str(action.get("address", "")), backend, sinks, str(action.get("id", "")))
    _reobservation(col, artifact, embedded)
    _add_secrets(col, secret_refs(nodes) | secret_refs(artifact.get("actions")))
    _add_keys(col, meta, stack, store_id, create=True)
    _add_check(col, backends, check_with)
    col.reqs.extend(dict(r) for r in store)
    return col.reqs, col.finish()


def _reobservation(col: _Collector, artifact: Mapping[str, Any], embedded: Mapping[str, Any]) -> None:
    """◆ M7.2: applying a plan re-observes the whole stack, not only the
    types acted on — every type the artifact embeds (actions, rows, the child
    types of their collections: plan.py ``_embed_registry``), with its
    refresh's selectors. A type no action names is asked of every backend of
    its kind (the artifact does not say which holds it: read-only lists)."""
    acted = {(str(a.get("backend", "")), str(a.get("type", ""))) for a in artifact.get("actions") or []}
    children = {str(c.get("child")) for item in embedded.values()
                for c in ((item.get("entry") or {}).get("collections") or {}).values()}
    for type_ref in sorted(embedded):
        entry = embedded[type_ref].get("entry") or {}
        kind = type_ref.split(":", 1)[0]
        selectors = (entry.get("observe") or {}).get("selectors") or []
        for backend in sorted(col.backends):
            if col.kind_of(backend) != kind:
                continue
            ops = [] if (backend, type_ref) in acted else _reobserve_ops(entry)
            if type_ref in children and "children_of" in selectors:
                ops.append("observe:children_of")
            for op in ops:
                col.add(backend, type_ref, entry, op, contingent=False, values=None,
                        why={"type": type_ref, "operation": op})


# --------------------------------------------------------------------------- document


def _covers_address(target: str, address: str) -> bool:
    return not target or address == target or address.startswith(target.rstrip("/") + "/")


TAG_CONDITIONS = frozenset({"request_tag", "resource_tag", "request_tag_keys"})


def document(*, mode: str, stack: str, requirements: Iterable[Mapping[str, Any]],
             coverage: Mapping[str, Mapping[str, Any]], phases: Sequence[str] | None = None,
             backends: Sequence[str] | None = None, targets: Sequence[str] | None = None,
             exclude_contingent: bool = False, plan_hash: str | None = None,
             scope_tags: bool = True) -> dict[str, Any]:
    """The aggregated document (``permissions.schema.json``). Filters apply to
    the raw requirements: ``phases``, ``backends`` (``store`` = the engine's),
    ``targets`` (address prefixes; requirements without an address, the
    store's, stay). ``scope_tags`` False drops the tag conditions (◆ M7.2:
    the ownership conditions; they are the only tag conditions providers
    give) before aggregating."""
    for phase in phases or []:
        if phase not in PHASES:
            raise PermissionsError("permissions.bad_phase", f"unknown phase {phase!r} (one of {', '.join(PHASES)})")
    raw: list[dict[str, Any]] = []
    for req in requirements:
        if phases and req["phase"] not in phases:
            continue
        if backends and req["backend"] not in backends:
            continue
        whys = [w for w in req["why"] if not targets or "address" not in w
                or any(_covers_address(t, w["address"]) for t in targets)]
        if whys:
            item = {**req, "why": whys}
            if not scope_tags:
                item["conditions"] = [c for c in req.get("conditions") or [] if c.get("kind") not in TAG_CONDITIONS]
            raw.append(item)
    reqs = aggregate(raw, exclude_contingent=exclude_contingent)
    cov = {b: dict(c) for b, c in sorted(coverage.items()) if not backends or b in backends}
    doc: dict[str, Any] = {
        "permissions_version": 1, "mode": mode, "stack": stack,
        **({"plan_hash": plan_hash} if plan_hash else {}),
        **({"phases": list(dict.fromkeys(phases))} if phases else {}),
        "requirements": reqs, "coverage": cov,
        "summary": {
            "requirements": len(reqs),
            "contingent": sum(1 for r in reqs if r["contingent"]),
            "conditional": sum(1 for r in reqs if r["certainty"] == "conditional"),
            "unknown_backends": sum(1 for c in cov.values() if c["level"] == "none"),
            "unknown_types": sum(len(c["unknown_types"]) for c in cov.values()),
            "missing_operations": sum(len(c["missing"]) for c in cov.values()),
        },
    }
    return doc


def plan_field(artifact: Mapping[str, Any], *, clients: Mapping[str, Any],
               rows: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
               by_pid: Mapping[str, Mapping[str, Any]] | None = None, codecs: Mapping[str, Any] | None = None,
               meta: Mapping[str, Any] | None = None, store_url: str = "",
               check_with: str | None = None) -> dict[str, Any] | None:
    """The plan artifact's ``permissions`` (18 § In the plan artifact, M7.3):
    plan mode over the run's started providers (``clients``: kind →
    ``BackendClient``), aggregated, every phase. None when no provider of
    the plan serves ``Permissions`` (the field is then absent: plans of
    providers without the capability do not change). Depends on the plan's
    inputs only, never on who applies (◆ M7.3: the instances' codecs are
    their accounts', not an identity's)."""
    kinds = {str(spec.get("kind")) for spec in (artifact.get("backends") or {}).values()}
    sources = {kind: source_of(kind, clients[kind]) for kind in kinds if kind in clients}
    if not any(source.answers for source in sources.values()):
        return None
    raw, coverage = plan_requirements(artifact, sources=sources, store=store_requirements(store_url),
                                      rows=rows, by_pid=by_pid, meta=meta, check_with=check_with, codecs=codecs)
    doc = document(mode="plan", stack=str(artifact.get("stack") or ""), requirements=raw, coverage=coverage)
    return {"requirements": doc["requirements"], "coverage": doc["coverage"]}


def plan_objects(rows_by_stack: Mapping[str, Iterable[Mapping[str, Any]]]
                 ) -> tuple[dict[tuple[str, str], Any], dict[str, Any]]:
    """((stack, address) → identifier, pid → identifier) of the stacks' rows
    (``{address, data}`` each), deposed objects included: what narrows a
    plan's actions to the objects they act on (◆ M7.2)."""
    rows: dict[tuple[str, str], Any] = {}
    by_pid: dict[str, Any] = {}
    for stack, items in rows_by_stack.items():
        for item in items:
            data = item.get("data") or {}
            if isinstance(data.get("identifier"), Mapping) and data.get("status") != "gone":
                rows[(stack, str(item.get("address")))] = data["identifier"]
                if data.get("pid"):
                    by_pid[str(data["pid"])] = data["identifier"]
            for old in data.get("deposed") or []:
                if isinstance(old, Mapping) and old.get("pid") and isinstance(old.get("identifier"), Mapping):
                    by_pid[str(old["pid"])] = old["identifier"]
    return rows, by_pid


# --------------------------------------------------------------------------- the check (M7.3)


CHECK_MODES = ("off", "warn", "enforce")
CHECK_PHASES = ("observe", "secrets", "apply")  # what an apply run's identities do (18 § plan --check-permissions)


def settings_of(settings: Mapping[str, Any] | None) -> dict[str, Any]:
    """``[permissions]`` (13, 18 § CLI) with its defaults: ``check`` (owner
    default 12-19: ``off``, no check call unless asked), ``unknown``,
    ``check_with``, ``record`` (the plan artifact carries ``permissions``
    without a check), ``scope_tags``, ``guard_markers``,
    ``include_contingent``, ``principals``, ``render``."""
    conf = dict((settings or {}).get("permissions") or {})
    return {"check": str(conf.get("check", "off")), "unknown": str(conf.get("unknown", "warn")),
            "record": bool(conf.get("record", False)),
            "check_with": str(conf.get("check_with", "observe")), "scope_tags": bool(conf.get("scope_tags", True)),
            "guard_markers": bool(conf.get("guard_markers", True)),
            "include_contingent": bool(conf.get("include_contingent", True)),
            "principals": dict(conf.get("principals") or {}), "render": dict(conf.get("render") or {})}


def check_mode(settings: Mapping[str, Any] | None) -> str:
    """The pre-apply check's mode for this run: ``--permissions-check``
    (``settings["_permissions_check"]``), else ``permissions.check``."""
    return str((settings or {}).get("_permissions_check") or settings_of(settings)["check"])


def check_requirement_phase(settings: Mapping[str, Any] | None) -> str | None:
    """The phase the pre-apply check's own requirement belongs to (its
    ``check_with``), None when the check is off."""
    return None if check_mode(settings) == "off" else settings_of(settings)["check_with"]


def field_wanted(settings: Mapping[str, Any] | None) -> bool:
    """Owner default 12-19 (speed first): a plan computes its ``permissions``
    field only when asked — a pre-apply check on (``permissions.check`` or
    ``--permissions-check`` not ``off``), ``permissions.record = true``, or
    ``plan --check-permissions``. A plain plan pays nothing."""
    return bool(check_mode(settings) != "off" or settings_of(settings)["record"]
                or (settings or {}).get("_check_permissions"))


def configured_principal(settings: Mapping[str, Any] | None, backend: str, phase: str) -> str | None:
    """18 § plan --check-permissions: ``permissions.principals.<backend>.<phase>``,
    else the ``role_arn`` of ``credentials.<backend>.<phase>`` when its source
    is ``assume_role``; None otherwise (the caller may ask ``WhoAmI``)."""
    from .credentials import credential_spec

    named = (settings_of(settings)["principals"].get(backend) or {}).get(phase)
    if named:
        return str(named)
    spec = credential_spec((settings or {}).get("credentials"), backend, phase)
    if str(spec.get("source", "")).startswith("assume_role") and spec.get("role_arn"):
        return str(spec["role_arn"])
    return None


def check(requirements: Sequence[Mapping[str, Any]], *, sources: Mapping[str, KindSource],
          backends: Mapping[str, Mapping[str, Any]], principal_of: Any, check_with: str = "observe",
          phases: Sequence[str] = CHECK_PHASES, checking_only: bool = False) -> dict[str, Any]:
    """Check aggregated requirements against the principals that will run
    them (18 § check): per (backend, phase), ``principal_of(backend, phase)``
    (None: unknown), through the backend's provider under ``check_with``'s
    credentials. A backend whose provider serves no check answers
    ``unknown`` (``checking_only``: left out — the pre-apply check). The
    engine's own requirements (``store``) are never checked. Returns
    ``{check_with, principals: {backend: {phase: principal}}, results:
    [{requirement, backend, phase, principal, decision, reason, denied_by?,
    matched?, missing_context}], counts}``."""
    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for req in requirements:
        if req["backend"] != STORE_BACKEND and req["phase"] in phases:
            groups.setdefault((req["backend"], req["phase"]), []).append(req)
    results: list[dict[str, Any]] = []
    principals: dict[str, dict[str, str]] = {}
    for (backend, phase), reqs in sorted(groups.items()):
        spec = backends.get(backend) or {}
        kind = str(spec.get("kind") or backend.split(".", 1)[0])
        source = sources.get(kind) or KindSource(kind)
        if checking_only and not source.checks:
            continue
        principal = principal_of(backend, phase) if source.checks else None
        if not source.checks:
            answer = {"principal": "", "results": [
                {"decision": "unknown", "reason": f"unknown for backend {backend} (provider has no permission check)",
                 "missing_context": []} for _ in reqs]}
        elif not principal:
            answer = {"principal": "", "results": [
                {"decision": "unknown", "reason": f"no principal known for phase {phase} of backend {backend} "
                 f"(set permissions.principals.\"{backend}\".{phase})", "missing_context": []} for _ in reqs]}
        else:
            answer = check_requirements(source, backend, spec.get("config") or {}, principal, reqs, phase=check_with)
        evaluated = answer.get("principal") or principal or ""
        if evaluated:
            principals.setdefault(backend, {})[phase] = evaluated
        for req, result in zip(reqs, answer["results"], strict=True):
            item = {"requirement": dict(req), "backend": backend, "phase": phase, "principal": evaluated,
                    "decision": result["decision"], "reason": result.get("reason", ""),
                    "missing_context": list(result.get("missing_context") or [])}
            for key in ("denied_by", "matched"):
                if result.get(key):
                    item[key] = result[key]
            results.append(item)
    counts = {"allowed": 0, "denied": 0, "unknown": 0, "contingent_denied": 0}
    for item in results:
        if item["decision"] == "denied" and item["requirement"].get("contingent"):
            counts["contingent_denied"] += 1
        else:
            counts[item["decision"]] = counts.get(item["decision"], 0) + 1
    return {"check_with": check_with, "principals": principals, "results": results, "counts": counts}


def pre_apply_check(artifact: Mapping[str, Any], *, clients: Mapping[str, Any], auth: Any,
                    settings: Mapping[str, Any] | None) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """08 step 4b (18 § Pre-apply check): with ``permissions.check`` (or the
    run's ``--permissions-check``, ``settings["_permissions_check"]``) ``warn``
    or ``enforce``, the artifact's requirements of the backends whose provider
    serves a check, against this run's principals (``WhoAmI``) with the
    ``check_with`` credentials. Returns (result, what blocks — empty unless
    ``enforce`` meets a non-contingent ``denied``, or an ``unknown`` with
    ``permissions.unknown = "fail"``). Nothing to check (no field, no
    provider serving a check, ``off``): (None, []) without any call."""
    conf = settings_of(settings)
    mode = check_mode(settings)
    field_ = artifact.get("permissions") or {}
    if mode == "off" or not field_.get("requirements"):
        return None, []
    backends = artifact.get("backends") or {}
    kinds = {str(spec.get("kind")) for spec in backends.values()}
    sources = {kind: source_of(kind, clients[kind]) for kind in kinds if kind in clients}
    if not any(source.checks for source in sources.values()):
        return None, []

    def principal_of(backend: str, phase: str) -> str | None:
        try:
            return auth.ensure(backend, phase).get("principal") or None
        except Exception:  # noqa: BLE001 - credentials of a phase this run cannot get: unknown
            return None

    for backend, spec in sorted(backends.items()):
        source = sources.get(str(spec.get("kind")))
        if source is not None and source.checks:
            try:
                auth.ensure(backend, conf["check_with"])
            except Exception:  # noqa: BLE001 - the check then answers unknown
                pass
    result = check(field_["requirements"], sources=sources, backends=backends, principal_of=principal_of,
                   check_with=conf["check_with"], checking_only=True)
    blocking = findings(result, fail_on_unknown=conf["unknown"] == "fail") if mode == "enforce" else []
    return result, blocking


def gate(executor: Any, plan: Mapping[str, Any], *, clients: Mapping[str, Any], auth: Any,
         settings: Mapping[str, Any] | None) -> None:
    """08 step 4b inside an executor ``preflight``: the check's result is
    kept on the executor (run record, events); a refusal raises
    ``PermissionsRefused`` (the run stops before any mutation)."""
    from . import perf
    from .execute import PermissionsRefused

    with perf.phase("permissions.check"):
        result, blocking = pre_apply_check(plan, clients=clients, auth=auth, settings=settings)
    if check_mode(settings) != "off" and "permissions" not in plan:  # asked for, nothing to check
        executor.permissions_notes.append(
            "permissions: no pre-apply check — the plan file carries no `permissions` field (plan it with "
            "`[permissions]` configured or `--check-permissions`)")
    executor.permissions_check = result
    executor.permissions_blocking = blocking  # in the refusal: not repeated as warnings
    if blocking:
        raise PermissionsRefused(refusal_message(result, blocking))


def permissions_preflight(artifact: Mapping[str, Any], *, clients: Mapping[str, Any], auth: Any,
                          settings: Mapping[str, Any] | None) -> Any:
    """The ``preflight`` of ``bdz apply`` without a plan file (steps 4–6
    skipped there, 08): step 4b alone."""
    def preflight(executor: Any, plan: Mapping[str, Any]) -> Mapping[str, str]:
        gate(executor, plan, clients=clients, auth=auth, settings=settings)
        return {}

    return preflight


def findings(result: Mapping[str, Any], *, fail_on_unknown: bool = False) -> list[dict[str, Any]]:
    """What blocks: non-contingent ``denied`` results (and ``unknown`` ones
    with ``fail_on_unknown``)."""
    return [r for r in result.get("results") or [] if (r["decision"] == "denied"
            and not r["requirement"].get("contingent")) or (fail_on_unknown and r["decision"] == "unknown")]


def _needed_by(req: Mapping[str, Any]) -> str:
    parts = []
    for why in req.get("why") or []:
        where = str(why.get("address") or why.get("type") or "")
        detail = str(why["operation"]) + (f", action {why['action_id']}" if why.get("action_id") else "")
        parts.append(f"{where} ({detail})".strip() + (f": {why['note']}" if why.get("note") else ""))
    return "; ".join(parts[:3]) + (f"; +{len(parts) - 3} more" if len(parts) > 3 else "")


def requirement_line(req: Mapping[str, Any]) -> str:
    return f"{req['action']} on {_resource_text(req['resource'])}"


def refusal_message(result: Mapping[str, Any], blocking: Sequence[Mapping[str, Any]]) -> str:
    """18 § Pre-apply check: everything needed to fix it — the principal,
    phase and backend, the action and resource, the conditions, who needs it
    and why the check refused."""
    lines = [f"apply.permissions_denied: the apply identities lack {len(blocking)} permission"
             f"{'' if len(blocking) == 1 else 's'} this plan needs"]
    by_who: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    for item in blocking:
        by_who.setdefault((item["principal"] or "(no principal)", item["phase"], item["backend"]), []).append(item)
    for (principal, phase, backend), items in sorted(by_who.items()):
        lines.append(f"  {principal} (phase {phase}, backend {backend})")
        for item in items:
            req = item["requirement"]
            lines.append(f"  {requirement_line(req)}" + ("  [unknown]" if item["decision"] == "unknown" else ""))
            for cond in req.get("conditions") or []:
                lines.append(f"      when {_condition_text(cond)}")
            lines.append(f"      needed by {_needed_by(req)}")
            why = item.get("reason") or ""
            if item.get("denied_by"):
                why = f"{why} ({item['denied_by']})" if why else str(item["denied_by"])
            if item.get("missing_context"):
                why += f"; missing context {', '.join(item['missing_context'])}"
            lines.append(f"      {why}")
    lines.append("  nothing was changed; fix the role or apply with --permissions-check warn")
    return "\n".join(lines)


def warnings_of(result: Mapping[str, Any], skip: Sequence[Mapping[str, Any]] = ()) -> list[str]:
    """One line per result that is not ``allowed`` (warn mode, contingent
    denials, unknowns), but those in ``skip`` (a refusal names them)."""
    out = []
    skipped = {id(item) for item in skip}
    for item in result.get("results") or []:
        if item["decision"] == "allowed" or id(item) in skipped:
            continue
        req = item["requirement"]
        what = "denied" if item["decision"] == "denied" else "unknown"
        if item["decision"] == "denied" and req.get("contingent"):
            what = "denied (contingent: only recover would need it)"
        text = f"permissions: {what}: {requirement_line(req)} for {item['principal'] or '(no principal)'} " \
               f"(phase {item['phase']}, backend {item['backend']}), needed by {_needed_by(req)}"
        if item.get("reason"):
            text += f" — {item['reason']}"
        out.append(text)
    return out


def check_summary(result: Mapping[str, Any]) -> dict[str, Any]:
    """The run record's (and the plan event's) compact form: counts,
    principals, and the results that are not ``allowed``."""
    def brief(item: Mapping[str, Any]) -> dict[str, Any]:
        req = item["requirement"]
        out = {"backend": item["backend"], "phase": item["phase"], "principal": item["principal"],
               "action": req["action"], "resource": req["resource"], "decision": item["decision"],
               "contingent": bool(req.get("contingent")), "reason": item.get("reason", ""),
               "needed_by": _needed_by(req)}
        if item.get("denied_by"):
            out["denied_by"] = item["denied_by"]
        return out

    return {"check_with": result.get("check_with"), "counts": dict(result.get("counts") or {}),
            "principals": dict(result.get("principals") or {}),
            "not_allowed": [brief(i) for i in result.get("results") or [] if i["decision"] != "allowed"]}


def check_text(result: Mapping[str, Any], *, verbose: int = 0) -> str:
    """The "Permissions" section of ``bdz plan --check-permissions`` and
    ``bdz permissions check`` (18 § CLI)."""
    by_phase: dict[str, set[str]] = {}
    for phases in (result.get("principals") or {}).values():
        for phase, principal in phases.items():
            if principal:
                by_phase.setdefault(phase, set()).add(principal)
    head = "Permissions"
    named = [f"{phase} as {', '.join(sorted(by_phase[phase]))}" for phase in ("apply", "secrets", "observe")
             if phase in by_phase]
    if named:  # as 18 § CLI's sample: who runs what, and whose rights asked the cloud
        head += f" ({'; '.join(named)}, checked with the {result.get('check_with')} role)"
    lines = [head]
    results = result.get("results") or []
    plain = [r for r in results if not r["requirement"].get("contingent")]
    contingent = [r for r in results if r["requirement"].get("contingent")]
    allowed = sum(1 for r in plain if r["decision"] == "allowed")
    lines.append(f"  allowed   {allowed}")
    for item in plain:
        if item["decision"] == "allowed" and not verbose:
            continue
        label = {"denied": "DENIED ", "unknown": "unknown", "allowed": "allowed"}[item["decision"]]
        why = item.get("reason") or ""
        if item.get("missing_context"):
            why = f"missing context {', '.join(item['missing_context'])}"
        lines.append(f"  {label}   {requirement_line(item['requirement'])}   {_needed_by(item['requirement'])}"
                     + (f"   {why}" if why else ""))
    if contingent:
        tally: dict[str, int] = {}
        for item in contingent:
            tally[item["decision"]] = tally.get(item["decision"], 0) + 1
        lines.append("  contingent: " + ", ".join(f"{n} {d}" for d, n in sorted(tally.items())))
    if not results:
        lines.append("  (nothing checked: no provider of this plan serves a permission check)")
    return "\n".join(lines)


# --------------------------------------------------------------------------- render, check (level 3)


def render_documents(source: KindSource, backend_id: str, config: Mapping[str, Any],
                     requirements: Sequence[Mapping[str, Any]], *, format: str, name_prefix: str = "",
                     scope_tags: bool = True, guard_markers: bool = True, compact: bool = False,
                     max_document_size: int = 0, options: Mapping[str, str] | None = None) -> dict[str, Any]:
    """18 § render through the provider (pure): ``{documents: [{name,
    media_type, content, requirement_indexes}], not_rendered, warnings}`` for
    aggregated requirements of one backend instance. Every requirement is in
    a document or ``not_rendered`` (checked: a provider dropping one is an
    error, never a silent widening)."""
    from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
    from buldoz_provider.permissions import requirement_pb

    from .backend import _backend

    if source.client is None or format not in ((source.capability or {}).get("render_formats") or []):
        raise PermissionsError("permissions.no_render",
                               f"{backend_id}: the provider renders no {format!r} documents")
    try:
        answer = source.client.stub.RenderPermissionDocuments(pb.RenderPermissionDocumentsRequest(
            backend=_backend(backend_id, config),
            requirements=[requirement_pb({**r, "note": ""}) for r in requirements], format=format,
            name_prefix=name_prefix, scope_tags=scope_tags, guard_markers=guard_markers, compact=compact,
            max_document_size=max_document_size, options=dict(options or {})), timeout=60)
    except Exception as exc:  # noqa: BLE001 - a gRPC failure: named
        raise PermissionsError("permissions.provider_error", f"{backend_id}: render failed: {exc}") from None
    if answer.HasField("error"):
        raise PermissionsError("permissions.provider_error", f"{backend_id}: render: {answer.error.message}")
    out = {
        "documents": [{"name": d.name, "media_type": d.media_type, "content": d.content.decode("utf-8"),
                       "requirement_indexes": list(d.requirement_indexes)} for d in answer.documents],
        "not_rendered": [{"requirement_index": n.requirement_index, "reason": n.reason}
                         for n in answer.not_rendered],
        "warnings": [{"code": w.code, "message": w.message, "requirement_indexes": list(w.requirement_indexes)}
                     for w in answer.warnings],
    }
    covered = {i for d in out["documents"] for i in d["requirement_indexes"]}
    covered |= {n["requirement_index"] for n in out["not_rendered"]}
    lost = sorted(set(range(len(requirements))) - covered)
    if lost:
        raise PermissionsError("permissions.provider_error",
                               f"{backend_id}: render dropped requirement(s) {lost} silently")
    return out


def check_requirements(source: KindSource, backend_id: str, config: Mapping[str, Any], principal: str,
                       requirements: Sequence[Mapping[str, Any]], *, phase: str = "observe") -> dict[str, Any]:
    """18 § check through the provider, with ``phase``'s credentials (the
    provider must have them): ``{principal, results: [{index, decision,
    denied_by?, reason, matched?, missing_context}]}``, one per requirement;
    a provider without the check, or a check that could not run, answers
    ``unknown`` for each (never ``allowed``)."""
    from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
    from buldoz_provider.permissions import requirement_pb

    from .backend import _backend

    def unknown(reason: str) -> dict[str, Any]:
        return {"principal": principal, "results": [
            {"index": i, "decision": "unknown", "reason": reason, "missing_context": []}
            for i in range(len(requirements))]}

    if source.client is None or not (source.capability or {}).get("check"):
        return unknown(f"unknown for backend {backend_id} (provider has no permission check)")
    phases = {"resolve": pb.PHASE_RESOLVE, "observe": pb.PHASE_OBSERVE, "secrets": pb.PHASE_SECRETS,
              "apply": pb.PHASE_APPLY}
    try:
        answer = source.client.stub.CheckPermissions(pb.CheckPermissionsRequest(
            phase=phases[phase], backend=_backend(backend_id, config), principal=principal,
            requirements=[requirement_pb({**r, "note": ""}) for r in requirements]), timeout=120)
    except Exception as exc:  # noqa: BLE001 - reported per requirement
        return unknown(f"check failed: {exc}")
    if answer.HasField("error"):
        return unknown(f"check could not run: {answer.error.message}")
    result = pb.CheckPermissionsResponse.Result
    names = {result.ALLOWED: "allowed", result.DENIED: "denied", result.UNKNOWN: "unknown"}
    denied = {result.NOT_GRANTED: "not_granted", result.EXPLICIT_DENY: "explicit_deny",
              result.BOUNDARY: "boundary", result.ORGANIZATION: "organization",
              result.RESOURCE_POLICY: "resource_policy"}
    out = unknown("no answer for this requirement")
    for r in answer.results:
        if r.requirement_index >= len(requirements):
            continue
        item: dict[str, Any] = {"index": r.requirement_index, "decision": names.get(r.decision, "unknown"),
                                "reason": r.reason, "missing_context": list(r.missing_context)}
        if r.decision == result.DENIED:
            item["denied_by"] = denied.get(r.denied_by, "not_granted")
        if r.matched:
            item["matched"] = r.matched
        out["results"][r.requirement_index] = item
    out["principal"] = answer.evaluated_principal or principal
    return out


# --------------------------------------------------------------------------- text


def _resource_text(sel: Mapping[str, Any]) -> str:
    if sel.get("any"):
        return "(any)"
    return str(sel.get("exact", sel.get("pattern")))


def _condition_text(cond: Mapping[str, Any]) -> str:
    kind = cond.get("kind")
    if kind == "request_tag":
        return f"request tag {cond['key']}={'|'.join(cond['values'])}"
    if kind == "resource_tag":
        if cond.get("op") == "absent":
            return f"resource tag {cond['key']} absent"
        return f"resource tag {cond['key']}={'|'.join(cond['values'])}"
    if kind == "request_tag_keys":
        sign = "within" if cond.get("op") == "subset" else "outside"
        return f"tag keys {sign} {', '.join(cond['keys'])}"
    return f"{cond.get('key')} {cond.get('operator')} {'|'.join(cond.get('values') or [])}"


def _why_text(whys: Sequence[Mapping[str, Any]], verbose: int) -> str:
    by_address: dict[str, list[str]] = {}
    for why in whys:
        op = str(why["operation"]) + (f" ({why['action_id']})" if why.get("action_id") else "")
        address = str(why.get("address") or why.get("type") or "")
        by_address.setdefault(address, [])
        if op not in by_address[address]:
            by_address[address].append(op)
    parts = [f"{a} {', '.join(ops)}".strip() for a, ops in by_address.items()]
    limit = len(parts) if verbose else 3
    text = "; ".join(parts[:limit])
    return text + (f"; +{len(parts) - limit} more" if len(parts) > limit else "")


def render_text(doc: Mapping[str, Any], *, verbose: int = 0) -> str:
    """``bdz permissions show`` (18 § CLI): per backend and phase, one line a
    requirement — action, resource, conditions, who needs it."""
    mode = "plan mode" if doc["mode"] == "plan" else "stack mode"
    lines = [f"Permissions for stack {doc['stack']} ({mode}"
             + (f", plan {str(doc['plan_hash']).removeprefix('sha256:')[:12]}" if doc.get("plan_hash") else "") + ")"]
    coverage = doc["coverage"]
    blocks: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for req in doc["requirements"]:
        blocks.setdefault((req["backend"], req["phase"]), []).append(req)
    order = {p: i for i, p in enumerate(PHASES)}
    shown: set[str] = set()
    backends = sorted({b for b, _ in blocks} | set(coverage), key=lambda b: (b == STORE_BACKEND, b))
    for backend in backends:
        cov = coverage.get(backend)
        phases = sorted({p for b, p in blocks if b == backend}, key=order.__getitem__)
        for phase in phases:
            reqs = blocks[(backend, phase)]
            if backend not in shown:
                shown.add(backend)
                if cov is not None:
                    plain = ", plain provider" if cov.get("plain") else ""
                    codec = f", codec: {cov['codec']}" if cov.get("codec") else ""
                    lines.append(f"backend {backend} ({cov['kind']}{plain}, coverage: {cov['level']}{codec})")
                    if cov["level"] in ("registry", "overlay"):
                        lines.append(f"  ({cov['level']} level: no ownership conditions, certainty possible"
                                     + (", every resource any)" if cov["level"] == "registry" else ")"))
                else:
                    lines.append(f"backend {backend} ({reqs[0]['kind']}, engine)")
            lines.append(f"  phase {phase}")
            width = max(len(r["action"]) for r in reqs)
            rwidth = max(len(_resource_text(r["resource"])) for r in reqs)
            for req in reqs:
                conds = "; ".join(_condition_text(c) for c in req["conditions"])
                flags = [f for f in ("contingent" if req["contingent"] else "",
                                     "conditional" if req["certainty"] == "conditional" else "",
                                     "permission_management" if "permission_management" in req["labels"] else "")
                         if f]
                line = f"    {req['action']:<{width}}  {_resource_text(req['resource']):<{rwidth}}"
                line += f"  {conds}" if conds else ""
                line += f"  {_why_text(req['why'], verbose)}"
                line += f"  [{', '.join(flags)}]" if flags else ""
                lines.append(line.rstrip())
        if cov is not None and backend not in shown and not (cov["unknown_types"] or cov["missing"]):
            continue
        if cov is not None and backend not in shown:
            shown.add(backend)
            lines.append(f"backend {backend} ({cov['kind']}, coverage: {cov['level']})")
        for item in (cov or {}).get("unknown_types") or []:
            lines.append(f"  unknown: {item['type']} ({', '.join(item['operations'])}) — no permissions data for "
                         + ("this plain provider (its overlay has no permissions section for it)" if cov.get("plain")
                            else "this type (no api_calls in its registry entry)"))
        for item in (cov or {}).get("missing") or []:
            where = "the overlay's permissions" if cov.get("plain") else "the registry's api_calls"
            what = f"{item['type']} {item['operation']}" if item.get("type") else item["operation"]
            lines.append(f"  missing: {what} — not in {where}")
    summary = doc["summary"]
    tail = f"{summary['requirements']} requirement{'' if summary['requirements'] == 1 else 's'}"
    tail += f" ({summary['contingent']} contingent, {summary['conditional']} conditional)"
    if summary["unknown_backends"]:
        tail += f", {summary['unknown_backends']} backend{'' if summary['unknown_backends'] == 1 else 's'} unknown"
    if summary["unknown_types"]:
        tail += f", {summary['unknown_types']} type{'' if summary['unknown_types'] == 1 else 's'} unknown"
    if summary["missing_operations"]:
        tail += f", {summary['missing_operations']} operation{'' if summary['missing_operations'] == 1 else 's'} missing"
    lines.append(tail)
    return "\n".join(lines)
