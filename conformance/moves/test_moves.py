"""MV-01, 04, 07–15, 17–21, 23 (step 15): moves between stacks of one store.
Crash points X1–X5 (MV-02/03/14) are in test_move_crash.py; MV-05/06 (locks,
fencing) in test_move_locks.py."""

from __future__ import annotations

import pytest

from moves.conftest import DST, SRC, assert_done, kinds, tagged, tags_of

SOURCE = {"resources": [tagged("x")]}
DEST = {"resources": [tagged("vpc", object="mv-x", alias=[SRC, "x"])]}


def setup_source(moves, spec=SOURCE):
    assert_done(moves.run(SRC, spec))
    moves.run(DST, {})  # the destination stack exists in the store (its keeper)
    return moves.row(SRC, "x")


# --------------------------------------------------------------------------- MV-01


def test_mv01_move_between_stacks(moves):
    source = setup_source(moves)
    mark = moves.last_call()
    planned = moves.plan(DST, DEST)
    assert kinds(planned) == {"vpc": "move"}
    assert planned["preconditions"]["foreign_rows"] == {SRC: {"x": moves.state(SRC)["x"]["content_version"]}}
    result = moves.run(DST, DEST)
    assert_done(result)
    # the marker rewrite only: an update (and the daemon's tag call behind it), or
    # just the tag call when the fake serves as a plain provider (step 17)
    rewrite = [c for c in moves.calls(mark) if c["op"] in ("create", "update", "delete", "tag")]
    assert rewrite and {(c["op"] in ("update", "tag"), c["type"]) for c in rewrite} == {(True, "fake:Tagged")}
    dest = moves.row(DST, "vpc")
    assert dest["status"] == "live" and dest["pid"] == source["pid"]
    assert f"{SRC}//x" in dest["aliases"]
    gone = moves.row(SRC, "x")
    assert gone["status"] == "gone" and gone["tombstone"]["reason"] == "moved"
    assert gone["tombstone"]["to"] == {"stack": DST, "address": "vpc"}
    tags = tags_of(moves.obj(source["pid"]))
    assert tags["buldoz:stack"] == DST and tags["buldoz:address"] == "vpc"
    assert moves.open_entries(DST) == [] and moves.open_entries(SRC) == []
    [entry] = [e for e in adapter_journal(moves, result["run_id"]) if e["op"] == "move"]
    assert entry["stack"] == DST and entry["status"] == "done"
    assert entry["intent"]["from"]["stack"] == SRC and entry["intent"]["markers_after"]["buldoz:stack"] == DST
    # converged on both sides: the source program no longer declares x
    assert moves.plan(DST, DEST)["actions"] == []
    assert moves.plan(SRC, {})["actions"] == []


def adapter_journal(moves, run_id):
    import adapter

    return adapter.journal(moves.store_path, run_id)


# --------------------------------------------------------------------------- MV-04


@pytest.mark.parametrize("side", [SRC, DST])
def test_mv04_moving_row_recovered_from_either_stack(moves, side):
    source = setup_source(moves)
    moves.crash(DST, DEST, "X3")
    assert moves.row(SRC, "x")["status"] == "moving"
    report = moves.recover(side, SOURCE if side == SRC else DEST)
    assert report["status"] == "finished"
    assert moves.row(DST, "vpc")["status"] == "live" and moves.row(DST, "vpc")["pid"] == source["pid"]
    assert moves.row(SRC, "x")["status"] == "gone"
    assert moves.open_entries(DST) == [] and moves.open_entries(SRC) == []
    assert moves.plan(DST, DEST)["actions"] == []


# --------------------------------------------------------------------------- MV-07


def test_mv07_source_still_declaring_fails(moves):
    setup_source(moves)
    assert_done(moves.run(DST, DEST))
    mark = moves.last_call()
    with pytest.raises(Exception, match="plan.moved_away") as info:
        moves.plan(SRC, SOURCE)
    assert f"moved to stack {DST}" in str(info.value) and "vpc" in str(info.value)
    with pytest.raises(Exception, match="plan.moved_away"):
        moves.run(SRC, SOURCE)
    assert moves.mutations(mark) == []  # never a create
    assert moves.plan(SRC, {})["actions"] == []  # removing the node clears it


# --------------------------------------------------------------------------- MV-08 / MV-09


