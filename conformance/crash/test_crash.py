"""EN-21…27, EN-29, PL-11, moves (X1–X6) and store faults (07 § Fault hooks)."""

from __future__ import annotations

import pytest

import adapter

MUTATING = {"create", "update", "delete", "tag", "untag", "put_secret"}


# --------------------------------------------------------------------------- EN-21


def test_en21_untagged_object_is_an_orphan_suspect_never_deleted(crash):
    crash.crash_held("C2", "create", "fake:TaggedLate", kind="late")
    [orphan] = crash.objects("fake:TaggedLate")
    report = crash.recover(kind="late")
    [entry] = report["entries"]
    assert entry["op"] == "create" and entry["resolution"] == "abandoned"
    [suspect] = report["orphan_suspects"]
    assert [c["pid"] for c in suspect["candidates"]] == [orphan["pid"]]
    assert crash.row() is None
    crash.converge(kind="late")
    pids = {o["pid"] for o in crash.objects("fake:TaggedLate")}
    assert orphan["pid"] in pids and len(pids) == 2  # reported, never deleted


def test_recovered_update_owns_the_tags_it_wrote(crash):
    """Simulation seed 804 (F8's fix): an update adding a tag, killed after
    its call (C4), closed `done` by recover — which kept the row's previous
    `owned_tags`. The next update dropping that tag sent owned tags without
    it, and the provider kept it as another tool's. Recover writes the
    owned tags of what it records as applied; the engine also counts the
    applied tags as owned."""
    crash.converge(kind="tagged", tag="a")
    crash.crash("C4", kind="tagged", tag="b")
    crash.recover(kind="tagged", tag="b")
    assert "b" in crash.row()["owned_tags"]
    crash.converge(kind="tagged", tag="c")
    [obj] = crash.objects("fake:Tagged")
    assert {t["Key"] for t in obj["properties"]["Tags"] if not t["Key"].startswith("buldoz:")} == {"c"}


# --------------------------------------------------------------------------- EN-22 / EN-23


def test_en22_composite_crash_between_steps_resumes_the_rest(crash):
    crash.crash("step:versioning", kind="composite")
    row = crash.row()
    assert row["status"] == "partial"
    assert row["substeps"]["versioning"]["status"] == "done"
    assert row["substeps"]["encryption"]["status"] == "pending"
    since = crash.last_call()
    crash.recover(kind="composite")
    planned = crash.plan(kind="composite")
    [action] = planned["actions"]
    assert action["kind"] in ("resume", "revert", "update") and action.get("steps") == ["encryption"], action
    crash.converge(kind="composite")
    steps = [(c["op"], c.get("step")) for c in crash.calls(since) if c["op"] in MUTATING]
    assert steps == [("update", "encryption")], steps  # create and versioning are not repeated
    assert crash.row()["status"] == "live"
    assert len(crash.objects("fake:Composite")) == 1


def test_en23_failed_step_leaves_partial_and_blocks_dependents(crash):
    crash.control.control("fail", op="update", type="fake:Composite", step="versioning", error="Invalid", times=1)
    result = crash.apply(kind="family")
    assert result["status"] == "failed"
    by_address = {o["address"]: o for o in result["outcomes"].values()}
    assert by_address["res"]["status"] == "failed"
    assert by_address["dependent"]["status"] == "blocked"
    assert by_address["independent"]["status"] == "done"
    row = crash.row()
    assert row["status"] == "partial"
    assert row["substeps"]["versioning"]["status"] == "failed"
    assert crash.open_entries() == []
    crash.converge(kind="family")
    assert crash.row()["status"] == "live"


