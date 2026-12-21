"""Function calls in the IR: the ``fn`` value (01 § Values, 20 § IR: the call
node), its validation at resolve and its evaluation at plan time
(20 § Evaluation at plan time).

- ``calls(value, path)`` walks a value for its ``fn`` nodes (nested ones
  included), the way resolve walks for refs.
- ``check_call`` is the Registry-layer check of one call (resolve.py): the
  ref pins in the namespace's bundle, the arity matches, literal arguments
  validate against their parameter schemas, no argument is sensitive.
- ``Functions`` evaluates pinned calls whose arguments are known, memoized
  by argument hash ``sha256(JCS([<pinned fn ref>, args]))``: each distinct
  call runs once per run, errors included (a refusal is a result too).
  Built-in ``buldoz::`` functions run in-engine (``builtin_functions``);
  provider functions go through the provider's ``CallFunctions`` from
  build-order step FN3 and are refused here until then.
- ``semantic_hash`` is the IR's semantic hash with the call-site
  ``origin`` of every ``fn`` value removed too (01 § Document envelope).

Zero cost without calls: nothing here runs for an IR that holds no ``fn``
value except one ``json.dumps`` scan in ``semantic_hash`` (~2.5 ms for
1,000 resources).
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator, Mapping
from functools import cache
from importlib import resources
from pathlib import Path as FsPath
from typing import Any

from buldoz_core import digest
from buldoz_core.ir import semantic_hash as _semantic_hash
from buldoz_core.jcs import CanonicalizationError
from buldoz_core.registry import Bundle, RegistryError
from buldoz_core.schema import Validator

from .function_entries import BUILTIN_NS, FN_REF, function_entry, function_refs

__all__ = ["FunctionFailed", "Functions", "builtin_bundle", "calls", "check_call", "has_calls", "pin_function",
           "semantic_hash"]

Path = tuple[str | int, ...]


class FunctionFailed(ValueError):
    """A call that cannot give a value: a catalog or provider refusal, an
    argument or a result failing its schema. Deterministic: never retried."""


@cache
def _builtin_dir() -> FsPath:
    return FsPath(str(resources.files("buldoz_engine").joinpath("builtin_registry")))


@cache
def builtin_bundle() -> Bundle:
    """The built-in ``buldoz`` functions bundle, shipped in the engine
    (built from docs/specs/m0/builtin-functions/; a test keeps them equal)."""
    return Bundle.open(_builtin_dir())


# --------------------------------------------------------------------------- walking


def calls(value: Any, path: Path) -> Iterator[tuple[Path, Mapping[str, Any]]]:
    """Every ``fn`` node in ``value``, outer calls before the calls in their args."""
    if isinstance(value, Mapping):
        tag = value.get("$t")
        if tag == "lit":
            return
        if tag == "fn":
            yield path, value
            for i, arg in enumerate(value.get("args") or []):
                yield from calls(arg, path + ("args", i))
            return
        for k, v in value.items():
            yield from calls(v, path + (k,))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from calls(v, path + (i,))


def has_calls(value: Any) -> bool:
    """Does ``value`` hold an ``fn`` node (outside ``lit``)? One iterative scan."""
    stack = [value]
    while stack:
        item = stack.pop()
        if type(item) is dict:
            tag = item.get("$t")
            if tag == "fn":
                return True
            if tag != "lit":
                stack.extend(item.values())
        elif type(item) is list:
            stack.extend(item)
        elif isinstance(item, Mapping):
            if item.get("$t") == "fn":
                return True
            if item.get("$t") != "lit":
                stack.extend(item.values())
    return False


def semantic_hash(ir: Mapping[str, Any]) -> str:
    """01 § Document envelope: the hash without ``program``, ``diagnostics``
    and every ``origin`` — nodes' (buldoz_core) and ``fn`` values' (here)."""
    try:  # one C-speed serialization: no call node can hide from it (a match inside a lit only costs the walk)
        maybe = '"$t": "fn"' in json.dumps(ir, ensure_ascii=False, check_circular=False)
    except (TypeError, ValueError, RecursionError):
        maybe = has_calls(ir)
    if not maybe:
        return _semantic_hash(dict(ir))
    stripped = copy.deepcopy(dict(ir))
    _strip_origins(stripped)
    return _semantic_hash(stripped)


def _strip_origins(value: Any) -> None:
    if isinstance(value, dict):
        tag = value.get("$t")
        if tag == "lit":
            return
        if tag == "fn":
            value.pop("origin", None)
        for v in value.values():
            _strip_origins(v)
    elif isinstance(value, list):
        for v in value:
            _strip_origins(v)


# --------------------------------------------------------------------------- resolve


def pin_function(ref: str, bundle: Bundle) -> tuple[str | None, str | None]:
    """(pinned ref, error code) of a function ref in its bundle, by the
    type-ref rule (20 § Reference grammar): an index key pins to itself; an
    unversioned ref to its only ``@<v>`` key, else ``manifest.defaults``."""
    if ref in bundle.index:
        return ref, None
    if "@" in ref:
        return None, "ir.unknown_function"
    candidates = [r for r in function_refs(bundle.index) if r.startswith(ref + "@")]
    if len(candidates) == 1:
        return candidates[0], None
    if not candidates:
        return None, "ir.unknown_function"
    default = (bundle.manifest.get("defaults") or {}).get(ref)
    if default in candidates:
        return default, None
    return None, "ir.fn_version_ambiguous"


def _literal(value: Any) -> tuple[bool, Any]:
    """(is it a literal, its plain value): no ``$t`` at any depth, ``lit`` unwrapped."""
    if isinstance(value, Mapping):
        tag = value.get("$t")
        if tag == "lit":
            return True, value.get("v")
        if tag is not None:
            return False, None
        out = {}
        for k, v in value.items():
            ok, plain = _literal(v)
            if not ok:
                return False, None
            out[k] = plain
        return True, out
    if isinstance(value, list):
        out_list = []
        for v in value:
            ok, plain = _literal(v)
            if not ok:
                return False, None
            out_list.append(plain)
        return True, out_list
    return True, value


def param_for(entry: Mapping[str, Any], i: int) -> Mapping[str, Any] | None:
    params = entry.get("params") or []
    if i < len(params):
        return params[i]
    if params and params[-1].get("variadic"):
        return params[-1]
    return None


def arity_error(entry: Mapping[str, Any], n: int) -> str | None:
    params = entry.get("params") or []
    variadic = bool(params) and bool(params[-1].get("variadic"))
    fixed = len(params) - 1 if variadic else len(params)
    if n == fixed or (variadic and n > fixed):
        return None
    names = ", ".join(p["name"] + ("..." if p.get("variadic") else "") for p in params)
    expected = f"at least {fixed}" if variadic else str(fixed)
    return f"{entry['function']}({names}) takes {expected} argument{'s' if expected != '1' else ''}, {n} given"


@cache
def _validator_for(schema_json: str) -> Validator:
    return Validator(json.loads(schema_json))


def schema_error(schema: Mapping[str, Any], value: Any) -> str | None:
    """The first error of ``value`` against a function entry's value schema, or None."""
    if not schema:
        return None
    for error in _validator_for(json.dumps(schema, sort_keys=True)).iter_errors(value):
        where = "".join(f"[{p!r}]" for p in error.absolute_path)
        return f"{where} {error.message}".strip()
    return None


