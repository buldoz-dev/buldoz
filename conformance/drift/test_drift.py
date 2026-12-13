"""DR-01…04, DR-07 (step 11): the 09 drift table end to end, ``--strict``,
exit codes, and ``bdz refresh``."""

from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest
from backend.conftest import REGISTRY

import adapter
from drift.conftest import CONFIG, INSTANCE, MUTATING, PROGRAM, SECRETS, STACK, assert_done, kinds, tags_of
from buldoz_store.sqlite import SQLiteStore

# --------------------------------------------------------------------------- DR-01


def _field(drift):
    drift.mutate("app", Size=7)
    return {"app": ("revert", "drift")}, {}


def _change_and_drift(drift):
    drift.mutate("app", Size=7)
    return {"app": ("update", "config change (and drift)")}, {"size": 3}


def _deleted(drift):
    drift.control.control("delete", pid=drift.state()["app"]["data"]["pid"])
    return {"app": ("create", "deleted outside")}, {}


def _extra_child(drift):
    parent_id = drift.obj("parent")["identifier"]["Id"]
    drift.control.control("create", instance=INSTANCE, type="fake:Rule",
                          properties={"ParentId": parent_id, "Port": 80, "Cidr": "0.0.0.0/0"})
    return {"parent/rules:*": ("delete", "drift: not declared in exclusive collection rules of parent")}, {}


def _marker_removed(drift):
    tags = [t for t in drift.obj("app")["properties"]["Tags"] if t["Key"] != "buldoz:address"]
    drift.mutate("app", Tags=tags)
    return {"app": ("revert", "drift")}, {}


def _owned_tag(drift):
    tags = [t if t["Key"] != "team" else {"Key": "team", "Value": "edited"} for t in drift.obj("app")["properties"]["Tags"]]
    drift.mutate("app", Tags=tags)
    return {"app": ("revert", "drift")}, {}


CASES = {"field": _field, "change_and_drift": _change_and_drift, "deleted_outside": _deleted,
         "exclusive_extra_child": _extra_child, "marker_removed": _marker_removed, "owned_tag": _owned_tag}


def _by_address(actions: list[dict]) -> dict[str, tuple[str, str]]:
    out = {}
    for action in actions:
        address = action["address"]
        if address.startswith("parent/rules:"):
            address = "parent/rules:*"
        out[address] = (action["kind"], action["reason"])
    return out


@pytest.mark.parametrize("case", sorted(CASES))
def test_dr01_drift_rows_are_reverted_or_fail_strict(drift, case):
    assert_done(drift.run())
    expected, config = CASES[case](drift)

    # default: the listed action
    plan = drift.plan(**config)
    assert _by_address(plan["actions"]) == expected
    assert [f["kind"] for f in plan["summary"]["strict_findings"]] == ["drift"]

    # --strict: exit 3, the drift listed, no plan file, no mutation
    seq = drift.seq()
    status, out, err = drift.command("plan", strict=True, config=config)
    assert status == 3, err[-2000:]
    assert out["status"] == "strict" and out["plan_path"] is None
    assert [f["kind"] for f in out["summary"]["strict_findings"]] == ["drift"]
    assert not list((drift.tmp / "plans").iterdir())
    strict_apply = drift.run(strict=True, **config)
    assert strict_apply["status"] == "strict" and strict_apply["outcomes"] == {}
    assert drift.calls(seq, MUTATING) == []

    # default apply reverts; the next plan is empty
    assert_done(drift.run(**config))
    assert drift.plan(**config)["actions"] == []
    assert drift.plan(strict=True, **config)["status"] == "planned"


# --------------------------------------------------------------------------- DR-02


def test_dr02_not_drift_rows(drift):
    assert_done(drift.run())
    # converged outside: O = D, A ≠ D → record, not drift
    drift.mutate("app", Size=4)
    # owned by others: a tag Buldoz never wrote
    drift.mutate("ignored", Tags=drift.obj("ignored")["properties"]["Tags"] + [{"Key": "owner", "Value": "ops"}])
    # ignore_changes
    drift.mutate("ignored", Size=9)
    plan = drift.plan(size=4)
    assert kinds(plan) == {"app": "record"}
    assert plan["summary"]["strict_findings"] == []
    # write-only (Password): never observed, never drift
    assert "secret" not in kinds(plan)
    strict = drift.plan(size=4, strict=True)
    assert strict["status"] == "planned"
    status, out, _ = drift.command("plan", strict=True, config={"size": 4})
    assert status == 0 and out["status"] == "planned"
    assert_done(drift.run(size=4))
    assert drift.plan(size=4)["actions"] == []


# --------------------------------------------------------------------------- DR-03


def test_dr03_revert_leaves_other_owners_fields_alone(drift):
    assert_done(drift.run())
    obj = drift.obj("app")
    drift.mutate("app", Size=7, Mode="FAST", Labels=["x"],
                 Tags=obj["properties"]["Tags"] + [{"Key": "owner", "Value": "ops"}])
    plan = drift.plan()
    [action] = plan["actions"]
    assert action["kind"] == "revert"
    assert [e["path"] for e in action["diff"]] == [["Size"]]
    assert_done(drift.run())
    after = drift.obj("app")["properties"]
    assert after["Size"] == 1
    assert after["Mode"] == "FAST" and after["Labels"] == ["x"]  # never set by Buldoz
    assert tags_of(drift.obj("app"))["owner"] == "ops"  # not in owned_tags
    assert tags_of(drift.obj("app"))["team"] == "core"
    assert drift.plan()["actions"] == []


