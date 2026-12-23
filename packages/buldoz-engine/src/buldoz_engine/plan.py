"""The planner (docs/plan/step7-planner.md; specs 03, 08, 09, 12 § A4–A6, 14,
15, 16). A pure function: IR + state rows + observations + registries →
plan artifact (plan.schema.json). No cloud call, no store write (a plain
provider's own plans come through the ``provider_plans`` oracle: tf-aws step 5).

Planner errors raise ``PlanError`` with stable codes:

==========================  ===================================================
plan.invalid_ir             the IR fails shape/graph validation (01)
plan.registry               the Registry layer refused the IR (resolve.py codes)
plan.unresolvable           a value cannot be resolved (bad ref, CEL error)
plan.function               a function call failed (20 § Errors): the fn ref, the call site,
                            the address and property path, the function's message
plan.provider               a plain provider's PlanResourceChange answered an error (tf-aws step 5)
plan.protected              delete, replace or possible replace of a protected
                            resource (PL-10)
plan.retained_child        a retain_on_delete child in a collection of a parent the plan
                            deletes: the parent could never be deleted (simulation finding F6)
plan.cbd_natural_key        create_before_destroy with a literal natural key (FE-21)
plan.replace_order          create_before_destroy on a resource whose dependency is replaced
                            delete-before-replace in the same plan (simulation finding F2)
plan.known_read_changed     a value an `apply` used is changed by this plan (FE-15)
plan.move_conflict          a row at the address and a live alias source (14)
plan.move_refused           a move fails a precondition of 14 (the message names it)
plan.moved_away             the program declares a resource moved to another stack
plan.moved_elsewhere        moved_out names another stack than the one it moved to
plan.adopt_missing          adopt with if_missing=fail and nothing observed
plan.adopt_foreign          adopt of an object carrying another owner's markers
                            without takeover (or owned by this stack elsewhere)
plan.takeover_move          takeover from another stack of the same store: that
                            is a move between stacks (14), declared with an alias
plan.not_observable         adopt of a type that cannot be read (19 § Not observable
                            resources): nothing to adopt from
plan.strict_findings        --strict and the plan has strict findings (09)
==========================  ===================================================
"""

from __future__ import annotations

import base64
import copy
import datetime as _dt
import functools
import hashlib
import heapq
import json
import os
import re
from collections.abc import Iterable, Mapping
from typing import Any

from buldoz_core import Diagnostic, ValidationFailed, digest
from buldoz_core.ir import validate_ir
from buldoz_core.registry import Bundle

from . import perf
from .diff import NodeDiff, diff_node, tags_from_map, tags_to_map
from .functions import Functions, calls, provider_function_refs, semantic_hash
from .knowledge import (
    FunctionCallError,
    Knowledge,
    UnresolvableRef,
    certainty,
    contains_unknown,
    unknowns_in,
)
from .markers import DEFAULT_CODEC as _MARKER_DEFAULT
from .markers import encode as encode_marker
from .moves import child_of, move_refusal
from .observe import not_observable, observation_hash
from .provider_plan import Deferred, Request, filter_diff
from .registry_pins import registry_banner
from .remote import output_sensitive
from .resolve import resolve
from .sensitive import MISSING, expand, get_at, is_marker, registry_sensitive, set_at

__all__ = ["PlanError", "plan", "plan_hash", "ENGINE_VERSION"]

ENGINE_VERSION = "buldoz-engine 0.1.0 (python)"
_NON_TERMINAL = {"creating": "creating", "deleting": "deleting", "moving": "moving"}
_DEFAULT_CODEC = dict(_MARKER_DEFAULT)


class PlanError(ValidationFailed):
    """The planner refused to produce a plan; carries diagnostics."""

    def __init__(self, diagnostics: list[Diagnostic], artifact: dict[str, Any] | None = None):
        super().__init__(diagnostics)
        self.artifact = artifact

    @classmethod
    def one(cls, code: str, message: str, origin: Mapping[str, Any] | None = None) -> PlanError:
        return cls([Diagnostic(code, message, (), dict(origin) if origin else None)])


def plan_hash(artifact: Mapping[str, Any]) -> str:
    """08 § Artifact: the hash of the whole JCS document."""
    return digest(artifact)


# --------------------------------------------------------------------------- helpers


