"""EN-01, 06, 07, 08, 11, 14, 15, 16 (step 8a). Error reactions (EN-30…34)
are step 8b; adopt, foreign store ids and exclusive collections (EN-10, 12,
13) are step 8c; crash points (EN-20…29) are step 9."""

from __future__ import annotations

import pytest

from engine.conftest import INSTANCE, STACK

TAG_TYPES = {"fake:Tagged", "fake:TaggedLate", "fake:Composite", "fake:Parent", "fake:Additive", "fake:Slow",
             "fake:Single", "fake:Secretive", "fake:Named"}


def tags_of(obj) -> dict[str, str]:
    raw = obj["properties"].get("Tags") or []
    return {t["Key"]: t["Value"] for t in raw} if isinstance(raw, list) else dict(raw)


def objects_by_address(control, key="buldoz:address"):
    return {tags_of(o).get(key): o for o in control.control("objects") if tags_of(o).get(key)}


def kinds(result) -> dict[str, str]:
    return {a["address"]: a["kind"] for a in result["actions"]}


def assert_done(result):
    failed = {o["address"]: (o["status"], o.get("error")) for o in result["outcomes"].values() if o["status"] != "done"}
    assert not failed, failed
    assert result["status"] == "finished"


# --------------------------------------------------------------------------- EN-01


def test_en01_create_all_then_empty_plan(engine, control):
    result = engine.run("all_types.py")
    assert set(kinds(result).values()) == {"create"}
    assert_done(result)
    rows = engine.state()
    assert len(rows) == 12
    assert {r["data"]["status"] for r in rows.values()} == {"live"}
    store_id = engine.info()["store_id"]

    # ownership markers on every object of a tag-strategy type
    objects = objects_by_address(control)
    for address, row in rows.items():
        if row["data"]["type"] in TAG_TYPES - {"fake:Named"}:
            tags = tags_of(objects[address])
            assert tags["buldoz:managed-by"] == store_id
            assert tags["buldoz:stack"] == STACK
    assert tags_of(objects["tagged"])["team"] == "core"

    # creates in dependency order (call log)
    creates = [c["type"] for c in control.control("calls") if c["op"] == "create"]
    for first, then in (("fake:Tagged", "fake:Named"), ("fake:Parent", "fake:Rule"), ("fake:Additive", "fake:Member")):
        assert creates.index(first) < creates.index(then)

    # write-only secret sent in plaintext, stored as an HMAC
    secret_row = rows["secret"]["data"]
    assert secret_row["applied_inputs"]["Password"]["$t"] == "hmac"
    assert "s3cret" not in str(rows)

    # journal closed, run finished
    info = engine.info(result["run_id"])
    assert info["open_journal"] == []
    assert info["run"]["status"] == "finished"

    again = engine.plan("all_types.py")
    assert again["actions"] == [], kinds(again)


# --------------------------------------------------------------------------- EN-06/07/08/11/14


MUTATIONS = {"create", "update", "delete", "tag", "untag"}


def calls_since(control, seq: int) -> list[dict]:
    """Mutating calls after ``seq`` (reads and whoami are not interesting here)."""
    return [c for c in control.control("calls", since=seq) if c["op"] in MUTATIONS]


def last_seq(control) -> int:
    calls = control.control("calls")
    return calls[-1]["seq"] if calls else 0


def by_name(control, name: str):
    [obj] = [o for o in control.control("objects") if o["properties"].get("Name") == name]
    return obj


def test_en06_removed_resources_deleted_after_dependents(engine, control):
    assert_done(engine.run("lifecycle.py"))
    mark = last_seq(control)
    result = engine.run("lifecycle.py", case="removed")
    assert {a: k for a, k in kinds(result).items() if k == "delete"} == {
        "parent": "delete", "rule": "delete", "source": "delete", "consumer": "delete"}
    assert_done(result)
    deletes = [c["type"] for c in calls_since(control, mark) if c["op"] == "delete"]
    assert deletes.index("fake:Rule") < deletes.index("fake:Parent")  # the IR has no edge any more
    assert deletes.index("fake:Named") < deletes.index("fake:Tagged")
    rows = engine.state()
    for address in ("parent", "rule", "source", "consumer"):
        assert rows[address]["data"]["status"] == "gone"
        assert rows[address]["data"]["tombstone"]["reason"] == "deleted"
    assert not [o for o in control.control("objects") if o["type"] in ("fake:Parent", "fake:Rule", "fake:Named")]


