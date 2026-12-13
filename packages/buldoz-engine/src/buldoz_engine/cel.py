"""CEL evaluation for the planner: registry ``derive`` expressions, IR ``cel``
values, ``cel`` normalizers, ``autoname.ending.when`` (01, 02, 11, 12 § A5).

Backed by ``cel-expr-python``, the official CEL runtime for Python
(github.com/cel-expr/cel-python, wheels for Linux/macOS/Windows, CPython
3.10–3.14, no Python dependencies, ~2 ms import). Real CEL semantics: strict
typing (``1 + 2.5`` is an error), ``has()`` on map keys, macros (``map``,
``filter``, ``exists``…). The fake daemon's ``cel_lite`` subset stays where it
is: the fake must not depend on the engine, and every expression it evaluates
also passes here (tested).

Variables are declared ``dyn``; values are plain JSON values (dict, list,
str, int, float, bool, None). An evaluation error (missing key, no overload)
raises ``CelError``; it never returns a partial value.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
from typing import Any

from cel_expr_python import cel as _cel

__all__ = ["CelError", "check", "evaluate"]


class CelError(ValueError):
    """Compile or evaluation error of a CEL expression."""


# The CEL environment: standard library plus the ``strings`` extension
# (``lowerAscii``, ``upperAscii``, ``replace``, ``split``, ``trim``…), which
# normalizers need for case-insensitive provider values (11 § Normalization).
_CONFIG = _cel.NewEnvConfigFromYaml("extensions:\n  - name: strings\n")


@lru_cache(maxsize=1024)
def _compiled(source: str, names: tuple[str, ...]) -> Any:
    env = _cel.NewEnv(config=_CONFIG, variables={name: _cel.Type.DYN for name in names})
    try:
        return env.compile(source)
    except RuntimeError as exc:
        raise CelError(f"CEL compile error in {source!r}: {exc}") from None


def check(source: str, names: tuple[str, ...] | list[str] = ()) -> None:
    """Compile ``source`` with the given variable names; raise ``CelError`` if invalid."""
    _compiled(source, tuple(sorted(names)))


def evaluate(source: str, env: Mapping[str, Any]) -> Any:
    """Evaluate ``source`` with the given variables; return a plain JSON value."""
    names = tuple(sorted(env))
    expression = _compiled(source, names)
    try:
        result = expression.eval(data=dict(env))
    except RuntimeError as exc:
        raise CelError(f"CEL evaluation error in {source!r}: {exc}") from None
    if result.type() == _cel.Type.ERROR:
        raise CelError(f"CEL evaluation error in {source!r}: {result.value()}")
    return _plain(result.plain_value())


def _plain(value: Any) -> Any:
    """CEL plain values → JSON-shaped Python values (bytes/timestamps refused)."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise CelError(f"CEL result has a non-string map key {k!r}")
            out[k] = _plain(v)
        return out
    raise CelError(f"CEL result of type {type(value).__name__} is not a JSON value")
