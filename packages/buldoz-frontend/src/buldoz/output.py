"""``Output``: the Python face of IR refs and known values (12 § A3, § B3).

An ``Output`` holds an IR value (01 § Values) that is *unknown* at synth
(``ref``, ``interp``, ``cel``, ``secret``) or *known* (a literal). Combining:

- ``a + b`` with an Output → ``interp`` directly (no token);
- f-strings, ``str()``, ``format``, ``%`` → a **token** in the string, turned
  back into an ``interp`` when the value is converted to IR (``to_ir``);
- indexing / attribute access → a longer ``ref`` path (lifting);
- ``bool``/``==``/``int``/``len``/iteration of an unknown Output →
  ``UnknownAtSynth``; on a known Output they act on the value.

Token format (12 § A3)::

    U+E000 "bdz:" index ":" check U+E001     check = HMAC-SHA256(run_key, index)[:4] hex
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from typing import Any

from ._program import BuldozError, UnknownAtSynth, program

__all__ = ["Output", "cel", "nonsensitive", "secret_ref", "to_ir", "TOKEN_RE"]

START, END = "", ""
TOKEN_RE = re.compile("bdz:(\\d+):([0-9a-f]{8})")
_BARE_RE = re.compile(r"bdz:\d+:[0-9a-f]{8}")


def _check(index: int) -> str:
    return hmac.new(program().run_key, str(index).encode(), hashlib.sha256).hexdigest()[:8]


class Output:
    """A value from the infrastructure graph (12 § B3)."""

    __slots__ = ("_value", "_known", "_sensitive", "_inputs")

    def __init__(self, value: Any, *, known: bool, sensitive: bool = False, inputs: Any = None):
        self._value = value  # an IR value (tagged dict) when unknown, a Python literal when known
        self._known = known
        self._sensitive = sensitive
        self._inputs = inputs  # Output.all(): the combined inputs (list or dict), else None

    # ------------------------------------------------------------------ constructors

    @staticmethod
    def from_input(value: Any) -> Output:
        if isinstance(value, Output):
            return value
        return Output(value, known=True)

    @staticmethod
    def secret(value: Any) -> Output:
        """Mark a value sensitive (15 § Sensitivity); the IR carries the mark on
        the resource's ``sensitive_paths`` where it is used."""
        out = Output.from_input(value)
        return Output(out._value, known=out._known, sensitive=True)

    @staticmethod
    def unsecret(value: Any) -> Output:
        """Explicit removal of the mark: ``{"$t": "nonsensitive"}`` in the IR,
        listed in the plan with its origin (15)."""
        out = Output.from_input(value)
        return Output({"$t": "nonsensitive", "v": to_ir(out)}, known=False, sensitive=False)

    @staticmethod
    def concat(*parts: Any) -> Output:
        return _interp([_as_part(p) for p in parts])

    @staticmethod
    def format(template: str, *args: Any, **kwargs: Any) -> Output:
        return Output._from_text(template.format(*args, **kwargs))

    @staticmethod
    def json_dumps(obj: Any, **kwargs: Any) -> Output:
        """``json.dumps`` where Outputs become tokens (re-parsed into ``interp``)."""

        def default(o: Any) -> Any:
            if isinstance(o, Output):
                return o._known_or_token_for_json()
            raise TypeError(f"{type(o).__name__} is not JSON serializable")

        # ensure_ascii=False: the token sentinels are private-use characters that
        # json would otherwise escape (and so mangle).
        text = json.dumps(obj, default=default, sort_keys=kwargs.pop("sort_keys", True),
                          ensure_ascii=kwargs.pop("ensure_ascii", False), **kwargs)
        # A token inside a JSON string literal is plain text: keep it, to_ir() splits it.
        return Output._from_text(text)

    @staticmethod
    def all(*outputs: Any, **named: Any) -> Output:
        """Combine values: ``Output.all(a, b).apply(lambda args: …)`` (a list) or
        ``Output.all(a=x, b=y).apply(lambda d: …)`` (a dict), as in Pulumi."""
        if outputs and named:
            raise BuldozError("Output.all takes positional or keyword values, not both")
        inputs: Any = dict(named) if named else list(outputs)
        values = inputs.values() if isinstance(inputs, dict) else inputs
        known = all(not isinstance(v, Output) or v._known for v in values)
        sensitive = any(isinstance(v, Output) and v._sensitive for v in values)
        if known:
            plain = ({k: (v._value if isinstance(v, Output) else v) for k, v in inputs.items()}
                     if isinstance(inputs, dict) else [v._value if isinstance(v, Output) else v for v in inputs])
            return Output(plain, known=True, sensitive=sensitive, inputs=inputs)
        return Output(None, known=False, sensitive=sensitive, inputs=inputs)

    @staticmethod
    def _from_text(text: str) -> Output:
        if TOKEN_RE.search(text) is None:
            return Output(text, known=True)
        return Output(_split_tokens(text, ()), known=False)

    # ------------------------------------------------------------------ deferred functions

    def apply(self, fn: Any) -> Output:
        """Run ``fn`` on the value (12 § A4): for real when it is known at plan
        (a literal, or answered by the engine's ``known``), traced with tokens
        otherwise. See ``buldoz.apply``."""
        from .apply import apply

        return apply(self, fn)

    # ------------------------------------------------------------------ lifting

    def __getitem__(self, key: Any) -> Output:
        if self._known:
            return Output(self._value[key], known=True, sensitive=self._sensitive)
        value = self._value
        if isinstance(value, dict) and value.get("$t") == "ref":
            return Output({**value, "path": [*value["path"], key]}, known=False, sensitive=self._sensitive)
        raise BuldozError("only resource attributes can be indexed at synth; use cel() for computed values")

    def __getattr__(self, name: str) -> Output:
        if name.startswith("_"):
            raise AttributeError(name)
        resolver = _attribute_resolver(self._value)
        if resolver is not None:
            return self[resolver(self._value["path"], name)]
        return self[name]

    # ------------------------------------------------------------------ combining

    def __add__(self, other: Any) -> Output:
        if self._known and not isinstance(other, Output):
            return Output.from_input(self._value + other)
        return _interp([_as_part(self), _as_part(other)])

    def __radd__(self, other: Any) -> Output:
        if self._known and not isinstance(other, Output):
            return Output.from_input(other + self._value)
        return _interp([_as_part(other), _as_part(self)])

    def __str__(self) -> str:
        if self._known:
            return str(self._value)
        return self._token()

    def __format__(self, spec: str) -> str:
        if self._known:
            return format(self._value, spec)
        if spec:
            raise UnknownAtSynth("an unknown Output cannot be formatted with a format spec")
        return self._token()

    def __repr__(self) -> str:
        return f"Output({'known ' if self._known else ''}{self._value!r})"

    # ------------------------------------------------------------------ inspection

    def _refuse(self, what: str) -> Any:
        raise UnknownAtSynth(
            f"{what} of a value only known at apply ({_describe(self._value)}); "
            "use cel() for a lazy expression (12 § B3)",
            _origin(),
        )

    def __bool__(self) -> bool:
        return bool(self._value) if self._known else self._refuse("truth value")

    def __eq__(self, other: object) -> bool:  # type: ignore[override]
        if self._known:
            return self._value == (other._value if isinstance(other, Output) and other._known else other)
        return self._refuse("comparison")

    def __ne__(self, other: object) -> bool:  # type: ignore[override]
        return not self.__eq__(other)

    __hash__ = object.__hash__  # identity: Outputs can live in sets and dict values

    def __int__(self) -> int:
        return int(self._value) if self._known else self._refuse("int()")

    def __float__(self) -> float:
        return float(self._value) if self._known else self._refuse("float()")

    def __len__(self) -> int:
        return len(self._value) if self._known else self._refuse("len()")

    def __iter__(self):
        if self._known:
            return iter(self._value)
        return self._refuse("iteration")

    def __contains__(self, item: Any) -> bool:
        return item in self._value if self._known else self._refuse("'in'")

    # ------------------------------------------------------------------ tokens

    def _token(self) -> str:
        state = program()
        index = len(state.tokens)
        state.tokens.append(self)
        return f"{START}bdz:{index}:{_check(index)}{END}"

    def _known_or_token_for_json(self) -> Any:
        return self._value if self._known else self._token()


