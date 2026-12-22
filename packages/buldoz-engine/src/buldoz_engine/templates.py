"""``buldoz::templatefile@1``: Terraform's template language (20 § templatefile@1).

The engine-side function takes the template **text** and a ``vars`` object
and renders it as Terraform renders a ``.tftpl`` file (``hclsyntax.ParseTemplate``
then evaluation over ``vars``): ``${…}`` interpolation, ``%{ if }`` /
``%{ else }`` / ``%{ endif }``, ``%{ for k, v in … }`` / ``%{ endfor }``,
``~`` strip markers, ``$${`` / ``%%{`` escapes, and the HCL expression
grammar inside (literals, quoted and heredoc templates, tuples, objects,
attribute and index access, legacy ``.0`` indexes, ``.*`` and ``[*]``
splats, ``for`` expressions, unary and binary operators, conditionals,
function calls with ``...`` expansion, comments).

Reproduced from hashicorp/hcl (``hclsyntax``) and zclconf/go-cty, where a
``.tftpl`` file can see the difference:

- **Scanning.** Literal text is scanned in HCL's tokens — a run of
  characters up to and including one newline, a lone ``$`` or ``%``, an
  escape — and strip markers trim the **adjacent token only**: ``~}`` trims
  the leading whitespace of the next token (so up to and including the
  first newline), ``${~`` / ``%{~`` the trailing whitespace of the previous
  token (the spaces before it on its line, or the newline ending the
  previous line when the marker starts a line). Whitespace is Go's
  ``unicode.IsSpace``. Bare template text has no backslash escapes. One
  leading byte order mark is skipped; from a carriage return not followed
  by a newline, the rest of the template is literal text (HCL's scanner;
  inside an expression or a heredoc it is an invalid character).
- **Values.** cty's: numbers are 512-bit binary floats rounded to nearest
  even after every operation, written as Go's ``big.Float.Text('f', -1)``
  (the shortest decimal that reads back, never an exponent; a computed
  negative zero is ``-0``); strings are
  NFC-normalized; conversions are cty's unsafe ones (``"5" + 1`` is 6,
  ``"true"`` / ``"1"`` are true where a bool is needed, numbers and bools
  interpolate as their text); ``==`` compares without conversion
  (``1 == "1"`` is false); objects iterate in lexical key order.
- **Evaluation.** As HCL: an ``if`` directive or conditional evaluates the
  chosen branch for the result (the other's errors are dropped; a
  conditional's two result types are unified as cty does and the result
  converted: ``c ? 1 : "s"`` is ``"1"``), unary operators nest, ``&&`` /
  ``||`` are decided by a controlling operand whatever the other's errors,
  ``%{ for }`` and ``for`` iterate tuples by index and objects by sorted
  key, a splat of null is ``[]`` and of a non-sequence is ``[value]``,
  ``x % 0`` is ``x``.
- **Checks before evaluation** (Terraform's ``templatefile``): every
  ``vars`` key is an identifier, and every variable the template
  references — in any branch — is a key of ``vars``.
- **The result** is converted to a string, as Terraform's
  ``templatestring`` does (a template that is only ``${x}`` gives x's
  text; a null or a collection is an error).

Function calls resolve to the built-in catalog by their Terraform names
(``jsonencode`` is ``buldoz::jsonencode@1``: canonical JSON, not
Terraform's spelling); ``core::`` prefixes are accepted; any other name is
an error naming it; ``templatefile`` cannot recurse.

**Partial rendering** (``render_partial``, the planner's, 20 § Unknowns):
``vars`` may hold plan values known only at apply (``unknown``, an
``interp``, a late-bound ``fn`` or ``cel``). An interpolation whose value is
exactly such a value renders as a part of the result's ``interp``; any other
use of it — a directive's condition or collection, an operator, a function
argument, a traversal into it, a nested string template — raises
``NeedsApply``: the call stays an ``fn`` node, late-bound at apply.

Errors raise ``TemplateError``, its message naming the argument
(``template:<line>:<column>: …`` or ``vars: …``). The behaviour is frozen
by ``buldoz::templatefile@1``'s cases of
``conformance/fixtures/functions/vectors.json`` (rendered by Terraform's
``templatefile``; where buldoz differs on purpose a case says so): a change
is ``templatefile@2``. Partial rendering is FN-08's
(``conformance/functions/test_fn08_templatefile.py``).
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left
from collections.abc import Iterator
from fractions import Fraction
from functools import lru_cache
from typing import Any

__all__ = ["NeedsApply", "TemplateError", "TEMPLATE_FUNCTIONS", "parse", "render", "render_partial"]


class TemplateError(ValueError):
    """A deterministic refusal: a syntax error, a missing variable, an
    evaluation error. The message names the argument (template or vars)."""


class NeedsApply(Exception):
    """Partial rendering met a value known only at apply in a place where
    its content is needed: the whole result is late-bound."""


class Unknown:
    """A ``vars`` value known only at apply (its plan value), while partially rendering."""

    __slots__ = ("value",)

    def __init__(self, value: Any):
        self.value = value


# Terraform's names for the built-in catalog (20 § templatefile@1): the only
# functions a template may call. hmac@1 has no Terraform name.
TEMPLATE_FUNCTIONS = {name: f"buldoz::{name}@1" for name in (
    "jsonencode", "jsondecode", "yamlencode", "yamldecode", "base64encode", "base64decode", "sha256", "sha1",
    "md5", "cidrsubnet", "cidrhost", "cidrnetmask", "timeadd", "formatdate")}

# Go's unicode.IsSpace: the strip markers' notion of whitespace
_SPACE = frozenset("\t\n\v\f\r \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
                   "\u2028\u2029\u202f\u205f\u3000")


def _lstrip(s: str) -> str:
    i = 0
    while i < len(s) and s[i] in _SPACE:
        i += 1
    return s[i:]


def _rstrip(s: str) -> str:
    j = len(s)
    while j > 0 and s[j - 1] in _SPACE:
        j -= 1
    return s[:j]


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def _is_ident_start(ch: str) -> bool:
    return ch == "_" or ch.isidentifier()


def _is_ident_continue(ch: str) -> bool:
    return ch == "-" or ("a" + ch).isidentifier()


def valid_identifier(name: str) -> bool:
    """hclsyntax.ValidIdentifier: (ID_Start | _) (ID_Continue | -)*."""
    return bool(name) and _is_ident_start(name[0]) and all(_is_ident_continue(c) for c in name[1:])


# --------------------------------------------------------------------------- numbers (cty)

_PREC = 512  # cty parses numbers into 512-bit big.Floats, ToNearestEven


def _round(q: Fraction) -> Fraction:
    """``q`` rounded to a 512-bit binary mantissa, ties to even (big.Float)."""
    if q == 0:
        return Fraction(0)
    negative = q < 0
    n, d = abs(q.numerator), q.denominator
    e = n.bit_length() - d.bit_length() - _PREC
    while True:
        num, den = (n, d << e) if e >= 0 else (n << -e, d)
        if num >= den << _PREC:
            e += 1
        elif num < den << (_PREC - 1):
            e -= 1
        else:
            break
    m, r = divmod(num, den)
    if 2 * r > den or (2 * r == den and m & 1):
        m += 1
    out = Fraction(m << e) if e >= 0 else Fraction(m, 1 << -e)
    return -out if negative else out


_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _parse_number(text: str) -> Fraction | None:
    """cty.ParseNumberVal (big.ParseFloat base 10), or None. Infinities refused."""
    if not _NUMBER.fullmatch(text):
        return None
    return _signed(_round(Fraction(text)), text.startswith("-"))


class _NegativeZero(Fraction):
    """big.Float's -0: what ``-0``, ``0 * -1`` or ``-x`` (x = 0) give, written
    ``-0``. Equal to 0; a catalog argument (I-JSON) gets 0. JSON ``vars``
    never hold it (JCS writes -0 as 0)."""

    __slots__ = ()


NEGATIVE_ZERO = _NegativeZero(0)


def _negative(q: Fraction) -> bool:
    return q < 0 or q is NEGATIVE_ZERO


def _signed(q: Fraction, negative: bool) -> Fraction:
    """A zero result with big.Float's sign (other results carry their own)."""
    if q != 0:
        return q
    return NEGATIVE_ZERO if negative else Fraction(0)


def _neg(q: Fraction) -> Fraction:
    return _signed(_round(-q), not _negative(q))


