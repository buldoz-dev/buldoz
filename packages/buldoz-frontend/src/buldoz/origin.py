"""Origin capture (12 § A7, 01 § Origin): where in the user's program a node
was declared. The origin is the innermost frame outside the ``buldoz``
package and inside the program root; ``stack`` lists every such user frame,
outermost first, when the call went through user helper functions."""

from __future__ import annotations

import os
import sys
from typing import Any

_PACKAGE = os.path.dirname(os.path.abspath(__file__)) + os.sep


def _relative(path: str, root: str) -> str | None:
    absolute = os.path.abspath(path)
    if not absolute.startswith(root.rstrip(os.sep) + os.sep):
        return None
    return os.path.relpath(absolute, root)


def capture(skip: int = 1) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """(origin, user stack outermost-first)."""
    from ._program import program_root

    root = os.path.abspath(program_root())
    frames: list[dict[str, Any]] = []
    frame = sys._getframe(skip)
    while frame is not None:
        filename = frame.f_code.co_filename
        if not filename.startswith("<") and not os.path.abspath(filename).startswith(_PACKAGE):
            relative = _relative(filename, root)
            if relative is not None:
                frames.append({"file": relative, "line": frame.f_lineno})
        frame = frame.f_back
    if not frames:
        return None, []
    return frames[0], list(reversed(frames))


def node_origin() -> dict[str, Any]:
    origin, stack = capture(2)
    if origin is None:
        return {"file": "<unknown>", "line": 1}
    out = dict(origin)
    if len(stack) > 1:
        out["stack"] = stack
    return out
