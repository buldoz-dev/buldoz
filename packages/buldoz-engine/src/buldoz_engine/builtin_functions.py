"""The built-in ``buldoz`` functions catalog (20 § The built-in provider, § Catalog).

Served inside the engine: no process, instant. Every function is pure and
versioned (``buldoz::<name>@<v>``); byte-exactness is pinned by the shared
vectors (``conformance/fixtures/functions/vectors.json``), which every engine
and every front-end's eager path runs. Signatures are the function entries
of the built-in bundle (``builtin_registry/``, built from
``docs/specs/m0/builtin-functions/``).

``CATALOG`` maps each pinned ref to its implementation: positional plain
JSON values in, a plain JSON value out. A refused argument raises
``CatalogError`` with a deterministic message naming the argument. Callers
(``functions.Functions``) validate the arguments against the entry's param
schemas first, so implementations only check what a schema cannot.

``templatefile@1`` renders Terraform's template language (``templates``,
FN6); inside a template, calls reach this catalog by Terraform names.
"""

from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import hmac as _hmac
import ipaddress
import json
import math
import re
from collections.abc import Callable
from fractions import Fraction
from typing import Any

import yaml

from buldoz_core import canonicalize
from buldoz_core.jcs import MAX_SAFE_INTEGER, CanonicalizationError

__all__ = ["CATALOG", "CatalogError", "ijson_problem"]


class CatalogError(ValueError):
    """A deterministic refusal of a built-in function: same arguments, same message."""


def _utf8(name: str, s: str) -> bytes:
    try:
        return s.encode("utf-8")
    except UnicodeEncodeError:
        raise CatalogError(f"{name}: not a valid Unicode string (lone surrogate)") from None


def _ijson(value: Any, name: str) -> Any:
    """A decoded value as the IR holds it (01 § Values, I-JSON): integral
    numbers within ±(2^53−1) as integers, other finite numbers as floats,
    -0 as 0; non-finite numbers and integers beyond the range refused."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, int):
        if not -MAX_SAFE_INTEGER <= value <= MAX_SAFE_INTEGER:
            raise CatalogError(f"{name}: the number {value} is outside ±(2^53−1)")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CatalogError(f"{name}: a number is not finite")
        if value.is_integer() and abs(value) <= MAX_SAFE_INTEGER:
            return int(value)
        return value
    if isinstance(value, list):
        return [_ijson(v, name) for v in value]
    if isinstance(value, dict):
        return {k: _ijson(v, name) for k, v in value.items()}
    raise CatalogError(f"{name}: a {type(value).__name__} is not a JSON value")


def ijson_problem(value: Any) -> str | None:
    """Why ``value`` is not an I-JSON value as the IR holds it (01 § Values:
    integers within ±(2^53−1), finite numbers, valid Unicode), or None."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, bool) or item is None:
            continue
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                return "a string is not valid Unicode (lone surrogate)"
        elif isinstance(item, int):
            if not -MAX_SAFE_INTEGER <= item <= MAX_SAFE_INTEGER:
                return f"the integer {item} is outside ±(2^53−1)"
        elif isinstance(item, float):
            if not math.isfinite(item):
                return "a number is not finite"
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        else:
            return f"a {type(item).__name__} is not a JSON value"
    return None


# --------------------------------------------------------------------------- encodings

_B64 = re.compile(r"(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?")


def base64encode(s: str) -> str:
    return base64.b64encode(_utf8("s", s)).decode("ascii")


def base64decode(s: str) -> str:
    if not _B64.fullmatch(s):
        raise CatalogError("s: not RFC 4648 § 4 base64 (alphabet A-Z a-z 0-9 + /, padding required, no whitespace)")
    raw = base64.b64decode(s, validate=True)
    if base64.b64encode(raw).decode("ascii") != s:
        raise CatalogError("s: non-zero padding bits (not the canonical encoding of any bytes)")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise CatalogError("s: the decoded bytes are not valid UTF-8") from None


