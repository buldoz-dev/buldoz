"""Diagnostics shared by every validation layer (docs/specs/m0/01-ir.md,
"Validation layers"): a stable machine code, a human message, the JSON path
of the offending value and the origin(s) of the nodes involved."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

__all__ = ["Diagnostic", "ValidationFailed"]

Path = tuple[str | int, ...]


@dataclass(frozen=True)
class Diagnostic:
    code: str  # stable identifier, e.g. "ir.duplicate_address"; tests assert on it
    message: str
    path: Path = ()  # JSON path in the validated document
    origin: dict[str, Any] | None = None  # origin of the node at fault, if any
    related: tuple[dict[str, Any], ...] = field(default=())  # other origins involved

    def pointer(self) -> str:
        """RFC 6901 JSON Pointer of ``path``."""
        return "".join(
            "/" + str(p).replace("~", "~0").replace("/", "~1") for p in self.path
        )

    def __str__(self) -> str:
        where = self.pointer() or "/"
        at = ""
        if self.origin:
            at = f" ({self.origin.get('file')}:{self.origin.get('line')})"
        return f"{self.code} at {where}{at}: {self.message}"


class ValidationFailed(ValueError):
    """Raised by the ``check_*`` helpers; carries every diagnostic found."""

    def __init__(self, diagnostics: list[Diagnostic]):
        self.diagnostics = diagnostics
        super().__init__("\n".join(str(d) for d in diagnostics))