def test_mv08_moved_out_source_applied_first(moves):
    source = setup_source(moves)
    waiting = {"moved_out": [["x", DST]]}
    first = moves.run(SRC, waiting)
    assert kinds(first) == {"x": "await_move"}
    assert_done(first)
    assert moves.row(SRC, "x")["status"] == "live"
    assert [o for o in moves.objects("fake:Tagged") if o["pid"] == source["pid"]]  # not deleted
    assert_done(moves.run(DST, DEST))
    after = moves.plan(SRC, waiting)
    assert after["actions"] == []
    assert any("move complete" in w["message"] for w in after["summary"]["warnings"])
    # moved_out naming another stack than the one it moved to: error
    with pytest.raises(Exception, match="plan.moved_elsewhere"):
        moves.plan(SRC, {"moved_out": [["x", "elsewhere"]]})
    # absent row: a warning
    planned = moves.plan(SRC, {"moved_out": [["never", DST]]})
    assert any("nothing to wait for" in w["message"] for w in planned["summary"]["warnings"])


def test_mv09_without_moved_out_source_plans_delete(moves):
    setup_source(moves, {"resources": [tagged("x"), tagged("p", protect=True)]})
    # the hazard moved_out removes: applied first, the source deletes x...
    assert kinds(moves.plan(SRC, {"resources": [tagged("p", protect=True)]})) == {"x": "delete"}
    # ...unless it is protected
    with pytest.raises(Exception, match="plan.protected"):
        moves.plan(SRC, {"resources": [tagged("x")]})


# --------------------------------------------------------------------------- MV-10


def refused(moves, spec, match, stack=DST):
    with pytest.raises(Exception, match="plan.move_refused") as info:
        moves.plan(stack, spec)
    assert match in str(info.value), str(info.value)


def test_mv10_refusals(moves):
    source = setup_source(moves, {"resources": [tagged("x"), {"name": "o", "kind": "opaque"}]})
    # source stack outside this store
    refused(moves, {"resources": [tagged("vpc", object="mv-x", alias=["ghost", "x"])]}, "not in this store")
    # another account (backend config hash)
    refused(moves, {"providers": {"other": {"region": "eu-west-3", "account": "000000000002"}},
                    "resources": [tagged("vpc", object="mv-x", alias=[SRC, "x"], provider="other")]},
            "another kind or configuration")
    # another type name
    refused(moves, {"resources": [{"name": "vpc", "kind": "opaque", "alias": [SRC, "x"]}]}, "not a fake:Opaque")
    # source rows not live, or with old objects to delete
    import adapter

    for patch, reason in (({"status": "creating"}, "creating"), ({"status": "partial"}, "partial"),
                          ({"status": "tainted"}, "tainted"),
                          ({"deposed": [{"pid": "fake/old", "status": "live"}]}, "old objects to delete")):
        adapter.patch_row(moves.store_path, SRC, "x", patch)
        refused(moves, DEST, reason)
        adapter.patch_row(moves.store_path, SRC, "x", {"status": "live", "deposed": []})
    # a row at the destination address and a live alias source
    assert_done(moves.run(DST, {"resources": [tagged("vpc", object="mv-other")]}))
    with pytest.raises(Exception, match="plan.move_conflict"):
        moves.plan(DST, {"resources": [tagged("vpc", object="mv-other", alias=[SRC, "x"])]})
    assert moves.row(SRC, "x")["pid"] == source["pid"]


# --------------------------------------------------------------------------- MV-11


def test_mv11_backend_id_differs_same_config(moves):
    source = setup_source(moves)
    spec = {"providers": {"main": {"region": "eu-west-3", "account": "000000000001"}},
            "resources": [tagged("vpc", object="mv-x", alias=[SRC, "x"], provider="main")]}
    result = moves.run(DST, spec)
    assert kinds(result) == {"vpc": "move"}
    assert_done(result)
    dest = moves.row(DST, "vpc")
    assert dest["backend"] == "fake.main" and dest["pid"] == source["pid"]
    assert moves.plan(DST, spec)["actions"] == []


# --------------------------------------------------------------------------- MV-12 / MV-19


FAMILY = {"resources": [{"name": "x", "kind": "parent"}, {"name": "rule", "kind": "rule", "parent": "x"}]}


def test_mv12_exclusive_parent_needs_its_children(moves):
    setup_source(moves, FAMILY)
    refused(moves, {"resources": [{"name": "x", "kind": "parent", "alias": [SRC, "x"]}]}, "rule")
    grouped = {"group": {"name": "net", "from": [SRC, ""], "resources": FAMILY["resources"]}}
    result = moves.run(DST, grouped)
    assert kinds(result) == {"net/x": "move", "net/rule": "move"}
    assert_done(result)
    assert {a: r["data"]["status"] for a, r in moves.state(SRC).items() if a != "keeper"} == {"x": "gone",
                                                                                               "rule": "gone"}
    assert moves.plan(DST, grouped)["actions"] == []


