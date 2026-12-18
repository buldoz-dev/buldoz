"""RC-01, RC-02, RC-21 (07 § RC; 17-reconciler.md, M6.1), and the iteration's
records: runs of kind `reconcile`, the status record, enrollment.

Iterations run as `bdz reconcile` processes; the suite feeds the queue and
fires the scheduler through their own interface (the SQLite implementation,
as it reads the store through the store's), with a fake clock where the
test needs time to pass."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import time

from buldoz_engine.reconcile.clock import FakeClock, iso
from buldoz_engine.reconcile.queue import DEDUP_WINDOW, SQLiteQueue, SQLiteScheduler, open_queue
from buldoz_engine.reconcile.triggers import make_trigger

MUTATIONS = {"create", "update", "delete", "tag", "untag"}


def store_id(rc) -> str:
    store = rc.open()
    try:
        return store.meta()[0]["store_id"]
    finally:
        store.close()


def trigger(rc, kind: str = "manual", stack: str = "app", **extra) -> dict:
    return make_trigger({"kind": kind, **extra}, store_id=store_id(rc), stack=stack, at=iso(time.time()))


def size(rc, stack: str = "app") -> int:
    return rc.rows(stack)["thing"]["data"]["applied_inputs"]["Size"]


# --------------------------------------------------------------------------- RC-01


def from_queue(rc, queue_path, *extra: str):
    """One `bdz reconcile` worker invocation on the SQLite queue (the Fargate entrypoint's shape)."""
    return rc.bdz("reconcile", "--once", "--trigger-from-queue", "--queue", f"sqlite:{queue_path}", "--json", *extra)


def reconcile_event(proc) -> dict:
    found = [e for e in proc.events if e["event"] == "reconcile"]
    assert found, (proc.stdout, proc.stderr)
    return found[0]


def test_rc01_coalescing_one_iteration_one_run_newest_revision(rc):
    revisions = [rc.repo.commit(v=v) for v in range(1, 6)]
    rc.enroll()
    queue_path = rc.tmp / "queue.db"
    queue = SQLiteQueue(queue_path)
    for revision in revisions:
        assert queue.send(trigger(rc, "source", revision=revision)) is not None

    before = time.time()
    done = from_queue(rc, queue_path)
    assert done.returncode == 0, done.stderr
    event = reconcile_event(done)
    assert event["outcome"] == "finished" and event["revision"] == revisions[-1]
    assert event["trigger"]["messages"] == 5  # the five messages, one group batch, one iteration
    assert queue.messages() == []  # acked: the iteration reached a recorded outcome

    runs = rc.runs("app")
    assert len(runs) == 1  # one iteration, one run
    run = runs[0]
    assert run["run_id"] == event["run_id"] and run["status"] == "finished"
    assert run["source_revision"] == revisions[-1]
    assert run["trigger"] == {"kinds": ["source"], "revision": revisions[-1], "keys": [], "pids": [],
                              "refresh": "full", "messages": 5}  # first iteration: full refresh
    assert run["lock_hash"] and run["ir_hash"]
    assert size(rc) == 5  # r5's program, applied once

    status = rc.status()
    assert status["sync"] == "Synced"
    assert status["desired_revision"] == status["applied_revision"] == revisions[-1]
    assert status["last_iteration"]["run_id"] == run["run_id"]
    assert status["last_iteration"]["trigger"] == "source"
    assert status["lock_hash"] == run["lock_hash"]

    # the queue's scheduler holds one `resync` for the stack, armed by the iteration (resync PT1H)
    entries = SQLiteScheduler(queue_path).entries()
    assert [(e["name"], e["message"]["kind"]) for e in entries] == [("resync/app", "resync")]
    assert iso(entries[0]["at"]) == status["next_resync"]
    assert before + 3600 - 1 <= entries[0]["at"] <= time.time() + 3600


def test_rc01_identical_triggers_within_the_window_are_one_message(rc, tmp_path):
    for url in ("memory:", f"sqlite:{tmp_path / 'queue.db'}"):
        clock = FakeClock()
        queue, _ = open_queue(url, clock=clock)
        same = trigger(rc, "source", revision="r5")
        assert queue.send(same) is not None
        clock.advance(DEDUP_WINDOW - 1)
        assert queue.send({**same, "at": iso(clock())}) is None  # `at` is not part of its identity
        assert len(queue.messages()) == 1
        queue.ack([queue.receive_group()[0].receipt])
        assert queue.send(same) is None  # within the window even once delivered and deleted (as SQS)
        clock.advance(2)
        assert queue.send(same) is not None  # outside the window: a new message
        assert queue.send(trigger(rc, "source", revision="r6")) is not None
        assert len(queue.messages()) == 2
        queue.close()


def test_rc01_resync_from_the_scheduler_iterates_with_an_empty_plan(rc):
    revision = rc.repo.commit(v=2)
    rc.enroll()
    queue_path = rc.tmp / "queue.db"
    first = rc.bdz("reconcile", "-s", "app", "--once", "--queue", f"sqlite:{queue_path}", "--json")
    assert first.returncode == 0, first.stderr
    assert reconcile_event(from_queue(rc, queue_path))["outcome"] == "idle"  # nothing due yet

    # an hour later (the scheduler's fake clock): the resync is due
    later = SQLiteScheduler(queue_path, clock=lambda: time.time() + 3601)
    assert [m["kind"] for m in later.fire_due(SQLiteQueue(queue_path))] == ["resync"]
    second = from_queue(rc, queue_path)
    assert second.returncode == 0, second.stderr
    event = reconcile_event(second)
    assert event["outcome"] == "finished" and event["actions"] == []

    runs = rc.runs("app")
    assert [r["trigger"]["kinds"] for r in runs] == [["manual"], ["resync"]]
    assert runs[1]["trigger"]["refresh"] == "auto"  # the last full refresh is recent (full_resync PT24H)
    assert runs[1]["summary"]["plan_hash"] == event["plan_hash"] and "plan_hash" not in runs[1]
    assert rc.status()["applied_revision"] == revision
    assert len(SQLiteScheduler(queue_path).entries()) == 1  # re-armed, not accumulated


# --------------------------------------------------------------------------- RC-02


def _lease_held(store_path, stack: str) -> bool:
    db = sqlite3.connect(store_path)
    try:
        row = db.execute("SELECT leases FROM leases WHERE stack = ?", (stack,)).fetchone()
    finally:
        db.close()
    return bool(row and json.loads(row[0]))


def test_rc02_per_stack_serialization_busy_leaves_messages(rc):
    rc.repo.commit(v=3)
    rc.enroll("app")
    rc.enroll("web")
    queues = {name: rc.tmp / f"{name}.db" for name in ("a", "b", "c")}
    # queue grouping bypassed: each worker has its own queue, two of them hold a trigger for app
    for name, stack in (("a", "app"), ("b", "app"), ("c", "web")):
        queue = SQLiteQueue(queues[name])
        queue.send(trigger(rc, "manual", stack=stack))
        queue.close()

    def worker(name: str, *extra: str) -> list[str]:
        return rc.bdz_command("reconcile", "--once", "--trigger-from-queue", "--queue", f"sqlite:{queues[name]}",
                              "--json", *extra)

    a = subprocess.Popen(worker("a"), cwd=rc.tmp, env=rc.env({"BULDOZ_TEST_FAULTS": "1",
                                                               "BULDOZ_FAULT": "pause:K2=8"}),
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 60
        while not _lease_held(rc.store_path, "app"):  # worker a holds app's lease (paused at K2)
            assert a.poll() is None, a.communicate()
            assert time.monotonic() < deadline
            time.sleep(0.05)
        b = subprocess.run(worker("b", "--lock-timeout", "PT0S"), cwd=rc.tmp, env=rc.env(), capture_output=True,
                           text=True, timeout=120)
        c = subprocess.run(worker("c"), cwd=rc.tmp, env=rc.env(), capture_output=True, text=True, timeout=120)
        assert a.poll() is None, "worker a ended before b and c ran: the pause at K2 was too short"
        stdout, stderr = a.communicate(timeout=120)
    finally:
        if a.poll() is None:
            a.kill()
    assert b.returncode == 5, b.stderr  # busy
    busy = [json.loads(line) for line in b.stdout.splitlines() if line.strip()]
    assert [e for e in busy if e["event"] == "reconcile"][0]["outcome"] == "busy"
    left = SQLiteQueue(queues["b"]).messages()
    assert len(left) == 1 and left[0]["in_flight"] and left[0]["receive_count"] == 1  # left, backing off
    assert c.returncode == 0, c.stderr  # another stack ran while app's lease was held
    assert a.returncode == 0, stderr
    for name in ("a", "c"):
        assert SQLiteQueue(queues[name]).messages() == []

    app_runs, web_runs = rc.runs("app"), rc.runs("web")
    assert len(app_runs) == 1 and len(web_runs) == 1  # b made no run
    assert size(rc, "app") == 3 and size(rc, "web") == 3


# --------------------------------------------------------------------------- RC-21


def _store_bytes(rc) -> str:
    return hashlib.sha256(rc.store_path.read_bytes()).hexdigest()


def _store_dump(rc) -> list[str]:
    db = sqlite3.connect(rc.store_path)
    try:
        return list(db.iterdump())
    finally:
        db.close()


def test_rc21_dry_run_writes_nothing_and_makes_no_mutating_call(rc, control):  # noqa: F811 - fixture
    first = rc.repo.commit(v=1)
    enrolled = rc.bdz("reconcile", "enroll", "-s", "app", "--source", str(rc.repo.root), "--json")
    assert enrolled.returncode == 0, enrolled.stderr
    applied = rc.bdz("reconcile", "-s", "app", "--once", "--json")
    assert applied.returncode == 0, applied.stderr
    second = rc.repo.commit(v=2)

    before_bytes, before_dump = _store_bytes(rc), _store_dump(rc)
    seq = (control.control("calls") or [{"seq": 0}])[-1]["seq"]
    dry = rc.bdz("reconcile", "-s", "app", "--once", "--dry-run", "--json")
    assert dry.returncode == 0, dry.stderr
    event = [e for e in dry.events if e["event"] == "reconcile"][0]
    assert event["outcome"] == "dry_run" and event["revision"] == second
    assert [(a["kind"], a["address"]) for a in event["actions"]] == [("update", "thing")]
    assert event["holds"] == [] and event["gate"]["result"] is None  # no policy before M6.2
    assert event["run_id"] is None
    assert _store_dump(rc) == before_dump and _store_bytes(rc) == before_bytes  # byte for byte
    assert [c for c in control.control("calls", since=seq) if c["op"] in MUTATIONS] == []

    status = rc.bdz("reconcile", "status", "-s", "app", "--json")
    record = [e for e in status.events if e["event"] == "reconcile_status"][0]["stacks"][0]["status"]
    assert record["applied_revision"] == first and record["sync"] == "Synced"

    real = rc.bdz("reconcile", "-s", "app", "--once", "--json")
    assert real.returncode == 0, real.stderr
    assert size(rc) == 2 and rc.status()["applied_revision"] == second


# --------------------------------------------------------------------------- records, errors


def test_errors_are_recorded_and_acked(rc):
    """R4 errors (a program that fails, a policy M6.1 cannot enforce) end the
    iteration in `Error`: one failed run, status `Error` with the message,
    messages acked; nothing applied. A stack that is not enrolled is refused."""
    rc.repo.commit(v=1, program="raise SystemExit('broken program')\n")
    rc.enroll()
    queue_path = rc.tmp / "queue.db"
    SQLiteQueue(queue_path).send(trigger(rc, "manual"))
    broken = from_queue(rc, queue_path)
    assert broken.returncode == 1 and reconcile_event(broken)["outcome"] == "error"
    assert SQLiteQueue(queue_path).messages() == []  # a recorded outcome: acked

    rc.repo.commit(v=1, extra='[reconcile]\nprune = false\n')
    gated = rc.bdz("reconcile", "-s", "app", "--once", "--trigger", '{"kind": "source"}', "--json")
    assert gated.returncode == 1 and "prune = false" in reconcile_event(gated)["message"]
    lone = rc.bdz("reconcile", "-s", "nobody", "--once", "--json")
    assert lone.returncode == 1 and reconcile_event(lone)["outcome"] == "not_enrolled"

    runs = rc.runs("app")
    assert [r["status"] for r in runs] == ["failed", "failed"]
    assert "prune = false" in runs[1]["summary"]["error"]
    status = rc.status()
    assert status["sync"] == "Error" and status["failures"]["count"] == 2
    assert "prune = false" in status["last_iteration"]["message"]
    assert rc.rows() == {}  # nothing applied
    assert rc.runs("nobody") == [] and rc.status("nobody") is None


def test_enroll_status_unenroll_cli(rc):
    rc.repo.commit(v=1, path="stacks/app")
    enrolled = rc.bdz("reconcile", "enroll", "-s", "app", "--source", str(rc.repo.root), "--path", "stacks/app",
                      "--watch", "stacks/app/**", "--watch", "lib/**", "--json")
    assert enrolled.returncode == 0, enrolled.stderr
    record = [e for e in enrolled.events if e["event"] == "enrolled"][0]["enrollment"]
    assert record["source"] == {"git": str(rc.repo.root), "ref": "main", "path": "stacks/app", "credentials": None}
    assert record["watch"] == ["stacks/app/**", "lib/**"] and record["lock"] == "repo"
    assert record["enrolled_by"].startswith("local:")
    listed = rc.bdz("reconcile", "status", "--json")
    stacks = [e for e in listed.events if e["event"] == "reconcile_status"][0]["stacks"]
    assert stacks == [{"stack": "app", "enrolled": True, "status": None}]  # enrolled, no iteration yet
    once = rc.bdz("reconcile", "-s", "app", "--once")
    assert once.returncode == 0, once.stderr
    assert "Reconciled app" in once.stdout
    assert rc.bdz("reconcile", "--once").returncode == 1  # -s needed
    managed = rc.bdz("reconcile", "enroll", "-s", "web", "--source", str(rc.repo.root), "--lock", "managed")
    assert managed.returncode == 1 and "M6.5" in managed.stderr
    assert rc.bdz("reconcile", "unenroll", "-s", "app").returncode == 0
    assert rc.bdz("reconcile", "unenroll", "-s", "app").returncode == 1
    assert rc.status() is None and rc.rows()["thing"]  # the stack's state is untouched
    refused = rc.bdz("reconcile", "-s", "app", "--once")
    assert refused.returncode == 1 and "not enrolled" in refused.stderr