def check_call(node: Mapping[str, Any], entry: Mapping[str, Any],
               sensitive: Any) -> Iterator[tuple[str, str, Path]]:
    """The Registry-layer checks of one call against its pinned entry:
    ``(code, message, path relative to the node)``. ``sensitive(value)``
    says whether an argument is (or holds) a sensitive value."""
    args = node.get("args") or []
    ref = entry["function"]
    error = arity_error(entry, len(args))
    if error:
        yield "ir.fn_arity", error, ("args",)
    for i, arg in enumerate(args):
        param = param_for(entry, i)
        if param is None:
            continue
        reason = sensitive(arg)
        if reason:
            yield ("ir.fn_sensitive_arg", f"{ref}: argument {param['name']!r} is sensitive ({reason}); a function "
                   "result would be a plan-visible derivative of a secret (20 § Sensitivity)", ("args", i))
            continue
        ok, plain = _literal(arg)
        if ok:
            problem = schema_error(param["schema"], plain)
            if problem:
                yield "ir.fn_arg_type", f"{ref}: argument {param['name']!r}: {problem}", ("args", i)


# --------------------------------------------------------------------------- evaluation


class Functions:
    """Plan-time evaluation of pinned calls (20 § Evaluation at plan time).

    ``registries``: the run's bundles by namespace (provider functions'
    entries); the built-in bundle serves ``buldoz``. ``implementations``
    counts the implementations actually run (built-in invocations), the
    memo's measure. ``deferred``: calls an unknown argument kept for apply
    (``(address, path, ref, origin)``), which the planner refuses until
    late binding lands (build-order step FN4)."""

    def __init__(self, registries: Mapping[str, Bundle] | None = None):
        self.registries = dict(registries or {})
        self._memo: dict[str, tuple[bool, Any]] = {}
        self.implementations = 0
        self.deferred: list[tuple[str, Path, str, Any]] = []

    def bundle(self, ns: str) -> Bundle | None:
        """The namespace's bundle; ``buldoz``: the engine's own (``[registries]``
        refuses the key, so only a test hands another one)."""
        return self.registries.get(ns) or (builtin_bundle() if ns == BUILTIN_NS else None)

    def entry(self, ref: str) -> Mapping[str, Any]:
        bundle = self.bundle(ref.split("::", 1)[0])
        if bundle is None:
            raise FunctionFailed(f"no registry bundle for namespace {ref.split('::', 1)[0]!r}")
        try:
            return function_entry(bundle, ref)
        except RegistryError as exc:
            raise FunctionFailed(str(exc)) from None

    def call(self, ref: str, args: list[Any]) -> Any:
        """The result of ``ref`` over plain JSON ``args`` (memoized), or ``FunctionFailed``."""
        try:
            key = digest([ref, args])
        except CanonicalizationError:  # not I-JSON (a lone surrogate): refused by _evaluate, naming the argument
            key = None
        hit = self._memo.get(key) if key else None
        if hit is None:
            try:
                hit = (True, self._evaluate(ref, args))
            except FunctionFailed as exc:
                hit = (False, str(exc))
            if key:
                self._memo[key] = hit
        ok, value = hit
        if not ok:
            raise FunctionFailed(value)
        return copy.deepcopy(value)

    def _evaluate(self, ref: str, args: list[Any]) -> Any:
        entry = self.entry(ref)
        error = arity_error(entry, len(args))
        if error:
            raise FunctionFailed(error)
        from .builtin_functions import CATALOG, CatalogError, ijson_problem  # first call: imports yaml

        for i, arg in enumerate(args):
            param = param_for(entry, i)
            problem = ijson_problem(arg) or schema_error(param["schema"], arg)  # 20 § Catalog: I-JSON throughout
            if problem:
                raise FunctionFailed(f"argument {param['name']!r}: {problem}")

        ns = FN_REF.match(ref)["ns"]
        if ns != BUILTIN_NS:
            raise FunctionFailed("provider functions are evaluated by their provider (CallFunctions), build-order "
                                 "step FN3; this engine evaluates the built-in buldoz:: functions only")
        implementation = CATALOG.get(ref)
        if implementation is None:  # a bundle (plan file) from a newer engine
            name = ref.split("@", 1)[0]
            mine = sorted(r for r in CATALOG if r.split("@", 1)[0] == name)
            raise FunctionFailed(f"this engine does not implement {ref} (it implements "
                                 f"{', '.join(mine) or 'no version of it'})")
        self.implementations += 1
        try:
            result = implementation(*args)
        except CatalogError as exc:
            raise FunctionFailed(str(exc)) from None
        problem = schema_error(entry["return"]["schema"], result)
        if problem:
            raise FunctionFailed(f"the result fails the return schema: {problem}")
        return result
