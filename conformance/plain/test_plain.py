"""WP-02…07, WP-09, WP-16 (07 § Plain-provider mode, step 17)."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest
from backend.conftest import REGISTRY
from engine.conftest import CONFIG, PROGRAMS, SECRETS, STACK, Engine

import adapter
from buldoz_engine.backend import (
    BackendClient,
    IdentityMismatch,
    IdentityUnavailable,
    PlainProviderUnsupported,
    ProviderError,
)
from buldoz_engine.plain import classify, load_overlay

from .conftest import BACKEND, INSTANCE, MARKERS, OVERLAY, TFPLUGIN_RPCS, plain_providers, provider_env

CLASSES = ["Transient", "Throttled", "AlreadyExists", "PreconditionFailed", "DependencyViolation",
           "OperationInProgress", "NotFound", "Invalid", "Forbidden", "QuotaExceeded", "Fatal"]


def last_seq(control) -> int:
    calls = control.control("calls")
    return calls[-1]["seq"] if calls else 0


def calls_since(control, since: int, op: str | None = None, type_name: str | None = None) -> list[dict]:
    return [c for c in control.control("calls", since=since)
            if (op is None or c["op"] == op) and (type_name is None or c["type"] == type_name)]


def outcome(result: dict, address: str) -> dict:
    [found] = [o for o in result["outcomes"].values() if o["address"] == address]
    return found


def assert_done(result: dict) -> None:
    failed = {o["address"]: (o["status"], o.get("error")) for o in result.get("outcomes", {}).values()
              if o["status"] != "done"}
    assert result["status"] == "finished" and not failed, json.dumps(result, default=str)[:3000]


# --------------------------------------------------------------------------- WP-02


def test_wp02_describe_unimplemented_selects_plain_mode(client, control):
    assert client.plain
    desc = client.description
    assert desc["plain"] and desc["contract"] == 0 and desc["identity_config"] == ["partition", "account", "region"]
    assert desc["capabilities"] == {"events": False, "lro": False, "unowned_since": False, "put_secret": False,
                                    "steps": False, "client_token": False}
    since = last_seq(control)
    client.whoami(BACKEND, INSTANCE, "apply")
    done = client.apply(BACKEND, INSTANCE, op="create", type_name="fake:Tagged", desired={"Name": "wp02", "Size": 1},
                        ownership_tags=MARKERS)
    assert done.pid == f'fake/fake/111111111111/eu-west-3/fake:Tagged/{{"Id":"{done.identifier["Id"]}"}}'
    [slot] = client.observe(BACKEND, INSTANCE, [{"type": "fake:Tagged", "by_ids": [done.identifier]}])
    assert slot["done"] and [o["pid"] for o in slot["observations"]] == [done.pid]
    client.apply(BACKEND, INSTANCE, op="delete", type_name="fake:Tagged", identifier=done.identifier,
                 prior={"observed": slot["observations"][0]["properties"]})
    assert set(client.rpc_log) <= TFPLUGIN_RPCS, client.rpc_log
    calls = calls_since(control, since)
    assert calls and {c["surface"] for c in calls} == {"tfplugin"}
    assert all(c["client_token"] is None for c in calls)
    assert not [c for c in calls if c["op"] == "poll"]  # the fake's plain surface waits inside the call


def test_wp02_engine_run_through_the_fallback(engine, control):
    assert_done(engine.run("all_types.py"))
    assert engine.plan("all_types.py")["actions"] == []
    assert {c["surface"] for c in control.control("calls")} == {"tfplugin"}


def test_wp02_no_overlay_no_extension_is_refused(plain_cloud, monkeypatch):
    monkeypatch.delenv("BULDOZ_PLAIN_OVERLAYS", raising=False)
    c = BackendClient("fake", [sys.executable, "-m", "buldoz_fake.provider"], env=provider_env(plain_cloud))
    try:
        with pytest.raises(PlainProviderUnsupported, match="no plain-provider overlay"):
            c.start()
    finally:
        c.close()


# --------------------------------------------------------------------------- WP-03


def test_wp03_crash_at_c3_no_lro_resume_recover_lists_by_markers(crash):
    event = crash.crash_held("C3", "create", "fake:Slow", kind="slow")
    assert event["pending"]
    [entry] = crash.open_entries()
    assert entry["status"] == "intent" and "lro_token" not in entry  # nothing to resume
    since = crash.last_call()
    report = crash.recover(kind="slow")
    assert [e["resolution"] for e in report["entries"]] == ["done"]
    recover_calls = crash.calls(since)
    assert any(c["op"] == "list" and c["type"] == "fake:Slow" for c in recover_calls)  # ListResource + markers
    assert not [c for c in recover_calls if c["op"] in ("create", "update", "delete")]
    crash.converge(kind="slow")
    assert len(crash.objects("fake:Slow")) == 1


# --------------------------------------------------------------------------- WP-04


def test_wp04_composite_is_one_call_and_a_failure_reapplies_the_whole_resource(engine, control):
    first = engine.run("changes.py")
    assert_done(first)
    comp = [e for e in engine.journal(first["run_id"]) if e["address"] == "comp"]
    assert [(e["op"], e.get("step") or "") for e in comp] == [("create", "")]  # no step entries
    assert not engine.state()["comp"]["data"].get("substeps")

    # the versioning step fails inside the provider's ApplyResourceChange
    control.control("fail", op="update", type="fake:Composite", step="versioning", error="Fatal")
    failed = engine.run("changes.py", v="2")
    assert outcome(failed, "comp")["status"] == "failed"
    assert engine.state()["comp"]["data"]["status"] == "live" and not engine.state()["comp"]["data"].get("substeps")
    plan = engine.plan("changes.py", v="2")
    [action] = [a for a in plan["actions"] if a["address"] == "comp"]
    assert action["kind"] == "update"  # re-diffed: the whole resource again
    second = engine.run("changes.py", v="2")
    assert_done(second)
    entries = [e for e in engine.journal(second["run_id"]) if e["address"] == "comp"]
    assert [(e["op"], e.get("step") or "") for e in entries] == [("update", "")]
    [obj] = [o for o in control.control("objects", type="fake:Composite")]
    assert obj["properties"]["Versioning"] == "Suspended"
    assert engine.plan("changes.py", v="2")["actions"] == []


# --------------------------------------------------------------------------- WP-05


def test_wp05_type_without_list_resource(tmp_path, plain_cloud, control):
    program_dir = tmp_path / "prog"
    shutil.copytree(PROGRAMS, program_dir, ignore=shutil.ignore_patterns("__pycache__"))
    engine = Engine(program_dir, tmp_path / "state.db", plain_cloud)
    engine.providers = plain_providers(plain_cloud)
    engine.providers["fake"]["env"] = {**engine.providers["fake"]["env"], "BULDOZ_FAKE_PLAIN_UNLISTED": "fake:Tagged"}
    assert_done(engine.run("all_types.py"))
    tagged = engine.state()["tagged"]["data"]["pid"]

    # refresh: Tagged rows are read one by one (no owner list), the others listed
    since = last_seq(control)
    assert engine.run("all_types.py", plan_only=True, settings={"refresh": {"max_age": 0}})["actions"] == []
    assert [c["op"] for c in calls_since(control, since, type_name="fake:Tagged")] == ["read"]
    assert [c["op"] for c in calls_since(control, since, type_name="fake:Parent")] == ["list"]

    # rebuild: Tagged is not discoverable; the listed types come back
    store_id = adapter.store_meta(engine.store_path)["store_id"]
    for suffix in ("", "-wal", "-shm"):
        Path(engine.store_path + suffix).unlink(missing_ok=True)
    report = adapter.rebuild(str(program_dir / "all_types.py"), stack=STACK, store_path=engine.store_path,
                             providers=engine.providers, registries={"fake": str(REGISTRY)}, config=CONFIG,
                             secrets=SECRETS, answers={"secrets": list(SECRETS)}, store_id=store_id)
    assert report["status"] == "rebuilt", report["message"]
    assert report["coverage"]["fake:Tagged"]["not_discoverable"] is True
    pids = {a: r["data"]["pid"] for a, r in engine.state().items()}
    assert "tagged" not in pids and tagged not in pids.values()
    assert {"parent", "late", "comp", "slow", "secret"} <= set(pids)


# --------------------------------------------------------------------------- WP-06


@pytest.mark.parametrize("error_class", CLASSES)
def test_wp06_diagnostics_classified_by_the_overlay_table(client, control, error_class):
    error = {"class": error_class, "code": f"Injected{error_class}", "message": "injected"}
    if error_class == "Throttled":  # the provider retries a throttle inside (WP-16): one it may not wait for
        error["retry_after"] = 3600
    control.control("fail", op="create", type="fake:Tagged", times=1, error=error)
    with pytest.raises(ProviderError) as info:
        client.apply(BACKEND, INSTANCE, op="create", type_name="fake:Tagged", desired={"Name": "wp06", "Size": 1},
                     ownership_tags=MARKERS)
    assert info.value.error_class == error_class and info.value.code == f"Injected{error_class}"


def test_wp06_unmatched_is_fatal_and_the_default_table_applies():
    table = load_overlay(OVERLAY)["diagnostics"]
    assert classify([{"summary": "kaboom", "detail": "the provider panicked"}], table)["class"] == "Fatal"
    assert classify([{"summary": "kaboom", "detail": "the provider panicked"}])["class"] == "Fatal"
    assert classify([{"summary": "creating bucket", "detail": "ThrottlingException: Rate exceeded"}])["class"] \
        == "Throttled"
    expired = classify([{"summary": "Transient: ExpiredToken", "detail": "expired"}], table)
    assert expired["class"] == "Transient" and expired["refresh_credentials"] and expired["code"] == "ExpiredToken"
    assert classify([{"severity": "warning", "summary": "deprecated"}])["class"] == "Fatal"  # no error diagnostic


def test_wp06_concurrency_cap_only(client):
    assert client.description["concurrency"] == {"max_inflight": 8, "rates_per_second": {}, "op_family": {}}


# --------------------------------------------------------------------------- WP-07


def test_wp07_whoami_through_the_identity_data_source(client, control):
    since = last_seq(control)
    got = client.whoami(BACKEND, INSTANCE, "observe")
    assert got["identity"] == {"partition": "fake", "account": "111111111111"}
    assert got["principal"] == "fake:111111111111:user/default"
    assert got["ownership_codec"]["keys"]["managed_by"] == "buldoz:managed-by"
    assert [c["op"] for c in calls_since(control, since)] == ["whoami"]
    assert "ReadDataSource" in client.rpc_log
    client.update_credentials(BACKEND, INSTANCE, "apply", {"account": "222222222222"})
    with pytest.raises(IdentityMismatch, match="account='222222222222'"):
        client.whoami(BACKEND, INSTANCE, "apply")


def test_wp07_without_identity_data_source_refused(plain_cloud, engine, control):
    overlay = load_overlay(OVERLAY)
    del overlay["identity"]
    c = BackendClient("fake", [sys.executable, "-m", "buldoz_fake.provider"], env=provider_env(plain_cloud),
                      plain_overlay=overlay).start()
    try:
        with pytest.raises(IdentityUnavailable, match="no identity data source"):
            c.whoami(BACKEND, INSTANCE, "apply")
    finally:
        c.close()
    path = Path(engine.store_path).parent / "no-identity.json"
    path.write_text(json.dumps(overlay), "utf-8")
    engine.providers["fake"]["plain_overlay"] = str(path)
    result = engine.run("all_types.py")
    assert result["status"] != "finished"
    assert not [c for c in control.control("calls") if c["op"] in ("create", "update", "delete")]


def test_wp07_one_instance_per_backend_and_phase(client, control):
    reader, deployer = "fake:111111111111:role/reader", "fake:111111111111:role/deployer"
    client.update_credentials(BACKEND, INSTANCE, "observe", {"account": INSTANCE["account"], "principal": reader})
    client.update_credentials(BACKEND, INSTANCE, "apply", {"account": INSTANCE["account"], "principal": deployer})
    assert client.whoami(BACKEND, INSTANCE, "observe")["principal"] == reader
    assert client.whoami(BACKEND, INSTANCE, "apply")["principal"] == deployer
    since = last_seq(control)
    done = client.apply(BACKEND, INSTANCE, op="create", type_name="fake:Tagged", desired={"Name": "wp07", "Size": 1},
                        ownership_tags=MARKERS)
    client.observe(BACKEND, INSTANCE, [{"type": "fake:Tagged", "by_ids": [done.identifier]}])
    by_op = {}
    for c in calls_since(control, since):
        by_op.setdefault(c["op"], set()).add(c["principal"])
    assert by_op["create"] == {deployer} and by_op["read"] >= {reader}
    assert reader not in by_op["create"]
    assert len(client._plain._instances) == 2  # one process per (backend, phase)


# --------------------------------------------------------------------------- WP-09


def test_wp09_lost_create_response_no_client_token_no_duplicate(engine, control):
    """EN-30 degraded: retries carry no client token; the first attempt's object
    is found by its ownership markers (ListResource), not deduplicated."""
    control.control("lose_response", op="create", type="fake:Tagged", times=1)
    result = engine.run("errors.py")
    assert_done(result)
    creates = calls_since(control, 0, "create", "fake:Tagged")
    assert creates and all(c["client_token"] is None for c in creates)
    names = [o["properties"]["Name"] for o in control.control("objects", type="fake:Tagged")]
    assert len(names) == len(set(names))
    assert result["stats"]["identified_existing"] >= 1


def test_wp09_expired_credentials_refreshed_then_retried_without_token(client, control):
    """CR-05 degraded: the expiry is classified from the diagnostic; the
    instance restarts with fresh credentials; the retry has no client token."""
    client.update_credentials(BACKEND, INSTANCE, "observe", {"account": INSTANCE["account"], "session": "s1"})
    control.control("expire_credentials", session="s1")
    refreshed = []

    def refresher(backend_id: str, phase: str) -> None:
        refreshed.append(phase)
        client.update_credentials(backend_id, INSTANCE, phase, {"account": INSTANCE["account"], "session": "s2"})

    client.refresher = refresher
    [slot] = client.observe(BACKEND, INSTANCE, [{"type": "fake:Tagged", "by_owner": {"store": "x", "stack": "y"}}])
    assert refreshed == ["observe"] and slot["done"] and not slot["partial"]


def test_wp09_no_change_events(client):
    """EN-41 / DR-05 degraded: no change feed, freshness is max_age only."""
    assert client.events(BACKEND, INSTANCE) is None


def test_wp06_a_not_found_phrase_on_delete_is_success_only_once_the_object_is_gone(client, control):
    """Review of 12-18, finding 11: the default table classifies any
    diagnostic saying "not found" / "does not exist" as `NotFound`, which a
    delete takes as success — but the missing thing may be another object
    (a referenced security group). The plain backend reads the object: still
    there → `Fatal`, never a tombstone over a live object."""
    done = client.apply(BACKEND, INSTANCE, op="create", type_name="fake:Tagged", desired={"Name": "wp06-nf", "Size": 1},
                        ownership_tags=MARKERS)
    [slot] = client.observe(BACKEND, INSTANCE, [{"type": "fake:Tagged", "by_ids": [done.identifier]}])
    prior = {"observed": slot["observations"][0]["properties"]}
    control.control("fail", op="delete", type="fake:Tagged", times=1, error={
        "class": "Fatal", "code": "InvalidGroup.NotFound", "message": "security group sg-1 does not exist"})
    with pytest.raises(ProviderError) as info:
        client.apply(BACKEND, INSTANCE, op="delete", type_name="fake:Tagged", identifier=done.identifier, prior=prior)
    assert info.value.error_class == "Fatal" and "still exists" in info.value.message
    assert [o["pid"] for o in control.control("objects", type="fake:Tagged")] == [done.pid]
    client.apply(BACKEND, INSTANCE, op="delete", type_name="fake:Tagged", identifier=done.identifier, prior=prior)
    assert control.control("objects", type="fake:Tagged") == []


# --------------------------------------------------------------------------- WP-16


def _throttled(control, op: str, times: int = 2, error_class: str = "Throttled") -> None:
    control.control("fail", op=op, type="fake:Tagged", times=times, error={
        "class": error_class, "code": f"Injected{error_class}", "message": "injected", "retry_after": 0.05}
        if error_class == "Throttled" else {"class": error_class, "code": f"Injected{error_class}"})


def _rpcs(client, since: int, name: str) -> int:
    return client.rpc_log[since:].count(name)


def test_wp16_the_provider_retries_throttled_calls_inside(client, control):
    """Real AWS 12-23: IAM throttled a plain update, and nobody sends an
    ApplyResourceChange again (no client token). The provider sends the
    throttled call again inside (05 § Errors in fallback, Retries inside):
    one RPC, three daemon calls, no error for the engine."""
    since, rpcs = last_seq(control), len(client.rpc_log)
    _throttled(control, "create")
    done = client.apply(BACKEND, INSTANCE, op="create", type_name="fake:Tagged",
                        desired={"Name": "wp16", "Size": 1}, ownership_tags=MARKERS)
    assert len(calls_since(control, since, "create", "fake:Tagged")) == 3
    assert len(control.control("objects", type="fake:Tagged")) == 1
    assert _rpcs(client, rpcs, "ApplyResourceChange") == 1

    _throttled(control, "read")
    rpcs = len(client.rpc_log)
    [slot] = client.observe(BACKEND, INSTANCE, [{"type": "fake:Tagged", "by_ids": [done.identifier]}])
    assert slot["done"] and not slot["partial"] and _rpcs(client, rpcs, "ReadResource") == 1
    prior = {"observed": slot["observations"][0]["properties"], "applied": {"Name": "wp16", "Size": 1}}

    since, rpcs = last_seq(control), len(client.rpc_log)
    _throttled(control, "update")
    client.apply(BACKEND, INSTANCE, op="update", type_name="fake:Tagged", desired={"Name": "wp16", "Size": 2},
                 identifier=done.identifier, prior=prior, ownership_tags=MARKERS)
    assert len(calls_since(control, since, "update", "fake:Tagged")) == 3
    assert _rpcs(client, rpcs, "ApplyResourceChange") == 1

    since, rpcs = last_seq(control), len(client.rpc_log)
    _throttled(control, "delete")
    client.apply(BACKEND, INSTANCE, op="delete", type_name="fake:Tagged", identifier=done.identifier, prior=prior)
    assert len(calls_since(control, since, "delete", "fake:Tagged")) == 3
    assert _rpcs(client, rpcs, "ApplyResourceChange") == 1
    assert control.control("objects", type="fake:Tagged") == []


def test_wp16_transient_is_sent_again_inside_only_where_safe(client, control):
    """A Transient request may have been carried out: the provider never sends
    a create again (the executor's lost-create path decides, WP-09); an update
    (put-style) it does."""
    since = last_seq(control)
    _throttled(control, "create", times=1, error_class="Transient")
    with pytest.raises(ProviderError) as info:
        client.apply(BACKEND, INSTANCE, op="create", type_name="fake:Tagged", desired={"Name": "wp16-t", "Size": 1},
                     ownership_tags=MARKERS)
    assert info.value.error_class == "Transient"
    assert len(calls_since(control, since, "create", "fake:Tagged")) == 1
    done = client.apply(BACKEND, INSTANCE, op="create", type_name="fake:Tagged",
                        desired={"Name": "wp16-t", "Size": 1}, ownership_tags=MARKERS)
    [slot] = client.observe(BACKEND, INSTANCE, [{"type": "fake:Tagged", "by_ids": [done.identifier]}])
    prior = {"observed": slot["observations"][0]["properties"], "applied": {"Name": "wp16-t", "Size": 1}}
    since = last_seq(control)
    _throttled(control, "update", error_class="Transient")
    client.apply(BACKEND, INSTANCE, op="update", type_name="fake:Tagged", desired={"Name": "wp16-t", "Size": 2},
                 identifier=done.identifier, prior=prior, ownership_tags=MARKERS)
    assert len(calls_since(control, since, "update", "fake:Tagged")) == 3
    client.apply(BACKEND, INSTANCE, op="delete", type_name="fake:Tagged", identifier=done.identifier, prior=prior)