def test_en07_retain_on_delete_releases(engine, control):
    assert_done(engine.run("lifecycle.py"))
    result = engine.run("lifecycle.py", case="released")
    assert kinds(result) == {"kept": "release"}
    assert_done(result)
    tags = tags_of(by_name(control, "kept-1"))  # still in the fake
    assert not [k for k in tags if k.startswith("buldoz:")]
    row = engine.state()["kept"]["data"]
    assert row["status"] == "gone" and row["tombstone"]["reason"] == "released"
    assert engine.plan("lifecycle.py", case="released")["actions"] == []


def test_en08_user_tags_added_out_of_band_survive(engine, control):
    assert_done(engine.run("lifecycle.py"))
    obj = by_name(control, "tags-1")
    extra = [*obj["properties"]["Tags"], {"Key": "owner", "Value": "ops"}]
    control.control("mutate", pid=obj["pid"], patch={"Tags": extra})
    assert engine.plan("lifecycle.py")["actions"] == []
    result = engine.run("lifecycle.py", size="2")
    assert kinds(result) == {"tags": "update"}
    assert_done(result)
    tags = tags_of(by_name(control, "tags-1"))
    assert tags["owner"] == "ops" and tags["team"] == "core" and tags["buldoz:address"] == "tags"
    assert_done(engine.run("lifecycle.py", size="1"))
    assert tags_of(by_name(control, "tags-1"))["owner"] == "ops"


def test_en11_additive_collection_extra_member_untouched(engine, control):
    assert_done(engine.run("lifecycle.py"))
    group_id = by_name(control, "group-1")["identifier"]["Id"]
    control.control("create", instance=INSTANCE, type="fake:Member",
                    properties={"GroupId": group_id, "MemberName": "extra"})
    assert engine.plan("lifecycle.py")["actions"] == []
    assert_done(engine.run("lifecycle.py", size="2"))
    members = {o["properties"]["MemberName"] for o in control.control("objects", type="fake:Member")}
    assert members == {"member-1", "extra"}


def test_en14_alias_move_within_stack(engine, control):
    assert_done(engine.run("lifecycle.py"))
    pid = engine.state()["old-name"]["data"]["pid"]
    mark = last_seq(control)
    result = engine.run("lifecycle.py", case="moved")
    assert kinds(result) == {"new-name": "move"}
    assert_done(result)
    assert not [c for c in calls_since(control, mark) if c["op"] in ("create", "delete")]
    rows = engine.state()
    moved = rows["new-name"]["data"]
    assert moved["status"] == "live" and moved["pid"] == pid
    assert f"{STACK}//old-name" in moved["aliases"]
    old = rows["old-name"]["data"]
    assert old["status"] == "gone" and old["tombstone"]["reason"] == "moved"
    assert old["tombstone"]["to"] == {"stack": STACK, "address": "new-name"}
    assert tags_of(by_name(control, "moving-1"))["buldoz:address"] == "new-name"
    assert engine.info()["open_journal"] == []
    assert engine.plan("lifecycle.py", case="moved")["actions"] == []


# --------------------------------------------------------------------------- EN-15/16

CODEC_ADDRESSES = {
    "region:eu-west-3/tier:web/bucket",
    "a-very-long-resource-name-that-goes-well-over-sixty-three-characters",
    "Upper",
    "plain",
}


@pytest.mark.parametrize("profile", ["aws", "azure", "gcp"])
def test_en15_codec_per_profile(engine, control, profile):
    control.control("profile", instance=INSTANCE, name=profile)
    result = engine.run("codec.py")
    assert set(kinds(result)) == CODEC_ADDRESSES
    assert_done(result)
    assert engine.plan("codec.py")["actions"] == []
    prefix = "buldoz-" if profile == "gcp" else "buldoz:"
    markers = {}
    for obj in control.control("objects", type="fake:Tagged"):
        tags = tags_of(obj)
        markers[obj["properties"]["Name"]] = tags[prefix + "address"]
        assert tags[prefix + "stack"] == STACK
        assert tags[prefix + "managed-by"] == engine.info()["store_id"]
    if profile == "gcp":
        assert markers["codec-plain"] == "plain"
        for name in ("codec-bucket", "codec-long", "codec-upper"):
            assert markers[name].startswith("h-") and len(markers[name]) == 54
    else:
        assert set(markers.values()) == CODEC_ADDRESSES


def test_en16_one_encoding_per_backend(engine, control):
    """`Upper` fits verbatim on aws, not on gcp (lowercase only): on a gcp
    backend it is always the same digest, through updates and re-plans."""
    control.control("profile", instance=INSTANCE, name="gcp")
    assert_done(engine.run("codec.py"))
    before = {o["pid"]: tags_of(o)["buldoz-address"] for o in control.control("objects", type="fake:Tagged")}
    result = engine.run("codec.py", size="2")
    assert kinds(result) == {"region:eu-west-3/tier:web/bucket": "update"}
    assert_done(result)
    after = {o["pid"]: tags_of(o)["buldoz-address"] for o in control.control("objects", type="fake:Tagged")}
    assert after == before  # same objects, same markers: no second encoding, no duplicate
    assert engine.plan("codec.py", size="2")["actions"] == []
    assert not [v for v in after.values() if v == "Upper" or v == "upper"]


