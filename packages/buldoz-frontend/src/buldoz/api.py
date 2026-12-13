"""Small top-level functions of the API (12 § B7, § B8)."""

from __future__ import annotations

import re
from typing import Any

from ._program import BuldozError, arm, program
from .origin import node_origin
from .output import Output, to_ir

__all__ = ["export", "inventory", "lookup", "moved_out"]

_EXPORT_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def export(name: str, value: Any) -> None:
    """Declare an export (16): stored as a pointer, never a value."""
    origin = node_origin()
    if not isinstance(name, str) or not _EXPORT_NAME.match(name):
        raise BuldozError(f"export name {name!r} must match [a-z][a-z0-9_]{{0,63}} (01)", origin)
    state = program()
    if name in state.exports:
        first = state.export_origins[name]
        raise BuldozError(f"export {name!r} is declared twice (first at {first['file']}:{first['line']})", origin)
    ir = to_ir(value, ("outputs", name))
    if isinstance(value, Output) and value._sensitive and not _has_tag(ir):
        # 15/16: an export is stored as a definition; a sensitive literal would
        # be stored (and shown) in clear — export a secret ref instead.
        raise BuldozError(f"export {name!r} is a sensitive literal: export a secret_ref(...) or the resource "
                          "attribute instead", origin)
    state.exports[name] = ir
    state.export_origins[name] = origin
    arm()


def lookup(kind: str, args: Any = None, *, provider: Any = None) -> Any:
    """Low-level lock-backed lookup (06 ``lookup``); provider modules wrap it as
    ``get_*`` functions. The consumed entry counts in the IR's ``lock_hash``."""
    from .resource import _default_provider
    from .synth import runtime

    origin = node_origin()
    ns = kind.split(":", 1)[-1].split(".", 1)[0]
    provider = provider or _default_provider(ns, origin)
    answer = runtime.call("lookup", {"kind": kind, "backend": provider.ir(), "args": args or {}, "origin": origin})
    program().consumed[answer["lock_key"]] = answer["value"]
    return answer["value"]


def inventory(type_name: str, filter: Any = None, *, provider: Any = None) -> list[dict[str, Any]]:
    """Low-level lock-backed inventory read (06 ``inventory``): existing
    resources that no stack manages, served by the provider of ``provider``
    with resolve-phase credentials (10) and pinned in the lock file.
    Returns ``[{pid, properties, tags}]``. ``Resource.get`` will build on it."""
    from .resource import _default_provider
    from .synth import runtime

    origin = node_origin()
    ns = type_name.split(":", 1)[0]
    provider = provider or _default_provider(ns, origin)
    backend = {**provider.ir(), "id": provider.backend_id}
    answer = runtime.call("inventory", {"type": type_name, "backend": backend, "filter": filter or {},
                                        "origin": origin})
    program().consumed[answer["lock_key"]] = answer["value"]
    return list(answer["value"].get("items", []))


def _has_tag(value: Any) -> bool:
    """A tagged IR value (``ref``, ``secret``, ``cel``, …) anywhere, ``lit`` aside."""
    if isinstance(value, dict):
        if "$t" in value:
            return value["$t"] != "lit"
        return any(_has_tag(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_tag(v) for v in value)
    return False

def moved_out(address: str, to_stack: str) -> None:
    """The resource at ``address`` (as this stack knows it) is moving to stack
    ``to_stack`` (14 § Source side): until the destination applies, this
    stack's plan waits (``await_move``) and never deletes it."""
    origin = node_origin()
    if not isinstance(address, str) or not address or not isinstance(to_stack, str) or not to_stack:
        raise BuldozError("moved_out(address, to_stack) takes two non-empty strings", origin)
    state = program()
    if address in state.resources:
        raise BuldozError(f"moved_out({address!r}): the program still declares {address}; remove it", origin)
    if state.moved_out.get(address, to_stack) != to_stack:
        raise BuldozError(f"moved_out({address!r}) names two stacks", origin)
    state.moved_out[address] = to_stack
    arm()
