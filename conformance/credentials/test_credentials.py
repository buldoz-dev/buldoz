"""CR-01…07 (07 § D): credentials per phase (10)."""

from __future__ import annotations

from engine.conftest import STACK

import adapter
from credentials.conftest import BACKEND, MUTATING, PHASES


def _by_phase(calls):
    out: dict[str, list[dict]] = {}
    for call in calls:
        out.setdefault(call.get("phase"), []).append(call)
    return out


def test_cr01_each_call_made_under_its_phase_identity(phased):
    result = phased.run()
    assert result["status"] == "finished", result
    calls = phased.calls()
    phases = _by_phase(calls)
    assert set(phases) >= set(PHASES), sorted(p for p in phases if p)
    for phase in PHASES:
        principals = {c["principal"] for c in phases[phase]}
        assert principals == {phased.creds.principal(phase)}, (phase, principals)
    ops = {phase: {c["op"] for c in phases[phase]} for phase in PHASES}
    assert "list" in ops["resolve"]                       # the inventory read
    assert "get_secret" in ops["secrets"]                 # the store ref
    assert {"create"} <= ops["apply"] and not (ops["apply"] & {"get_secret"})
    assert not (ops["observe"] & MUTATING) and not (ops["resolve"] & MUTATING)
    engine_calls = [c for c in calls if c.get("phase")]  # the harness seeded the secret itself
    assert all(c["phase"] == "apply" for c in engine_calls if c["op"] in MUTATING)
    # 10 § Identity check: principals per phase in runs.actor
    run = adapter.store_info(phased.store_path, STACK, result["run_id"])["run"]
    assert run["actor"]["principals"] == {p: {BACKEND: phased.creds.principal(p)} for p in PHASES}


def test_cr02_apply_credentials_of_another_account_stop_before_any_apply_call(phased):
    phased.creds.write("apply", account="999999999999")
    result = phased.run()
    assert result["status"] == "refused", result
    assert "phase apply" in result["message"] and "999999999999" in result["message"], result["message"]
    calls = [c for c in phased.calls() if c.get("phase")]
    assert [c["op"] for c in calls if c["phase"] == "apply"] == ["whoami"]
    assert not [c for c in calls if c["op"] in MUTATING]
    assert phased.state() == {}  # nothing written: no run began


def test_cr02_observe_credentials_of_another_account_stop_before_any_observation(phased):
    phased.creds.write("observe", account="999999999999")
    result = phased.run()
    assert result["status"] == "refused" and "phase observe" in result["message"], result
    calls = [c for c in phased.calls() if c.get("phase")]
    assert [c["op"] for c in calls if c["phase"] == "observe"] == ["whoami"]
    assert not [c for c in calls if c["phase"] == "apply"]


def test_cr03_plan_with_store_write_denied_and_no_apply_credentials(phased):
    assert phased.run()["status"] == "finished"
    before_state, before_meta = phased.state(), adapter.store_meta(phased.store_path)
    phased.creds.path("apply").unlink()  # apply credentials absent
    seq = len(phased.calls())
    result = phased.run(plan_only=True, store_read_only=True, size=2)
    assert result["status"] == "planned", result
    assert [a["kind"] for a in result["actions"]] == ["update"]
    assert phased.state() == before_state and adapter.store_meta(phased.store_path) == before_meta
    calls = [c for c in phased.calls()[seq:] if c.get("phase")]
    assert calls and not [c for c in calls if c["phase"] == "apply"]


def _actions(out):
    return {a["address"]: a for a in out["actions"]}


def test_cr04_no_secrets_plan_then_apply_narrows_or_updates(phased, control):
    assert phased.run()["status"] == "finished"

    def no_secrets_plan() -> dict:
        phased.creds.path("secrets").unlink()  # a fork PR job: no secrets credentials at all
        seq = len(phased.calls())
        code, out, err = phased.command("plan", {**phased.job(), "no_secrets": True})
        assert code == 0, (out, err[-3000:])
        assert not [c for c in phased.calls()[seq:] if c.get("phase") == "secrets"]
        action = _actions(out)["s"]
        assert action["kind"] == "update" and action["after"]["Password"]["$t"] == "unknown", action
        phased.creds.write("secrets", session=f"secrets-{seq}")  # the deploy job has them
        return out

    # same secret value → narrowed to no change, nothing sent
    plan = no_secrets_plan()
    seq = len(phased.calls())
    code, out, err = phased.command("apply", phased.job(), "--plan", plan["plan_path"])
    assert code == 0, (out, err[-3000:])
    outcome = next(o for o in out["outcomes"].values() if o["address"] == "s")
    assert outcome["status"] == "narrowed", outcome
    assert not [c for c in phased.calls()[seq:] if c["op"] in MUTATING and c.get("phase")]

    # a new secret value → the planned update is made
    control.cloud("put_secret", uri="ssm:/app/db", value="db-password-v2-0123456789")
    plan = no_secrets_plan()
    seq = len(phased.calls())
    code, out, err = phased.command("apply", phased.job(), "--plan", plan["plan_path"])
    assert code == 0, (out, err[-3000:])
    outcome = next(o for o in out["outcomes"].values() if o["address"] == "s")
    assert outcome["status"] == "done", outcome
    assert [c["op"] for c in phased.calls()[seq:] if c["op"] in MUTATING and c.get("phase")] == ["update"]
    row = phased.state()["s"]["data"]
    assert "db-password-v2" not in str(row)  # stored as an HMAC


