"""``Output.apply`` (12 § A4): run on values known at plan, trace otherwise.

1. **Known at plan → run for real.** An input is known when it is a literal,
   a known ``Output``, a reference to a property this program set literally,
   or a reference the engine answers through the ``known`` RPC (derived
   values, autonames, unchanged attributes of existing rows). Each engine
   answer is recorded in ``known_reads`` (``value_hash`` = digest of the
   value), exactly as the engine records it, so the emitted IR passes the
   engine's cross-check.
2. **Not known → trace.** ``fn`` runs once with a token in place of each
   unknown input. A result that carries every such token intact becomes an
   ``interp``/``ref``/structure. A result where a token was inspected
   (exception inside ``fn``, mangled or missing token) is an error naming
   ``cel()`` and the two-apply way out.

``fn`` runs at most once per synth for a given function and inputs.
"""

from __future__ import annotations

import json
from typing import Any

from ._program import BuldozError, program
from .output import Output, to_ir

__all__ = ["apply", "resolve_known"]

HINT = (
    "use cel(...) for an expression the engine evaluates later, or split the change over two applies so "
    "the value is known at plan (12 § A4)"
)


def apply(output: Output, fn: Any) -> Output:
    from .origin import capture

    origin = capture(2)[0]
    inputs = output._inputs if output._inputs is not None else output
    combined = output._inputs is not None
    sensitive = output._sensitive

    key = (id(fn), _inputs_key(inputs))
    cached = program().apply_cache.get(key)
    if cached is not None and cached[0] is fn:
        return cached[1]

    ok, resolved = _resolve_all(inputs)
    if ok:  # everything known: run for real
        try:
            result = fn(resolved)
        except BuldozError:
            raise
        out = Output.from_input(result)
        if sensitive and not out._sensitive:
            out = Output(out._value, known=out._known, sensitive=True, inputs=out._inputs)
    else:
        out = _trace(fn, inputs, combined, sensitive, origin)
    program().apply_cache[key] = (fn, out)
    return out


# ---------------------------------------------------------------------------- known values


def _resolve_all(inputs: Any) -> tuple[bool, Any]:
    """(True, plain value) if every part of ``inputs`` is known at plan."""
    sentinel = object()

    def one(value: Any) -> Any:
        if isinstance(value, Output):
            if value._inputs is not None:
                return walk(value._inputs)
            if value._known:
                return value._value
            known, plain = resolve_known(value._value)
            return plain if known else sentinel
        return value

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            out = {}
            for k, v in value.items():
                item = one(v)
                if item is sentinel:
                    return sentinel
                out[k] = item
            return out
        if isinstance(value, list):
            out_list = []
            for v in value:
                item = one(v)
                if item is sentinel:
                    return sentinel
                out_list.append(item)
            return out_list
        return one(value)

    result = walk(inputs)
    return (False, None) if result is sentinel else (True, result)


def resolve_known(ir: Any) -> tuple[bool, Any]:
    """(known?, value) of an IR value, asking the engine for references."""
    if not isinstance(ir, dict):
        if isinstance(ir, list):
            parts = [resolve_known(v) for v in ir]
            return (all(k for k, _ in parts), [v for _, v in parts])
        return True, ir
    tag = ir.get("$t")
    if tag is None:
        parts = {k: resolve_known(v) for k, v in ir.items()}
        return all(k for k, _ in parts.values()), {k: v for k, (_, v) in parts.items()}
    if tag == "lit":
        return True, ir["v"]
    if tag == "ref":
        return _resolve_ref(ir["address"], list(ir["path"]))
    if tag == "interp":
        pieces = []
        for part in ir["parts"]:
            known, value = resolve_known(part) if not isinstance(part, str) else (True, part)
            if not known:
                return False, None
            pieces.append(value if isinstance(value, str) else json.dumps(value))
        return True, "".join(pieces)
    # cel (engine-evaluated), secret (never given to user code), nonsensitive, autoname: unknown here.
    return False, None


