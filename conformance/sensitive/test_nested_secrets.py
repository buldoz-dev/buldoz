"""Secrets nested inside a property (◆ review of 12-18, DX audit E1): a
secret in a map (`Environment.Variables.DB_PASSWORD`, a Lambda function's
environment), in a list (`Command[1]`, `Command[2]`) or at a path the
registry marks sensitive below the top level (`Auth.Token`) is compared through
its HMAC at its full path — no perpetual drift — and is never persisted or
printed in clear: rows (SQLite bytes, S3 objects), plan files, `state show`,
the run's JSON output, the journal. Rows written before the fix are
re-scrubbed by the row-schema 1 → 2 upgrade (03 § Migrations).

Program: conformance/fixtures/secrets_nested, with the test-only
`fake:Function` type (fixtures/secrets_nested/fake-function.json)."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

import pytest
from engine.conftest import STACK

import adapter
from sensitive.conftest import PASSWORD, Secrets, leaks

TOKEN = "nested-token-0123456789"
AUTH = "auth-literal-0123456789"
PLAIN = [PASSWORD, TOKEN, f"--password={PASSWORD}", AUTH]
NESTED = [("Environment", "Variables", "DB_PASSWORD"), ("Environment", "Variables", "API_TOKEN"),
          ("Command", 1), ("Command", 2), ("Auth", "Token")]
S3_ENDPOINT = os.environ.get("BULDOZ_TEST_S3_ENDPOINT")
STORE_KINDS = ["sqlite", pytest.param("s3", marks=pytest.mark.skipif(not S3_ENDPOINT,
                                                                     reason="BULDOZ_TEST_S3_ENDPOINT unset"))]


def _at(value: Any, path: tuple) -> Any:
    for step in path:
        value = value[step]
    return value


def _is_hmac(value: Any) -> bool:
    return isinstance(value, dict) and value.get("$t") == "hmac"


class Store:
    """The test's store, SQLite or S3 (made in test mode: the test bucket has
    no default encryption), read raw (no engine view)."""

    def __init__(self, nested: Secrets, kind: str):
        self.nested, self.kind = nested, kind
        if kind == "sqlite":
            self.url = f"sqlite:{nested.store_path}"
            return
        import boto3

        from buldoz_store.s3 import S3Store

        os.environ.setdefault("AWS_ACCESS_KEY_ID", os.environ.get("BULDOZ_TEST_S3_ACCESS_KEY", "buldoz"))
        os.environ.setdefault("AWS_SECRET_ACCESS_KEY", os.environ.get("BULDOZ_TEST_S3_SECRET_KEY", "buldoz-secret"))
        self.bucket = f"e1-{uuid.uuid4().hex[:10]}"
        self.prefix = f"e1-{uuid.uuid4().hex[:8]}"
        self.s3 = boto3.client("s3", endpoint_url=S3_ENDPOINT, region_name="us-east-1")
        self.s3.create_bucket(Bucket=self.bucket)
        self.url = f"s3://{self.bucket}/{self.prefix}?endpoint={S3_ENDPOINT}&region=us-east-1"
        S3Store.init(self.url, {}, test_mode=True).close()

    def init_keys(self) -> None:
        """`bdz state keys init`: the stack's data key exists before the first
        plan file seals the program's sensitive literal (a first apply creates
        the HMAC key, but a stack's data key only when it encrypts a field)."""
        from buldoz_engine.state_cmd import keys_init, keys_session

        store = self.open()
        try:
            with keys_session(store, settings=self.nested.settings, providers=self.nested.providers) as (keys, _):
                keys_init(keys, stacks=[STACK])
        finally:
            store.close()

    def open(self):
        from buldoz_engine.__main__ import open_store

        return open_store(self.url)

    def rows(self) -> dict[str, dict[str, Any]]:
        store = self.open()
        try:
            return {r.address: r.data for r in store.list_resources(STACK, include_gone=True)}
        finally:
            store.close()

    def journal(self, run_ids: list[str]) -> list[dict[str, Any]]:
        from buldoz_store.api import NotFound

        store, out = self.open(), []
        try:
            for run_id in run_ids:
                seq = 1
                while True:
                    try:
                        out.append(store.get_journal(run_id, seq)[0])
                    except NotFound:
                        break
                    seq += 1
        finally:
            store.close()
        return out

    def blob(self) -> bytes:
        """Every byte the store holds: SQLite files, or every S3 object
        (each version, when the server keeps versions)."""
        if self.kind == "sqlite":
            return self.nested.store_bytes()
        out = b""
        try:
            pages = self.s3.get_paginator("list_object_versions").paginate(Bucket=self.bucket, Prefix=self.prefix)
            for page in pages:
                for version in page.get("Versions", []):
                    out += self.s3.get_object(Bucket=self.bucket, Key=version["Key"],
                                              VersionId=version["VersionId"])["Body"].read()
        except Exception:  # noqa: BLE001 - a server without versioning: current objects below
            out = b""
        if not out:
            for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=self.prefix):
                for obj in page.get("Contents", []):
                    out += self.s3.get_object(Bucket=self.bucket, Key=obj["Key"])["Body"].read()
        assert out, "nothing read from the S3 store"
        return out

    def show(self, address: str, reveal: bool = False) -> dict[str, Any]:
        from buldoz_engine.state_cmd import keys_session, state_show

        store = self.open()
        try:
            with keys_session(store, settings=self.nested.settings, providers=self.nested.providers) as (keys, view):
                return state_show(keys, view, STACK, address, reveal=reveal)
        finally:
            store.close()


