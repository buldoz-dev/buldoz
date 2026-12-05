"""Run a program in-process for the user's unit tests (12 § B10)::

    from buldoz.testing import synth
    ir = synth("main.py", config={"stage": "test", "fake:region": "eu-west-3", "fake:account": "1"},
               registries={"fake": "path/to/bundle"})
    assert ir["resources"][0]["properties"]["Name"] == "test-orders"

No engine, no sandbox, no network: lookups are answered from the given lock
file only (a miss raises ``RpcError("LockMiss")``), ``known`` values and other
stacks' values come from the arguments, autonames stay unresolved. The IR is
validated (shape + graph, 01) and returned as a dict.
"""

from __future__ import annotations

import json
import os
import runpy
import sys
from pathlib import Path
from typing import Any

from . import _program
from .synth import runtime

__all__ = ["synth"]


class _InProcessChannel:
    def __init__(self, *, hello: dict[str, Any], lock: dict[str, Any], known: dict[str, Any],
                 stacks: dict[str, Any]):
        self.hello, self.lock, self.known, self.stacks = hello, lock, known, stacks
        self.ir: dict[str, Any] | None = None

    def request(self, method: str, params: dict[str, Any]) -> Any:
        handler = getattr(self, f"_{method}", None)
        if handler is None:
            raise runtime.RpcError("InvalidArgs", f"{method} is not available in buldoz.testing")
        return handler(params)

    def _hello(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.hello

    def _log(self, params: dict[str, Any]) -> None:
        return None

    def _lookup(self, params: dict[str, Any]) -> dict[str, Any]:
        kind = params["kind"] if params["kind"].startswith("lookup:") else f"lookup:{params['kind']}"
        for key, entry in sorted(self.lock.get("entries", {}).items()):
            if entry.get("kind") == kind and entry.get("args") == params.get("args", {}):
                return {"value": entry["value"], "lock_key": key}
        raise runtime.RpcError("LockMiss", f"{kind} {params.get('args')} is not in the lock file", params.get("origin"))

    def _secret(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"handle": {"$t": "secret", "ref": params["ref"]}}

    def _known(self, params: dict[str, Any]) -> dict[str, Any]:
        address = params.get("address") or params.get("node", {}).get("address")
        key = f"{address}#{'.'.join(map(str, params.get('path', [])))}"
        return {"value": self.known[key]} if key in self.known else {"unknown": "not given to testing.synth"}

    def _stack_read(self, params: dict[str, Any]) -> dict[str, Any]:
        stack = self.stacks.get(params["stack"], {})
        if "export" in params:
            values = stack.get("exports", {})
            name = params["export"]
        else:
            values = stack.get("resources", {})
            name = params["address"]
        if name not in values:
            raise runtime.RpcError("LookupFailed", f"stack {params['stack']} has no {name!r} in testing.synth(stacks=…)")
        return {"value": values[name]}

    def _emit(self, params: dict[str, Any]) -> dict[str, Any]:
        from buldoz_core.ir import semantic_hash, validate_ir

        diagnostics = validate_ir(params["ir"])
        if diagnostics:
            raise runtime.RpcError(
                "InvalidIR", f"{len(diagnostics)} IR diagnostic(s)",
                [{"code": d.code, "message": d.message, "path": list(d.path)} for d in diagnostics],
            )
        self.ir = params["ir"]
        return {"ir_hash": semantic_hash(self.ir)}


def synth(
    entry: str | os.PathLike[str],
    *,
    config: dict[str, Any] | None = None,
    stack: str = "test",
    project: str = "test",
    registries: dict[str, str | os.PathLike[str]] | None = None,
    lock: str | os.PathLike[str] | None = None,
    known: dict[str, Any] | None = None,
    stacks: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run ``entry`` in this process and return its IR (see module docstring).

    ``known`` maps ``"<address>#<dotted path>"`` to values known at plan (6c);
    ``stacks`` maps a stack name to ``{"exports": {...}, "resources": {...}}``."""
    entry_path = Path(entry).resolve()
    root = str(entry_path.parent)
    hello: dict[str, Any] = {"stack": stack, "project": project, "backends": {}, "config": dict(config or {}),
                             "mode": "strict", "synth_version": runtime.SYNTH_VERSION, "registries": {}}
    for ns, path in (registries or {}).items():
        manifest = json.loads((Path(path) / "manifest.json").read_text("utf-8"))
        hello["registries"][ns] = {"root": manifest["root"], "path": str(Path(path).resolve())}
    lock_data = json.loads(Path(lock).read_text("utf-8")) if lock else {"entries": {}}
    channel = _InProcessChannel(hello=hello, lock=lock_data, known=known or {}, stacks=stacks or {})

    saved_state = dict(runtime._state)  # noqa: SLF001 - same package
    saved_path, saved_argv = list(sys.path), list(sys.argv)
    _forget_provider_modules()
    runtime._state.update(channel=channel, hello=hello, emitted=None, root=root, finish=[])  # noqa: SLF001
    _program.reset(root=root, entry=str(entry_path), channel=channel)
    sys.path.insert(0, root)
    sys.argv = [str(entry_path)]
    try:
        runpy.run_path(str(entry_path), run_name="__main__")
        runtime.run_finish_hooks()
    finally:
        runtime._state.clear()  # noqa: SLF001
        runtime._state.update(saved_state)  # noqa: SLF001
        sys.path[:], sys.argv[:] = saved_path, saved_argv
        _forget_provider_modules()
        _program.reset()
    if channel.ir is None:
        raise runtime.RpcError("NoEmit", "the program declared nothing and did not emit an IR")
    return channel.ir


def _forget_provider_modules() -> None:
    from . import providers

    for name in [n for n in list(sys.modules) if n.startswith("buldoz.providers.")]:
        ns = name.split(".")[2]
        sys.modules.pop(name, None)
        vars(providers).pop(ns, None)
