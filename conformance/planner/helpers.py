"""Builders for planner tests: IR documents over the fake bundle, a simulated
apply that turns a plan into rows (what the executor of step 8 will do),
and plan-schema validation."""

from __future__ import annotations

import copy
import itertools
import json
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from conftest import SPECS, load_json

FAKE = str(SPECS / "fake-registry")
FAKE_ROOT = load_json(SPECS / "fake-registry" / "manifest.json")["root"]
REGISTRIES = {"fake": FAKE}
STORE_ID = "abcdefghijklmnopqrstuvwxyz"[:26]
CONFIG = {"partition": "fake", "account": "111122223333", "region": "eu-west-3"}
H = "sha256:" + "0" * 64

_SCHEMAS = [load_json(SPECS / n) for n in (
    "plan.schema.json", "ir.schema.json", "registry-entry.schema.json", "permissions.schema.json")]
_VALIDATOR = Draft202012Validator(
    _SCHEMAS[0], registry=Registry().with_resources([(s["$id"], Resource.from_contents(s)) for s in _SCHEMAS])
)


def check_schema(plan: dict[str, Any]) -> dict[str, Any]:
    errors = [f"{list(e.absolute_path)}: {e.message[:200]}" for e in _VALIDATOR.iter_errors(plan)]
    assert errors == [], errors
    return plan


def node(address: str, type_: str, props: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    return {"address": address, "type": f"fake:{type_}", "backend": "fake.main", "properties": props or {},
            "origin": {"file": "main.py", "line": 1}, **extra}


def ref(address: str, *path: str) -> dict[str, Any]:
    return {"$t": "ref", "address": address, "path": list(path)}


def autoname(prefix: str, n: int = 7) -> dict[str, Any]:
    return {"$t": "autoname", "prefix": prefix, "suffix_len": n}


def ir(*nodes: dict[str, Any], stack: str = "demo", **extra: Any) -> dict[str, Any]:
    return {
        "ir_version": "0.1",
        "stack": stack,
        "program": {"entry": "main.py", "sources_hash": H, "buldoz": "0.1.0", "python": "3.13"},
        "lock_hash": H,
        "registries": {"fake": FAKE_ROOT},
        "backends": {"fake.main": {"kind": "fake", "config": dict(CONFIG)}},
        "resources": sorted(nodes, key=lambda n: n["address"]),
        **extra,
    }


_ids = itertools.count(1)


def _fill(value: Any, rows: dict[str, dict[str, Any]]) -> Any:
    if isinstance(value, dict):
        if value.get("$t") == "unknown":
            src = value["from"]
            observed = rows[src["address"]]["observed"]
            for step in src["path"]:
                observed = observed[step]
            return observed
        if value.get("$t") == "interp":
            return "".join(p if isinstance(p, str) else str(_fill(p, rows)) for p in value["parts"])
        return {k: _fill(v, rows) for k, v in value.items()}
    if isinstance(value, list):
        return [_fill(v, rows) for v in value]
    return value


def simulate_apply(plan: dict[str, Any], rows: list[dict[str, Any]], the_ir: dict[str, Any]) -> list[dict[str, Any]]:
    """Rows after applying ``plan`` faithfully (no drift, provider ids invented)."""
    state = {r["address"]: copy.deepcopy(r["data"]) for r in rows}
    versions = {r["address"]: r.get("content_version", 1) for r in rows}
    nodes = {n["address"]: n for n in the_ir["resources"]}
    for action in sorted(plan["actions"], key=lambda a: int(a["id"][1:])):
        address = action["address"]
        kind = action["kind"]
        if kind in ("delete", "release"):
            if action.get("reason") == "deposed":
                state[address]["deposed"] = []
            else:
                state.pop(address, None)
            continue
        if kind in ("replace.delete", "await_move"):
            continue
        if kind == "move":
            src = action["from"]
            if src["address"] in state and src["stack"] == plan["stack"]:
                state[address] = state.pop(src["address"])
            continue
        applied = _fill(action.get("after", {}), state)
        data = state.get(address, {})
        observed = dict(applied)
        read_only, computed = _read_only(action["type"])
        fresh = kind in ("create", "replace.create", "adopt")
        for key in read_only:
            previous = (data.get("observed") or {}).get(key)
            if fresh or previous is None or key in computed:
                observed[key] = f"{key.lower()}-{next(_ids):04d}"
            else:
                observed[key] = previous
        node = nodes.get(address, {})
        generation = action.get("replace", {}).get("generation", data.get("generation", 0))
        state[address] = {
            **data,
            "type": action["type"],
            "backend": action["backend"],
            "pid": f"fake/{address}/{generation}",
            "status": "live",
            "applied_inputs": applied,
            "observed": observed,
            "generation": generation,
            "lifecycle": node.get("lifecycle", {}),
            "deps": sorted(_refs(node)),
            "origin": node.get("origin", {"file": "main.py", "line": 1}),
        }
        state[address].pop("applied_unknown", None)
        versions[address] = versions.get(address, 0) + 1
    return [{"stack": plan["stack"], "address": a, "data": d, "row_version": versions.get(a, 1),
             "content_version": versions.get(a, 1)} for a, d in sorted(state.items())]


def _refs(value: Any) -> set[str]:
    out: set[str] = set()
    if isinstance(value, dict):
        if value.get("$t") == "ref":
            out.add(value["address"])
        for v in value.values():
            out |= _refs(v)
    elif isinstance(value, list):
        for v in value:
            out |= _refs(v)
    return out


def _read_only(type_ref: str) -> tuple[set[str], set[str]]:
    """(read-only attributes without a derive, provider-computed ones)."""
    index = load_json(SPECS / "fake-registry" / "index.json")
    entry = load_json(SPECS / "fake-registry" / "types" / (index[type_ref].split(":", 1)[1] + ".json"))
    derived = set(entry.get("derive") or {})
    read_only = {p[0] for p in entry.get("read_only") or []} - derived
    computed = {k[1:] for k, m in entry.get("properties", {}).items() if m.get("provider_computed")}
    return read_only, computed


def row(address: str, type_: str, applied: dict[str, Any], *, observed: dict[str, Any] | None = None,
        cv: int = 3, **data: Any) -> dict[str, Any]:
    return {"stack": "demo", "address": address, "row_version": cv, "content_version": cv, "data": {
        "type": f"fake:{type_}", "backend": "fake.main", "pid": f"fake/{address}/0", "status": "live",
        "applied_inputs": applied, "observed": observed if observed is not None else dict(applied),
        "generation": 0, "lifecycle": {}, "deps": [], "origin": {"file": "main.py", "line": 1}, **data}}


def dumps(value: Any) -> str:
    return json.dumps(value, indent=1, sort_keys=True)
