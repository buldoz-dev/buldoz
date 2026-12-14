"""EN-36…38: a change that only touches the lifecycle fields the state row
keeps for deletion (protect, retain_on_delete, depends_on edges) plans a
state-only `record` and the row follows, so a later removal from the
program honours it (docs/plan/fix-lifecycle-only.md)."""

from __future__ import annotations

import pytest

from engine.test_engine import assert_done, by_name, calls_since, kinds, last_seq

P = "lifecycle_only.py"


def lifecycle_record(result, address):
    [action] = [a for a in result["actions"] if a["address"] == address]
    assert action["kind"] == "record" and action["envelope"] == "record"
    assert action["reason"] == "lifecycle change"
    assert {e["class"] for e in action["diff"]} == {"lifecycle"}
    return action


def test_en36_protect_added_alone_then_removed_is_refused(engine, control):
    assert_done(engine.run(P))
    mark = last_seq(control)
    result = engine.run(P, protect="1")
    assert kinds(result) == {"guarded": "record"}
    action = lifecycle_record(result, "guarded")
    assert {"path": ["lifecycle", "protect"], "class": "lifecycle", "before": False, "after": True} in action["diff"]
    assert_done(result)
    assert calls_since(control, mark) == []  # state only
    assert engine.state()["guarded"]["data"]["lifecycle"]["protect"] is True
    assert engine.plan(P, protect="1")["actions"] == []
    with pytest.raises(Exception, match="plan.protected"):
        engine.plan(P, protect="1", gone="guarded")
    # removing protect is a lifecycle change too, then the delete goes through
    assert_done(engine.run(P))
    assert not engine.state()["guarded"]["data"]["lifecycle"].get("protect")
    result = engine.run(P, gone="guarded")
    assert kinds(result) == {"guarded": "delete"}
    assert_done(result)


def test_en37_retain_on_delete_added_alone_then_removed_releases(engine, control):
    assert_done(engine.run(P))
    result = engine.run(P, retain="1")
    assert kinds(result) == {"kept": "record"}
    lifecycle_record(result, "kept")
    assert_done(result)
    mark = last_seq(control)
    result = engine.run(P, retain="1", gone="kept")
    assert kinds(result) == {"kept": "release"}
    assert_done(result)
    assert [c for c in calls_since(control, mark) if c["op"] == "delete"] == []
    assert by_name(control, "kept-1")  # still in the cloud


def test_en38_depends_on_added_alone_orders_the_deletes(engine, control):
    assert_done(engine.run(P))
    result = engine.run(P, dep="1")
    assert kinds(result) == {"app": "record"}
    action = lifecycle_record(result, "app")
    assert {"path": ["deps"], "class": "lifecycle", "before": [], "after": ["db"]} in action["diff"]
    assert_done(result)
    assert engine.state()["app"]["data"]["deps"] == ["db"]
    plan = engine.plan(P, dep="1", gone="app,db")
    ids = {a["address"]: a["id"] for a in plan["actions"]}
    [db_delete] = [a for a in plan["actions"] if a["address"] == "db"]
    assert ids["app"] in db_delete["after_actions"]  # app deleted first


def test_lifecycle_only_change_is_not_a_strict_finding(engine):
    assert_done(engine.run(P))
    result = engine.plan(P, protect="1", strict=True)  # no plan.strict_findings error
    assert kinds(result) == {"guarded": "record"}
    assert result["summary"]["strict_findings"] == []