@pytest.fixture(params=STORE_KINDS)
def store(request, nested) -> Store:
    out = Store(nested, request.param)
    out.init_keys()
    return out


def _job(nested: Secrets, store: Store, **cfg: Any) -> dict[str, Any]:
    return {**nested.job(**cfg), "store": store.url}


def _assert_hidden(row: dict[str, Any]) -> None:
    """Every nested secret is an HMAC in `applied_inputs` and in `observed`,
    the same HMAC (the echo of what was sent)."""
    for path in NESTED:
        applied, observed = _at(row["applied_inputs"], path), _at(row["observed"], path)
        assert _is_hmac(applied), (path, applied)
        assert _is_hmac(observed), (path, observed)
        assert observed["v"] == applied["v"], path
    assert row["observed"]["Environment"]["Variables"]["MODE"] in ("prod", "dev")
    assert row["observed"]["Command"][0] == "serve"


def test_nested_secrets_are_hmacs_and_no_drift(nested, store):
    """A secret in a map and in a list: no drift on re-plan (cached, full
    refresh, after an update that echoes everything back), never in clear
    in the store, the plan files, `state show`, the run outputs or the journal."""
    outputs, run_ids, plan_files = [], [], []

    def command(name: str, job: dict[str, Any], *args: str) -> dict[str, Any]:
        code, out, err = nested.command(name, job, *args)
        assert code in (0, 2), (name, out, err[-3000:])
        outputs.append(json.dumps(out) + err)
        if out.get("run_id"):
            run_ids.append(out["run_id"])
        if out.get("plan_path"):
            plan_files.append(Path(out["plan_path"]))
        return out

    assert command("run", _job(nested, store))["status"] == "finished"
    _assert_hidden(store.rows()["fn"])
    # re-plan: from the cached observation, then from a fresh read
    for refresh in ("auto", "full"):
        planned = command("plan", {**_job(nested, store), "refresh": refresh})
        assert planned["actions"] == [], (refresh, planned["actions"])
    # a refresh rewrites the cached observation from a read
    assert command("refresh", _job(nested, store))["status"] == "refreshed"
    _assert_hidden(store.rows()["fn"])
    # an update (MODE changes) sends every value again; the provider echoes them
    planned = command("plan", _job(nested, store, mode="dev"))
    assert [a["kind"] for a in planned["actions"]] == ["update"], planned["actions"]
    assert {tuple(d["path"]) for d in planned["actions"][0]["diff"]} == {("Environment", "Variables", "MODE")}
    job = {"store": store.url, "providers": nested.providers, "secrets": nested.job()["secrets"],
           "settings": nested.settings}
    applied = command("apply", job, "--plan", planned["plan_path"])
    assert applied["status"] == "finished", applied
    row = store.rows()["fn"]
    _assert_hidden(row)
    assert row["observed"]["Environment"]["Variables"]["MODE"] == "dev"
    for refresh in ("auto", "full"):
        assert command("plan", {**_job(nested, store, mode="dev"), "refresh": refresh})["actions"] == []
    shown = json.dumps(store.show("fn"))
    assert "(sensitive)" in shown
    assert plan_files and all(p.is_file() for p in plan_files)
    found = {
        "store": leaks(store.blob(), PLAIN),
        "plan files": leaks(b"".join(p.read_bytes() for p in plan_files), PLAIN),
        "state show": leaks(shown, PLAIN),
        "outputs": leaks("".join(outputs), PLAIN),
        "journal": leaks(json.dumps(store.journal(run_ids)), PLAIN),
    }
    assert not any(found.values()), found


