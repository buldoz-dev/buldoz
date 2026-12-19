"""Permission requirements: the neutral model (18, proposal; M7.1).

What a stack's identities need, per phase, computed without credentials and
without any cloud call:

- **stack mode** (``stack_requirements``): every operation the stack's types
  may need — from the IR (synth), the stack's rows (deletes of rows the
  program dropped, deposed objects) and the lock file (inventories, lookups);
- **plan mode** (``plan_requirements``): exactly what applying a plan file
  needs, from its actions and the registry entries it embeds (08).

Sources, per backend kind and type (18 § Where requirements come from): the
provider's ``permissions`` capability (level 3, M7.2: not served yet); a
plain provider's overlay ``permissions`` section (level 2, 05 § Plain-provider
overlay); the registry's ``api_calls`` (level 1: every resource ``any``, no
condition, certainty ``possible``); else the type is listed unknown (level 0).
A plain Terraform provider makes its own calls, not the ones a Buldoz
provider's registry lists: in plain mode only the overlay counts.

Actions, resources and condition keys are **opaque** strings here: compared
byte for byte, patterns matched with the neutral grammar (``*`` = any run of
characters). ``aggregate`` deduplicates, subsumes and orders (18 §
Aggregation); the output is deterministic (same inputs, same JCS bytes).
The document shape: ``docs/specs/m0/permissions.schema.json``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from buldoz_core import canonicalize

__all__ = [
    "PHASES", "KindSource", "PermissionsError", "aggregate", "document", "plan_requirements", "provider_sources",
    "render_text", "selector_covers", "stack_requirements", "store_requirements",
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
    source); ``capability``: it serves the ``permissions`` RPC (M7.2)."""

    kind: str
    plain: bool = False
    overlay: Mapping[str, Any] | None = None
    capability: bool = False
    error: str = ""  # the provider could not start: registry level assumed


def provider_sources(providers: Mapping[str, Any], registries: Mapping[str, Any] | None,
                     kinds: Iterable[str], *, on_warning: Any = None) -> dict[str, KindSource]:
    """Start each kind's provider (``Describe``, or a plain provider's schema
    calls: pure, no credentials) to learn whether it runs plain and what its
    overlay says; stop it again. A kind without a configured provider, or
    whose provider fails to start, is taken at registry level (warned)."""
    from .run import _clients

    out: dict[str, KindSource] = {}
    for kind in sorted(set(kinds)):
        if kind not in providers:
            out[kind] = KindSource(kind, error="no provider configured")
        else:
            try:
                clients, started = _clients({kind: providers[kind]}, registries)
            except Exception as exc:  # noqa: BLE001 - reported, registry level assumed
                out[kind] = KindSource(kind, error=f"{exc.__class__.__name__}: {exc}")
            else:
                try:
                    client = clients[kind]
                    overlay = client.plain_overlay
                    out[kind] = KindSource(kind, plain=client.plain,
                                           overlay=dict(overlay) if overlay is not None else None)
                finally:
                    for c in started:
                        c.close()
        if out[kind].error and on_warning is not None:
            on_warning(f"provider {kind}: {out[kind].error}; permissions taken from the registry's api_calls")
    return out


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


