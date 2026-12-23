"""EN-30…34 (07 § D, step 8b): the executor's reactions to the 05 error
taxonomy, against faults injected in the fake cloud daemon."""

from __future__ import annotations

import time

import pytest

from buldoz_core import digest
from conftest import EXTENSION_OFF
from engine.conftest import INSTANCE, fake_entry, project_registry

PROGRAM = "errors.py"


def by_address(result) -> dict[str, dict]:
    return {o["address"]: o for o in result["outcomes"].values()}


def last_seq(control) -> int:
    calls = control.control("calls")
    return calls[-1]["seq"] if calls else 0


def calls_since(control, seq: int, op: str, type_name: str) -> list[dict]:
    return [c for c in control.control("calls", since=seq) if c["op"] == op and c["type"] == type_name]


def objects(control, type_name: str, **props) -> list[dict]:
    return [o for o in control.control("objects", type=type_name)
            if all(o["properties"].get(k) == v for k, v in props.items())]


def assert_done(result):
    failed = {a: (o["status"], o.get("error")) for a, o in by_address(result).items() if o["status"] != "done"}
    assert not failed, failed


# --------------------------------------------------------------------------- EN-30, retried classes


def test_en30_transient_retried_with_the_same_client_token(engine, control):
    control.control("fail", op="create", type="fake:Opaque", error="Transient", times=2)
    result = engine.run(PROGRAM)
    assert_done(result)
    creates = calls_since(control, 0, "create", "fake:Opaque")
    assert len(creates) == 3
    assert len({c["client_token"] for c in creates}) == 1 and creates[0]["client_token"]
    [entry] = [e for e in engine.journal(result["run_id"]) if e["address"] == "op" and e["op"] == "create"]
    assert entry["attempt"] == 2 and entry["status"] == "done"
    assert result["stats"]["retries"] >= 2


def test_en30_throttled_retried_after_retry_after(engine, control):
    control.control("fail", op="create", type="fake:Parent",
                    error={"class": "Throttled", "retry_after": 0.2}, times=1)
    result = engine.run(PROGRAM)
    assert_done(result)
    # plain mode: the provider sends the throttled call again inside (WP-16), the engine sees none
    assert result["stats"]["throttled"] == (0 if EXTENSION_OFF else 1)
    assert len(calls_since(control, 0, "create", "fake:Parent")) == 2


@pytest.mark.parametrize(("type_name", "address", "name"), [
    ("fake:Named", "nk", "nk-1"),        # natural key: the retry finds the first object (identify)
    ("fake:Tagged", "indep", "indep-1"),  # client token: the provider deduplicates the retry
])
def test_en30_lost_create_response_creates_no_duplicate(engine, control, type_name, address, name):
    control.control("lose_response", op="create", type=type_name, times=1)
    result = engine.run(PROGRAM)
    assert_done(result)
    assert len(objects(control, type_name, Name=name)) == 1
    if type_name == "fake:Named":
        assert result["stats"]["identified_existing"] == 1
    else:
        tokens = {c["client_token"] for c in calls_since(control, 0, "create", type_name)}
        assert len(tokens) == 1
    assert engine.state()[address]["data"]["status"] == "live"


def test_en30_already_exists_foreign_fails_with_an_adopt_hint(engine, control):
    control.control("create", instance=INSTANCE, type="fake:Named", properties={"Name": "nk-1", "Target": "x"})
    result = engine.run(PROGRAM)
    outcomes = by_address(result)
    assert outcomes["nk"]["status"] == "failed"
    assert outcomes["nk"]["error"]["class"] == "AlreadyExists"
    assert "adopt" in outcomes["nk"]["error"]["message"]
    assert all(o["status"] == "done" for a, o in outcomes.items() if a != "nk")
    assert len(objects(control, "fake:Named", Name="nk-1")) == 1  # the foreign one, untouched


