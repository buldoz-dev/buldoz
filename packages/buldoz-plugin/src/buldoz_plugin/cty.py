"""cty values on the wire: types, msgpack and JSON ``DynamicValue``s (step 4c).

Terraform plugin protocols 5 and 6 carry every value (config, state, plan,
identity) as a ``DynamicValue`` holding either ``msgpack`` or ``json`` bytes,
both encodings of a cty value *against a type the reader already knows*
(the schema's implied type). Terraform and OpenTofu always send msgpack; JSON
appears only in ``UpgradeResourceState.raw_state`` (05 § Wire protocol).

Python representation of cty values:

==================  ==========================================================
cty                 Python
==================  ==========================================================
null (any type)     ``None``
string              ``str``
number              ``int`` (exact), ``float``, or ``decimal.Decimal`` when
                    neither is exact (big or very precise numbers)
bool                ``bool``
list, set, tuple    ``list`` (a set's order is not significant)
map, object         ``dict`` (an object always carries every attribute)
unknown             :class:`Unknown` (``UNKNOWN`` when unrefined)
==================  ==========================================================

A value in a ``dynamic`` slot travels with its own type. Decoding returns the
plain value; encoding infers the type with :func:`implied_type` (lists →
tuples, dicts → objects, as Terraform types configuration literals) unless the
value is wrapped in :class:`Typed`.

Sources (go-cty @5203df261916, ``cty/msgpack`` and ``cty/json``; OpenTofu
``internal/configs/configschema``) are cited ``file:line`` next to each rule.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import msgpack

__all__ = [
    "BOOL",
    "DYNAMIC",
    "NUMBER",
    "STRING",
    "UNKNOWN",
    "CtyError",
    "Dynamic",
    "ListType",
    "MapType",
    "ObjectType",
    "Primitive",
    "SetType",
    "TupleType",
    "Type",
    "Typed",
    "Unknown",
    "block_type",
    "decode",
    "decode_json",
    "decode_msgpack",
    "encode_json",
    "encode_msgpack",
    "has_dynamic",
    "implied_type",
    "is_unknown",
    "object_type",
    "parse_type",
    "type_json",
]

_INT64_MIN, _INT64_MAX = -(2**63), 2**63 - 1


class CtyError(ValueError):
    """A value does not conform to its type, or bytes are not a valid encoding."""

    def __init__(self, message: str, path: tuple[Any, ...] = ()):
        self.path = path
        where = "".join(f"[{p!r}]" if isinstance(p, int) else f".{p}" for p in path)
        super().__init__(f"{where.lstrip('.') or '<root>'}: {message}")


# --------------------------------------------------------------------------- types


class Type:
    """Base of cty types. Instances are immutable and hashable."""

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class Primitive(Type):
    name: str  # "string" | "number" | "bool"

    def __repr__(self) -> str:
        return self.name.upper()


@dataclass(frozen=True, slots=True)
class Dynamic(Type):
    """``cty.DynamicPseudoType``: any type, carried with the value on the wire."""

    def __repr__(self) -> str:
        return "DYNAMIC"


@dataclass(frozen=True, slots=True)
class ListType(Type):
    element: Type


@dataclass(frozen=True, slots=True)
class SetType(Type):
    element: Type


@dataclass(frozen=True, slots=True)
class MapType(Type):
    element: Type


@dataclass(frozen=True, slots=True)
class TupleType(Type):
    elements: tuple[Type, ...]


@dataclass(frozen=True, slots=True)
class ObjectType(Type):
    """Attributes sorted by name. ``optional`` only matters in type constraints
    (type JSON's third element); it never changes the wire encoding."""

    attributes: tuple[tuple[str, Type], ...]
    optional: frozenset[str] = frozenset()

    @property
    def attrs(self) -> dict[str, Type]:
        return dict(self.attributes)


def object_type(attrs: Mapping[str, Type], optional: Iterable[str] = ()) -> ObjectType:
    return ObjectType(tuple(sorted(attrs.items())), frozenset(optional))


STRING = Primitive("string")
NUMBER = Primitive("number")
BOOL = Primitive("bool")
DYNAMIC = Dynamic()

_PRIMITIVES = {"string": STRING, "number": NUMBER, "bool": BOOL, "dynamic": DYNAMIC}


def parse_type(data: bytes | str | Any) -> Type:
    """A cty type from its JSON form (schema ``Attribute.type`` bytes, the type
    half of a dynamic value). go-cty ``cty/json.go:94`` (UnmarshalJSON)."""
    if isinstance(data, bytes | bytearray):
        data = data.decode("utf-8")
    if isinstance(data, str) and data[:1] in ('"', "["):
        try:
            data = json.loads(data)
        except ValueError as exc:
            raise CtyError(f"invalid type JSON: {exc}") from None
    return _parse_type(data)


def _parse_type(raw: Any) -> Type:
    if isinstance(raw, str):
        if raw in _PRIMITIVES:
            return _PRIMITIVES[raw]
        raise CtyError(f"invalid type {raw!r}")
    if not isinstance(raw, list) or not raw or not isinstance(raw[0], str):
        raise CtyError(f"invalid type {raw!r}")
    kind = raw[0]
    if kind in ("list", "set", "map") and len(raw) == 2:
        element = _parse_type(raw[1])
        return {"list": ListType, "set": SetType, "map": MapType}[kind](element)
    if kind == "object" and len(raw) in (2, 3) and isinstance(raw[1], dict):
        optional = raw[2] if len(raw) == 3 else []
        if not isinstance(optional, list) or not all(isinstance(n, str) and n in raw[1] for n in optional):
            raise CtyError(f"invalid optional attributes in {raw!r}")
        return object_type({k: _parse_type(v) for k, v in raw[1].items()}, optional)
    if kind == "tuple" and len(raw) == 2 and isinstance(raw[1], list):
        return TupleType(tuple(_parse_type(e) for e in raw[1]))
    raise CtyError(f"invalid type {raw!r}")


def _type_raw(t: Type) -> Any:
    if isinstance(t, Primitive):
        return t.name
    if isinstance(t, Dynamic):
        return "dynamic"
    if isinstance(t, ListType):
        return ["list", _type_raw(t.element)]
    if isinstance(t, SetType):
        return ["set", _type_raw(t.element)]
    if isinstance(t, MapType):
        return ["map", _type_raw(t.element)]
    if isinstance(t, TupleType):
        return ["tuple", [_type_raw(e) for e in t.elements]]
    if isinstance(t, ObjectType):
        out: list[Any] = ["object", {k: _type_raw(v) for k, v in t.attributes}]
        if t.optional:
            out.append(sorted(t.optional))
        return out
    raise CtyError(f"not a cty type: {t!r}")


# Go's encoding/json escapes these even in compact output.
_GO_JSON_ESCAPES = {"<": "\\u003c", ">": "\\u003e", "&": "\\u0026", " ": "\\u2028", " ": "\\u2029"}


def _go_json(raw: Any) -> bytes:
    """Compact JSON with sorted object keys and Go's HTML escaping, byte-equal
    to ``json.Marshal`` (UTF-8 byte order = code point order for sorting)."""
    text = json.dumps(raw, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
    for char, escaped in _GO_JSON_ESCAPES.items():
        text = text.replace(char, escaped)
    return text.encode("utf-8")


def type_json(t: Type) -> bytes:
    """go-cty ``cty/json.go:16`` (MarshalJSON): ``"string"``, ``["list","number"]``,
    ``["object",{"a":"bool"}]`` (+ sorted optional names), ``["tuple",[…]]``."""
    return _go_json(_type_raw(t))


def has_dynamic(t: Type) -> bool:
    if isinstance(t, Dynamic):
        return True
    if isinstance(t, ListType | SetType | MapType):
        return has_dynamic(t.element)
    if isinstance(t, TupleType):
        return any(has_dynamic(e) for e in t.elements)
    if isinstance(t, ObjectType):
        return any(has_dynamic(v) for _, v in t.attributes)
    return False


@dataclass(frozen=True, slots=True)
class Typed:
    """A value with an explicit type, for a ``dynamic`` slot (else inferred)."""

    type: Type
    value: Any


class Unknown:
    """A cty unknown. ``refinements`` (go-cty ``unknown.go:36-41``), all optional:
    ``not_null`` (True), ``prefix`` (str), ``number_min``/``number_max``
    (``(number, inclusive)``), ``length_min``/``length_max`` (int)."""

    __slots__ = ("refinements",)

    def __init__(self, refinements: Mapping[str, Any] | None = None):
        self.refinements: dict[str, Any] = dict(refinements or {})

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Unknown) and other.refinements == self.refinements

    def __hash__(self) -> int:
        return hash(("cty.Unknown", tuple(sorted(self.refinements))))

    def __repr__(self) -> str:
        return f"Unknown({self.refinements})" if self.refinements else "UNKNOWN"


UNKNOWN = Unknown()


def is_unknown(value: Any) -> bool:
    return isinstance(value, Unknown)


def implied_type(value: Any) -> Type:
    """The type Terraform gives a literal: ``[…]`` → tuple, ``{…}`` → object
    (go-cty ``cty/msgpack/type_implied.go`` does the same for msgpack)."""
    if isinstance(value, Typed):
        return value.type
    if value is None or isinstance(value, Unknown):
        return DYNAMIC
    if isinstance(value, bool):
        return BOOL
    if isinstance(value, int | float | Decimal):
        return NUMBER
    if isinstance(value, str):
        return STRING
    if isinstance(value, list | tuple):
        return TupleType(tuple(implied_type(v) for v in value))
    if isinstance(value, Mapping):
        return object_type({str(k): implied_type(v) for k, v in value.items()})
    raise CtyError(f"no cty type for a Python {type(value).__name__}")


# --------------------------------------------------------------------------- schemas


_SINGLE, _LIST, _SET, _MAP, _GROUP = 1, 2, 3, 4, 5  # Schema.NestedBlock/Object.NestingMode (v5 and v6)


def block_type(block: Any) -> ObjectType:
    """The implied (wire) type of a tfplugin5/6 ``Schema.Block``: what every
    ``DynamicValue`` of that block is encoded against. OpenTofu
    ``configschema/implied_type.go:25`` (optional markers stripped) and
    ``decoder_spec.go:109-180`` for nested blocks."""
    attrs: dict[str, Type] = {}
    for attr in block.attributes:
        attrs[attr.name] = _attribute_type(attr)
    for nested in getattr(block, "block_types", ()):
        child = block_type(nested.block)
        nesting = nested.nesting
        if nesting in (_SINGLE, _GROUP):
            attrs[nested.type_name] = child
        elif nesting == _LIST:
            # decoder_spec.go:124-142: a list of blocks holding dynamic attributes is a tuple, typed per value.
            attrs[nested.type_name] = DYNAMIC if has_dynamic(child) else ListType(child)
        elif nesting == _SET:
            attrs[nested.type_name] = SetType(child)  # decoder_spec.go:144-157 (no dynamic in sets)
        elif nesting == _MAP:
            # decoder_spec.go:158-176: an object of blocks when dynamic, else a map.
            attrs[nested.type_name] = DYNAMIC if has_dynamic(child) else MapType(child)
        else:
            raise CtyError(f"block {nested.type_name}: invalid nesting mode {nesting}")
    return object_type(attrs)


def _attribute_type(attr: Any) -> Type:
    fields = getattr(getattr(attr, "DESCRIPTOR", None), "fields_by_name", {})
    if "nested_type" in fields and attr.HasField("nested_type"):  # tfplugin6 only
        return _object_nesting(attr.nested_type)
    if not attr.type:
        raise CtyError(f"attribute {attr.name}: neither type nor nested_type")
    return parse_type(attr.type)


def _object_nesting(obj: Any) -> Type:
    """tfplugin6 ``Schema.Object`` (nested attribute types): implied_type.go:128-163."""
    inner = object_type({a.name: _attribute_type(a) for a in obj.attributes})
    nesting = obj.nesting
    if nesting == _SINGLE:
        return inner
    if nesting == _LIST:
        return ListType(inner)
    if nesting == _SET:
        return SetType(inner)
    if nesting == _MAP:
        return MapType(inner)
    raise CtyError(f"invalid object nesting mode {nesting}")


# --------------------------------------------------------------------------- numbers


def _number_from_text(text: str, path: tuple[Any, ...]) -> int | float | Decimal:
    try:
        number = Decimal(text)
    except InvalidOperation:
        raise CtyError(f"number is required, got {text!r}", path) from None
    if not number.is_finite():
        if number.is_infinite():
            return math.inf if number > 0 else -math.inf
        raise CtyError("NaN is not a cty number", path)
    if number == number.to_integral_value():
        return int(number)
    as_float = float(number)
    return as_float if Decimal(as_float) == number else number


def _check_number(value: Any, path: tuple[Any, ...]) -> int | float | Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        raise CtyError(f"number is required, got {type(value).__name__}", path)
    if isinstance(value, float | Decimal) and value != value:
        raise CtyError("NaN is not a cty number", path)
    return value


def _number_wire(value: int | float | Decimal) -> int | float | str:
    """msgpack number: int64 if exact, else float64 if exact and not integral,
    else decimal text; ±inf as float64. go-cty ``marshal.go:81-97``."""
    if isinstance(value, float) and math.isinf(value):
        return value
    if isinstance(value, Decimal) and value.is_infinite():
        return math.inf if value > 0 else -math.inf
    if isinstance(value, float):
        if not value.is_integer():
            return value
        if _INT64_MIN <= value <= _INT64_MAX:
            return int(value)  # bf.Int64() is exact: the binary value itself
        # Out of int64: big.Float.Text('f', -1) at float precision writes the
        # shortest digits, so 1e300 → "1" + 300 zeros, not the binary expansion.
        return str(int(Decimal(repr(value))))
    exact = Decimal(value)
    if exact == exact.to_integral_value():
        integer = int(exact)
        return integer if _INT64_MIN <= integer <= _INT64_MAX else str(integer)
    if Decimal(float(exact)) == exact:
        return float(exact)
    return format(exact, "f")


def _number_json(value: int | float | Decimal, path: tuple[Any, ...]) -> Any:
    """ctyjson writes ``big.Float.Text('f', -1)`` raw (cty/json/marshal.go:47):
    no exponent, so floats and Decimals are written as decimal text."""
    if (isinstance(value, float) and not math.isfinite(value)) or (
            isinstance(value, Decimal) and not value.is_finite()):
        raise CtyError("infinity has no JSON form", path)
    if isinstance(value, int):
        return value
    exact = Decimal(repr(value)) if isinstance(value, float) else value
    if exact == exact.to_integral_value():
        return int(exact)
    return _RawNumber(format(exact, "f"))


class _RawNumber(str):
    """A JSON number written verbatim (see :func:`encode_json`)."""


# --------------------------------------------------------------------------- msgpack


_EXT_UNKNOWN = 0  # unknown.go:18-26: fixext1 type 0, one zero byte → d4 00 00
_EXT_REFINED = 0x0C  # unknown.go:32
_REFINEMENT_KEYS = {1: "not_null", 2: "prefix", 3: "number_min", 4: "number_max", 5: "length_min", 6: "length_max"}
_MAX_REFINEMENT_BYTES = 1024  # unknown.go:181-186


def _ext_hook(code: int, data: bytes) -> Unknown:
    """unmarshal.go:30-34: every extension is an unknown. unknown.go:149-324:
    length ≤ 1 → unrefined (any code); else code 12 with a refinement map.
    Unrecognised refinement keys are ignored (decode tolerantly)."""
    if len(data) <= 1:
        return UNKNOWN
    if code != _EXT_REFINED:
        raise CtyError(f"unsupported extension type 0x{code:02x} with length {len(data)}")
    if len(data) > _MAX_REFINEMENT_BYTES:
        raise CtyError("oversize unknown value refinement")
    try:
        raw = msgpack.unpackb(data, raw=False, strict_map_key=False)
    except Exception as exc:  # noqa: BLE001 - any malformed payload is a decode error
        raise CtyError(f"invalid unknown refinements: {exc}") from None
    if not isinstance(raw, dict):
        raise CtyError("unknown refinements: not a map")
    refinements: dict[str, Any] = {}
    for key, value in raw.items():
        name = _REFINEMENT_KEYS.get(key)
        if name is None:
            continue
        if name == "not_null":
            if value is False:  # the nullness key carries "is null?" = false
                refinements["not_null"] = True
        elif name in ("number_min", "number_max"):
            if isinstance(value, list) and len(value) == 2:
                bound = _number_from_text(value[0], ()) if isinstance(value[0], str) else value[0]
                refinements[name] = (bound, bool(value[1]))
        else:
            refinements[name] = value
    return Unknown(refinements)


def _refinement_ext(value: Unknown, t: Type) -> msgpack.ExtType:
    """unknown.go:43-147: a map in Go's key order — nullness, then the
    type-specific bounds — inside extension 12; no refinement → ``d4 00 00``."""
    r = value.refinements
    entries: list[tuple[int, Any]] = []
    if r.get("not_null"):
        entries.append((1, False))
    if t == NUMBER:
        for key, name in ((3, "number_min"), (4, "number_max")):
            if name in r:
                bound, inclusive = r[name]
                entries.append((key, [_number_wire(_check_number(bound, ())), bool(inclusive)]))
    elif t == STRING:
        if r.get("prefix"):
            entries.append((2, _truncate_prefix(r["prefix"])))
    elif isinstance(t, ListType | SetType | MapType):
        if r.get("length_min"):
            entries.append((5, int(r["length_min"])))
        if r.get("length_max") is not None:
            entries.append((6, int(r["length_max"])))
    if not entries:
        return msgpack.ExtType(_EXT_UNKNOWN, b"\x00")
    return msgpack.ExtType(_EXT_REFINED, msgpack.packb(dict(entries), use_bin_type=True))


def _truncate_prefix(prefix: str) -> str:
    """unknown.go:94-98: cap at 255 bytes, cut back to a whole character. (go-cty
    also drops a trailing partial grapheme cluster; we only keep UTF-8 whole.)"""
    data = prefix.encode("utf-8")
    if len(data) <= 256:
        return prefix
    return data[:255].decode("utf-8", errors="ignore")


def encode_msgpack(value: Any, t: Type) -> bytes:
    """go-cty ``Marshal`` (marshal.go:18): object attributes in sorted order,
    nulls as nil, unknowns as extensions, dynamic slots as ``[type JSON (bin), value]``."""
    return msgpack.packb(_to_wire(value, t, ()), use_bin_type=True)


def _to_wire(value: Any, t: Type, path: tuple[Any, ...]) -> Any:
    if isinstance(t, Dynamic):
        if value is None or isinstance(value, Unknown):
            # marshal.go:55-68: a null or unknown of dynamic type is bare (nil / d4 00 00).
            return None if value is None else msgpack.ExtType(_EXT_UNKNOWN, b"\x00")
        inner_type = implied_type(value)
        inner = value.value if isinstance(value, Typed) else value
        return [type_json(inner_type), _to_wire(inner, inner_type, path)]  # dynamic.go:16-30
    if isinstance(value, Typed):
        value = value.value
    if isinstance(value, Unknown):
        return _refinement_ext(value, t)
    if value is None:
        return None
    if t == STRING:
        if not isinstance(value, str):
            raise CtyError(f"string is required, got {type(value).__name__}", path)
        return value
    if t == NUMBER:
        return _number_wire(_check_number(value, path))
    if t == BOOL:
        if not isinstance(value, bool):
            raise CtyError(f"bool is required, got {type(value).__name__}", path)
        return value
    if isinstance(t, ListType | SetType):
        if isinstance(value, str | bytes | Mapping) or not isinstance(value, Iterable):
            raise CtyError(f"a {'list' if isinstance(t, ListType) else 'set'} is required", path)
        return [_to_wire(v, t.element, (*path, i)) for i, v in enumerate(value)]
    if isinstance(t, MapType):
        if not isinstance(value, Mapping):
            raise CtyError("a map is required", path)
        return {k: _to_wire(value[k], t.element, (*path, k)) for k in sorted(value)}
    if isinstance(t, TupleType):
        if not isinstance(value, list | tuple) or len(value) != len(t.elements):
            raise CtyError(f"a tuple of length {len(t.elements)} is required", path)
        return [_to_wire(v, e, (*path, i)) for i, (v, e) in enumerate(zip(value, t.elements, strict=True))]
    if isinstance(t, ObjectType):
        if not isinstance(value, Mapping):
            raise CtyError("an object is required", path)
        attrs = t.attrs
        extra = sorted(set(value) - set(attrs))
        if extra:
            raise CtyError(f"unsupported attributes {extra}", path)
        return {k: _to_wire(value.get(k), attrs[k], (*path, k)) for k in sorted(attrs)}  # marshal.go:167-195
    raise CtyError(f"cannot encode type {t!r}", path)


def decode_msgpack(data: bytes, t: Type) -> Any:
    """go-cty ``Unmarshal`` (unmarshal.go:17). Empty bytes decode as null."""
    if not data:
        return None
    try:
        raw = msgpack.unpackb(data, raw=False, ext_hook=_ext_hook, strict_map_key=False)
    except CtyError:
        raise
    except Exception as exc:  # noqa: BLE001 - msgpack raises several unrelated types
        raise CtyError(f"invalid msgpack: {exc}") from None
    return _from_wire(raw, t, ())


def _from_wire(raw: Any, t: Type, path: tuple[Any, ...]) -> Any:
    if isinstance(raw, Unknown):
        return raw
    if isinstance(t, Dynamic):
        if raw is None:
            return None
        if not isinstance(raw, list) or len(raw) != 2:  # unmarshal.go:307-333
            raise CtyError("dynamic value array must have exactly two elements", path)
        if not isinstance(raw[0], bytes | str):
            raise CtyError("dynamic value: the type must be JSON bytes", path)
        return _from_wire(raw[1], parse_type(raw[0]), path)
    if raw is None:
        return None
    if t == STRING:
        if isinstance(raw, bytes):
            return raw.decode("utf-8")
        if not isinstance(raw, str):
            raise CtyError("string is required", path)
        return raw
    if t == NUMBER:
        if isinstance(raw, str):
            return _number_from_text(raw, path)  # unmarshal.go:109-118
        return _check_number(raw, path)
    if t == BOOL:
        if not isinstance(raw, bool):
            raise CtyError("bool is required", path)
        return raw
    if isinstance(t, ListType | SetType):
        if not isinstance(raw, list):
            raise CtyError(f"a {'list' if isinstance(t, ListType) else 'set'} is required", path)
        return [_from_wire(v, t.element, (*path, i)) for i, v in enumerate(raw)]
    if isinstance(t, MapType):
        if not isinstance(raw, dict) or not all(isinstance(k, str) for k in raw):
            raise CtyError("a map with string keys is required", path)
        return {k: _from_wire(v, t.element, (*path, k)) for k, v in raw.items()}
    if isinstance(t, TupleType):
        if not isinstance(raw, list):
            raise CtyError("a tuple is required", path)
        if raw and len(raw) != len(t.elements):
            raise CtyError(f"a tuple of length {len(t.elements)} is required", path)
        return [_from_wire(v, e, (*path, i)) for i, (v, e) in enumerate(zip(raw, t.elements, strict=False))]
    if isinstance(t, ObjectType):
        return _object_from(raw, t, path, _from_wire)
    raise CtyError(f"cannot decode type {t!r}", path)


def _object_from(raw: Any, t: ObjectType, path: tuple[Any, ...], convert: Any) -> dict[str, Any]:
    """Unknown attributes are refused; missing ones become null (ctyjson
    unmarshal.go:340-345; go-cty's msgpack decoder requires all, we tolerate)."""
    if not isinstance(raw, dict):
        raise CtyError("an object is required", path)
    attrs = t.attrs
    extra = sorted(str(k) for k in raw if k not in attrs)
    if extra:
        raise CtyError(f"unsupported attributes {extra}", path)
    return {k: (convert(raw[k], attrs[k], (*path, k)) if k in raw else None) for k in attrs}


# --------------------------------------------------------------------------- JSON


def encode_json(value: Any, t: Type) -> bytes:
    """go-cty ``cty/json`` Marshal: like msgpack, except a dynamic slot is
    ``{"value": …, "type": …}`` (marshal.go:180-195) and unknowns are refused
    (marshal.go:15-17)."""
    raw = _to_json(value, t, ())
    return _dump_json(raw).encode("utf-8")


def _dump_json(raw: Any) -> str:
    if isinstance(raw, _RawNumber):
        return str(raw)
    if isinstance(raw, dict):
        return "{" + ",".join(f"{json.dumps(k, ensure_ascii=False)}:{_dump_json(v)}" for k, v in raw.items()) + "}"
    if isinstance(raw, list):
        return "[" + ",".join(_dump_json(v) for v in raw) + "]"
    if isinstance(raw, _TypeJSON):
        return raw.text
    return json.dumps(raw, ensure_ascii=False)


@dataclass(frozen=True, slots=True)
class _TypeJSON:
    text: str


def _to_json(value: Any, t: Type, path: tuple[Any, ...]) -> Any:
    if isinstance(value, Unknown):
        raise CtyError("value is not known", path)
    if isinstance(t, Dynamic):
        if value is None:
            return None
        inner_type = implied_type(value)
        inner = value.value if isinstance(value, Typed) else value
        return {"value": _to_json(inner, inner_type, path), "type": _TypeJSON(type_json(inner_type).decode())}
    if isinstance(value, Typed):
        value = value.value
    if value is None:
        return None
    if t == NUMBER:
        return _number_json(_check_number(value, path), path)
    if isinstance(t, TupleType):
        if not isinstance(value, list | tuple) or len(value) != len(t.elements):
            raise CtyError(f"a tuple of length {len(t.elements)} is required", path)
        return [_to_json(v, e, (*path, i)) for i, (v, e) in enumerate(zip(value, t.elements, strict=True))]
    if isinstance(t, ListType | SetType):
        if isinstance(value, str | bytes | Mapping) or not isinstance(value, Iterable):
            raise CtyError(f"a {'list' if isinstance(t, ListType) else 'set'} is required", path)
        return [_to_json(v, t.element, (*path, i)) for i, v in enumerate(value)]
    if isinstance(t, MapType):
        if not isinstance(value, Mapping):
            raise CtyError("a map is required", path)
        return {k: _to_json(value[k], t.element, (*path, k)) for k in sorted(value)}
    if isinstance(t, ObjectType):
        if not isinstance(value, Mapping):
            raise CtyError("an object is required", path)
        attrs = t.attrs
        extra = sorted(set(value) - set(attrs))
        if extra:
            raise CtyError(f"unsupported attributes {extra}", path)
        return {k: _to_json(value.get(k), attrs[k], (*path, k)) for k in sorted(attrs)}
    return _to_wire(value, t, path)  # string / bool: same checks as msgpack


def decode_json(data: bytes | str, t: Type) -> Any:
    """go-cty ``cty/json`` Unmarshal: a dynamic slot must be the
    ``{"value", "type"}`` wrapper (unmarshal.go:367-415); missing object
    attributes are null (unmarshal.go:340-345). Empty input decodes as null."""
    if not data:
        return None
    try:
        raw = json.loads(data, parse_float=lambda s: _number_from_text(s, ()),
                         parse_int=lambda s: _number_from_text(s, ()))
    except CtyError:
        raise
    except ValueError as exc:
        raise CtyError(f"invalid JSON: {exc}") from None
    return _from_json(raw, t, ())


def _from_json(raw: Any, t: Type, path: tuple[Any, ...]) -> Any:
    if raw is None:
        return None
    if isinstance(t, Dynamic):
        if not isinstance(raw, dict) or set(raw) - {"value", "type"}:
            raise CtyError('a dynamic value must be {"value": …, "type": …}', path)
        if "type" not in raw:
            raise CtyError("missing type in dynamically-typed value", path)
        if "value" not in raw:
            raise CtyError("missing value in dynamically-typed value", path)
        return _from_json(raw["value"], _parse_type(raw["type"]), path)
    if t == NUMBER:
        return _check_number(raw, path)
    if t == STRING:
        if not isinstance(raw, str):
            raise CtyError("string is required", path)
        return raw
    if t == BOOL:
        if not isinstance(raw, bool):
            raise CtyError("bool is required", path)
        return raw
    if isinstance(t, ListType | SetType):
        if not isinstance(raw, list):
            raise CtyError("a list is required", path)
        return [_from_json(v, t.element, (*path, i)) for i, v in enumerate(raw)]
    if isinstance(t, MapType):
        if not isinstance(raw, dict):
            raise CtyError("a map is required", path)
        return {k: _from_json(v, t.element, (*path, k)) for k, v in raw.items()}
    if isinstance(t, TupleType):
        if not isinstance(raw, list) or len(raw) != len(t.elements):
            raise CtyError(f"a tuple of length {len(t.elements)} is required", path)
        return [_from_json(v, e, (*path, i)) for i, (v, e) in enumerate(zip(raw, t.elements, strict=True))]
    if isinstance(t, ObjectType):
        return _object_from(raw, t, path, _from_json)
    raise CtyError(f"cannot decode type {t!r}", path)


def decode(dynamic_value: Any, t: Type) -> Any:
    """Decode a protobuf ``DynamicValue`` (either field) against ``t``."""
    if dynamic_value.msgpack:
        return decode_msgpack(dynamic_value.msgpack, t)
    return decode_json(dynamic_value.json, t)
