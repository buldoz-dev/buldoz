"""ST-21 (07 § C, proposal; docs/plan/fix-engine-followups.md): `bdz state
copy` killed mid-copy (crash point ``Y1``, after the 2nd row written to the
target). The target is left partial and flagged: every command refuses it,
a new copy refuses it until it is deleted; the source is unchanged and
usable once the dead copy's lease expires."""

from __future__ import annotations

import json
import os
import subprocess
import sys

from backend.conftest import control, fake_cloud  # noqa: F401 - fixtures
from cli.conftest import project  # noqa: F401 - fixture

import adapter

STACK = "demo-dev"

KILL = """
import sys
from buldoz_store.sqlite import SQLiteStore
from buldoz_engine.state_copy import copy_state
source = SQLiteStore.open(sys.argv[1])
copy_state(source, sys.argv[2], lease_ttl=1.0)
"""


def _rows(path: str) -> dict:
    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(path)
    try:
        return {r.address: (r.row_version, r.content_version, r.data)
                for r in store.list_resources(STACK, include_gone=True)}
    finally:
        store.close()


def test_st21_crash_mid_copy_leaves_a_flagged_partial_target(project):  # noqa: F811 - fixture
    assert project.bdz("apply", "--yes").code == 0
    before = _rows(project.store_path)
    assert len(before) == 3
    target = project.root / "copy" / "state.db"

    env = {**os.environ, "BULDOZ_TEST_FAULTS": "1", "BULDOZ_FAULT": "Y1@2"}
    killed = subprocess.run([sys.executable, "-c", KILL, project.store_path, f"sqlite:{target}"], env=env,
                            capture_output=True, text=True, timeout=120)
    assert killed.returncode == -9, killed.stderr

    # the target: two rows, flagged in its meta
    import sqlite3

    db = sqlite3.connect(target)
    try:
        meta = json.loads(db.execute("SELECT data FROM meta").fetchone()[0])
        copied = db.execute("SELECT COUNT(*) FROM resources").fetchone()[0]
    finally:
        db.close()
    assert meta["copy"]["status"] == "in_progress" and copied == 2

    # every command refuses it; so does the engine API and a new copy
    plan = project.bdz("plan", "--store", f"sqlite:{target}")
    assert plan.code == 1 and "did not finish" in plan.stderr, plan.stderr
    listed = project.bdz("state", "list", "--store", f"sqlite:{target}")
    assert listed.code == 1 and "did not finish" in listed.stderr
    engine = adapter.run(str(project.root / "main.py"), stack=STACK, store_path=str(target), providers={},
                         registries={})
    assert engine["status"] == "refused" and "did not finish" in engine["message"]
    again = project.bdz("state", "copy", "--to", "copy/state.db")
    assert again.code == 1 and "previous copy did not finish" in again.stderr, again.stderr

    # the source is intact and usable once the dead copy's lease (TTL 1 s) expires
    assert _rows(project.store_path) == before
    applied = project.bdz("apply", "--yes", "--lock-timeout", "PT20S", "-c", "v=2")
    assert applied.code == 0, applied.stderr
    after = _rows(project.store_path)

    # delete the partial target, copy again
    for suffix in ("", "-wal", "-shm"):
        target.with_name(target.name + suffix).unlink(missing_ok=True)
    done = project.bdz("state", "copy", "--to", "copy/state.db")
    assert done.code == 0, done.stderr
    assert _rows(str(target)) == after
    assert project.bdz("plan", "--detailed-exitcode", "--store", "sqlite:copy/state.db", "-c", "v=2").code == 0
