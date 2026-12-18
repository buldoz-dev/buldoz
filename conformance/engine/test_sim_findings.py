"""Regression tests of the simulation's findings (docs/plan/simulation.md §
Findings), outside the simulation: each fails without its fix."""

from __future__ import annotations

PROGRAM = "sim_findings.py"


def _converges(engine, **config):
    applied = engine.run(PROGRAM, **config)
    assert applied["status"] == "finished", applied["outcomes"]
    assert engine.plan(PROGRAM, **config)["actions"] == []
    assert engine.info()["open_journal"] == []
    return applied


def test_f3_lost_update_answer_is_not_a_change_during_apply(engine, control):
    """F3 (seed 604): the update was made, its answer lost; the retry's etag is
    the old one (PreconditionFailed) and the re-read object holds what the
    update sends — this action's own write, not a change by someone else."""
    _converges(engine, case="tagged", v="1")
    control.control("lose_response", op="update", type="fake:Tagged", times=1)
    _converges(engine, case="tagged", v="2")
    [obj] = control.control("objects", type="fake:Tagged")
    assert obj["properties"]["Size"] == 2


def test_f3_move_whose_tag_call_fails_once(engine, control):
    """F3 (seed 124): a move's tags-only update sends the observed state back,
    provider-computed Endpoint included; its first attempt changed that
    Endpoint (an update, then the tag call failed): not a change by someone
    else either, and no `moving` row is left behind."""
    _converges(engine, case="move", v="1")
    [before] = control.control("objects", type="fake:Tagged")
    control.control("fail", op="tag", type="fake:Tagged", error="Transient", times=1)
    _converges(engine, case="move", v="2")
    [after] = control.control("objects", type="fake:Tagged")
    assert after["pid"] == before["pid"]
    tags = {t["Key"]: t["Value"] for t in after["properties"]["Tags"]}
    assert tags["buldoz:address"] == "moved"
    rows = engine.state()
    assert rows["moved"]["data"]["status"] == "live" and rows["res"]["data"]["status"] == "gone"


def test_f7_failed_move_leaves_its_entry_open_for_recover(engine, control):
    """F7 (seeds 124, 127): a move whose marker rewrite (X3) fails closed its
    entry `failed` and left the source row `moving` without it (`verify`:
    `moving_without_entry`, corrupt). The entry stays open: recover decides
    from the object's markers (14 § Recover, X2)."""
    _converges(engine, case="move", v="1")
    control.control("fail", op="tag", type="fake:Tagged", error="Invalid", times=1)
    failed = engine.run(PROGRAM, case="move", v="2")
    assert failed["status"] == "failed"
    from adapter import verify_store

    assert verify_store(engine.store_path, engine.stack) == []
    [entry] = engine.info()["open_journal"]
    assert entry["op"] == "move"
    _converges(engine, case="move", v="2")
    assert engine.state()["moved"]["data"]["status"] == "live"


def test_f4_lost_create_of_a_create_then_tag_composite_is_ours(engine, control):
    """F4 (seed 90): a composite (natural key, tagged by a later step) made by
    an attempt whose answer was lost has no markers yet. The retry met it
    (AlreadyExists), took it for another owner's, failed — and every later
    apply too (its name taken by our own untracked object). Equal to what the
    create step sent, with no marker at all, it is this create's object."""
    control.control("fail", op="create", type="fake:Composite", error="Transient", created=True, times=1)
    first = engine.run(PROGRAM, case="composite")
    assert first["status"] == "finished", first["outcomes"]
    # its markers are missing (the tag call never ran): the next plan reverts them (03 § Write protocol)
    _converges(engine, case="composite")
    [obj] = control.control("objects", type="fake:Composite")
    assert engine.state()["comp"]["data"]["pid"] == obj["pid"]
    tags = {t["Key"]: t["Value"] for t in obj["properties"]["Tags"]}
    assert tags["buldoz:address"] == "comp" and tags["team"] == "core"


