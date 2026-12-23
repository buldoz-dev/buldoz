"""SC-01…SC-13 and MG-01 (07 § D, step 14; SC-12: plain-provider mode, tf-aws
step 5)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from engine.conftest import SECRETS, STACK

import adapter
from sensitive.conftest import DERIVED, PASSWORD, REGISTRY, TOKEN, Secrets, leaks, passphrase_settings

HMAC_PROPS = {"c": "Value", "conn": "Description", "lit": "Value", "gen": "Value"}


def _is(value, tag):
    return isinstance(value, dict) and value.get("$t") == tag


def _mutations(sec: Secrets) -> list[dict]:
    return [c for c in sec.control.control("calls")
            if c["op"] in ("create", "update", "delete", "tag", "untag", "put_secret")]


# ---------------------------------------------------------------------- SC-01


def test_sc01_sensitivity_propagates(sec):
    """ref, interp, cel and program marks: the rows hold HMACs (applied and
    observed echoes), never plaintext; the next plan is empty (no
    perpetual diff from the echoes)."""
    r = sec.run()
    assert r["status"] == "finished", r["message"]
    rows = sec.state()
    for address, prop in HMAC_PROPS.items():
        data = rows[address]["data"]
        assert _is(data["applied_inputs"][prop], "hmac"), (address, data["applied_inputs"][prop])
        assert _is(data["observed"][prop], "hmac"), (address, data["observed"][prop])
        assert data["observed"][prop]["v"] == data["applied_inputs"][prop]["v"]
    assert rows["conn"]["data"]["applied_inputs"]["Description"]["refs"] == ["env:DB_PASSWORD"]
    assert rows["c"]["data"]["applied_inputs"]["Value"]["refs"] == ["env:DB_PASSWORD"]
    assert _is(rows["s"]["data"]["applied_inputs"]["Password"], "hmac")
    assert rows["s"]["data"]["applied_inputs"]["Password"]["ref"] == "env:DB_PASSWORD"
    assert not leaks(json.dumps(rows), [PASSWORD, TOKEN, *DERIVED, sec.generated()])
    again = sec.run(plan_only=True)
    assert again["actions"] == [], again["actions"]


def test_sc01_derived_value_follows_its_secret(sec):
    """A value derived from a secret carries the refs it came from: a plan
    file applied after the secret changed stops those actions (08 step 6)."""
    assert sec.run()["status"] == "finished"
    code, out, err = sec.command("plan", sec.job(token="literal-token-rotated-0001"))
    assert code == 0, (out, err[-2000:])
    changed = {**SECRETS, "env:DB_PASSWORD": "another-password-0123456789"}
    job = {"store": f"sqlite:{sec.store_path}", "providers": sec.providers, "secrets": changed,
           "settings": sec.settings}
    code, out, err = sec.command("apply", job, "--plan", out["plan_path"])
    # only `lit` changed in the plan; it does not use the secret: applied
    assert out.get("status") in ("finished", "partial"), (code, out, err[-2000:])
    assert {o["address"] for o in out["outcomes"].values() if o["status"] == "done"} == {"lit"}


# ---------------------------------------------------------------------- SC-02


def test_sc02_generated_secret_encrypted_with_bound_aad(sec):
    from buldoz_engine.crypto import EncryptionError

    assert sec.run()["status"] == "finished"
    rows = sec.state()
    field = rows["s"]["data"]["observed"]["Secret"]
    assert _is(field, "enc") and field["k"] == f"{STACK}-key-1"
    plain = sec.generated()
    # the reference to it (`gen`) compares by the same HMAC
    assert rows["gen"]["data"]["applied_inputs"]["Value"]["v"] == field["h"]
    with sec.session() as (keys, _view):
        store_id = keys.store_id
        assert keys.decrypt(STACK, [store_id, STACK, "s", ["observed", "Secret"]], field) == plain
        for aad in ([store_id, STACK, "gen", ["observed", "Secret"]],      # another row
                    [store_id, STACK, "s", ["observed", "Owner"]],         # another path
                    [store_id, "other", "s", ["observed", "Secret"]]):     # another stack
            with pytest.raises(EncryptionError):
                keys.decrypt(STACK, aad, field)


def test_sc02_generated_secret_survives_rewrites(sec):
    """Every rewrite of `observed` (refresh, update) keeps the encrypted
    field: a provider returns a generated secret only once."""
    assert sec.run()["status"] == "finished"
    before = sec.state()["s"]["data"]["observed"]["Secret"]
    assert sec.run(refresh_only=True)["status"] in ("finished", "refreshed"), "refresh"
    assert sec.state()["s"]["data"]["observed"]["Secret"]["h"] == before["h"]
    assert sec.run(token="literal-token-rotated-0001")["status"] == "finished"
    assert sec.state()["s"]["data"]["observed"]["Secret"]["h"] == before["h"]
    assert sec.run(plan_only=True, token="literal-token-rotated-0001")["actions"] == []


def test_sc02_an_output_the_program_marks_is_sealed_whatever_the_provider_says(sec):
    """15 § Sensitivity, 19 PP4 open question 4 (decided 12-23): an output
    named by the node's `sensitive_paths` (`additional_secret_outputs`) the
    provider does not mark is sealed by the executor like a generated secret
    (an `enc` field with its HMAC); a reference to it is stored as that HMAC;
    a refresh never writes it in clear."""
    assert sec.run(with_marked="1")["status"] == "finished"
    rows = sec.state()
    field = rows["marked"]["data"]["observed"]["Endpoint"]
    assert _is(field, "enc")
    (obj,) = [o for o in sec.control.control("objects", type="fake:Tagged")]
    endpoint = obj["all_properties"]["Endpoint"]
    with sec.session() as (keys, _view):
        assert keys.decrypt(STACK, [keys.store_id, STACK, "marked", ["observed", "Endpoint"]], field) == endpoint
    uses = rows["uses"]["data"]["applied_inputs"]["Value"]
    assert _is(uses, "hmac") and uses["v"] == field["h"]
    assert sec.run(refresh_only=True, with_marked="1")["status"] in ("finished", "refreshed")
    after = sec.state()["marked"]["data"]["observed"]["Endpoint"]
    assert _is(after, "enc") or (_is(after, "hmac") and after["v"] == field["h"])
    assert sec.run(plan_only=True, with_marked="1")["actions"] == []
    raw = b"".join(p.read_bytes() for p in Path(sec.store_path).parent.glob(Path(sec.store_path).name + "*"))
    assert endpoint.encode() not in raw


def test_a_plan_from_the_cache_is_not_stale_for_a_generated_secret_no_read_returns(sec):
    """08 apply step 5 (◆ review of 12-18): a plan served from the cache
    (`--refresh=none`, or `auto` within `max_age`) hashes the row's observation,
    which keeps the generated secret from the create's response; the apply's
    read never returns it. That field is left out of the hash on both sides,
    so the action is not stopped as "changed since plan"."""
    assert sec.run()["status"] == "finished"
    code, planned, err = sec.command("plan", {**sec.job(owner="owner-2"), "refresh": "none"})
    assert code == 0, (planned, err[-2000:])
    assert {a["address"] for a in planned["actions"]} >= {"s"}
    job = {"store": f"sqlite:{sec.store_path}", "providers": sec.providers, "secrets": SECRETS,
           "settings": sec.settings}
    code, out, err = sec.command("apply", job, "--plan", planned["plan_path"])
    assert code == 0, (out, err[-2000:])
    assert {o["address"]: o["status"] for o in out["outcomes"].values()} == {"s": "done", "gen": "done"}
    # an object changed outside since the plan still stops its action
    assert sec.run()["status"] == "finished"
    code, planned, err = sec.command("plan", {**sec.job(owner="owner-3"), "refresh": "none"})
    assert code == 0, (planned, err[-2000:])
    sec.control.control("mutate", pid=sec.state()["s"]["data"]["pid"], patch={"Owner": "edited-outside"})
    code, out, err = sec.command("apply", job, "--plan", planned["plan_path"])
    stopped = {o["address"]: o["status"] for o in out["outcomes"].values()}
    assert stopped["s"] == "stale", (out, err[-2000:])


def test_the_precondition_retry_compares_a_sensitive_value_as_its_hmac(sec):
    """05 § PreconditionFailed (review of 12-18): the plan observed the
    sensitive value as an HMAC, the re-read returns it in clear; the intent
    check hashes the read before comparing, so an untouched sensitive value
    does not refuse the single retry."""
    assert sec.run()["status"] == "finished"
    sec.control.control("fail", op="update", type="fake:Single", error="PreconditionFailed", times=1)
    result = sec.run(token="literal-token-rotated-0001")
    assert result["status"] == "finished", result
    assert {o["address"]: o["status"] for o in result["outcomes"].values()} == {"lit": "done"}
    assert result["stats"]["precondition_retries"] == 1
    # a sensitive value changed outside since the plan still refuses it
    pid = sec.state()["lit"]["data"]["pid"]
    sec.control.control("fail", op="update", type="fake:Single", error="PreconditionFailed", times=1)
    hook = lambda plan: sec.control.control("mutate", pid=pid, patch={"Value": "edited-outside-0001"})  # noqa: E731
    result = sec.run(token="literal-token-rotated-0002", settings={**sec.settings, "_before_execute": hook})
    [lit] = result["outcomes"].values()
    assert lit["status"] == "failed" and "changed during apply" in lit["error"]["message"], lit


# ---------------------------------------------------------------------- SC-03


def test_sc03_diff_never_decrypts(sec, monkeypatch):
    from buldoz_engine.crypto import Keys

    assert sec.run()["status"] == "finished"

    def boom(*_a, **_k):
        raise AssertionError("the diff decrypted a field")

    monkeypatch.setattr(Keys, "decrypt", boom)
    assert sec.run(plan_only=True)["actions"] == []
    changed = sec.run(plan_only=True, token="literal-token-rotated-0001")
    assert [a["address"] for a in changed["actions"]] == ["lit"]


def test_sc03_no_secrets_plans_by_envelope(sec):
    """Without the secrets phase there is no HMAC key: every HMAC-compared
    path is an unknown planned as `update`. (`gen` compares the HMAC stored
    with `s`'s encrypted field: no key needed, nothing to plan.)"""
    assert sec.run()["status"] == "finished"
    plan = sec.run(plan_only=True, no_secrets=True)
    assert plan["status"] == "planned", plan["message"]
    by_address = {a["address"]: a for a in plan["actions"]}
    assert set(by_address) == {"s", "conn", "c", "lit"}, sorted(by_address)
    for action in by_address.values():
        assert action["kind"] == "update", action
    # `lit` (a sensitive literal) and `c` (a cel over the secret) cannot travel in a
    # plan file made without secrets: the apply has no program (proposal)
    for cfg in ({}, {"with_lit": "0"}):
        code, out, err = sec.command("plan", sec.job(no_secrets=True, **cfg))
        assert code != 0 and out.get("code") == "planfile.sensitive_literal", (code, out, err[-1500:])


def test_sc03_no_secrets_plan_file_narrowed_at_apply(sec):
    """A --no-secrets plan file applied with the secrets phase: every
    may-update narrows to nothing, no call mutates. (A sensitive literal, or a
    cel over a secret, cannot travel in such a file: refused, see above.)"""
    cfg = {"with_lit": "0", "with_cel": "0"}
    assert sec.run(**cfg)["status"] == "finished"
    code, out, err = sec.command("plan", sec.job(no_secrets=True, **cfg))
    assert code == 0, (out, err[-1500:])
    assert {a["address"] for a in out["actions"]} == {"s", "conn"}
    before = len(_mutations(sec))
    job = {"store": f"sqlite:{sec.store_path}", "providers": sec.providers, "secrets": SECRETS,
           "settings": sec.settings}
    code, applied, err = sec.command("apply", job, "--plan", out["plan_path"])
    # without the HMAC key the plan job cannot authenticate the file (08 § Apply step 1 ◆)
    assert (code, applied.get("code")) == (1, "planfile.unauthenticated"), (applied, err[-1500:])
    code, applied, err = sec.command("apply", job, "--plan", out["plan_path"], "--expect-hash", out["plan_hash"])
    assert code == 0 and applied["status"] == "finished", (applied, err[-1500:])
    assert {o["status"] for o in applied["outcomes"].values()} <= {"narrowed", "done", "skipped"}, applied
    assert len(_mutations(sec)) == before, _mutations(sec)[before:]
    assert sec.run(plan_only=True, **cfg)["actions"] == []


# ---------------------------------------------------------------------- SC-04


def test_sc04_sink_written_before_row(sec):
    r = sec.run(with_sink="1")
    assert r["status"] == "finished", r["message"]
    row = sec.state()["sunk"]["data"]
    value = row["observed"]["Secret"]
    assert _is(value, "hmac") and value.get("ref") == "ssm:fake.default@/sc/sunk", value
    calls = [c["op"] for c in sec.control.control("calls") if c["op"] in ("create", "put_secret")]
    assert "put_secret" in calls
    stored = sec.control.cloud("get_secret", uri="ssm:/sc/sunk")
    (obj,) = [o for o in sec.control.control("objects", type="fake:Secretive")
              if o["all_properties"]["Owner"] == "owner-2"]
    assert obj["all_properties"]["Secret"] in json.dumps(stored)
    # crash between the sink write and the row: EN-29 (crash suite)


# ---------------------------------------------------------------------- SC-05


def test_sc05_no_plaintext_anywhere(sec):
    """Store files, journal, plan artifact, lock file, logs and --json output
    of a full run, with a provider error echoing the secret."""
    sec.control.control("fail", op="create", type="fake:Single",
                        error={"class": "Invalid", "message": f"value {PASSWORD} rejected (x-{PASSWORD})"})
    code, out1, err1 = sec.command("run", sec.job())
    code2, out2, err2 = sec.command("run", sec.job())
    code3, out3, err3 = sec.command("plan", sec.job(token="literal-token-rotated-0001"))
    assert code3 == 0, (out3, err3[-2000:])
    plain = [PASSWORD, TOKEN, "literal-token-rotated-0001", *DERIVED, sec.generated()]
    found = {
        "store": leaks(sec.store_bytes(), plain),
        "stdout+stderr": leaks(json.dumps([out1, out2, out3]) + err1 + err2 + err3, plain),
        "plan": leaks(Path(out3["plan_path"]).read_bytes(), plain),
        "lock": leaks(b"".join(p.read_bytes() for p in sec.program_dir.glob("*.lock")), plain),
    }
    run_ids = [o.get("run_id") for o in (out1, out2) if o.get("run_id")]
    found["journal"] = leaks(json.dumps([adapter.journal(sec.store_path, r) for r in run_ids]), plain)
    assert not any(found.values()), found
    assert "(sensitive)" in json.dumps(out1) + err1  # the error was redacted, not dropped


# ---------------------------------------------------------------------- SC-06 / SC-07


def test_sc06_sensitive_lookup_refused():
    """The lock refuses a sensitive lookup result unless it is a secret ref
    (06 § Lock file; the synth RPC answers LookupFailed: SY tests)."""
    from buldoz_engine.lock import LockFile, SensitiveValue

    lock = LockFile()
    with pytest.raises(SensitiveValue):
        lock.put("lookup:fake.thing", {"kind": "fake"}, {"name": "x"}, {"password": "p4ss-0123456789"}, sensitive=True)
    lock.put("lookup:fake.thing", {"kind": "fake"}, {"name": "y"}, {"$t": "secret", "ref": "ssm:/x"}, sensitive=True)
    assert "p4ss-0123456789" not in json.dumps(lock.data)


def test_sc07_nonsensitive_listed_with_origin(sec):
    plan = sec.run(plan_only=True)
    listed = [n for n in plan["summary"].get("nonsensitive", []) if n["address"] == "open"] or \
        [n for n in plan["inputs"].get("nonsensitive", []) if n["address"] == "open"]
    assert listed and listed[0]["origin"]["file"].endswith("main.py"), plan["summary"]
    assert sec.run()["status"] == "finished"
    assert sec.state()["open"]["data"]["applied_inputs"]["Value"] == "visible-value-0123"


# ---------------------------------------------------------------------- SC-08


def test_sc08_full_mode(tmp_path, fake_cloud, control):
    from buldoz_engine.state_cmd import state_list

    sec = Secrets(tmp_path, fake_cloud, control, passphrase_settings("full"))
    r = sec.run()
    assert r["status"] == "finished", r["message"]
    assert sec.run(plan_only=True)["actions"] == []
    blob = sec.store_bytes()
    # (pids stay in clear, 15 § mode: full: they carry the type and natural keys like `sc-lit`)
    clear = ["owner-1", "sc-conn", "visible-value-0123", "Description", "applied_inputs"]
    assert not leaks(blob, clear + [PASSWORD, TOKEN, *DERIVED, sec.generated()])
    with sec.session() as (_keys, view):
        listed = state_list(view, STACK)
        assert {i["address"] for i in listed} >= {"s", "conn", "c", "lit", "gen", "open"}
        assert all("type" in i for i in listed)
    no_rights = {"encryption": {**sec.settings["encryption"], "passphrase": "wrong"}}
    with sec.session(no_rights) as (_keys, view):
        listed = state_list(view, STACK)
        assert listed and all(i.get("sealed") and "type" not in i for i in listed), listed


# ---------------------------------------------------------------------- SC-09


def test_sc09_rotation_rekey_delete(sec):
    from buldoz_engine.crypto import EncryptionError
    from buldoz_engine.state_cmd import delete_key, rekey, rotate_key, state_show

    assert sec.run()["status"] == "finished"
    plain = sec.generated()
    with sec.session() as (keys, view):
        new = rotate_key(keys, STACK)
        assert new == f"{STACK}-key-2"
        # old fields stay readable
        assert state_show(keys, view, STACK, "s", reveal=True)["data"]["observed"]["Secret"] == plain
        with pytest.raises(EncryptionError) as exc:
            delete_key(keys, f"{STACK}-key-1", plan_max_age_s=0)
        assert exc.value.code == "key_in_use"
    # the next write re-encrypts under the active key
    assert sec.run(refresh_only=True)["status"] in ("finished", "refreshed")
    assert sec.state()["s"]["data"]["observed"]["Secret"]["k"] == f"{STACK}-key-2"
    with sec.session() as (keys, view):
        rotate_key(keys, STACK)
        assert rekey(keys, view, STACK) >= 1
        assert sec_fields(sec) == {f"{STACK}-key-3"}
        assert state_show(keys, view, STACK, "s", reveal=True)["data"]["observed"]["Secret"] == plain
        delete_key(keys, f"{STACK}-key-1", plan_max_age_s=0)
        with pytest.raises(EncryptionError):
            delete_key(keys, f"{STACK}-key-3", plan_max_age_s=0)  # the active key


def sec_fields(sec: Secrets) -> set[str]:
    from buldoz_engine.crypto import enc_fields

    return {f["k"] for row in sec.state().values() for _, f in enc_fields(row["data"])}


# ---------------------------------------------------------------------- SC-10


def test_sc10_per_stack_decrypt_rights(sec_kms):
    from buldoz_engine.crypto import EncryptionError
    from buldoz_engine.state_cmd import state_show

    sec = sec_kms
    assert sec.run()["status"] == "finished"
    assert sec.run(stack="other", region="eu-west-1")["status"] == "finished"
    sec.control.control("kms_restrict", principal="ambient", stacks=[STACK, "*"])
    with sec.session() as (keys, view):
        shown = state_show(keys, view, STACK, "s", reveal=True)
        assert isinstance(shown["data"]["observed"]["Secret"], str)
        with pytest.raises(EncryptionError) as exc:
            state_show(keys, view, "other", "s", reveal=True)
        assert exc.value.code == "denied"


# ---------------------------------------------------------------------- SC-11


def test_sc11_move_reencrypts(sec):
    """Inside a stack (between stacks: step 15): the moved row's encrypted
    field is re-encrypted for its new address; without keys → refused."""
    from buldoz_engine.state_cmd import state_show

    assert sec.run()["status"] == "finished"
    plain = sec.generated()
    r = sec.run(s_name="s2")
    assert r["status"] == "finished", r["message"]
    rows = sec.state()
    field = rows["s2"]["data"]["observed"]["Secret"]
    assert _is(field, "enc")
    with sec.session() as (keys, view):
        assert state_show(keys, view, STACK, "s2", reveal=True)["data"]["observed"]["Secret"] == plain
    assert sec.run(plan_only=True, s_name="s2")["actions"] == []


@pytest.fixture
def plain_sec(tmp_path, fake_cloud, control) -> Secrets:  # noqa: F811 - fixtures
    """The secrets program against the fake as a plain Terraform provider."""
    import buldoz_fake

    control.control("extension", on=False)
    return Secrets(tmp_path, fake_cloud, control, passphrase_settings(),
                   plain_overlay=Path(buldoz_fake.__file__).parent / "overlays" / "fake.json")


def test_sc12_plain_provider_mode(plain_sec, monkeypatch):
    """A plain provider plans an update from its prior state as it stored it:
    the generated secret, stored ``enc``, goes back decrypted to
    ``PlanResourceChange`` — at plan time (tf-aws step 5) and at apply —
    and nowhere else (plan, store)."""
    from buldoz_engine import plain as plain_mod

    sec = plain_sec
    cfg = {"with_lit": "0", "with_cel": "0"}
    assert sec.run(**cfg)["status"] == "finished"
    generated = sec.generated()
    assert _is(sec.state()["s"]["data"]["observed"]["Secret"], "enc")

    priors: list[tuple[str, object]] = []
    real = plain_mod.PlainBackend._change

    def spy(self, inst, type_name, config, **kwargs):
        import sys

        out = real(self, inst, type_name, config, **kwargs)
        if type_name == "fake:Secretive" and kwargs["op"] == "update":  # caller: plan_resource or apply
            priors.append((sys._getframe(1).f_code.co_name, (out[0] or {}).get("Secret")))
        return out

    monkeypatch.setattr(plain_mod.PlainBackend, "_change", spy)
    rotated = {"env:DB_PASSWORD": "rotated-password-0123456789"}
    plan = sec.run(plan_only=True, secrets=rotated, **cfg)
    assert "s" in {a["address"] for a in plan["actions"]}
    assert not any("provider's own plan" in w["message"] for w in plan["summary"]["warnings"])
    assert priors == [("plan_resource", generated)]  # the plan-time provider plan
    assert not leaks(json.dumps(plan), [generated])
    priors.clear()
    assert sec.run(secrets=rotated, **cfg)["status"] == "finished"
    assert ("apply", generated) in priors
    assert not leaks(sec.store_bytes(), [generated, rotated["env:DB_PASSWORD"]])
    assert sec.run(plan_only=True, secrets=rotated, **cfg)["actions"] == []


def test_sc12_no_secrets_plans_without_the_provider_and_the_apply_replans(plain_sec):
    """``--no-secrets``: no data key, no secret values — the provider cannot be
    given the prior secret nor the desired one: those resources are planned
    by the engine (envelope, SC-03) with a warning, and the apply (secrets
    phase) plans them with the provider before sending anything."""
    sec = plain_sec
    cfg = {"with_lit": "0", "with_cel": "0"}
    assert sec.run(**cfg)["status"] == "finished"
    code, out, err = sec.command("plan", sec.job(no_secrets=True, **cfg))
    assert code == 0, (out, err[-1500:])
    assert {a["address"] for a in out["actions"]} == {"s", "conn"}
    [warning] = [w["message"] for w in out["summary"]["warnings"] if "provider's own plan" in w["message"]]
    assert "s" in warning.split(": ", 1)[1]
    before = len(_mutations(sec))
    job = {"store": f"sqlite:{sec.store_path}", "providers": sec.providers, "secrets": SECRETS,
           "settings": sec.settings}
    code, applied, err = sec.command("apply", job, "--plan", out["plan_path"], "--expect-hash", out["plan_hash"])
    assert code == 0 and applied["status"] == "finished", (applied, err[-1500:])
    assert {o["status"] for o in applied["outcomes"].values()} <= {"narrowed", "done", "skipped"}, applied
    assert len(_mutations(sec)) == before, _mutations(sec)[before:]
    assert sec.run(plan_only=True, **cfg)["actions"] == []


# ---------------------------------------------------------------------- SC-13


def test_sc13_s3_bucket_without_default_encryption_refused():
    import os
    import uuid

    endpoint = os.environ.get("BULDOZ_TEST_S3_ENDPOINT")
    if not endpoint:
        pytest.skip("BULDOZ_TEST_S3_ENDPOINT unset")
    import boto3

    from buldoz_store.s3 import S3Store

    os.environ.setdefault("AWS_ACCESS_KEY_ID", os.environ.get("BULDOZ_TEST_S3_ACCESS_KEY", "buldoz"))
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", os.environ.get("BULDOZ_TEST_S3_SECRET_KEY", "buldoz-secret"))
    bucket = f"sc13-{uuid.uuid4().hex[:10]}"
    boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1").create_bucket(Bucket=bucket)
    with pytest.raises(ValueError, match="default encryption"):
        S3Store.init(f"s3://{bucket}/sc13?endpoint={endpoint}&region=us-east-1",
                     {"require_bucket_encryption": True})


# ---------------------------------------------------------------------- MG-01


def test_mg01_lazy_upgrade_and_refusal(sec, monkeypatch):
    import buldoz_engine.migrate as migrate
    import buldoz_store.api as store_api
    import buldoz_store.sqlite as store_sqlite

    n = migrate.ROW_SCHEMA
    assert sec.run()["status"] == "finished"            # version N writes the store
    assert {r["data"].get("row_schema") for r in sec.state().values()} == {n}

    # version N+1: row schema N+1 adds a field on read
    monkeypatch.setattr(migrate, "ROW_SCHEMA", n + 1)
    monkeypatch.setattr(migrate, "UPGRADES", {**migrate.UPGRADES, n: lambda d: {**d, "upgraded": True}})
    monkeypatch.setattr(store_api, "SUPPORTED_STATE_VERSION", n + 1)
    monkeypatch.setattr(store_sqlite, "SUPPORTED_STATE_VERSION", n + 1)
    assert sec.run(plan_only=True)["actions"] == []    # reads upgraded rows, writes nothing
    assert {r["data"].get("row_schema") for r in sec.state().values()} == {n}
    assert sec.run(token="literal-token-rotated-0001")["status"] == "finished"
    rows = sec.state()
    assert rows["lit"]["data"]["row_schema"] == n + 1 and rows["lit"]["data"]["upgraded"] is True
    assert rows["c"]["data"].get("row_schema") == n     # untouched rows stay as they were (lazy)
    assert adapter.store_meta(sec.store_path)["state_version"] == n + 1

    # back to version N: the store touched by N+1 is refused
    monkeypatch.setattr(migrate, "ROW_SCHEMA", n)
    monkeypatch.setattr(migrate, "UPGRADES", {k: v for k, v in migrate.UPGRADES.items() if k < n})
    monkeypatch.setattr(store_api, "SUPPORTED_STATE_VERSION", n)
    monkeypatch.setattr(store_sqlite, "SUPPORTED_STATE_VERSION", n)
    with pytest.raises(Exception, match="(?i)upgrade buldoz"):
        sec.run(token="literal-token-rotated-0002")


# ---------------------------------------------------------------------- rebuild (step 13 × 15)


def test_rebuild_keeps_storage_classes(sec):
    """A stack rebuilt into a new store (same store id, 13 § Rebuild) under
    store keys: sensitive values read back are never stored in plaintext —
    echoes of what the program sends sensitive as HMACs, provider-marked
    sensitive values as encrypted fields — and the next plan is quiet on them."""
    assert sec.run()["status"] == "finished"
    old_id = adapter.store_meta(sec.store_path)["store_id"]
    plain = [PASSWORD, TOKEN, *DERIVED, sec.generated()]
    fresh = str(sec.tmp / "rebuilt.db")
    report = adapter.rebuild(str(sec.program_dir / "main.py"), stack=STACK, store_path=fresh,
                             providers=sec.providers, registries={"fake": str(REGISTRY)}, config=sec.config(),
                             secrets=SECRETS,
                             answers={"secrets": list(SECRETS)}, settings=sec.settings, store_id=old_id)
    assert report["status"] == "rebuilt", report
    rows = adapter.state(fresh, STACK)
    assert set(rows) >= {"s", "conn", "c", "lit", "gen"}, sorted(rows)
    for address, prop in HMAC_PROPS.items():
        value = rows[address]["data"]["observed"].get(prop)
        assert value is None or _is(value, "hmac") or _is(value, "enc"), (address, prop, value)
    secret = rows["s"]["data"]["observed"].get("Secret")
    assert secret is None or _is(secret, "enc"), secret
    blob = b"".join(p.read_bytes() for p in sec.tmp.glob("rebuilt.db*"))
    assert not leaks(blob, plain), leaks(blob, plain)
    sec.store_path = fresh
    again = sec.run(plan_only=True)
    assert again["status"] == "planned", again["message"]
    assert not leaks(json.dumps(again), plain)