def test_en23_tag_call_failing_inside_create_keeps_the_object(crash):
    # 05 § apply: create-then-tag types tag within the create call; when that
    # tag call fails the object exists: the row keeps it, nothing leaks.
    crash.control.control("fail", op="update", type="fake:Composite", step="tags", error="Invalid", times=1)
    result = crash.apply(kind="family")
    assert result["status"] == "failed"
    row = crash.row()
    assert row["status"] == "partial" and row["substeps"]["tags"]["status"] == "failed"
    [obj] = crash.objects("fake:Composite")
    assert row["pid"] == obj["pid"]
    crash.converge(kind="family")
    assert len(crash.objects("fake:Composite")) == 1


# --------------------------------------------------------------------------- EN-24 / EN-25


def test_en24_lro_crash_at_c3_found_by_ownership_tags(crash):
    event = crash.crash_held("C3", "create", "fake:Slow", kind="slow")
    assert event["pending"]
    [entry] = crash.open_entries()
    assert entry["status"] == "intent" and "lro_token" not in entry  # C3: token never journaled
    report = crash.recover(kind="slow")
    assert [e["resolution"] for e in report["entries"]] == ["done"]
    crash.converge(kind="slow")
    assert len(crash.objects("fake:Slow")) == 1


def test_en24_rejected_token_falls_back_to_the_journaled_identifier(crash):
    crash.control.control("lro", type="fake:Slow", polls=50)
    crash.crash_held("C2", "poll", None, kind="slow")
    [entry] = crash.open_entries()
    assert entry["status"] == "pending" and entry["outcome"]["identifier"]
    # The provider no longer knows the token (e.g. it expired): recover uses the identifier.
    _tamper(crash, entry, lro_token="op-unknown")
    report = crash.recover(kind="slow")
    assert [e["resolution"] for e in report["entries"]] == ["done"], report
    crash.converge(kind="slow")
    assert len(crash.objects("fake:Slow")) == 1


def test_en25_lro_resumed_from_the_journaled_token(crash):
    crash.control.control("lro", type="fake:Slow", polls=3)
    crash.crash_held("C2", "poll", None, kind="slow")
    [entry] = crash.open_entries()
    assert entry["status"] == "pending" and entry["lro_token"]
    since = crash.last_call()
    report = crash.recover(kind="slow")
    assert [e["resolution"] for e in report["entries"]] == ["done"]
    ops = [c["op"] for c in crash.calls(since)]
    assert "poll" in ops and "create" not in ops  # resumed by polling, no second create
    crash.converge(kind="slow")
    assert len(crash.objects("fake:Slow")) == 1


# --------------------------------------------------------------------------- EN-51 (re-sent lost operation)

LOST = {"max_attempts": 2, "retry_base": 0.01}


def test_en51_crash_before_a_re_sent_create_abandons_nothing_made(crash):
    """The create's operation is lost (it left nothing, its Pending named no
    object); the re-send is journaled (new client token, lost LRO token
    cleared), then the engine dies before sending it (C1, second time):
    recover never polls the lost token, finds nothing, abandons; the next
    apply creates one object."""
    crash.control.control("lose_operation", op="create", type="fake:Slow", outcome="fails", anonymous=True)
    crash.crash("C1@2", settings=LOST, kind="slow")
    [entry] = crash.open_entries()
    assert entry["status"] == "pending" and entry["lro_token"] == "" and len(entry["resends"]) == 1
    since = crash.last_call()
    report = crash.recover(kind="slow")
    assert [e["resolution"] for e in report["entries"]] == ["abandoned"], report
    assert "poll" not in {c["op"] for c in crash.calls(since)}
    crash.converge(kind="slow")
    assert len(crash.objects("fake:Slow")) == 1


def test_en51_crash_while_polling_a_re_sent_create_resumes_its_token(crash):
    """The re-sent create was accepted and its token journaled; the engine
    dies while polling it (C2 on the poll): recover resumes that token — no
    third create, one object."""
    crash.control.control("lro", type="fake:Slow", polls=3)
    crash.control.control("lose_operation", op="create", type="fake:Slow", outcome="fails", anonymous=True)
    crash.crash_held("C2", "poll", None, settings=LOST, kind="slow")
    [entry] = crash.open_entries()
    assert entry["status"] == "pending" and entry["lro_token"] and len(entry["resends"]) == 1
    report = crash.recover(kind="slow")
    assert [e["resolution"] for e in report["entries"]] == ["done"], report
    crash.converge(kind="slow")
    assert len(crash.objects("fake:Slow")) == 1
    assert len([c for c in crash.calls() if c["op"] == "create" and c["type"] == "fake:Slow"]) == 2


