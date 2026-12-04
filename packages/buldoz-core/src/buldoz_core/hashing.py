"""Buldoz hashes: ``sha256:`` + hex of the JCS bytes (README "Conventions")."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from .jcs import canonicalize

__all__ = ["HASH_PATTERN", "digest", "digest_bytes", "is_hash"]

HASH_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")


def digest(value: Any) -> str:
    """Hash of a JSON value: two values differing only in key order or number
    spelling hash the same."""
    return digest_bytes(canonicalize(value))


def digest_bytes(data: bytes) -> str:
    """Hash of raw bytes, in the same ``sha256:<hex>`` form."""
    return "sha256:" + hashlib.sha256(data).hexdigest()


def is_hash(text: str) -> bool:
    return bool(HASH_PATTERN.match(text))