def test_mv19_rule_moves_only_with_its_parent(moves):
    setup_source(moves, FAMILY)
    parent_id = moves.row(SRC, "x")["observed"]["Id"]
    refused(moves, {"resources": [{"name": "rule", "kind": "rule", "parent_id": parent_id, "alias": [SRC, "rule"]}]},
            "child of legacy/x")
    both = {"resources": [{"name": "x", "kind": "parent", "alias": [SRC, "x"]},
                          {"name": "rule", "kind": "rule", "parent": "x", "alias": [SRC, "rule"]}]}
    result = moves.run(DST, both)
    assert kinds(result) == {"x": "move", "rule": "move"}
    assert_done(result)
    assert moves.plan(DST, both)["actions"] == []


# --------------------------------------------------------------------------- MV-13


def test_mv13_source_changed_between_plan_and_apply_is_stale(moves, tmp_path):
    import adapter

    setup_source(moves)
    plans = tmp_path / "plans"
    job = {**moves.job(DST, DEST), "plan_dir": str(plans)}
    job["settings"] = {}
    code, out, err = adapter.engine_command("plan", job, str(tmp_path / "plan-job.json"))
    assert code == 0, err[-3000:]
    assert out["summary"]["counts"] == {"move": 1}
    assert_done(moves.run(SRC, {"resources": [tagged("x", size=2)]}))  # the source row changes
    mark = moves.last_call()
    code, out, err = adapter.engine_command("apply", {"store": f"sqlite:{moves.store_path}",
                                                      "providers": moves.providers, "secrets": {}},
                                            str(tmp_path / "apply-job.json"), "--plan", out["plan_path"])
    assert (code, out["status"]) == (4, "stale"), (out, err[-3000:])
    assert [(c["kind"], c.get("stack"), c["address"]) for c in out["execution"]["changed"]] == [
        ("foreign_row", SRC, "x")]
    assert moves.mutations(mark) == []
    assert moves.row(SRC, "x")["status"] == "live"


# --------------------------------------------------------------------------- MV-15


def test_mv15_move_then_update(moves):
    source = setup_source(moves)
    spec = {"resources": [tagged("vpc", object="mv-x", size=3, alias=[SRC, "x"])]}
    planned = moves.plan(DST, spec)
    by_kind = {a["kind"]: a for a in planned["actions"]}
    assert set(by_kind) == {"move", "update"}
    assert by_kind["move"]["id"] in by_kind["update"]["after_actions"]
    assert [d["path"] for d in by_kind["update"]["diff"]] == [["Size"]]
    assert_done(moves.run(DST, spec))
    assert moves.obj(source["pid"])["properties"]["Size"] == 3
    assert moves.plan(DST, spec)["actions"] == []


# --------------------------------------------------------------------------- MV-16


def test_mv16_source_reads_moved_resource_remotely():
    pytest.skip("remote().resource() reads and readers are step 14b (16); covered there")


# --------------------------------------------------------------------------- MV-17


def test_mv17_moved_tombstone_retention_follows_the_chain(moves):
    from buldoz_store.sqlite import SQLiteStore

    setup_source(moves)
    store = SQLiteStore.open(moves.store_path)
    try:
        meta, version = store.meta()
        store.put_meta({**meta, "settings": {**meta.get("settings", {}), "tombstone_retention_days": 0}}, version)
    finally:
        store.close()
    third = "edge"
    moves.run(third, {})
    assert_done(moves.run(DST, DEST))  # legacy/x -> net/vpc
    hop = {"resources": [tagged("far", object="mv-x", alias=[DST, "vpc"])]}
    assert_done(moves.run(third, hop))  # net/vpc -> edge/far
    # an apply in each source stack purges past-retention tombstones, but not a chain ending in a live row
    bump = {"resources": [tagged("other", object="mv-other")]}
    assert_done(moves.run(SRC, bump))
    assert moves.row(SRC, "x")["status"] == "gone"
    assert_done(moves.run(DST, bump | {"resources": [tagged("other2", object="mv-other2")]}))
    assert moves.row(DST, "vpc")["status"] == "gone"
    # the end of the chain is deleted: the guards go at the next apply of each stack
    assert_done(moves.run(third, {}))
    assert_done(moves.run(SRC, {"resources": [tagged("other", object="mv-other", size=2)]}))
    assert moves.row(SRC, "x") is None
    assert_done(moves.run(DST, {"resources": [tagged("other2", object="mv-other2", size=2)]}))
    assert moves.row(DST, "vpc") is None


# --------------------------------------------------------------------------- MV-18


