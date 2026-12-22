"""Values from other stacks of the same store (16 § B; step 14b).

- ``StackReader`` answers the synth ``stack_read`` RPC (06) from the store
  (``state_read``): an export's definition evaluated against the producer's
  current rows, or a row attribute. Sensitive answers are secret handles,
  never values (15). It records the producer rows and export-set versions it
  used: the plan pins them (08 ``foreign_rows`` / ``foreign_exports``).
- ``RemoteSecrets`` resolves those handles at the consumer's plan and apply
  (``secrets`` phase): a given secret through its original ref with the
  consumer's credentials, a generated one by decrypting the producer's row
  field with the producer stack's data key (decrypt rights on its key).
- ``publish`` writes, at the end of an apply and under its leases, the
  stack's export set (whole-stack applies only) and its ``readers`` entries.
- ``output_values`` / ``readers_of`` / ``prune_readers``: ``bdz output`` and
  ``bdz state readers [--prune]`` (13; the CLI surface is step 18).

Handle syntax (proposal, docs/plan/step14b-remote.md):
``buldoz-export:<stack>/<name>`` and ``buldoz:<stack>/<address>#<path>``
where ``<path>`` is the JSON array of path segments.
"""

from __future__ import annotations

import datetime as _dt
import json
from collections.abc import Callable, Mapping
from typing import Any

from buldoz_store.api import Conflict, NotFound

from .cel import CelError, evaluate
from .functions import FunctionFailed, Functions
from .knowledge import interp_text
from .resolver import ResolveFailed
from .sensitive import registry_covers

__all__ = [
    "RemoteSecretError", "RemoteSecrets", "StackReader", "export_handle", "is_remote_ref", "output_sensitive",
    "output_values", "parse_handle", "prune_readers", "publish", "readers_of", "row_handle",
]

_READABLE = ("live", "tainted")
_SENSITIVE_TAGS = ("hmac", "enc", "secret")
_MAX_DEPTH = 8  # chained exports (an export of another stack's export)


class RemoteSecretError(Exception):
    """A handle from another stack cannot be resolved (not a missing secret:
    the run must stop with this message, not plan the value as absent)."""


# --------------------------------------------------------------------------- handles


def export_handle(stack: str, name: str) -> dict[str, Any]:
    return {"$t": "secret", "ref": f"buldoz-export:{stack}/{name}"}


def row_handle(stack: str, address: str, path: list[Any]) -> dict[str, Any]:
    return {"$t": "secret", "ref": f"buldoz:{stack}/{address}#{json.dumps(list(path), separators=(',', ':'))}"}


def is_remote_ref(ref: Any) -> bool:
    return isinstance(ref, str) and ref.startswith(("buldoz:", "buldoz-export:"))


def parse_handle(ref: str) -> dict[str, Any]:
    """``{"stack", "export"}`` or ``{"stack", "address", "path"}``."""
    if ref.startswith("buldoz-export:"):
        stack, _, name = ref[len("buldoz-export:"):].partition("/")
        return {"stack": stack, "export": name}
    body = ref[len("buldoz:"):]
    stack, _, rest = body.partition("/")
    address, _, raw = rest.rpartition("#")
    try:
        path = json.loads(raw)
    except ValueError:
        path = [raw]  # 01 grammar: a bare top-level property name
    if not isinstance(path, list):
        path = [path]
    return {"stack": stack, "address": address, "path": path}


# --------------------------------------------------------------------------- evaluation