def test_in_process_plan_never_carries_a_nested_secret(nested):
    """The plan itself (no redactor applied: the in-process result) holds no
    plaintext, also when the object drifted outside next to the secrets: the
    drift is reported on the plain values only."""
    assert nested.run()["status"] == "finished"
    pid = nested.state()["fn"]["data"]["pid"]
    nested.control.control("mutate", pid=pid, patch={
        "Auth": {"Token": AUTH},
        "Environment": {"Variables": {"DB_PASSWORD": PASSWORD, "API_TOKEN": TOKEN, "MODE": "edited"}},
        "Command": ["edited", PASSWORD, f"--password={PASSWORD}"],
    })
    for refresh in ("auto", "full"):
        plan = nested.run(plan_only=True, refresh=refresh)
        assert not leaks(json.dumps(plan), PLAIN), (refresh, leaks(json.dumps(plan), PLAIN))
    [action] = plan["actions"]
    assert action["reason"] == "drift", action
    assert {tuple(d["path"]) for d in action["diff"]} == {("Command",), ("Environment", "Variables", "MODE")}
    command = next(d for d in action["diff"] if d["path"] == ["Command"])
    assert command["observed"][0] == "edited" and _is_hmac(command["observed"][1]), command
    # revert; refresh full: a plain provider sends no change event to make the row stale (EN-41)
    assert nested.run(refresh="full")["status"] == "finished"
    assert nested.run(plan_only=True, refresh="full")["actions"] == []
    assert not leaks(nested.store_bytes(), PLAIN), leaks(nested.store_bytes(), PLAIN)


def test_a_row_written_before_the_fix_is_rescrubbed(nested):
    """Row schema 1 → 2 (03 § Migrations, lazy): a row an older engine wrote
    with the nested echoes in clear is read with them hidden — `state show`,
    the plan — and written back hidden by the next write (`bdz state
    migrate` here)."""
    from buldoz_engine.migrate import ROW_SCHEMA, migrate_all
    from buldoz_store.sqlite import SQLiteStore

    assert nested.run()["status"] == "finished"
    row = nested.state()["fn"]["data"]
    (obj,) = nested.control.control("objects", type="fake:Function")
    clear = {k: obj["all_properties"][k] for k in ("Environment", "Command")}
    assert obj["all_properties"]["Auth"] == {"Token": AUTH}
    adapter.patch_row(nested.store_path, STACK, "fn", {"observed": {**row["observed"], **clear}, "row_schema": 1})
    assert leaks(nested.store_bytes(), [PASSWORD]), "the old row holds the secret in clear"

    shown = json.dumps(Store(nested, "sqlite").show("fn"))
    assert not leaks(shown, PLAIN), leaks(shown, PLAIN)
    plan = nested.run(plan_only=True)
    assert plan["actions"] == [], plan["actions"]
    assert not leaks(json.dumps(plan), PLAIN)

    opened = SQLiteStore.open(nested.store_path)
    try:
        lease = opened.acquire(STACK, "", "exclusive", {"run_id": "migrate", "host": "test", "pid": 1}, 30.0)
        with nested.session() as (_keys, view):
            assert migrate_all(view, STACK, lease.fence) == 1
        opened.release(lease)
    finally:
        opened.close()
    row = nested.state()["fn"]["data"]
    assert row["row_schema"] == ROW_SCHEMA
    _assert_hidden(row)
    assert not leaks(nested.store_bytes(), PLAIN), leaks(nested.store_bytes(), PLAIN)
    assert nested.run(plan_only=True, refresh="full")["actions"] == []