def _add(a: Fraction, b: Fraction) -> Fraction:
    """big.Float addition: an exact zero sum is +0 unless both operands are -0."""
    return _signed(_round(a + b), a is NEGATIVE_ZERO and b is NEGATIVE_ZERO)


def _decimal(q: Fraction) -> tuple[str, int]:
    """(digits, exp) of a dyadic ``q > 0``: q = 0.d1d2… × 10^exp, no trailing zeros."""
    n, d = q.numerator, q.denominator
    k = d.bit_length() - 1  # d is a power of two
    digits = str(n * 5 ** k)
    exp = len(digits) - k
    stripped = digits.rstrip("0")
    return stripped, exp


def _at(digits: str, exp: int, position: int) -> str:
    """The digit of 0.<digits> × 10^exp at decimal position ``position``
    (1 = the first digit after the point of 10^0), '0' outside."""
    i = position + exp - 1
    return digits[i] if 0 <= i < len(digits) else "0"


def number_text(q: Fraction) -> str:
    """big.Float.Text('f', -1) of a 512-bit float: the shortest decimal that
    reads back as the same float, in positional notation."""
    if q is NEGATIVE_ZERO:
        return "-0"
    if q.denominator == 1 and abs(q.numerator).bit_length() <= _PREC:
        return str(q.numerator)
    sign = "-" if q < 0 else ""
    a = abs(q)
    n, d = a.numerator, a.denominator
    # a = m × 2^e with 2^511 <= m < 2^512
    e = n.bit_length() - d.bit_length() - _PREC
    while True:
        num, den = (n, d << e) if e >= 0 else (n << -e, d)
        if num >= den << _PREC:
            e += 1
        elif num < den << (_PREC - 1):
            e -= 1
        else:
            break
    m = num // den

    def dyadic(mant: int, ex: int) -> Fraction:
        return Fraction(mant << ex) if ex >= 0 else Fraction(mant, 1 << -ex)

    digits, exp = _decimal(a)
    lo_digits, lo_exp = _decimal(dyadic(2 * m - 1, e - 1))
    up_digits, up_exp = _decimal(dyadic(2 * m + 1, e - 1))
    inclusive = m % 2 == 0
    lo_last = len(lo_digits) - lo_exp  # decimal position of lower's last digit
    up_last = len(up_digits) - up_exp
    out_digits, out_exp = digits, exp
    for i in range(len(digits)):
        position = i + 1 - exp  # decimal position of digits[i]
        mdig, ldig, udig = digits[i], _at(lo_digits, lo_exp, position), _at(up_digits, up_exp, position)
        okdown = ldig != mdig or (inclusive and position == lo_last)
        okup = mdig != udig and (inclusive or int(mdig) + 1 < int(udig) or position < up_last)
        if okdown and okup:
            out_digits, out_exp = _round_digits(digits, exp, i + 1, "nearest")
            break
        if okdown:
            out_digits, out_exp = _round_digits(digits, exp, i + 1, "down")
            break
        if okup:
            out_digits, out_exp = _round_digits(digits, exp, i + 1, "up")
            break
    return sign + _fixed(out_digits, out_exp)


def _round_digits(digits: str, exp: int, n: int, how: str) -> tuple[str, int]:
    if n >= len(digits):
        return digits, exp
    if how == "nearest":
        if digits[n] == "5" and n + 1 == len(digits):
            up = n > 0 and int(digits[n - 1]) % 2 == 1
        else:
            up = digits[n] >= "5"
        how = "up" if up else "down"
    if how == "down":
        return digits[:n].rstrip("0") or "0", exp
    value = int(digits[:n]) + 1
    text = str(value)
    if len(text) > n:  # 999 → 1000
        exp += 1
    return text.rstrip("0"), exp


def _fixed(digits: str, exp: int) -> str:
    """0.<digits> × 10^exp in positional notation (Go's %f with just enough digits)."""
    if digits in ("", "0"):
        return "0"
    if exp <= 0:
        return "0." + "0" * -exp + digits
    if exp >= len(digits):
        return digits + "0" * (exp - len(digits))
    return digits[:exp] + "." + digits[exp:]


# --------------------------------------------------------------------------- the value domain
# null: None; bool; number: Fraction (512-bit); string: str (NFC); tuple: list;
# object: dict; Unknown while partially rendering.


