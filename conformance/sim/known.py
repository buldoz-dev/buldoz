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


KNOWN: dict[str, Known] = {
    "F5": Known("create-then-tag `none` type (fake:TaggedLate): an object made by a create whose tag call "
                "failed, or whose answer was lost before a retry, stays untagged, untracked and unreported",
                lambda v: v.code == "orphan" and "fake:TaggedLate" in v.message and "address marker None" in v.message),
    "F8": Known("a composite's `tags` step (put-style) replaces the whole tag set: tags another tool added "
                "are removed",
                lambda v: v.code == "foreign-tag-removed" and "fake:Composite" in v.message),
    "F11": Known("a rename (alias move) of an object deleted outside: the move's marker rewrite fails "
                 "NotFound at every apply, the stack never converges",
                 lambda v: v.code == "final-apply-failed" and " move: NotFound" in v.message,
                 {"no-convergence", "not-converged", "journal-open", "transitional-row", "stale-row",
                  "final-plan-error", "final-apply-failed", "dangling-ref"}),
}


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
