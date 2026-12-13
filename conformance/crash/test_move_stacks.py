"""Moves between stacks under crash (14 § Move protocol, § Recover):
MV-02 (X1–X6 × a tagged and a markerless type), MV-03 (the cloud's markers
decide after X2) and MV-14 (digest-encoded markers, gcp profile). The engine
dies by SIGKILL at the crash point; recover runs from the destination stack."""

from __future__ import annotations

import pytest
from engine.conftest import INSTANCE
from moves.conftest import DST, SRC, Moves, assert_done, kinds, tagged, tags_of

KINDS = {"tagged": "fake:Tagged", "opaque": "fake:Opaque"}


@pytest.fixture
def moves(tmp_path, fake_cloud, control) -> Moves:  # fake_cloud, control: crash/conftest.py
    return Moves(tmp_path, fake_cloud, control)


def specs(kind: str, dest: str = "vpc"):
    if kind == "tagged":
        return {"resources": [tagged("x")]}, {"resources": [tagged(dest, object="mv-x", alias=[SRC, "x"])]}
    return ({"resources": [{"name": "x", "kind": "opaque", "payload": "p"}]},
            {"resources": [{"name": dest, "kind": "opaque", "payload": "p", "alias": [SRC, "x"]}]})


def live_rows(moves, pid: str) -> list[tuple[str, str]]:
    out = []
    for stack in (SRC, DST):
        for address, row in moves.state(stack).items():
            if row["data"].get("pid") == pid and row["data"]["status"] != "gone":
                out.append((stack, address))
    return out


def check_after_recover(moves, pid: str, kind: str, prefix: str = "buldoz:") -> tuple[str, str]:
    rows = live_rows(moves, pid)
    assert len(rows) == 1, rows  # exactly one non-gone row for the object across both stacks
    [(stack, address)] = rows
    assert moves.state(stack)[address]["data"]["status"] == "live"
    if kind == "tagged":
        tags = tags_of(moves.obj(pid))
        assert tags[prefix + "stack"] == stack
        assert tags[prefix + "address"] == address or tags[prefix + "address"].startswith("h-")
    assert moves.open_entries(SRC) == [] and moves.open_entries(DST) == []
    return stack, address


def converge(moves, source, dest, pid):
    assert_done(moves.run(DST, dest))
    assert moves.plan(DST, dest)["actions"] == []
    assert moves.plan(SRC, {})["actions"] == []
    assert live_rows(moves, pid) == [(DST, "vpc")]


# --------------------------------------------------------------------------- MV-02


@pytest.mark.parametrize("kind", sorted(KINDS))
@pytest.mark.parametrize("point", ["X1", "X2", "X3", "X4", "X5", "X6"])
def test_mv02_crash_at_each_move_step(moves, kind, point):
    if kind == "opaque" and point == "X3":
        pytest.skip("X3 (marker rewrite) is skipped for types without markers (14)")
    source, dest = specs(kind)
    assert_done(moves.run(SRC, source))
    moves.run(DST, {})
    pid = moves.row(SRC, "x")["pid"]
    start = moves.last_call()
    moves.crash(DST, dest, point)
    mark = moves.last_call()
    report = moves.recover(DST, dest)
    assert report["status"] == "finished", report
    recover_calls = moves.calls(mark)
    assert not [c for c in recover_calls if c["op"] in ("create", "update", "delete")]  # recover never applies
    expected = (SRC, "x") if point in ("X1",) else (DST, "vpc")
    if point == "X2":  # markers untouched by the crashed run: rolled back, unless the type has none
        expected = (SRC, "x") if kind == "tagged" else (DST, "vpc")
    assert check_after_recover(moves, pid, kind) == expected
    converge(moves, source, dest, pid)
    assert not [c for c in moves.calls(start) if c["op"] in ("create", "delete")]


# --------------------------------------------------------------------------- MV-03


@pytest.mark.parametrize("markers", ["after", "before", "half"])
def test_mv03_markers_decide_after_x2(moves, markers):
    source, dest = specs("tagged")
    assert_done(moves.run(SRC, source))
    moves.run(DST, {})
    pid = moves.row(SRC, "x")["pid"]
    moves.crash(DST, dest, "X2")
    [entry] = moves.open_entries(DST)
    after = entry["intent"]["markers_after"]
    obj = moves.obj(pid)
    tags = tags_of(obj)
    if markers == "after":
        tags.update(after)
    elif markers == "half":
        tags["buldoz:address"] = after["buldoz:address"]  # stack marker still the source's
    if markers != "before":
        moves.control.control("mutate", pid=pid, patch={"Tags": [{"Key": k, "Value": v} for k, v in
                                                                 sorted(tags.items())]})
    report = moves.recover(DST, dest)
    assert report["status"] == "finished"
    resolution = {e["op"]: e["resolution"] for e in report["entries"]}["move"]
    if markers == "after":
        assert resolution == "done" and live_rows(moves, pid) == [(DST, "vpc")]
        return
    assert resolution == "abandoned" and live_rows(moves, pid) == [(SRC, "x")]
    planned = moves.plan(SRC, source)
    if markers == "half":  # the half-written markers are drift for the source
        assert kinds(planned) == {"x": "revert"}
        assert_done(moves.run(SRC, source))
        assert tags_of(moves.obj(pid))["buldoz:address"] == "x"
    else:
        assert planned["actions"] == []
    converge(moves, source, dest, pid)


# --------------------------------------------------------------------------- MV-14


def test_mv14_digest_markers(moves):
    moves.control.control("profile", instance=INSTANCE, name="gcp")
    source, _ = specs("tagged")
    dest = {"resources": [tagged("Vpc", object="mv-x", alias=[SRC, "x"])]}
    assert_done(moves.run(SRC, source))
    moves.run(DST, {})
    pid = moves.row(SRC, "x")["pid"]
    moves.crash(DST, dest, "X3")
    [entry] = moves.open_entries(DST)
    encoded = entry["intent"]["markers_after"]["buldoz-address"]
    assert encoded.startswith("h-") and len(encoded) == 54  # stored encoded, compared encoded
    assert tags_of(moves.obj(pid))["buldoz-address"] == encoded
    assert moves.recover(DST, dest)["status"] == "finished"
    assert live_rows(moves, pid) == [(DST, "Vpc")]
    assert_done(moves.run(DST, dest))
    assert moves.plan(DST, dest)["actions"] == []
    # MV-01 under the gcp profile: a second move, back to the source stack, without a crash
    back = {"resources": [tagged("x", alias=[DST, "Vpc"])]}
    result = moves.run(SRC, back)
    assert kinds(result) == {"x": "move"}
    assert_done(result)
    assert tags_of(moves.obj(pid))["buldoz-address"] == "x" and tags_of(moves.obj(pid))["buldoz-stack"] == SRC
    assert moves.plan(SRC, back)["actions"] == []
