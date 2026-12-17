"""The fake registry bundle (docs/specs/m0/fake-registry, layout of 11 §
Build output), read as per-type facts: buldoz-python's ``buldoz_provider.registry``.

The fake cloud's behaviour is *driven by* these entries: identity, natural
keys, create-only / read-only / write-only / generated attributes, tag
handling, idempotency, collections, composite steps, LRO operations and
observe capabilities all come from here, never from per-type code.
"""

from __future__ import annotations

from buldoz_provider.registry import Registry as FakeRegistry
from buldoz_provider.registry import TypeSpec

__all__ = ["FakeRegistry", "TypeSpec"]
