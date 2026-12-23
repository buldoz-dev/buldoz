"""ST-* (07-conformance.md § C): the state store contract of 04-state-store.md,
driven only through store-rpc (store_client.py)."""

from __future__ import annotations

import random
import re
import threading
import time
from pathlib import Path

import pytest

from store_client import RpcError

PROTOCOL = Path(__file__).resolve().parents[2] / "packages" / "buldoz-store" / "src" / "buldoz_store" / "PROTOCOL.md"

STACK = "demo"
TTL = 60.0


def holder(run_id: str) -> dict:
    return {"run_id": run_id, "host": "test", "pid": 1}


def run(run_id: str, *, plan_hash: str | None = None, stack: str = STACK) -> dict:
    out = {"run_id": run_id, "stack": stack, "kind": "apply", "status": "running"}
    if plan_hash:
        out["plan_hash"] = plan_hash
    return out


def row(pid: str = "fake/x", status: str = "live", **extra) -> dict:
    return {"pid": pid, "status": status, **extra}


def entry(run_id: str, seq: int, address: str, status: str = "intent", op: str = "create") -> dict:
    return {"run_id": run_id, "seq": seq, "stack": STACK, "address": address, "op": op, "status": status}


def code_of(call, *args, **kwargs) -> str:
    with pytest.raises(RpcError) as info:
        call(*args, **kwargs)
    return info.value.code


# --------------------------------------------------------------------------- ST-01


def test_st01_init_open_auto_init(spawn):
    p = spawn()
    assert code_of(p.call, "open") == "NotFound"  # empty store, no auto_init
    q = spawn()
    assert code_of(q.call, "get_resource", stack=STACK, address="a") == "NotFound"  # lazy open fails too

    init = spawn()
    store_id = init.call("init")["store_id"]
    assert re.fullmatch(r"[a-z2-7]{26}", store_id), store_id  # 03 § meta: base32 lowercase, 26 chars
    assert code_of(init.call, "init") == "Conflict"

    reopened = spawn()
    assert reopened.call("open")["store_id"] == store_id
    assert reopened.call("meta")["meta"]["store_id"] == store_id


def test_st01_auto_init(spawn):
    p = spawn()
    store_id = p.call("open", auto_init=True)["store_id"]
    assert spawn().call("meta")["meta"]["store_id"] == store_id


def test_st01_concurrent_first_use_opens_one_store(spawn):
    """Several processes auto-initialising an empty store at once: one
    creates it, the others open it (not "already initialized")."""
    procs = [spawn() for _ in range(8)]
    results = _concurrently(procs, lambda i, p: p.call("open", auto_init=True)["store_id"])
    assert all(status == "ok" for status, _ in results), results
    assert len({store_id for _, store_id in results}) == 1


# --------------------------------------------------------------------------- ST-02, content_version


def test_st02_stale_cas_conflicts_and_leaves_row_unchanged(store):
    p = store()
    r1 = p.call("put_resource", stack=STACK, address="a", data=row(), expected_version=None, fence=0)
    assert r1["row_version"] == 1
    r2 = p.call("put_resource", stack=STACK, address="a", data=row(note="two"), expected_version=1, fence=0)
    assert r2["row_version"] == 2
    assert code_of(p.call, "put_resource", stack=STACK, address="a", data=row(note="stale"),
                   expected_version=1, fence=0) == "Conflict"
    assert code_of(p.call, "put_resource", stack=STACK, address="a", data=row(note="create"),
                   expected_version=None, fence=0) == "Conflict"
    current = p.call("get_resource", stack=STACK, address="a")
    assert current["row_version"] == 2 and current["data"]["note"] == "two"


def test_observation_only_writes_keep_content_version(store):
    """03 § resources: plans pin content_version, so refresh must not bump it."""
    p = store()
    r = p.call("put_resource", stack=STACK, address="a", data=row(), expected_version=None, fence=0)
    assert (r["row_version"], r["content_version"]) == (1, 1)
    r = p.call("put_resource", stack=STACK, address="a", data=row(observed={"x": 1}),
               expected_version=1, fence=0, observation_only=True)
    assert (r["row_version"], r["content_version"]) == (2, 1)
    r = p.call("put_resource", stack=STACK, address="a", data=row(note="applied"), expected_version=2, fence=0)
    assert (r["row_version"], r["content_version"]) == (3, 2)


# --------------------------------------------------------------------------- ST-03, ST-04


