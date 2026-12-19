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
import json
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from buldoz_core import canonicalize

__all__ = [
    "PHASES", "KindSource", "PermissionsError", "aggregate", "check_requirements", "document", "open_sources",
    "plan_requirements", "provider_sources", "render_documents", "render_text", "selector_covers",
    "stack_requirements", "store_requirements",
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


def _cond_keys(req: Mapping[str, Any]) -> frozenset[bytes]:
    return frozenset(_jcs(c) for c in req["conditions"])


def _why_key(why: Mapping[str, Any]) -> tuple[str, ...]:
    return (str(why.get("address", "")), str(why.get("operation", "")), str(why.get("action_id", "")),
            str(why.get("type", "")), str(why.get("note", "")))


def _sorted_whys(whys: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    unique = {_jcs(dict(w)): dict(w) for w in whys}
    return sorted(unique.values(), key=_why_key)


def _merge(into: dict[str, Any], other: Mapping[str, Any]) -> None:
    """``other``'s need is met by ``into``: provenance moves over; certainty
    takes the strongest, contingent stays only if both were, labels unite."""
    into["why"] = into["why"] + list(other["why"])
    if _CERTAINTY[other["certainty"]] < _CERTAINTY[into["certainty"]]:
        into["certainty"] = other["certainty"]
    into["contingent"] = bool(into["contingent"] and other["contingent"])
    into["labels"] = sorted(set(into["labels"]) | set(other["labels"]))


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
    return (len(req["conditions"]), rank, literals, _jcs(req["resource"]), _jcs(req["conditions"]))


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
        key = (req["backend"], req["phase"], req["action"], _jcs(req["resource"]), _jcs(req["conditions"]))
        if key in dedup:
            _merge(dedup[key], req)
        else:
            dedup[key] = req
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for req in dedup.values():
        groups.setdefault((req["backend"], req["phase"], req["action"]), []).append(req)
    out: list[dict[str, Any]] = []
    for group in groups.values():
        kept: list[dict[str, Any]] = []
        for req in sorted(group, key=_breadth):
            conds = _cond_keys(req)
            survivor = next((s for s in kept if _cond_keys(s) <= conds
                             and selector_covers(s["resource"], req["resource"])), None)
            if survivor is None:
                kept.append(req)
            else:
                _merge(survivor, req)
        out.extend(kept)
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
    client: Any = field(default=None, repr=False)
    error: str = ""  # the provider could not start: registry level assumed

    @property
    def answers(self) -> bool:
        """Level 3: the running provider serves ``Permissions``."""
        return bool(self.client is not None and not self.plain and (self.capability or {}).get("requirements"))


@contextlib.contextmanager
def open_sources(providers: Mapping[str, Any], registries: Mapping[str, Any] | None,
                 kinds: Iterable[str], *, on_warning: Any = None) -> Iterator[dict[str, KindSource]]:
    """Start each kind's provider (``Describe``, or a plain provider's schema
    calls: pure, no credentials) to learn whether it runs plain, what its
    overlay says and what it serves of the permissions capability; a
    provider serving it stays up for the pure ``Permissions`` /
    ``RenderPermissionDocuments`` calls until the block ends, the others are
    stopped at once. A kind without a configured provider, or whose provider
    fails to start, is taken at registry level (warned)."""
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
                    client = clients[kind]
                    overlay = client.plain_overlay
                    description = client.description or {}
                    source = KindSource(kind, plain=client.plain,
                                        overlay=dict(overlay) if overlay is not None else None,
                                        capability=(description.get("capabilities") or {}).get("permissions"),
                                        codec=description.get("ownership_codec"),
                                        types=frozenset(description.get("types") or ()), client=client)
                    if source.answers or (source.capability or {}).get("render_formats"):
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


class _Collector:
    """Raw requirements and coverage, before aggregation. ``stack`` and
    ``store_id`` make the markers a level-3 query carries (``store_id`` None:
    a store not made yet, only the stack marker)."""

    def __init__(self, sources: Mapping[str, KindSource], backends: Mapping[str, Mapping[str, Any]], *,
                 stack: str = "", store_id: str | None = None):
        self.sources = sources
        self.backends = backends
        self.stack = stack
        self.store_id = store_id
        self.reqs: list[dict[str, Any]] = []
        self.coverage: dict[str, dict[str, Any]] = {}
        self._unknown: dict[tuple[str, str], set[str]] = {}
        self._jobs: dict[str, list[_Job]] = {}
        self._levels: dict[tuple[str, str], set[str]] = {}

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
        from .markers import DEFAULT_CODEC, encode

        source = self.sources.get(self.kind_of(backend)) or KindSource(self.kind_of(backend))
        codec = source.codec or DEFAULT_CODEC
        keys = codec.get("keys") or DEFAULT_CODEC["keys"]
        out = {keys["stack"]: encode(stack, codec)}
        if self.store_id:
            out[keys["managed_by"]] = encode(self.store_id, codec)
        return out

    def _query(self, n: int, job: _Job) -> Any:
        from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb

        phases = {"resolve": pb.PHASE_RESOLVE, "observe": pb.PHASE_OBSERVE, "secrets": pb.PHASE_SECRETS,
                  "apply": pb.PHASE_APPLY}
        query = pb.PermissionQuery(query_id=n, phase=phases[phase_of(job.op)], type=job.type_ref,
                                   operation=job.op, action_kind=job.action_kind,
                                   ownership_tags=self._markers(job.backend, self.stack))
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
                what = f"{backend}: {job.type_ref} {job.op}"
                if got is None:
                    raise PermissionsError("permissions.provider_error", f"{what}: no answer from the provider")
                if got.HasField("error"):
                    raise PermissionsError("permissions.provider_error", f"{what}: {got.error.message}")
                if got.unsupported:
                    self._add_table(backend, job.type_ref, job.entry, job.op, contingent=job.contingent,
                                    values=None if job.op.startswith("observe:") else job.values, why=job.why)
                    continue
                self._levels.setdefault((backend, job.type_ref), set()).add("provider")
                for msg in got.requirements:
                    req = requirement_from_pb(msg)
                    note = req.pop("note", "")
                    why = dict(job.why)
                    if note:
                        why["note"] = f"{why['note']}: {note}" if why.get("note") else note
                    self.reqs.append({**req, "phase": req["phase"] or phase_of(job.op), "backend": backend,
                                      "kind": source.kind, "contingent": bool(req["contingent"] or job.contingent),
                                      "source": "provider", "why": [why]})
        self._jobs.clear()

    def finish(self) -> dict[str, dict[str, Any]]:
        self.resolve()
        for (backend, type_ref), levels in self._levels.items():
            self._cov(backend)["types"][type_ref] = min(levels, key=_LEVELS.__getitem__)
        for (backend, type_ref), ops in sorted(self._unknown.items()):
            self._cov(backend)["unknown_types"].append({"type": type_ref, "operations": sorted(ops)})
        for cov in self.coverage.values():
            if "provider" in cov["types"].values():  # markers encoded offline: the Describe codec (18)
                cov["codec"] = "default"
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
                       store_id: str | None = None) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Raw requirements and coverage of a stack (stack mode). ``rows``:
    address → row data; ``entries``: type → registry entry (None: unknown
    type); ``lock_entries``: the lock entries synth consumed; ``store_id``:
    the store's (None: not made yet, queries carry the stack marker only)."""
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
                      ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Raw requirements and coverage of applying ``artifact`` (plan mode):
    from its actions only, with the registry entries it embeds. ``rows``
    ((stack, address) → identifier) and ``by_pid`` (pid → identifier): what
    the store says of the objects acted on (◆ M7.2: they narrow updates and
    deletes of provider-assigned identities to the object), when read."""
    backends = dict(artifact.get("backends") or {})
    stack = str(artifact.get("stack") or "")
    col = _Collector(sources, backends, stack=stack, store_id=artifact.get("store_id") or None)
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
    _reobservation(col, artifact, embedded)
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
