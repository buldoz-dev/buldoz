"""Read registry bundles inside synth (11 § Build output), cheaply.

The engine opens and verifies each bundle (root hash, entry hashes, schema)
and names it in ``hello``::

    "registries": {"<ns>": {"root": "sha256:…", "path": "/abs/bundle/dir"}}

Here entries are only read (plain ``json``, no jsonschema: import cost is
paid on every plan), lazily, once per type.
"""

from __future__ import annotations

import json
import os
from functools import cache
from typing import Any

from ._program import BuldozError

__all__ = ["bundle"]


class Bundle:
    def __init__(self, ns: str, root: str, path: str):
        self.ns, self.root, self.path = ns, root, path
        with open(os.path.join(path, "index.json"), "rb") as f:
            self.index: dict[str, str] = json.load(f)
        self._entries: dict[str, dict[str, Any]] = {}

    def types(self) -> list[str]:
        return sorted(self.index)

    def entry(self, type_name: str) -> dict[str, Any]:
        cached = self._entries.get(type_name)
        if cached is None:
            entry_hash = self.index[type_name]
            with open(os.path.join(self.path, "types", entry_hash.split(":", 1)[1] + ".json"), "rb") as f:
                cached = self._entries[type_name] = json.load(f)
        return cached


@cache
def _open(ns: str, root: str, path: str) -> Bundle:
    return Bundle(ns, root, path)


def bundle(ns: str) -> Bundle:
    from .synth import runtime

    registries = runtime.hello().get("registries") or {}
    spec = registries.get(ns)
    if not spec or not spec.get("path"):
        raise BuldozError(
            f"no registry bundle for namespace {ns!r} in this synth (hello.registries); "
            f"is it declared in buldoz.toml [registries]? known: {sorted(registries)}"
        )
    return _open(ns, spec.get("root", ""), spec["path"])
