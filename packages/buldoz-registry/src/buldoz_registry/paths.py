"""Paths, JSON Pointers and snake_case names (registry-entry.schema.json § path conventions).

- A *path* is a tuple of segments: strings for object keys, ``"*"`` for
  every list element.
- A *pointer* is its RFC 6901 form (``/Tags/*/Key``), used as object keys in
  ``properties`` and ``names``.
- ``schema_paths(schema)`` lists every property and attribute path of an
  entry schema, resolving local ``$ref``s, in schema order.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

__all__ = ["parse_pointer", "pointer", "schema_node", "schema_paths", "snake_case"]

Path = tuple[str | int, ...]

_ACRONYM = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL = re.compile(r"([a-z0-9])([A-Z])")
_NON_WORD = re.compile(r"[^a-z0-9_]+")

# Mixed-case words CloudFormation writes inside names, each one word
# (11 § Names): no rule tells ``IdC`` (one word) from ``ToS3`` (two).
MIXED_CASE_WORDS = ("DDoS", "ETag", "FSx", "GiB", "IdC", "IoT", "KiB", "MiB", "MySQL", "OAuth", "PostgreSQL",
                    "QnA", "TiB", "VCpu", "vCpu")
# One word each, before the camel-case split: a listed mixed-case word, a
# plural acronym (an uppercase run + ``s``: ``ARNs``, ``CNAMEs``) and a
# versioned acronym (an uppercase run + ``v<digits>``: ``IPv6``), each ending
# a word (not followed by a lowercase letter: ``URLsuffix`` is not one).
_WORD = re.compile(
    "(?:" + "|".join(sorted(MIXED_CASE_WORDS, key=len, reverse=True)) + ")(?![a-z])"
    "|[A-Z]{2,}(?:s|v[0-9]+)(?![a-z])")


def _one_word(match: re.Match[str]) -> str:
    word = match.group(0)
    return word[0].upper() + word[1:].lower()  # ``ARNs`` → ``Arns``: the camel-case split keeps it whole


def snake_case(name: str) -> str:
    """``QueueName`` → ``queue_name``, ``SSEAlgorithm`` → ``sse_algorithm``,
    ``VpcId`` → ``vpc_id``, ``NotificationARNs`` → ``notification_arns``,
    ``IPv6Address`` → ``ipv6_address``, ``AntiDDoSRuleSet`` →
    ``anti_ddos_rule_set``. Leading digits get an ``x_`` prefix so the result
    matches ``^[a-z][a-z0-9_]*$``."""
    out = _CAMEL.sub(r"\1_\2", _ACRONYM.sub(r"\1_\2", _WORD.sub(_one_word, name))).lower()
    out = _NON_WORD.sub("_", out).strip("_")
    out = re.sub(r"_+", "_", out)
    if not out or not out[0].isalpha():
        out = "x_" + out
    return out


def pointer(path: Path) -> str:
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in path)


def parse_pointer(text: str) -> Path:
    """``/A/B`` (or the YAML shorthand ``A/B``) → ``("A", "B")``."""
    if not text.startswith("/"):
        text = "/" + text
    return tuple(p.replace("~1", "/").replace("~0", "~") for p in text.split("/")[1:])


def _resolve(node: Mapping[str, Any], root: Mapping[str, Any]) -> tuple[Mapping[str, Any], str | None]:
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/definitions/"):
        name = ref.split("/", 2)[2]
        target = (root.get("definitions") or {}).get(name)
        if isinstance(target, Mapping):
            return target, name
    return node, None


def schema_node(schema: Mapping[str, Any], path: Path) -> Mapping[str, Any] | None:
    """The (``$ref``-resolved) schema of ``path``, or None if no such path."""
    node: Mapping[str, Any] = schema
    for seg in path:
        node, _ = _resolve(node, schema)
        if seg == "*" or isinstance(seg, int):
            items = node.get("items")
            if not isinstance(items, Mapping):
                return None
            node = items
            continue
        props = node.get("properties")
        if isinstance(props, Mapping) and seg in props:
            node = props[seg]
            continue
        extra = node.get("additionalProperties")
        if isinstance(extra, Mapping):  # map type: any key
            node = extra
            continue
        return None
    resolved, _ = _resolve(node, schema)
    return resolved


def schema_paths(schema: Mapping[str, Any]) -> list[Path]:
    """Every named property path (objects' ``properties``, through list
    items and local ``$ref``s). Map values (``additionalProperties`` schemas)
    and recursive definitions are not expanded."""
    out: list[Path] = []

    def walk(node: Mapping[str, Any], prefix: Path, refs: tuple[str, ...]) -> None:
        node, name = _resolve(node, schema)
        if name is not None:
            if name in refs:  # recursive definition: stop
                return
            refs = refs + (name,)
        props = node.get("properties")
        if isinstance(props, Mapping):
            for key, sub in props.items():
                path = prefix + (key,)
                out.append(path)
                if isinstance(sub, Mapping):
                    walk(sub, path, refs)
        items = node.get("items")
        if isinstance(items, Mapping) and prefix:
            walk(items, prefix + ("*",), refs)

    walk(schema, (), ())
    return out