def from_plain(value: Any) -> Any:
    """A plain JSON value (``vars``, a catalog result) as a template value."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return _nfc(value)
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return _round(Fraction(repr(value)))  # the shortest spelling, as cty parses JSON numbers
    if isinstance(value, list):
        return [from_plain(v) for v in value]
    if isinstance(value, dict):
        return {_nfc(k): from_plain(v) for k, v in value.items()}
    raise TemplateError(f"vars: a {type(value).__name__} is not a JSON value")


def from_plan(value: Any) -> Any:
    """A plan value (partial rendering): ``lit`` is data, any other tagged
    value (unknown, interp, fn, cel) is known only at apply."""
    if isinstance(value, dict):
        tag = value.get("$t")
        if tag == "lit":
            return from_plain(value.get("v"))
        if tag is not None:
            return Unknown(value)
        return {_nfc(k): from_plan(v) for k, v in value.items()}
    if isinstance(value, list):
        return [from_plan(v) for v in value]
    return from_plain(value)


_MAX_SAFE = 2 ** 53 - 1


def _holds_unknown(value: Any) -> bool:
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, Unknown):
            return True
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            stack.extend(item.values())
    return False


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, Fraction):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "tuple"
    if isinstance(value, dict):
        return "object"
    return "unknown"


# --------------------------------------------------------------------------- AST


class Node:
    __slots__ = ("pos",)


class Lit(Node):
    __slots__ = ("value",)

    def __init__(self, value: Any, pos: int):
        self.value, self.pos = value, pos


class Tmpl(Node):
    """A template: literal strings and template nodes; ``wrap`` when it is a
    single interpolation (its value passes through, unconverted)."""

    __slots__ = ("parts", "wrap")

    def __init__(self, parts: list[Any], wrap: bool, pos: int):
        self.parts, self.wrap, self.pos = parts, wrap, pos


class Interp(Node):
    __slots__ = ("expr",)

    def __init__(self, expr: Node, pos: int):
        self.expr, self.pos = expr, pos


class If(Node):
    __slots__ = ("cond", "then", "otherwise")

    def __init__(self, cond: Node, then: list[Any], otherwise: list[Any], pos: int):
        self.cond, self.then, self.otherwise, self.pos = cond, then, otherwise, pos


class ForDirective(Node):
    __slots__ = ("key", "val", "coll", "body")

    def __init__(self, key: str | None, val: str, coll: Node, body: list[Any], pos: int):
        self.key, self.val, self.coll, self.body, self.pos = key, val, coll, body, pos


class Var(Node):
    __slots__ = ("name",)

    def __init__(self, name: str, pos: int):
        self.name, self.pos = name, pos


class Item(Node):
    """A splat's current element (HCL's AnonSymbolExpr)."""

    __slots__ = ("splat",)

    def __init__(self, pos: int):
        self.splat, self.pos = None, pos


class Attr(Node):
    __slots__ = ("obj", "name")

    def __init__(self, obj: Node, name: str, pos: int):
        self.obj, self.name, self.pos = obj, name, pos


class Index(Node):
    __slots__ = ("obj", "key")

    def __init__(self, obj: Node, key: Node, pos: int):
        self.obj, self.key, self.pos = obj, key, pos


class Splat(Node):
    __slots__ = ("source", "each", "item")

    def __init__(self, source: Node, each: Node, item: Item, pos: int):
        self.source, self.each, self.item, self.pos = source, each, item, pos


class Call(Node):
    __slots__ = ("name", "args", "expand")

    def __init__(self, name: str, args: list[Node], expand: bool, pos: int):
        self.name, self.args, self.expand, self.pos = name, args, expand, pos


class TupleCons(Node):
    __slots__ = ("items",)

    def __init__(self, items: list[Node], pos: int):
        self.items, self.pos = items, pos


class ObjectCons(Node):
    """``items``: (key, value); a key that is a bare name is that name, a
    parenthesized or other expression is evaluated."""

    __slots__ = ("items",)

    def __init__(self, items: list[tuple[Node, Node]], pos: int):
        self.items, self.pos = items, pos


class ForExpr(Node):
    __slots__ = ("key", "val", "coll", "key_expr", "val_expr", "cond", "group")

    def __init__(self, key: str | None, val: str, coll: Node, key_expr: Node | None, val_expr: Node,
                 cond: Node | None, group: bool, pos: int):
        self.key, self.val, self.coll, self.key_expr, self.val_expr = key, val, coll, key_expr, val_expr
        self.cond, self.group, self.pos = cond, group, pos


class Unary(Node):
    __slots__ = ("op", "operand")

    def __init__(self, op: str, operand: Node, pos: int):
        self.op, self.operand, self.pos = op, operand, pos


class Binary(Node):
    __slots__ = ("op", "left", "right")

    def __init__(self, op: str, left: Node, right: Node, pos: int):
        self.op, self.left, self.right, self.pos = op, left, right, pos


class Cond(Node):
    __slots__ = ("cond", "then", "otherwise")

    def __init__(self, cond: Node, then: Node, otherwise: Node, pos: int):
        self.cond, self.then, self.otherwise, self.pos = cond, then, otherwise, pos


class Paren(Node):
    __slots__ = ("expr",)

    def __init__(self, expr: Node, pos: int):
        self.expr, self.pos = expr, pos


# --------------------------------------------------------------------------- parsing


class Template:
    """A parsed template: its root ``Tmpl`` and source (for positions)."""

    def __init__(self, root: Tmpl, source: _Source):
        self.root, self.source = root, source


class _Source:
    def __init__(self, text: str):
        self.text = text
        self.newlines = [i for i, ch in enumerate(text) if ch == "\n"]

    def where(self, pos: int) -> str:
        line = bisect_left(self.newlines, pos)
        start = self.newlines[line - 1] + 1 if line else 0
        return f"{line + 1}:{pos - start + 1}"


class _Token:
    __slots__ = ("kind", "text", "start", "end", "newline")

    def __init__(self, kind: str, text: str, start: int, end: int, newline: bool):
        self.kind, self.text, self.start, self.end, self.newline = kind, text, start, end, newline


_PUNCT = ("...", "==", "!=", ">=", "<=", "&&", "||", "::", "=>", "~}")
_SINGLE = set("[](){}.,*/%+-=<>!?:")
_NUMBER_LIT = re.compile(r"[0-9](?:[0-9]|\.(?=[0-9])|[eE][+-]?[0-9])*")
_HEREDOC = re.compile(r"<<(-?)([^\W\d]|_)([\w-]*)\r?\n")
_LEVELS = [("||",), ("&&",), ("==", "!="), (">", ">=", "<", "<="), ("+", "-"), ("*", "/", "%")]


class _Parser:
    def __init__(self, text: str):
        self.s = text
        self.source = _Source(text)
        self.pos = 0
        self._peeked: _Token | None = None

    def fail(self, pos: int, message: str) -> TemplateError:
        return TemplateError(f"template:{self.source.where(pos)}: {message}")

    # ---------------------------------------------------------------- template text

    def template(self, pos: int, mode: str, marker: str = "", flush: bool = False) -> tuple[Tmpl, int]:
        """Template text from ``pos``: ``bare`` (to the end), ``quoted`` (to
        the closing quote) or ``heredoc`` (to the line holding ``marker``).
        Returns the template and the position after it."""
        s, start = self.s, pos
        tokens: list[Any] = []  # ["lit", text] | ("interp", expr, pos) | (kind, …, pos) directives
        ltrim_next = can_trim_next = False
        line_start = True  # heredoc: at the start of a line
        while True:
            ltrim, ltrim_next = ltrim_next, False
            can_trim_prev, can_trim_next = can_trim_next, False
            if mode == "bare" and pos >= len(s):
                break
            if mode == "quoted":
                if pos >= len(s):
                    raise self.fail(start - 1, "unterminated template string: no closing quote")
                if s[pos] == '"':
                    pos += 1
                    break
            if mode == "heredoc":
                if pos >= len(s):
                    raise self.fail(start, f"unterminated heredoc: no line holding only {marker}")
                if line_start:
                    end = s.find("\n", pos)
                    line = s[pos:] if end < 0 else s[pos:end + 1]
                    if line.strip(" \t\r\n") == marker:
                        pos = len(s) if end < 0 else end  # the newline after the marker is not the heredoc's
                        break
            if s.startswith(("${", "%{"), pos):
                opener = pos
                trim_prev = s.startswith("~", pos + 2)
                pos += 3 if trim_prev else 2
                if trim_prev and can_trim_prev and tokens and isinstance(tokens[-1], list):
                    tokens[-1][1] = _rstrip(tokens[-1][1])
                if s[opener] == "$":
                    self.pos, self._peeked = pos, None
                    expr = self.expression()
                    pos, ltrim_next = self.close(opener, "interpolation")
                    tokens.append(("interp", expr, opener))
                else:
                    token, pos, ltrim_next = self.directive(pos, opener)
                    tokens.append(token)
                line_start = False
                continue
            text, pos = self.literal(pos, mode)
            if ltrim:
                text = _lstrip(text)
            tokens.append(["lit", text, pos])
            can_trim_next = True
            line_start = s[pos - 1] == "\n"
        if not tokens:
            tokens.append(["lit", "", pos])
        if flush:
            _flush(tokens)
        _meld(tokens)
        wrap = len(tokens) == 1 and isinstance(tokens[0], tuple) and tokens[0][0] == "interp"
        parts, i = self.nest(tokens, 0, None)
        return Tmpl(parts, wrap, start), pos

    def literal(self, pos: int, mode: str) -> tuple[str, int]:
        """One literal token of HCL's scanner, unescaped: an escape (``$${``,
        ``%%{``), a lone ``$`` or ``%``, or a run of other characters up to
        and including one newline (bare, heredoc) or a closing quote
        (quoted, with backslash escapes)."""
        s = self.s
        ch = s[pos]
        if ch in "$%":
            if s.startswith(ch + ch + "{", pos):
                return ch + "{", pos + 3
            return ch, pos + 1
        out: list[str] = []
        i = pos
        while i < len(s):
            ch = s[i]
            if ch in "$%":
                break
            if mode == "quoted":
                if ch == '"':
                    break
                if ch in "\r\n":
                    raise self.fail(i, "unterminated template string: a quoted string cannot hold a line break "
                                       "(use \\n, or a heredoc)")
                if ch == "\\":
                    piece, i = self.escape(i)
                    out.append(piece)
                    continue
                out.append(ch)
                i += 1
                continue
            if ch == "\n":
                out.append(ch)
                i += 1
                break
            if ch == "\r":
                if s.startswith("\r\n", i):
                    out.append("\r\n")
                    i += 2
                    break
                if mode == "heredoc":
                    raise self.fail(i, "invalid character: a carriage return not followed by a newline")
                # HCL's scanner: from a lone carriage return to the end, the
                # template is one literal token (no sequence is recognized)
                out.append(s[i:])
                i = len(s)
                break
            out.append(ch)
            i += 1
        return "".join(out), i

    def escape(self, i: int) -> tuple[str, int]:
        s = self.s
        sel = s[i + 1:i + 2]
        simple = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
        if sel in simple:
            return simple[sel], i + 2
        if sel in ("u", "U"):
            size = 4 if sel == "u" else 8
            hexa = s[i + 2:i + 2 + size]
            if len(hexa) != size or not all(c in "0123456789abcdefABCDEF" for c in hexa):
                raise self.fail(i, f"invalid escape sequence: \\{sel} must be followed by {size} hexadecimal digits")
            code = int(hexa, 16)
            if code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
                raise self.fail(i, f"invalid escape sequence: cannot encode character U+{code:04x} in UTF-8")
            return chr(code), i + 2 + size
        raise self.fail(i, f"invalid escape sequence: {sel!r} is not a valid escape sequence selector")

    def close(self, opener: int, what: str) -> tuple[int, bool]:
        """The ``}`` or ``~}`` ending a sequence: (position after it, strip next)."""
        token = self.peek()
        if token.kind == "punct" and token.text in ("}", "~}"):
            self.pos, self._peeked = token.end, None
            return token.end, token.text == "~}"
        if token.kind == "eof":
            raise self.fail(opener, f"unclosed template {what}: no closing brace before the end of the template")
        if token.kind == "punct" and token.text == ":" and what == "interpolation":
            raise self.fail(token.start, "extra characters after interpolation expression: a colon is not "
                                         "expected here (to write ${ literally, escape it as $${)")
        raise self.fail(token.start, f"extra characters after {what} expression: expected a closing brace (to "
                                     "write ${ or %{ literally, escape it as $${ or %%{)")

    def directive(self, pos: int, opener: int) -> tuple[tuple, int, bool]:
        self.pos, self._peeked = pos, None
        keyword = self.peek()
        if keyword.kind != "ident":
            raise self.fail(keyword.start, "invalid template directive: a keyword (if, for, else, endif, endfor) "
                                           "is expected after %{")
        self.advance(keyword)
        kw = keyword.text
        if kw == "if":
            token: tuple = ("if", self.expression(), opener)
        elif kw in ("else", "endif", "endfor"):
            token = (kw, opener)
        elif kw == "for":
            first = self.peek()
            if first.kind != "ident":
                raise self.fail(first.start, "invalid for directive: a variable name is expected after 'for'")
            self.advance(first)
            key, val = None, first.text
            if self.peek_punct(","):
                self.advance(self.peek())
                second = self.peek()
                if second.kind != "ident":
                    raise self.fail(second.start, "invalid for directive: a value variable name is expected after "
                                                  "the comma")
                self.advance(second)
                key, val = first.text, second.text
            word = self.peek()
            if word.kind != "ident" or word.text != "in":
                raise self.fail(word.start, "invalid for directive: 'in' is expected after the names")
            self.advance(word)
            token = ("for", key, val, self.expression(), opener)
        else:
            suggestion = _suggest(kw, ("if", "for", "else", "endif", "endfor"))
            raise self.fail(keyword.start, f"invalid template control keyword: {kw!r} is not if, for, else, endif "
                                           f"or endfor{suggestion}")
        end, strip = self.close(opener, f"{kw} marker")
        return token, end, strip

    def nest(self, tokens: list[Any], i: int, until: tuple[str, int] | None) -> tuple[list[Any], int]:
        """HCL's templateParser: the flat tokens as nested if/for nodes."""
        parts: list[Any] = []
        while i < len(tokens):
            token = tokens[i]
            if isinstance(token, list):
                parts.append(token[1])
                i += 1
                continue
            kind = token[0]
            if kind == "interp":
                parts.append(Interp(token[1], token[2]))
                i += 1
            elif kind == "if":
                then, i = self.nest(tokens, i + 1, ("if", token[2]))
                otherwise: list[Any] = []
                if tokens[i - 1][0] == "else":
                    otherwise, i = self.nest(tokens, i, ("else", token[2]))
                parts.append(If(token[1], then or [""], otherwise or [""], token[2]))
            elif kind == "for":
                body, i = self.nest(tokens, i + 1, ("for", token[4]))
                parts.append(ForDirective(token[1], token[2], token[3], body or [""], token[4]))
            else:  # else, endif, endfor
                if until is None:
                    raise self.fail(token[-1], f"unexpected {kind} directive: the template's directives are "
                                               "unbalanced")
                opened = until[0]
                where = self.source.where(until[-1])
                if opened == "if" and kind in ("else", "endif"):
                    return parts, i + 1
                if opened == "else" and kind == "endif":
                    return parts, i + 1
                if opened == "else" and kind == "else":
                    raise self.fail(token[-1], f"unexpected else directive: already in the else clause of the if "
                                               f"at {where}")
                if opened == "for" and kind == "endfor":
                    return parts, i + 1
                expected = "endfor" if opened == "for" else "endif"
                raise self.fail(token[-1], f"unexpected {kind} directive: expected the {expected} of the "
                                           f"{'for' if opened == 'for' else 'if'} at {where}")
        if until is not None:
            opened = "for" if until[0] == "for" else "if"
            end = "endfor" if opened == "for" else "endif"
            raise self.fail(until[-1], f"unexpected end of template: the {opened} directive has no {end}")
        return parts, i

    # ---------------------------------------------------------------- tokens

    def peek(self) -> _Token:
        if self._peeked is not None:
            return self._peeked
        s, i = self.s, self.pos
        newline = False
        while i < len(s):
            ch = s[i]
            if ch in " \t" or s.startswith("\r\n", i):
                i += 1
            elif ch == "\n":
                newline = True
                i += 1
            elif ch == "#" or s.startswith("//", i):
                end = s.find("\n", i)
                i = len(s) if end < 0 else end
            elif s.startswith("/*", i):
                end = s.find("*/", i + 2)
                if end < 0:
                    raise self.fail(i, "unterminated comment")
                newline = newline or "\n" in s[i:end]
                i = end + 2
            else:
                break
        if i >= len(s):
            token = _Token("eof", "", i, i, newline)
        else:
            ch = s[i]
            m = _NUMBER_LIT.match(s, i) if ch.isdigit() and ch.isascii() else None
            h = _HEREDOC.match(s, i) if ch == "<" else None
            if m:
                token = _Token("number", m.group(), i, m.end(), newline)
            elif _is_ident_start(ch):
                j = i + 1
                while j < len(s) and _is_ident_continue(s[j]):
                    j += 1
                token = _Token("ident", s[i:j], i, j, newline)
            elif ch == '"':
                token = _Token("quote", ch, i, i + 1, newline)
            elif h:
                token = _Token("heredoc", h.group(), i, h.end(), newline)
            else:
                for p in _PUNCT:
                    if s.startswith(p, i):
                        token = _Token("punct", p, i, i + len(p), newline)
                        break
                else:
                    if ch in _SINGLE:
                        token = _Token("punct", ch, i, i + 1, newline)
                    else:
                        raise self.fail(i, f"invalid character {ch!r} in an expression")
        self._peeked = token
        return token

    def advance(self, token: _Token) -> None:
        self.pos, self._peeked = token.end, None

    def peek_punct(self, *texts: str) -> bool:
        token = self.peek()
        return token.kind == "punct" and token.text in texts

    def expect(self, text: str, what: str) -> _Token:
        token = self.peek()
        if token.kind != "punct" or token.text != text:
            found = "the end of the template" if token.kind == "eof" else repr(token.text)
            raise self.fail(token.start, f"{what}: expected {text!r}, found {found}")
        self.advance(token)
        return token

    # ---------------------------------------------------------------- expressions

    def expression(self) -> Node:
        cond = self.binary(0)
        if self.peek_punct("?"):
            q = self.peek()
            self.advance(q)
            then = self.expression()
            self.expect(":", "conditional expression")
            otherwise = self.expression()
            return Cond(cond, then, otherwise, q.start)
        return cond

    def binary(self, level: int) -> Node:
        if level == len(_LEVELS):
            return self.unary()
        left = self.binary(level + 1)
        while self.peek_punct(*_LEVELS[level]):
            op = self.peek()
            self.advance(op)
            right = self.binary(level + 1)
            left = Binary(op.text, left, right, op.start)
        return left

    def unary(self) -> Node:
        if self.peek_punct("-", "!"):
            op = self.peek()
            self.advance(op)
            return Unary(op.text, self.unary(), op.start)  # `- -x`, `!!x`: HCL nests unary operators
        return self.traversals(self.term())

    def term(self) -> Node:
        token = self.peek()
        kind, text, start = token.kind, token.text, token.start
        if kind == "punct" and text == "(":
            self.advance(token)
            inner = self.expression()
            self.expect(")", "parenthesized expression")
            return Paren(inner, start)
        if kind == "number":
            self.advance(token)
            value = _parse_number(text)
            if value is None:
                raise self.fail(start, f"invalid number literal {text!r}")
            return Lit(value, start)
        if kind == "ident":
            self.advance(token)
            if self.peek_punct("(", "::"):
                return self.call(text, start)
            if text in ("true", "false"):
                return Lit(text == "true", start)
            if text == "null":
                return Lit(None, start)
            return Var(text, start)
        if kind == "quote":
            tmpl, end = self.template(token.end, "quoted")
            self.pos, self._peeked = end, None
            tmpl.pos = start
            return tmpl
        if kind == "heredoc":
            flush = text[2] == "-"
            marker = text[3 if flush else 2:].rstrip("\r\n")
            tmpl, end = self.template(token.end, "heredoc", marker, flush)
            self.pos, self._peeked = end, None
            tmpl.pos = start
            return tmpl
        if kind == "punct" and text == "[":
            return self.tuple_cons()
        if kind == "punct" and text == "{":
            return self.object_cons()
        if kind == "eof":
            raise self.fail(start, "missing expression: expected the start of an expression, found the end of "
                                   "the template")
        raise self.fail(start, f"invalid expression: expected the start of an expression, found {text!r}")

    def call(self, name: str, start: int) -> Node:
        while self.peek_punct("::"):
            self.advance(self.peek())
            part = self.peek()
            if part.kind != "ident":
                raise self.fail(part.start, "missing function name after ::")
            self.advance(part)
            name += "::" + part.text
        self.expect("(", f"call to {name}")
        args: list[Node] = []
        expand = False
        while not self.peek_punct(")"):
            args.append(self.expression())
            if self.peek_punct("..."):
                self.advance(self.peek())
                expand = True
                if not self.peek_punct(")"):
                    raise self.fail(self.peek().start, "the ... expansion must be on the last argument")
                break
            if self.peek_punct(","):
                self.advance(self.peek())
                continue
            if not self.peek_punct(")"):
                raise self.fail(self.peek().start, f"call to {name}: expected a comma or a closing parenthesis")
        self.expect(")", f"call to {name}")
        return Call(name, args, expand, start)

    def traversals(self, node: Node) -> Node:
        while True:
            if self.peek_punct("."):
                dot = self.peek()
                self.advance(dot)
                step = self.peek()
                if step.kind == "ident":
                    self.advance(step)
                    node = Attr(node, step.text, dot.start)
                elif step.kind == "number":
                    self.advance(step)
                    if not step.text.isdigit():
                        raise self.fail(step.start, f"invalid legacy index syntax {step.text!r}: use [{step.text}]")
                    node = Index(node, Lit(Fraction(int(step.text)), step.start), dot.start)
                elif step.kind == "punct" and step.text == "*":
                    self.advance(step)
                    item = Item(dot.start)
                    each: Node = item
                    while self.peek_punct("."):
                        sub_dot = self.peek()
                        self.advance(sub_dot)
                        sub = self.peek()
                        if sub.kind == "ident":
                            self.advance(sub)
                            each = Attr(each, sub.text, sub_dot.start)
                        elif sub.kind == "number" and sub.text.isdigit():
                            self.advance(sub)
                            each = Index(each, Lit(Fraction(int(sub.text)), sub.start), sub_dot.start)
                        elif sub.kind == "punct" and sub.text == "*":
                            raise self.fail(sub.start, "nested splat expression not allowed")
                        else:
                            raise self.fail(sub.start, "invalid attribute name after '.'")
                    node = Splat(node, each, item, dot.start)
                else:
                    raise self.fail(step.start, "invalid attribute name: an attribute name is expected after '.'")
            elif self.peek_punct("["):
                bracket = self.peek()
                self.advance(bracket)
                if self.peek_punct("*"):
                    self.advance(self.peek())
                    self.expect("]", "splat")
                    item = Item(bracket.start)
                    node = Splat(node, self.traversals(item), item, bracket.start)
                else:
                    key = self.expression()
                    self.expect("]", "index")
                    node = Index(node, key, bracket.start)
            else:
                return node

    def tuple_cons(self) -> Node:
        open_ = self.peek()
        self.advance(open_)
        if self.peek().kind == "ident" and self.peek().text == "for":
            return self.for_expr(open_.start, "]")
        items: list[Node] = []
        while not self.peek_punct("]"):
            items.append(self.expression())
            if self.peek_punct(","):
                self.advance(self.peek())
            elif not self.peek_punct("]"):
                raise self.fail(self.peek().start, "tuple: expected a comma or a closing bracket")
        self.expect("]", "tuple")
        return TupleCons(items, open_.start)

    def object_cons(self) -> Node:
        open_ = self.peek()
        self.advance(open_)
        if self.peek().kind == "ident" and self.peek().text == "for":
            return self.for_expr(open_.start, "}")
        items: list[tuple[Node, Node]] = []
        while not self.peek_punct("}"):
            key = self.expression()
            if not self.peek_punct("=", ":"):
                raise self.fail(self.peek().start, "object: expected '=' or ':' after the key")
            self.advance(self.peek())
            items.append((key, self.expression()))
            if self.peek_punct(","):
                self.advance(self.peek())
            elif not self.peek_punct("}") and not self.peek().newline:
                raise self.fail(self.peek().start, "object: expected a newline or a comma after an attribute")
        self.expect("}", "object")
        return ObjectCons(items, open_.start)

    def for_expr(self, start: int, close: str) -> Node:
        self.advance(self.peek())  # for
        first = self.peek()
        if first.kind != "ident":
            raise self.fail(first.start, "invalid for expression: a variable name is expected after 'for'")
        self.advance(first)
        key, val = None, first.text
        if self.peek_punct(","):
            self.advance(self.peek())
            second = self.peek()
            if second.kind != "ident":
                raise self.fail(second.start, "invalid for expression: a value variable name is expected after "
                                              "the comma")
            self.advance(second)
            key, val = first.text, second.text
        word = self.peek()
        if word.kind != "ident" or word.text != "in":
            raise self.fail(word.start, "invalid for expression: 'in' is expected after the names")
        self.advance(word)
        coll = self.expression()
        self.expect(":", "for expression")
        key_expr = None
        first_expr = self.expression()
        group = False
        if close == "}":
            self.expect("=>", "for expression (object)")
            key_expr, val_expr = first_expr, self.expression()
            if self.peek_punct("..."):
                self.advance(self.peek())
                group = True
        else:
            val_expr = first_expr
        cond = None
        if self.peek().kind == "ident" and self.peek().text == "if":
            self.advance(self.peek())
            cond = self.expression()
        self.expect(close, "for expression")
        return ForExpr(key, val, coll, key_expr, val_expr, cond, group, start)


