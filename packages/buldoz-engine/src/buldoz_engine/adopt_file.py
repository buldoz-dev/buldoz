"""A stack's adoption file (01 § Adopt, adopt-file.schema.json; written by
``bdz import terraform``, docs/plan/tf-import.md): address → the node it
adopts, by its primary identifier.

``apply_adoption_file`` adds ``adopt: {identifier}`` to the IR's nodes after
synth, so the adoptions are planned, shown and applied as any adopt the
program declares. An entry the IR contradicts is ``plan.adopt_file_mismatch``;
an entry whose address already has a live row is inert (01: an adopt is
checked against state, not re-run), and a file of inert entries only is
spent: the plan's warnings say it can be deleted.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

from buldoz_core.schema import Validator

from .plan import PlanError

__all__ = ["adopt_file_schema", "apply_adoption_file", "load_adoption_file", "write_adoption_file"]

_LIVE = ("live", "partial", "tainted")


@cache
def adopt_file_schema() -> dict[str, Any]:
    """Packaged copy of docs/specs/m0/adopt-file.schema.json (kept identical by a test)."""
    text = resources.files("buldoz_engine").joinpath("schemas/adopt-file.schema.json").read_text("utf-8")
    return json.loads(text)


def _mismatch(path: str | Path, message: str) -> PlanError:
    return PlanError.one("plan.adopt_file_mismatch", f"{path}: {message}")


def load_adoption_file(path: str | Path) -> dict[str, Any]:
    try:
        doc = json.loads(Path(path).read_bytes())
    except (OSError, ValueError) as exc:
        raise _mismatch(path, f"unreadable: {exc}") from None
    problems = list(Validator(adopt_file_schema()).iter_errors(doc))
    if problems:
        where = "/".join(map(str, problems[0].absolute_path))
        raise _mismatch(path, f"{'at ' + where + ': ' if where else ''}{problems[0].message}")
    return doc


def write_adoption_file(path: str | Path, doc: Mapping[str, Any]) -> None:
    problems = list(Validator(adopt_file_schema()).iter_errors(doc))
    if problems:  # the importer's own bug: never write a file the engine refuses
        raise ValueError(f"adoption file: {problems[0].message}")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n", "utf-8")


def apply_adoption_file(ir: dict[str, Any], doc: Mapping[str, Any], *, path: str | Path, stack: str,
                        rows: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Add the file's adoptions to ``ir`` (in place); the plan warnings it
    gives (a spent file). ``rows``: address → row data of the stack."""
    if doc["stack"] != stack:
        raise _mismatch(path, f"written for stack {doc['stack']!r}, not {stack!r}")
    nodes = {n["address"]: n for n in ir.get("resources", [])}
    pending = 0
    for address, entry in sorted(doc["adopt"].items()):
        node = nodes.get(address)
        if node is None:
            raise _mismatch(path, f"{address} ({entry.get('tf', entry['type'])}): the program declares no "
                            "resource at this address (the program and the address map diverged)")
        for key in ("type", "backend"):
            if node.get(key) != entry[key]:
                raise _mismatch(path, f"{address}: the file adopts a {entry['type']} on {entry['backend']}, the "
                                f"program declares a {node.get('type')} on {node.get('backend')}")
        declared = node.get("adopt")
        if declared is not None:
            if declared.get("identifier") != entry["identifier"]:
                raise _mismatch(path, f"{address}: the program adopts {declared.get('identifier')}, the file "
                                f"{entry['identifier']}")
            continue
        if (rows.get(address) or {}).get("status") in _LIVE:
            continue  # adopted already: inert
        node["adopt"] = {"identifier": dict(entry["identifier"])}
        pending += 1
    if pending == 0:
        return [{"message": f"every adoption of {path} is done (each address has a live row): the file can be "
                            "deleted"}]
    return []
