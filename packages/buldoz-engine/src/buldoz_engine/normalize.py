"""Normalizer catalog (docs/specs/m0/11-registry-format.md § Normalization).

Normalizers make provider-equivalent spellings compare equal at diff time.
They never change what is sent, and they are **conservative**: a value a
normalizer does not recognise is returned unchanged (a wrong equivalence
hides a real change, which is worse than a perpetual diff). A name's
semantics never change under the same version; a change is ``@2``.

    normalize(value, ["set@1"], ctx, args={"set_key": ["Key"]})

``ctx`` is ``{partition, account, region}`` of the backend instance;
``args`` carries per-property arguments (``set_key`` for ``set@1``,
``template`` for ``arn_or_name@1``). Test vectors: the fake bundle's
``normalizers/vectors.json`` and ``conformance/fixtures/normalizers/``.
"""

from __future__ import annotations

import copy
import ipaddress
import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from buldoz_core import canonicalize

from .cel import CelError, evaluate

__all__ = ["CATALOG", "NormalizerError", "apply", "nested_defaults", "normalize", "normalize_property"]


class NormalizerError(ValueError):
    """Unknown normalizer reference or invalid arguments."""


Ctx = Mapping[str, Any]
Args = Mapping[str, Any]
Normalizer = Callable[[Any, Args, Ctx], Any]


def _jcs_key(value: Any) -> bytes:
    return canonicalize(value)


# --------------------------------------------------------------------------- catalog