def _suggest(given: str, options: tuple[str, ...]) -> str:
    import difflib

    close = difflib.get_close_matches(given, options, n=1)
    return f" (did you mean {close[0]!r}?)" if close else ""


def _flush(tokens: list[Any]) -> None:
    """hclsyntax flushHeredocTemplateParts: ``<<-`` removes the smallest
    indentation of its lines (blank lines aside) from every line."""
    big = 1 << 62
    smallest = big
    newline = True
    adjust: list[list[Any]] = []
    for token in tokens:
        if newline:
            newline = False
            if isinstance(token, list):
                trimmed = _lstrip(token[1])
                if not trimmed and token[1].endswith("\n"):
                    spaces = big
                else:
                    spaces = len(token[1]) - len(trimmed)
                    adjust.append(token)
            else:
                spaces = 0
            smallest = min(smallest, spaces)
        if isinstance(token, list) and token[1].endswith("\n"):
            newline = True
    if smallest == big:
        return
    for token in adjust:
        token[1] = token[1][smallest:]


def _meld(tokens: list[Any]) -> None:
    i = 1
    while i < len(tokens):
        if isinstance(tokens[i - 1], list) and isinstance(tokens[i], list):
            tokens[i - 1][1] += tokens[i][1]
            del tokens[i]
        else:
            i += 1


