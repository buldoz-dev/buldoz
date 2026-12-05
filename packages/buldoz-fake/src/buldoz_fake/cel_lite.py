"""The tiny CEL subset the fake registry's ``derive`` expressions use: string
literals in single quotes, identifiers with member access (``props.Name``)
and ``+`` concatenation. Enough for the fake cloud to compute the same
derived attributes (ARNs) the planner derives at plan time; the engine uses
a real CEL implementation (build-order step 7). Anything else is rejected.
"""

from __future__ import annotations

import re
from typing import Any

_TOKEN = re.compile(r"\s*(?:'((?:[^'\\]|\\.)*)'|([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)|(\+))")


class CelLiteError(ValueError):
    pass


def evaluate(expression: str, env: dict[str, Any]) -> str:
    parts: list[str] = []
    pos, expect_term = 0, True
    while pos < len(expression):
        match = _TOKEN.match(expression, pos)
        if match is None:
            if expression[pos:].strip() == "":
                break
            raise CelLiteError(f"unsupported CEL at {pos}: {expression!r}")
        literal, name, plus = match.groups()
        if plus:
            if expect_term:
                raise CelLiteError(f"unexpected '+' in {expression!r}")
            expect_term = True
        else:
            if not expect_term:
                raise CelLiteError(f"missing '+' in {expression!r}")
            if literal is not None:
                parts.append(re.sub(r"\\(.)", r"\1", literal))
            else:
                value: Any = env
                for segment in name.split("."):
                    if not isinstance(value, dict) or segment not in value:
                        raise CelLiteError(f"unknown name {name!r} in {expression!r}")
                    value = value[segment]
                parts.append(str(value))
            expect_term = False
        pos = match.end()
    if expect_term:
        raise CelLiteError(f"incomplete expression {expression!r}")
    return "".join(parts)