def test_en30_dependency_violation_on_delete_is_retried(engine, control):
    assert_done(engine.run(PROGRAM))
    seq = last_seq(control)
    control.control("fail", op="delete", type="fake:Opaque", error="DependencyViolation", times=2)
    result = engine.run(PROGRAM, case="removed")
    assert_done(result)
    assert len(calls_since(control, seq, "delete", "fake:Opaque")) == 3


def test_en30_dependency_violation_gives_up_within_bounds(engine, control):
    assert_done(engine.run(PROGRAM))
    control.control("fail", op="delete", type="fake:Opaque", error="DependencyViolation", times=50)
    result = engine.run(PROGRAM, case="removed", settings={"max_attempts": 3})
    op = by_address(result)["op"]
    assert op["status"] == "failed" and op["error"]["class"] == "DependencyViolation"
    assert "3 attempts" in op["error"]["message"]
    assert engine.state()["op"]["data"]["status"] == "live"  # not deleted: still managed


def test_en30_operation_in_progress_is_retried(engine, control):
    assert_done(engine.run(PROGRAM))
    seq = last_seq(control)
    control.control("fail", op="update", type="fake:Tagged", error="OperationInProgress", times=1)
    result = engine.run(PROGRAM, size="2")
    assert_done(result)
    assert len(calls_since(control, seq, "update", "fake:Tagged")) == 2
    assert objects(control, "fake:Tagged", Name="indep-1")[0]["properties"]["Size"] == 2


def test_en30_not_found_on_delete_is_success(engine, control):
    assert_done(engine.run(PROGRAM))
    control.control("fail", op="delete", type="fake:Opaque", error="NotFound", times=1)
    result = engine.run(PROGRAM, case="removed")
    assert_done(result)
    assert engine.state()["op"]["data"]["status"] == "gone"


@pytest.mark.parametrize("error_class", ["Invalid", "Forbidden", "QuotaExceeded", "Fatal"])
def test_en30_non_retryable_fails_once_and_blocks_only_dependents(engine, control, error_class):
    control.control("fail", op="create", type="fake:Parent", error=error_class, times=1)
    result = engine.run(PROGRAM)
    outcomes = by_address(result)
    assert outcomes["parent"]["status"] == "failed"
    assert outcomes["parent"]["error"]["class"] == error_class
    assert len(calls_since(control, 0, "create", "fake:Parent")) == 1
    assert outcomes["rule"]["status"] == "blocked"
    assert {outcomes[a]["status"] for a in ("indep", "nk", "op")} == {"done"}
    if error_class == "Forbidden":
        message = outcomes["parent"]["error"]["message"]
        assert "credentials" in message and "phase apply" in message


def test_en30_expired_credentials_refreshed_then_retried_once(engine, control):
    refreshed: list[tuple] = []
    control.control("fail", op="create", type="fake:Opaque",
                    error={"class": "Transient", "code": "ExpiredToken"}, times=1)
    result = engine.run(PROGRAM, settings={"refresh_credentials": lambda *args: refreshed.append(args)})
    assert_done(result)
    assert refreshed == [("fake", "fake.default", "apply")]
    assert result["stats"]["credential_refreshes"] == 1
    assert len({c["client_token"] for c in calls_since(control, 0, "create", "fake:Opaque")}) == 1


# --------------------------------------------------------------------------- EN-31


def test_en31_throttled_family_adapts_and_respects_max_inflight(engine, control):
    control.control("throttle", family="mutate", rate=8)
    result = engine.run(PROGRAM, case="many", count="16", settings={"max_inflight": {"fake": 3}})
    assert_done(result)
    stats = result["stats"]
    assert stats["peak_inflight"]["fake"] <= 3
    mutate = stats["rates"]["fake/fake:mutate"]
    assert mutate["throttles"] >= 1
    assert mutate["rate"] < mutate["declared"]  # adapted down from the declared 50/s
    assert mutate["throttles"] <= 2 * mutate["successes"]  # no thrashing


# --------------------------------------------------------------------------- EN-32