@lru_cache(maxsize=128)
def parse(text: str) -> Template:
    """The template ``text`` parsed (HCL's ParseTemplate), or ``TemplateError``."""
    parser = _Parser(text.removeprefix("\ufeff"))  # HCL skips one leading byte order mark
    root, _ = parser.template(0, "bare")
    return Template(root, parser.source)


# --------------------------------------------------------------------------- static checks


def _variables(node: Any, bound: frozenset[str]) -> Iterator[tuple[str, int]]:
    """The root variables a node references (HCL's Variables()), in source
    order, minus the names its for expressions and directives bind."""
    if isinstance(node, str) or node is None:
        return
    if isinstance(node, list):
        for item in node:
            yield from _variables(item, bound)
    elif isinstance(node, Var):
        if node.name not in bound:
            yield node.name, node.pos
    elif isinstance(node, Tmpl):
        yield from _variables(node.parts, bound)
    elif isinstance(node, Interp | Paren):
        yield from _variables(node.expr, bound)
    elif isinstance(node, If | Cond):
        yield from _variables(node.cond, bound)
        yield from _variables(node.then, bound)
        yield from _variables(node.otherwise, bound)
    elif isinstance(node, ForDirective):
        yield from _variables(node.coll, bound)
        yield from _variables(node.body, bound | {n for n in (node.key, node.val) if n})
    elif isinstance(node, ForExpr):
        yield from _variables(node.coll, bound)
        inner = bound | {n for n in (node.key, node.val) if n}
        for part in (node.key_expr, node.val_expr, node.cond):
            yield from _variables(part, inner)
    elif isinstance(node, Attr):
        yield from _variables(node.obj, bound)
    elif isinstance(node, Index):
        yield from _variables(node.obj, bound)
        yield from _variables(node.key, bound)
    elif isinstance(node, Splat):
        yield from _variables(node.source, bound)
        yield from _variables(node.each, bound)
    elif isinstance(node, Call):
        yield from _variables(node.args, bound)
    elif isinstance(node, TupleCons):
        yield from _variables(node.items, bound)
    elif isinstance(node, ObjectCons):
        for key, value in node.items:
            if not isinstance(key, Var):  # a bare name key is a literal
                yield from _variables(key, bound)
            yield from _variables(value, bound)
    elif isinstance(node, Unary):
        yield from _variables(node.operand, bound)
    elif isinstance(node, Binary):
        yield from _variables(node.left, bound)
        yield from _variables(node.right, bound)