def test_cr05_expired_credentials_refreshed_and_retried_with_the_same_client_token(phased, control):
    def expire(_plan):  # after the apply identity check, before the first mutation
        control.control("expire_credentials", session="apply-1")
        phased.creds.write("apply", session="apply-2")  # what a refresh will find

    result = phased.run(settings=phased.settings(_before_execute=expire))
    assert result["status"] == "finished", result
    creates = [c for c in phased.calls() if c["op"] == "create" and c.get("phase") == "apply"]
    tokens: dict[str, list] = {}
    for call in creates:
        tokens.setdefault(call["client_token"], []).append(call.get("error"))
    # each create: refused once as expired then retried with the same token — or, if
    # the other action's refresh came first, sent once with the fresh credentials
    assert len(tokens) == 2 and all(e in (["ExpiredToken", None], [None]) for e in tokens.values()), tokens
    expired = sum(e == ["ExpiredToken", None] for e in tokens.values())
    assert expired >= 1 and result["stats"]["credential_refreshes"] == expired


def test_cr05_refresh_failure_stops_cleanly_then_recover_completes(phased, control):
    def expire(_plan):
        control.control("expire_credentials", session="apply-1")
        phased.creds.path("apply").unlink()  # the refresh will fail

    result = phased.run(settings=phased.settings(_before_execute=expire))
    assert result["status"] == "failed", result
    errors = [o.get("error") or {} for o in result["outcomes"].values()]
    assert any(e.get("code") == "CredentialsExpired" for e in errors), errors
    assert not [c for c in phased.calls() if c["op"] == "create" and not c.get("error")]
    assert adapter.store_info(phased.store_path, STACK)["open_journal"]  # left for recover

    phased.creds.write("apply", session="apply-3")
    recovered = phased.run(recover_only=True)
    assert recovered["status"] == "finished", recovered
    assert not adapter.store_info(phased.store_path, STACK)["open_journal"]
    again = phased.run()
    assert again["status"] == "finished", again
    assert {a["address"] for a in again["actions"]} == {"a", "s"}


def test_cr06_no_credential_material_anywhere(phased, tmp_path):
    code, out, err = phased.command("run", phased.job())
    assert code == 0, (out, err[-3000:])
    code, plan_out, err2 = phased.command("plan", phased.job(size=2))
    assert code == 0, (plan_out, err2[-3000:])
    haystacks = {
        "stdout+stderr": json_dump(out) + err + json_dump(plan_out) + err2,
        "call log": json_dump(phased.calls()),
        "lock file": (phased.program_dir / "buldoz.lock").read_text(),
        "plan file": open(plan_out["plan_path"]).read(),
    }
    for path in sorted(tmp_path.glob("state.db*")):  # rows, journal, runs: the raw database bytes
        haystacks[path.name] = path.read_bytes().decode("latin-1")
    for phase, key in phased.creds.material.items():
        for where, text in haystacks.items():
            assert key not in text, f"{phase} secret key found in {where}"
            assert "FAKEAKID" not in text, f"access key id found in {where}"


def test_cr07_credential_config_changes_do_not_touch_the_plan(phased, tmp_path):
    from credentials.conftest import Creds

    code, out, err = phased.command("plan", phased.job())
    assert code == 0, (out, err[-3000:])
    content = open(out["plan_path"]).read()
    assert "buldoz-observe" not in content and str(phased.creds.root) not in content
    other = Creds(tmp_path / "deploy-creds")
    other_principal = {p: other.principal(p) for p in other.material}
    code, applied, err = phased.command("apply", phased.job(other), "--plan", out["plan_path"],
                                        "--expect-hash", out["plan_hash"])
    assert code == 0 and applied["status"] == "finished", (applied, err[-3000:])
    assert applied["plan_hash"] == out["plan_hash"]
    run = adapter.store_info(phased.store_path, STACK, applied["run_id"])["run"]
    assert run["actor"]["principals"]["apply"] == {BACKEND: other_principal["apply"]}


def json_dump(value) -> str:
    import json

    return json.dumps(value, default=str)