def test_en32_consistency_pair_retried_right_after_the_parent_is_created(engine, control):
    # fake:Rule.ParentId declares (after fake:Parent, retry Invalid/NotFound, for PT1M).
    control.control("fail", op="create", type="fake:Rule", error="Invalid", times=1)
    result = engine.run(PROGRAM)
    assert_done(result)
    assert len(calls_since(control, 0, "create", "fake:Rule")) == 2


def test_en32_a_pair_retries_for_its_window_not_max_attempts(engine, control):
    # Real AWS (buldoz-aws test-infra, 12-15): IAM let CodeBuild and Scheduler assume a
    # new role only after more than 8 quick attempts; the pair's window bounds the wait.
    control.control("fail", op="create", type="fake:Rule", error="Invalid", times=6)
    result = engine.run(PROGRAM, settings={"max_attempts": 3, "retry_base": 0.01, "consistency_cap": 0.05})
    assert_done(result)
    assert len(calls_since(control, 0, "create", "fake:Rule")) == 7


def test_en32_no_pair_no_retry(engine, control):
    control.control("fail", op="create", type="fake:Tagged", error="Invalid", times=1)
    result = engine.run(PROGRAM)
    assert by_address(result)["indep"]["status"] == "failed"
    assert len(calls_since(control, 0, "create", "fake:Tagged")) == 1


def _short_window(tmp_path, seconds: int = 1):
    """The fake bundle with fake:Rule's pair window shortened to ``seconds`` (a project layer)."""
    block = fake_entry("fake:Rule")["properties"]["/ParentId"]
    return project_registry(tmp_path, "en32-window", [{"type": "fake:Rule", "properties": {
        "/ParentId": {**block, "consistency": {**block["consistency"], "for": f"PT{seconds}S"},
                      "override": {"base": digest(block), "reason": "EN-32: a short window"}}}}])


def test_en32_parent_written_by_an_earlier_run_outside_the_window_is_not_retried(engine, control, tmp_path):
    # The parent's row says it was written longer ago than the window when the
    # rule's create fails.
    engine.registry = _short_window(tmp_path)
    assert_done(engine.run(PROGRAM, case="parent"))
    time.sleep(1.2)  # applied_at has second precision: its age is never under-estimated
    seq = last_seq(control)
    control.control("fail", op="create", type="fake:Rule", error="Invalid", times=1)
    result = engine.run(PROGRAM, case="rule-only")
    assert by_address(result)["rule"]["status"] == "failed"
    assert len(calls_since(control, seq, "create", "fake:Rule")) == 1


# --------------------------------------------------------------------------- EN-56


def test_en56_parent_created_by_an_earlier_run_within_the_window_is_retried(engine, control):
    # Real AWS (12-19): a Lambda function replaced 37 s after the previous run
    # created its role was refused ("cannot be assumed"); the role's row records
    # when it was written, so the pair retries across runs too.
    assert_done(engine.run(PROGRAM, case="parent"))
    seq = last_seq(control)
    control.control("propagation", type="fake:Rule", property="ParentId", seconds=4)
    result = engine.run(PROGRAM, case="rule-only", settings={"retry_base": 0.05, "consistency_cap": 0.2})
    assert_done(result)
    creates = calls_since(control, seq, "create", "fake:Rule")
    assert len(creates) >= 2  # refused until the parent is 4 s old (the run starts sooner), then made
    assert len(objects(control, "fake:Rule")) == 1
    assert engine.plan(PROGRAM, case="rule-only")["actions"] == []


def test_en56_the_window_still_bounds_the_retries(engine, control, tmp_path):
    # Counter-case: a reference still unusable when the window (6 s here: the
    # next run starts within it, even on a loaded machine) ends since the
    # earlier run wrote it → the create fails, its error reported.
    engine.registry = _short_window(tmp_path, 6)
    assert_done(engine.run(PROGRAM, case="parent"))
    seq = last_seq(control)
    control.control("propagation", type="fake:Rule", property="ParentId", seconds=60)
    started = time.monotonic()
    result = engine.run(PROGRAM, case="rule-only", settings={"retry_base": 0.05, "consistency_cap": 0.2})
    outcome = by_address(result)["rule"]
    assert outcome["status"] == "failed" and "cannot be used yet" in str(outcome.get("error"))
    assert len(calls_since(control, seq, "create", "fake:Rule")) >= 2
    assert time.monotonic() - started < 30
    assert objects(control, "fake:Rule") == []


