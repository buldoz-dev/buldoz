"""Runs one user data source, outside the synth sandbox (06 § User data sources).

    python -I -m buldoz_engine.datasource_worker

stdin: ``{"root": <program root>, "name": "module:function", "args": {...}}``
stdout: ``{"value": <JSON>}`` or ``{"error": {"type", "message"}}``

Network is allowed here (no audit hook); the engine gives this process only
resolve-phase credentials (10). The function is called with ``**args``; it
may be wrapped by the front-end's ``@data_source`` decorator, whose
``__wrapped__`` (functools.wraps convention) is preferred so the worker runs
the user's body, not the RPC stub the decorator puts in its place.
"""

from __future__ import annotations

import importlib
import json
import sys


def main() -> int:
    request = json.load(sys.stdin)
    sys.path.insert(0, request["root"])
    try:
        module_name, function_name = request["name"].split(":", 1)
        function = getattr(importlib.import_module(module_name), function_name)
        function = getattr(function, "__wrapped__", function)
        value = function(**request.get("args", {}))
        out = json.dumps({"value": value}, allow_nan=False)
    except Exception as exc:  # noqa: BLE001 - every failure is reported to the engine
        out = json.dumps({"error": {"type": type(exc).__name__, "message": str(exc)}})
    sys.stdout.write(out)
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