def test_f8_composite_tags_step_keeps_foreign_tags(engine, control):
    """F8 (seeds 808, 1364): a composite's `tags` step writes the whole tag
    set (put-style); it sent the program's tags only, removing a tag another
    tool had added (03: never removed). The engine sends the keys it owned
    before (`Prior.owned_tags`); the provider writes the object's tags minus
    the owned keys the program dropped, plus the wanted ones."""
    _converges(engine, case="composite", v="1")
    [obj] = control.control("objects", type="fake:Composite")
    control.control("mutate", pid=obj["pid"], patch={"Tags": [*obj["properties"]["Tags"],
                                                             {"Key": "other-tool", "Value": "x"}]})
    applied = _converges(engine, case="composite", v="2")
    assert [a["kind"] for a in applied["outcomes"].values() if a["address"] == "comp"] == ["update"]
    [obj] = control.control("objects", type="fake:Composite")
    tags = {t["Key"]: t["Value"] for t in obj["properties"]["Tags"]}
    assert tags["other-tool"] == "x" and tags["env"] == "prod" and "team" not in tags
    assert tags["buldoz:address"] == "comp"


def test_f11_rename_of_an_object_deleted_outside_creates_it_there(engine, control):
    """F11 (seeds 1162, 1857, 3910): a rename (alias move) of an object
    deleted outside planned a move whose marker rewrite failed `NotFound` at
    every apply (recover rolled it back, the next plan moved again). No
    move: the object is created at the new address, the source row becomes
    a tombstone (`vanished`)."""
    _converges(engine, case="move", v="1")
    [obj] = control.control("objects", type="fake:Tagged")
    control.control("delete", pid=obj["pid"])
    _converges(engine, case="move", v="2")
    [again] = control.control("objects", type="fake:Tagged")
    rows = engine.state()
    assert rows["moved"]["data"]["status"] == "live" and rows["moved"]["data"]["pid"] == again["pid"]
    assert rows["res"]["data"]["status"] == "gone" and rows["res"]["data"]["tombstone"]["reason"] == "vanished"
    assert {t["Key"]: t["Value"] for t in again["properties"]["Tags"]}["buldoz:address"] == "moved"


def test_f9_create_answer_without_its_generated_secret_is_tainted(engine, control):
    """F9 (seed 549): the create's answer lost, the retry deduplicated by its
    client token answers without the generated secret (only a create returns
    it). The sink was skipped and the row left `live`: the secret lost for
    good, the plan empty. The row is `tainted`; the next apply replaces it."""
    control.control("lose_response", op="create", type="fake:Secretive", times=1)
    first = engine.run(PROGRAM, case="sink")
    assert first["status"] == "finished", first["outcomes"]
    assert engine.state()["secret"]["data"]["status"] == "tainted"
    _converges(engine, case="sink")
    row = engine.state()["secret"]["data"]
    meta = control.cloud("secret_meta", uri="ssm:/sim-findings/secret")
    assert meta["exists"] and meta["tags"]["buldoz:pid"] == row["pid"]


def test_f10_recreate_after_delete_outside_keeps_its_autoname(engine, control):
    """F10 (seed 696): an autonamed natural-key object deleted outside was
    recreated with the *next* generation's name while its row kept the
    generation; the next replace then picked that name again: AlreadyExists
    on its own object, plan after plan. The recreate keeps the generation and
    its name (09)."""
    _converges(engine, case="autonamed")
    [obj] = control.control("objects", type="fake:Named")
    control.control("delete", pid=obj["pid"])
    _converges(engine, case="autonamed")
    [again] = control.control("objects", type="fake:Named")
    assert again["pid"] == obj["pid"]  # same name, same derived identity
    _converges(engine, case="autonamed", target="t2")  # a replace: the next generation's name
    [replaced] = control.control("objects", type="fake:Named")
    assert replaced["pid"] != obj["pid"] and replaced["properties"]["Target"] == "t2"


def test_f12_release_of_an_object_deleted_outside(engine, control):
    """F12 (seed 2667): a retain_on_delete object deleted outside, then
    removed from the program: the release's marker removal met NotFound and
    failed, apply after apply. Nothing is left to release: the row goes
    (tombstone `vanished`), like a delete's NotFound."""
    _converges(engine, case="retained", v="1")
    [obj] = control.control("objects", type="fake:Tagged")
    control.control("delete", pid=obj["pid"])
    _converges(engine, case="retained", v="2")
    row = engine.state()["kept"]["data"]
    assert row["status"] == "gone" and row["tombstone"]["reason"] == "vanished"
    assert control.control("objects", type="fake:Tagged") == []


