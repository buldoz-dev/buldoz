"""Findings of the engine review of 12-18 that are not about a create's
outcome (test_create_outcome.py): owned tags, composites left partial,
deletes that fail, objects recreated over their row."""

from __future__ import annotations

import pytest

import adapter
from engine.conftest import CONFIG

PROGRAM = "review.py"


def by_address(result) -> dict[str, dict]:
    return {o["address"]: o for o in result["outcomes"].values()}


def assert_done(result):
    failed = {o["id"]: (o["address"], o["status"], o.get("error")) for o in result["outcomes"].values()
              if o["status"] != "done"}
    assert not failed, failed
    assert result["status"] == "finished"


def tags_of(obj) -> dict[str, str]:
    raw = obj["properties"].get("Tags") or []
    return {t["Key"]: t["Value"] for t in raw} if isinstance(raw, list) else dict(raw)


def test_an_owned_tag_removed_from_the_program_is_removed_from_the_object(engine, control):
    """Finding 5: a tag Buldoz wrote and the program no longer declares was
    recorded as "stop managing" (no call), then left on the object for good
    as if owned by others. It is an update that removes it; a tag added out
    of band stays."""
    assert_done(engine.run(PROGRAM, tags="team=core,cost=42"))
    [obj] = control.control("objects", type="fake:Tagged")
    control.control("mutate", pid=obj["pid"], patch={"Tags": obj["properties"]["Tags"] + [
        {"Key": "foreign", "Value": "x"}]})
    plan = engine.plan(PROGRAM, tags="team=core")
    [action] = plan["actions"]
    assert action["kind"] == "update", action
    assert [(d["path"], d["class"]) for d in action["diff"]] == [(["Tags", "cost"], "reset")]
    assert_done(engine.run(PROGRAM, tags="team=core"))
    [obj] = control.control("objects", type="fake:Tagged")
    tags = tags_of(obj)
    assert "cost" not in tags and tags["team"] == "core" and tags["foreign"] == "x"
    assert "cost" not in engine.state()["tagged"]["data"]["owned_tags"]
    assert engine.plan(PROGRAM, tags="team=core")["actions"] == []


def test_a_partial_composite_with_a_path_converged_outside_resumes_its_steps(engine, control):
    """Finding 6: a composite left `partial` (its `versioning` step failed)
    whose observed state matches the program on that step, and with another
    change made out of band too (converged outside), was planned as a
    `record`: the row became `live` with the step still `failed`, never run
    again. The step is resumed; the record rides along."""
    control.control("fail", op="update", type="fake:Composite", step="versioning", error="Invalid", times=1)
    result = engine.run(PROGRAM, case="composite")
    assert result["status"] == "failed"
    row = engine.state()["comp"]["data"]
    assert row["status"] == "partial" and row["substeps"]["versioning"]["status"] == "failed"
    [obj] = control.control("objects", type="fake:Composite")
    tags = [t for t in obj["properties"]["Tags"] if t["Key"] != "team"] + [{"Key": "team", "Value": "ops"}]
    control.control("mutate", pid=obj["pid"], patch={"Tags": tags, "Versioning": "Enabled"})
    plan = engine.plan(PROGRAM, case="composite", team="ops")
    assert [(a["kind"], a.get("steps")) for a in plan["actions"]] == [("resume", ["versioning"])]
    seq = control.control("calls")[-1]["seq"]
    assert_done(engine.run(PROGRAM, case="composite", team="ops"))
    assert [c["step"] for c in control.control("calls", since=seq) if c["op"] == "update"] == ["versioning"]
    row = engine.state()["comp"]["data"]
    assert row["status"] == "live" and row["substeps"]["versioning"]["status"] == "done"
    assert {"Key": "team", "Value": "ops"} in row["applied_inputs"]["Tags"]
    assert engine.plan(PROGRAM, case="composite", team="ops", strict=True)["actions"] == []


def test_a_failed_delete_keeps_the_rows_status(engine, control):
    """Finding 7: a delete that fails put the row back to `live`, losing
    `tainted`: re-adding the resource then kept the object instead of
    replacing it."""
    assert_done(engine.run(PROGRAM))
    adapter.patch_row(engine.store_path, engine.stack, "tagged", {"status": "tainted"})
    control.control("fail", op="delete", type="fake:Tagged", error="Invalid", times=1)
    result = engine.run(PROGRAM, case="none")
    assert by_address(result)["tagged"]["status"] == "failed"
    assert engine.state()["tagged"]["data"]["status"] == "tainted"
    plan = engine.plan(PROGRAM)
    assert {a["kind"] for a in plan["actions"]} == {"replace.create", "replace.delete"}


