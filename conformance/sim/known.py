"""Known, documented findings (docs/plan/simulation.md § Findings) that are
not fixed: a violation matching one is reported with its finding id, and a
seed whose every violation is known is an ``xfail`` (never a silent skip).
Keep each matcher narrow: it must not hide a new bug that looks alike.
``BULDOZ_SIM_STRICT=1`` turns them back into failures.

A finding may also *explain* the consequences its root violation drags
along (``explains``: codes that, in a seed where the root matched, are
attributed to it — a move that can never succeed leaves its row `moving`,
its entry open and the program unconverged)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from .invariants import Violation


@dataclass
class Known:
    summary: str
    root: Callable[[Violation], bool]
    explains: set[str] = field(default_factory=set)


# None open: F5, F6, F8 and F11 are fixed (docs/plan/simulation.md § Findings).
KNOWN: dict[str, Known] = {}


def classify_all(violations: list[Violation]) -> dict[int, str | None]:
    """index -> finding id (or None) for each violation of one seed."""
    out: dict[int, str | None] = {}
    roots = set()
    for i, v in enumerate(violations):
        out[i] = next((fid for fid, k in KNOWN.items() if k.root(v)), None)
        if out[i]:
            roots.add(out[i])
    for i, v in enumerate(violations):
        if out[i] is None:
            out[i] = next((fid for fid in sorted(roots) if v.code in KNOWN[fid].explains), None)
    return out


def classify(violation: Violation) -> str | None:
    return classify_all([violation])[0]
