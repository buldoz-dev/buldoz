"""Buldoz engine: synth host (06), lock file, resolver interface.

The names below are imported on first use (PEP 562): ``import
buldoz_engine.cli`` must not pay for the synth host, the lock file schema
and what they import (``bdz --help`` start time).
"""

from importlib import import_module
from typing import Any

from . import perf  # noqa: F401 - first: its clock starts before the other imports (BULDOZ_PERF)
from .environment import take_passphrase  # stdlib only: cheap at import

take_passphrase()  # BULDOZ_PASSPHRASE leaves os.environ before any child process starts

_LAZY = {
    "LockFile": ".lock",
    "LockMiss": ".lock",
    "lock_key": ".lock",
    "Resolved": ".resolver",
    "Resolver": ".resolver",
    "StaticResolver": ".resolver",
    "SynthError": ".synth",
    "SynthResult": ".synth",
    "run_synth": ".synth",
}

__all__ = sorted(_LAZY)


def __getattr__(name: str) -> Any:
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module, __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *_LAZY})