def _has_sensitive(value: Any) -> bool:
    if isinstance(value, Mapping):
        if value.get("$t") in _SENSITIVE_TAGS:
            return True
        return any(_has_sensitive(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_sensitive(v) for v in value)
    return False


_MISSING = object()


def _get(value: Any, path: list[Any]) -> Any:
    for key in path:
        if isinstance(value, Mapping) and isinstance(key, str) and key in value:
            value = value[key]
        elif isinstance(value, list) and isinstance(key, int) and 0 <= key < len(value):
            value = value[key]
        else:
            return _MISSING
    return value


class _Producer:
    """Reads one store on behalf of a consumer stack: rows (following moved
    tombstones), attributes, export definitions."""

    def __init__(self, store: Any, bundles: Mapping[str, Any], consumer: str | None,
                 functions: Functions | None = None):
        self.store = store
        self.bundles = bundles
        self.consumer = consumer
        self.rows_used: dict[str, dict[str, Any]] = {}  # stack -> address -> Row
        self.exports_versions: dict[str, int | None] = {}
        self.warnings: list[dict[str, Any]] = []
        # 20: calls in export definitions, memoized; the run's (with its
        # providers, FN5) when given, else built-ins only
        self.functions = functions if functions is not None else Functions(bundles)

    def _entry(self, row_data: Mapping[str, Any]) -> Mapping[str, Any]:
        type_ref = row_data.get("type", "")
        try:
            return self.bundles[type_ref.split(":", 1)[0]].entry(type_ref) or {}
        except Exception:  # noqa: BLE001 - a type unknown here (plan-file registry): no metadata
            return {}

    def exports(self, stack: str) -> dict[str, Any]:
        exports, version = self.store.get_exports(stack)
        self.exports_versions[stack] = version
        return exports

    def row(self, stack: str, address: str, *, hops: int = 0) -> tuple[str, str, Any]:
        """(stack, address, Row) of a readable row, moved tombstones followed."""
        if hops > _MAX_DEPTH:
            raise ResolveFailed(f"{stack}/{address}: too many moves to follow")
        try:
            row = self.store.get_resource(stack, address)
        except NotFound:
            raise ResolveFailed(f"{stack}/{address} does not exist (apply {stack} first?)") from None
        self.rows_used.setdefault(stack, {})[address] = row
        status = row.data.get("status")
        tomb = row.data.get("tombstone") or {}
        if status == "gone" and tomb.get("reason") == "moved" and isinstance(tomb.get("to"), Mapping):
            to = tomb["to"]
            self.warnings.append({"message": f"{stack}/{address} was moved to {to['stack']}/{to['address']}: "
                                             f"update the reference to {to['stack']}/{to['address']}"})
            return self.row(to["stack"], to["address"], hops=hops + 1)
        if status not in _READABLE:
            raise ResolveFailed(f"{stack}/{address} is {status}: it cannot be read (apply or recover {stack} first)")
        return stack, address, row

    def attribute(self, stack: str, address: str, path: list[Any]) -> tuple[Any, list[Any], str, str]:
        """(stored value, [column, *path] of the leaf, stack, address) — 16 RV-09:
        ``observed`` for provider-assigned (``read_only``) attributes,
        ``applied_inputs`` otherwise, each falling back to the other."""
        stack, address, row = self.row(stack, address)
        data = row.data
        if not path:
            merged = dict(data.get("applied_inputs") or {})
            merged.update({k: v for k, v in (data.get("observed") or {}).items()})
            return merged, [], stack, address
        entry = self._entry(data)
        read_only = {tuple(p) for p in entry.get("read_only") or []}
        columns = ("observed", "applied_inputs") if (path[0],) in read_only else ("applied_inputs", "observed")
        for column in columns:
            value = _get(data.get(column) or {}, list(path))
            if value is not _MISSING:
                return value, [column, *path], stack, address
        raise ResolveFailed(f"{stack}/{address} has no observed value at {list(path)} "
                            f"(run `bdz refresh -s {stack}`)")

    def sensitive_meta(self, stack: str, address: str, path: list[Any]) -> bool:
        if not path:
            return False
        try:
            data = self.store.get_resource(stack, address).data
        except NotFound:
            return False
        return registry_covers(self._entry(data), path)  # at any depth (◆ DX audit E1)


class StackReader:
    """A resolver layer serving ``stack_read`` (06) from the store; other
    calls go to ``base``."""

    def __init__(self, base: Any, *, store: Any, stack: str, bundles: Mapping[str, Any],
                 remote: RemoteSecrets | None = None, functions: Functions | None = None):
        self._base = base
        self._producer = _Producer(store, bundles, stack, functions)
        self.stack = stack
        self._remote = remote  # for nonsensitive() exports (secrets phase); None: refused

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    @property
    def rows_used(self) -> dict[str, dict[str, Any]]:
        return self._producer.rows_used

    @property
    def exports_versions(self) -> dict[str, int | None]:
        return self._producer.exports_versions

    @property
    def warnings(self) -> list[dict[str, Any]]:
        return self._producer.warnings

    def stack_read(self, params: Mapping[str, Any]) -> dict[str, Any]:
        stack = params["stack"]
        if stack == self.stack:
            raise ResolveFailed(f"StackReference({stack!r}) is this stack: use the resource's attributes directly")
        p = self._producer
        if "export" in params:
            name = params["export"]
            exports = p.exports(stack)
            item = exports.get(name)
            if item is None:
                raise ResolveFailed(f"stack {stack} has no export {name} (apply {stack} first?)")
            definition = item.get("definition") if isinstance(item, Mapping) else item
            value = _Evaluator(p, mode="synth", resolver=self._remote).value(stack, definition)
            if (isinstance(item, Mapping) and item.get("sensitive")) or _has_sensitive(value):
                return {"handle": export_handle(stack, name)}
            return {"value": value}
        address, path = params["address"], list(params.get("path") or [])
        value, _, real_stack, real_address = p.attribute(stack, address, path)
        if not path:
            out = {}
            for key, sub in value.items():
                if _has_sensitive(sub) or p.sensitive_meta(real_stack, real_address, [key]):
                    out[key] = row_handle(real_stack, real_address, [key])
                else:
                    out[key] = sub
            return {"value": out}
        if _has_sensitive(value) or p.sensitive_meta(real_stack, real_address, path):
            return {"handle": row_handle(real_stack, real_address, path)}
        return {"value": value}


class _Evaluator:
    """An export definition (an IR value, refs relative to the producer stack)
    evaluated against the producer's rows. ``synth`` keeps stored sensitive
    forms (the caller turns them into a handle); ``plain`` resolves them."""

    def __init__(self, producer: _Producer, *, mode: str, resolver: RemoteSecrets | None = None, depth: int = 0):
        self.p = producer
        self.mode = mode
        self.resolver = resolver
        self.depth = depth

    def value(self, stack: str, value: Any) -> Any:
        if isinstance(value, list):
            return [self.value(stack, v) for v in value]
        if not isinstance(value, Mapping):
            return value
        tag = value.get("$t")
        if tag is None:
            return {k: self.value(stack, v) for k, v in value.items()}
        if tag == "lit":
            return value["v"]
        if tag == "ref":
            stored, leaf, real_stack, real_address = self.p.attribute(stack, value["address"], list(value["path"]))
            if self.mode == "plain":
                return self.resolver.plain(real_stack, real_address, leaf, stored, depth=self.depth)
            if self.p.sensitive_meta(real_stack, real_address, list(value["path"])) and not _has_sensitive(stored):
                return {"$t": "secret", "ref": "(sensitive)"}
            return stored
        if tag == "secret":
            if self.mode == "plain":
                return self.resolver.secret(value["ref"], depth=self.depth + 1)
            return value
        if tag == "interp":
            parts = [self.value(stack, part) for part in value["parts"]]
            if self.mode == "synth" and _has_sensitive(parts):
                return {"$t": "secret", "ref": "(sensitive)"}
            return interp_text(parts)  # the planner's text
        if tag == "cel":
            env = {k: self.value(stack, v) for k, v in (value.get("env") or {}).items()}
            if self.mode == "synth" and _has_sensitive(env):
                return {"$t": "secret", "ref": "(sensitive)"}
            try:
                return evaluate(value["src"], env)
            except CelError as exc:
                raise ResolveFailed(f"export of {stack}: {exc}") from None
        if tag == "fn":  # 20: a function call in the definition, evaluated now (built-ins: in-engine)
            args = [self.value(stack, a) for a in value.get("args") or []]
            if self.mode == "synth" and _has_sensitive(args):
                return {"$t": "secret", "ref": "(sensitive)"}
            try:
                return self.p.functions.call(value["fn"], args)
            except FunctionFailed as exc:
                raise ResolveFailed(f"export of {stack}: {value['fn']}: {exc}") from None
        if tag == "nonsensitive":
            # 15: an explicit declassification by the producer — the value is
            # read in plaintext (needs the secrets phase at synth, proposal)
            if self.mode == "plain":
                return self.value(stack, value["v"])
            if self.resolver is None:
                raise ResolveFailed(f"export of {stack}: nonsensitive() exports need the secrets phase")
            return _Evaluator(self.p, mode="plain", resolver=self.resolver, depth=self.depth).value(stack, value["v"])
        raise ResolveFailed(f"export of {stack}: a {tag!r} value cannot be read from another stack")


# --------------------------------------------------------------------------- secrets (15)


class RemoteSecrets:
    """``buldoz:`` / ``buldoz-export:`` handles → plaintext for one run of a
    consumer stack (plugged into ``credentials.SecretValues``)."""

    def __init__(self, *, store: Any, bundles: Mapping[str, Any], store_id: str, consumer: str,
                 keys: Any = None, secrets: Callable[[str], Any] | None = None):
        self.p = _Producer(store, bundles, consumer)
        self.store_id = store_id
        self.keys = keys
        self.secrets = secrets  # the consumer's own secret refs (its credentials)

    def __call__(self, ref: str) -> Any:
        return self.secret(ref, depth=0)

    def secret(self, ref: str, *, depth: int) -> Any:
        if depth > _MAX_DEPTH:
            raise RemoteSecretError(f"{ref}: too many chained exports")
        if not is_remote_ref(ref):
            if self.secrets is None:
                raise RemoteSecretError(f"{ref}: no secrets phase in this run")
            try:
                return self.secrets(ref)
            except KeyError:
                raise RemoteSecretError(f"secret {ref} (exported by another stack) does not exist "
                                        "or is not readable with this run's credentials") from None
        target = parse_handle(ref)
        stack = target["stack"]
        try:
            if "export" in target:
                exports = self.p.exports(stack)
                item = exports.get(target["export"])
                if item is None:
                    raise RemoteSecretError(f"{ref}: stack {stack} has no export {target['export']}")
                definition = item.get("definition") if isinstance(item, Mapping) else item
                return _Evaluator(self.p, mode="plain", resolver=self, depth=depth).value(stack, definition)
            stored, leaf, real_stack, real_address = self.p.attribute(stack, target["address"], target["path"])
            return self.plain(real_stack, real_address, leaf, stored, depth=depth)
        except ResolveFailed as exc:
            raise RemoteSecretError(f"{ref}: {exc}") from None

    def plain(self, stack: str, address: str, leaf: list[Any], stored: Any, *, depth: int) -> Any:
        """The plaintext of a stored row value (``leaf`` = [column, *path])."""
        if isinstance(stored, list):
            return [self.plain(stack, address, [*leaf, i], v, depth=depth) for i, v in enumerate(stored)]
        if not isinstance(stored, Mapping):
            return stored
        tag = stored.get("$t")
        if tag is None:
            return {k: self.plain(stack, address, [*leaf, k], v, depth=depth) for k, v in stored.items()}
        if tag == "enc":
            if self.keys is None:
                raise RemoteSecretError(f"{stack}/{address}: a generated secret needs the store keys (secrets phase)")
            try:
                return self.keys.decrypt(stack, [self.store_id, stack, address, list(leaf)], stored)
            except Exception as exc:  # noqa: BLE001 - KMS denial, missing key: refused with the cause
                raise RemoteSecretError(f"{stack}/{address}: cannot decrypt a generated secret of stack {stack} "
                                        f"(decrypt rights on its key are needed): {exc}") from None
        if tag == "hmac":
            if stored.get("ref"):
                return self.secret(stored["ref"], depth=depth + 1)
            source = stored.get("from")
            if isinstance(source, Mapping):
                src_stack, src_address, row = self.p.row(stack, source["address"])
                src_leaf = list(source["path"])
                value = _get(row.data, src_leaf)
                if value is _MISSING:
                    raise RemoteSecretError(f"{src_stack}/{src_address} has no value at {src_leaf}")
                return self.plain(src_stack, src_address, src_leaf, value, depth=depth)
            raise RemoteSecretError(f"{stack}/{address} {leaf[1:]}: a value derived from secrets cannot be "
                                    "re-created in another stack; export the source secret instead")
        if tag == "secret":
            return self.secret(stored["ref"], depth=depth + 1)
        return stored


# --------------------------------------------------------------------------- planner help


def output_sensitive(value: Any, nodes: Mapping[str, Mapping[str, Any]], entries: Mapping[str, Mapping[str, Any]],
                     resolved: Any = None) -> bool:
    """15 § Sensitivity of an export definition: a secret ref, a ref to a
    sensitive attribute (registry or program mark), or a resolved value that
    is an HMAC / encrypted field."""
    if _has_sensitive(resolved):
        return True

    def walk(v: Any) -> bool:
        if isinstance(v, list):
            return any(walk(x) for x in v)
        if not isinstance(v, Mapping):
            return False
        tag = v.get("$t")
        if tag == "secret":
            return True
        if tag == "ref":
            path = list(v.get("path") or [])
            if not path:
                return False
            if registry_covers(entries.get(v["address"]) or {}, path):  # at any depth (◆ DX audit E1)
                return True
            marks = (nodes.get(v["address"]) or {}).get("sensitive_paths") or []
            # a mark on the path or below it (a ref to a map holding a marked value)
            return any(list(m[:len(path)]) == path[:len(m)] for m in marks if m)
        if tag == "lit":
            return False
        return any(walk(x) for x in v.values())

    return walk(value)


# --------------------------------------------------------------------------- publish (executor)


def _now() -> str:
    return _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def exports_changed_since_plan(changes: list[Mapping[str, Any]], current: Mapping[str, Any]
                               ) -> list[dict[str, Any]]:
    """The planned export changes whose export no longer is what the plan
    saw (its ``before``; absent for an addition): another apply changed it
    since (16; correctness review 2026-12-18). Applying the change on top
    would silently undo that apply."""
    from buldoz_core import digest

    stale = []
    for change in changes:
        entry = current.get(change["name"])
        now = entry.get("definition") if isinstance(entry, Mapping) and "definition" in entry else entry
        if change["change"] == "added":
            same = entry is None
        else:
            same = entry is not None and digest(now) == digest(change.get("before"))
        if not same:
            stale.append({"kind": "export", "name": change["name"], "change": change["change"]})
    return stale


def publish(executor: Any, plan: Mapping[str, Any], result: Any) -> None:
    """End of an apply, under the run's leases (16, 03): the export set when
    the plan changes it (whole-stack lease only) and this stack's readers
    entries (pointers only). Failures become summary warnings: they never undo
    what the run did."""
    store, stack, run_id = executor.store, executor.stack, executor.run_id
    warnings = result.warnings
    changes = plan.get("exports") or []
    if changes:
        if list(plan.get("subtrees") or [""]) != [""]:
            warnings.append({"message": "exports not written: they need a whole-stack apply (no --target)"})
        elif result.status != "finished":
            warnings.append({"message": "exports not written: the run did not finish"})
        else:
            try:
                current, version = store.get_exports(stack)
                stale = exports_changed_since_plan(changes, current)
                if stale:
                    raise Conflict("changed since plan: " + ", ".join(c["name"] for c in stale))
                new = dict(current)
                for change in changes:
                    if change["change"] == "removed":
                        new.pop(change["name"], None)
                    else:
                        new[change["name"]] = {"definition": change["after"], "sensitive": bool(change["sensitive"]),
                                               "run": run_id}
                store.put_exports(stack, new, version, executor._fence(""))
                result.exports = [{"name": c["name"], "change": c["change"]} for c in changes]
            except (Conflict, Exception) as exc:  # noqa: BLE001 - reported, the run stands
                warnings.append({"message": f"exports not written: {exc}"})
    if result.status == "stale":
        return
    try:
        at = _now()
        by_producer: dict[str, list[dict[str, Any]]] = {}
        for read in plan.get("stack_reads") or []:
            entry = {"target": read["target"], "run": run_id, "at": at}
            if entry["target"] not in {e["target"] for e in by_producer.get(read["stack"], [])}:
                by_producer.setdefault(read["stack"], []).append(entry)
        for producer in sorted(set(store.list_stacks()) | set(by_producer)):
            if producer == stack:
                continue
            entries = by_producer.get(producer, [])
            if entries or stack in store.list_readers(producer):
                store.put_readers(producer, stack, sorted(entries, key=lambda e: e["target"]))
    except Exception as exc:  # noqa: BLE001 - the readers table is a cache (03)
        warnings.append({"message": f"readers not recorded: {exc}"})


def needs_bookkeeping(plan: Mapping[str, Any], store: Any) -> bool:
    """A plan without actions still runs the executor (lease + run record) when
    it changes exports or this stack's readers entries."""
    if plan.get("exports"):
        return True
    stack = plan["stack"]
    want: dict[str, set[str]] = {}
    for read in plan.get("stack_reads") or []:
        want.setdefault(read["stack"], set()).add(read["target"])
    for producer in set(store.list_stacks()) | set(want):
        if producer == stack:
            continue
        have = {e.get("target") for e in store.list_readers(producer).get(stack, [])}
        if have != want.get(producer, set()):
            return True
    return False


# --------------------------------------------------------------------------- commands (13)


def output_values(view: Any, stack: str, *, bundles: Mapping[str, Any], store_id: str, keys: Any = None,
                  reveal: bool = False, secrets: Mapping[str, Any] | None = None,
                  name: str | None = None) -> dict[str, Any]:
    """``bdz output [name] [--reveal]``: export values evaluated now;
    sensitive ones are ``"(sensitive)"`` unless ``reveal`` (secrets phase:
    given secrets through ``secrets``, generated ones with ``keys``)."""
    producer = _Producer(view, bundles, None)
    exports = producer.exports(stack)
    names = [name] if name is not None else sorted(exports)
    resolver = RemoteSecrets(store=view, bundles=bundles, store_id=store_id, consumer=stack, keys=keys,
                             secrets=(lambda ref: dict(secrets or {})[ref]))
    out: dict[str, Any] = {}
    for item_name in names:
        item = exports.get(item_name)
        if item is None:
            raise ResolveFailed(f"stack {stack} has no export {item_name}")
        definition = item.get("definition") if isinstance(item, Mapping) else item
        value = _Evaluator(producer, mode="synth").value(stack, definition)
        if (isinstance(item, Mapping) and item.get("sensitive")) or _has_sensitive(value):
            out[item_name] = resolver(f"buldoz-export:{stack}/{item_name}") if reveal else "(sensitive)"
        else:
            out[item_name] = value
    return out


def readers_of(view: Any, stack: str) -> list[dict[str, Any]]:
    """``bdz state readers -s <stack>``: who reads what (pointers only)."""
    out = []
    for consumer, entries in sorted(view.list_readers(stack).items()):
        for entry in entries:
            out.append({"consumer": consumer, **dict(entry)})
    return out


def prune_readers(store: Any, stack: str) -> list[str]:
    """``bdz state readers --prune``: drop entries of consumer stacks that no
    longer exist in the store. Returns the pruned consumers."""
    alive = set(store.list_stacks())
    pruned = []
    for consumer in sorted(store.list_readers(stack)):
        if consumer not in alive:
            store.put_readers(stack, consumer, [])
            pruned.append(consumer)
    return pruned