# --------------------------------------------------------------------------- EN-33, EN-34


def _indep_pid(control) -> str:
    return objects(control, "fake:Tagged", Name="indep-1")[0]["pid"]


def test_en33_changed_during_apply_stops_the_action(engine, control):
    assert_done(engine.run(PROGRAM))
    pid = _indep_pid(control)
    hook = lambda plan: control.control("mutate", pid=pid, patch={"Size": 7})  # noqa: E731
    result = engine.run(PROGRAM, size="2", settings={"_before_execute": hook})
    indep = by_address(result)["indep"]
    assert indep["status"] == "failed" and indep["error"]["class"] == "PreconditionFailed"
    assert "changed during apply" in indep["error"]["message"]
    assert objects(control, "fake:Tagged", Name="indep-1")[0]["properties"]["Size"] == 7  # not overwritten


def test_en33_foreign_change_only_retries_with_the_new_etag(engine, control):
    assert_done(engine.run(PROGRAM))
    obj = objects(control, "fake:Tagged", Name="indep-1")[0]
    tags = [*obj["properties"]["Tags"], {"Key": "owner", "Value": "someone-else"}]
    hook = lambda plan: control.control("mutate", pid=obj["pid"], patch={"Tags": tags})  # noqa: E731
    result = engine.run(PROGRAM, size="2", settings={"_before_execute": hook})
    assert_done(result)
    assert result["stats"]["precondition_retries"] == 1
    after = objects(control, "fake:Tagged", Name="indep-1")[0]["properties"]
    assert after["Size"] == 2
    assert {"Key": "owner", "Value": "someone-else"} in after["Tags"]


def test_en34_not_found_on_update_is_reported_and_not_recreated(engine, control):
    assert_done(engine.run(PROGRAM))
    seq = last_seq(control)
    control.control("fail", op="update", type="fake:Tagged", error="NotFound", times=1)
    result = engine.run(PROGRAM, size="2")
    indep = by_address(result)["indep"]
    assert indep["status"] == "failed" and indep["error"]["class"] == "NotFound"
    assert "deleted outside" in indep["error"]["message"]
    assert calls_since(control, seq, "create", "fake:Tagged") == []


# --------------------------------------------------------------------------- step 9 carry-over


def test_create_failing_retryably_on_a_non_idempotent_type_stays_open_for_recover(engine, control):
    """A create attempt failed with a class that may have made the object
    (`Transient`) on a create-then-tag type with nothing to find that object
    (no client token, natural key or derived identity): ◆ (simulation finding
    F5) it is not sent again — a second object could not be told from the
    first. The entry and the `creating` row stay for recover, the plan names
    a possible orphan; recover looks again (and lists the type's unowned
    objects created then), then the next apply creates it."""
    control.control("fail", op="create", type="fake:TaggedLate", error="Transient", times=1)
    result = engine.run(PROGRAM, case="late", settings={"max_attempts": 3, "retry_base": 0.01})
    late = by_address(result)["late"]
    assert late["status"] == "failed" and "stays open" in late["error"]["message"]
    assert "possible orphans" in late["error"]["message"]
    assert len(calls_since(control, 0, "create", "fake:TaggedLate")) == 1  # not sent again
    [entry] = engine.info()["open_journal"]
    assert (entry["address"], entry["op"], entry["status"]) == ("late", "create", "intent")
    assert entry["outcome"] == {"possible_orphan": True}
    assert engine.state()["late"]["data"]["status"] == "creating"
    [blocked] = engine.plan(PROGRAM, case="late")["summary"]["blocked"]
    assert blocked["address"] == "late" and "possible orphan" in blocked["message"]
    result = engine.run(PROGRAM, case="late")  # recovers first, then creates
    assert result["recovery"]["entries"][0]["resolution"] == "abandoned"
    assert_done(result)
    assert engine.info()["open_journal"] == []
    assert len(objects(control, "fake:TaggedLate", Description="late-1")) == 1


