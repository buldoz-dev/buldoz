"""Buldoz: the Python front-end (docs/specs/m0/12-frontend.md).

Pulumi-style surface (12 § B): ``ResourceOptions``, ``Output``, ``Config``,
``export``, ``get_stack``, ``get_project``, ``secret_ref``, ``cel``,
``nonsensitive``, ``ComponentResource``, ``group``, ``StackReference``;
resources live in ``buldoz.providers.<ns>``.

Attributes load lazily (PEP 562): ``import buldoz.synth`` — what every
synth subprocess does first — must not pay for the API, and using the API
is what arms the end-of-program ``emit``.
"""

from __future__ import annotations

from typing import Any

_EXPORTS = {
    "Output": ("output", "Output"),
    "cel": ("output", "cel"),
    "secret_ref": ("output", "secret_ref"),
    "nonsensitive": ("output", "nonsensitive"),
    "ResourceOptions": ("options", "ResourceOptions"),
    "CustomTimeouts": ("options", "CustomTimeouts"),
    "Alias": ("options", "Alias"),
    "Adopt": ("options", "Adopt"),
    "Config": ("config", "Config"),
    "ConfigMissingError": ("config", "ConfigMissingError"),
    "get_stack": ("config", "get_stack"),
    "get_project": ("config", "get_project"),
    "export": ("api", "export"),
    "moved_out": ("api", "moved_out"),
    "Stack": ("options", "Stack"),
    "lookup": ("api", "lookup"),
    "inventory": ("api", "inventory"),
    "Resource": ("resource", "Resource"),
    "Provider": ("resource", "Provider"),
    "ComponentResource": ("components", "ComponentResource"),
    "group": ("components", "group"),
    "StackReference": ("stackref", "StackReference"),
    "StackReferenceOutputDetails": ("stackref", "StackReferenceOutputDetails"),
    "BuldozError": ("_program", "BuldozError"),
    "UnknownAtSynth": ("_program", "UnknownAtSynth"),
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module 'buldoz' has no attribute {name!r}")
    import importlib

    value = getattr(importlib.import_module(f".{target[0]}", __name__), target[1])
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted([*globals(), *_EXPORTS])
