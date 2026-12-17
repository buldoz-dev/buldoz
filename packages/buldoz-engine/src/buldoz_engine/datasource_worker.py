"""Runs one user data source, outside the synth sandbox (06 § User data sources).

    python -I -m buldoz_engine.datasource_worker

stdin: ``{"root": <program root>, "name": "module:function", "file": <module
file>, "args": {...}}``
stdout: ``{"value": <JSON>}`` or ``{"error": {"type", "message"}}``

Network is allowed here (no audit hook); the engine gives this process only
resolve-phase credentials (10). The function is called with ``**args``; it
must carry the front-end's ``@data_source`` marker (``__buldoz_data_source__``,
06 § User data sources ◆), and the imported module must be the file the
engine checked and hashed (not a module of the same name already loaded or
found elsewhere). The decorator's ``__wrapped__`` (functools.wraps
convention) is preferred so the worker runs the user's body, not the RPC
stub the decorator puts in its place.
"""

from __future__ import annotations

import importlib
import json
import os
import sys

MARK = "__buldoz_data_source__"


def main() -> int:
    request = json.load(sys.stdin)
    sys.path.insert(0, request["root"])
    try:
        module_name, function_name = request["name"].split(":", 1)
        module = importlib.import_module(module_name)
        loaded = getattr(module, "__file__", None)
        if not loaded or os.path.realpath(loaded) != os.path.realpath(request["file"]):
            raise ImportError(f"{module_name} was loaded from {loaded!r}, not {request['file']!r}")
        function = getattr(module, function_name)
        if not getattr(function, MARK, False):
            raise TypeError(f"{request['name']} is not decorated with @buldoz.data_source")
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