def _jcs(v: Any) -> bytes:
    try:
        return canonicalize(v)
    except CanonicalizationError as exc:
        raise CatalogError(f"v: not an I-JSON value ({exc})") from None


def jsonencode(v: Any) -> str:
    """RFC 8785 (JCS): sorted keys, shortest number spelling."""
    return _jcs(v).decode("utf-8")


def _no_constant(name: str) -> Any:
    raise CatalogError(f"s: {name} is not JSON")


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise CatalogError(f"s: duplicate object key {key!r} (I-JSON)")
        out[key] = value
    return out


def jsondecode(s: str) -> Any:
    """RFC 8259 with the I-JSON constraints (RFC 7493): duplicate keys
    refused, numbers within the IR range, valid Unicode."""
    try:
        value = json.loads(s, object_pairs_hook=_unique_pairs, parse_constant=_no_constant)
    except CatalogError:
        raise
    except (ValueError, RecursionError) as exc:
        raise CatalogError(f"s: not JSON ({exc})") from None
    _check_unicode(value, "s")
    return _ijson(value, "s")


def _check_unicode(value: Any, name: str) -> None:
    if isinstance(value, str):
        _utf8(name, value)
    elif isinstance(value, list):
        for v in value:
            _check_unicode(v, name)
    elif isinstance(value, dict):
        for k, v in value.items():
            _utf8(name, k)
            _check_unicode(v, name)


# --------------------------------------------------------------------------- YAML

# YAML 1.2 core schema (yaml.org/spec/1.2.2 § 10.3.2), plus the YAML 1.1
# spellings a 1.1 reader would not take as a string: a plain scalar matching
# one of these is quoted by yamlencode, so both generations of readers agree.
_Y_NULL = re.compile(r"null|Null|NULL|~|")
_Y_BOOL = re.compile(r"true|True|TRUE|false|False|FALSE")
_Y_INT = re.compile(r"[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+")
_Y_FLOAT = re.compile(r"[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)")
_Y11 = re.compile(
    r"y|Y|yes|Yes|YES|n|N|no|No|NO|on|On|ON|off|Off|OFF"
    r"|[-+]?0b[0-1_]+|[-+]?0[0-7_]+|[-+]?(?:0|[1-9][0-9_]*)|[-+]?0x[0-9a-fA-F_]+|[-+]?[1-9][0-9_]*(?::[0-5]?[0-9])+"
    r"|[-+]?(?:[0-9][0-9_]*)?\.[0-9_]*(?:[eE][-+][0-9]+)?|[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+\.[0-9_]*"
    r"|[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}.*|<<|="
)
_Y_INDICATORS = set("-?:,[]{}#&*!|>'\"%@`")
_Y_MAX_KEY = 1024  # an implicit key is at most 1024 characters (YAML 1.2 § 7.4.2)


def _y_printable(ch: str) -> bool:
    """A character YAML may hold unescaped in a plain scalar (§ 5.1, minus
    the line breaks and the BOM; tab is escaped too)."""
    o = ord(ch)
    return (0x20 <= o <= 0x7E or 0xA0 <= o <= 0xD7FF or 0xE000 <= o <= 0xFFFD or 0x10000 <= o <= 0x10FFFF) \
        and o not in (0x2028, 0x2029, 0xFEFF)


def _y_plain_ok(s: str) -> bool:
    """``s`` may be written as a plain scalar (block context): read back as
    this very string by a YAML 1.2 (and 1.1) reader."""
    if not s or s != s.strip(" ") or s[0] in _Y_INDICATORS:
        return False
    if not all(_y_printable(c) for c in s):
        return False
    if ": " in s or " #" in s or s.endswith(":") or s.startswith("..."):
        return False
    return not any(r.fullmatch(s) for r in (_Y_NULL, _Y_BOOL, _Y_INT, _Y_FLOAT, _Y11))


_Y_ESCAPES = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\t": "\\t", "\r": "\\r", "\0": "\\0", "\b": "\\b",
              "\f": "\\f", "\x1b": "\\e", "\x07": "\\a", "\x0b": "\\v"}


