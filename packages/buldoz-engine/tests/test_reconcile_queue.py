"""The reconciler's queue and scheduler (17 § Queue and coalescing), its
triggers and their folding: in-memory and SQLite, fake clock (M6.1)."""

from __future__ import annotations

import pytest

from buldoz_engine.reconcile.clock import FakeClock
from buldoz_engine.reconcile.queue import DEDUP_WINDOW, open_queue
from buldoz_engine.reconcile.records import EnrollmentError, ReconcileConfig, make_enrollment
from buldoz_engine.reconcile.triggers import TriggerError, dedup_id, fold, make_trigger

STORE = "s" * 26


def trigger(stack: str = "app", kind: str = "source", **extra) -> dict:
    return make_trigger({"kind": kind, **extra}, store_id=STORE, stack=stack, at="2026-12-18T10:00:00Z")


@pytest.fixture(params=["memory", "sqlite"])
def queues(request, tmp_path):
    clock = FakeClock()
    url = "memory:" if request.param == "memory" else f"sqlite:{tmp_path / 'queue.db'}"
    queue, scheduler = open_queue(url, clock=clock)
    yield queue, scheduler, clock
    queue.close()


def test_group_batch_in_order_one_group_at_a_time(queues):
    queue, _, _ = queues
    for i in range(12):
        assert queue.send(trigger(revision=f"r{i}"))
    queue.send(trigger("web", revision="w1"))
    batch = queue.receive_group()
    assert [r.message["revision"] for r in batch] == [f"r{i}" for i in range(10)]  # at most 10, in order
    assert {r.group for r in batch} == {f"{STORE}/app"}
    # app's batch is in flight: its two later messages wait; web is delivered
    other = queue.receive_group()
    assert [r.message["revision"] for r in other] == ["w1"]
    assert queue.receive_group() == []
    queue.ack(r.receipt for r in batch)
    assert [r.message["revision"] for r in queue.receive_group()] == ["r10", "r11"]


def test_dedup_window(queues):
    queue, _, clock = queues
    t = trigger(revision="r1")
    assert queue.send(t) is not None
    assert queue.send({**t, "at": "2026-12-18T10:04:00Z"}) is None  # `at` is not part of the identity
    assert queue.send(trigger(revision="r2")) is not None
    clock.advance(DEDUP_WINDOW + 1)
    assert queue.send(t) is not None
    assert len(queue.messages()) == 3
    assert dedup_id(t) != dedup_id(trigger(kind="manual"))


def test_visibility_redelivery_and_extension(queues):
    queue, _, clock = queues
    queue.send(trigger(revision="r1"))
    first = queue.receive_group(visibility_timeout=60)
    assert first[0].receive_count == 1 and queue.receive_group() == []
    clock.advance(61)  # a crashed worker: redelivered after the visibility timeout
    again = queue.receive_group(visibility_timeout=60)
    assert again[0].receive_count == 2
    queue.ack([first[0].receipt])  # a superseded receipt deletes nothing
    assert len(queue.messages()) == 1
    queue.extend_visibility([again[0].receipt], 30)  # busy: back off
    clock.advance(29)
    assert queue.receive_group() == []
    clock.advance(2)
    third = queue.receive_group()
    queue.ack([third[0].receipt])
    assert queue.messages() == []


def test_scheduler_named_entries_replace_and_fire(queues):
    queue, scheduler, clock = queues
    now = clock()
    scheduler.at(now + 3600, trigger(kind="resync"), name="resync/app")
    scheduler.at(now + 1800, trigger(kind="resync"), name="resync/app")  # re-armed: replaces
    scheduler.at(now + 10, trigger("web", kind="manual"))
    assert [e["name"] for e in scheduler.entries()] == [None, "resync/app"]
    assert scheduler.fire_due(queue) == []
    clock.advance(10)
    assert [m["stack"] for m in scheduler.fire_due(queue)] == ["web"]
    clock.advance(1800)
    fired = scheduler.fire_due(queue)
    assert [m["kind"] for m in fired] == ["resync"] and scheduler.entries() == []
    assert sorted(m["message"]["stack"] for m in queue.messages()) == ["app", "web"]


def test_sqlite_queue_is_shared_between_handles(tmp_path):
    clock = FakeClock()
    url = f"sqlite:{tmp_path / 'q.db'}"
    a, _ = open_queue(url, clock=clock)
    b, _ = open_queue(url, clock=clock)
    a.send(trigger(revision="r1"))
    got = b.receive_group()
    assert len(got) == 1 and a.receive_group() == []  # in flight for every handle
    a.ack([got[0].receipt])
    assert b.messages() == []


def test_fold():
    folded = fold([trigger(revision="r1", pids=["p2"]), trigger(kind="drift_hint", pids=["p1", "p2"]),
                   trigger(kind="full_resync"), trigger(revision="r2", keys=["k"]), trigger(kind="manual")])
    assert folded.revision == "r2" and folded.pids == ["p1", "p2"] and folded.keys == ["k"]
    assert folded.refresh == "full" and folded.count == 5
    assert folded.label == "source,drift_hint,full_resync,manual"
    assert fold([trigger(kind="approved", plan_hash="sha256:x")]).not_acted[0]["kind"] == "approved"
    with pytest.raises(TriggerError):
        fold([trigger(), trigger("web")])
    with pytest.raises(TriggerError):
        trigger(kind="push")
    with pytest.raises(TriggerError):
        make_trigger({"kind": "manual", "store_id": "other"}, store_id=STORE, stack="app", at="")


def test_enrollment_and_config_checks():
    record = make_enrollment(stack="app", git="/repo", path="stacks/app", enrolled_at="t", enrolled_by="me")
    assert record["watch"] == ["stacks/app/**"] and record["lock"] == "repo"
    for bad in ({"path": "../x"}, {"lock": "managed"}, {"stack": "Bad Stack"}, {"ref": "a b"}):
        with pytest.raises(EnrollmentError):
            make_enrollment(**{"stack": "app", "git": "/repo", "enrolled_at": "t", "enrolled_by": "me", **bad})
    assert ReconcileConfig({}).unenforced(None) == []
    assert ReconcileConfig({"resync": "PT5M"}).resync == 300
    restrictive = ReconcileConfig({"sync": "manual", "prune": False, "gate": "true"})
    assert restrictive.unenforced({"self_heal": False}) == ['sync = "manual"', "prune = false", "self_heal = false",
                                                            "gate"]
    with pytest.raises(EnrollmentError):
        ReconcileConfig({"resync": "soon"})
    with pytest.raises(EnrollmentError):
        ReconcileConfig({"unknown": 1})