def test_a_resource_deleted_outside_is_recreated_over_its_row_keeping_deposed_objects(engine, control):
    """Finding 8: the recreate of an object deleted outside rewrote its row
    from scratch, dropping `deposed` (a CBD replace's old object whose delete
    failed): the deposed delete found nothing to do and the old object was
    orphaned."""
    program = "outcome.py"
    assert_done(engine.run(program, case="cbd"))
    [old] = control.control("objects", type="fake:TaggedLate")
    control.control("fail", op="delete", type="fake:TaggedLate", error="Invalid", times=1)
    assert engine.run(program, case="cbd", trig="b")["status"] == "failed"  # replace.delete failed
    row = engine.state()["late"]["data"]
    assert [d["pid"] for d in row["deposed"]] == [old["pid"]]
    control.control("delete", pid=row["pid"])  # the new object, deleted outside
    plan = engine.plan(program, case="cbd", trig="b")
    assert sorted((a["kind"], a["reason"]) for a in plan["actions"]) == [
        ("create", "deleted outside"), ("delete", "deposed")]
    assert_done(engine.run(program, case="cbd", trig="b"))
    [now] = control.control("objects", type="fake:TaggedLate")
    assert now["pid"] not in (old["pid"], row["pid"])
    row = engine.state()["late"]["data"]
    assert (row["pid"], row.get("deposed") or []) == (now["pid"], [])


def test_a_store_consistency_error_stops_the_actions_already_running(engine, control, monkeypatch):
    """Finding 13: a store consistency error aborts the run, but only the
    scheduler looked: an action already running kept polling (and would
    have run its composite steps). Every cloud call now checks the abort."""
    from buldoz_engine.execute import Executor
    from buldoz_store.api import Conflict

    put = Executor._put

    def conflicting(self, address, data, **kw):
        if address == "tagged" and data.get("status") == "live":
            raise Conflict("injected: the row changed despite the lease")
        return put(self, address, data, **kw)

    monkeypatch.setattr(Executor, "_put", conflicting)
    control.control("lro", type="fake:Slow", polls=200)
    result = engine.run(PROGRAM, case="abort")
    assert result["status"] == "failed"
    slow = by_address(result)["slow"]
    assert slow["status"] == "failed" and slow["error"]["code"] == "RunAborted", slow
    assert slow["calls"] < 50
    # the open creates stay for recover (`keeper` too when it was already running)
    open_entries = {(e["address"], e["op"]) for e in engine.info()["open_journal"]}
    assert {("slow", "create"), ("tagged", "create")} <= open_entries <= {
        ("slow", "create"), ("tagged", "create"), ("keeper", "create")}


def _spy_clients(monkeypatch) -> tuple[list, list]:
    from buldoz_engine.backend import BackendClient

    started, closed = [], []
    start, close = BackendClient.start, BackendClient.close

    def spy_start(self):
        started.append(self)
        return start(self)

    def spy_close(self):
        closed.append(self)
        return close(self)

    monkeypatch.setattr(BackendClient, "start", spy_start)
    monkeypatch.setattr(BackendClient, "close", spy_close)
    return started, closed


def test_providers_are_stopped_when_the_store_keys_fail_to_load(engine, monkeypatch):
    """Finding 14: the providers start while synth runs; an error loading the
    store keys (a KMS unreachable) left their processes running."""
    import buldoz_engine.run

    started, closed = _spy_clients(monkeypatch)

    def failing(*args, **kwargs):
        raise RuntimeError("injected: the KEK cannot be unwrapped")

    monkeypatch.setattr(buldoz_engine.run, "run_keys", failing)
    with pytest.raises(RuntimeError, match="KEK"):
        engine.run(PROGRAM)
    assert started and all(c in closed for c in started)


def test_refresh_never_writes_an_old_objects_observation_into_a_replaced_row(engine, control, monkeypatch):
    """Finding 17: `bdz refresh` reads the rows before its lease; a replace
    committed in between gives the row a new pid while the old object (its
    delete failed: deposed) still carries the address's markers. Its
    observation must not be written into the row of the new object."""
    import buldoz_engine.run as run_mod

    assert_done(engine.run("outcome.py", case="cbd"))
    [old] = control.control("objects", type="fake:TaggedLate")
    real = run_mod._refresh

    def replaced_meanwhile(**kwargs):
        control.control("fail", op="delete", type="fake:TaggedLate", error="Invalid", times=1)
        engine.run("outcome.py", case="cbd", trig="b")  # between the row read and the lease
        return real(**kwargs)

    monkeypatch.setattr(run_mod, "_refresh", replaced_meanwhile)
    result = adapter.run(str(engine.program_dir / "outcome.py"), stack=engine.stack, store_path=engine.store_path,
                         providers=engine.providers, registries={"fake": str(engine.registry)},
                         config={**CONFIG, "case": "cbd"},
                         refresh_only=True)
    assert result["status"] in ("finished", "refreshed"), result["message"]
    row = engine.state()["late"]["data"]
    assert row["pid"] != old["pid"] and old["pid"] in [d["pid"] for d in row.get("deposed") or []]
    [new] = [o for o in control.control("objects", type="fake:TaggedLate") if o["pid"] == row["pid"]]
    assert row["observed"]["Id"] == new["properties"]["Id"] != old["properties"]["Id"]