def _y_quoted(s: str) -> str:
    out = []
    for ch in s:
        if ch in _Y_ESCAPES:
            out.append(_Y_ESCAPES[ch])
        elif _y_printable(ch):
            out.append(ch)
        elif ord(ch) <= 0xFF:
            out.append(f"\\x{ord(ch):02x}")
        elif ord(ch) <= 0xFFFF:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(f"\\U{ord(ch):08x}")
    return '"' + "".join(out) + '"'


def _y_string(s: str) -> str:
    _utf8("v", s)
    return s if _y_plain_ok(s) else _y_quoted(s)


def _y_scalar(v: Any) -> str:
    if v is None or isinstance(v, (bool, int, float)):
        return canonicalize(v).decode("ascii")  # null, true, false, numbers: as JCS spells them
    if isinstance(v, str):
        return _y_string(v)
    if isinstance(v, dict):
        return "{}"
    return "[]"


def _jcs_order(keys: Any) -> list[str]:
    return sorted(keys, key=lambda k: k.encode("utf-16-be", "surrogatepass"))


def _y_block(v: Any) -> list[str]:
    """The lines of a non-empty collection at indentation 0."""
    lines: list[str] = []

    def nested(value: Any) -> list[str] | None:
        return _y_block(value) if isinstance(value, (dict, list)) and value else None

    if isinstance(v, dict):
        for key in _jcs_order(v):
            k = _y_string(key)
            sub = nested(v[key])
            if len(k) > _Y_MAX_KEY:  # explicit key: "? key" then ": value"
                lines.append("? " + k)
                if sub is None:
                    lines.append(": " + _y_scalar(v[key]))
                else:
                    lines.append(":")
                    lines += ["  " + line for line in sub]
            elif sub is None:
                lines.append(f"{k}: {_y_scalar(v[key])}")
            else:
                lines.append(k + ":")
                lines += ["  " + line for line in sub]
    else:
        for item in v:
            sub = nested(item)
            if sub is None:
                lines.append("- " + _y_scalar(item))
            else:  # compact nested collection: "- k: v" / "- - x"
                lines.append("- " + sub[0])
                lines += ["  " + line for line in sub[1:]]
    return lines


def yamlencode(v: Any) -> str:
    """Deterministic YAML 1.2 (20 § Catalog): block style, 2-space indent
    (sequences under a key indented too), keys in JCS order, scalars as JCS
    spells them, strings plain unless a YAML 1.2 or 1.1 reader would take
    them otherwise (then double-quoted, escapes as below), empty collections
    in flow style (``{}``, ``[]``), a trailing newline."""
    _jcs(v)  # refuses what is not I-JSON
    if isinstance(v, (dict, list)) and v:
        return "\n".join(_y_block(v)) + "\n"
    return _y_scalar(v) + "\n"


_Y_MAX_NODES = 100_000  # a decoded document of more values is refused (aliases can expand exponentially)


class _CoreLoader(yaml.SafeLoader):
    """PyYAML's safe loader with the YAML 1.2 core schema's implicit
    resolution (no 1.1 booleans, sexagesimals, timestamps or merge keys)."""


_CoreLoader.yaml_implicit_resolvers = {}
for _tag, _regexp, _first in (
    ("tag:yaml.org,2002:null", _Y_NULL, ["~", "n", "N", ""]),
    ("tag:yaml.org,2002:bool", _Y_BOOL, list("tTfF")),
    ("tag:yaml.org,2002:int", _Y_INT, list("-+0123456789")),
    ("tag:yaml.org,2002:float", _Y_FLOAT, list("-+.0123456789")),
):
    _CoreLoader.add_implicit_resolver(_tag, re.compile(f"^(?:{_regexp.pattern})$"), _first)


def _core_int(loader: yaml.SafeLoader, node: yaml.Node) -> int:
    text = loader.construct_scalar(node)
    if text.startswith("0o"):
        return int(text[2:], 8)
    if text.startswith("0x"):
        return int(text[2:], 16)
    return int(text, 10)


