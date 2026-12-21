"""EN-10, EN-12, EN-13 (step 8c): exclusive collections, foreign store ids,
adopt and takeover; marker drift is reverted (DR-04 groundwork)."""

from __future__ import annotations

import pytest

from buldoz_core import ValidationFailed
from engine.conftest import INSTANCE, STACK
from engine.test_engine import assert_done, by_name, kinds, tags_of

ADOPT = "adopt.py"
MARKERS = ("buldoz:managed-by", "buldoz:stack", "buldoz:address")


def codes(exc: pytest.ExceptionInfo) -> set[str]:
    return {d.code for d in exc.value.diagnostics}


def named(control, name: str, tags: dict[str, str] | None = None):
    """An object created out of band, with the given tags."""
    return control.control("create", instance=INSTANCE, type="fake:Named", properties={
        "Name": name, "Target": "t", "Tags": [{"Key": k, "Value": v} for k, v in (tags or {}).items()]})


def markers(tags: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in tags.items() if k in MARKERS}


# --------------------------------------------------------------------------- EN-10


def test_en10_exclusive_collection_extra_child_is_drift(engine, control):
    assert_done(engine.run("lifecycle.py"))
    parent_id = by_name(control, "parent-1")["identifier"]["Id"]
    control.control("create", instance=INSTANCE, type="fake:Rule",
                    properties={"ParentId": parent_id, "Port": 80, "Cidr": "0.0.0.0/0"})
    plan = engine.plan("lifecycle.py")
    [action] = plan["actions"]
    assert action["kind"] == "delete" and action["type"] == "fake:Rule"
    assert action["address"].startswith("parent/rules:") and action["reason"].startswith("drift")
    strict = engine.run("lifecycle.py", plan_only=True, strict=True)  # step 11: a result, not an error
    assert strict["status"] == "strict"
    assert [f["kind"] for f in strict["summary"]["strict_findings"]] == ["drift"]
    result = engine.run("lifecycle.py")
    assert_done(result)
    rules = control.control("objects", type="fake:Rule")
    assert [(r["properties"]["Port"], r["properties"]["Cidr"]) for r in rules] == [(22, "10.1.0.0/16")]
    assert action["address"] not in engine.state()  # a drift child never gets a row
    [entry] = [e for e in engine.journal(result["run_id"]) if e["address"] == action["address"]]
    assert entry["op"] == "delete" and entry["status"] == "done" and entry["intent"]["drift_child"]
    assert engine.plan("lifecycle.py")["actions"] == []


# --------------------------------------------------------------------------- EN-12


def test_en12_same_stack_other_store_is_foreign(engine, control, tmp_path):
    assert_done(engine.run(ADOPT, case="shared"))
    other = engine.other(tmp_path / "other.db")
    result = other.run(ADOPT, case="shared")
    outcome = next(o for o in result["outcomes"].values() if o["address"] == "shared")
    assert outcome["status"] == "failed" and outcome["error"]["class"] == "AlreadyExists"
    assert "adopt" in outcome["error"]["message"]
    [obj] = [o for o in control.control("objects", type="fake:Named") if o["properties"]["Name"] == "shared-1"]
    assert markers(tags_of(obj))["buldoz:managed-by"] == engine.info()["store_id"]  # untouched
    assert "shared" not in {a for a, r in other.state().items() if r["data"]["status"] == "live"}


# --------------------------------------------------------------------------- EN-13


def test_en13_adopt_if_missing_fail_and_create(engine, control):
    with pytest.raises(ValidationFailed) as exc:
        engine.plan(ADOPT, case="adopt")
    assert codes(exc) == {"plan.adopt_missing"}
    result = engine.run(ADOPT, case="adopt", if_missing="create")
    assert kinds(result)["legacy"] == "create"
    assert_done(result)
    assert markers(tags_of(by_name(control, "legacy-1")))["buldoz:address"] == "legacy"


def test_en13_adopt_unowned_object(engine, control):
    named(control, "legacy-1", {"team": "data"})
    result = engine.run(ADOPT, case="adopt")
    assert kinds(result)["legacy"] == "adopt"
    assert_done(result)
    tags = tags_of(by_name(control, "legacy-1"))
    assert markers(tags) == {"buldoz:managed-by": engine.info()["store_id"], "buldoz:stack": STACK,
                             "buldoz:address": "legacy"}
    row = engine.state()["legacy"]["data"]
    assert row["status"] == "live" and row["pid"] == by_name(control, "legacy-1")["pid"]
    [entry] = [e for e in engine.journal(result["run_id"]) if e["address"] == "legacy"]
    assert entry["op"] == "adopt" and entry["status"] == "done" and "takeover" not in entry["intent"]
    assert engine.plan(ADOPT, case="adopt")["actions"] == []  # adopt stays in the IR, harmlessly


def test_en13_adopt_from_another_stack_of_this_store(engine, control):
    assert_done(engine.run(ADOPT))
    store_id = engine.info()["store_id"]
    named(control, "legacy-1", {"buldoz:managed-by": store_id, "buldoz:stack": "billing",
                                "buldoz:address": "old"})
    with pytest.raises(ValidationFailed) as exc:
        engine.plan(ADOPT, case="adopt")
    assert codes(exc) == {"plan.adopt_foreign"}
    with pytest.raises(ValidationFailed) as exc:
        engine.plan(ADOPT, case="adopt", takeover="yes")
    assert codes(exc) == {"plan.takeover_move"}  # a move between stacks: step 15


