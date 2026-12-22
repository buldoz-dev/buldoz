"""What is known before apply (12 § A4, 08 § Unknowns).

``Knowledge`` turns IR values into **plan values** (08): literals, refs
resolved to known values, or ``{"$t": "unknown", "from": {address, path}}``
when the value only exists after apply (a ``cel`` over such values stays a
``cel`` whose env holds them, evaluated at apply); secret refs become HMACs; autonames
become names. The planner uses it to compute every action's ``after``; the
synth host uses it (through ``KnowledgeResolver``) to answer the ``known``
RPC, so a program's ``apply`` runs on exactly the values the plan treats as
known.

A value is known when it is:
- a literal, or a ref to a desired property of another node that is known;
- a registry ``derive`` attribute whose inputs are known (CEL);
- an autoname: the applied name of an existing row, else the name for
  generation 0 (create) or ``generation + 1`` (replace);
- an attribute of an existing ``live`` row whose object this plan neither
  creates nor replaces (and, for ``provider_computed`` attributes, does not
  update);
- an attribute of an object this plan adopts (01 § Adopt, #40): the adopt
  read is authoritative — read-only attributes as read (``provider_computed``
  ones are unknown: the adopt's update, always sent, may change them);
- an attribute a plain provider's plan of the object (create or update)
  says is known (tf-aws step 5: its defaults, what it keeps); one it plans
  unknown is unknown;
- a function call (``fn``, 20) whose arguments are known: evaluated bottom-up
  through ``functions.Functions``, memoized by argument hash (provider
  functions batched per dependency level by the planner). One over an
  unknown stays ``{"$t": "fn", "fn": …, "args": [plan values], "origin"?}``
  (like a ``cel``), which holds that unknown: the executor evaluates it at
  apply (late binding, FN4). A failing call raises ``FunctionCallError``
  (the planner's ``plan.function``). ``templatefile@1`` over such values
  renders now when they are interpolated whole: an ``interp`` of the text
  and those values (20 § templatefile@1, FN6).

Anything else is unknown. ``certain(address, path)`` says whether an unknown
value will certainly differ from the current one (a new object always gets a
new provider-assigned id) or only may (``provider_computed``);
``certainty(knowledge, value)`` judges a whole plan value: an unknown under
a function call never certainly changes the result (20 § Unknowns: a new
ARN is certainly new, its parsed region need not differ).
"""

from __future__ import annotations

import hashlib
import hmac as _hmac
import json
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

from buldoz_core import canonicalize, digest

from .autoname import resolve_autoname
from .cel import CelError, evaluate
from .functions import FunctionFailed, FunctionPending, Functions, has_calls
from .sensitive import MISSING as _MISSING_PLANNED
from .sensitive import (
    marker_paths,
    mask_echoes,  # noqa: F401 - re-exported (observe, recover, rebuild)
)

__all__ = [
    "FunctionCallError",
    "Knowledge",
    "KnowledgeResolver",
    "UnresolvableRef",
    "certainty",
    "contains_unknown",
    "first_unknown",
    "hmac_value",
    "interp_text",
    "mask_echoes",
    "unknown",
]

Path = tuple[str | int, ...]
_MISSING = object()


_LEGACY_HMAC = ("plan", b"buldoz-plan-hmac")
_DEFAULT = object()


class UnresolvableRef(ValueError):
    """A ref names an address or attribute the plan cannot know about."""


class FunctionCallError(UnresolvableRef):
    """A function call failed (20 § Errors): deterministic, never retried.
    Names the pinned ref, the address and property path, the call-site
    ``origin`` (when the program gave one) and the function's message."""

    def __init__(self, ref: str, address: str, path: Path | list, origin: Any, message: str):
        self.ref, self.address, self.path, self.origin, self.reason = ref, address, list(path), origin, message
        where = f" at {origin.get('file')}:{origin.get('line')}" if isinstance(origin, Mapping) else ""
        shown = " ".join(str(p) for p in path)
        super().__init__(f"{ref}{where} ({address}{' ' + shown if shown else ''}): {message}")


TEMPLATEFILE = "buldoz::templatefile@1"  # rendered around its unknowns at plan (20 § templatefile@1)