def _core_float(loader: yaml.SafeLoader, node: yaml.Node) -> float:
    text = loader.construct_scalar(node)
    if text.lstrip("+-").lower() in (".inf", ".nan"):
        raise CatalogError(f"s: {text} is not a JSON number")
    return float(text)


def _refused_tag(loader: yaml.SafeLoader, node: yaml.Node) -> Any:
    raise CatalogError(f"s: the tag {node.tag} is not in the YAML 1.2 core schema")


_CoreLoader.add_constructor("tag:yaml.org,2002:int", _core_int)
_CoreLoader.add_constructor("tag:yaml.org,2002:float", _core_float)
for _tag in ("binary", "timestamp", "omap", "pairs", "set", "merge", "value", "yaml"):
    _CoreLoader.add_constructor(f"tag:yaml.org,2002:{_tag}", _refused_tag)


def _from_yaml(value: Any, seen: tuple[int, ...], budget: list[int]) -> Any:
    budget[0] -= 1
    if budget[0] < 0:
        raise CatalogError(f"s: the document expands to more than {_Y_MAX_NODES} values")
    if isinstance(value, (dict, list)):
        if id(value) in seen:
            raise CatalogError("s: an alias makes a cycle")
        seen = seen + (id(value),)
        if isinstance(value, list):
            return [_from_yaml(v, seen, budget) for v in value]
        out = {}
        for key, sub in value.items():
            if not isinstance(key, str):
                raise CatalogError(f"s: map key {key!r} is not a string")
            out[key] = _from_yaml(sub, seen, budget)
        return out
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    raise CatalogError(f"s: a {type(value).__name__} value is not JSON")


def yamldecode(s: str) -> Any:
    """YAML 1.2 core schema, exactly one document; aliases allowed, cycles
    refused; map keys strings; numbers within the IR range."""
    try:
        documents = list(yaml.load_all(s, Loader=_CoreLoader))
    except CatalogError:
        raise
    except yaml.YAMLError as exc:
        raise CatalogError(f"s: not YAML ({' '.join(str(exc).split())})") from None
    except (RecursionError, ValueError, TypeError) as exc:
        raise CatalogError(f"s: not YAML ({exc})") from None
    if len(documents) != 1:
        raise CatalogError(f"s: {len(documents)} YAML documents, exactly one expected")
    return _ijson(_from_yaml(documents[0], (), [_Y_MAX_NODES]), "s")


# --------------------------------------------------------------------------- hashes

def _digest(algorithm: str) -> Callable[[str], str]:
    def fn(s: str) -> str:
        return hashlib.new(algorithm, _utf8("s", s)).hexdigest()

    fn.__name__ = algorithm
    return fn


def hmac(algorithm: str, key: str, message: str) -> str:
    if algorithm not in ("sha256", "sha1", "md5"):
        raise CatalogError(f"algorithm: {algorithm!r} is not one of sha256, sha1, md5")
    return _hmac.new(_utf8("key", key), _utf8("message", message), algorithm).hexdigest()


# --------------------------------------------------------------------------- CIDR

_CIDR = re.compile(r"[0-9A-Fa-f:.]+/(?:0|[1-9][0-9]{0,2})")