def _json_semantic(value: Any, args: Args, ctx: Ctx) -> Any:
    """JSON given as a string or as an object: key order and whitespace do not
    matter. A string that is not JSON is left as is."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _as_list(value: Any) -> Any:
    return value if isinstance(value, list) else [value]


def _sorted_unique(items: list[Any]) -> list[Any]:
    out: dict[bytes, Any] = {}
    for item in items:
        out.setdefault(_jcs_key(item), item)
    return [out[k] for k in sorted(out)]


_LISTY_STATEMENT_KEYS = ("Action", "NotAction", "Resource", "NotResource")


def _iam_policy(value: Any, args: Args, ctx: Ctx) -> Any:
    """json_semantic + IAM's equivalences: a single Statement is a one-element
    list; Action/NotAction/Resource/NotResource and each Principal and
    Condition value may be a string or a list (order irrelevant); a missing
    Version means "2008-10-17" (AWS's documented default)."""
    doc = _json_semantic(value, args, ctx)
    if not isinstance(doc, dict):
        return doc
    doc = dict(doc)
    doc.setdefault("Version", "2008-10-17")
    statements = doc.get("Statement")
    if statements is None:
        return doc
    normalized = []
    for statement in _as_list(statements):
        if not isinstance(statement, dict):
            normalized.append(statement)
            continue
        statement = dict(statement)
        for key in _LISTY_STATEMENT_KEYS:
            if key in statement:
                statement[key] = _sorted_unique(_as_list(statement[key]))
        for key in ("Principal", "NotPrincipal"):
            principal = statement.get(key)
            if isinstance(principal, dict):
                statement[key] = {k: _sorted_unique(_as_list(v)) for k, v in principal.items()}
        condition = statement.get("Condition")
        if isinstance(condition, dict):
            statement["Condition"] = {
                op: ({k: _sorted_unique(_as_list(v)) for k, v in keys.items()} if isinstance(keys, dict) else keys)
                for op, keys in condition.items()
            }
        normalized.append(statement)
    doc["Statement"] = normalized
    return doc


def _iam_policy_v2(value: Any, args: Args, ctx: Ctx) -> Any:
    """iam_policy@1 + a statement's empty ``Sid`` is no Sid, as IAM treats it
    (hashicorp/aws < 5.0 wrote ``"Sid": ""``; 6.x and converted programs omit
    it). A non-empty Sid is kept. @1 is frozen: it keeps ``"Sid": ""``."""
    doc = _iam_policy(value, args, ctx)
    if not isinstance(doc, dict) or not isinstance(doc.get("Statement"), list):
        return doc
    doc["Statement"] = [
        {k: v for k, v in s.items() if not (k == "Sid" and v == "")} if isinstance(s, dict) else s
        for s in doc["Statement"]
    ]
    return doc


_ACCOUNT_ID = re.compile(r"^\d{12}$")


def _iam_principal(value: Any, args: Args, ctx: Ctx) -> Any:
    """An AWS account id and ``arn:<partition>:iam::<id>:root`` name the same
    principal; normalized to the ARN form (needs ``ctx.partition``)."""
    if isinstance(value, list):
        return [_iam_principal(v, args, ctx) for v in value]
    if isinstance(value, str) and _ACCOUNT_ID.match(value) and ctx.get("partition"):
        return f"arn:{ctx['partition']}:iam::{value}:root"
    return value


def _case_insensitive(value: Any, args: Args, ctx: Ctx) -> Any:
    return value.lower() if isinstance(value, str) else value


def _set(value: Any, args: Args, ctx: Ctx) -> Any:
    """Unordered list: duplicates collapse, order is canonical (by the JCS
    bytes of each element's ``set_key`` path, the whole element if ``[]``)."""
    if not isinstance(value, list):
        return value
    key_path = args.get("set_key", [])
    unique: dict[bytes, Any] = {}
    for item in value:
        unique.setdefault(_jcs_key(item), item)

    def sort_key(item: Any) -> tuple[bytes, bytes]:
        node = item
        for segment in key_path:
            if isinstance(node, Mapping) and segment in node:
                node = node[segment]
            elif isinstance(node, list) and isinstance(segment, int) and segment < len(node):
                node = node[segment]
            else:
                node = None
                break
        return _jcs_key(node), _jcs_key(item)

    return sorted(unique.values(), key=sort_key)


def _cidr(value: Any, args: Args, ctx: Ctx) -> Any:
    """Canonical CIDR: host bits cleared, IPv6 compressed."""
    if not isinstance(value, str) or "/" not in value:
        return value
    try:
        return str(ipaddress.ip_network(value, strict=False))
    except ValueError:
        return value


def _dns_name(value: Any, args: Args, ctx: Ctx) -> Any:
    if not isinstance(value, str):
        return value
    return value.lower().removesuffix(".") if value not in ("", ".") else value


def _arn_or_name(value: Any, args: Args, ctx: Ctx) -> Any:
    """A name and the ARN of the same object are equivalent. Needs
    ``args.template``: a CEL expression building the ARN from ``name``,
    ``partition``, ``account``, ``region`` (the target type's ``derive``).
    Without a template, or for values already looking like ARNs, the value
    is left as is."""
    template = args.get("template")
    if not isinstance(value, str) or value.startswith("arn:") or not template:
        return value
    try:
        return evaluate(template, {"name": value, **{k: ctx.get(k, "") for k in ("partition", "account", "region")}})
    except CelError:
        return value


_INT = re.compile(r"^-?(0|[1-9][0-9]*)$")
_FLOAT = re.compile(r"^-?(0|[1-9][0-9]*)\.[0-9]+$")


def _number_string(value: Any, args: Args, ctx: Ctx) -> Any:
    if isinstance(value, str):
        if _INT.match(value):
            return int(value)
        if _FLOAT.match(value):
            return float(value)
    return value


_ISO = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


def _duration(value: Any, args: Args, ctx: Ctx) -> Any:
    """Seconds and ISO 8601 durations (days, hours, minutes, seconds; no
    months or years, which have no fixed length) → integer seconds."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        if _INT.match(value):
            return int(value)
        match = _ISO.match(value)
        if match and value not in ("P", "PT") and not value.endswith("T"):
            d, h, m, s = (int(x) if x else 0 for x in match.groups())
            return ((d * 24 + h) * 60 + m) * 60 + s
    return value


def _trim(value: Any, args: Args, ctx: Ctx) -> Any:
    return value.strip() if isinstance(value, str) else value


CATALOG: dict[str, Normalizer] = {
    "json_semantic@1": _json_semantic,
    "iam_policy@1": _iam_policy,
    "iam_policy@2": _iam_policy_v2,
    "iam_principal@1": _iam_principal,
    "case_insensitive@1": _case_insensitive,
    "set@1": _set,
    "cidr@1": _cidr,
    "dns_name@1": _dns_name,
    "arn_or_name@1": _arn_or_name,
    "number_string@1": _number_string,
    "duration@1": _duration,
    "trim@1": _trim,
}


# --------------------------------------------------------------------------- api


def apply(ref: str | Mapping[str, Any], value: Any, args: Args | None = None, ctx: Ctx | None = None) -> Any:
    """Apply one normalizer reference (``name@version`` or ``{"cel": src}``)."""
    args = args or {}
    ctx = ctx or {}
    if isinstance(ref, Mapping):
        source = ref.get("cel")
        if not isinstance(source, str):
            raise NormalizerError(f"invalid normalizer {ref!r}")
        try:
            return evaluate(source, {"v": value, "ctx": dict(ctx)})
        except CelError as exc:
            raise NormalizerError(str(exc)) from None
    fn = CATALOG.get(ref)
    if fn is None:
        raise NormalizerError(f"unknown normalizer {ref!r} (catalog: {sorted(CATALOG)})")
    return fn(value, args, ctx)


def normalize(
    value: Any, refs: Sequence[str | Mapping[str, Any]], ctx: Ctx | None = None, *, args: Args | None = None
) -> Any:
    """Apply ``refs`` in order (11: "ordered normalizer refs")."""
    for ref in refs:
        value = apply(ref, value, args, ctx)
    return value


def normalize_property(value: Any, meta: Mapping[str, Any], ctx: Ctx | None = None) -> Any:
    """Normalize one property per its registry metadata (``normalize``,
    ``set_key``, ``normalize_args``)."""
    refs = meta.get("normalize", [])
    if not refs:
        return value
    args: dict[str, Any] = dict(meta.get("normalize_args", {}))
    if "set_key" in meta:
        args.setdefault("set_key", meta["set_key"])
    return normalize(value, refs, ctx, args=args)


def _unescape(segment: str) -> str:
    return segment.replace("~1", "/").replace("~0", "~")


def nested_defaults(prop: str, value: Any, meta_of: Mapping[str, Mapping[str, Any]]) -> Any:
    """``value`` of top-level ``prop`` with the registry's nested defaults
    filled in (02 § properties: pointers below a property, ``*`` for every list
    element, e.g. ``/NotificationsWithSubscribers/*/Notification/ThresholdType``):
    a key missing from an object that is there gets its default; a missing
    parent is never created. The diff and the post-apply check fill every side
    alike, so a value the provider leaves out when it is the default (AWS
    Budgets: ``ThresholdType: PERCENTAGE``) compares equal whether the program
    spells it or not. ``value`` itself is not modified."""
    prefix = f"/{prop}/"
    rules = [([_unescape(seg) for seg in pointer[len(prefix):].split("/")], meta["default"])
             for pointer, meta in meta_of.items()
             if pointer.startswith(prefix) and isinstance(meta, Mapping) and "default" in meta]
    if not rules or not isinstance(value, (Mapping, list)):
        return value
    out = copy.deepcopy(value)

    def fill(node: Any, path: list[str], default: Any) -> None:
        head, rest = path[0], path[1:]
        if head == "*":
            if rest and isinstance(node, list):
                for item in node:
                    fill(item, rest, default)
            return
        if not isinstance(node, dict):
            return
        if not rest:
            if head not in node:
                node[head] = copy.deepcopy(default)
            return
        if head in node:
            fill(node[head], rest, default)

    for path, default in sorted(rules, key=lambda r: len(r[0])):  # outer defaults first
        fill(out, path, default)
    return out