# --------------------------------------------------------------------------- EN-44 (recover)


def test_en44_recover_waits_for_a_lagging_search(crash, tmp_path):
    """C3 on a create found only by searches (ownership tags, client token)
    whose index lags the object store (SQS ListQueues, night of 12-16): with
    ``observe.lag`` recover asks again until the object shows, instead of
    abandoning the entry (and the next apply creating a second object)."""
    from engine.conftest import observe_lag_overlay, project_registry

    crash.registry = project_registry(tmp_path, "en44", [
        observe_lag_overlay("fake:Slow", "PT30S", "EN-44: its searches lag")])
    crash.control.control("list_lag", type="fake:Slow", lists=6)
    crash.crash_held("C3", "create", "fake:Slow", kind="slow")
    report = crash.recover(kind="slow")
    assert [e["resolution"] for e in report["entries"]] == ["done"], report
    crash.converge(kind="slow")
    assert len(crash.objects("fake:Slow")) == 1


def test_en44_without_the_declaration_recover_abandons_the_lagging_create(crash):
    """Counter-case: the same crash without ``observe.lag`` — recover's one
    search misses the object and the entry is abandoned."""
    crash.control.control("list_lag", type="fake:Slow", lists=6)
    crash.crash_held("C3", "create", "fake:Slow", kind="slow")
    report = crash.recover(kind="slow")
    assert [e["resolution"] for e in report["entries"]] == ["abandoned"], report
    assert len(crash.objects("fake:Slow")) == 1  # the object is there, unseen


# --------------------------------------------------------------------------- EN-26


def test_en26_no_cloud_call_after_the_lease_deadline(crash):
    crash.control.control("lro", type="fake:Slow", polls=100000)
    # Not shorter: the engine stops at deadline − TTL/4, and on a loaded CI runner a call
    # checked just inside that window reached the fake 0.2 s later (main after #35).
    ttl = 2.0
    since = crash.last_call()
    proc = adapter.engine_process("run", crash.job({"lease_ttl": ttl}, kind="slow"),
                                  str(crash.tmp / "renew.json"), fault="store:renew_fail")
    out, err = proc.communicate(timeout=120)
    assert proc.returncode == 1, err.decode()[-2000:]
    calls = crash.calls(since)
    assert calls, "no call at all"
    first = calls[0]["at"]
    assert all(c["at"] <= first + ttl for c in calls), [(c["op"], c["at"] - first) for c in calls]
    assert any(c["op"] == "poll" for c in calls)
    import json

    result = json.loads(out.decode().strip().splitlines()[-1])
    [failed] = [o for o in result["outcomes"].values() if o["address"] == "res"]
    assert failed["error"]["code"] == "LeaseExpired"
    assert crash.open_entries()  # left for the next holder's recover


# --------------------------------------------------------------------------- EN-27


@pytest.mark.parametrize("op,point", [("create", "C4"), ("update", "C1"), ("delete", "C1"), ("delete", "C4")])
def test_en27_recover_never_calls_apply(crash, op, point):
    cfg = {"kind": "tagged"}
    if op != "create":
        crash.converge(**cfg)
        cfg = {"kind": "tagged", "v": 2} if op == "update" else {"kind": "tagged", "present": 0}
    crash.crash(point, **cfg)
    since = crash.last_call()
    report = crash.recover(**cfg)
    assert report["entries"]
    assert [c for c in crash.calls(since) if c["op"] in MUTATING] == []