def test_create_of_an_unfindable_type_made_then_failed_is_a_reported_orphan(engine, control):
    """F5 (seed 326): the create made the object, then its answer failed
    (`Transient`): retried, it made a second one and the first stayed
    untagged, tracked by nothing, reported by nothing. Not sent again: the
    next apply's recover reports the object as a possible orphan (never
    deletes it), then creates."""
    control.control("fail", op="create", type="fake:TaggedLate", error="Transient", created=True, times=1)
    result = engine.run(PROGRAM, case="late")
    assert by_address(result)["late"]["status"] == "failed"
    [orphan] = objects(control, "fake:TaggedLate")
    result = engine.run(PROGRAM, case="late")
    [suspect] = result["recovery"]["orphan_suspects"]
    assert suspect["address"] == "late" and [c["pid"] for c in suspect["candidates"]] == [orphan["pid"]]
    assert_done(result)
    assert orphan["pid"] in {o["pid"] for o in objects(control, "fake:TaggedLate")}  # never deleted
    assert len(objects(control, "fake:TaggedLate")) == 2


@pytest.mark.parametrize("error", ["Forbidden", "Transient"])
def test_create_whose_tag_call_fails_keeps_the_object(engine, control, error):
    """F5 (seeds 459, 663): the create of a create-then-tag type made the
    object, then its tag call failed. The provider names the object in the
    error (`Error.identifier`, 05 § apply): it is kept, never created again.
    A definite error leaves the row without the markers, which the next plan
    writes; a retryable one has the next attempt tag it, in the same run."""
    control.control("fail", op="tag", type="fake:TaggedLate", error=error, times=1)
    result = engine.run(PROGRAM, case="late")
    [obj] = objects(control, "fake:TaggedLate")
    row = engine.state()["late"]["data"]
    assert row["pid"] == obj["pid"] and row["status"] == "live"
    assert engine.info()["open_journal"] == []
    if error == "Forbidden":
        assert by_address(result)["late"]["status"] == "failed"
        assert "buldoz:address" not in {t["Key"] for t in obj["properties"].get("Tags") or []}
        assert result["suspects"] == []  # markers missing on purpose: no normalizer gap reported
        assert_done(engine.run(PROGRAM, case="late"))  # the plan reverts the missing markers
        [obj] = objects(control, "fake:TaggedLate")
    else:
        assert_done(result)
        assert len(calls_since(control, 0, "create", "fake:TaggedLate")) == 1
    tags = {t["Key"]: t["Value"] for t in obj["properties"]["Tags"]}
    assert tags["buldoz:address"] == "late"
    assert engine.plan(PROGRAM, case="late")["actions"] == []


def test_create_failing_retryably_on_a_client_token_type_stays_open_for_recover(engine, control):
    """Same failure on a client-token type: a `Transient` answer does not say
    whether an earlier attempt made the object (the provider may fail before
    its token check), and the token is not a recover clue: the entry stays
    open too (review of 12-18, finding 3; it was closed `failed`, and an
    object made by a lost attempt was duplicated by the next run)."""
    control.control("fail", op="create", type="fake:Opaque", error="Transient", times=3)
    result = engine.run(PROGRAM, settings={"max_attempts": 3, "retry_base": 0.01})
    op = by_address(result)["op"]
    assert op["status"] == "failed" and "stays open" in op["error"]["message"]
    assert [(e["address"], e["op"]) for e in engine.info()["open_journal"]] == [("op", "create")]
    result = engine.run(PROGRAM)  # recovers first (nothing was made), then creates
    assert [e["resolution"] for e in result["recovery"]["entries"]] == ["abandoned"]
    assert_done(result)
    assert len(objects(control, "fake:Opaque", Payload="p")) == 1
