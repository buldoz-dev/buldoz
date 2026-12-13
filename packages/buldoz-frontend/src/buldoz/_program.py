"""Per-synth program state shared by the front-end API (12 § A, § B).

One synth = one program run. The state holds what the IR builder needs at
the end: declared resources, providers, exports, the lock-backed answers
the program consumed (for ``lock_hash``), the stack/known reads (6c), and the
token table of the run. ``reset()`` gives a fresh state (``buldoz.testing``
runs several programs in one process).

The first use of a declaration API (resource, provider, export) arms the
end-of-program hook: when the program returns, the runtime builds and
``emit``s the IR unless the program already did (Pulumi programs never call
emit themselves).
"""

from __future__ import annotations

import os
import secrets as _secrets
from dataclasses import dataclass, field
from typing import Any

__all__ = ["Program", "UnknownAtSynth", "BuldozError", "program", "reset"]


class BuldozError(Exception):
    """A user error in a Buldoz program. ``origin`` points at the user's line."""

    def __init__(self, message: str, origin: dict[str, Any] | None = None):
        where = f" ({origin['file']}:{origin['line']})" if origin else ""
        super().__init__(f"{message}{where}")
        self.origin = origin


class UnknownAtSynth(BuldozError):
    """A value only known at apply was inspected at synth (12 § B3)."""


@dataclass
class Program:
    run_key: bytes = field(default_factory=lambda: _secrets.token_bytes(32))
    tokens: list[Any] = field(default_factory=list)  # index -> Output
    resources: dict[str, Any] = field(default_factory=dict)  # address -> Resource
    providers: dict[str, Any] = field(default_factory=dict)  # backend id -> Provider
    exports: dict[str, Any] = field(default_factory=dict)  # name -> value
    export_origins: dict[str, Any] = field(default_factory=dict)
    consumed: dict[str, Any] = field(default_factory=dict)  # lock_key -> value
    stack_reads: list[dict[str, Any]] = field(default_factory=list)
    known_reads: list[dict[str, Any]] = field(default_factory=list)
    moved_out: dict[str, str] = field(default_factory=dict)  # address -> to_stack (14)
    registries_used: set[str] = field(default_factory=set)
    component_stack: list[Any] = field(default_factory=list)  # active `group()` scopes, innermost last
    components: dict[str, Any] = field(default_factory=dict)  # address prefix -> ComponentResource / group
    # Values known at plan, from the engine's `known` answers: (address, path) -> (known?, value).
    known_cache: dict[tuple[str, tuple], tuple[bool, Any]] = field(default_factory=dict)
    # apply() results per (function, inputs): a function runs at most once per synth.
    apply_cache: dict[tuple[int, str], tuple[Any, Any]] = field(default_factory=dict)
    armed: bool = False
    root: str | None = None
    entry: str | None = None
    # Set by buldoz.testing: an in-process stand-in for the synth channel.
    channel: Any = None


_current = Program()


def program() -> Program:
    return _current


def reset(root: str | None = None, entry: str | None = None, channel: Any = None) -> Program:
    global _current
    _current = Program(root=root, entry=entry, channel=channel)
    return _current


def arm() -> None:
    """Register the end-of-program emit hook (once per program)."""
    state = program()
    if state.armed:
        return
    state.armed = True
    from .synth import runtime

    runtime.add_finish_hook(_finish)


def _finish() -> None:
    from .synth import runtime

    if runtime.emitted() is not None:
        return
    from .ir import build_ir

    runtime.emit(build_ir())


def program_root() -> str:
    state = program()
    if state.root:
        return state.root
    from .synth import runtime

    root = runtime._state.get("root")  # noqa: SLF001 - same package
    return root or os.getcwd()
