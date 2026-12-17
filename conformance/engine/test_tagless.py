"""EN-47 (07 § D, proposal): a lost create answer on a tagless type owned by
its natural key (``fake:Rule``). Found on the AWS provider (review of 12-17):
``AWS::Lambda::Permission`` (a statement of a function's policy) has no tags;
an AddPermission whose answer is lost is retried, the retry gets
AlreadyExists, and the executor, finding no ownership markers, called its own
statement foreign."""

from __future__ import annotations

from engine.conftest import INSTANCE

PROGRAM = "errors.py"


def by_address(result) -> dict[str, dict]:
    return {o["address"]: o for o in result["outcomes"].values()}


def rules(control) -> list[dict]:
    return control.control("objects", type="fake:Rule")


def test_en47_lost_create_answer_on_a_tagless_type_is_ours(engine, control):
    """The retry of the same journal entry finds the object (identify by
    natural key) equal to what was sent: it is the lost attempt's."""
    control.control("lose_response", op="create", type="fake:Rule", times=1)
    result = engine.run(PROGRAM)
    rule = by_address(result)["rule"]
    assert rule["status"] == "done", rule
    assert result["stats"]["identified_existing"] == 1
    [obj] = rules(control)
    assert engine.state()["rule"]["data"]["pid"] == obj["pid"]
    assert engine.plan(PROGRAM)["actions"] == []


def test_en47_a_tagless_object_there_before_the_create_stays_foreign(engine, control):
    """Counter-case: the same object made before the first attempt (no answer
    was lost) is still foreign: AlreadyExists with the adopt hint."""
    assert by_address(engine.run(PROGRAM, case="parent"))["parent"]["status"] == "done"
    parent_id = engine.state()["parent"]["data"]["identifier"]["Id"]
    control.control("create", instance=INSTANCE, type="fake:Rule",
                    properties={"ParentId": parent_id, "Port": 80, "Cidr": "10.2.0.0/16"})
    rule = by_address(engine.run(PROGRAM, case="rule-only"))["rule"]
    assert rule["status"] == "failed" and rule["error"]["class"] == "AlreadyExists", rule
    assert "adopt" in rule["error"]["message"]
    assert len(rules(control)) == 1