def unknown(address: str, path: Path | list) -> dict[str, Any]:
    return {"$t": "unknown", "from": {"address": address, "path": list(path)}}


def interp_text(parts: Iterable[Any]) -> str:
    """The text of an ``interp`` whose parts are known (01 § Values): a string
    part as it is, any other value as ``json.dumps(part)`` (default separators,
    ASCII escapes; ``true``, ``null``, ``[1, 2]``), as the frontend does for
    known values. One function for the plan, the apply and remote reads: a
    part stringified two ways (``True`` at apply, ``true`` in the plan) is a
    perpetual diff."""
    return "".join(p if isinstance(p, str) else json.dumps(p) for p in parts)


def _known_part(part: Any) -> bool:
    """An interp part ``interp_text`` can write now: not a plan tag, no unknown inside."""
    return not isinstance(part, Mapping) or ("$t" not in part and not contains_unknown(part))


def contains_unknown(value: Any) -> bool:
    return first_unknown(value) is not None


def first_unknown(value: Any) -> dict[str, Any] | None:
    if isinstance(value, Mapping):
        if value.get("$t") == "unknown":
            return dict(value)
        if value.get("$t") == "lit":
            return None
        for sub in value.values():
            found = first_unknown(sub)
            if found:
                return found
    elif isinstance(value, list):
        for sub in value:
            found = first_unknown(sub)
            if found:
                return found
    return None


def unknowns_in(value: Any, in_call: bool = False) -> Iterator[tuple[dict[str, Any], bool]]:
    """Every ``unknown`` in a plan value, in order, with whether it sits in a
    function call's arguments (``fn``, at any depth)."""
    if isinstance(value, Mapping):
        tag = value.get("$t")
        if tag == "unknown":
            yield dict(value), in_call
            return
        if tag == "lit":
            return
        for sub in value.values():
            yield from unknowns_in(sub, in_call or tag == "fn")
    elif isinstance(value, list):
        for sub in value:
            yield from unknowns_in(sub, in_call)


def certainty(knowledge: Any, value: Any) -> tuple[dict[str, Any] | None, bool]:
    """(the unknown that decides, whether ``value`` certainly changes): the
    first unknown outside any function call decides by
    ``knowledge.certain``; one only under calls never certainly changes the
    value — a function result over a new value need not differ (20 §
    Unknowns). (None, False) without unknowns."""
    first = None
    for unk, in_call in unknowns_in(value):
        if not in_call:
            return unk, bool(knowledge.certain(unk["from"]["address"], tuple(unk["from"]["path"])))
        first = first or unk
    return first, False


def _sensitive_unknown(value: Any) -> bool:
    """An unknown standing for a sensitive value (a secret a plan without
    secrets did not resolve, a sensitive literal it could not hash)."""
    return any(u.get("secret") or u.get("literal") for u, _ in unknowns_in(value))


def hmac_value(key_id: str, key: bytes, value: Any, ref: str | None = None) -> dict[str, Any]:
    """15 § Storage classes: HMAC-SHA256 over the JCS bytes of the value."""
    out = {"$t": "hmac", "k": key_id, "v": _hmac.new(key, canonicalize(value), hashlib.sha256).hexdigest()}
    if ref:
        out["ref"] = ref
    return out


def _refs_of(values: list[Any]) -> list[str]:
    """The secret refs sensitive values were computed from (hmac ``ref``/``refs``)."""
    refs: set[str] = set()
    for v in values:
        if isinstance(v, Mapping) and v.get("$t") == "hmac":
            if v.get("ref"):
                refs.add(v["ref"])
            refs.update(v.get("refs") or [])
    return sorted(refs)


def _get(value: Any, path: Path) -> Any:
    for step in path:
        if isinstance(value, Mapping) and isinstance(step, str) and step in value:
            value = value[step]
        elif isinstance(value, list) and isinstance(step, int) and 0 <= step < len(value):
            value = value[step]
        else:
            return _MISSING
    return value


