"""EN-28: replace × crash at each of R1–R7 (create-before-destroy) and D1–D4
(delete-before-replace) × {provider-assigned identity (`fake:Tagged`, a
create-only `Name` change), autonamed (`fake:Named`, a create-only `Target`
change)} → recover → the row tracks exactly one live object, the deposed list
is right, no object leaked or deleted twice; then one apply converges.

Crash points (faults.py): Rk / Dk fire right after step k of 03 § Replace;
R3, R7 and D3 sit between their row write and the journal close; R4 and D4
after the journal close."""

from __future__ import annotations

import pytest

from .conftest import TYPES

KINDS = {"provider-assigned": "tagged", "autonamed": "named_auto"}


def _change(kind: str) -> dict:
    return {"rename": 1}  # Tagged.Name / Named.Target: create-only → replace


def _check_after_recover(crash, type_name: str) -> None:
    row = crash.row()
    objects = {o["pid"] for o in crash.objects(type_name)}
    if row is None:  # DBR between the delete and the create: no object, no row
        assert objects == set(), objects
        return
    assert row["status"] in ("live", "partial", "tainted"), row
    assert row["pid"] in objects, (row["pid"], objects)  # tracks a live object
    deposed = [d["pid"] for d in row.get("deposed") or []]
    assert len(deposed) == len(set(deposed)) and row["pid"] not in deposed
    assert all(d.get("status") == "live" for d in row.get("deposed") or []), row["deposed"]
    assert objects == {row["pid"], *deposed}, (objects, row)  # nothing leaked
    assert not row.get("replacing")


@pytest.mark.parametrize("identity", sorted(KINDS))
@pytest.mark.parametrize("point", ["R1", "R2", "R3", "R4", "R5", "R6", "R7"])
def test_en28_cbd(crash, point, identity):
    kind = KINDS[identity]
    type_name = TYPES[kind]
    crash.converge(kind=kind)
    deletes_before = _deletes(crash)
    crash.crash(point, kind=kind, **_change(kind))
    report = crash.recover(kind=kind, **_change(kind))
    assert report["status"] == "finished", report
    assert crash.open_entries() == []
    _check_after_recover(crash, type_name)
    crash.converge(kind=kind, **_change(kind))
    [obj] = crash.objects(type_name)
    assert crash.row()["pid"] == obj["pid"] and not crash.row().get("deposed")
    _no_double_delete(crash, deletes_before)


@pytest.mark.parametrize("identity", sorted(KINDS))
@pytest.mark.parametrize("point", ["D1", "D2", "D3", "D4"])
def test_en28_dbr(crash, point, identity):
    kind = KINDS[identity]
    type_name = TYPES[kind]
    crash.converge(kind=kind, dbr=1)
    deletes_before = _deletes(crash)
    crash.crash(point, kind=kind, dbr=1, **_change(kind))
    report = crash.recover(kind=kind, dbr=1, **_change(kind))
    assert report["status"] == "finished", report
    assert crash.open_entries() == []
    _check_after_recover(crash, type_name)
    crash.converge(kind=kind, dbr=1, **_change(kind))
    [obj] = crash.objects(type_name)
    assert crash.row()["pid"] == obj["pid"]
    _no_double_delete(crash, deletes_before)


def test_en28_two_candidates_is_ambiguous_and_changes_nothing(crash):
    crash.converge(kind="tagged")
    crash.crash("R2", kind="tagged", rename=1)  # the new object exists, the row does not know it
    new = [o for o in crash.objects("fake:Tagged") if o["pid"] != crash.row()["pid"]]
    assert len(new) == 1
    tags = new[0]["all_properties"]["Tags"]
    # a second object carrying the same markers, as if created by a lost retry
    crash.control.control("create", instance={"partition": "fake", "account": "000000000001",
                                              "region": "eu-west-3"},
                          type="fake:Tagged", properties={"Name": "crash-tagged-1b", "Tags": tags})
    before = crash.row()
    open_before = crash.open_entries()
    report = crash.recover(kind="tagged", rename=1)
    assert report["status"] == "blocked"
    [ambiguous] = report["ambiguous"]
    assert len(ambiguous["candidates"]) == 2
    assert crash.row() == before  # nothing changed
    assert crash.open_entries() == open_before
    planned = crash.plan(kind="tagged", rename=1)
    assert [b["address"] for b in planned["summary"]["blocked"]] == ["res"]


def _deletes(crash) -> list[str]:
    return [c.get("args_digest") for c in crash.calls() if c["op"] == "delete"]


def _no_double_delete(crash, before: list[str]) -> None:
    deletes = [c for c in crash.calls() if c["op"] == "delete"][len(before):]
    digests = [c.get("args_digest") for c in deletes]
    assert len(digests) == len(set(digests)), deletes  # each object deleted once