def _rows_by_address(rows: Iterable[Mapping[str, Any]] | Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if rows is None:
        return out
    items = rows.values() if isinstance(rows, Mapping) else rows
    for row in items:
        out[row["address"]] = {
            "data": dict(row.get("data", {})),
            "content_version": int(row.get("content_version", row.get("row_version", 0))),
        }
    return out


def _encode_marker(value: str, codec: Mapping[str, Any]) -> str:
    return encode_marker(value, codec)


def _refs_of(value: Any) -> set[str]:
    out: set[str] = set()
    if isinstance(value, Mapping):
        if value.get("$t") == "ref":
            out.add(value["address"])
        elif value.get("$t") != "lit":
            for sub in value.values():
                out |= _refs_of(sub)
    elif isinstance(value, list):
        for sub in value:
            out |= _refs_of(sub)
    return out


def _deps_of(node: Mapping[str, Any]) -> set[str]:
    lifecycle = node.get("lifecycle", {})
    deps = _refs_of(node.get("properties", {})) | _refs_of(lifecycle.get("replace_on", []))
    deps |= set(lifecycle.get("depends_on", []))
    deps.discard(node["address"])
    return deps


# Lifecycle fields a row keeps for deletion (03 `lifecycle`): once the node
# leaves the IR, the planner reads them from the row (protect → plan error,
# retain_on_delete → release) and the executor its `timeouts.delete`. The
# others only matter while the node is in the IR, where its own copy is used.
_DELETION_LIFECYCLE = ("protect", "retain_on_delete")


def _lifecycle_changes(node: Mapping[str, Any], row: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Diff entries (class ``lifecycle``) where the row's deletion-relevant
    lifecycle or ``deps`` (delete ordering after removal) differ from the
    node's: a state-only ``record`` brings the row up to date
    (docs/plan/fix-lifecycle-only.md, docs/plan/fix-engine-followups.md)."""
    stored, wanted = row.get("lifecycle") or {}, node.get("lifecycle") or {}
    out = [{"path": ["lifecycle", key], "class": "lifecycle", "before": bool(stored.get(key)),
            "after": bool(wanted.get(key))}
           for key in _DELETION_LIFECYCLE if bool(stored.get(key)) != bool(wanted.get(key))]
    old_timeout = (stored.get("timeouts") or {}).get("delete")
    new_timeout = (wanted.get("timeouts") or {}).get("delete")
    if old_timeout != new_timeout:
        entry: dict[str, Any] = {"path": ["lifecycle", "timeouts", "delete"], "class": "lifecycle"}
        if old_timeout is not None:
            entry["before"] = old_timeout
        if new_timeout is not None:
            entry["after"] = new_timeout
        out.append(entry)
    before, after = sorted(row.get("deps") or []), sorted(_deps_of(node))
    if before != after:
        out.append({"path": ["deps"], "class": "lifecycle", "before": before, "after": after})
    return out


def _topo(nodes: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Dependencies first; among the nodes ready together, the smallest
    address first; nodes on a cycle last, sorted. Kahn with a min-heap:
    O((N + E) log N)."""
    waiting: dict[str, int] = {}
    dependents: dict[str, list[str]] = {}
    for a, n in nodes.items():
        deps = {d for d in _deps_of(n) if d in nodes}
        waiting[a] = len(deps)
        for d in deps:
            dependents.setdefault(d, []).append(a)
    ready = [a for a, count in waiting.items() if not count]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        a = heapq.heappop(ready)
        order.append(a)
        for b in dependents.get(a, ()):
            waiting[b] -= 1
            if not waiting[b]:
                heapq.heappush(ready, b)
    placed = set(order)
    return order + sorted(a for a in nodes if a not in placed)


def _levels(order: list[str], nodes: Mapping[str, Mapping[str, Any]]) -> list[list[str]]:
    """``order`` (``_topo``) cut into dependency levels: a node's level is one
    above its deepest dependency's, so no two nodes of a level depend on each
    other; within a level, ``order``'s order. Nodes on a cycle (``order``'s
    tail) get a level each, in that order."""
    depth: dict[str, int] = {}
    top = -1
    for address in order:
        deps = [d for d in _deps_of(nodes[address]) if d in nodes]
        if all(d in depth for d in deps):
            depth[address] = 1 + max((depth[d] for d in deps), default=-1)
        else:  # a dependency not placed yet: on a cycle
            depth[address] = top + 1
        top = max(top, depth[address])
    levels: list[list[str]] = [[] for _ in range(top + 1)]
    for address in order:
        levels[depth[address]].append(address)
    return levels


def _sends(item: Mapping[str, Any]) -> bool:
    """A diff entry where the desired value differs from the applied one (an
    update sends it): config, reset, unverified, or drift that the program
    changed too."""
    if item["class"] in ("config", "reset", "unverified"):
        return True
    return item["class"] == "drift" and digest(item.get("before")) != digest(item.get("after"))


def _provider_diff(result: NodeDiff, answer: Any, entry: Mapping[str, Any], desired: Mapping[str, Any],
                   knowledge: Knowledge, address: str) -> NodeDiff:
    """The engine's diff of an existing plain-provider object with its
    provider's plan (tf-aws step 5): ``requires_replace`` → a replace (a
    may-replace when the value is unknown and may keep its value, or when
    the prior value could not be given to the provider); otherwise the
    paths the provider leaves as they are drop out — written as applied
    (``record``) when the program changed them, else nothing."""
    out = NodeDiff(entries=list(result.entries), changed_props=set(result.changed_props),
                   replace_reasons=list(result.replace_reasons), uncertain_replace=list(result.uncertain_replace),
                   record=list(result.record), stop_managing=list(result.stop_managing),
                   unknown_paths=list(result.unknown_paths), desired_change=result.desired_change)
    for path in answer.requires_replace:
        top = str(path[0]) if path else ""
        unk, certain = certainty(knowledge, desired.get(top)) if top in desired else (None, False)
        if unk and not certain:
            out.uncertain_replace.append({"path": list(path), "from": dict(unk["from"])})
        elif top in answer.unresolved:  # its prior value was sent null: the provider may be wrong
            out.uncertain_replace.append({"path": list(path), "from": {"address": address, "path": list(path)}})
        else:
            out.replace_reasons.append(f"the provider requires a new object for {'/'.join(map(str, path))}")
    if out.replace_reasons:
        return out
    kept, dropped = filter_diff(result.entries, answer, entry)
    if not dropped:
        return out
    paths = {tuple(e["path"]) for e in kept}
    out.entries = kept
    out.changed_props = {str(e["path"][0]) for e in kept}
    out.unknown_paths = [(p, u) for p, u in result.unknown_paths if tuple(p) in paths]
    out.desired_change = any(_sends(e) for e in kept)
    out.provider_same = [tuple(e["path"]) for e in dropped]
    out.record += [tuple(e["path"]) for e in dropped if _sends(e)]
    return out


def _iso(now: _dt.datetime) -> str:
    return now.astimezone(_dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# --------------------------------------------------------------------------- planner


def _function_errors(planner: Any) -> Any:
    """A failing function call, wherever the planner meets it, is
    ``plan.function`` (20 § Errors) with the call site as origin."""
    @functools.wraps(planner)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return planner(*args, **kwargs)
        except FunctionCallError as exc:
            origin = exc.origin if isinstance(exc.origin, Mapping) else None
            raise PlanError.one("plan.function", str(exc), origin) from None
    return wrapper


@_function_errors
def plan(
    ir: Mapping[str, Any],
    *,
    rows: Iterable[Mapping[str, Any]] | Mapping[str, Any] | None,
    registries: Mapping[str, Bundle],
    store_id: str,
    stack: str | None = None,
    observations: Mapping[str, Mapping[str, Any]] | None = None,
    foreign_rows: Mapping[str, Iterable[Mapping[str, Any]]] | None = None,
    foreign_exports: Mapping[str, int] | None = None,
    exports_current: Mapping[str, Any] | None = None,
    readers: Mapping[str, list[Mapping[str, Any]]] | None = None,
    open_entries: Iterable[Mapping[str, Any]] | None = None,
    children: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
    settings: Mapping[str, Any] | None = None,
    secrets: Mapping[str, Any] | None = None,
    strict: bool = False,
    refresh: str = "auto",
    providers: Mapping[str, str] | None = None,
    backends: Mapping[str, Mapping[str, Any]] | None = None,
    subtrees: list[str] | None = None,
    now: _dt.datetime | None = None,
    nonce: str | None = None,
    known_stacks: Iterable[str] | None = None,
    read_rows: Mapping[str, Iterable[Mapping[str, Any]]] | None = None,
    ir_validated: bool = False,
    destroy: bool = False,
    provider_plans: Any = None,
) -> dict[str, Any]:
    """``provider_plans`` (``provider_plan.ProviderPlans``): plain providers'
    own plans of the creates and updates of their types (tf-aws step 5);
    None: the registry alone. ``destroy`` (``bdz destroy``, ``--destroy``: the IR declares nothing):
    deletes read as a destroy, not as resources removed from the program
    (◆ DX audit E3). ``ir_validated``: the caller already ran ``validate_ir`` on this very
    IR (synth's ``emit`` does, 06), so the shape and graph checks are not run
    twice. ``foreign_rows``: rows of the other stacks the IR's aliases name (14)
    and reads (16). ``known_stacks``: every stack of the store (None: not
    checked) — an alias to a stack outside it is a move across stores,
    refused (14 § Preconditions). ``read_rows``: the subset of ``foreign_rows``
    the synth read (16); every one is pinned. None: all of ``foreign_rows``."""
    settings = dict(settings or {})
    stack = stack or ir["stack"]
    diags = []
    if not ir_validated:
        with perf.phase("validate_ir"):
            diags = validate_ir(ir)
    if diags:
        raise PlanError([Diagnostic("plan.invalid_ir", str(d), d.path, d.origin) for d in diags])
    resolved, rdiags = resolve(ir, registries)
    if rdiags:
        raise PlanError([Diagnostic("plan.registry", f"{d.code}: {d.message}", d.path, d.origin) for d in rdiags])

    nodes = {n["address"]: n for n in resolved["resources"]}
    entries: dict[str, dict[str, Any]] = {}
    ctx: dict[str, dict[str, Any]] = {}
    for address, node in nodes.items():
        ns = node["type"].split(":", 1)[0]
        entries[address] = registries[ns].entry(node["type"])
        config = resolved["backends"][node["backend"]].get("config", {})
        ctx[address] = {k: config.get(k, "") for k in ("partition", "account", "region")}

    state = _rows_by_address(rows)
    foreign = {s: _rows_by_address(r) for s, r in (foreign_rows or {}).items()}
    pinned = foreign if read_rows is None else {s: _rows_by_address(r) for s, r in read_rows.items()}
    observations = dict(observations or {})
    raw_key = settings.get("hmac_key", b"buldoz-plan-hmac")
    # None: no HMAC key (--no-secrets with store keys, 15 § Plan without secrets).
    hmac_key = None if raw_key is None else (settings.get("hmac_key_id", "plan"),
                                             raw_key.encode() if isinstance(raw_key, str) else raw_key)
    default_codec = {**_DEFAULT_CODEC, **settings.get("ownership_codec", {})}
    # 03 § Ownership codec: per backend instance (WhoAmI), else the default.
    instance_codecs = settings.get("ownership_codecs") or {}

    def codec_for(backend_id: str) -> dict[str, Any]:
        return {**default_codec, **instance_codecs.get(backend_id, {})}

    blocked: list[dict[str, Any]] = []
    blocked_addresses: set[str] = set()
    # ◆ (simulation finding F5) a create whose object nothing can find (no client
    # token, natural key or derived identity; its tags not written) may have
    # made one: not created again automatically, reported for a person to check
    possible_orphans = {e.get("address") for e in open_entries or []
                        if (e.get("outcome") or {}).get("possible_orphan")}

    def orphan_note(address: str) -> str:
        if address not in possible_orphans:
            return ""
        return ("; possible orphan: its create may have made an object nothing can find (no client token, "
                "natural key or derived identity, its tags not written) — recover lists the type's unowned "
                "objects created then, for a person to check; the next plan creates it")

    for address, row in state.items():
        status = row["data"].get("status")
        cause = _NON_TERMINAL.get(status) or ("replacing" if row["data"].get("replacing") else None)
        if cause:
            blocked.append({"address": address, "cause": cause,
                            "message": f"{address} is {cause}: run `bdz recover` (or apply, which recovers first)"
                                       + orphan_note(address)})
            blocked_addresses.add(address)
    for entry in open_entries or []:
        address = entry.get("address")
        if address and address not in blocked_addresses:
            item = {"address": address, "cause": "open_journal_entry",
                    "message": f"open journal entry {entry.get('run_id')}#{entry.get('seq')} on {address}"
                               + orphan_note(address)}
            if entry.get("run_id") and re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", entry["run_id"]):
                item["run"] = entry["run_id"]
            blocked.append(item)
            blocked_addresses.add(address)

    # ---- moves (14): the first alias with a non-gone row is the move source
    moves: dict[str, dict[str, Any]] = {}
    move_sources: set[str] = set()
    # ◆ (simulation finding F11) destination -> alias source (same stack) whose
    # object is observed absent: no move, a create here, the source tombstoned
    vanished: dict[str, str] = {}
    effective_rows: dict[str, dict[str, Any]] = {a: r["data"] for a, r in state.items()}
    read_foreign: dict[str, dict[str, Any]] = {}
    stacks_known = None if known_stacks is None else {*known_stacks, stack, *foreign}
    every_backend = {**dict(backends or {}), **resolved.get("backends", {})}
    claimed = {(a.get("stack") or stack, a["address"]) for n in nodes.values() for a in n.get("aliases", [])}
    for address, node in nodes.items():
        own = state.get(address)
        own_status = own["data"].get("status") if own else None
        found = None
        for alias in node.get("aliases", []):
            src_stack = alias.get("stack") or stack
            if src_stack == stack and alias["address"] == address:
                continue
            if src_stack != stack and stacks_known is not None and src_stack not in stacks_known:
                raise PlanError.one(
                    "plan.move_refused",
                    f"{address}: move from {src_stack}/{alias['address']} refused: stack {src_stack} is not in "
                    f"this store ({store_id}); across stores, release it there (retain_on_delete or "
                    "`bdz state release`) and adopt it here",
                    node.get("origin"))
            rows_of = state if src_stack == stack else foreign.get(src_stack, {})
            source = rows_of.get(alias["address"])
            if source and source["data"].get("status") != "gone":
                found = (src_stack, alias["address"], source, rows_of)
                break
        if found is None:
            if own_status == "gone" and (own["data"].get("tombstone") or {}).get("reason") == "moved":
                tomb = own["data"]["tombstone"]
                to = tomb.get("to", {})
                raise PlanError.one(
                    "plan.moved_away",
                    f"{address} was moved to stack {to.get('stack')} ({to.get('address')}, run {tomb.get('run')}, "
                    f"{str(tomb.get('at', ''))[:10]}). Remove it from this program, or replace it by moved_out",
                    node.get("origin"),
                )
            continue
        src_stack, src_address, source, rows_of = found
        if own and own_status != "gone":
            raise PlanError.one(
                "plan.move_conflict",
                f"{address} exists and its alias source {src_stack}/{src_address} is {source['data'].get('status')}: "
                "both exist, choose one (remove the alias, or the row with `bdz state forget`)",
                node.get("origin"),
            )
        src_data = source["data"]
        if src_stack == stack and ((observations or {}).get(src_address) or {}).get("absent") \
                and src_data.get("status") in ("live", "partial", "tainted") and not src_data.get("deposed") \
                and src_address not in blocked_addresses:
            # 14 § Source deleted outside: nothing to move (its marker rewrite
            # would fail NotFound at every apply)
            vanished[address] = src_address
            continue
        reason = move_refusal(source=source["data"], src_stack=src_stack, src_address=src_address, node=node,
                              entry=entries[address], backends=every_backend,
                              source_rows={a: r["data"] for a, r in rows_of.items()}, claimed=claimed, stack=stack)
        if reason:
            raise PlanError.one("plan.move_refused",
                                f"{address}: move from {src_stack}/{src_address} refused: {reason}",
                                node.get("origin"))
        moves[address] = {"stack": src_stack, "address": src_address}
        # The move protocol rewrites the markers (14 § X3): diff against
        # the row as it will be after the move, not as an update.
        effective_rows[address] = _moved_row(source["data"], entries[address], codec_for(node["backend"]),
                                             store_id, stack, address)
        if src_stack == stack:
            move_sources.add(src_address)
        else:
            read_foreign.setdefault(src_stack, {})[src_address] = source["content_version"]

    knowledge = Knowledge(
        nodes=nodes, entries=entries, ctx=ctx, rows=effective_rows, observations=observations,
        store_id=store_id, stack=stack, secrets=secrets, hmac_key=hmac_key, plain=settings.get("_plain"),
        functions=settings.get("_functions") or Functions(registries),  # _functions: the caller's (memo, counts)
    )

    order = _topo(nodes)
    decisions: dict[str, dict[str, Any]] = {}
    strict_findings: list[dict[str, Any]] = []
    # registry changed since the rows were applied (11 § Pinning, RG-08)
    warnings: list[dict[str, Any]] = registry_banner(ir.get("registries") or {}, state)

    # ---- pass 1: creates, adoptions, deleted-outside, tainted
    for address in order:
        node = nodes[address]
        if address in blocked_addresses:
            decisions[address] = {"kind": "blocked"}
            continue
        row = knowledge.row_live(address)
        obs = observations.get(address)
        if row is None:
            if node.get("adopt") and not_observable(entries[address]):
                raise PlanError.one("plan.not_observable",
                                    f"{address}: {node['type']} cannot be adopted: the type has no read, it is not "
                                    "observable (19 § Not observable resources)", node.get("origin"))
            if node.get("adopt"):
                found = obs and not obs.get("absent")
                if found:
                    decisions[address] = _adopt_decision(
                        node, obs, entries[address], codec_for(node["backend"]), store_id, stack, warnings)
                    knowledge.adopted.add(address)  # its read is authoritative (#40)
                elif node["adopt"].get("if_missing", "fail") == "create":
                    decisions[address] = {"kind": "create", "reason": "adopt target missing: create"}
                    knowledge.replaced.add(address)
                else:
                    raise PlanError.one("plan.adopt_missing", f"{address}: nothing to adopt", node.get("origin"))
            elif _unrecorded_own_object(address, obs, entries[address], codec_for(node["backend"]), store_id, stack,
                                        (state.get(address) or {}).get("data")):
                # 03 § Write protocol: a create whose outcome was lost made this
                # object (our store, stack and address markers) and no row
                # tracks it: adopt it, a create would duplicate it
                decisions[address] = {"kind": "adopt", "identifier": obs["identifier"], "unrecorded": True}
                knowledge.adopted.add(address)
            elif address in vanished:
                decisions[address] = {"kind": "create", "reason": f"alias source {vanished[address]} was deleted "
                                                                  "outside: created here, no move (14)"}
                knowledge.replaced.add(address)
                strict_findings.append({"kind": "drift", "address": vanished[address],
                                        "message": f"{vanished[address]} was deleted outside"})
            else:
                decisions[address] = {"kind": "create", "reason": "new resource"}
                knowledge.replaced.add(address)
        elif obs is not None and obs.get("absent"):
            decisions[address] = {"kind": "create", "reason": "deleted outside", "drift": True}
            knowledge.replaced.add(address)
            knowledge.recreated.add(address)
            strict_findings.append({"kind": "drift", "address": address, "message": f"{address} was deleted outside"})
        elif row.get("status") == "tainted":
            # 19 § Not observable resources: an interrupted action on a type
            # recover cannot verify leaves the row tainted with its reason; the
            # replace deletes first (the cleanup), then creates.
            reason = row.get("taint_reason") or "tainted"
            decisions[address] = {"kind": "replace", "reasons": [reason]}
            if row.get("taint_reason"):
                decisions[address]["delete_first"] = True
            knowledge.replaced.add(address)
    knowledge.invalidate()

    # ---- pass 2: diff existing objects, in dependency order — a level of the
    # dependency graph at a time: a plain provider's plans of one level go
    # out together (tf-aws step 5), before the levels that depend on them
    diffs: dict[str, NodeDiff] = {}
    lifecycle_diffs: dict[str, list[dict[str, Any]]] = {}
    drifted: set[str] = set()
    plain_nodes = {a for a, n in nodes.items() if provider_plans.serves(n)} if provider_plans is not None else set()
    deferred: list[tuple[str, str]] = []
    forced: dict[str, set[str]] = {}  # address -> properties the provider may replace it for (unknown values)
    adopt_diffs: dict[str, list[dict[str, Any]]] = {}  # address -> what an adopt's update changes (#40)

    def decide(address: str, result: NodeDiff) -> None:
        row = effective_rows[address]
        if result.replace:
            decisions[address] = {"kind": "replace", "reasons": result.replace_reasons}
            knowledge.replaced.add(address)
            knowledge.invalidate()
        elif result.entries or result.record or result.stop_managing or result.uncertain_replace \
                or row.get("status") == "partial" or lifecycle_diffs[address]:
            decisions[address] = {"kind": "existing"}
            if result.config or result.drift:
                knowledge.updated.add(address)
                knowledge.invalidate()
        else:
            decisions[address] = {"kind": "noop"}
        if result.drift:
            drifted.add(address)

    def request(address: str, desired: Mapping[str, Any], existing: bool) -> Any:
        from .provider_plan import Request

        node, row = nodes[address], effective_rows.get(address) or {}
        observed = knowledge.observed_props(address) if existing else None
        return Request(address=address, type=node["type"], backend=node["backend"], entry=entries[address],
                       existing=existing,
                       desired=_sendable(desired, entries[address], knowledge, address),
                       identifier=row.get("identifier") if existing else None,
                       applied=row.get("applied_inputs") or {} if existing else None,
                       observed=dict(observed) if observed is not None else None,
                       stored=row.get("observed") if existing else None,
                       private=row.get("private") if existing else None)

    def adopted(address: str, entries_: list[dict[str, Any]]) -> None:
        """What the adopt of ``address`` changes (#40). The apply always sends
        its update (markers at least): its provider-computed attributes may
        change, as an updated object's; its read-only ones are as read."""
        adopt_diffs[address] = entries_
        knowledge.updated.add(address)
        knowledge.invalidate()

    provider_calls = bool(provider_function_refs(resolved))  # 20: batched per dependency level
    for level in _levels(order, nodes):
        if provider_calls:
            knowledge.prefetch_calls(level)
        pending: list[Any] = []
        for address in level:
            node = nodes[address]
            if decisions.get(address, {}).get("kind") == "adopt":
                try:
                    desired = _with_markers(knowledge.desired(address), entries[address], codec_for(node["backend"]),
                                            store_id, stack, address)
                except UnresolvableRef as exc:
                    raise PlanError.one("plan.unresolvable", str(exc), node.get("origin")) from None
                found = observations[address]
                result = diff_node(address=address, desired=desired, applied={}, observed=found.get("properties") or {},
                                   entry=entries[address], lifecycle=node.get("lifecycle", {}), ctx=ctx[address],
                                   knowledge=knowledge, applied_unknown=True)
                if result.replace_reasons:
                    warnings.append({"address": address, "message": (
                        f"{address}: the adopted object differs on create-only properties "
                        f"({'; '.join(result.replace_reasons)}): the adopt's update cannot change them")})
                markers = _marker_paths(node, entries[address], codec_for(node["backend"]))
                shown = [{**e, "class": "config"} for e in result.entries if tuple(e["path"]) not in markers]
                if address in plain_nodes and result.entries:
                    # the provider plans the adopt's update from the object read (tf-aws step 5)
                    pending.append(Request(
                        address=address, type=node["type"], backend=node["backend"], entry=entries[address],
                        existing=True, desired=_sendable(desired, entries[address], knowledge, address),
                        identifier=found.get("identifier") or (node.get("adopt") or {}).get("identifier"),
                        applied={}, observed=dict(knowledge.observed_props(address) or {})))
                    adopt_diffs[address] = shown
                    continue
                adopted(address, shown)
                continue
            if address in decisions and decisions[address]["kind"] != "replace":
                if decisions[address]["kind"] == "create" and address in plain_nodes:
                    try:
                        desired = _with_markers(knowledge.desired(address), entries[address],
                                                codec_for(node["backend"]), store_id, stack, address)
                    except FunctionCallError:
                        raise
                    except UnresolvableRef as exc:
                        raise PlanError.one("plan.unresolvable", str(exc), node.get("origin")) from None
                    pending.append(request(address, desired, existing=False))
                continue
            row = effective_rows[address]
            try:
                desired = _with_markers(knowledge.desired(address), entries[address], codec_for(node["backend"]),
                                        store_id, stack, address)
            except FunctionCallError:
                raise
            except UnresolvableRef as exc:
                raise PlanError.one("plan.unresolvable", str(exc), node.get("origin")) from None
            result = diff_node(
                address=address, desired=desired, applied=row.get("applied_inputs") or {},
                observed=knowledge.observed_props(address), entry=entries[address],
                lifecycle=node.get("lifecycle", {}), ctx=ctx[address], knowledge=knowledge,
                applied_unknown=bool(row.get("applied_unknown")),
            )
            replace_on = _replace_on_changed(node, row, knowledge)
            if isinstance(replace_on, list):  # the triggers that changed, named (19 PP4-3)
                result.replace_reasons.extend(replace_on)
            elif replace_on:  # an uncertain unknown: may replace (08 § Unknowns)
                result.uncertain_replace.append({"path": ["lifecycle", "replace_on"], "from": replace_on})
            diffs[address] = result
            # a move writes the node's lifecycle and deps into the destination row (14 § X4)
            lifecycle_diffs[address] = [] if address in moves else _lifecycle_changes(node, row)
            if address in decisions:  # tainted
                continue
            if address in plain_nodes and result.entries and not result.replace and address not in moves:
                # the engine sees a change: what does the provider make of it?
                pending.append(request(address, desired, existing=True))
                continue
            decide(address, result)
        if not pending:
            continue
        answers = provider_plans.plan_many(pending, plain=knowledge.plain, rows=effective_rows)
        for req in pending:
            address, answer = req.address, answers[req.address]
            if isinstance(answer, Deferred):
                deferred.append((address, str(answer)))
                if decisions.get(address, {}).get("kind") == "adopt":  # the engine's diff alone
                    adopted(address, adopt_diffs[address])
                elif req.existing:
                    decide(address, diffs[address])
                continue
            if isinstance(answer, Exception):
                raise PlanError.one("plan.provider", f"{address}: the provider refused to plan it: "
                                    f"{getattr(answer, 'message', None) or answer}", nodes[address].get("origin"))
            if decisions.get(address, {}).get("kind") == "adopt":
                # what the provider plans as it is drops out; its planned values
                # are what dependents see of the adopted object (#40)
                kept, _ = filter_diff(adopt_diffs[address], answer, entries[address])
                if answer.requires_replace:
                    warnings.append({"address": address, "message": (
                        f"{address}: the provider requires a new object for "
                        f"{', '.join('/'.join(map(str, p)) for p in answer.requires_replace)}: the adopt's update "
                        "cannot change the adopted object there")})
                knowledge.provider_planned[address] = answer
                adopted(address, kept)
                continue
            if not req.existing:  # a create: what dependents see of the new object
                knowledge.provider_planned[address] = answer
                continue
            result = _provider_diff(diffs[address], answer, entries[address], req.desired, knowledge, address)
            diffs[address] = result
            if result.uncertain_replace:
                forced[address] = {str(u["path"][0]) for u in result.uncertain_replace if u.get("path")}
            decide(address, result)
            if decisions[address]["kind"] == "existing" and result.entries:
                knowledge.provider_planned[address] = answer
        knowledge.invalidate()
    for address in order:  # in dependency order, whatever the levels
        if address in drifted:
            strict_findings.append({"kind": "drift", "address": address, "message": f"{address} drifted"})
        if strict and adopt_diffs.get(address) and nodes[address].get("adopt"):
            # a strict adopt adopts an object that already matches (#40): the
            # ownership markers apart, its update would change it. Under
            # --strict only, so never in a written artifact (as permission_denied)
            paths = ", ".join("/".join(map(str, e["path"])) for e in adopt_diffs[address])
            strict_findings.append({"kind": "adopt_differs", "address": address,
                                    "message": f"{address}: the adopted object differs from the program ({paths})"})
    if deferred:
        warnings.append({"message": "planned without the provider's own plan (" + deferred[0][1] + "): "
                                    + ", ".join(sorted(a for a, _ in deferred)) + "; the apply plans them with "
                                    "it and stops an action it would make larger (08 § Envelope rule)"})

    # ---- known reads (FE-15)
    for read in resolved.get("known_reads", []):
        try:
            value = knowledge.attribute(read["address"], tuple(read["path"]))
        except UnresolvableRef:
            value = None
        if value is None or contains_unknown(value) or digest(value) != read["value_hash"]:
            raise PlanError.one(
                "plan.known_read_changed",
                f"apply() used {read['address']}.{'.'.join(map(str, read['path']))}, which this plan changes; "
                "split the change over two applies or use cel()",
                nodes.get(read["address"], {}).get("origin"),
            )

    # ---- build actions
    actions: list[dict[str, Any]] = []
    by_node: dict[str, dict[str, str]] = {}  # address -> role -> action id
    replace_modes: dict[str, str] = {}  # address -> cbd | dbr of the replaces planned so far (dependency order)

    def add(action: dict[str, Any], role: str) -> dict[str, Any]:
        action["id"] = f"a{len(actions) + 1}"
        action.setdefault("after_actions", [])
        actions.append(action)
        by_node.setdefault(action["address"], {})[role] = action["id"]
        return action

    for address in order:
        decision = decisions[address]
        if decision["kind"] in ("blocked", "noop") and address not in moves:
            continue
        node = nodes[address]
        entry = entries[address]
        base = {"address": address, "type": node["type"], "backend": node["backend"],
                "origin": dict(node["origin"])}
        if address in moves:
            add({**base, "kind": "move", "from": dict(moves[address]),
                 "reason": f"alias of {moves[address]['stack']}/{moves[address]['address']}"}, "move")
        if decision["kind"] in ("noop", "blocked"):
            continue
        knowledge.invalidate(address)
        after = _with_markers(knowledge.desired(address), entry, codec_for(node["backend"]), store_id, stack,
                              address)
        after = _sendable(after, entry, knowledge, address)
        lifecycle = node.get("lifecycle", {})
        if decision["kind"] == "create":
            add({**base, "kind": "create", "after": after, "reason": decision["reason"]}, "main")
        elif decision["kind"] == "adopt":
            reason = "adopt existing object"
            if decision.get("unrecorded"):
                reason = "adopt the object a create whose outcome was lost made (it carries this address's markers)"
            if decision.get("takeover"):
                reason += f" (takeover from store {decision['takeover'].get('managed_by')})"
            # what the adopt's update changes, as an update's diff (#40): before =
            # the object read, ownership markers left out (every adopt writes them)
            add({**base, "kind": "adopt", "after": after, "reason": reason,
                 "diff": copy.deepcopy(adopt_diffs.get(address, []))}, "main")
        elif decision["kind"] == "replace":
            row = effective_rows[address]
            if lifecycle.get("protect"):
                raise PlanError.one("plan.protected", f"{address} is protected and this plan replaces it "
                                    f"({'; '.join(decision['reasons'])})", node.get("origin"))
            mode = "dbr" if decision.get("delete_first") else _replace_mode(node, entry, knowledge)
            reason = "; ".join(decision["reasons"])
            first = sorted(d for d in _deps_of(node) if replace_modes.get(d) == "dbr")
            if mode == "cbd" and first:
                # ◆ (simulation finding F2) a dependency replaced delete-before-replace
                # deletes its old object after this one's (its dependents go first) and
                # makes its new object before this one's: created first, this replace
                # would wait for its own delete (a cycle, every action blocked). It is
                # delete-before-replace too, unless the program asks otherwise.
                if (node.get("lifecycle") or {}).get("create_before_destroy") is True:
                    raise PlanError.one(
                        "plan.replace_order",
                        f"{address}: create_before_destroy, but {first[0]} it depends on is replaced "
                        "delete-before-replace in this plan (its old object goes after this one's)",
                        node.get("origin"))
                mode = "dbr"
                reason += f"; delete before replace, like {first[0]}"
            replace_modes[address] = mode
            generation = int(row.get("generation", 0)) + 1
            old_pid = row.get("pid") or f"unknown:{address}"
            replace = {"mode": mode, "generation": generation, "old_pid": old_pid}
            add({**base, "kind": "replace.create", "after": after, "replace": replace, "reason": reason}, "create")
            add({**base, "kind": "replace.delete", "replace": replace, "pid": old_pid, "reason": reason}, "delete")
        else:
            result = diffs[address]
            row = effective_rows[address]
            if result.uncertain_replace and lifecycle.get("protect"):
                raise PlanError.one("plan.protected", f"{address} is protected and may be replaced "
                                    f"(depends on {result.uncertain_replace[0]['from']['address']})",
                                    node.get("origin"))
            steps = _steps(entry, result.changed_props, row)
            config_like = result.config or result.unknown_paths or result.uncertain_replace
            if config_like or (result.drift and result.config):
                kind, reason = "update", "config change" + (" (and drift)" if result.drift else "")
            elif result.drift:
                kind, reason = "revert", "drift"
            elif result.entries:
                kind, reason = "update", "change"
            elif row.get("status") == "partial":
                # the unfinished steps run, even when other paths only need a
                # record (a record would mark them applied, never run them); the
                # last step writes every input, the recorded ones included
                pending = [n for n, s in (row.get("substeps") or {}).items() if s.get("status") != "done"]
                resume = {**base, "kind": "resume", "steps": pending or steps or ["create"], "after": after,
                          "reason": "unfinished composite steps"}
                if result.record or result.stop_managing:
                    resume["diff"] = [{"path": list(p), "class": "config"} for p in result.record + result.stop_managing]
                add(resume, "main")
                continue
            else:
                kind = "record"
                reason = ("converged outside" if result.record else "stop managing removed properties"
                          if result.stop_managing else "lifecycle change")
                if result.record and set(result.record) <= set(result.provider_same):
                    reason = "the provider plans no change"
            action = {**base, "kind": kind, "after": after, "reason": reason, "diff": result.entries or [
                {"path": list(p), "class": "config"} for p in (result.record + result.stop_managing)
            ]}
            if kind == "record":  # the row's lifecycle and deps follow the node (written by every apply)
                action["diff"] = action["diff"] + lifecycle_diffs.get(address, [])
            action["envelope"] = (
                "record" if kind == "record" else "replace" if result.uncertain_replace else "update"
            )
            if steps and kind != "record":
                action["steps"] = steps
            add(action, "main")

    # ---- removed resources, deposed objects, moved_out
    moved_out = {m["address"]: m["to_stack"] for m in resolved.get("moved_out", [])}
    for address, to_stack in sorted(moved_out.items()):
        data = (state.get(address) or {}).get("data")
        tomb = (data or {}).get("tombstone") or {}
        if data is None:
            warnings.append({"message": f"moved_out {address}: no row in this stack, nothing to wait for"})
        elif data.get("status") == "gone" and tomb.get("reason") == "moved":
            to = tomb.get("to") or {}
            if to.get("stack") != to_stack:
                raise PlanError.one(
                    "plan.moved_elsewhere",
                    f"moved_out {address} names stack {to_stack}, but it was moved to stack {to.get('stack')} "
                    f"({to.get('address')}, run {tomb.get('run')})")
            warnings.append({"message": f"move complete: {address} is now {to_stack}/{to.get('address')}; its "
                                        "moved_out can be removed"})
        elif data.get("status") == "gone":
            warnings.append({"message": f"moved_out {address}: the row is gone ({tomb.get('reason')}), "
                                        "nothing to wait for"})
    for address in sorted(state):
        if address in nodes or address in move_sources or address in blocked_addresses:
            continue
        data = state[address]["data"]
        if data.get("status") not in ("live", "partial", "tainted"):
            continue
        base = {"address": address, "type": data.get("type", "unknown:Unknown"),
                "backend": _backend_id(data), "origin": dict(data.get("origin") or {"file": "<state>", "line": 1})}
        if address in moved_out:
            add({**base, "kind": "await_move", "to_stack": moved_out[address],
                 "reason": f"moving to stack {moved_out[address]}"}, "main")
            continue
        heir = next((dest for dest, src in vanished.items() if src == address), None)
        if heir is not None:
            # 14 § Source deleted outside: its row becomes a tombstone. A release
            # (never a delete, whatever its lifecycle): the object observed
            # absent answers NotFound, tombstone `vanished` (08 ◆ F12); one the
            # observation missed keeps existing, without our markers.
            add({**base, "kind": "release", "reason": f"deleted outside, alias of {heir}: no move, {heir} is "
                                                      "created instead"}, "main")
            continue
        life = data.get("lifecycle") or {}
        why = "destroy" if destroy else "removed from the program"
        if life.get("protect"):
            raise PlanError.one("plan.protected", f"{address} is protected and "
                                + ("cannot be destroyed (remove `protect` first)" if destroy
                                   else "was removed from the program"), data.get("origin"))
        if life.get("retain_on_delete"):
            add({**base, "kind": "release", "reason": f"{why}, retain_on_delete"}, "main")
        else:
            add({**base, "kind": "delete", "pid": data["pid"], "reason": why}
                if data.get("pid") else {**base, "kind": "delete", "reason": why}, "main")
    _refuse_retained_children(actions, state, registries, observations or {})
    # ---- exclusive collections (02, 09): undeclared children of owned parents are drift
    for parent, collections in sorted((children or {}).items()):
        if parent not in nodes or decisions.get(parent, {}).get("kind") not in ("noop", "existing"):
            continue
        for name, found in sorted(collections.items()):
            if found.get("mode") != "exclusive" or not found.get("complete"):
                continue
            child_type = found["child_type"]
            child_entry = registries[child_type.split(":", 1)[0]].entry(child_type)
            for item in _extra_children(found, child_entry, state, nodes, knowledge):
                # Drift children have no address: a stable synthetic one under
                # the parent, covered by the parent's subtree lease (05).
                synthetic = f"{parent}/{name}:{hashlib.sha256(item['pid'].encode()).hexdigest()[:12]}"
                add({"address": synthetic, "type": child_type, "backend": nodes[parent]["backend"],
                     "origin": dict(nodes[parent]["origin"]), "kind": "delete", "pid": item["pid"],
                     "reason": f"drift: not declared in exclusive collection {name} of {parent}"}, "main")
                strict_findings.append({"kind": "drift", "address": synthetic,
                                        "message": f"{found['child_type']} {item['pid']} is not declared in "
                                                   f"exclusive collection {name} of {parent}"})
    for address in sorted(state):
        data = state[address]["data"]
        for i, old in enumerate(data.get("deposed") or []):
            add({"address": address, "type": data.get("type", "unknown:Unknown"), "backend": _backend_id(data),
                 "origin": dict(data.get("origin") or {"file": "<state>", "line": 1}),
                 "kind": "delete", "pid": old["pid"], "reason": "deposed"}, f"deposed{i}")

    _wire_dag(actions, by_node, nodes, state, effective_rows, decisions)
    _mark_not_observable(actions, entries, registries)

    # ---- --target (13): actions only under the target subtrees
    targets = list(subtrees or [""])
    read_scope: set[str] | None = None
    skipped: list[dict[str, Any]] = []
    if targets != [""]:
        actions, skipped, target_blocked = _restrict_to_targets(actions, targets, stack)
        kept_ids = {a["id"] for a in actions}
        for roles in by_node.values():
            for role in [r for r, i in roles.items() if i not in kept_ids]:
                del roles[role]
        blocked[:] = [b for b in blocked if any(_covers(t, b["address"]) for t in targets)]
        blocked.extend(target_blocked)
        read_scope = _target_scope(targets, nodes, state)
        if resolved.get("outputs") or exports_current:
            warnings.append({"message": "--target: exports are left untouched (they need a whole-stack apply)"})

    # ---- unknowns
    unknowns = _unknowns(actions, diffs, knowledge, by_node, nodes, entries, forced)

    # ---- exports and readers (16)
    def export_sensitive(name: str, value: Any) -> bool:  # 15 § Sensitivity (step 14b)
        try:
            resolved_value = knowledge.resolve_value(value, f"outputs.{name}", ("outputs", name))
        except Exception:  # noqa: BLE001 - unresolvable now (unknowns): judged on the definition alone
            resolved_value = None
        return output_sensitive(value, nodes, entries, resolved_value)

    exports = _export_changes(resolved.get("outputs", {}), exports_current or {}, readers or {},
                              export_sensitive)
    shown = settings.get("_export_values")
    if isinstance(shown, dict):  # ◆ DX audit E4: the values the CLI shows (never in the artifact)
        for change in exports:
            if "after" in change and not change["sensitive"]:
                try:
                    value = knowledge.resolve_value(change["after"], f"outputs.{change['name']}",
                                                    ("outputs", change["name"]))
                except Exception:  # noqa: BLE001 - known only after apply
                    continue
                if not _has_marker(value):
                    shown[change["name"]] = value
    for change in exports:
        if change["readers"] and change["change"] in ("removed", "changed"):
            strict_findings.append({"kind": "reader_break", "export": change["name"], "readers": change["readers"],
                                    "message": f"export {change['name']} is read by other stacks"})
    read_addresses = _readers_by_address(readers or {})
    for action in actions:
        # 16 § Readers: a same-stack move changes the address other stacks read;
        # the source side of a move between stacks warns on its await_move.
        read_at = (action["from"]["address"] if action["kind"] == "move" and action["from"]["stack"] == stack
                   else action["address"])
        if action["kind"] in ("delete", "replace.delete", "move", "await_move") and read_at in read_addresses:
            strict_findings.append({"kind": "reader_break", "action": action["id"], "address": action["address"],
                                    "readers": read_addresses[read_at],
                                    "message": f"{read_at} is read by other stacks"})
    for item in blocked:
        strict_findings.append({"kind": "blocked", "address": item["address"], "message": item["message"]})

    counts: dict[str, int] = {}
    for action in actions:
        counts[action["kind"]] = counts.get(action["kind"], 0) + 1

    preconditions = _preconditions(state, nodes, pinned, read_foreign, resolved, foreign_exports or {},
                                   observations, actions, knowledge, read_scope)
    registry = _embed_registry(actions, state, registries)
    used_backends = {a["backend"] for a in actions} | {_backend_id(r["data"]) for r in state.values()
                                                        if r["data"].get("backend")}
    all_backends = {**dict(backends or {}), **resolved.get("backends", {})}
    now = now or _dt.datetime.now(_dt.UTC)
    artifact = {
        "plan_version": 1,
        "nonce": nonce or base64.b32encode(os.urandom(16)).decode().rstrip("=").lower(),
        "store_id": store_id,
        "stack": stack,
        "subtrees": subtrees or [""],
        "inputs": {
            "ir_hash": semantic_hash(ir),
            "lock_hash": ir["lock_hash"],
            "registries": dict(ir["registries"]),
            "providers": dict(providers or {}),
            "engine": ENGINE_VERSION,
            "strict": strict,
            "refresh": refresh,
            "no_secrets": secrets is None,
        },
        "created_at": _iso(now),
        "preconditions": preconditions,
        "registry": registry,
        "backends": {b: copy.deepcopy(dict(all_backends[b])) for b in sorted(used_backends) if b in all_backends},
        "nodes": _apply_nodes(actions, nodes, knowledge, decisions),
        "actions": actions,
        "unknowns": unknowns,
        "exports": exports,
        **({"stack_reads": _stack_read_targets(resolved)} if resolved.get("stack_reads") else {}),
        "summary": {
            "counts": counts,
            "strict_findings": strict_findings,
            "warnings": warnings,
            "nonsensitive": [
                {**n, "origin": dict(nodes[n["address"]]["origin"])} for n in knowledge.nonsensitive
            ],
            "blocked": blocked,
            **({"skipped": skipped} if skipped else {}),
        },
    }
    if knowledge.functions.deferred:  # 20 § Unknowns: the calls left for apply, their entries embedded
        _embed_functions(artifact, knowledge.functions)
    if strict and strict_findings:
        raise PlanError(
            [Diagnostic("plan.strict_findings", f"{f['kind']}: {f['message']}") for f in strict_findings], artifact
        )
    return artifact


# --------------------------------------------------------------------------- pieces


def _backend_id(data: Mapping[str, Any]) -> str:
    backend = data.get("backend", "unknown.backend")
    return backend if isinstance(backend, str) else backend.get("id", "unknown.backend")


def _refuse_retained_children(actions: list[dict[str, Any]], state: Mapping[str, Any],
                              registries: Mapping[str, Bundle], observations: Mapping[str, Any]) -> None:
    """◆ (simulation finding F6) A parent removed from the program (or
    replaced: its old object) is deleted, and a child of one of its
    collections (02), removed with it, is released (``retain_on_delete``):
    the child object stays under the parent, whose delete then meets
    ``DependencyViolation`` at every apply — or, a parent whose delete takes
    its children along, the child is not retained after all. Either mode
    (``exclusive``, ``additive``: an additive parent's delete is blocked by
    its children the same way, seed 3428). Refused: keep the parent, or drop
    ``retain_on_delete`` from the child (08 § Planner rules). A released
    child observed absent (deleted outside) holds nothing."""
    released = {a["address"] for a in actions if a["kind"] == "release"
                and not (observations.get(a["address"]) or {}).get("absent")}
    for action in actions:
        if action["kind"] not in ("delete", "replace.delete") or action["address"] not in state \
                or action.get("reason") == "deposed":
            continue
        parent = state[action["address"]]["data"]
        try:
            entry = registries[parent["type"].split(":", 1)[0]].entry(parent["type"])
        except (KeyError, LookupError):
            continue
        for name, collection in sorted((entry.get("collections") or {}).items()):
            prop = (collection.get("parent_property") or [None])[0]
            kept = sorted(a for a in released if state[a]["data"].get("type") == collection.get("child")
                          and child_of(state[a]["data"], prop, parent))
            if kept:
                raise PlanError.one(
                    "plan.retained_child",
                    f"{kept[0]} is removed with retain_on_delete, but it is a child in the collection {name} of "
                    f"{action['address']}, which this plan deletes: the parent cannot be deleted while the child "
                    f"exists. Keep {action['address']}, or drop retain_on_delete from "
                    f"{', '.join(kept)} (apply it once with retain_on_delete=False, then remove it)",
                    state[kept[0]]["data"].get("origin"))


def _markers_of(obs: Mapping[str, Any], entry: Mapping[str, Any], codec: Mapping[str, Any]) -> dict[str, str] | None:
    """The ownership markers an observed object carries (encoded values), or
    None when it carries none (03 § Ownership markers)."""
    own = entry.get("ownership") or {}
    tag_prop = (own.get("tag_property") or [None])[0]
    if not tag_prop:
        return None
    tags = dict(obs.get("tags") or {})
    if not tags:
        raw = (obs.get("properties") or {}).get(tag_prop)
        mapped = tags_to_map(raw, own.get("tag_format")) if raw else None
        tags = dict(mapped) if isinstance(mapped, Mapping) else {}
    keys = codec["keys"]
    found = {role: tags[key] for role, key in keys.items() if key in tags}
    return found or None


def _unrecorded_own_object(address: str, obs: Mapping[str, Any] | None, entry: Mapping[str, Any],
                           codec: Mapping[str, Any], store_id: str, stack: str,
                           row: Mapping[str, Any] | None) -> bool:
    """An object observed at ``address``, which has no live row, carrying this
    store's, stack's and address's markers: made by a create whose outcome was
    lost (03 § Write protocol). Not an object a tombstoned or deposed entry of
    the row names (a list lagging behind a delete still shows it)."""
    if not obs or obs.get("absent") or not obs.get("pid") or not isinstance(obs.get("identifier"), Mapping):
        return False
    known = {(row or {}).get("pid")} | {d.get("pid") for d in (row or {}).get("deposed") or []}
    if obs["pid"] in known:
        return False
    ours = {"managed_by": _encode_marker(store_id, codec), "stack": _encode_marker(stack, codec),
            "address": _encode_marker(address, codec)}
    return _markers_of(obs, entry, codec) == ours


def _adopt_decision(node: Mapping[str, Any], obs: Mapping[str, Any], entry: Mapping[str, Any],
                    codec: Mapping[str, Any], store_id: str, stack: str,
                    warnings: list[dict[str, Any]]) -> dict[str, Any]:
    """01 § Adopt: an unowned object (or one already carrying this address's
    markers) is adopted; another store's markers need ``takeover`` (journaled
    with the previous owner); another stack of this store is a move (14)."""
    address = node["address"]
    adopt = node["adopt"]
    owner = _markers_of(obs, entry, codec)
    ours = {"managed_by": _encode_marker(store_id, codec), "stack": _encode_marker(stack, codec),
            "address": _encode_marker(address, codec)}
    if owner is None or owner == ours:
        return {"kind": "adopt"}
    if owner.get("managed_by") == ours["managed_by"]:
        if owner.get("stack") == ours["stack"]:
            raise PlanError.one(
                "plan.adopt_foreign",
                f"{address}: the object is already owned by this stack at {owner.get('address')}: "
                "use aliases (14) instead of adopt", node.get("origin"))
        if not adopt.get("takeover"):
            raise PlanError.one(
                "plan.adopt_foreign",
                f"{address}: the object is owned by stack {owner.get('stack')} of this store; move it with an "
                "alias from that stack (14), or adopt with takeover", node.get("origin"))
        raise PlanError.one(
            "plan.takeover_move",
            f"{address}: the object belongs to stack {owner.get('stack')} of this store (address "
            f"{owner.get('address')}): declare a move with an alias to that stack (14) instead of adopt",
            node.get("origin"))
    if not adopt.get("takeover"):
        raise PlanError.one(
            "plan.adopt_foreign",
            f"{address}: the object carries another store's ownership markers (managed-by "
            f"{owner.get('managed_by')}); adopt it with takeover=True to take it over", node.get("origin"))
    warnings.append({"kind": "takeover", "address": address,
                     "message": f"{address} is taken over from store {owner.get('managed_by')} "
                                f"(stack {owner.get('stack')}, address {owner.get('address')})"})
    return {"kind": "adopt", "takeover": owner}


def _extra_children(found: Mapping[str, Any], child_entry: Mapping[str, Any], state: Mapping[str, Any],
                    nodes: Mapping[str, Any], knowledge: Knowledge) -> list[dict[str, Any]]:
    """Observed children of an exclusive collection that no state row tracks
    and no undeclared-yet node of the program describes (same natural key):
    those are drift (09)."""
    child_type = found["child_type"]
    tracked = set()
    for data in (r["data"] for r in state.values()):
        if data.get("type") == child_type and data.get("pid") and data.get("status") != "gone":
            tracked.add(data["pid"])
        for old in data.get("deposed") or []:
            tracked.add(old.get("pid"))
    natural = [p if isinstance(p, str) else p[0]
               for p in (child_entry.get("identity") or {}).get("natural_key") or []]
    desired_keys = []
    for address, node in nodes.items():
        if node["type"] != child_type or (state.get(address) or {}).get("data", {}).get("pid"):
            continue
        try:
            desired = knowledge.desired(address)
        except UnresolvableRef:
            continue
        if natural and not any(contains_unknown(desired.get(p)) for p in natural):
            desired_keys.append({p: desired.get(p) for p in natural})
    out = []
    for item in found.get("items", []):
        if item["pid"] in tracked:
            continue
        props = item.get("properties") or {}
        if natural and {p: props.get(p) for p in natural} in desired_keys:
            continue  # the program is about to declare it: the create will meet it (AlreadyExists)
        out.append(item)
    return out


def _marker_paths(node: Mapping[str, Any], entry: Mapping[str, Any], codec: Mapping[str, Any]) -> set[tuple[Any, ...]]:
    """Diff paths of what ``_with_markers`` adds: the ownership marker tags,
    and the ``address_field`` when the program leaves it out (#40: an
    adopt's diff leaves them out, every adopt writes them)."""
    own = entry.get("ownership") or {}
    tag_prop = (own.get("tag_property") or [None])[0]
    if not tag_prop or own.get("strategy") not in ("tags", "natural_key"):
        return set()
    out: set[tuple[Any, ...]] = {(tag_prop, key) for key in codec["keys"].values()}
    field_path = own.get("address_field")
    if field_path and field_path[0] not in (node.get("properties") or {}):
        out.add((field_path[0],))
    return out


def _with_markers(desired: Mapping[str, Any], entry: Mapping[str, Any], codec: Mapping[str, Any],
                  store_id: str, stack: str, address: str) -> dict[str, Any]:
    """Ownership markers in the desired tags (03 § Ownership markers)."""
    own = entry.get("ownership") or {}
    tag_prop = (own.get("tag_property") or [None])[0]
    if not tag_prop or own.get("strategy") not in ("tags", "natural_key"):
        return dict(desired)
    fmt = own.get("tag_format")
    tags = tags_to_map(desired.get(tag_prop) or ([] if fmt == "list_kv" else {}), fmt) or {}
    if not isinstance(tags, Mapping) or tags.get("$t") is not None:
        return dict(desired)
    keys = codec["keys"]
    tags = dict(tags)
    tags[keys["managed_by"]] = _encode_marker(store_id, codec)
    tags[keys["stack"]] = _encode_marker(stack, codec)
    tags[keys["address"]] = _encode_marker(address, codec)
    out = dict(desired)
    out[tag_prop] = tags_from_map(tags, fmt)
    # 03 § Ownership codec, address_field (proposal, step 13): when the codec
    # digests the address, the full address is also written in the declared
    # free-text field (unless the program sets it), so `rebuild` without the
    # IR can restore it. Readability only, never ownership.
    field_path = own.get("address_field")
    if field_path and tags[keys["address"]] != address and out.get(field_path[0]) is None:
        out[field_path[0]] = address
    return out


def _moved_row(data: Mapping[str, Any], entry: Mapping[str, Any], codec: Mapping[str, Any],
               store_id: str, stack: str, address: str) -> dict[str, Any]:
    """Row data of a move source with its ownership markers (applied and
    observed) set to the destination's."""
    own = entry.get("ownership") or {}
    tag_prop = (own.get("tag_property") or [None])[0]
    out = dict(data)
    if not tag_prop or own.get("strategy") not in ("tags", "natural_key"):
        return out
    for field in ("applied_inputs", "observed"):
        props = out.get(field) or {}
        tags = tags_to_map(props.get(tag_prop), own.get("tag_format")) if props.get(tag_prop) else None
        if isinstance(tags, Mapping) and codec["keys"]["address"] in tags:
            out[field] = _with_markers(props, entry, codec, store_id, stack, address)
    return out


def _sendable(after: Mapping[str, Any], entry: Mapping[str, Any], knowledge: Knowledge,
              address: str) -> dict[str, Any]:
    """Plan values only (08, 15): literal values of sensitive or write-only
    properties become HMACs, so no plaintext secret reaches the artifact."""
    sensitive = {k[1:] for k, m in entry.get("properties", {}).items() if m.get("sensitive")}
    sensitive |= {p[0] for p in entry.get("write_only") or []}
    out = {}
    for key, value in after.items():
        if isinstance(value, Mapping) and value.get("$t") == "enc":
            value = {"$t": "hmac", "k": value["hk"], "v": value["h"]}
        if key in sensitive and not contains_unknown(value) and not (
            isinstance(value, Mapping) and value.get("$t") in ("hmac", "enc")
        ):
            if knowledge.hmac_key is None:  # 15 § Plan without secrets
                value = {"$t": "unknown", "from": {"address": address, "path": [key]}, "literal": True}
            else:
                value = knowledge._hash_plain(value)
        out[key] = value
    # ◆ DX audit E1: a registry-sensitive path below the top level, at its path
    nested = [p for p in registry_sensitive(entry) if len(p) > 1 and p[0] not in sensitive]
    for path in sorted({p for pattern in nested for p in expand(pattern, out)}, key=len):
        value = get_at(out, path)
        if value is MISSING or value is None or contains_unknown(value) or is_marker(value):
            continue
        if path[0] in after and out[path[0]] is after[path[0]]:
            out[path[0]] = copy.deepcopy(out[path[0]])
        if knowledge.hmac_key is None:  # 15 § Plan without secrets
            set_at(out, path, {"$t": "unknown", "from": {"address": address, "path": list(path)}, "literal": True})
        else:
            set_at(out, path, knowledge._hash_plain(value))
    return out


def _replace_on_changed(node: Mapping[str, Any], row: Mapping[str, Any], knowledge: Knowledge) -> Any:
    """The replace reasons of the ``replace_on`` entries that changed (a list,
    empty when none did), or an unknown's source when one may change
    (``certain: false``): the envelope is raised to replace.

    The row keeps one digest per entry (03 ``replace_on_hashes``), so each
    reason names its trigger — ``trigger 2 (db.endpoint) changed`` (19
    PP4 open question 3, decided 12-23). A row written before keeps one
    ``replace_on_hash`` over the whole list: it compares as a whole, and a
    change is ``some trigger changed`` — once: the apply writes the row per
    entry."""
    values = node.get("lifecycle", {}).get("replace_on")
    if not values:
        return []
    resolved = [knowledge.resolve_value(v, node["address"], ("lifecycle", "replace_on", i))
                for i, v in enumerate(values)]
    unk, certain = certainty(knowledge, resolved)  # under a function call: may keep its value (20)
    if unk and not certain:
        return dict(unk["from"])
    hashes = row.get("replace_on_hashes")
    if isinstance(hashes, list):
        reasons = []
        for i, value in enumerate(resolved):
            if i >= len(hashes):
                reasons.append(f"trigger {i + 1} ({trigger_label(values[i])}) added")
            elif certainty(knowledge, value)[1] or hashes[i] != digest(value):
                reasons.append(f"trigger {i + 1} ({trigger_label(values[i])}) changed")
        reasons += [f"trigger {i + 1} removed" for i in range(len(resolved), len(hashes))]
        return reasons
    previous = row.get("replace_on_hash")
    if previous is None and not unk:
        return []  # never applied with replace_on: nothing to compare
    if unk or previous != digest(resolved):
        return ["some trigger changed (the row keeps one hash for all of them; written per trigger from this "
                "apply)"]
    return []


def trigger_label(value: Any) -> str:
    """A ``replace_on`` entry as a replace reason names it (19 PP4-3): a ref
    by its address and path, a secret by its ref, a sensitive value as such,
    a literal by its (short) JSON, an expression by its kind."""
    if isinstance(value, Mapping):
        tag = value.get("$t")
        if tag == "ref":
            return ".".join([str(value.get("address", "")), *(str(p) for p in value.get("path") or [])])
        if tag == "secret":
            return f"secret {value.get('ref', '')}"
        if tag in ("hmac", "enc") or value.get("sensitive"):
            return "sensitive"
        if tag == "lit":
            return trigger_label(value.get("v"))
        if tag:
            return {"interp": "a string expression", "cel": "a cel expression", "fn": f"{value.get('fn', 'fn')}()"
                    }.get(tag, tag)
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return text if len(text) <= 40 else text[:39] + "…"


def _mark_not_observable(actions: list[dict[str, Any]], entries: Mapping[str, Mapping[str, Any]],
                         registries: Mapping[str, Bundle]) -> None:
    """19 § Not observable resources: the plan marks the actions of a type
    that cannot be read, so a reviewer knows the engine trusts the row."""
    seen: dict[str, bool] = {}
    for action in actions:
        type_name = action["type"]
        if type_name not in seen:
            entry = entries.get(action["address"])
            if entry is None or entry.get("type") != type_name:
                try:
                    entry = registries[type_name.split(":", 1)[0]].entry(type_name)
                except Exception:  # noqa: BLE001 - an unknown type: refused elsewhere
                    entry = {}
            seen[type_name] = not_observable(entry)
        if seen[type_name]:
            action["not_observable"] = True


def _replace_mode(node: Mapping[str, Any], entry: Mapping[str, Any], knowledge: Knowledge) -> str:
    """12 § A6 default; FE-21: CBD with a literal natural key is an error."""
    natural = [p[0] for p in (entry.get("identity") or {}).get("natural_key") or []]
    props = node.get("properties", {})
    literal_key = bool(natural) and all(
        p in props and not (isinstance(props[p], Mapping) and props[p].get("$t") == "autoname") for p in natural
    )
    explicit = node.get("lifecycle", {}).get("create_before_destroy")
    if explicit is True and literal_key:
        raise PlanError.one(
            "plan.cbd_natural_key",
            f"{node['address']}: create_before_destroy with a literal natural key ({', '.join(natural)}): "
            "two objects cannot share the name; use an autoname or delete_before_replace",
            node.get("origin"),
        )
    if explicit is not None:
        return "cbd" if explicit else "dbr"
    if entry.get("cbd_default") is not None:
        return "cbd" if entry["cbd_default"] and not literal_key else "dbr"
    return "dbr" if literal_key else "cbd"


def _steps(entry: Mapping[str, Any], changed: set[str], row: Mapping[str, Any]) -> list[str]:
    composite = entry.get("composite")
    if not composite:
        return []
    steps = []
    for step in composite.get("steps", []):
        if step.get("op") == "create":
            continue
        covers = {c[0] if isinstance(c, list) else str(c).strip("/").split("/")[0] for c in step.get("covers", [])}
        pending = (row.get("substeps") or {}).get(step["name"], {}).get("status") not in (None, "done")
        if covers & changed or pending:
            steps.append(step["name"])
    return steps


def _covers(subtree: str, address: str) -> bool:
    """Segment-wise prefix (04): ``""`` covers all, ``net`` covers ``net/vpc``."""
    return subtree == "" or address == subtree or address.startswith(subtree + "/")


def _restrict_to_targets(actions: list[dict[str, Any]], targets: list[str], stack: str
                         ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """``--target`` (13): keep the actions under the targets (a same-stack move
    needs both ends under them: the source row is written too). An action
    outside that a kept action needs first is ``skipped: outside target``;
    the kept actions depending on it, directly or through another blocked
    one, are blocked (dropped from the plan, listed in ``summary.blocked``)."""
    def inside(action: Mapping[str, Any]) -> bool:
        addresses = [action["address"]]
        src = action.get("from")
        if action["kind"] == "move" and isinstance(src, Mapping) and src.get("stack") in (None, stack):
            addresses.append(src.get("address", action["address"]))
        return all(any(_covers(t, a) for t in targets) for a in addresses)

    by_id = {a["id"]: a for a in actions}
    outside = {a["id"] for a in actions if not inside(a)}
    blocked_by: dict[str, str] = {}  # kept action id -> the outside action id it waits for
    changed = True
    while changed:
        changed = False
        for action in actions:
            aid = action["id"]
            if aid in outside or aid in blocked_by:
                continue
            for dep in action.get("after_actions") or []:
                cause = dep if dep in outside else blocked_by.get(dep)
                if cause is not None:
                    blocked_by[aid] = cause
                    changed = True
                    break
    needed = sorted(set(blocked_by.values()))
    skipped = [{"action": i, "address": by_id[i]["address"], "kind": by_id[i]["kind"],
                "reason": "outside target"} for i in needed]
    blocked = [{"address": by_id[aid]["address"], "cause": "outside_target",
                "message": f"{by_id[aid]['kind']} of {by_id[aid]['address']} waits for {by_id[cause]['kind']} of "
                           f"{by_id[cause]['address']}, skipped: outside target"}
               for aid, cause in sorted(blocked_by.items())]
    kept = [a for a in actions if a["id"] not in outside and a["id"] not in blocked_by]
    return kept, skipped, blocked


def _target_scope(targets: list[str], nodes: Mapping[str, Mapping[str, Any]],
                  state: Mapping[str, Mapping[str, Any]]) -> set[str]:
    """The rows a targeted plan reads: addresses under the targets and the
    transitive dependencies of the targeted nodes and rows (08 step 7)."""
    scope = {a for a in set(nodes) | set(state) if any(_covers(t, a) for t in targets)}
    todo = list(scope)
    while todo:
        address = todo.pop()
        deps = _deps_of(nodes[address]) if address in nodes else set(
            (state.get(address, {}).get("data") or {}).get("deps") or [])
        for dep in deps - scope:
            scope.add(dep)
            todo.append(dep)
    return scope


def _wire_dag(actions, by_node, nodes, state, effective_rows, decisions) -> None:
    ids = {a["id"]: a for a in actions}

    def after(action_id: str, dep_id: str | None) -> None:
        if dep_id and dep_id != action_id and dep_id not in ids[action_id]["after_actions"]:
            ids[action_id]["after_actions"].append(dep_id)

    def ready_id(address: str) -> str | None:
        """The action after which ``address``'s object is ready for dependents."""
        roles = by_node.get(address, {})
        return roles.get("main") or roles.get("create") or roles.get("move")

    def old_objects(address: str) -> list[str]:
        """The actions deleting ``address``'s old objects (a replace's delete,
        deposed ones): each may still reference what it referenced."""
        return [action_id for role, action_id in by_node.get(address, {}).items()
                if role == "delete" or role.startswith("deposed")]

    dependents: dict[str, set[str]] = {}
    for address, node in nodes.items():
        for dep in _deps_of(node):
            dependents.setdefault(dep, set()).add(address)

    for address, node in nodes.items():
        roles = by_node.get(address, {})
        first = roles.get("move")
        for role in ("main", "create"):
            if role in roles and first:
                after(roles[role], first)
        for dep in _deps_of(node):
            dep_ready = ready_id(dep)
            for role in ("main", "create", "move"):
                if role in roles:
                    after(roles[role], dep_ready)
        if "create" in roles and "delete" in roles:
            replace_mode = ids[roles["create"]]["replace"]["mode"]
            if replace_mode == "cbd":
                after(roles["delete"], roles["create"])
                for dependent in dependents.get(address, ()):
                    after(roles["delete"], ready_id(dependent))
                    # ◆ (simulation finding F16) a dependent replaced too keeps its
                    # old object, which references this old one, until its own delete
                    for old in old_objects(dependent):
                        after(roles["delete"], old)
            else:
                after(roles["create"], roles["delete"])
                for dependent in dependents.get(address, ()):
                    after(roles["delete"], by_node.get(dependent, {}).get("delete"))
    # deletes of removed rows after the actions of what depended on them
    row_dependents: dict[str, list[str]] = {}  # dep -> rows naming it, in state order (one pass, not N x M)
    for other, data in state.items():
        for dep in dict.fromkeys(data["data"].get("deps") or []):
            row_dependents.setdefault(dep, []).append(other)
    for address, roles in by_node.items():
        if address in nodes:
            continue
        main = roles.get("main")
        if not main or ids[main]["kind"] not in ("delete", "release"):
            continue
        for other in row_dependents.get(address, ()):
            after(main, by_node.get(other, {}).get("main") or by_node.get(other, {}).get("delete"))
    for address, roles in by_node.items():
        previous = roles.get("delete")
        for role, action_id in roles.items():
            if role.startswith("deposed"):
                after(action_id, roles.get("create") or roles.get("main"))
                # ◆ (simulation finding F17) one at a time with the replace's delete
                # and each other: each rewrites the row (`deposed`), and two writes
                # of one row in parallel conflict (StoreConflict aborts the run)
                after(action_id, previous)
                previous = action_id
                # an old object may still be referenced until its dependents are
                # updated to the new one (a CBD replace whose dependent failed in an
                # earlier run): deleted after them, as R5 is (03 § Replace)
                for dependent in dependents.get(address, ()):
                    after(action_id, ready_id(dependent))
                    for old in old_objects(dependent):
                        after(action_id, old)
                for other in row_dependents.get(address, ()):
                    if other not in nodes:
                        after(action_id, by_node.get(other, {}).get("main"))


def _unknowns(actions, diffs, knowledge, by_node, nodes, entries, forced=None) -> list[dict[str, Any]]:
    """``forced``: address -> properties a plain provider replaces the object
    for (tf-aws step 5), beside the registry's create-only ones."""
    flows: dict[tuple[str, str], dict[str, Any]] = {}
    for action in actions:
        after = action.get("after")
        if not after:
            continue
        entry = entries.get(action["address"], {})
        create_only = {p[0] for p in entry.get("create_only") or []} | (forced or {}).get(action["address"], set())
        for prop, value in after.items():
            for unk, in_call in unknowns_in(value):
                src = unk["from"]
                key = (src["address"], repr(src["path"]))
                item = flows.setdefault(key, {"value": {"address": src["address"], "path": list(src["path"])},
                                              "flows_into": []})
                effect = "replace" if prop in create_only and action["kind"] not in ("create", "replace.create") else "update"
                item["flows_into"].append({
                    "action": action["id"], "path": [prop], "effect": effect,
                    # 20 § Unknowns: a function result over it need not differ
                    "certain": not in_call and knowledge.certain(src["address"], tuple(src["path"])),
                })
    return [flows[k] for k in sorted(flows)]


def _export_changes(outputs: Mapping[str, Any], current: Mapping[str, Any],
                    readers: Mapping[str, list[Mapping[str, Any]]],
                    sensitive_of: Any = None) -> list[dict[str, Any]]:
    out = []
    by_export: dict[str, list[dict[str, Any]]] = {}
    for consumer, entries in readers.items():
        for entry in entries:
            target = entry.get("target", "")
            if target.startswith("export:"):
                item = {"stack": consumer}
                if entry.get("run"):
                    item["run"] = entry["run"]
                by_export.setdefault(target[len("export:"):], []).append(item)
    for name in sorted(set(outputs) | set(current)):
        new = outputs.get(name)
        old = current.get(name)
        old_def = old.get("definition") if isinstance(old, Mapping) and "definition" in old else old
        if old is None:
            change = {"name": name, "change": "added", "after": new}
        elif new is None:
            change = {"name": name, "change": "removed", "before": old_def}
        else:
            change = {"name": name, "change": "changed", "before": old_def, "after": new}
        was = bool(isinstance(old, Mapping) and old.get("sensitive"))
        now = bool(sensitive_of(name, new)) if (new is not None and sensitive_of is not None) else was
        if change["change"] == "changed" and digest(new) == digest(old_def) and now == was:
            continue
        # the new definition's sensitivity (a removed export keeps the old one)
        change["sensitive"] = now if new is not None else was
        change["readers"] = by_export.get(name, [])
        out.append(change)
    return out


def _stack_read_targets(resolved: Mapping[str, Any]) -> list[dict[str, str]]:
    """16: what this stack reads of others, for its ``readers`` entries
    (written at apply, also from a plan file: no IR there)."""
    out = {}
    for read in resolved.get("stack_reads", []):
        target = f"export:{read['export']}" if "export" in read else f"address:{read['address']}"
        out[(read["stack"], target)] = {"stack": read["stack"], "target": target}
    return [out[k] for k in sorted(out)]


def _readers_by_address(readers: Mapping[str, list[Mapping[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for consumer, entries in readers.items():
        for entry in entries:
            target = entry.get("target", "")
            if target.startswith("address:"):
                item = {"stack": consumer}
                if entry.get("run"):
                    item["run"] = entry["run"]
                out.setdefault(target[len("address:"):], []).append(item)
    return out


def _preconditions(state, nodes, foreign, read_foreign, resolved, foreign_exports, observations,
                   actions, knowledge, read_scope: set[str] | None = None) -> dict[str, Any]:
    """``read_scope`` (``--target``, 13): the rows read — targets and their
    dependencies; None: the whole stack."""
    rows: dict[str, Any] = {a: r["content_version"] for a, r in state.items()
                            if read_scope is None or a in read_scope}
    for address in nodes:
        if read_scope is None or address in read_scope:
            rows.setdefault(address, "absent")
    foreign_rows: dict[str, dict[str, Any]] = {s: dict(v) for s, v in read_foreign.items()}
    for other, other_rows in foreign.items():  # 08: every row behind stack_reads (exports' refs too, 16)
        for address, row in other_rows.items():
            foreign_rows.setdefault(other, {})[address] = row["content_version"]
    for read in resolved.get("stack_reads", []):
        if "address" in read:
            row = foreign.get(read["stack"], {}).get(read["address"])
            foreign_rows.setdefault(read["stack"], {})[read["address"]] = row["content_version"] if row else "absent"
    observed: dict[str, Any] = {}
    acted = {a["address"] for a in actions}
    for address in sorted(acted):
        obs = observations.get(address)
        if obs is None or obs.get("not_observable"):  # 19: O := A, nothing to check at apply
            continue
        stored = ((state.get(address) or {}).get("data") or {}).get("observed")
        item = {"hash": observation_hash(obs, stored),
                "at": obs.get("at", "1970-01-01T00:00:00Z"), "via": obs.get("via", "bulk")}
        if "etag" in obs:
            item["etag"] = obs["etag"]
        observed[address] = item
    out = {
        "rows": rows,
        "foreign_rows": foreign_rows,
        "observed": observed,
        "secrets": dict(sorted(knowledge.secrets_used.items())),
    }
    if foreign_exports:
        out["foreign_exports"] = dict(foreign_exports)
    return out


def _apply_nodes(actions, nodes, knowledge, decisions) -> dict[str, Any]:
    """08 § Artifact ``nodes``: what the executor needs of each acted node,
    without property values (a plan file carries no program): lifecycle
    (``replace_on`` resolved to plan values), dependency addresses, addresses
    referenced per property (registry consistency pairs), sinks, adopt."""
    out: dict[str, Any] = {}
    for address in sorted({a["address"] for a in actions} & set(nodes)):
        node = nodes[address]
        lifecycle = {k: copy.deepcopy(v) for k, v in (node.get("lifecycle") or {}).items() if k != "replace_on"}
        item: dict[str, Any] = {"type": node["type"], "deps": sorted(_deps_of(node))}
        if lifecycle:
            item["lifecycle"] = lifecycle
        replace_on = (node.get("lifecycle") or {}).get("replace_on")
        if replace_on:
            item["replace_on"] = [knowledge.resolve_value(v, address, ("lifecycle", "replace_on", i))
                                  for i, v in enumerate(replace_on)]
        refs = {prop: sorted(found) for prop, value in sorted((node.get("properties") or {}).items())
                if (found := _refs_of(value) - {address})}
        if refs:
            item["refs"] = refs
        if node.get("sinks"):
            item["sinks"] = dict(node["sinks"])
        if node.get("sensitive_paths"):  # sealed by the executor (15 § Sensitivity)
            item["sensitive_paths"] = copy.deepcopy(node["sensitive_paths"])
        if node.get("adopt"):
            item["adopt"] = copy.deepcopy(node["adopt"])
        elif (decisions.get(address) or {}).get("unrecorded"):  # the observed object of a lost create
            item["adopt"] = {"identifier": copy.deepcopy(decisions[address]["identifier"])}
        out[address] = item
    return out


def _embed_functions(artifact: dict[str, Any], functions: Functions) -> None:
    """20 § Unknowns: the function entries of the ``fn`` values left for apply
    (actions' ``after``, nodes' ``replace_on``) join the plan's ``registry``
    under their refs, so apply checks each call against the signature it was
    planned with, nothing on disk (08 § Artifact)."""
    holders = [a.get("after") for a in artifact["actions"]]
    holders += [n.get("replace_on") for n in artifact["nodes"].values()]
    refs = {call["fn"] for holder in holders if holder for _, call in calls(holder, ())}
    for ref in sorted(refs):
        artifact["registry"][ref] = {"entry_hash": functions.entry_hash(ref),
                                     "entry": copy.deepcopy(dict(functions.entry(ref)))}


def _embed_registry(actions, state, registries) -> dict[str, Any]:
    types = {a["type"] for a in actions} | {r["data"].get("type") for r in state.values() if r["data"].get("type")}
    # the child types of their collections too: the apply observes them (09, observe_children)
    for type_ref in list(types):
        ns = (type_ref or "").split(":", 1)[0]
        if type_ref and ns in registries and type_ref in registries[ns]:
            types |= {c["child"] for c in (registries[ns].entry(type_ref).get("collections") or {}).values()}
    out: dict[str, Any] = {}
    for type_ref in sorted(t for t in types if t):
        ns = type_ref.split(":", 1)[0]
        bundle = registries.get(ns)
        if bundle is None or type_ref not in bundle:
            continue
        out[type_ref] = {"entry_hash": bundle.index[type_ref], "entry": copy.deepcopy(bundle.entry(type_ref))}
    return out


def _has_marker(value: Any) -> bool:
    """A ``$t`` value (unknown, hmac, interp, cel…) at any depth: not a plain value yet."""
    if isinstance(value, Mapping):
        return "$t" in value or any(_has_marker(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_marker(v) for v in value)
    return False
