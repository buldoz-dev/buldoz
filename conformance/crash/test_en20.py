"""EN-20: crash point × operation × identity kind → recover, one apply →
no duplicate object, no lost object, the next plan is empty.

Identity kinds: tag on create (`fake:Tagged`), natural key + derived identity
(`fake:Named`), client token (`fake:Opaque`, state_only: no markers), no
idempotency (`fake:TaggedLate`: create, then tag).

C1/C4/C5 are engine-side (``BULDOZ_FAULT``); C2 is the fake holding the
response of the call (the harness kills the engine on the event). C3 needs a
``Pending`` answer: none of these types is an LRO, so C3 is covered by
EN-24/25 on `fake:Slow`."""

from __future__ import annotations

import pytest

from .conftest import TYPES

KINDS = ["tagged", "named", "opaque", "late"]
POINTS = ["C1", "C2", "C3", "C4", "C5"]
OPS = ["create", "update", "delete"]

# Combinations whose expected outcome is not EN-20's, with the test that covers them.
NOT_MEANINGFUL = {
    "C3": "C3 needs an LRO (Pending); these types answer Done — EN-24/25 cover C3 on fake:Slow",
    ("C2", "create", "late"): "no idempotency, no markers yet: recover cannot find the object — "
                              "abandoned + orphan suspect, by design (EN-21)",
}

# fake op of the mutating call per (operation, kind) for C2
C2_OP = {"create": "create", "update": "update", "delete": "delete"}


def _setup(crash, op: str, kind: str) -> dict:
    """The config of the crashed run (and the state before it)."""
    if op == "create":
        return {"kind": kind}
    crash.converge(kind=kind)  # the object exists
    if op == "update":
        return {"kind": kind, "v": 2}
    return {"kind": kind, "present": 0}


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("point", POINTS)
def test_en20(crash, point, op, kind):
    reason = NOT_MEANINGFUL.get(point) or NOT_MEANINGFUL.get((point, op, kind))
    if reason:
        pytest.skip(reason)
    type_name = TYPES[kind]
    cfg = _setup(crash, op, kind)
    if point == "C2":
        crash.crash_held("C2", C2_OP[op], type_name, **cfg)
    else:
        crash.crash(point, **cfg)

    report = crash.recover(**cfg)
    assert report["status"] == "finished", report
    assert crash.open_entries() == []
    row = crash.row()
    assert row is None or row["status"] in ("live", "gone"), row

    crash.converge(**cfg)
    objects = crash.objects(type_name)
    if op == "delete":
        assert objects == [], objects
        assert crash.row()["status"] == "gone"
    else:
        assert len(objects) == 1, objects  # no duplicate, nothing lost
        row = crash.row()
        assert row["status"] == "live" and row["pid"] == objects[0]["pid"]
        if op == "update":
            props = objects[0]["properties"] if "properties" in objects[0] else objects[0]
            assert _version_of(kind, props) == 2, props


def _version_of(kind: str, props: dict) -> int:
    props = props.get("all_properties") or props.get("props") or props
    if kind == "tagged":
        return int(props["Size"])
    if kind == "named":
        return int(props["Policy"]["Allow"][0][1:])
    if kind == "opaque":
        return int(props["Payload"].split()[-1])
    return int(props["Description"].split()[-1])
