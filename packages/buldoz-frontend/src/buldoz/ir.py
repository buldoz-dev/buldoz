"""Build the IR of the program (01) from the declared state.

Called automatically when the program returns (the runtime's finish hook,
armed by the first declaration) unless the program called
``buldoz.synth.emit`` itself."""

from __future__ import annotations

import hashlib
import os
import platform
import sys
from typing import Any

from ._program import program, program_root

BULDOZ_VERSION = "0.1.0"


def _digest(value: Any) -> str:
    from buldoz_core.hashing import digest

    return digest(value)


def _sources_hash(root: str, entry: str | None) -> str:
    files: dict[str, str] = {}
    candidates = [entry] if entry else []
    candidates += [getattr(m, "__file__", None) for m in list(sys.modules.values())]
    prefix = root.rstrip(os.sep) + os.sep
    for path in candidates:
        if not path or not os.path.abspath(path).startswith(prefix) or not os.path.isfile(path):
            continue
        with open(path, "rb") as f:
            files[os.path.relpath(path, root)] = hashlib.sha256(f.read()).hexdigest()
    return _digest(dict(sorted(files.items())))


def build_ir() -> dict[str, Any]:
    from .synth import runtime

    state = program()
    hello = runtime.hello()
    root = program_root()
    entry = state.entry or (sys.argv[0] if sys.argv and sys.argv[0] else None)
    registries = hello.get("registries") or {}
    namespaces = sorted(state.registries_used | {p.ns for p in state.providers.values()})
    ir: dict[str, Any] = {
        "ir_version": "0.1",
        "stack": hello["stack"],
        "program": {
            "entry": os.path.relpath(entry, root) if entry else "main.py",
            "sources_hash": _sources_hash(root, entry),
            "buldoz": BULDOZ_VERSION,
            "python": platform.python_version(),
        },
        "lock_hash": _digest(state.consumed),
        "registries": {ns: registries[ns]["root"] for ns in namespaces if ns in registries},
        "backends": {bid: p.ir() for bid, p in sorted(state.providers.items())},
        "resources": [state.resources[a]._node for a in sorted(state.resources)],
    }
    if state.exports:
        ir["outputs"] = dict(sorted(state.exports.items()))
    if state.stack_reads:
        ir["stack_reads"] = list(state.stack_reads)
    if state.known_reads:
        ir["known_reads"] = list(state.known_reads)
    if state.moved_out:
        ir["moved_out"] = [{"address": a, "to_stack": s} for a, s in sorted(state.moved_out.items())]
    return ir
