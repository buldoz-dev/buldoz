"""The fake's provider functions (docs/specs/m0/fake-functions, 20 § Where
entries come from): their entries and implementations, served by both of
the fake's surfaces through buldoz-python's ``buldoz_provider.functions``
(``CallFunctions``; ``GetFunctions`` / ``CallFunction``).

``BULDOZ_FAKE_FUNCTIONS`` names another directory of function entries (an
entry without an implementation here is declared, and refused when called).

Controls (``control.functions``, PROTOCOL.md), read from the daemon's
``config`` by the provider at each batch (``impure``) and each ``Describe``
(``hashes``):

- ``impure``: those functions answer differently at every call (a counter
  of the provider process appended) — what the purity kit must catch
  (FN-09, 20 § Purity contract);
- ``hashes``: ``Describe`` names another ``registry_entry_hash`` for those
  refs (FN-11, 20 § Hash check).
"""

from __future__ import annotations

import itertools
import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from buldoz_provider.functions import FunctionError, Functions, tf_function, value_type

__all__ = ["DEFAULT_FUNCTIONS", "FUNCTIONS_ENV", "IMPLEMENTATIONS", "declared_functions", "fake_functions", "impure",
           "tf_function", "value_type"]

FUNCTIONS_ENV = "BULDOZ_FAKE_FUNCTIONS"
DEFAULT_FUNCTIONS = Path(__file__).resolve().parents[4] / "docs" / "specs" / "m0" / "fake-functions"


def declared_functions(directory: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """``{function ref: entry}`` of every ``*.json`` in the directory."""
    root = Path(directory or os.environ.get(FUNCTIONS_ENV) or DEFAULT_FUNCTIONS)
    entries = (json.loads(p.read_text("utf-8")) for p in sorted(root.glob("*.json")))
    return {e["function"]: e for e in entries}


def _concat(separator: str, *parts: str) -> str:
    return separator.join(parts)


def _coalesce(value: str | None, fallback: str) -> str:
    return fallback if value is None else value


def _echo(value: Any) -> Any:
    return value


def _parse_port(text: str) -> int:
    """The decimal number ``text`` spells, 1 to 65535 (ASCII digits, no sign or spaces)."""
    if not (text.isascii() and text.isdigit()) or not 1 <= int(text) <= 65535:
        raise FunctionError(f"text: {text!r} is not a port number (1 to 65535)", 0)
    return int(text)


def _split(separator: str, text: str) -> list[str]:
    if not separator:
        raise FunctionError("separator: the empty string separates nothing", 0)
    return text.split(separator)


IMPLEMENTATIONS: dict[str, Callable[..., Any]] = {
    "fake::concat": _concat, "fake::coalesce": _coalesce, "fake::echo": _echo, "fake::parse_port": _parse_port,
    "fake::split": _split,
}


def _missing(ref: str) -> Callable[..., Any]:
    def call(*_: Any) -> Any:
        raise FunctionError(f"{ref}: declared, but the fake implements no such function")
    return call


def fake_functions(directory: str | Path | None = None) -> Functions:
    """The fake's declared functions, with their implementations."""
    return Functions({ref: (entry, IMPLEMENTATIONS.get(ref) or _missing(ref))
                      for ref, entry in declared_functions(directory).items()})


_calls = itertools.count(1)
_calls_lock = threading.Lock()


def impure(result: Any) -> Any:
    """``result`` made to depend on how many calls this process served (the
    ``impure`` control): still a value of the function's return type."""
    with _calls_lock:
        n = next(_calls)
    if isinstance(result, bool) or result is None:
        return n
    if isinstance(result, str):
        return f"{result}#{n}"
    if isinstance(result, int | float):
        return result + n
    if isinstance(result, list):
        return [*result, str(n)]
    if isinstance(result, dict):
        return {**result, "#": n}
    return result