# --------------------------------------------------------------------------- DR-04


def test_dr04_marker_removed_found_by_pid_and_reverted(drift):
    assert_done(drift.run())
    pid = drift.state()["app"]["data"]["pid"]
    markers = ("buldoz:managed-by", "buldoz:stack", "buldoz:address")
    drift.mutate("app", Tags=[t for t in drift.obj("app")["properties"]["Tags"] if t["Key"] not in markers])
    plan = drift.plan()
    assert kinds(plan) == {"app": "revert"}  # not "deleted outside": found by its pid
    assert {e["path"][0] for e in plan["actions"][0]["diff"]} == {"Tags"}
    assert_done(drift.run())
    assert drift.state()["app"]["data"]["pid"] == pid
    tags = tags_of(drift.obj("app"))
    assert tags["buldoz:stack"] == STACK and tags["buldoz:address"] == "app"
    assert tags["buldoz:managed-by"] == adapter.store_info(drift.store_path, STACK)["store_id"]


# --------------------------------------------------------------------------- DR-07


def test_dr07_unverified_rows_update_without_strict_failure(drift):
    assert_done(drift.run())
    # state lost, then `bdz state rebuild` (step 13): applied inputs unknown
    store_id = adapter.store_meta(drift.store_path)["store_id"]
    pids = {a: r["data"]["pid"] for a, r in drift.state().items()}
    for suffix in ("", "-wal", "-shm"):
        Path(drift.store_path + suffix).unlink(missing_ok=True)
    report = adapter.rebuild(
        str(drift.program_dir / PROGRAM), stack=STACK, store_path=drift.store_path, providers=drift.providers,
        registries={"fake": str(REGISTRY)}, config=CONFIG, secrets=SECRETS, answers={"secrets": list(SECRETS)},
        store_id=store_id)
    assert report["status"] == "rebuilt", report["message"]
    assert all(r["data"]["applied_unknown"] for r in drift.state().values())
    assert {a: r["data"]["pid"] for a, r in drift.state().items()} == {a: p for a, p in pids.items() if a != "opaque"}
    drift.mutate("app", Size=5)
    plan = drift.plan()
    by = {a["address"]: a for a in plan["actions"]}
    assert by.pop("opaque")["kind"] == "create"  # state_only: not recoverable (03 § Rebuild)
    assert by["app"]["kind"] == "update" and {e["class"] for e in by["app"]["diff"]} == {"unverified"}
    assert by["secret"]["kind"] == "update" and {e["class"] for e in by["secret"]["diff"]} == {"unverified"}
    assert set(by) == {"app", "secret"}
    assert plan["summary"]["strict_findings"] == []
    assert drift.plan(strict=True)["status"] == "planned"
    assert_done(drift.run(strict=True))
    assert drift.obj("app")["properties"]["Size"] == 1
    assert drift.plan()["actions"] == []


# --------------------------------------------------------------------------- bdz refresh (13)


def test_refresh_writes_observations_only(drift):
    assert_done(drift.run())
    before = drift.state()["single"]
    drift.mutate("single", Value="out-of-band")
    seq = drift.seq()
    status, out, err = drift.command("refresh")
    assert status == 0, err[-2000:]
    assert out["status"] == "refreshed"
    assert drift.calls(seq, MUTATING) == []
    after = drift.state()["single"]
    assert after["data"]["observed"]["Value"] == "out-of-band"
    assert after["content_version"] == before["content_version"]  # observation-only (03)
    assert after["row_version"] > before["row_version"]
    assert adapter.store_info(drift.store_path, STACK, out["run_id"])["run"]["kind"] == "refresh"
    # the cursor moved past the event, and the cache now holds the drift: no read needed to see it
    seq = drift.seq()
    plan = drift.plan()
    assert kinds(plan) == {"single": "revert"}
    assert drift.calls(seq, {"read"}, "fake:Single") == []
    assert plan["preconditions"]["observed"]["single"]["via"] == "read"


def test_plan_made_before_refresh_still_applies(drift):
    """08 § Preconditions: plans pin content_version, which a refresh does not change."""
    assert_done(drift.run())
    status, out, err = drift.command("plan", config={"size": 2})
    assert status == 0, err[-2000:]
    assert drift.command("refresh")[0] == 0
    job = {"store": drift.store_path, "providers": drift.providers, "secrets": SECRETS}
    status, out, err = adapter.engine_command("apply", job, str(drift.tmp / "apply.job.json"),
                                              "--plan", out["plan_path"])
    assert status == 0, err[-2000:]
    assert out["status"] == "finished"
    assert drift.obj("app")["properties"]["Size"] == 2


# --------------------------------------------------------------------------- exit codes (13)


def test_exit_codes_detailed_and_lease_held(drift):
    assert_done(drift.run())
    assert drift.command("plan", detailed_exitcode=True)[0] == 0
    status, out, _ = drift.command("plan", detailed_exitcode=True, config={"size": 2})
    assert status == 2 and out["actions"]
    # a lease held by another run → 5
    store = SQLiteStore.open(drift.store_path)
    try:
        lease = store.acquire(STACK, "", "exclusive", {"run_id": "other-run", "host": socket.gethostname(),
                                                       "pid": os.getpid()}, 60.0)
        try:
            status, out, err = drift.command("run", config={"size": 2}, settings={"lock_timeout": 0.5})
            assert status == 5, err[-2000:]
            assert out["status"] == "locked"
            assert drift.command("refresh")[0] == 5
        finally:
            store.release(lease)
    finally:
        store.close()