class _Collector:
    """Raw requirements and coverage, before aggregation."""

    def __init__(self, sources: Mapping[str, KindSource], backends: Mapping[str, Mapping[str, Any]]):
        self.sources = sources
        self.backends = backends
        self.reqs: list[dict[str, Any]] = []
        self.coverage: dict[str, dict[str, Any]] = {}
        self._unknown: dict[tuple[str, str], set[str]] = {}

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
            contingent: bool = False, values: Mapping[str, Any] | None = None, why: Mapping[str, Any]) -> None:
        kind = self.kind_of(backend)
        source = self.sources.get(kind) or KindSource(kind)
        level, table = _type_table(type_ref, entry, source)
        cov = self._cov(backend)
        cov["types"][type_ref] = level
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

    def finish(self) -> dict[str, dict[str, Any]]:
        for (backend, type_ref), ops in sorted(self._unknown.items()):
            self._cov(backend)["unknown_types"].append({"type": type_ref, "operations": sorted(ops)})
        for cov in self.coverage.values():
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
                       ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Raw requirements and coverage of a stack (stack mode). ``rows``:
    address → row data; ``entries``: type → registry entry (None: unknown
    type); ``lock_entries``: the lock entries synth consumed."""
    backends: dict[str, Mapping[str, Any]] = {}
    for data in rows.values():  # rows of backends the program dropped: the instance they recorded
        record = data.get("backend_config")
        if isinstance(data.get("backend"), str) and isinstance(record, Mapping):
            backends.setdefault(data["backend"], record)
    backends.update(ir.get("backends") or {})
    col = _Collector(sources, backends)
    declared: set[str] = set()
    for node in ir.get("resources") or []:
        address, type_ref, backend = str(node["address"]), str(node["type"]), str(node["backend"])
        declared.add(address)
        entry = entries.get(type_ref)
        _, table = _type_table(type_ref, entry, sources.get(col.kind_of(backend)) or KindSource(col.kind_of(backend)))
        # the values the IR knows, not the live row's identifier: a stack-mode
        # document outlives the object (a replace makes one with another id)
        values = _node_values(node)
        for op, contingent in _lifecycle_ops(entry or {}, table, adopt=bool(node.get("adopt"))):
            col.add(backend, type_ref, entry, op, contingent=contingent, values=values,
                    why={"type": type_ref, "address": address, "operation": op})
    for address, data in sorted(rows.items()):
        type_ref, backend = data.get("type"), data.get("backend")
        if not isinstance(type_ref, str) or not isinstance(backend, str):
            continue
        entry = entries.get(type_ref) or {}
        # these objects exist: their identifiers narrow what acts on them
        objects: list[tuple[Any, list[str], str]] = []
        if address not in declared and data.get("status") in _ROW_LIVE:
            release = (data.get("lifecycle") or {}).get("retain_on_delete")
            untag = "update:tags" if entry.get("composite") else "untag"
            objects.append((data.get("identifier"), ["observe:by_ids", *([untag] if release else _delete_ops(entry))],
                            "removed from the program"))
        for old in data.get("deposed") or []:
            objects.append((old.get("identifier") if isinstance(old, Mapping) else None,
                            ["observe:by_ids", *_delete_ops(entry)], "deposed object"))
        for identifier, ops, note in objects:
            for op in dict.fromkeys(ops):
                col.add(backend, type_ref, entries.get(type_ref), op,
                        values=identifier if isinstance(identifier, Mapping) else None,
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


def _action_ops(action: Mapping[str, Any], entry: Mapping[str, Any], table: Mapping[str, Any]
                ) -> list[tuple[str, bool]]:
    """(operation, contingent) of one plan action (18 § Stack mode and plan mode)."""
    kind = str(action.get("kind"))
    composite = entry.get("composite") or {}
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
                ops += [("tag", False), ("untag", False)]
            if paths - {tag_prop}:
                updates = _update_ops(entry, table)
                ops += [(op, False) for op in updates] or [("update", False)]
        if "update" in _lro(entry):
            ops.append(("poll", False))
    elif kind == "resume":
        ops += [("create" if s == "create" else f"update:{s}", False) for s in action.get("steps") or []]
    elif kind in ("delete", "replace.delete"):
        ops += [(op, False) for op in _delete_ops(entry)]
    elif kind == "adopt":
        ops += [("import", False), ("update:tags" if composite else "tag", False)]
    elif kind == "move":
        ops += [("update:tags", False)] if composite else [("tag", False), ("untag", False)]
    elif kind == "release":
        ops.append(("update:tags" if composite else "untag", False))
    ops.append(("observe:by_ids", False))  # every action: the step 5 re-observation
    return _unique(ops)


def plan_requirements(artifact: Mapping[str, Any], *, sources: Mapping[str, KindSource],
                      store: Sequence[Mapping[str, Any]] = ()
                      ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Raw requirements and coverage of applying ``artifact`` (plan mode):
    from its actions only, with the registry entries it embeds."""
    backends = dict(artifact.get("backends") or {})
    col = _Collector(sources, backends)
    embedded = artifact.get("registry") or {}
    for action in artifact.get("actions") or []:
        type_ref, backend = str(action.get("type", "")), str(action.get("backend", ""))
        entry = (embedded.get(type_ref) or {}).get("entry")
        kind = col.kind_of(backend)
        _, table = _type_table(type_ref, entry, sources.get(kind) or KindSource(kind))
        for op, contingent in _action_ops(action, entry or {}, table):
            if op == "update":  # a non-composite update its source lists no update:<key> for
                col.missing(backend, op, type_ref)
                continue
            col.add(backend, type_ref, entry, op, contingent=contingent, values=action.get("after"),
                    why={"type": type_ref, "address": str(action.get("address", "")), "operation": op,
                         "action_id": str(action.get("id", ""))})
    col.reqs.extend(dict(r) for r in store)
    return col.reqs, col.finish()


# --------------------------------------------------------------------------- document


def _covers_address(target: str, address: str) -> bool:
    return not target or address == target or address.startswith(target.rstrip("/") + "/")


def document(*, mode: str, stack: str, requirements: Iterable[Mapping[str, Any]],
             coverage: Mapping[str, Mapping[str, Any]], phases: Sequence[str] | None = None,
             backends: Sequence[str] | None = None, targets: Sequence[str] | None = None,
             exclude_contingent: bool = False, plan_hash: str | None = None) -> dict[str, Any]:
    """The aggregated document (``permissions.schema.json``). Filters apply to
    the raw requirements: ``phases``, ``backends`` (``store`` = the engine's),
    ``targets`` (address prefixes; requirements without an address, the
    store's, stay)."""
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
            raw.append({**req, "why": whys})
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
                    lines.append(f"backend {backend} ({cov['kind']}{plain}, coverage: {cov['level']})")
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
