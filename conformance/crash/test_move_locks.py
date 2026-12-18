"""MV-05 (ordered leases across stacks, release on conflict, --lock-timeout)
and MV-06 (fencing: a paused mover loses its leases to a recover) — 14 §
Locking. The engines run as their own processes (adapter.engine_process)."""

from __future__ import annotations

import json
import os
import socket
import time

import pytest
from moves.conftest import DST, SRC, Moves, assert_done, kill_group, tagged

from buldoz_store.api import Locked
from buldoz_store.sqlite import SQLiteStore

HOLDER = {"run_id": "test-holder", "host": socket.gethostname(), "pid": os.getpid()}
RELAXED = {"lease_ttl": 5.0, "lock_timeout": 60.0}


@pytest.fixture
def moves(tmp_path, fake_cloud, control) -> Moves:  # fake_cloud, control: crash/conftest.py
    return Moves(tmp_path, fake_cloud, control)


def result_of(proc, timeout: float = 120) -> tuple[int, dict]:
    out, err = proc.communicate(timeout=timeout)
    kill_group(proc)
    lines = out.decode().strip().splitlines()
    return proc.returncode, (json.loads(lines[-1]) if lines else {"stderr": err.decode()[-3000:]})


def test_mv05_opposite_moves_and_a_held_lease_do_not_deadlock(moves):
    assert_done(moves.run(SRC, {"resources": [tagged("x")]}))
    assert_done(moves.run(DST, {"resources": [tagged("y")]}))
    to_net = {"resources": [tagged("x2", object="mv-x", alias=[SRC, "x"])], "moved_out": [["y", SRC]]}
    to_legacy = {"resources": [tagged("y2", object="mv-y", alias=[DST, "y"])], "moved_out": [["x", DST]]}
    store = SQLiteStore.open(moves.store_path)
    try:
        held = store.acquire(DST, "y", "exclusive", HOLDER, 30.0)  # another apply of net holds y
        first = moves.start(DST, to_net, settings=RELAXED)
        second = moves.start(SRC, to_legacy, settings=RELAXED)
        # No hold-and-wait: while both runs wait on net/y, legacy is free again
        # between their attempts (each releases what it took on conflict).
        free = False
        deadline = time.monotonic() + 10
        while not free and time.monotonic() < deadline:
            try:
                probe = store.acquire(SRC, "", "exclusive", {**HOLDER, "run_id": "probe"}, 1.0)
                store.release(probe)
                free = True
            except Locked:
                time.sleep(0.01)
        assert free, "legacy stayed locked while the movers waited on net/y"
        assert first.poll() is None and second.poll() is None  # still waiting, not failed
        store.release(held)
    finally:
        store.close()
    code1, out1 = result_of(first)
    code2, out2 = result_of(second)
    assert (code1, code2) == (0, 0), (out1, out2)
    assert moves.row(DST, "x2")["status"] == "live" and moves.row(SRC, "x")["status"] == "gone"
    assert moves.row(SRC, "y2")["status"] == "live" and moves.row(DST, "y")["status"] == "gone"
    assert moves.open_entries(SRC) == [] and moves.open_entries(DST) == []


def test_mv05_lock_timeout_exits_5(moves):
    assert_done(moves.run(SRC, {"resources": [tagged("x")]}))
    moves.run(DST, {})
    store = SQLiteStore.open(moves.store_path)
    try:
        held = store.acquire(SRC, "", "exclusive", HOLDER, 60.0)
        proc = moves.start(DST, {"resources": [tagged("vpc", object="mv-x", alias=[SRC, "x"])]},
                           settings={"lease_ttl": 5.0, "lock_timeout": 0.5})
        code, out = result_of(proc)
        store.release(held)
    finally:
        store.close()
    assert (code, out.get("status")) == (5, "locked"), out
    assert moves.row(SRC, "x")["status"] == "live" and moves.row(DST, "vpc") is None


def test_mv06_paused_mover_is_fenced_out_by_recover(moves):
    assert_done(moves.run(SRC, {"resources": [tagged("x")]}))
    moves.run(DST, {})
    pid = moves.row(SRC, "x")["pid"]
    dest = {"resources": [tagged("vpc", object="mv-x", alias=[SRC, "x"])]}
    # lease_ttl 1.5 s, not less: on a loaded 2-vCPU runner a shorter lease lapses before
    # X4 is written and the mover aborts early; the 6 s pause still outlasts it.
    proc = moves.start(DST, dest, fault="store:renew_fail,pause:X4=6",
                       settings={"lease_ttl": 1.5, "lock_timeout": 30.0})
    try:
        deadline = time.monotonic() + 60
        while moves.row(DST, "vpc") is None:  # X4 written: the mover now sleeps, its leases lapse
            assert proc.poll() is None, result_of(proc)
            assert time.monotonic() < deadline, "X4 never reached"
            time.sleep(0.02)
        report = moves.recover(SRC, {}, settings={"lock_timeout": 30.0})
        assert report["status"] == "finished"
        assert [(e["op"], e["resolution"]) for e in report["entries"] + report["rows"]
                if e.get("op") == "move"] == [("move", "done")]
        code, out = result_of(proc)
    finally:
        kill_group(proc)
    # the mover's X5 write carried a fence older than the recover's: rejected
    assert code != 0, out
    [outcome] = [o for o in out["outcomes"].values() if o["kind"] == "move"]
    assert outcome["status"] == "failed" and outcome["error"]["code"] in ("StoreLeaseLost", "StoreConflict"), outcome
    assert moves.row(SRC, "x")["status"] == "gone" and moves.row(SRC, "x")["tombstone"]["reason"] == "moved"
    assert moves.row(DST, "vpc")["status"] == "live" and moves.row(DST, "vpc")["pid"] == pid
    assert moves.open_entries(SRC) == [] and moves.open_entries(DST) == []
    assert moves.plan(DST, dest)["actions"] == []