def test_f14_create_whose_inner_tag_call_is_throttled(engine, control):
    """F14 (seeds 3068, 3135, 3229, 3316): a create-then-tag composite's create
    call tags after creating (05 § apply); that tag call throttled, the
    create was retried (`Throttled`: nothing done, for a plain call) and met
    `AlreadyExists` on its own unmarked object: failed, the object untracked
    and its name taken, apply after apply. A failed attempt of such a create
    may have left the object: the retry's `AlreadyExists` finds it ours when
    it carries no marker and is exactly what the create step sent (F4)."""
    control.control("fail", op="update", type="fake:Composite", error="Throttled", times=2)
    first = engine.run(PROGRAM, case="composite")
    assert first["status"] == "finished", first["outcomes"]
    _converges(engine, case="composite")
    [obj] = control.control("objects", type="fake:Composite")
    assert engine.state()["comp"]["data"]["pid"] == obj["pid"]


def test_create_then_tag_whose_tag_call_fails_once_is_owned_in_the_same_run(engine, control):
    """buldoz-aws Floci `test_cut_between_create_and_tag_transient`: a
    create-then-tag composite created, its tag call failed retryably once.
    Before sending the create again, the lookup met the object, unmarked, and
    took it as it was (F4's rule): the run finished without the markers,
    restored by the next run only (as drift). The create is sent again
    instead: a provider whose create of an existing identical natural-key
    object answers it (SQS `CreateQueue`) then tags it — owned in this run."""
    control.control("returns_existing", type="fake:Composite")
    control.control("fail", op="update", step="tags", type="fake:Composite", error="Transient", times=1)
    first = engine.run(PROGRAM, case="composite")
    assert first["status"] == "finished", first["outcomes"]
    [obj] = control.control("objects", type="fake:Composite")
    tags = {t["Key"]: t["Value"] for t in obj["properties"].get("Tags") or []}
    assert tags.get("buldoz:address") == "comp" and tags.get("team") == "core"
    assert engine.state()["comp"]["data"]["pid"] == obj["pid"]
    assert engine.plan(PROGRAM, case="composite")["actions"] == []
    assert engine.info()["open_journal"] == []


def test_create_then_tag_whose_operation_is_lost_is_owned_in_the_same_run(engine, control):
    """As above, the create a long-running operation the provider lost (every
    poll answers `Transient`) after it made the object, before its tag call:
    the object found unmarked is not taken as it is; the create sent again
    answers it and tags it."""
    control.control("returns_existing", type="fake:Composite")
    control.control("lro", type="fake:Composite", polls=1, ops=["create"])
    control.control("lose_operation", op="create", type="fake:Composite", anonymous=True, times=1)
    first = engine.run(PROGRAM, case="composite")
    assert first["status"] == "finished", first["outcomes"]
    [obj] = control.control("objects", type="fake:Composite")
    tags = {t["Key"]: t["Value"] for t in obj["properties"].get("Tags") or []}
    assert tags.get("buldoz:address") == "comp" and tags.get("team") == "core"
    assert engine.plan(PROGRAM, case="composite")["actions"] == []
    assert engine.info()["open_journal"] == []


def test_f15_failed_update_of_a_cached_type_is_read_by_the_next_plan(engine, control):
    """F15 (seed 5267): a type without a list API is planned from the row's
    cached observation (09 § Freshness, `max_age` 10 min). An update whose
    answer was lost changed the object, then failed (`PreconditionFailed`):
    the next plans kept the stale observation and its etag, "changed during
    apply" at every apply until `max_age`. A failed update makes the cache
    stale: the next plan reads the object."""
    _converges(engine, case="single", v="1")
    control.control("lose_response", op="update", type="fake:Single", times=2)
    assert engine.run(PROGRAM, case="single", v="2")["status"] == "failed"
    _converges(engine, case="single", v="3")
    [obj] = [o for o in control.control("objects", type="fake:Single") if o["properties"]["Name"] == "sf-single"]
    assert obj["properties"]["Value"] == "v3"