# --------------------------------------------------------------------------- evaluation


class _Eval:
    def __init__(self, template: Template, partial: bool):
        self.source = template.source
        self.partial = partial

    def fail(self, node: Node | int, message: str) -> TemplateError:
        pos = node if isinstance(node, int) else node.pos
        return TemplateError(f"template:{self.source.where(pos)}: {message}")

    @staticmethod
    def known(value: Any) -> Any:
        if isinstance(value, Unknown):
            raise NeedsApply
        return value

    # ---------------------------------------------------------------- conversions (cty, unsafe)

    def to_string(self, value: Any, node: Node, what: str) -> str:
        value = self.known(value)
        if isinstance(value, str):
            return value
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, Fraction):
            return number_text(value)
        if value is None:
            raise self.fail(node, f"{what}: the value is null; a string is required")
        raise self.fail(node, f"{what}: a {_type_name(value)} cannot be used as a string")

    def to_number(self, value: Any, node: Node, what: str) -> Fraction:
        value = self.known(value)
        if isinstance(value, Fraction):
            return value
        if isinstance(value, str):
            number = _parse_number(value)
            if number is not None:
                return number
            raise self.fail(node, f"{what}: {value!r} is not a number; a number is required")
        if value is None:
            raise self.fail(node, f"{what}: the value is null; a number is required")
        raise self.fail(node, f"{what}: a {_type_name(value)} cannot be used as a number")

    def to_bool(self, value: Any, node: Node, what: str) -> bool:
        value = self.known(value)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            if value in ("true", "1"):
                return True
            if value in ("false", "0"):
                return False
            hint = f'; to convert from string, use lowercase "{value.lower()}"' \
                if value.lower() in ("true", "false") else ""
            raise self.fail(node, f"{what}: {value!r} is not a bool; a bool is required{hint}")
        if value is None:
            raise self.fail(node, f"{what}: the value is null; a bool is required")
        raise self.fail(node, f"{what}: a {_type_name(value)} cannot be used as a bool")

    # ---------------------------------------------------------------- templates

    def parts(self, nodes: list[Any], scope: dict[str, Any], top: bool) -> list[Any]:
        """The rendered parts of a template body: strings, and (partial,
        template level only) values known at apply interpolated whole."""
        out: list[Any] = []
        for node in nodes:
            if isinstance(node, str):
                out.append(node)
            elif isinstance(node, Interp):
                value = self.eval(node.expr, scope)
                if isinstance(value, Unknown) and top and self.partial:
                    out.append(value)
                else:
                    out.append(self.interpolated(value, node.expr))
            elif isinstance(node, If):
                cond = self.eval(node.cond, scope)
                if cond is None:
                    raise self.fail(node.cond, "if directive: the condition is null; it must be true or false")
                chosen = node.then if self.to_bool(cond, node.cond, "if directive") else node.otherwise
                out.extend(self.parts(chosen, scope, top))
            elif isinstance(node, ForDirective):
                for key, value in self.iterate(self.eval(node.coll, scope), node.coll, "for directive"):
                    inner = dict(scope)
                    if node.key:
                        inner[node.key] = key
                    inner[node.val] = value
                    out.extend(self.parts(node.body, inner, top))
        return out

    def interpolated(self, value: Any, node: Node) -> str:
        value = self.known(value)
        if value is None:
            raise self.fail(node, "invalid template interpolation value: the expression result is null; a null "
                                  "value cannot be included in a string template")
        if isinstance(value, list | dict):
            raise self.fail(node, f"invalid template interpolation value: a {_type_name(value)} cannot be "
                                  "included in a string template; a string is required")
        return self.to_string(value, node, "template interpolation")

    def iterate(self, coll: Any, node: Node, what: str) -> list[tuple[Any, Any]]:
        coll = self.known(coll)
        if coll is None:
            raise self.fail(node, f"{what}: iteration over a null value")
        if isinstance(coll, list):
            return [(Fraction(i), v) for i, v in enumerate(coll)]
        if isinstance(coll, dict):
            return [(k, coll[k]) for k in sorted(coll)]
        raise self.fail(node, f"{what}: iteration over a non-iterable value (a {_type_name(coll)})")

    # ---------------------------------------------------------------- expressions

    def eval(self, node: Node, scope: dict[str, Any]) -> Any:
        method = getattr(self, "e_" + type(node).__name__)
        return method(node, scope)

    def e_Lit(self, node: Lit, scope: dict[str, Any]) -> Any:
        return node.value

    def e_Paren(self, node: Paren, scope: dict[str, Any]) -> Any:
        return self.eval(node.expr, scope)

    def e_Var(self, node: Var, scope: dict[str, Any]) -> Any:
        if node.name not in scope:  # the static check found every root variable; a for name out of scope
            raise self.fail(node, f"unknown variable {node.name!r}")
        return scope[node.name]

    def e_Item(self, node: Item, scope: dict[str, Any]) -> Any:
        return scope[id(node)]

    def e_Tmpl(self, node: Tmpl, scope: dict[str, Any]) -> Any:
        if node.wrap:
            return self.eval(node.parts[0].expr, scope)
        return _nfc("".join(self.parts(node.parts, scope, top=False)))

    def e_Attr(self, node: Attr, scope: dict[str, Any]) -> Any:
        obj = self.known(self.eval(node.obj, scope))
        return self.get_attr(obj, node.name, node)

    def get_attr(self, obj: Any, name: str, node: Node) -> Any:
        if obj is None:
            raise self.fail(node, f"attempt to get attribute {name!r} from a null value")
        if isinstance(obj, dict):
            if name not in obj:
                raise self.fail(node, f"unsupported attribute: this object has no attribute {name!r}")
            return obj[name]
        if isinstance(obj, list):
            raise self.fail(node, f"unsupported attribute {name!r}: a tuple has no attributes (use [index], or "
                                  f"[*].{name} for every element)")
        raise self.fail(node, f"unsupported attribute {name!r}: a {_type_name(obj)} has no attributes")

    def e_Index(self, node: Index, scope: dict[str, Any]) -> Any:
        obj = self.known(self.eval(node.obj, scope))
        key = self.known(self.eval(node.key, scope))
        return self.index(obj, key, node)

    def index(self, obj: Any, key: Any, node: Node) -> Any:
        if obj is None:
            raise self.fail(node, "attempt to index a null value")
        if key is None:
            raise self.fail(node, "invalid index: the key is null")
        if isinstance(obj, list):
            number = self.to_number(key, node, "invalid index")
            if number.denominator != 1 or not 0 <= number < len(obj):
                raise self.fail(node, f"invalid index: the tuple has no element {number_text(number)} (it has "
                                      f"{len(obj)})")
            return obj[int(number)]
        if isinstance(obj, dict):
            if isinstance(key, list | dict):
                raise self.fail(node, f"invalid index: a {_type_name(key)} is not a key")
            name = self.to_string(key, node, "invalid index")
            if name not in obj:
                raise self.fail(node, f"invalid index: the object has no element with the key {name!r}")
            return obj[name]
        raise self.fail(node, f"invalid index: a {_type_name(obj)} has no elements")

    def e_Splat(self, node: Splat, scope: dict[str, Any]) -> Any:
        source = self.known(self.eval(node.source, scope))
        if source is None:
            return []
        items = source if isinstance(source, list) else [source]
        out = []
        for item in items:
            inner = dict(scope)
            inner[id(node.item)] = item
            out.append(self.eval(node.each, inner))
        return out

    def e_TupleCons(self, node: TupleCons, scope: dict[str, Any]) -> Any:
        return [self.eval(item, scope) for item in node.items]

    def e_ObjectCons(self, node: ObjectCons, scope: dict[str, Any]) -> Any:
        out: dict[str, Any] = {}
        for key_node, value_node in node.items:
            if isinstance(key_node, Var):
                key = key_node.name
            else:
                raw = self.eval(key_node, scope)
                if raw is None:
                    raise self.fail(key_node, "invalid object key: the key is null")
                if isinstance(raw, list | dict):
                    raise self.fail(key_node, f"invalid object key: a {_type_name(raw)} is not a string")
                key = self.to_string(raw, key_node, "invalid object key")
            out[_nfc(key)] = self.eval(value_node, scope)
        return out

    def e_ForExpr(self, node: ForExpr, scope: dict[str, Any]) -> Any:
        pairs = self.iterate(self.eval(node.coll, scope), node.coll, "for expression")
        tuple_out: list[Any] = []
        object_out: dict[str, Any] = {}
        for key, value in pairs:
            inner = dict(scope)
            if node.key:
                inner[node.key] = key
            inner[node.val] = value
            if node.cond is not None:
                include = self.eval(node.cond, inner)
                if include is None:
                    raise self.fail(node.cond, "invalid for condition: the if clause is null")
                if not self.to_bool(include, node.cond, "invalid for condition"):
                    continue
            if node.key_expr is None:
                tuple_out.append(self.eval(node.val_expr, inner))
                continue
            raw_key = self.eval(node.key_expr, inner)
            if raw_key is None:
                raise self.fail(node.key_expr, "invalid object key: the key expression of a for expression is null")
            if isinstance(raw_key, list | dict):
                raise self.fail(node.key_expr, f"invalid object key: a {_type_name(raw_key)} is not a string")
            k = _nfc(self.to_string(raw_key, node.key_expr, "invalid object key"))
            v = self.eval(node.val_expr, inner)
            if node.group:
                object_out.setdefault(k, []).append(v)
            elif k in object_out:
                raise self.fail(node.key_expr, f"duplicate object key {k!r} in a for expression (add ... after the "
                                               "value expression to group values by key)")
            else:
                object_out[k] = v
        return tuple_out if node.key_expr is None else object_out

    def e_Unary(self, node: Unary, scope: dict[str, Any]) -> Any:
        value = self.eval(node.operand, scope)
        if node.op == "!":
            if value is None:
                raise self.fail(node, "invalid operand: the operand of ! is null")
            return not self.to_bool(value, node.operand, "invalid operand")
        if value is None:
            raise self.fail(node, "invalid operand: the operand of - is null")
        return _neg(self.to_number(value, node.operand, "invalid operand"))

    def e_Binary(self, node: Binary, scope: dict[str, Any]) -> Any:
        op = node.op
        if op in ("&&", "||"):
            return self.logical(node, scope)
        left = self.eval(node.left, scope)
        right = self.eval(node.right, scope)
        if op in ("==", "!="):
            if _holds_unknown(left) or _holds_unknown(right):
                raise NeedsApply
            return _equal(left, right) == (op == "==")
        for side, value in (("left", left), ("right", right)):
            if value is None:
                raise self.fail(node, f"invalid operand: the {side} operand of {op} is null")
        a = self.to_number(left, node.left, "invalid operand (left)")
        b = self.to_number(right, node.right, "invalid operand (right)")
        if op == "+":
            return _add(a, b)
        if op == "-":
            return _add(a, _neg(b))
        if op == "*":
            return _signed(_round(a * b), _negative(a) != _negative(b))
        if op == "/":
            if b == 0:
                raise self.fail(node, "operation failed: division by zero (no infinity in templatefile@1)")
            return _signed(_round(a / b), _negative(a) != _negative(b))
        if op == "%":
            if b == 0:
                return a  # cty: x % 0 is x
            quotient = _round(a / b)
            trunc = Fraction(int(quotient))  # toward zero
            return _add(a, _neg(_signed(_round(b * trunc), _negative(b) != (trunc < 0))))
        if op == "<":
            return a < b
        if op == "<=":
            return a <= b
        if op == ">":
            return a > b
        return a >= b

    def logical(self, node: Binary, scope: dict[str, Any]) -> Any:
        """HCL's && and ||: both operands are evaluated; a controlling operand
        (false for &&, true for ||) decides whatever the other's errors or
        unknowns; otherwise the first problem is the result."""
        control = node.op == "||"
        sides: list[tuple[str, Any]] = []
        for operand in (node.left, node.right):
            try:
                value = self.eval(operand, scope)
            except (TemplateError, NeedsApply) as exc:
                sides.append(("problem", exc))
                continue
            if isinstance(value, Unknown):
                sides.append(("problem", NeedsApply()))
            elif value is None:
                sides.append(("problem", self.fail(operand, f"invalid operand: an operand of {node.op} is null")))
            else:
                sides.append(("value", self.to_bool(value, operand, "invalid operand")))
        for kind, value in sides:
            if kind == "value" and value is control:
                return control
        problems = [value for kind, value in sides if kind == "problem"]
        if any(isinstance(p, NeedsApply) for p in problems):
            raise NeedsApply  # the value known at apply may control the result: no refusal before it
        if problems:
            raise problems[0]
        return not control

    def e_Cond(self, node: Cond, scope: dict[str, Any]) -> Any:
        cond = self.eval(node.cond, scope)
        if cond is None:
            raise self.fail(node.cond, "null condition: the condition must be true or false")
        chosen, other = (node.then, node.otherwise) if self.to_bool(cond, node.cond, "incorrect condition type") \
            else (node.otherwise, node.then)
        result = self.eval(chosen, scope)
        try:  # HCL unifies both results' types; the other result's errors are dropped
            other_value = self.eval(other, scope)
        except (TemplateError, NeedsApply):
            return result
        return self.unify(result, other_value, node)

    def unify(self, result: Any, other: Any, node: Node) -> Any:
        """HCL's conditional: both results' types unified (cty's unsafe
        ``Unify``), the chosen result converted to that type — ``c ? 1 :
        "s"`` is ``"1"``, ``c ? [1] : ["a", 2]`` is ``["1"]``. A null result
        (cty's dynamic null) takes the other's type unchanged."""
        if _holds_unknown(result) or _holds_unknown(other):
            raise NeedsApply  # the other result's type may change this one's spelling
        if result is None or other is None:
            return result
        target = _unify([_type_of(result), _type_of(other)])
        if target is None:
            raise self.fail(node, f"inconsistent conditional result types: the true and false results must have "
                                  f"consistent types ({_type_text(_type_of(result))} and "
                                  f"{_type_text(_type_of(other))})")
        return _convert(result, target)

    def e_Call(self, node: Call, scope: dict[str, Any]) -> Any:
        name = node.name.removeprefix("core::")
        if name == "templatefile":
            raise self.fail(node, "cannot recursively call templatefile from inside a template")
        ref = TEMPLATE_FUNCTIONS.get(name)
        if ref is None:
            raise self.fail(node, f"call to unknown function {node.name!r}: a template may call only the built-in "
                                  f"catalog by its Terraform names ({', '.join(sorted(TEMPLATE_FUNCTIONS))}) "
                                  "(20 § templatefile@1)")
        args = [self.eval(arg, scope) for arg in node.args]
        if node.expand:
            last = self.known(args.pop())
            if last is None:
                raise self.fail(node.args[-1], f"call to {name}: the ... expansion of a null value")
            if not isinstance(last, list):
                raise self.fail(node.args[-1], f"call to {name}: the ... expansion needs a tuple, not a "
                                               f"{_type_name(last)}")
            args.extend(last)
        return self.call(name, ref, args, node)

    def call(self, name: str, ref: str, args: list[Any], node: Call) -> Any:
        from .builtin_functions import CATALOG, CatalogError
        from .function_entries import function_entry
        from .functions import builtin_bundle, schema_error

        entry = function_entry(builtin_bundle(), ref)
        params = entry["params"]
        if len(args) != len(params):
            names = ", ".join(p["name"] for p in params)
            raise self.fail(node, f"call to {name}({names}): {len(params)} argument"
                                  f"{'s' if len(params) != 1 else ''} expected, {len(args)} given")
        plain = []
        for param, value in zip(params, args, strict=True):
            if _holds_unknown(value):
                raise NeedsApply
            kind = param["schema"].get("type")
            what = f"call to {name}: argument {param['name']!r}"
            if value is None and schema_error(param["schema"], None):  # jsonencode(null) is "null"
                raise self.fail(node, f"{what} must not be null")
            if value is None:
                plain.append(None)
            elif kind == "string":
                plain.append(self.to_string(value, node, what))
            elif kind == "integer":
                plain.append(self.plain(self.to_number(value, node, what), node, what))
            else:
                plain.append(self.plain(value, node, what))
            problem = schema_error(param["schema"], plain[-1])
            if problem:
                raise self.fail(node, f"{what}: {problem}")
        try:
            result = CATALOG[ref](*plain)
        except CatalogError as exc:
            raise self.fail(node, f"call to {name} failed: {exc}") from None
        return from_plain(result)

    def plain(self, value: Any, node: Node, what: str) -> Any:
        """A template value as the catalog takes it: I-JSON."""
        if isinstance(value, Fraction):
            if value.denominator == 1 and abs(value) <= _MAX_SAFE:
                return int(value)
            try:
                return float(value)
            except OverflowError:
                raise self.fail(node, f"{what}: the number is beyond the I-JSON range") from None
        if isinstance(value, list):
            return [self.plain(v, node, what) for v in value]
        if isinstance(value, dict):
            return {k: self.plain(v, node, what) for k, v in value.items()}
        return value