# --------------------------------------------------------------------------- executor paths (8a)


def test_replace_cbd_dbr_and_composite_step(engine, control):
    assert_done(engine.run("changes.py"))
    mark = last_seq(control)
    result = engine.run("changes.py", v="2")
    planned = sorted((a["address"], a["kind"], (a.get("replace") or {}).get("mode")) for a in result["actions"])
    assert planned == [("cbd", "replace.create", "cbd"), ("cbd", "replace.delete", "cbd"),
                       ("comp", "update", None),
                       ("dbr", "replace.create", "dbr"), ("dbr", "replace.delete", "dbr")]
    assert [a["steps"] for a in result["actions"] if a["address"] == "comp"] == [["versioning"]]
    assert_done(result)
    calls = [(c["op"], c["type"], c.get("step")) for c in calls_since(control, mark)]
    tagged = [op for op, t, _ in calls if t == "fake:Tagged" and op in ("create", "delete")]
    named = [op for op, t, _ in calls if t == "fake:Named" and op in ("create", "delete")]
    assert tagged == ["create", "delete"] and named == ["delete", "create"]
    assert [(op, step) for op, t, step in calls if t == "fake:Composite"] == [("update", "versioning")]
    names = {o["properties"].get("Name") for o in control.control("objects")}
    assert {"cbd-2", "dbr-2"} <= names and not {"cbd-1", "dbr-1"} & names
    rows = engine.state()
    for address in ("cbd", "dbr"):
        assert rows[address]["data"]["generation"] == 1
        assert not rows[address]["data"].get("deposed")
        assert rows[address]["data"]["status"] == "live"
    assert by_name(control, "comp-1")["properties"]["Versioning"] == "Suspended"
    assert engine.info()["open_journal"] == []
    assert engine.plan("changes.py", v="2")["actions"] == []


def test_record_converged_outside_calls_nothing(engine, control):
    assert_done(engine.run("changes.py"))
    control.control("mutate", pid=by_name(control, "rec-1")["pid"], patch={"Size": 2})
    mark = last_seq(control)
    result = engine.run("changes.py", size="2")
    assert kinds(result) == {"rec": "record"}
    assert_done(result)
    assert calls_since(control, mark) == []
    assert engine.state()["rec"]["data"]["applied_inputs"]["Size"] == 2
    assert engine.plan("changes.py", size="2")["actions"] == []


def test_removed_step_property_runs_the_step_reset(engine, control):
    """02 § Composite + 03 § Three-way diff: a property we applied whose step
    declares a reset (fake:DeleteEncryption) and that the program drops is
    reset: the plan shows it, the apply calls the reset, the next plan is
    empty; one set outside and never applied by us is left alone."""
    assert_done(engine.run("step_reset.py"))
    assert by_name(control, "reset-1")["properties"]["Encryption"] == {"Algorithm": "AES256"}
    # another principal held to a document: every call logs the actions it needs
    control.control("enforce_permissions", principal="someone-else", document={"statements": []})
    mark = last_seq(control)
    planned = engine.plan("step_reset.py", encryption="off")
    [action] = planned["actions"]
    assert (action["kind"], action["steps"]) == ("update", ["encryption"])
    assert [(e["path"], e["class"]) for e in action["diff"]] == [(["Encryption", "Algorithm"], "reset")]
    assert_done(engine.run("step_reset.py", encryption="off"))
    calls = calls_since(control, mark)
    assert [(c["op"], c["step"]) for c in calls] == [("update", "encryption")]
    assert [n["action"] for n in calls[0]["needs"]] == ["fake:DeleteEncryption"]
    assert "Encryption" not in by_name(control, "reset-1")["properties"]
    assert "Encryption" not in engine.state()["comp"]["data"]["applied_inputs"]
    assert engine.plan("step_reset.py", encryption="off")["actions"] == []

    # set outside, never applied by us: owned by others
    control.control("mutate", pid=by_name(control, "reset-1")["pid"], patch={"Encryption": {"Algorithm": "KMS"}})
    mark = last_seq(control)
    assert engine.plan("step_reset.py", encryption="off")["actions"] == []
    assert_done(engine.run("step_reset.py", encryption="off"))
    assert calls_since(control, mark) == []
    assert by_name(control, "reset-1")["properties"]["Encryption"] == {"Algorithm": "KMS"}
