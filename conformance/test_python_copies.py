"""buldoz-python's copies of this repository's contracts match their sources.

Contracts are canonical in this repository; language repositories carry
copies. buldoz-python (pinned in BULDOZ_PYTHON_REV) never depends on this
repository: it copies what it needs (the JSON schemas buldoz-core ships, the
protos its stubs are generated from, the fake registry bundle, the JCS and IR
vectors), listed in its vendor/SOURCES.json. A contract changed here without
a sync there (its scripts/sync_contracts.py) and a new pin fails these
tests. (Replaces buldoz-core's test_schema_copy.py.)
"""

from __future__ import annotations

import filecmp
import json
from pathlib import Path

import pytest

import buldoz_core
from conftest import ROOT


def _python_repo() -> Path | None:
    """The buldoz-python checkout buldoz-core is installed from (editable path
    source: <repo>/packages/buldoz-core/src/buldoz_core)."""
    repo = Path(buldoz_core.__file__).resolve().parents[4]
    return repo if (repo / "vendor" / "SOURCES.json").is_file() else None


PYTHON_REPO = _python_repo()
COPIES: dict[str, str] = (
    json.loads((PYTHON_REPO / "vendor" / "SOURCES.json").read_text("utf-8"))["copies"] if PYTHON_REPO else {}
)


def _differences(source: Path, copy: Path) -> list[str]:
    if source.is_file():
        return [] if copy.is_file() and filecmp.cmp(source, copy, shallow=False) else [copy.name]
    if not copy.is_dir():
        return ["(missing)"]

    def files(root: Path) -> set[str]:
        return {p.relative_to(root).as_posix() for p in root.rglob("*")
                if p.is_file() and "__pycache__" not in p.parts}

    mine, theirs = files(source), files(copy)
    return sorted((mine ^ theirs) | {f for f in mine & theirs
                                     if not filecmp.cmp(source / f, copy / f, shallow=False)})


@pytest.mark.skipif(PYTHON_REPO is None, reason="buldoz-core not installed from a buldoz-python checkout")
def test_every_vendored_path_exists_here():
    assert sorted(s for s in COPIES if not (ROOT / s).exists()) == []


@pytest.mark.skipif(PYTHON_REPO is None, reason="buldoz-core not installed from a buldoz-python checkout")
@pytest.mark.parametrize("source", sorted(COPIES))
def test_copy_matches_the_source(source):
    diff = _differences(ROOT / source, PYTHON_REPO / COPIES[source])
    assert diff == [], (f"buldoz-python's {COPIES[source]} differs from {source} ({diff}): run its "
                        "scripts/sync_contracts.py --from <this checkout>, then bump BULDOZ_PYTHON_REV")