def test_mv18_previous_stacks_rename(moves):
    spec = {"resources": [tagged("x"), {"name": "o", "kind": "opaque"}]}
    assert_done(moves.run(SRC, spec))
    pids = {a: r["data"]["pid"] for a, r in moves.state(SRC).items()}
    mark = moves.last_call()
    renamed = "renamed"
    result = moves.run(renamed, spec, settings={"previous_stacks": [SRC]}, keeper=SRC)
    assert set(kinds(result).values()) == {"move"} and set(kinds(result)) == {"keeper", "x", "o"}
    assert_done(result)
    assert not [c for c in moves.calls(mark) if c["op"] in ("create", "delete")]
    rows = moves.state(renamed)
    assert {a: r["data"]["pid"] for a, r in rows.items()} == pids
    assert {r["data"]["status"] for r in moves.state(SRC).values()} == {"gone"}
    assert moves.plan(renamed, spec, settings={"previous_stacks": [SRC]}, keeper=SRC)["actions"] == []


# --------------------------------------------------------------------------- MV-20


def test_mv20_find_by_pid_and_verify_between_x4_and_x5(moves):
    from buldoz_store.sqlite import SQLiteStore

    source = setup_source(moves)
    moves.crash(DST, DEST, "X4")
    store = SQLiteStore.open(moves.store_path)
    try:
        found = store.find_by_pid(source["pid"])
        assert {(r.stack, r.address) for r in found} == {(SRC, "x"), (DST, "vpc")}
        assert store.verify() == []
    finally:
        store.close()
    assert moves.recover(DST, DEST)["status"] == "finished"
    assert moves.row(SRC, "x")["status"] == "gone"


# --------------------------------------------------------------------------- MV-21


def test_mv21_rebuild_recreates_moved_tombstone_then_guard(moves):
    from engine.conftest import CONFIG, SECRETS

    import adapter

    setup_source(moves)
    assert_done(moves.run(DST, DEST))
    # the source stack's rows are lost, then rebuilt from the cloud and the other stacks
    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(moves.store_path)
    try:
        lease = store.acquire(SRC, "", "exclusive", {"run_id": "t", "host": "h", "pid": 1}, 30.0)
        for row in store.list_resources(SRC, include_gone=True):
            store.delete_resource(SRC, row.address, row.row_version, lease.fence)
        store.release(lease)
    finally:
        store.close()
    from moves.conftest import REGISTRY

    report = adapter.rebuild(moves.program, stack=SRC, store_path=moves.store_path, providers=moves.providers,
                             registries={"fake": str(REGISTRY)},
                             config={**CONFIG, "keeper": SRC, "spec": '{"resources": [{"name": "x"}]}'},
                             secrets=SECRETS, answers={"secrets": list(SECRETS)})
    assert report["status"] == "rebuilt", report
    assert moves.row(SRC, "x")["tombstone"]["reason"] == "moved"
    with pytest.raises(Exception, match="plan.moved_away"):
        moves.plan(SRC, SOURCE)


# --------------------------------------------------------------------------- MV-23


def test_mv23_source_left_with_moved_out_only(moves):
    """The source program keeps only ``moved_out`` (and drops y): it declares
    no backend instance, its plan reaches the rows through the instance they
    recorded (``backend_config``), like ``bdz destroy --from-state``."""
    import adapter

    source = setup_source(moves, {"keeper": False, "resources": [tagged("x"), tagged("y")]})
    y_pid = moves.row(SRC, "y")["pid"]
    assert moves.row(SRC, "x")["backend_config"]["kind"] == "fake"
    waiting = {"keeper": False, "moved_out": [["x", DST]]}
    assert kinds(moves.plan(SRC, waiting)) == {"x": "await_move", "y": "delete"}
    first = moves.run(SRC, waiting)
    assert_done(first)
    assert moves.row(SRC, "x")["status"] == "live" and moves.row(SRC, "y")["status"] == "gone"
    assert [o for o in moves.objects("fake:Tagged") if o["pid"] == source["pid"]]  # x not deleted
    assert not [o for o in moves.objects("fake:Tagged") if o["pid"] == y_pid]
    assert_done(moves.run(DST, DEST))
    after = moves.plan(SRC, waiting)
    assert after["actions"] == []
    assert any("move complete" in w["message"] for w in after["summary"]["warnings"])

    # a row written by an engine that did not record its backend instance: refused, naming it
    assert_done(moves.run(SRC, {"keeper": False, "resources": [tagged("z")]}))
    adapter.patch_row(moves.store_path, SRC, "z", {"backend_config": None})
    with pytest.raises(Exception, match="did not record") as info:
        moves.plan(SRC, waiting)
    assert "z" in str(info.value)