def test_precondition_retry_compares_nested_secrets_through_their_hmac(nested):
    """05 § PreconditionFailed: the plan observed the nested secrets as
    HMACs, the re-read returns them in clear; the intent check hashes them
    at their path, so an untouched object does not refuse the single retry."""
    assert nested.run()["status"] == "finished"
    nested.control.control("fail", op="update", type="fake:Function", error="PreconditionFailed", times=1)
    result = nested.run(mode="dev")
    assert result["status"] == "finished", result
    assert result["stats"]["precondition_retries"] == 1
    assert nested.run(plan_only=True, refresh="full", mode="dev")["actions"] == []


def test_move_sends_no_stored_secret_form(nested):
    """A move rewrites the markers with a tags-only update built from the
    observation: a property holding an HMAC below the top level is not sent
    back (the provider would receive the marker)."""
    assert nested.run()["status"] == "finished"
    moved = nested.run(fn_name="fn2")
    assert moved["status"] == "finished", moved
    (obj,) = nested.control.control("objects", type="fake:Function")
    assert obj["all_properties"]["Environment"]["Variables"]["DB_PASSWORD"] == PASSWORD
    assert obj["all_properties"]["Command"][1] == PASSWORD
    row = nested.state()["fn2"]["data"]
    _assert_hidden(row)
    assert nested.run(plan_only=True, refresh="full", fn_name="fn2")["actions"] == []
    assert not leaks(nested.store_bytes(), PLAIN), leaks(nested.store_bytes(), PLAIN)


def test_rebuild_hides_nested_secrets(nested):
    """A rebuild (13 § Rebuild) reads every object back: the nested echoes of
    what the program sends sensitive are stored as HMACs."""
    assert nested.run()["status"] == "finished"
    old_id = adapter.store_meta(nested.store_path)["store_id"]
    fresh = str(nested.tmp / "rebuilt.db")
    report = adapter.rebuild(str(nested.program_dir / "main.py"), stack=STACK, store_path=fresh,
                             providers=nested.providers, registries={"fake": str(nested.registry)},
                             config=nested.config(), secrets=nested.job()["secrets"],
                             answers={"secrets": list(nested.job()["secrets"])}, settings=nested.settings,
                             store_id=old_id)
    assert report["status"] == "rebuilt", report
    observed = adapter.state(fresh, STACK)["fn"]["data"]["observed"]
    for path in NESTED:
        value = _at(observed, path)
        assert _is_hmac(value) or (isinstance(value, dict) and value.get("$t") == "enc"), (path, value)
    blob = b"".join(p.read_bytes() for p in nested.tmp.glob("rebuilt.db*"))
    assert not leaks(blob, PLAIN), leaks(blob, PLAIN)
    nested.store_path = fresh
    again = nested.run(plan_only=True)
    assert again["status"] == "planned", again["message"]
    assert not leaks(json.dumps(again), PLAIN)


