"""First use of an empty SQLite store by several processes at once (ST-01):
switching the new file to WAL meets another process's write lock, and SQLite
answers that ``SQLITE_BUSY`` at once, without the busy timeout. The store
waits for the lock instead (``_enable_wal``)."""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from buldoz_store import sqlite as store_sqlite
from buldoz_store.sqlite import SQLiteStore


def _hold_write_lock(path, seconds: float) -> threading.Thread:
    """Another connection (another process, for SQLite) holding the write lock for ``seconds``."""
    holder = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    holder.execute("CREATE TABLE other (x)")  # a non-empty file in the rollback journal
    holder.execute("BEGIN IMMEDIATE")
    release = threading.Thread(target=lambda: (time.sleep(seconds), holder.execute("COMMIT"), holder.close()))
    release.start()
    return release


def test_the_wal_switch_skips_the_busy_handler(tmp_path):
    """What SQLite does (why _enable_wal exists): a plain connection fails at once."""
    path = tmp_path / "state.db"
    release = _hold_write_lock(path, 0.5)
    db = sqlite3.connect(path, isolation_level=None, timeout=30.0)
    started = time.monotonic()
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        db.execute("PRAGMA journal_mode=WAL")
    assert time.monotonic() - started < 0.4  # not the 30 s timeout: no busy handler
    db.close()
    release.join()


def test_a_store_waits_for_the_lock_to_switch_to_wal(tmp_path):
    path = tmp_path / "state.db"
    release = _hold_write_lock(path, 0.3)
    store = SQLiteStore(path)  # before the fix: Unavailable "database is locked"
    release.join()
    assert store._db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    store.close()


def test_the_wait_is_bounded(tmp_path):
    path = tmp_path / "state.db"
    release = _hold_write_lock(path, 0.5)
    db = sqlite3.connect(path, isolation_level=None)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        store_sqlite._enable_wal(db, timeout=0.05)
    db.close()
    release.join()
