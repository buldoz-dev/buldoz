"""The fake's provider functions (docs/specs/m0/fake-functions, 20 § Where
entries come from): their entries, and their tfplugin ``Function``
signatures, the inverse of the registry's generated-layer mapping (11 §
Generated layer from tfplugin schemas) — what the plain surface answers to
``GetFunctions``. Evaluation is build-order step FN3.

``BULDOZ_FAKE_FUNCTIONS`` names another directory of function entries.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from buldoz_provider import cty

__all__ = ["DEFAULT_FUNCTIONS", "FUNCTIONS_ENV", "declared_functions", "tf_function", "value_type"]

FUNCTIONS_ENV = "BULDOZ_FAKE_FUNCTIONS"
DEFAULT_FUNCTIONS = Path(__file__).resolve().parents[4] / "docs" / "specs" / "m0" / "fake-functions"


def declared_functions(directory: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """``{function ref: entry}`` of every ``*.json`` in the directory."""
    root = Path(directory or os.environ.get(FUNCTIONS_ENV) or DEFAULT_FUNCTIONS)
    entries = (json.loads(p.read_text("utf-8")) for p in sorted(root.glob("*.json")))
    return {e["function"]: e for e in entries}


def value_type(schema: dict[str, Any]) -> tuple[cty.Type, bool]:
    """(cty type constraint, whether null is allowed) of an entry schema."""
    kind = schema.get("type")
    nullable = isinstance(kind, list) and "null" in kind
    if isinstance(kind, list):
        rest = [k for k in kind if k != "null"]
        kind = rest[0] if len(rest) == 1 else None
    if kind is None:
        return cty.DYNAMIC, nullable
    if kind == "string":
        return cty.STRING, nullable
    if kind in ("number", "integer"):
        return cty.NUMBER, nullable
    if kind == "boolean":
        return cty.BOOL, nullable
    if kind == "array":
        element, _ = value_type(schema["items"])
        return (cty.SetType(element) if schema.get("uniqueItems") else cty.ListType(element)), nullable
    if kind == "object":
        if "properties" not in schema and isinstance(schema.get("additionalProperties"), dict):
            return cty.MapType(value_type(schema["additionalProperties"])[0]), nullable
        return cty.object_type({k: value_type(v)[0] for k, v in schema.get("properties", {}).items()}), nullable
    raise ValueError(f"no cty type for {schema!r}")


def tf_function(entry: dict[str, Any], pb: Any) -> Any:
    """The tfplugin (``pb``: tfplugin5_pb2 or tfplugin6_pb2) ``Function`` of an entry."""

    def parameter(param: dict[str, Any]) -> Any:
        t, nullable = value_type(param["schema"])
        return pb.Function.Parameter(name=param["name"], type=cty.type_json(t), allow_null_value=nullable,
                                     description=param.get("description", ""))

    params = entry["params"]
    variadic = params[-1] if params and params[-1].get("variadic") else None
    fn = pb.Function(parameters=[parameter(p) for p in params if p is not variadic],
                     summary=entry.get("summary", ""), description=entry.get("description", ""),
                     deprecation_message=entry.get("deprecated", ""))
    if variadic is not None:
        fn.variadic_parameter.CopyFrom(parameter(variadic))
    getattr(fn, "return").type = cty.type_json(value_type(entry["return"]["schema"])[0])
    return fn