# --------------------------------------------------------------------------- EN-29


def test_en29_generated_secret_without_sink_is_tainted(crash):
    crash.crash("C4", kind="secretive")
    crash.recover(kind="secretive")
    assert crash.row()["status"] == "tainted"
    planned = crash.plan(kind="secretive")
    assert [a["kind"] for a in planned["actions"]] == ["replace.create", "replace.delete"]
    crash.converge(kind="secretive")
    assert len(crash.objects("fake:Secretive")) == 1


def test_en29_sink_holding_the_new_generation_is_live(crash):
    crash.crash("C4", kind="secretive", sink=1)
    report = crash.recover(kind="secretive", sink=1)
    assert crash.row()["status"] == "live", report
    secret = crash.control.cloud("get_secret", uri="ssm:/crash/secret")
    assert secret["tags"]["buldoz:pid"] == crash.row()["pid"]
    crash.converge(kind="secretive", sink=1)


def test_en29_sink_holding_an_older_generation_is_tainted(crash):
    crash.control.cloud("put_secret", uri="ssm:/crash/secret", value="old",
                        tags={"buldoz:pid": "fake/older", "buldoz:generation": "0"})
    crash.crash("C1@2", kind="secretive", sink=1)  # C1 #2: sink intent journaled, secret not written
    crash.recover(kind="secretive", sink=1)
    assert crash.row()["status"] == "tainted"
    crash.converge(kind="secretive", sink=1)
    assert len(crash.objects("fake:Secretive")) == 1


# --------------------------------------------------------------------------- PL-11


def test_pl11_cbd_crash_after_create_plans_only_the_deposed_delete(crash):
    crash.converge(kind="tagged")
    old = crash.row()["pid"]
    crash.crash("R4", kind="tagged", rename=1)
    crash.recover(kind="tagged", rename=1)
    row = crash.row()
    assert row["pid"] != old and [d["pid"] for d in row["deposed"]] == [old]
    planned = crash.plan(kind="tagged", rename=1)
    assert [(a["kind"], a.get("pid")) for a in planned["actions"]] == [("delete", old)], planned["actions"]
    crash.converge(kind="tagged", rename=1)
    assert [o["pid"] for o in crash.objects("fake:Tagged")] == [row["pid"]]


# --------------------------------------------------------------------------- moves (14 § Recover, same stack)


@pytest.mark.parametrize("point", ["X1", "X2", "X3", "X4", "X5", "X6"])
def test_move_crash_points(crash, point):
    crash.converge(kind="pair")
    pid = crash.row("res")["pid"]
    crash.crash(point, kind="pair", moved=1)
    report = crash.recover(kind="pair", moved=1)
    assert report["status"] == "finished"
    assert crash.open_entries() == []
    crash.converge(kind="pair", moved=1)
    [obj] = crash.objects("fake:Tagged")
    assert obj["pid"] == pid  # the same object, never recreated
    assert crash.row("moved")["status"] == "live" and crash.row("moved")["pid"] == pid
    assert crash.row("res")["status"] == "gone"


# --------------------------------------------------------------------------- store faults


def test_store_conflict_aborts_and_recover_reconciles(crash):
    # store write #3 of a create is the row write after the call (journal, creating row, row).
    proc = adapter.engine_process("run", crash.job(kind="tagged"), str(crash.tmp / "conflict.json"),
                                  fault="store:412@3")
    out, err = proc.communicate(timeout=120)
    assert proc.returncode == 1, err.decode()[-2000:]
    [entry] = crash.open_entries()  # left open for recover, not closed as failed
    assert entry["op"] == "create"
    report = crash.recover(kind="tagged")
    assert [e["resolution"] for e in report["entries"]] == ["done"]
    crash.converge(kind="tagged")
    assert len(crash.objects("fake:Tagged")) == 1