def _attribute_resolver(value: Any):
    """Attribute access on a resource attribute: ``(path, snake) -> registry
    name``, attached by resource.py as the private ``_names`` key of the ref."""
    if isinstance(value, dict) and value.get("$t") == "ref":
        hook = value.get("_names")
        return hook
    return None


def _describe(value: Any) -> str:
    if isinstance(value, dict) and value.get("$t") == "ref":
        return f"{value['address']}.{'.'.join(str(p) for p in value['path']) or '<identifier>'}"
    if isinstance(value, dict):
        return f"a {value.get('$t')} expression"
    return "a computed value"


def _origin() -> dict[str, Any] | None:
    from .origin import capture

    return capture()[0]


def _as_part(value: Any) -> Any:
    if isinstance(value, Output):
        return value._value if value._known else value
    return value


def _interp(parts: list[Any]) -> Output:
    flat: list[Any] = []
    for part in parts:
        if isinstance(part, Output):
            ir = part._value
            if isinstance(ir, dict) and ir.get("$t") == "interp":
                flat.extend(ir["parts"])
            else:
                flat.append(ir)
        elif isinstance(part, str):
            flat.append(part)
        else:
            flat.append(str(part) if not isinstance(part, bool) else ("true" if part else "false"))
    merged: list[Any] = []
    for part in flat:
        if isinstance(part, str) and merged and isinstance(merged[-1], str):
            merged[-1] += part
        elif part != "":
            merged.append(part)
    if all(isinstance(p, str) for p in merged):
        return Output("".join(merged), known=True)
    sensitive = any(isinstance(p, Output) and p._sensitive for p in parts)
    return Output({"$t": "interp", "parts": merged}, known=False, sensitive=sensitive)