def test_upgrade_of_a_reordered_list_keeps_no_plaintext():
    """The upgrade has no key: a list returned in another order than it was
    sent is replaced by the list as sent (the next read refreshes it)."""
    from buldoz_engine.migrate import hide_nested_echoes

    mark = {"$t": "hmac", "k": "hmac-key-1", "v": "ab" * 32, "ref": "env:X"}
    data = {"applied_inputs": {"Cmd": ["a", mark], "Env": {"V": {"S": mark, "P": "p"}}},
            "observed": {"Cmd": ["s3cret-value", "a"], "Env": {"V": {"S": "s3cret-value", "P": "p"}}}}
    out = hide_nested_echoes(json.loads(json.dumps(data)))
    assert out["observed"] == {"Cmd": ["a", mark], "Env": {"V": {"S": mark, "P": "p"}}}
    assert "s3cret-value" not in json.dumps(out)


def test_nested_echo_masked_wherever_a_list_moves_it():
    """15 *echoed*, in a list a provider reorders: the secret is masked at
    the index it came back at, not only at the index it was sent at."""
    from buldoz_engine.knowledge import hmac_value, mask_echoes

    key = ("k1", b"0" * 32)
    sent = hmac_value(*key, "s3cret-value", "env:X")
    out = mask_echoes({"Cmd": ["s3cret-value", "a", "b"]}, {"Cmd": ["a", sent, "b"]}, key)
    assert "s3cret-value" not in json.dumps(out)
    assert out["Cmd"][0]["v"] == sent["v"] and out["Cmd"][0]["ref"] == "env:X"
    # no key (--no-secrets): the stored HMAC, else nothing
    out = mask_echoes({"Env": {"S": "s3cret-value"}}, {"Env": {"S": sent}}, None,
                      previous={"Env": {"S": sent}})
    assert out == {"Env": {"S": sent}}
    assert mask_echoes({"Env": {"S": "s3cret-value"}}, {"Env": {"S": sent}}, None) == {"Env": {}}


def test_sensitivity_checks_look_below_the_top_level():
    """Registry marks below the top level, program marks below a referenced
    map, the synth `known` answer and the plan rendering: a value holding a
    secret at any depth is sensitive."""
    from buldoz_engine.knowledge import Knowledge
    from buldoz_engine.remote import output_sensitive
    from buldoz_engine.render import fmt_value
    from buldoz_engine.sensitive import registry_covers

    entry = {"properties": {"/Auth/Token": {"sensitive": True}, "/Rules/*/Secret": {"sensitive": True}}}
    assert registry_covers(entry, ["Auth"]) and registry_covers(entry, ["Auth", "Token"])
    assert registry_covers(entry, ["Rules", 0, "Secret"]) and registry_covers(entry, ["Rules"])
    assert not registry_covers(entry, ["Rules", 0, "Name"]) and not registry_covers(entry, ["Name"])
    nodes = {"fn": {"sensitive_paths": [["Environment", "Variables", "API_TOKEN"]]}}
    assert output_sensitive({"$t": "ref", "address": "fn", "path": ["Environment"]}, nodes, {"fn": {}})
    assert output_sensitive({"$t": "ref", "address": "fn", "path": ["Auth"]}, {"fn": {}}, {"fn": entry})
    assert not output_sensitive({"$t": "ref", "address": "fn", "path": ["Name"]}, nodes, {"fn": entry})

    node = {"address": "fn", "type": "fake:Function", "properties": {
        "Name": "f", "Environment": {"Variables": {"S": {"$t": "secret", "ref": "env:X"}, "P": "p"}}}}
    knowledge = Knowledge(nodes={"fn": node}, entries={"fn": {}}, ctx={}, rows={}, observations={},
                          store_id="store", stack=STACK, secrets={"env:X": "s3cret-value"})
    assert "unknown" in knowledge.known({"address": "fn", "path": ["Environment"]})
    assert knowledge.known({"address": "fn", "path": ["Name"]})["value"] == "f"

    shown = fmt_value({"Variables": {"S": {"$t": "hmac", "k": "plan", "v": "ab" * 32}, "P": "p"}})
    assert "(sensitive)" in shown and "abab" not in shown
