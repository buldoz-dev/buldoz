"""Ownership markers and their codec (03 § Ownership markers, § Ownership codec).

``encode(value, codec)`` is the value written in the managed-by / stack /
address tags: the value itself if it fits the codec's charset and length
(and case, for case-insensitive codecs), else ``"h-" + base32lower(sha256)``
cut to 52 characters. Deterministic per codec, so the engine only ever
compares encoded values and never decodes.

Codec charsets come from providers as regex character classes and may use
Unicode property classes (``\\p{L}``, ``\\p{N}``, ``\\p{Z}``…), which Python's
``re`` does not support: they are matched here with ``unicodedata``.
"""

from __future__ import annotations

import base64
import hashlib
import re
import unicodedata
from collections.abc import Callable, Mapping
from functools import lru_cache
from typing import Any

__all__ = ["DEFAULT_CODEC", "encode", "marker_tags"]

DEFAULT_CODEC: dict[str, Any] = {
    "keys": {"managed_by": "buldoz:managed-by", "stack": "buldoz:stack", "address": "buldoz:address"},
    "value_charset": r"[\p{L}\p{Z}\p{N}_.:/=+\-@]",
    "value_max": 256,
    "case_sensitive": True,
}

_PROPERTY = re.compile(r"\\p\{([A-Za-z]{1,2})\}")


@lru_cache(maxsize=64)
def _char_matcher(charset: str) -> Callable[[str], bool]:
    """A predicate for one character of a ``[...]`` class, \\p{X} supported."""
    categories = tuple(_PROPERTY.findall(charset))
    rest = _PROPERTY.sub("", charset)
    plain = re.compile(rest) if rest not in ("[]", "[^]") else None
    negated = charset.startswith("[^")
    if not categories:
        return lambda c: bool(plain.fullmatch(c)) if plain else False

    def match(c: str) -> bool:
        cat = unicodedata.category(c)
        in_props = any(cat.startswith(p) for p in categories)
        if negated:
            return not in_props and (plain is None or bool(plain.fullmatch(c)))
        return in_props or (plain is not None and bool(plain.fullmatch(c)))

    return match


def encode(value: str, codec: Mapping[str, Any] | None = None) -> str:
    codec = codec or DEFAULT_CODEC
    match = _char_matcher(codec.get("value_charset") or DEFAULT_CODEC["value_charset"])
    fits = len(value) <= int(codec.get("value_max") or 256) and all(match(c) for c in value)
    if fits and not codec.get("case_sensitive", True) and value != value.lower():
        fits = False  # case-insensitive stores lowercase only: never rely on case
    if fits:
        return value
    digest = base64.b32encode(hashlib.sha256(value.encode("utf-8")).digest()).decode().rstrip("=").lower()
    return "h-" + digest[:52]


def marker_tags(codec: Mapping[str, Any] | None, store_id: str, stack: str, address: str) -> dict[str, str]:
    codec = codec or DEFAULT_CODEC
    keys = codec.get("keys") or DEFAULT_CODEC["keys"]
    return {
        keys["managed_by"]: encode(store_id, codec),
        keys["stack"]: encode(stack, codec),
        keys["address"]: encode(address, codec),
    }