def _split_tokens(text: str, path: tuple) -> Any:
    """Split a string carrying tokens into an IR value (12 § A3)."""
    tokens = program().tokens
    parts: list[Any] = []
    position = 0
    for match in TOKEN_RE.finditer(text):
        index, check = int(match[1]), match[2]
        if index >= len(tokens) or check != _check(index):
            raise _mangled(path)
        if match.start() > position:
            parts.append(text[position:match.start()])
        out = tokens[index]
        ir = out._value if not out._known else str(out._value)
        if isinstance(ir, dict) and ir.get("$t") == "interp":
            parts.extend(ir["parts"])
        else:
            parts.append(ir)
        position = match.end()
    rest = text[position:]
    if rest:
        parts.append(rest)
    leftover = "".join(p for p in parts if isinstance(p, str))
    if START in leftover or END in leftover or _BARE_RE.search(leftover):
        raise _mangled(path)
    parts = [_strip_private(p) for p in parts]
    if len(parts) == 1:
        return parts[0]
    return {"$t": "interp", "parts": parts}


def _mangled(path: tuple) -> BuldozError:
    where = "/" + "/".join(str(p) for p in path) if path else "a value"
    return BuldozError(
        f"mangled token in {where}: an Output was converted to a string and then altered "
        "(upper/lower/slicing/encoding). Use cel() for computed values (12 § A3)"
    )


def cel(expr: str, **env: Any) -> Output:
    """A lazy CEL expression evaluated by the engine (01 § Values)."""
    return Output({"$t": "cel", "src": expr, "env": {k: to_ir(v, ("cel", k)) for k, v in env.items()}}, known=False)


def secret_ref(ref: str) -> Output:
    """A reference to a secret, resolved at apply, never stored (01 § Secret refs)."""
    return Output({"$t": "secret", "ref": ref}, known=False, sensitive=True)


def nonsensitive(value: Any) -> Output:
    return Output.unsecret(value)


def is_sensitive(value: Any) -> bool:
    return isinstance(value, Output) and value._sensitive


def to_ir(value: Any, path: tuple = ()) -> Any:
    """Convert a Python value (possibly containing Outputs, tokens, resources)
    into an IR value (01 § Values)."""
    from .resource import Resource

    if isinstance(value, Output):
        if value._inputs is not None:
            return to_ir(value._inputs, path)
        if value._known:
            return to_ir(value._value, path)
        return _strip_private(value._value)
    if isinstance(value, Resource):
        return value._ref([])
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if START in value or END in value or _BARE_RE.search(value):
            return _split_tokens(value, path)
        return value
    if isinstance(value, Mapping):
        out = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise BuldozError(f"map keys must be strings, got {key!r} at /{'/'.join(map(str, path))}")
            if START in key or END in key or _BARE_RE.search(key):
                raise BuldozError(
                    "a value known only at apply cannot be a map key (12 § A3)", _origin()
                )
            out[key] = to_ir(item, (*path, key))
        if "$t" in out:
            return {"$t": "lit", "v": out}
        return out
    if isinstance(value, (list, tuple)):
        return [to_ir(item, (*path, i)) for i, item in enumerate(value)]
    if isinstance(value, (set, frozenset)):
        raise BuldozError(
            f"unordered collection at /{'/'.join(map(str, path))}: use a list (sorted) — set iteration order "
            "is not deterministic (12 § B10)"
        )
    raise BuldozError(f"cannot use a {type(value).__name__} as a property value")


def _strip_private(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_private(v) for k, v in value.items() if not k.startswith("_")}
    if isinstance(value, list):
        return [_strip_private(v) for v in value]
    return value