# cty types, as far as unification needs them: "string" | "number" | "bool" |
# "dynamic" | ("tuple", [types]) | ("object", {name: type}) | ("list", type) | ("map", type)
_PREFERENCE = {"string": 0, "number": 1, "bool": 2}


def _type_of(value: Any) -> Any:
    if value is None:
        return "dynamic"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, Fraction):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return ("tuple", [_type_of(v) for v in value])
    return ("object", {k: _type_of(v) for k, v in value.items()})


def _type_text(ty: Any) -> str:
    return ty if isinstance(ty, str) else ty[0]


def _unify(types: list[Any]) -> Any:
    """cty's ``convert.UnifyUnsafe``: the type every one of ``types``
    converts to, or None. Structural kinds first — objects with the same
    attributes unify attribute-wise, else as a map of one element type;
    tuples of one length element-wise, else as a list — then the first
    type in preference order (string, number, bool, then collections,
    dynamic last) every other converts to."""
    if not types:
        return "dynamic"
    if all(t == types[0] for t in types):
        return types[0]
    kinds = [t[0] if isinstance(t, tuple) else t for t in types]
    dynamic = kinds.count("dynamic")
    for kind, make in (("map", "map"), ("list", "list")):
        if kind in kinds and kinds.count(kind) + dynamic == len(kinds):
            if dynamic:
                return "dynamic"
            elem = _unify([t[1] for t in types])
            return None if elem is None else (make, elem)
    if "map" in kinds and all(k in ("map", "object", "dynamic") for k in kinds) and not dynamic:
        elems = [t[1] for t in types if t[0] == "map"] + [a for t in types if t[0] == "object" for a in t[1].values()]
        elem = _unify(elems)
        if elem is not None:
            return ("map", elem)
    if "list" in kinds and all(k in ("list", "tuple", "dynamic") for k in kinds) and not dynamic:
        elems = [t[1] for t in types if t[0] == "list"] + [e for t in types if t[0] == "tuple" for e in t[1]]
        elem = _unify(elems)
        return None if elem is None else ("list", elem)
    if "object" in kinds and kinds.count("object") + dynamic == len(kinds):
        if dynamic:
            return "dynamic"
        names = set(types[0][1])
        if all(set(t[1]) == names for t in types[1:]):
            attrs = {}
            for name in names:
                attr = _unify([t[1][name] for t in types])
                if attr is None:
                    return None
                attrs[name] = attr
            return ("object", attrs)
        elem = _unify([a for t in types for a in t[1].values()])
        return None if elem is None else ("map", elem)
    if "tuple" in kinds and kinds.count("tuple") + dynamic == len(kinds):
        if dynamic:
            return "dynamic"
        if all(len(t[1]) == len(types[0][1]) for t in types[1:]):
            elems = []
            for i in range(len(types[0][1])):
                elem = _unify([t[1][i] for t in types])
                if elem is None:
                    return None
                elems.append(elem)
            return ("tuple", elems)
        elem = _unify([e for t in types for e in t[1]])
        return None if elem is None else ("list", elem)
    if "object" in kinds and "tuple" in kinds:
        return None
    order = sorted(range(len(types)), key=lambda i: (kinds[i] == "dynamic", _PREFERENCE.get(kinds[i], 3), i))
    for want in order:
        if all(i == want or _convertible(types[i], types[want]) for i in range(len(types))):
            return types[want]
    return None