def _network(prefix: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    """A canonical CIDR prefix (host bits zero): ``cidr@1``'s strictness."""
    if not _CIDR.fullmatch(prefix):
        raise CatalogError(f"prefix: {prefix!r} is not a CIDR prefix (address/length)")
    try:
        network = ipaddress.ip_network(prefix, strict=False)
    except ValueError as exc:
        raise CatalogError(f"prefix: {prefix!r} is not a CIDR prefix ({exc})") from None
    if network.network_address != ipaddress.ip_address(prefix.split("/")[0]):
        raise CatalogError(f"prefix: {prefix!r} has host bits set (canonical form: {network})")
    return network


def _int_arg(value: Any) -> int:
    return int(value) if isinstance(value, float) else value  # an integral number spelled 3.0 (schema-valid)


def cidrsubnet(prefix: str, newbits: int, netnum: int) -> str:
    network = _network(prefix)
    newbits, netnum = _int_arg(newbits), _int_arg(netnum)
    if newbits < 0:
        raise CatalogError(f"newbits: {newbits} is negative")
    length = network.prefixlen + newbits
    if length > network.max_prefixlen:
        raise CatalogError(f"newbits: {prefix} has {network.max_prefixlen - network.prefixlen} bits left, "
                           f"it cannot be extended by {newbits}")
    if not 0 <= netnum < 2 ** newbits:
        raise CatalogError(f"netnum: {netnum} does not fit in {newbits} new bits (0 to {2 ** newbits - 1})")
    base = int(network.network_address) | (netnum << (network.max_prefixlen - length))
    return str(ipaddress.ip_network((base, length)))


def cidrhost(prefix: str, hostnum: int) -> str:
    network = _network(prefix)
    hostnum = _int_arg(hostnum)
    size = 2 ** (network.max_prefixlen - network.prefixlen)
    number = hostnum + size if hostnum < 0 else hostnum
    if not 0 <= number < size:
        raise CatalogError(f"hostnum: {prefix} has {size} addresses, there is no host numbered {hostnum}")
    return str(type(network.network_address)(int(network.network_address) + number))


def cidrnetmask(prefix: str) -> str:
    network = _network(prefix)
    if network.version != 4:
        raise CatalogError(f"prefix: {prefix} is IPv6, which has no netmask")
    return str(network.netmask)


# --------------------------------------------------------------------------- time

_RFC3339 = re.compile(
    r"(?P<y>[0-9]{4})-(?P<mo>[0-9]{2})-(?P<d>[0-9]{2})T(?P<h>[0-9]{2}):(?P<mi>[0-9]{2}):(?P<s>[0-9]{2})"
    r"(?:\.(?P<f>[0-9]{1,9}))?(?P<z>Z|[+-][0-9]{2}:[0-9]{2})"
)


class _Timestamp:
    """An RFC 3339 timestamp: its wall time at its own offset, nanoseconds,
    and the offset as written (kept in the output)."""

    def __init__(self, text: str, name: str):
        m = _RFC3339.fullmatch(text)
        if m is None:
            raise CatalogError(f"{name}: {text!r} is not an RFC 3339 timestamp (YYYY-MM-DDThh:mm:ss[.f](Z|±hh:mm))")
        z = m["z"]
        if z != "Z" and (int(z[1:3]) > 23 or int(z[4:6]) > 59):
            raise CatalogError(f"{name}: {text!r} has an invalid UTC offset")
        try:
            self.wall = _dt.datetime(int(m["y"]), int(m["mo"]), int(m["d"]), int(m["h"]), int(m["mi"]), int(m["s"]))
        except ValueError as exc:
            raise CatalogError(f"{name}: {text!r} is not a valid date and time ({exc})") from None
        self.digits = len(m["f"] or "")
        self.nanos = int((m["f"] or "0").ljust(9, "0"))
        self.zone = z
        self.offset = 0 if z == "Z" else (1 if z[0] == "+" else -1) * (int(z[1:3]) * 60 + int(z[4:6]))

    def text(self) -> str:
        out = self.wall.strftime("%Y-%m-%dT%H:%M:%S")
        if self.nanos or self.digits:
            frac = f"{self.nanos:09d}".rstrip("0")
            out += "." + frac.ljust(self.digits, "0")
        return out + self.zone


_ISO_DURATION = re.compile(
    r"(?P<sign>[-+]?)P(?:(?P<w>[0-9]+)W)?(?:(?P<d>[0-9]+)D)?"
    r"(?:T(?:(?P<h>[0-9]+)H)?(?:(?P<m>[0-9]+)M)?(?:(?P<s>[0-9]+)(?:\.(?P<f>[0-9]{1,9}))?S)?)?"
)
_GO_UNITS = {"ns": 1, "us": 10**3, "µs": 10**3, "μs": 10**3, "ms": 10**6, "s": 10**9, "m": 60 * 10**9,
             "h": 3600 * 10**9}
_GO_PART = re.compile(r"([0-9]*)(?:\.([0-9]*))?([a-zµμ]+)")


def _duration_nanos(text: str) -> int:
    """A duration in nanoseconds: ISO 8601 (``PT1H30M``, ``-PT20M``; days
    and weeks are fixed-length, months and years refused) or Go's
    ``time.ParseDuration`` syntax (``1h30m``, ``-1.5h``; fractions exact,
    truncated to the nanosecond)."""
    body = text.lstrip("+-")
    if body.startswith("P"):
        m = _ISO_DURATION.fullmatch(text)
        if m is None:
            if re.fullmatch(r"[-+]?P(?:[0-9.]+[YMWD])*(?:T.*)?", text) and re.search(r"P[^T]*[0-9.]+[YM]", text):
                raise CatalogError(f"duration: {text!r} uses calendar units (years, months), which have no fixed "
                                   "length")
            raise CatalogError(f"duration: {text!r} is not an ISO 8601 duration (PnWnDTnHnMn[.f]S)")
        parts = [m[k] for k in ("w", "d", "h", "m", "s")]
        if all(p is None for p in parts) or text.endswith("T"):
            raise CatalogError(f"duration: {text!r} has no component")
        seconds = (int(m["w"] or 0) * 7 * 86400 + int(m["d"] or 0) * 86400 + int(m["h"] or 0) * 3600
                   + int(m["m"] or 0) * 60 + int(m["s"] or 0))
        nanos = seconds * 10**9 + int((m["f"] or "0").ljust(9, "0"))
        return -nanos if m["sign"] == "-" else nanos
    sign = -1 if text.startswith("-") else 1
    rest = text[1:] if text[:1] in "+-" else text
    if rest == "0":
        return 0
    if not rest:
        raise CatalogError(f"duration: {text!r} is not a duration")
    total = Fraction(0)
    pos = 0
    while pos < len(rest):
        m = _GO_PART.match(rest, pos)
        if m is None or (not m[1] and not m[2]) or m[3] not in _GO_UNITS:
            raise CatalogError(f"duration: {text!r} is not a duration (ISO 8601 PT1H30M, or 1h30m with units "
                               "ns us ms s m h)")
        number = Fraction(int(m[1] or "0")) + (Fraction(int(m[2]), 10 ** len(m[2])) if m[2] else 0)
        total += number * _GO_UNITS[m[3]]
        pos = m.end()
    return sign * math.floor(total)


def timeadd(timestamp: str, duration: str) -> str:
    ts = _Timestamp(timestamp, "timestamp")
    total = ts.nanos + _duration_nanos(duration)
    seconds, nanos = divmod(total, 10**9)
    try:
        wall = ts.wall + _dt.timedelta(seconds=seconds)
    except OverflowError:
        raise CatalogError(f"duration: {timestamp} + {duration} is outside years 0001 to 9999") from None
    ts.wall, ts.nanos = wall, nanos
    return ts.text()


# English names whatever the process locale (not ``calendar``'s, which follow it)
_MONTHS = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December"]
_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _offset(minutes: int, colon: bool) -> str:
    sign = "-" if minutes < 0 else "+"
    h, m = divmod(abs(minutes), 60)
    return f"{sign}{h:02d}:{m:02d}" if colon else f"{sign}{h:02d}{m:02d}"


def _format_verb(verb: str, ts: _Timestamp) -> str:
    w = ts.wall
    hour12 = w.hour % 12 or 12
    table: dict[str, Callable[[], str]] = {
        "YYYY": lambda: f"{w.year:04d}", "YY": lambda: f"{w.year % 100:02d}",
        "MMMM": lambda: _MONTHS[w.month], "MMM": lambda: _MONTHS[w.month][:3],
        "MM": lambda: f"{w.month:02d}", "M": lambda: str(w.month),
        "DD": lambda: f"{w.day:02d}", "D": lambda: str(w.day),
        "EEEE": lambda: _DAYS[w.weekday()], "EEE": lambda: _DAYS[w.weekday()][:3],
        "hh": lambda: f"{w.hour:02d}", "h": lambda: str(w.hour),
        "HH": lambda: f"{hour12:02d}", "H": lambda: str(hour12),
        "AA": lambda: "AM" if w.hour < 12 else "PM", "aa": lambda: "am" if w.hour < 12 else "pm",
        "mm": lambda: f"{w.minute:02d}", "m": lambda: str(w.minute),
        "ss": lambda: f"{w.second:02d}", "s": lambda: str(w.second),
        "ZZZZZ": lambda: _offset(ts.offset, True), "ZZZZ": lambda: _offset(ts.offset, False),
        "ZZZ": lambda: "UTC" if ts.offset == 0 else _offset(ts.offset, False),
        "Z": lambda: "Z" if ts.offset == 0 else _offset(ts.offset, True),
    }
    fn = table.get(verb)
    if fn is None:
        raise CatalogError(f"spec: {verb!r} is not a formatdate sequence (YYYY YY MMMM MMM MM M DD D EEEE EEE hh h "
                           "HH H AA aa mm m ss s ZZZZZ ZZZZ ZZZ Z; quote literal letters with ')")
    return fn()


def _is_letter(ch: str) -> bool:
    return "a" <= ch <= "z" or "A" <= ch <= "Z"


def formatdate(spec: str, timestamp: str) -> str:
    """Terraform's ``formatdate``: runs of one ASCII letter are sequences,
    ``'…'`` is literal text (``''`` a quote, inside or outside), any other
    character is copied."""
    ts = _Timestamp(timestamp, "timestamp")
    out: list[str] = []
    i = 0
    while i < len(spec):
        ch = spec[i]
        if ch == "'":
            if spec.startswith("''", i):
                out.append("'")
                i += 2
                continue
            j = i + 1
            text: list[str] = []
            while True:
                if j >= len(spec):
                    raise CatalogError("spec: an unterminated quoted literal")
                if spec.startswith("''", j):
                    text.append("'")
                    j += 2
                elif spec[j] == "'":
                    break
                else:
                    text.append(spec[j])
                    j += 1
            out.append("".join(text))
            i = j + 1
        elif _is_letter(ch):
            j = i
            while j < len(spec) and spec[j] == ch:
                j += 1
            out.append(_format_verb(spec[i:j], ts))
            i = j
        else:
            out.append(ch)
            i += 1
    return "".join(out)


# --------------------------------------------------------------------------- templatefile (FN6)


def templatefile(template: str, vars: dict[str, Any]) -> str:  # noqa: A002 - the parameter's name
    """20 § templatefile@1: Terraform's template language over the text given."""
    from .templates import TemplateError, render

    try:
        return render(template, vars)
    except TemplateError as exc:
        raise CatalogError(str(exc)) from None
    except RecursionError:
        raise CatalogError("template: nested too deeply to render") from None


# --------------------------------------------------------------------------- the catalog

CATALOG: dict[str, Callable[..., Any]] = {
    "buldoz::base64encode@1": base64encode,
    "buldoz::base64decode@1": base64decode,
    "buldoz::jsonencode@1": jsonencode,
    "buldoz::jsondecode@1": jsondecode,
    "buldoz::yamlencode@1": yamlencode,
    "buldoz::yamldecode@1": yamldecode,
    "buldoz::sha256@1": _digest("sha256"),
    "buldoz::sha1@1": _digest("sha1"),
    "buldoz::md5@1": _digest("md5"),
    "buldoz::hmac@1": hmac,
    "buldoz::cidrsubnet@1": cidrsubnet,
    "buldoz::cidrhost@1": cidrhost,
    "buldoz::cidrnetmask@1": cidrnetmask,
    "buldoz::timeadd@1": timeadd,
    "buldoz::formatdate@1": formatdate,
    "buldoz::templatefile@1": templatefile,
}