def test_store_pause_past_the_deadline_stops_cloud_calls(crash):
    # The first store write stalls past the lease deadline: the run makes no cloud call afterwards.
    since = crash.last_call()
    proc = adapter.engine_process("run", crash.job({"lease_ttl": 0.8}, kind="tagged"),
                                  str(crash.tmp / "pause.json"), fault="store:pause=1.5,store:renew_fail")
    proc.communicate(timeout=120)
    assert proc.returncode == 1
    assert [c for c in crash.calls(since) if c["op"] in MUTATING] == []
    crash.recover(kind="tagged")
    crash.converge(kind="tagged")
    assert len(crash.objects("fake:Tagged")) == 1


# --------------------------------------------------------------------------- helpers


def _tamper(crash, entry: dict, **patch) -> None:
    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(crash.store_path)
    try:
        _, version = store.get_journal(entry["run_id"], entry["seq"])
        store.end_run(entry["run_id"], "running", {})
        store.update_journal(entry["run_id"], entry["seq"], patch, version, 2**62)
    finally:
        store.close()


# --------------------------------------------------------------------------- review of 12-18


def test_recover_never_takes_a_namesake_for_the_object_of_a_create(crash):
    """Finding 12: a create interrupted before its call (C1) on a natural-key
    type whose name another owner already uses: recover's identify finds
    that object by its natural key. It carries none of our markers (the
    type tags on create): not ours, never adopted (a later destroy would
    have deleted it)."""
    from engine.conftest import INSTANCE

    crash.control.control("create", instance=INSTANCE, type="fake:Named", properties={
        "Name": "crash-named", "Target": "foreign", "Policy": {"Version": "1", "Allow": ["x"]}})
    [foreign] = crash.objects("fake:Named")
    crash.crash("C1", kind="named")
    report = crash.recover(kind="named")
    [entry] = report["entries"]
    assert (entry["op"], entry["resolution"]) == ("create", "abandoned"), entry
    assert crash.row() is None
    crash.apply(kind="named", present="0")
    assert [o["pid"] for o in crash.objects("fake:Named")] == [foreign["pid"]]


def test_f4_recover_finds_the_composite_a_lost_create_made(crash):
    """Simulation finding F4: a create-then-tag composite created, the engine
    killed before the answer (C2). Recover finds it by its natural key, with
    no marker (its tags step never ran): equal to what the create *step* sent
    (Name), it is ours — compared on every input (Versioning, Encryption: set
    by later steps), it was abandoned and leaked, its name taken for good."""
    crash.crash_held("C2", "create", "fake:Composite", kind="composite")
    report = crash.recover(kind="composite")
    assert [e["resolution"] for e in report["entries"]] == ["done"], report
    crash.converge(kind="composite")
    [obj] = crash.objects("fake:Composite")
    assert crash.row()["pid"] == obj["pid"]


def test_f13_update_of_a_write_only_value_crashed_before_its_call_is_redone(crash):
    """Simulation finding F13 (seed 2640): an update changing only a secret
    (write-only) value, the engine killed before the call (C1). Recover
    compared the object with the intent, skipping what cannot be read back,
    found it "matching", closed the entry `done` and wrote the new value's
    HMAC as applied: the plan was empty, the old password stayed for good.
    Nothing proves an unreadable value was sent: abandoned, the next apply
    sends it."""
    crash.converge(kind="secretive", sink=1)
    crash.secrets = {**crash.secrets, "env:DB_PASSWORD": "rotated-password-9876543210"}
    crash.crash("C1", kind="secretive", sink=1)
    report = crash.recover(kind="secretive", sink=1)
    assert [(e["op"], e["resolution"]) for e in report["entries"]] == [("update", "abandoned")], report
    planned = crash.plan(kind="secretive", sink=1)
    assert [a["kind"] for a in planned["actions"]] == ["update"], planned["actions"]
    crash.converge(kind="secretive", sink=1)
    [obj] = crash.objects("fake:Secretive")
    assert obj["write_only"]["Password"] == "rotated-password-9876543210"