class Knowledge:
    """Plan-time knowledge of one stack.

    ``nodes``: resolved IR nodes by address. ``rows``: row data by address
    (03 § resources). ``observations``: per address ``{"properties": …}`` or
    ``{"absent": True}``. ``entries``: registry entry by address. ``ctx``:
    ``{partition, account, region}`` by address (from the node's backend).
    """

    def __init__(
        self,
        *,
        nodes: Mapping[str, Mapping[str, Any]],
        entries: Mapping[str, Mapping[str, Any]],
        ctx: Mapping[str, Mapping[str, Any]],
        rows: Mapping[str, Mapping[str, Any]],
        observations: Mapping[str, Mapping[str, Any]] | None,
        store_id: str,
        stack: str,
        secrets: Mapping[str, Any] | None = None,
        hmac_key: Any = _DEFAULT,
        plain: dict[str, Any] | None = None,
        functions: Functions | None = None,
    ):
        self.nodes = nodes
        self.entries = entries
        self.ctx = ctx
        self.rows = rows
        self.observations = observations or {}
        self.store_id = store_id
        self.stack = stack
        self.secrets = secrets
        # None: no HMAC key (--no-secrets with store keys, 15 § Plan without
        # secrets): HMAC-compared paths are planned as unknown. Omitted: the
        # legacy development key (no store keys configured).
        self.hmac_key = _LEGACY_HMAC if hmac_key is _DEFAULT else hmac_key
        # HMAC value -> plaintext of every sensitive value this plan hashed
        # (secrets, sensitive literals, values derived from them): memory only,
        # handed to the executor of the same run and sealed into plan files (15).
        self.plain: dict[str, Any] = plain if plain is not None else {}
        # 20 § Evaluation: function calls, memoized for the whole run (built-ins
        # only without registries: provider functions need their bundles)
        self.functions = functions if functions is not None else Functions()
        # Addresses whose object this plan creates or replaces: their
        # provider-assigned attributes are unknown. Set by the planner.
        self.replaced: set[str] = set()
        # Of those, objects deleted outside that the plan recreates over their row:
        # same generation, so same autoname (09; the executor keeps the row's).
        self.recreated: set[str] = set()
        # Addresses this plan updates: their provider_computed attributes may change.
        self.updated: set[str] = set()
        # Plain providers' plans of the objects this plan creates or updates
        # (tf-aws step 5): address -> ``provider_plan.Answer``. What a
        # dependent sees of the object: a planned value, or unknown.
        self.provider_planned: dict[str, Any] = {}
        # Addresses whose object this plan adopts (01 § Adopt, #40): no live
        # row, but the planner read the object (``observations``).
        self.adopted: set[str] = set()
        self._resolved: dict[str, dict[str, Any]] = {}
        self._resolving: set[str] = set()
        self.nonsensitive: list[dict[str, Any]] = []
        self.secrets_used: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------ facts

    def row_live(self, address: str) -> Mapping[str, Any] | None:
        row = self.rows.get(address)
        if row and row.get("status") in ("live", "partial", "tainted"):
            return row
        return None

    def existing_object(self, address: str) -> bool:
        """An object exists for this address and the plan keeps it."""
        return self.row_live(address) is not None and address not in self.replaced

    def generation(self, address: str) -> int:
        row = self.row_live(address)
        base = int(row.get("generation", 0)) if row else 0
        # ◆ (simulation finding F10) a recreate keeps the generation: given the
        # next one's autoname, its row (generation kept) made the next replace
        # pick that same name again (AlreadyExists, plan after plan)
        return base + 1 if (row and address in self.replaced and address not in self.recreated) else base

    def observed_props(self, address: str) -> Mapping[str, Any] | None:
        obs = self.observations.get(address)
        if obs is not None:
            return None if obs.get("absent") else obs.get("properties", {})
        row = self.rows.get(address)
        return (row or {}).get("observed")

    # ------------------------------------------------------------------ desired

    def desired(self, address: str) -> dict[str, Any]:
        """Resolved desired properties of a node (memoized)."""
        if address in self._resolved:
            return self._resolved[address]
        if address in self._resolving:
            raise UnresolvableRef(f"cycle while resolving {address}")
        self._resolving.add(address)
        try:
            node = self.nodes[address]
            out = {}
            for prop, value in node.get("properties", {}).items():
                out[prop] = self.resolve_value(value, address, (prop,))
            for path in node.get("sensitive_paths") or []:  # program marks (Output.secret, 15)
                self._mark_sensitive(out, address, tuple(path))
            self._resolved[address] = out
            return out
        finally:
            self._resolving.discard(address)

    def invalidate(self, address: str | None = None) -> None:
        """Forget memoized resolutions (after the replaced/updated sets change)."""
        if address is None:
            self._resolved.clear()
        else:
            self._resolved.pop(address, None)

    def resolve_value(self, value: Any, address: str, path: Path) -> Any:
        if isinstance(value, list):
            return [self.resolve_value(v, address, path + (i,)) for i, v in enumerate(value)]
        if not isinstance(value, Mapping):
            return value
        tag = value.get("$t")
        if tag is None:
            return {k: self.resolve_value(v, address, path + (k,)) for k, v in value.items()}
        if tag == "lit":
            inner = value["v"]
            return value if _has_tag(inner) else inner
        if tag == "ref":
            return self.attribute(value["address"], tuple(value["path"]), reader=address)
        if tag == "interp":
            parts = [self.resolve_value(p, address, path) for p in value["parts"]]
            if all(_known_part(p) for p in parts):
                return interp_text(parts)
            derived = self._derived_hmac([p for p in parts])
            if derived is not None:
                return derived
            flat: list[Any] = []
            for p in parts:
                if isinstance(p, Mapping) and p.get("$t") == "interp":
                    flat.extend(p["parts"])
                elif isinstance(p, Mapping) and p.get("$t") in ("unknown", "hmac", "cel", "fn"):
                    flat.append(p)  # a cel or a call over unknowns: evaluated at apply, its text spliced there
                elif not _known_part(p):
                    first = first_unknown(p)
                    flat.append(first or unknown(address, path))
                else:
                    flat.append(interp_text([p]))
            return {"$t": "interp", "parts": flat}
        if tag == "cel":
            env = {k: self.resolve_value(v, address, path) for k, v in value.get("env", {}).items()}
            missing = first_unknown(env)
            if missing:
                if missing.get("secret") or missing.get("literal"):
                    # a cel over a secret this plan cannot read (--no-secrets): the apply
                    # cannot compute it from the plan alone — it needs the program
                    return {"$t": "unknown", "from": {"address": address, "path": list(path)}, "literal": True}
                # 08 § Unknowns (proposal): a cel over values known only at apply
                # stays an expression, its env resolved as far as the plan can;
                # the executor evaluates it once the unknowns are filled. (The
                # bare unknown of its input would send that input unchanged:
                # `Output.json_dumps` over an ARN made in this plan sent the ARN
                # unquoted.)
                return {"$t": "cel", "src": value["src"], "env": env}
            marked = {k for k, v in env.items() if isinstance(v, Mapping) and v.get("$t") == "hmac"}
            if marked:
                # 15 § Sensitivity: a cel over a sensitive binding is sensitive
                if any(env[k]["v"] not in self.plain for k in marked) or self.hmac_key is None:
                    return unknown(address, path)
                refs = _refs_of([env[k] for k in marked])
                env = {k: (self.plain[v["v"]] if k in marked else v) for k, v in env.items()}
                try:
                    return self._hash_plain(evaluate(value["src"], env), refs)
                except CelError as exc:
                    raise UnresolvableRef(f"{address} {list(path)}: cel: {exc}") from None
            try:
                return evaluate(value["src"], env)
            except CelError as exc:
                raise UnresolvableRef(f"{address} {list(path)}: cel: {exc}") from None
        if tag == "secret":
            ref = value["ref"]
            if self.secrets is None or ref not in self.secrets:
                # --no-secrets (10) or unresolvable now: the apply resolves the
                # ref with the secrets phase (plan schema: unknown.secret, step 12)
                return {**unknown(address, path), "secret": ref}
            if self.hmac_key is None:
                return {**unknown(address, path), "secret": ref}
            out = hmac_value(*self.hmac_key, self.secrets[ref], ref)
            self.plain[out["v"]] = self.secrets[ref]
            self.secrets_used[ref] = {k: out[k] for k in ("$t", "k", "v")}
            return out
        if tag == "nonsensitive":
            self.nonsensitive.append({"address": address, "path": list(path)})
            return self.resolve_value(value["v"], address, path)
        if tag == "autoname":
            return self.autoname(address, path, value)
        if tag == "fn":
            return self._call(value, address, path)
        raise UnresolvableRef(f"{address} {list(path)}: unsupported value tag {tag!r}")

    def _call(self, value: Mapping[str, Any], address: str, path: Path) -> Any:
        """20 § Evaluation at plan time: arguments first (bottom-up), then the
        call — memoized by argument hash in ``self.functions``."""
        ref = value["fn"]
        args = [self.resolve_value(a, address, path) for a in value.get("args") or []]
        for i, arg in enumerate(args):
            # an HMAC: a value derived from a secret; a secret or sensitive literal
            # this plan could not read (--no-secrets) (20 § Sensitivity)
            if marker_paths(arg) or _sensitive_unknown(arg):
                raise FunctionCallError(ref, address, path, value.get("origin"),
                                        f"argument {i + 1} is sensitive: a function result would be a plan-visible "
                                        "derivative of a secret")
        if first_unknown(args):
            if ref == TEMPLATEFILE:
                rendered = self._template_parts(args, address, path, value.get("origin"))
                if rendered is not None:
                    return rendered
            # 20 § Unknowns: the plan value stays the expression, its args as far
            # as the plan could resolve them; the executor evaluates it at apply
            # (late binding), its call site kept for the error it may give there
            self.functions.deferred.append((address, tuple(path), ref, value.get("origin")))
            out = {"$t": "fn", "fn": ref, "args": args}
            if isinstance(value.get("origin"), Mapping):
                out["origin"] = dict(value["origin"])
            return out
        plain = [_unlit(a) for a in args]
        try:
            result = self.functions.call(ref, plain)
        except FunctionPending:  # the planner collecting a level's provider calls: evaluated in its batch
            return {**unknown(address, path), "pending": True}
        except FunctionFailed as exc:
            raise FunctionCallError(ref, address, path, value.get("origin"), str(exc)) from None
        # a result holding "$t" keys (jsondecode of such a text) is data, not a tag
        return {"$t": "lit", "v": result} if _has_tag(result) else result

    def _template_parts(self, args: list[Any], address: str, path: Path, origin: Any) -> Any:
        """20 § templatefile@1, Unknowns: a template over vars some of which
        are known only at apply renders now when those are interpolated
        whole — the result is an ``interp`` of the rendered text and those
        values (or the text, when the template uses none of them). None when
        one is needed otherwise (a directive, an operator, a call): the call
        is then late-bound like any other. A refusal now (syntax, a missing
        variable, an error over known values) is the call's error: the
        values known at apply cannot change it."""
        from .templates import NeedsApply, TemplateError, render_partial

        if len(args) != 2 or not isinstance(args[0], str) or not isinstance(args[1], Mapping) or "$t" in args[1]:
            return None
        try:
            parts = render_partial(args[0], dict(args[1]))
        except NeedsApply:
            return None
        except TemplateError as exc:
            raise FunctionCallError(TEMPLATEFILE, address, path, origin, str(exc)) from None
        except RecursionError:
            raise FunctionCallError(TEMPLATEFILE, address, path, origin,
                                    "template: nested too deeply to render") from None
        if all(isinstance(p, str) for p in parts):
            return "".join(parts)
        return {"$t": "interp", "parts": parts}

    def prefetch_calls(self, addresses: Iterable[str]) -> None:
        """20 § Evaluation, step 2: the provider function calls of these nodes
        whose arguments are known now go out together — one request per
        provider kind — before the nodes are resolved; a call over another
        call's result in the next round (a dependency wave each). The
        resolution here only collects calls (``Functions.probing``): what it
        memoized or recorded (deferred calls, nonsensitive marks) is
        forgotten; a call it cannot reach (an error, an unknown) is left to
        the real resolution."""
        addresses = [a for a in addresses if has_calls(self.nodes[a].get("properties")) or
                     has_calls((self.nodes[a].get("lifecycle") or {}).get("replace_on"))]
        while addresses:
            resolved, deferred, nonsensitive = set(self._resolved), len(self.functions.deferred), len(self.nonsensitive)
            with self.functions.probing():
                for address in addresses:
                    node = self.nodes[address]
                    values = [((k,), v) for k, v in (node.get("properties") or {}).items()]
                    values.append((("lifecycle", "replace_on"), (node.get("lifecycle") or {}).get("replace_on")))
                    for path, value in values:
                        if not has_calls(value):
                            continue
                        try:
                            self.resolve_value(value, address, path)
                        except Exception:  # noqa: BLE001 - the real resolution reports it
                            continue
            del self.functions.deferred[deferred:]
            del self.nonsensitive[nonsensitive:]
            for address in set(self._resolved) - resolved:
                del self._resolved[address]
            if not self.functions.pending:
                return
            self.functions.prefetch()

    def _mark_sensitive(self, props: dict[str, Any], address: str, path: tuple) -> None:
        """A literal the program marked sensitive: its HMAC (or, without an
        HMAC key, an unknown the apply resolves from the IR) — never plaintext."""
        holder: Any = props
        for step in path[:-1]:
            if isinstance(holder, Mapping) and step in holder or isinstance(holder, list) and \
                    isinstance(step, int) and 0 <= step < len(holder):
                holder = holder[step]
            else:
                return
        last = path[-1] if path else None
        try:
            value = holder[last]
        except (KeyError, IndexError, TypeError):
            return
        if value is None or contains_unknown(value) or (isinstance(value, Mapping) and value.get("$t") in (
                "hmac", "enc", "interp")):
            return
        if self.hmac_key is None:
            holder[last] = {"$t": "unknown", "from": {"address": address, "path": list(path)}, "literal": True}
        else:
            holder[last] = self._hash_plain(value)

    def _hash_plain(self, plain: Any, refs: list[str] | None = None) -> dict[str, Any]:
        out = hmac_value(*self.hmac_key, plain)
        self.plain[out["v"]] = plain
        if refs:  # plan schema hmac.refs (proposal, step 14): checked by the apply (08 step 6)
            out["refs"] = refs
        return out

    def _derived_hmac(self, parts: list[Any]) -> dict[str, Any] | None:
        """An interp with a sensitive part whose plaintext this plan holds:
        the whole string is sensitive — its HMAC (15 § Sensitivity)."""
        if self.hmac_key is None or not any(isinstance(p, Mapping) and p.get("$t") == "hmac" for p in parts):
            return None
        out = []
        for p in parts:
            if isinstance(p, Mapping):
                if p.get("$t") != "hmac" or p["v"] not in self.plain:
                    return None
                p = self.plain[p["v"]]
            out.append(p)
        return self._hash_plain(interp_text(out), _refs_of(parts))

    def autoname(self, address: str, path: Path, value: Mapping[str, Any]) -> str:
        row = self.row_live(address)
        if row and address not in self.replaced:
            applied = _get(row.get("applied_inputs") or {}, path)
            if isinstance(applied, str):
                return applied
        entry = self.entries[address]
        spec = entry.get("properties", {}).get("/" + "/".join(str(p) for p in path), {}).get("autoname")
        if spec is None:
            raise UnresolvableRef(f"{address} {list(path)}: autoname on a property without autoname metadata")
        node = self.nodes[address]
        literal_props = {k: v for k, v in node.get("properties", {}).items() if not isinstance(v, Mapping)}
        return resolve_autoname(
            value, spec, store_id=self.store_id, stack=self.stack, address=address,
            generation=self.generation(address), props=literal_props, ctx=self.ctx.get(address, {}),
        )

    # ------------------------------------------------------------------ attributes

    def attribute(self, address: str, path: Path, *, reader: str | None = None) -> Any:
        """Value of ``address``'s property or attribute at ``path`` before apply."""
        if address not in self.nodes:
            raise UnresolvableRef(f"ref to {address!r}, which is not in this IR")
        if not path:
            return unknown(address, path)  # "whole identifier": known only from rows
        prop = path[0]
        entry = self.entries[address]
        node = self.nodes[address]
        if address != reader and prop in node.get("properties", {}):
            value = _get(self.desired(address), path)
            return unknown(address, path) if value is _MISSING else value
        derive = (entry.get("derive") or {}).get(prop)
        if derive:
            derived = self._derive(address, derive["cel"])
            if derived is not _MISSING:
                value = _get(derived, path[1:]) if len(path) > 1 else derived
                return unknown(address, path) if value is _MISSING else value
        planned = self.provider_planned.get(address)
        if planned is not None:  # the provider's plan (tf-aws step 5): known, or unknown
            value = planned.value(path)
            if value is not _MISSING_PLANNED:
                return unknown(address, path) if first_unknown(value) else value
        adopted = address in self.adopted
        if adopted or self.existing_object(address):
            meta = entry.get("properties", {}).get(f"/{prop}", {})
            if meta.get("provider_computed") and address in self.updated:
                return unknown(address, path)
            observed = self.observed_props(address) or {}
            value = _get(observed, path)
            # an adopted object has no row of its own (a gone one says nothing of it)
            row = {} if adopted else self.rows[address]
            if value is _MISSING:  # generated secrets are never read back: the row keeps them (enc)
                value = _get((row.get("observed") or {}), path)
            if value is _MISSING:
                value = _get((row.get("applied_inputs") or {}), path)
            if isinstance(value, Mapping) and value.get("$t") == "enc":
                # 15: a generated secret of another row — compared through its
                # HMAC; apply decrypts that row's field (plan schema hmac.from).
                return {"$t": "hmac", "k": value["hk"], "v": value["h"],
                        "from": {"address": address, "path": ["observed", *path]}}
            return unknown(address, path) if value is _MISSING else value
        return unknown(address, path)

    def _derive(self, address: str, source: str) -> Any:
        props = {} if address in self._resolving else self.desired(address)
        if contains_unknown(props):
            props = {k: v for k, v in props.items() if not contains_unknown(v)}
        ctx = self.ctx.get(address, {})
        env = {"props": props, **{k: ctx.get(k, "") for k in ("partition", "account", "region")}}
        try:
            return evaluate(source, env)
        except CelError:
            return _MISSING

    def certain(self, address: str, path: Path) -> bool:
        """An unknown at (address, path) will certainly differ from today's
        value: a new object's provider-assigned attributes always do."""
        meta = self.entries.get(address, {}).get("properties", {}).get(f"/{path[0]}" if path else "/", {})
        if meta.get("provider_computed"):
            return False
        if address in self.adopted:  # an existing object, read by the plan (#40)
            return False
        return address in self.replaced or not self.row_live(address)

    # ------------------------------------------------------------------ synth `known`

    def known(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Answer the synth `known` RPC (06): ``{"value": v}`` or ``{"unknown": why}``."""
        address = params.get("address") or (params.get("node") or {}).get("address")
        path = tuple(params.get("path") or ())
        node = params.get("node")
        if node and address not in self.nodes:
            self.nodes = {**self.nodes, address: node}
            self.invalidate(address)
        if address not in self.nodes or address not in self.entries:
            return {"unknown": f"{address} is not known to the planner"}
        try:
            value = self.attribute(address, path)
        except UnresolvableRef as exc:
            return {"unknown": str(exc)}
        if contains_unknown(value):
            return {"unknown": f"{address} {list(path)} is only known after apply"}
        if marker_paths(value):  # at any depth (◆ DX audit E1): a map holding a secret
            return {"unknown": "sensitive values are never answered"}
        return {"value": value, "value_hash": digest(value)}


class KnowledgeResolver:
    """A synth ``Resolver`` whose ``known`` answers come from ``Knowledge``;
    every other method is delegated to ``base``."""

    def __init__(self, base: Any, knowledge: Knowledge | Callable[[], Knowledge]):
        self._base = base
        self._knowledge = knowledge

    def known(self, params: Mapping[str, Any]) -> dict[str, Any]:
        knowledge = self._knowledge() if callable(self._knowledge) else self._knowledge
        answer = knowledge.known(params)
        return {k: v for k, v in answer.items() if k != "value_hash"}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


def _unlit(value: Any) -> Any:
    """A plan value with its ``lit`` escapes unwrapped: the plain data a function receives."""
    if isinstance(value, Mapping):
        if value.get("$t") == "lit":
            return value.get("v")
        return {k: _unlit(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_unlit(v) for v in value]
    return value


def _has_tag(value: Any) -> bool:
    if isinstance(value, Mapping):
        return "$t" in value or any(_has_tag(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_tag(v) for v in value)
    return False
