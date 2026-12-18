"""SQLite group commit: one store object shared by threads (the executor's
pool) behaves as one transaction per write, with fewer commits."""

from __future__ import annotations

import threading

import pytest

from buldoz_store.api import Conflict
from buldoz_store.sqlite import SQLiteStore

THREADS = 16
WRITES = 40


def _store(tmp_path):
    store = SQLiteStore.init(tmp_path / "state.db")
    lease = store.acquire("s", "", "exclusive", {"run_id": "r"}, 60)
    return store, lease.fence


def _run(target, n=THREADS):
    errors: list[BaseException] = []

    def wrapped(i):
        try:
            target(i)
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=wrapped, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not errors, errors


def test_concurrent_writers_all_land_with_fewer_commits(tmp_path):
    store, fence = _store(tmp_path)
    before = store._batch

    def writer(i):
        version = None
        for j in range(WRITES):
            version = store.put_resource("s", f"r{i}", {"status": "live", "n": j}, version, fence).row_version

    _run(writer)
    rows = {r.address: r for r in store.list_resources("s")}
    assert len(rows) == THREADS
    assert all(r.data["n"] == WRITES - 1 and r.row_version == WRITES for r in rows.values())
    assert store._batch - before < THREADS * WRITES  # writes shared commits
    # what another connection sees is what the calls returned (committed)
    other = SQLiteStore.open(tmp_path / "state.db")
    assert {r.address: r.row_version for r in other.list_resources("s")} == \
        {a: r.row_version for a, r in rows.items()}


def test_a_failed_check_undoes_only_its_own_write(tmp_path):
    store, fence = _store(tmp_path)
    store.put_resource("s", "shared", {"status": "live"}, None, fence)
    outcomes: list[str] = []
    lock = threading.Lock()

    def writer(i):
        try:  # every thread expects version 1: exactly one CAS wins
            store.put_resource("s", "shared", {"status": "live", "by": i}, 1, fence)
            result = "won"
        except Conflict:
            result = "conflict"
        store.put_resource("s", f"own{i}", {"status": "live"}, None, fence)  # never affected
        with lock:
            outcomes.append(result)

    _run(writer)
    assert sorted(outcomes).count("won") == 1
    row = store.get_resource("s", "shared")
    assert row.row_version == 2
    assert len(store.list_resources("s")) == THREADS + 1


def test_one_thread_commits_every_write(tmp_path):
    store, fence = _store(tmp_path)
    before = store._batch
    store.put_resource("s", "a", {"status": "live"}, None, fence)
    with pytest.raises(Conflict):
        store.put_resource("s", "a", {"status": "live"}, None, fence)
    store.put_resource("s", "a", {"status": "live", "n": 1}, 1, fence)
    assert store._batch - before == 3
    assert SQLiteStore.open(tmp_path / "state.db").get_resource("s", "a").row_version == 2


def test_sqlite_errors_are_store_errors(tmp_path):
    """A busy timeout, a full disk, an I/O error: `Unavailable` (04 § Operations,
    a closed error set; the executor aborts on a store error), never a raw
    sqlite3 exception taken for an ordinary action failure."""
    from buldoz_store.api import StoreError, Unavailable

    store, fence = _store(tmp_path)
    store.put_resource("s", "a", {"v": 1}, None, fence)
    store._write_db().execute("PRAGMA query_only=1")  # every write now fails inside SQLite
    with pytest.raises(Unavailable):
        store.put_resource("s", "a", {"v": 2}, 1, fence)
    store._write_db().execute("PRAGMA query_only=0")
    assert store.put_resource("s", "a", {"v": 2}, 1, fence).row_version == 2  # the handle still works
    other = SQLiteStore.open(tmp_path / "state.db")
    other._write_db().execute("DROP TABLE runs")
    with pytest.raises(StoreError):
        store.get_run("r")
    with pytest.raises(Unavailable):
        store.begin_run({"run_id": "r", "stack": "s"})
