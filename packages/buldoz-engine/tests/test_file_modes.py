"""Local state and plan files are owner-only whatever the umask (04 § SQLite
layout, 08 § Artifact)."""

import os
import stat

import pytest

from buldoz_engine.planfile import plan_file_name, write_plan
from buldoz_store.sqlite import SQLiteStore


@pytest.fixture
def open_umask():
    old = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(old)


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_sqlite_store_and_its_wal_files_are_0600(tmp_path, open_umask):
    store = SQLiteStore.init(tmp_path / "state.db")
    try:
        store.put_meta({**store.meta()[0], "touched": True}, store.meta()[1])  # a write: -wal and -shm exist
        for name in ("state.db", "state.db-wal", "state.db-shm"):
            assert _mode(tmp_path / name) == 0o600, name
    finally:
        store.close()


def test_sqlite_store_keeps_an_existing_files_mode(tmp_path, open_umask):
    path = tmp_path / "state.db"
    path.touch(mode=0o640)
    os.chmod(path, 0o640)
    SQLiteStore.init(path).close()
    assert _mode(path) == 0o640  # the owner chose it


def test_plan_file_and_directory_are_owner_only(tmp_path, open_umask):
    artifact = {"stack": "demo", "actions": []}
    directory = tmp_path / "plans"
    leftover = (directory / plan_file_name(artifact)).with_suffix(".tmp")  # a crashed write's temp file
    directory.mkdir(mode=0o755)
    leftover.write_text("")
    os.chmod(leftover, 0o644)
    path = write_plan(artifact, directory)
    assert _mode(path) == 0o600
    fresh = write_plan(artifact, tmp_path / "new" / "plans")
    assert _mode(fresh) == 0o600 and _mode(fresh.parent) == 0o700