def test_en13_takeover_from_another_store_is_journaled(engine, control):
    previous = {"buldoz:managed-by": "01OTHERSTORE0000000000000", "buldoz:stack": STACK,
                "buldoz:address": "legacy"}
    named(control, "legacy-1", previous)
    with pytest.raises(ValidationFailed) as exc:
        engine.plan(ADOPT, case="adopt")
    assert codes(exc) == {"plan.adopt_foreign"}
    result = engine.run(ADOPT, case="adopt", takeover="yes")
    assert kinds(result)["legacy"] == "adopt"
    assert_done(result)
    assert markers(tags_of(by_name(control, "legacy-1")))["buldoz:managed-by"] == engine.info()["store_id"]
    [entry] = [e for e in engine.journal(result["run_id"]) if e["address"] == "legacy"]
    assert entry["op"] == "adopt" and entry["intent"]["takeover"]["previous_owner"] == previous
    assert engine.plan(ADOPT, case="adopt", takeover="yes")["actions"] == []


# --------------------------------------------------------------------------- marker drift (DR-04 groundwork)


def test_marker_drift_is_reverted(engine, control):
    assert_done(engine.run("lifecycle.py"))
    tags1 = by_name(control, "tags-1")
    edited = [t if t["Key"] != "buldoz:stack" else {**t, "Value": "elsewhere"} for t in tags1["properties"]["Tags"]]
    control.control("mutate", pid=tags1["pid"], patch={"Tags": edited})
    # kept's object now claims to be `tags`: it must not be taken for tags's object
    kept = by_name(control, "kept-1")
    swapped = [t if t["Key"] != "buldoz:address" else {**t, "Value": "tags"} for t in kept["properties"]["Tags"]]
    control.control("mutate", pid=kept["pid"], patch={"Tags": swapped})
    plan = engine.plan("lifecycle.py")
    assert kinds(plan) == {"tags": "revert", "kept": "revert"}
    assert engine.run("lifecycle.py", plan_only=True, strict=True)["status"] == "strict"
    assert_done(engine.run("lifecycle.py"))
    assert tags_of(by_name(control, "tags-1"))["buldoz:stack"] == STACK
    assert tags_of(by_name(control, "kept-1"))["buldoz:address"] == "kept"
    assert engine.plan("lifecycle.py")["actions"] == []


# --------------------------------------------------------------------------- #40: adopt diff, adopted values


def legacy_tagged(control, size: int = 2, tags: dict[str, str] | None = None):
    """A fake:Tagged (provider-assigned Id) created out of band."""
    return control.control("create", instance=INSTANCE, type="fake:Tagged", properties={
        "Name": "legacy-t", "Size": size, "Tags": [{"Key": k, "Value": v} for k, v in (tags or {}).items()]})


def adopt_action(plan):
    [action] = [a for a in plan["actions"] if a["address"] == "legacy_t"]
    assert action["kind"] == "adopt"
    return action


def test_adopt_of_a_matching_object_shows_no_diff(engine, control):
    obj = legacy_tagged(control, tags={"team": "data"})  # a tag the program leaves out: not ours
    plan = engine.plan(ADOPT, case="tagged", legacy_id=obj["identifier"]["Id"])
    assert adopt_action(plan)["diff"] == []  # the ownership markers apart
    assert not plan["summary"]["strict_findings"]
    strict = engine.run(ADOPT, plan_only=True, strict=True, case="tagged", legacy_id=obj["identifier"]["Id"])
    assert strict["status"] != "strict"  # markers only: a strict adopt passes


def test_adopt_of_a_differing_object_shows_the_diff_and_fails_strict(engine, control):
    obj = legacy_tagged(control, size=5)
    legacy_id = obj["identifier"]["Id"]
    plan = engine.plan(ADOPT, case="tagged", legacy_id=legacy_id)
    assert adopt_action(plan)["diff"] == [{"path": ["Size"], "class": "config", "before": 5, "after": 2}]
    assert not plan["summary"]["strict_findings"]  # a finding under --strict only (never in a plan file)
    strict = engine.run(ADOPT, plan_only=True, strict=True, case="tagged", legacy_id=legacy_id)
    assert strict["status"] == "strict"
    [finding] = strict["summary"]["strict_findings"]
    assert finding["kind"] == "adopt_differs" and finding["address"] == "legacy_t" and "Size" in finding["message"]
    assert_done(engine.run(ADOPT, case="tagged", legacy_id=legacy_id))  # without --strict: adopted, then updated
    assert by_name(control, "legacy-t")["properties"]["Size"] == 2
    assert engine.plan(ADOPT, case="tagged", legacy_id=legacy_id)["actions"] == []


def test_adopted_object_values_are_known_at_plan(engine, control):
    obj = legacy_tagged(control)
    plan = engine.plan(ADOPT, case="tagged", legacy_id=obj["identifier"]["Id"])
    [consumer] = [a for a in plan["actions"] if a["address"] == "consumer"]
    assert consumer["after"]["Target"] == obj["properties"]["Arn"]  # read-only: as the adopt read it
    # provider-computed: the adopt's update (its markers) rewrites it
    [follower] = [a for a in plan["actions"] if a["address"] == "follower"]
    [label] = follower["after"]["Labels"]
    assert label["$t"] == "unknown" and label["from"] == {"address": "legacy_t", "path": ["Endpoint"]}
    result = engine.run(ADOPT, case="tagged", legacy_id=obj["identifier"]["Id"])
    assert_done(result)
    assert by_name(control, "consumer-1")["properties"]["Target"] == obj["properties"]["Arn"]