def _resolve_ref(address: str, path: list[Any]) -> tuple[bool, Any]:
    state = program()
    cache_key = (address, tuple(path))
    if cache_key in state.known_cache:
        return state.known_cache[cache_key]
    resource = state.resources.get(address)
    if resource is None:
        return False, None
    # A property this program set literally is known without asking anyone.
    if path:
        node_value: Any = resource._node.get("properties", {})
        found = True
        for part in path:
            if isinstance(node_value, dict) and "$t" not in node_value and part in node_value:
                node_value = node_value[part]
            elif isinstance(node_value, list) and isinstance(part, int) and part < len(node_value):
                node_value = node_value[part]
            else:
                found = False
                break
        if found and not _has_tag(node_value):
            state.known_cache[cache_key] = (True, node_value)
            return True, node_value
    answer = _ask_engine(address, path, resource._node)
    state.known_cache[cache_key] = answer
    return answer


def _has_tag(value: Any) -> bool:
    if isinstance(value, dict):
        return "$t" in value or any(_has_tag(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_tag(v) for v in value)
    return False


def _ask_engine(address: str, path: list[Any], node: dict[str, Any]) -> tuple[bool, Any]:
    """06 ``known``: ``{address, path, node}`` — ``node`` is the IR node so far
    (desired properties for derived values and autonames)."""
    from buldoz_core.hashing import digest

    from .synth import runtime

    answer = runtime.call("known", {"address": address, "path": path, "node": node})
    if not isinstance(answer, dict) or "value" not in answer:
        return False, None
    program().known_reads.append({"address": address, "path": path, "value_hash": digest(answer["value"])})
    return True, answer["value"]


# ---------------------------------------------------------------------------- tracing


def _trace(fn: Any, inputs: Any, combined: bool, sensitive: bool, origin: Any) -> Output:
    unknown: list[Output] = []

    def placeholder(value: Any) -> Any:
        if isinstance(value, Output):
            if value._inputs is not None:
                return materialize(value._inputs)
            if value._known:
                return value._value
            known, plain = resolve_known(value._value)
            if known:
                return plain
            unknown.append(value)
            return value._token()
        return value

    def materialize(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: placeholder(v) for k, v in value.items()}
        if isinstance(value, list):
            return [placeholder(v) for v in value]
        return placeholder(value)

    args = materialize(inputs)
    try:
        result = fn(args)
    except BuldozError:
        raise
    except Exception as exc:  # noqa: BLE001 - the function inspected a placeholder
        raise BuldozError(
            f"apply(): the function failed on a value unknown at synth ({type(exc).__name__}: {exc}); "
            f"it inspects the value instead of only building text or structure — {HINT}",
            origin,
        ) from None
    try:
        ir = to_ir(result, ("apply",))  # splits tokens; a damaged token raises here
    except BuldozError as exc:
        raise BuldozError(f"apply(): {exc} — {HINT}", origin) from None
    for output in unknown:  # every unknown input must reach the result intact
        if not all(_contains(ir, piece) for piece in _pieces(output._value)):
            raise BuldozError(
                "apply(): the function inspected a value unknown at synth (its result does not carry it "
                f"intact: compared, measured, parsed or dropped) — {HINT}",
                origin,
            )
    if not _has_tag(ir):
        return Output(ir, known=True, sensitive=sensitive)
    return Output(ir, known=False, sensitive=sensitive)


def _pieces(ir: Any) -> list[Any]:
    """What a re-parsed token leaves in the result: the value itself, or the
    non-text parts of an ``interp`` (they are spliced into the enclosing one)."""
    from .output import _strip_private

    ir = _strip_private(ir)
    if isinstance(ir, dict) and ir.get("$t") == "interp":
        return [p for p in ir["parts"] if not isinstance(p, str)] or [ir]
    return [ir]


def _contains(haystack: Any, needle: Any) -> bool:
    if haystack == needle:
        return True
    if isinstance(haystack, dict):
        return any(_contains(v, needle) for v in haystack.values())
    if isinstance(haystack, list):
        return any(_contains(v, needle) for v in haystack)
    return False


def _inputs_key(inputs: Any) -> str:
    try:
        return json.dumps(to_ir(inputs), sort_keys=True, ensure_ascii=False)
    except BuldozError:
        return repr(id(inputs))