def _concurrently(workers: list, fn) -> list:
    barrier = threading.Barrier(len(workers))
    results: list = [None] * len(workers)

    def body(i, worker):
        barrier.wait()
        try:
            results[i] = ("ok", fn(i, worker))
        except RpcError as exc:
            results[i] = ("error", exc.code)

    threads = [threading.Thread(target=body, args=(i, w)) for i, w in enumerate(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    return results


def test_st03_concurrent_creates_exactly_one_wins(store):
    procs = [store() for _ in range(2)]
    for p in procs:
        p.call("list_stacks")  # open before the race
    results = _concurrently(
        procs,
        lambda i, p: p.call("put_resource", stack=STACK, address="same", data=row(by=i),
                            expected_version=None, fence=0),
    )
    assert sorted(r[0] for r in results) == ["error", "ok"]
    assert [r[1] for r in results if r[0] == "error"] == ["Conflict"]


def test_st04_concurrent_writers_on_distinct_rows_all_succeed(store):
    """SQLite analogue of ST-04: 20 processes, each owning a subtree, 5 CAS
    updates each; no lost update."""
    procs = [store() for _ in range(20)]

    def work(i, p):
        lease = p.call("acquire", stack=STACK, subtree=f"w{i}", mode="exclusive", holder=holder(f"r{i}"))
        version = None
        for n in range(5):
            version = p.call("put_resource", stack=STACK, address=f"w{i}/row", data=row(pid=f"fake/{i}", n=n),
                             expected_version=version, fence=lease["fence"])["row_version"]
        p.call("release", lease=lease)
        return version

    results = _concurrently(procs, work)
    assert results == [("ok", 5)] * 20
    rows = {r["address"]: r for r in procs[0].call("list_resources", stack=STACK)}
    assert all(rows[f"w{i}/row"]["data"]["n"] == 4 for i in range(20))


def _same_shard_addresses(prefix: str, count: int, shards: int = 16) -> list[str]:
    """Addresses that the S3 layout puts in one shard (sha256(address)[0] mod S, 04 § S3 layout)."""
    import hashlib

    out, n = [], 0
    while len(out) < count:
        address = f"{prefix}{n}"
        if hashlib.sha256(address.encode()).digest()[0] % shards == 0:
            out.append(address)
        n += 1
    return out


def test_st04_s3_same_shard_writers_all_succeed(store, store_kind):
    """ST-04 (S3): concurrent writers on distinct rows of the *same* shard all
    succeed through generation retries; no lost update."""
    if store_kind != "s3":
        pytest.skip("S3 layout only")
    procs = [store() for _ in range(12)]
    plan = {i: _same_shard_addresses(f"w{i}/k", 3) for i in range(len(procs))}

    def work(i, p):
        lease = p.call("acquire", stack=STACK, subtree=f"w{i}", mode="exclusive", holder=holder(f"r{i}"))
        for address in plan[i]:
            version = None
            for n in range(3):
                version = p.call("put_resource", stack=STACK, address=address, data=row(n=n),
                                 expected_version=version, fence=lease["fence"])["row_version"]
        return "ok"

    assert all(r == ("ok", "ok") for r in _concurrently(procs, work))
    rows = {r["address"]: r for r in procs[0].call("list_resources", stack=STACK)}
    for addresses in plan.values():
        for address in addresses:
            assert rows[address]["row_version"] == 3 and rows[address]["data"]["n"] == 2


# --------------------------------------------------------------------------- ST-05


def test_st05_find_by_pid_and_verify(store):
    p = store()
    p.call("_test.raw_put_resource", stack="a", address="x", data=row(pid="fake/dup"))
    p.call("_test.raw_put_resource", stack="b", address="y", data=row(pid="fake/dup"))
    found = p.call("find_by_pid", pid="fake/dup")
    assert sorted((r["stack"], r["address"]) for r in found) == [("a", "x"), ("b", "y")]
    findings = p.call("verify")
    assert {f["code"] for f in findings} == {"duplicate_pid"}  # one finding per pid or per row: both fine


def test_st05_moving_row_and_its_destination_are_not_corrupt(store):
    p = store()
    p.call("begin_run", run=run("01J0000000000000000000MOVE", stack="dst"))
    p.call("append_journal", entry={**entry("01J0000000000000000000MOVE", 1, "net/vpc", op="move"), "stack": "dst"},
           fence=0)
    move = {"to_stack": "dst", "to_address": "net/vpc", "run_id": "01J0000000000000000000MOVE", "seq": 1}
    p.call("_test.raw_put_resource", stack="src", address="vpc", data=row(pid="fake/vpc", status="moving", move=move))
    p.call("_test.raw_put_resource", stack="dst", address="net/vpc", data=row(pid="fake/vpc"))
    assert len(p.call("find_by_pid", pid="fake/vpc")) == 2
    assert p.call("verify") == []


def test_st05_open_entries_of_a_failed_run_are_not_corrupt(store):
    """Simulation finding F1: an aborted run (store consistency error, lease
    lost) or a create whose outcome is unknown ends ``failed`` with entries
    left open for recover (03 § Write protocol) — not corruption. A run that
    ended ``finished`` with an open entry still is."""
    p = store()
    for rid, status in (("01J0000000000000000000FAIL", "failed"), ("01J0000000000000000000DONE", "finished")):
        p.call("begin_run", run=run(rid))
        p.call("append_journal", entry=entry(rid, 1, f"res-{status}"), fence=0)
        p.call("end_run", run_id=rid, status=status, summary={})
    findings = p.call("verify")
    assert [(f["code"], f["address"]) for f in findings] == [("open_entry_of_finished_run", "res-finished")]


def test_tombstones_and_find_by_pid_include_gone(store):
    p = store()
    p.call("_test.raw_put_resource", stack="a", address="old", data=row(pid="fake/t", status="gone"))
    p.call("_test.raw_put_resource", stack="b", address="new", data=row(pid="fake/t"))
    assert [r["stack"] for r in p.call("find_by_pid", pid="fake/t")] == ["b"]
    assert len(p.call("find_by_pid", pid="fake/t", include_gone=True)) == 2
    assert p.call("verify") == []  # a tombstone and a live row may share a pid


# --------------------------------------------------------------------------- ST-06, ST-07


def test_st06_journal_seq_reuse_and_transitions(store):
    p = store()
    rid = "01J0000000000000000000RUN1"
    p.call("begin_run", run=run(rid))
    assert p.call("append_journal", entry=entry(rid, 1, "a"), fence=0)["version"] == 1
    assert code_of(p.call, "append_journal", entry=entry(rid, 1, "b"), fence=0) == "Conflict"

    v = p.call("update_journal", run_id=rid, seq=1, patch={"status": "pending", "lro_token": "t1"},
               expected_version=1, fence=0)["version"]
    v = p.call("update_journal", run_id=rid, seq=1, patch={"status": "pending", "identifier": {"id": "i"}},
               expected_version=v, fence=0)["version"]  # pending may be re-patched
    assert code_of(p.call, "update_journal", run_id=rid, seq=1, patch={"status": "intent"},
                   expected_version=v, fence=0) == "IllegalTransition"
    assert code_of(p.call, "update_journal", run_id=rid, seq=1, patch={"status": "done"},
                   expected_version=v - 1, fence=0) == "Conflict"
    v = p.call("update_journal", run_id=rid, seq=1, patch={"status": "done"}, expected_version=v, fence=0)["version"]
    assert code_of(p.call, "update_journal", run_id=rid, seq=1, patch={"status": "pending"},
                   expected_version=v, fence=0) == "IllegalTransition"
    got = p.call("get_journal", run_id=rid, seq=1)
    assert got["entry"]["status"] == "done" and got["entry"]["lro_token"] == "t1" and got["version"] == v


def test_st06_append_on_interrupted_run_is_lease_lost(store):
    p = store()
    rid = "01J0000000000000000000RUN2"
    p.call("begin_run", run=run(rid))
    p.call("end_run", run_id=rid, status="interrupted", summary={})
    assert code_of(p.call, "append_journal", entry=entry(rid, 1, "a"), fence=0) == "LeaseLost"


def test_st06_recover_closes_entries_of_an_interrupted_run(store):
    # 04 § Fences in the data: update_journal is fenced through the writer's run.
    p = store()
    old, rec = "01J0000000000000000000RUN3", "01J0000000000000000000RUN4"
    p.call("begin_run", run=run(old))
    v = p.call("append_journal", entry=entry(old, 1, "a"), fence=0)["version"]
    p.call("end_run", run_id=old, status="interrupted", summary={})
    assert code_of(p.call, "update_journal", run_id=old, seq=1, patch={"status": "done"},
                   expected_version=v, fence=0) == "LeaseLost"
    p.call("begin_run", run=run(rec))
    p.call("update_journal", run_id=old, seq=1, patch={"status": "abandoned"}, expected_version=v, fence=0,
           writer_run=rec)
    assert p.call("get_journal", run_id=old, seq=1)["entry"]["status"] == "abandoned"


def test_st07_open_journal_order_and_filter(store):
    p = store()
    old, new = "01J0000000000000000000AAAA", "01J0000000000000000000BBBB"
    for rid in (new, old):  # appended out of order on purpose
        p.call("begin_run", run=run(rid))
    p.call("append_journal", entry=entry(new, 2, "other/c"), fence=0)
    p.call("append_journal", entry=entry(new, 1, "net/b", status="pending"), fence=0)
    p.call("append_journal", entry=entry(old, 2, "net/a2"), fence=0)
    p.call("update_journal", run_id=old, seq=2, patch={"status": "done"}, expected_version=1, fence=0)
    p.call("append_journal", entry=entry(old, 1, "net/a"), fence=0)

    order = [(e["run_id"], e["seq"]) for e in p.call("open_journal", stack=STACK)]
    assert order == [(old, 1), (new, 1), (new, 2)]
    under_net = [(e["run_id"], e["seq"]) for e in p.call("open_journal", stack=STACK, subtree="net")]
    assert under_net == [(old, 1), (new, 1)]
    assert p.call("open_journal", stack=STACK, subtree="network") == []


@pytest.mark.parametrize("status", ["failed", "interrupted", "running"])
def test_st07_open_journal_sees_entries_of_runs_not_finished(store, status):
    """An apply that aborts (LeaseExpired, store error) leaves its entries open
    for recover and ends its run `failed`: open_journal must still list them,
    like those of an interrupted or crashed run (04 § S3 layout: only the
    journals of finished runs are skipped)."""
    p = store()
    rid = "01J0000000000000000000FAIL"
    p.call("begin_run", run=run(rid))
    p.call("append_journal", entry=entry(rid, 1, "a"), fence=0)
    if status != "running":
        p.call("end_run", run_id=rid, status=status, summary={})
    assert [(e["run_id"], e["seq"]) for e in p.call("open_journal", stack=STACK)] == [(rid, 1)]


# --------------------------------------------------------------------------- ST-08


def test_st08_overlap_rules(store):
    p = store()
    net = p.call("acquire", stack=STACK, subtree="net", mode="exclusive", holder=holder("R-net"))
    with pytest.raises(RpcError) as info:
        p.call("acquire", stack=STACK, subtree="net/vpc", mode="exclusive", holder=holder("R-vpc"))
    assert info.value.code == "Locked"
    assert info.value.details.get("holder", {}).get("run_id") == "R-net"
    assert code_of(p.call, "acquire", stack=STACK, subtree="", mode="shared", holder=holder("R-all")) == "Locked"
    p.call("acquire", stack=STACK, subtree="network", mode="exclusive", holder=holder("R-network"))
    p.call("acquire", stack="other-stack", subtree="net", mode="exclusive", holder=holder("R-other"))
    p.call("release", lease=net)

    s1 = p.call("acquire", stack=STACK, subtree="net", mode="shared", holder=holder("S1"))
    p.call("acquire", stack=STACK, subtree="net/vpc", mode="shared", holder=holder("S2"))
    assert code_of(p.call, "acquire", stack=STACK, subtree="net/vpc", mode="exclusive",
                   holder=holder("X")) == "Locked"
    assert s1["mode"] == "shared"


def test_renew_and_release(store):
    p = store()
    lease = p.call("acquire", stack=STACK, subtree="a", mode="exclusive", holder=holder("R"), ttl_s=TTL)
    renewed = p.call("renew", lease=lease)
    assert renewed["fence"] == lease["fence"] and renewed["granted_at"] >= lease["granted_at"]
    p.call("release", lease=renewed)
    assert code_of(p.call, "renew", lease=renewed) == "LeaseLost"


# --------------------------------------------------------------------------- ST-09, ST-10, ST-16


def _set_offset(procs, seconds: float) -> None:
    for proc in procs:
        proc.call("_test.set_clock_offset", seconds=seconds)


def _holder_with_row(p, rid: str):
    p.call("begin_run", run=run(rid))
    lease = p.call("acquire", stack=STACK, subtree="net", mode="exclusive", holder=holder(rid), ttl_s=TTL)
    r = p.call("put_resource", stack=STACK, address="net/vpc", data=row(), expected_version=None,
               fence=lease["fence"])
    return lease, r


def test_st09_expiry_takeover_with_store_time(store):
    old, new = store(), store()
    lease, r = _holder_with_row(old, "01J0000000000000000000OLD1")
    # Not expired yet: the new holder is refused.
    assert code_of(new.call, "acquire", stack=STACK, subtree="net/vpc", mode="exclusive",
                   holder=holder("NEW")) == "Locked"
    _set_offset([old, new], TTL + 1)
    taken = new.call("acquire", stack=STACK, subtree="net/vpc", mode="exclusive", holder=holder("NEW"))
    assert taken["fence"] > lease["fence"]
    assert new.call("get_run", run_id="01J0000000000000000000OLD1")["status"] == "interrupted"
    assert code_of(old.call, "put_resource", stack=STACK, address="net/vpc", data=row(note="stale"),
                   expected_version=r["row_version"], fence=lease["fence"]) == "LeaseLost"
    assert code_of(old.call, "renew", lease=lease) == "LeaseLost"


def test_st09_an_expired_lease_is_kept_until_taken_over(store):
    """An acquisition that does not overlap an expired lease leaves it in the
    record: a later overlapping acquisition still finds it, takes it over and
    interrupts its run (else the stale run keeps its journal rights)."""
    old, new = store(), store()
    rid = "01J0000000000000000000KEEP"
    lease, _ = _holder_with_row(old, rid)  # net/vpc
    _set_offset([old, new], TTL + 1)
    new.call("acquire", stack=STACK, subtree="other", mode="exclusive", holder=holder("NEW1"))
    assert new.call("get_run", run_id=rid)["status"] == "running"
    renewed = old.call("renew", lease=lease)  # nobody took it: its holder may still renew it
    assert renewed["fence"] == lease["fence"]
    _set_offset([old, new], 3 * TTL)
    new.call("acquire", stack=STACK, subtree="other2", mode="exclusive", holder=holder("NEW2"))
    new.call("acquire", stack=STACK, subtree="net", mode="exclusive", holder=holder("NEW3"))
    assert new.call("get_run", run_id=rid)["status"] == "interrupted"
    assert code_of(old.call, "append_journal", entry=entry(rid, 1, "net/vpc"), fence=lease["fence"]) == "LeaseLost"


def test_st09_holder_clock_is_irrelevant(store):
    """Only the store's clock decides: a holder whose own clock runs 10 min
    ahead does not expire its lease early (SQLite: each process is the store
    clock, so skew is modelled on the process that judges)."""
    old, new = store(), store()
    _holder_with_row(old, "01J0000000000000000000SKEW")
    _set_offset([old], 600)  # the holder's process runs ahead; the judging process does not
    assert code_of(new.call, "acquire", stack=STACK, subtree="net", mode="exclusive",
                   holder=holder("NEW")) == "Locked"


def test_st10_paused_holder_cannot_write_after_takeover(store):
    old, new = store(), store()
    rid = "01J0000000000000000000PAUS"
    lease, r = _holder_with_row(old, rid)
    old.call("append_journal", entry=entry(rid, 1, "net/vpc"), fence=lease["fence"])
    _set_offset([old, new], TTL + 1)
    new.call("acquire", stack=STACK, subtree="net", mode="exclusive", holder=holder("NEW"))
    # The paused holder resumes with everything it knew before the takeover.
    assert code_of(old.call, "put_resource", stack=STACK, address="net/vpc", data=row(note="late"),
                   expected_version=r["row_version"], fence=lease["fence"]) == "LeaseLost"
    assert code_of(old.call, "append_journal", entry=entry(rid, 2, "net/vpc"), fence=lease["fence"]) == "LeaseLost"
    assert code_of(old.call, "delete_resource", stack=STACK, address="net/vpc",
                   expected_version=r["row_version"], fence=lease["fence"]) == "LeaseLost"
    assert new.call("get_resource", stack=STACK, address="net/vpc")["row_version"] == r["row_version"]


def test_st16_fence_rejected_only_where_a_newer_acquisition_covers(store):
    p, q = store(), store()
    whole = p.call("acquire", stack=STACK, subtree="", mode="exclusive", holder=holder("ALL"))
    stale = whole["fence"]
    p.call("release", lease=whole)
    vpc = q.call("acquire", stack=STACK, subtree="net/vpc", mode="exclusive", holder=holder("VPC"), ttl_s=TTL)
    assert vpc["fence"] > stale
    _set_offset([p, q], TTL + 1)  # net/vpc expires, nobody takes it over
    # Outside net/vpc no newer acquisition covers the address: accepted.
    p.call("put_resource", stack=STACK, address="other/x", data=row(), expected_version=None, fence=stale)
    p.call("put_resource", stack=STACK, address="net/subnet", data=row(), expected_version=None, fence=stale)
    # Under net/vpc the newer (even expired) acquisition wins.
    assert code_of(p.call, "put_resource", stack=STACK, address="net/vpc", data=row(),
                   expected_version=None, fence=stale) == "LeaseLost"
    assert code_of(p.call, "put_resource", stack=STACK, address="net/vpc/y", data=row(),
                   expected_version=None, fence=stale) == "LeaseLost"


# --------------------------------------------------------------------------- ST-11, ST-12


def test_st11_acknowledged_write_survives_sigkill(store):
    p = store()
    p.call("put_resource", stack=STACK, address="durable", data=row(note="kept"), expected_version=None, fence=0)
    p.kill()
    again = store()
    assert again.call("get_resource", stack=STACK, address="durable")["data"]["note"] == "kept"


def test_st12_newer_state_version_is_refused(store):
    p = store()
    current = p.call("meta")
    meta = dict(current["meta"], state_version=current["meta"].get("state_version", 1) + 1)
    p.call("put_meta", meta=meta, expected_version=current["version"])
    q = store()
    assert code_of(q.call, "list_stacks") == "VersionTooNew"
    # Row-level lazy migration (row_schema) is engine logic: MG-01, build-order step 14.


def test_st12_s3_newer_layout_version_is_refused(store, store_kind):
    """ST-12 (S3): a `meta.layout_version` newer than the implementation's S3
    layout → `open` fails `VersionTooNew`, whatever the `state_version`."""
    if store_kind != "s3":
        pytest.skip("S3 layout only")
    p = store()
    current = p.call("meta")
    assert current["meta"]["layout_version"] >= 2  # a new store starts with delta generations
    meta = dict(current["meta"], layout_version=current["meta"]["layout_version"] + 1)
    p.call("put_meta", meta=meta, expected_version=current["version"])
    q = store()
    assert code_of(q.call, "list_stacks") == "VersionTooNew"


def test_put_meta_cas(store):
    p = store()
    current = p.call("meta")
    v2 = p.call("put_meta", meta=dict(current["meta"], note="x"), expected_version=current["version"])["version"]
    assert v2 == current["version"] + 1
    assert code_of(p.call, "put_meta", meta=current["meta"], expected_version=current["version"]) == "Conflict"


def test_st13_reads_survive_generation_garbage_collection(store, store_kind):
    """ST-13 (S3): with old generations deleted behind them (history_generations
    = 16), concurrent readers never fail and never see a version going back.
    Reading the retained history needs `bdz state history` (CLI, later step)."""
    if store_kind != "s3":
        pytest.skip("S3 layout only")
    writer, *readers = [store() for _ in range(4)]
    lease = writer.call("acquire", stack=STACK, subtree="", mode="exclusive", holder=holder("w"))
    stop = threading.Event()
    errors: list[str] = []

    def read_loop(p):
        last = 0
        while not stop.is_set():
            try:
                rows = p.call("list_resources", stack=STACK)
            except Exception as exc:  # noqa: BLE001 - any failure is a finding
                errors.append(repr(exc))
                return
            for r in rows:
                if r["row_version"] < last:
                    errors.append(f"went back: {r['row_version']} < {last}")
                last = max(last, r["row_version"])

    threads = [threading.Thread(target=read_loop, args=(p,)) for p in readers]
    for t in threads:
        t.start()
    version = None
    for n in range(40):
        version = writer.call("put_resource", stack=STACK, address="hot", data=row(n=n),
                              expected_version=version, fence=lease["fence"])["row_version"]
    stop.set()
    for t in threads:
        t.join()
    assert errors == []
    assert version == 40


# --------------------------------------------------------------------------- ST-14


def test_st14_tombstones_listed_only_with_include_gone_and_purged(store):
    p = store()
    p.call("put_resource", stack=STACK, address="live", data=row(pid="fake/l"), expected_version=None, fence=0)
    t = p.call("put_resource", stack=STACK, address="dead", data=row(pid="fake/d", status="gone",
               tombstone={"reason": "deleted"}), expected_version=None, fence=0)
    assert [r["address"] for r in p.call("list_resources", stack=STACK)] == ["live"]
    assert sorted(r["address"] for r in p.call("list_resources", stack=STACK, include_gone=True)) == ["dead", "live"]
    assert code_of(p.call, "delete_resource", stack=STACK, address="dead",
                   expected_version=t["row_version"] + 1, fence=0) == "Conflict"
    p.call("delete_resource", stack=STACK, address="dead", expected_version=t["row_version"], fence=0)
    assert code_of(p.call, "get_resource", stack=STACK, address="dead") == "NotFound"


def test_list_resources_subtree_is_segment_wise(store):
    p = store()
    for address in ("net", "net/vpc", "net/subnet:a", "network/x", "other"):
        p.call("put_resource", stack=STACK, address=address, data=row(pid=f"fake/{address}"),
               expected_version=None, fence=0)
    under = sorted(r["address"] for r in p.call("list_resources", stack=STACK, subtree="net"))
    assert under == ["net", "net/subnet:a", "net/vpc"]


# --------------------------------------------------------------------------- ST-15


def test_st15_concurrent_acquisitions_never_overlap(store):
    procs = [store() for _ in range(20)]
    subtrees = ["", "net", "net/vpc"]
    lock = threading.Lock()
    held: list[tuple[str, float, float, int]] = []  # (subtree, acquired_seen, release_sent, fence)

    def work(i, p):
        rng = random.Random(i)
        for _ in range(3):
            subtree = rng.choice(subtrees)
            # Liveness, not safety: an unfair lease can starve a contender under
            # this much contention (runs wait up to --lock-timeout, 5 min, 08 §
            # Apply). Back off exponentially with jitter so 20 processes stop
            # thrashing on a slow S3 (seen on CI: one worker starved for 60 s).
            deadline = time.monotonic() + 240
            backoff = 0.005
            while True:
                try:
                    lease = p.call("acquire", stack=STACK, subtree=subtree, mode="exclusive",
                                   holder=holder(f"P{i}"))
                    break
                except RpcError as exc:
                    if exc.code != "Locked" or time.monotonic() > deadline:
                        raise
                    time.sleep(rng.uniform(0, backoff))
                    backoff = min(backoff * 2, 0.5)
            got = time.monotonic()
            time.sleep(0.01)
            sent = time.monotonic()
            p.call("release", lease=lease)
            with lock:
                held.append((subtree, got, sent, lease["fence"]))
        return True

    results = _concurrently(procs, work)
    assert results == [("ok", True)] * 20
    # Observed intervals are inside the real holding intervals: if two
    # overlapping subtrees' observed intervals intersect, the store granted both.
    for a in range(len(held)):
        for b in range(a + 1, len(held)):
            sa, ga, ra, _ = held[a]
            sb, gb, rb, _ = held[b]
            overlapping = sa == "" or sb == "" or sa.startswith(sb) or sb.startswith(sa)
            if overlapping:
                assert ra <= gb or rb <= ga, (held[a], held[b])
    fences = [h[3] for h in held]
    assert len(set(fences)) == len(fences)  # never reused
    after = procs[0].call("acquire", stack=STACK, subtree="", mode="exclusive", holder=holder("LAST"))
    assert after["fence"] > max(fences)  # releases never reset the counter


# --------------------------------------------------------------------------- ST-17


def test_st17_every_protocol_method_is_reachable(store):
    protocol = PROTOCOL.read_text("utf-8")
    methods_section = protocol.split("## Methods", 1)[1]
    documented = set(re.findall(r"^\| `([a-z_.]+)` \|", methods_section, re.M))
    assert {"put_resource", "acquire", "_test.advance_clock"} <= documented
    offered = set(store().call("methods"))
    assert documented - offered == set()


# --------------------------------------------------------------------------- ST-18


def test_st18_creates_with_given_versions(store):
    """`bdz state copy` (proposal): a created row / export set can take the
    source's versions, so plans pinned on the source judge the copy alike."""
    p = store()
    created = p.call("put_resource", stack=STACK, address="a", data=row(), expected_version=None, fence=0,
                     versions=[7, 4])
    assert (created["row_version"], created["content_version"]) == (7, 4)
    got = p.call("get_resource", stack=STACK, address="a")
    assert (got["row_version"], got["content_version"]) == (7, 4)
    nxt = p.call("put_resource", stack=STACK, address="a", data=row(note="x"), expected_version=7, fence=0)
    assert (nxt["row_version"], nxt["content_version"]) == (8, 5)
    assert code_of(p.call, "put_resource", stack=STACK, address="a", data=row(), expected_version=8, fence=0,
                   versions=[9, 9]) == "BadRequest"  # creates only
    assert code_of(p.call, "put_resource", stack=STACK, address="b", data=row(pid="fake/b"), expected_version=None,
                   fence=0, versions=[2, 3]) == "BadRequest"  # content_version <= row_version
    assert code_of(p.call, "put_resource", stack=STACK, address="a", data=row(), expected_version=None, fence=0,
                   versions=[1, 1]) == "Conflict"

    exports = {"x": {"definition": {"$t": "lit", "v": 1}, "sensitive": False}}
    assert p.call("put_exports", stack=STACK, exports=exports, expected_version=None, fence=0,
                  version=5)["version"] == 5
    assert p.call("get_exports", stack=STACK) == {"exports": exports, "version": 5}
    assert p.call("put_exports", stack=STACK, exports={}, expected_version=5, fence=0)["version"] == 6
    assert code_of(p.call, "put_exports", stack=STACK, exports={}, expected_version=6, fence=0,
                   version=9) == "BadRequest"


# --------------------------------------------------------------------------- runs, exports, readers, stacks


def test_runs_begin_end_find(store):
    p = store()
    h = "sha256:" + "a" * 64
    p.call("begin_run", run=run("01J0000000000000000000RUNX", plan_hash=h))
    assert p.call("find_run", plan_hash=h)["run_id"] == "01J0000000000000000000RUNX"
    assert p.call("find_run", plan_hash="sha256:" + "b" * 64) is None
    p.call("end_run", run_id="01J0000000000000000000RUNX", status="finished", summary={"created": 2})
    finished = p.call("get_run", run_id="01J0000000000000000000RUNX")
    assert finished["status"] == "finished" and finished["summary"] == {"created": 2}
    assert code_of(p.call, "get_run", run_id="nope") == "NotFound"
    assert code_of(p.call, "begin_run", run=run("01J0000000000000000000RUNX")) == "Conflict"


def test_exports_cas_and_fencing(store):
    p, q = store(), store()
    assert p.call("get_exports", stack=STACK)["version"] is None
    whole = p.call("acquire", stack=STACK, subtree="", mode="exclusive", holder=holder("ALL"), ttl_s=TTL)
    exports = {"vpc_id": {"definition": {"$t": "ref", "address": "net/vpc", "path": ["VpcId"]}, "sensitive": False}}
    v1 = p.call("put_exports", stack=STACK, exports=exports, expected_version=None, fence=whole["fence"])["version"]
    assert v1 == 1
    assert code_of(p.call, "put_exports", stack=STACK, exports={}, expected_version=None,
                   fence=whole["fence"]) == "Conflict"
    assert p.call("get_exports", stack=STACK) == {"exports": exports, "version": 1}
    _set_offset([p, q], TTL + 1)
    q.call("acquire", stack=STACK, subtree="deep/sub", mode="exclusive", holder=holder("SUB"))
    # Any newer acquisition in the stack fences the whole-stack export set.
    assert code_of(p.call, "put_exports", stack=STACK, exports={}, expected_version=1,
                   fence=whole["fence"]) == "LeaseLost"


def test_readers_replace_per_consumer(store):
    p = store()
    e1 = {"target": "export:vpc_id", "consumer_run": "R1"}
    e2 = {"target": "address:net/vpc", "consumer_run": "R1"}
    p.call("put_readers", producer="net", consumer="app", entries=[e1, e2])
    p.call("put_readers", producer="net", consumer="db", entries=[e1])
    p.call("put_readers", producer="net", consumer="app", entries=[e2])
    assert p.call("list_readers", producer="net") == {"app": [e2], "db": [e1]}
    assert p.call("list_readers", producer="nobody") == {}


def test_list_stacks(store):
    p = store()
    for stack in ("alpha", "beta"):
        p.call("put_resource", stack=stack, address="x", data=row(pid=f"fake/{stack}"), expected_version=None, fence=0)
    assert {"alpha", "beta"} <= set(p.call("list_stacks"))
    # a producer whose only object left is a readers entry is still a stack
    # (key deletion scans every stack's readers, 15 § Keys)
    p.call("put_readers", producer="gamma", consumer="alpha", entries=[{"name": "url"}])
    assert "gamma" in p.call("list_stacks")


def test_unknown_method_is_bad_request(store):
    assert code_of(store().call, "no_such_method") == "BadRequest"


def test_test_methods_need_test_mode(spawn):
    init = spawn()
    init.call("init")
    production = spawn(test_mode=False)
    assert code_of(production.call, "_test.advance_clock", seconds=1) == "BadRequest"


# --------------------------------------------------------------------------- ST-22


def test_st22_documents_compare_and_set(store):
    """◆ (proposal, M6) Documents: the reconciler's records (17 § State
    additions), compare-and-set by key like `meta`, segment-wise listing, a
    deleted document is absent and can be created again."""
    p, q = store(), store()
    assert code_of(p.call, "get_doc", key="reconcile/app/status") == "NotFound"
    assert p.call("list_docs", prefix="") == []
    v1 = p.call("put_doc", key="reconcile/app/status", doc={"sync": "Synced"}, expected_version=None)["version"]
    assert code_of(q.call, "put_doc", key="reconcile/app/status", doc={}, expected_version=None) == "Conflict"
    assert q.call("get_doc", key="reconcile/app/status") == {"doc": {"sync": "Synced"}, "version": v1}
    v2 = q.call("put_doc", key="reconcile/app/status", doc={"sync": "Error"}, expected_version=v1)["version"]
    assert v2 > v1
    assert code_of(p.call, "put_doc", key="reconcile/app/status", doc={}, expected_version=v1) == "Conflict"
    p.call("put_doc", key="reconcile/app/enrollment", doc={"stack": "app"}, expected_version=None)
    p.call("put_doc", key="reconcile/application/enrollment", doc={"stack": "application"}, expected_version=None)
    assert p.call("list_docs", prefix="reconcile/app") == ["reconcile/app/enrollment", "reconcile/app/status"]
    assert len(p.call("list_docs", prefix="reconcile")) == 3
    assert code_of(p.call, "delete_doc", key="reconcile/app/status", expected_version=v1) == "Conflict"
    p.call("delete_doc", key="reconcile/app/status", expected_version=v2)
    assert code_of(q.call, "get_doc", key="reconcile/app/status") == "NotFound"
    assert p.call("list_docs", prefix="reconcile/app") == ["reconcile/app/enrollment"]
    assert p.call("put_doc", key="reconcile/app/status", doc={"sync": "Synced"}, expected_version=None)["version"]
    for bad in ("", "/x", "a//b", "a/../b", "a b"):
        assert code_of(p.call, "get_doc", key=bad) == "BadRequest", bad
    assert "app" not in p.call("list_stacks")  # documents are not stacks


# --------------------------------------------------------------------------- ST-23


def test_st23_rows_fold_across_snapshots_and_concurrent_writers(spawn):
    """ST-23: on S3 every shard generation is a snapshot or a delta (04 § S3
    layout); with one shard and a snapshot every 2 deltas, 4 processes write,
    update and delete rows concurrently: every process — and a fresh one —
    sees exactly what was written, versions included. SQLite ignores the
    layout settings and must give the same answers."""
    init = spawn()
    init.call("init", options={"settings": {"shards": 1, "snapshot_every": 2, "history_generations": 4}})
    procs = [spawn() for _ in range(4)]
    lease = procs[0].call("acquire", stack=STACK, subtree="", mode="exclusive", holder=holder("r"))

    def work(i, p):
        out = {}
        for k in range(3):
            address, version = f"w{i}/k{k}", None
            for n in range(3):
                version = p.call("put_resource", stack=STACK, address=address, data=row(n=n),
                                 expected_version=version, fence=lease["fence"])["row_version"]
            if k == 1:
                p.call("delete_resource", stack=STACK, address=address, expected_version=version,
                       fence=lease["fence"])
            else:
                out[address] = version
        return out

    results = _concurrently(procs, work)
    expected = {}
    for status, out in results:
        assert status == "ok"
        expected.update(out)
    for p in [*procs, spawn()]:
        rows = {r["address"]: r for r in p.call("list_resources", stack=STACK)}
        assert {a: r["row_version"] for a, r in rows.items()} == expected
        assert all(r["data"]["n"] == 2 for r in rows.values())
        one = p.call("get_resource", stack=STACK, address="w3/k2")
        assert one["row_version"] == 3 and one["data"]["n"] == 2
        assert code_of(p.call, "get_resource", stack=STACK, address="w0/k1") == "NotFound"
