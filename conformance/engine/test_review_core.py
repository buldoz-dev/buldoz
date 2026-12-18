"""Findings of the engine review of 12-18 that are not about a create's
outcome (test_create_outcome.py): owned tags, composites left partial,
deletes that fail, objects recreated over their row."""

from __future__ import annotations

PROGRAM = "review.py"


def by_address(result) -> dict[str, dict]:
    return {o["address"]: o for o in result["outcomes"].values()}


def assert_done(result):
    failed = {a: (o["status"], o.get("error")) for a, o in by_address(result).items() if o["status"] != "done"}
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
