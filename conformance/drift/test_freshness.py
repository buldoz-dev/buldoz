"""EN-40, EN-41, EN-42, DR-05, DR-06 (step 11): which observations a plan
reads, which it serves from the cache, and what an incomplete read means."""

from __future__ import annotations

import time

from drift.conftest import OBSERVING, assert_done, kinds

BULK_OWNER = {"fake:Tagged", "fake:Parent", "fake:Secretive"}


def observe_calls(drift, since: int, type_name: str) -> list[dict]:
    return drift.calls(since, {"list", "read"}, type_name)


# --------------------------------------------------------------------------- EN-40


def test_en40_bulk_refresh_is_one_call_per_type(drift):
    counts = {}
    for n in (1, 6):
        assert_done(drift.run(n=n))
        seq = drift.seq()
        assert drift.plan(n=n)["actions"] == []
        calls = observe_calls(drift, seq, "fake:Tagged")
        assert {c["op"] for c in calls} == {"list"}  # never one read per resource
        counts[n] = len(calls)
    assert counts[1] == counts[6] == 1


# --------------------------------------------------------------------------- EN-41 / DR-05


def test_en41_fresh_rows_are_not_read_stale_ones_are(drift):
    assert_done(drift.run())
    seq = drift.seq()
    plan = drift.plan()
    assert plan["actions"] == []
    # types without an owner list: served from the cache while fresh
    assert observe_calls(drift, seq, "fake:Single") == []
    assert observe_calls(drift, seq, "fake:Opaque") == []
    # ... and recorded as such: no action, so no precondition; the read types are read every plan
    for type_name in BULK_OWNER:
        assert len(observe_calls(drift, seq, type_name)) == 1, type_name

    # max_age 0: everything is stale
    seq = drift.seq()
    assert drift.plan(settings={"refresh": {"max_age": 0}})["actions"] == []
    assert [c["op"] for c in observe_calls(drift, seq, "fake:Single")] == ["read"]
    assert [c["op"] for c in observe_calls(drift, seq, "fake:Opaque")] == ["list"]

    # per-type threshold (13 [refresh.types])
    seq = drift.seq()
    drift.plan(settings={"refresh": {"max_age": "PT1H", "types": {"fake:Single": {"max_age": "PT0S"}}}})
    assert len(observe_calls(drift, seq, "fake:Single")) == 1
    assert observe_calls(drift, seq, "fake:Opaque") == []


def _next_second() -> None:
    time.sleep(1.05 - time.time() % 1)


def test_en41_event_invalidation_forces_a_read(drift):
    assert_done(drift.run())  # the first apply initialises the event cursor
    drift.mutate("single", Value="out-of-band")
    seq = drift.seq()
    plan = drift.plan()
    assert [c["op"] for c in observe_calls(drift, seq, "fake:Single")] == ["read"]
    assert observe_calls(drift, seq, "fake:Opaque") == []  # no event for it
    assert kinds(plan) == {"single": "revert"}
    [action] = plan["actions"]
    assert plan["preconditions"]["observed"]["single"]["via"] == "read"
    assert action["diff"][0]["observed"] == "out-of-band"

    # a plan writes nothing: the event is still there next time
    seq = drift.seq()
    assert kinds(drift.plan()) == {"single": "revert"}
    assert len(observe_calls(drift, seq, "fake:Single")) == 1

    # observed_at has seconds precision and an event in the same second
    # invalidates (conservative, 09 § Freshness): let the apply's re-read
    # land in a later second than the event, or this races on fast runners
    _next_second()
    assert_done(drift.run())
    assert drift.obj("single")["properties"]["Value"] == "v1"
    seq = drift.seq()
    assert drift.plan()["actions"] == []  # observed_at after the event: fresh again
    assert observe_calls(drift, seq, "fake:Single") == []


def test_en41_expired_event_history_makes_every_row_stale(drift):
    assert_done(drift.run())
    drift.control.control("events_expire")
    seq = drift.seq()
    assert drift.plan()["actions"] == []
    assert len(observe_calls(drift, seq, "fake:Single")) == 1
    assert len(observe_calls(drift, seq, "fake:Opaque")) == 1


def test_dr05_auto_reads_bulk_per_type_and_non_bulk_past_max_age(drift):
    assert_done(drift.run(n=3))
    seq = drift.seq()
    drift.plan(n=3)
    per_type = {}
    for call in drift.calls(seq, {"list", "read"}):
        per_type.setdefault(call["type"], []).append(call["op"])
    # owner-listed types: one list each (Rule children: one children_of list per parent)
    assert per_type.pop("fake:Tagged") == ["list"]
    assert per_type.pop("fake:Parent") == ["list"]
    assert per_type.pop("fake:Secretive") == ["list"]
    assert per_type.pop("fake:Rule") == ["list"]
    assert per_type == {}, per_type  # Single, Opaque: fresh, from the cache

    # full: every row read, cache ignored
    seq = drift.seq()
    drift.plan(n=3, refresh="full")
    assert len(observe_calls(drift, seq, "fake:Single")) == 1
    assert len(observe_calls(drift, seq, "fake:Opaque")) == 1


# --------------------------------------------------------------------------- DR-06


def test_dr06_refresh_none_makes_no_observation_call(drift):
    assert_done(drift.run())
    drift.mutate("app", Size=9)  # invisible from the cache
    seq = drift.seq()
    plan = drift.plan(refresh="none")
    assert drift.calls(seq, OBSERVING) == []
    assert plan["actions"] == []
    assert plan["refresh"] == "none"
    refused = drift.plan(refresh="none", strict=True)
    assert refused["status"] == "refused" and "--refresh=none" in refused["message"]
    status, out, _ = drift.command("plan", refresh="none", strict=True)
    assert status == 1 and out["status"] == "refused"
    # the cache is what `none` shows: after the default plan sees the drift, `none` still does not
    assert kinds(drift.plan()) == {"app": "revert"}
    assert drift.plan(refresh="none")["actions"] == []


# --------------------------------------------------------------------------- EN-42


def test_en42_partial_observation_concludes_no_absence(drift):
    # one attempt per read: a retryable class is read again otherwise (EN-55)
    once = {"max_attempts": 1}
    assert_done(drift.run())
    drift.control.control("delete", pid=drift.state()["app"]["data"]["pid"])
    drift.control.control("delete", pid=drift.state()["single"]["data"]["pid"])
    # the owner list and the by-id list of Tagged fail; Single's read fails
    drift.control.control("fail", op="list", type="fake:Tagged", error="Transient", times=2)
    drift.control.control("fail", op="read", type="fake:Single", error="Transient")
    plan = drift.plan(refresh="full", settings=once)
    assert "app" not in kinds(plan) and "single" not in kinds(plan)  # no "deleted outside"
    warnings = [w["message"] for w in plan["summary"]["warnings"]]
    assert any("fake:Tagged" in w and "incomplete" in w for w in warnings), warnings
    assert any("fake:Single" in w for w in warnings), warnings

    drift.control.control("fail", op="list", type="fake:Tagged", error="Transient", times=2)
    refused = drift.plan(strict=True, settings=once)
    assert refused["status"] == "refused" and "incomplete observation" in refused["message"]

    # complete reads: both are deleted outside
    plan = drift.plan(refresh="full")
    assert {a: (k["kind"], k["reason"]) for a, k in ((x["address"], x) for x in plan["actions"])} == {
        "app": ("create", "deleted outside"), "single": ("create", "deleted outside")}