def _convertible(source: Any, target: Any) -> bool:
    """Does cty (unsafe) convert a value of ``source`` type to ``target``
    for unification? Primitives to string, and string to number or bool
    (checked on the value); dynamic to anything."""
    if source == target or source == "dynamic" or target == "dynamic":
        return True
    if isinstance(source, str) and isinstance(target, str):
        return target == "string" or source == "string"
    return False


def _convert(value: Any, target: Any) -> Any:
    """``value`` converted to a unified type (it converts: ``_unify`` said so)."""
    if value is None or target == "dynamic":
        return value
    if target == "string":
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, Fraction):
            return number_text(value)
        return value
    if isinstance(target, str):
        return value
    kind, inner = target
    if kind == "list":
        return [_convert(v, inner) for v in value]
    if kind == "map":
        return {k: _convert(v, inner) for k, v in value.items()}
    if kind == "tuple":
        return [_convert(v, t) for v, t in zip(value, inner, strict=True)]
    return {k: _convert(v, inner[k]) for k, v in value.items()}


def _equal(a: Any, b: Any) -> bool:
    """cty's Equals: no conversion between types; numbers by value."""
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, Fraction) and isinstance(b, Fraction) or isinstance(a, str) and isinstance(b, str):
        return a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_equal(x, y) for x, y in zip(a, b, strict=True))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_equal(a[k], b[k]) for k in a)
    return False


# --------------------------------------------------------------------------- entry points


def _prepare(template: str, variables: dict[str, Any]) -> Template:
    parsed = parse(template)
    for name in sorted(variables):
        if not valid_identifier(name):
            raise TemplateError(f"vars: invalid template variable name {name!r}: it must start with a letter or "
                                "an underscore, followed by letters, digits, underscores and dashes")
    for name, pos in _variables(parsed.root, frozenset()):
        if name not in variables:
            raise TemplateError(f"vars: the vars object has no key {name!r}, referenced at template:"
                                f"{parsed.source.where(pos)}")
    return parsed


def render(template: str, variables: dict[str, Any]) -> str:
    """templatefile@1 over known ``vars`` (plain JSON): the rendered text."""
    parsed = _prepare(template, variables)
    scope = {k: from_plain(v) for k, v in variables.items()}
    evaluator = _Eval(parsed, partial=False)
    return _nfc(_result(evaluator, parsed, scope, top=False)[0])


def render_partial(template: str, variables: dict[str, Any]) -> list[Any]:
    """templatefile@1 over plan values (20 § Unknowns): the result's parts —
    strings, and the plan values of the vars interpolated whole (an
    ``interp`` value's own parts spliced in). ``NeedsApply`` when a value
    known only at apply is used otherwise."""
    parsed = _prepare(template, variables)
    scope = {k: from_plan(v) for k, v in variables.items()}
    evaluator = _Eval(parsed, partial=True)
    out: list[Any] = []
    for part in _result(evaluator, parsed, scope, top=True):
        if isinstance(part, Unknown):
            value = part.value
            out.extend(value["parts"] if value.get("$t") == "interp" else [value])
        else:
            out.append(part)
    merged: list[Any] = []
    for part in out:
        if isinstance(part, str) and merged and isinstance(merged[-1], str):
            merged[-1] += part
        else:
            merged.append(part)
    return [_nfc(p) if isinstance(p, str) else p for p in merged if p != ""]


def _result(evaluator: _Eval, parsed: Template, scope: dict[str, Any], top: bool) -> list[Any]:
    """The template's parts, its result converted to a string (Terraform's
    templatestring): a lone interpolation passes its value through first."""
    root = parsed.root
    if root.wrap:
        interp = root.parts[0]
        value = evaluator.eval(interp.expr, scope)
        if isinstance(value, Unknown) and top:
            return [value]
        value = evaluator.known(value)
        if value is None:
            raise evaluator.fail(interp.expr, "template result is null: a template must give a string")
        if isinstance(value, list | dict):
            raise evaluator.fail(interp.expr, f"invalid template result: a {_type_name(value)} is not a string")
        return [evaluator.to_string(value, interp.expr, "template result")]
    parts = evaluator.parts(root.parts, scope, top)
    if top:
        return parts
    return ["".join(parts)]
