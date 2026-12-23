"""CL-01…05 and the exit codes of 13 (step 18), through the real `bdz`."""

from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

import adapter
from cli.conftest import BDZ, clean_env

STACK = "demo-dev"


def _synth(project, *args: str, env: dict[str, str] | None = None) -> dict:
    result = project.bdz("synth", "--json", *args, env=env)
    assert result.code == 0, result.stderr + result.stdout
    return result.event("synth")["ir"]


def _stage(ir: dict) -> str:
    value = ir["outputs"]["stage"]
    return value["v"] if isinstance(value, dict) and "v" in value else value


# --------------------------------------------------------------------------- CL-01


PRECEDENCE_ENV = """
[env.prod]
config = { stage = "prod" }
store = { url = "sqlite:.buldoz/prod.db" }
[env.prod.project]
stack = "envstack-{stage}"
"""


def test_cl01_precedence_flag_variable_env_top_default(project):
    project.write_toml(PRECEDENCE_ENV)
    variables = {"BULDOZ_ENV": "prod", "BULDOZ_CONFIG_STAGE": "var", "BULDOZ_STACK": "varstack",
                 "BULDOZ_STORE": "sqlite:.buldoz/var.db"}
    flags = ["-e", "prod", "-c", "stage=flag", "-s", "flagstack", "--store", "sqlite:.buldoz/flag.db"]

    # config value and stack: flag > variable > [env.prod] > top level
    ir = _synth(project, *flags, env=variables)
    assert (_stage(ir), ir["stack"]) == ("flag", "flagstack")
    ir = _synth(project, env=variables)
    assert (_stage(ir), ir["stack"]) == ("var", "varstack")
    ir = _synth(project, "-e", "prod")
    assert (_stage(ir), ir["stack"]) == ("prod", "envstack-prod")
    ir = _synth(project)
    assert (_stage(ir), ir["stack"]) == ("dev", "demo-dev")

    # store: flag > variable > [env.prod] > top level > default
    def store_url(*args: str, env: dict[str, str] | None = None) -> str:
        for db in (project.root / ".buldoz").glob("*.db"):  # synth above created the local stores
            db.unlink()
        result = project.bdz("state", "init", "--json", *args, env=env)
        assert result.code == 0, result.stderr
        return result.event("state_init")["url"]

    root = project.root
    assert store_url("--store", "sqlite:.buldoz/flag.db", env=variables) == f"sqlite:{root}/.buldoz/flag.db"
    assert store_url(env=variables) == f"sqlite:{root}/.buldoz/var.db"
    assert store_url("-e", "prod") == f"sqlite:{root}/.buldoz/prod.db"
    assert store_url() == f"sqlite:{root}/.buldoz/state.db"  # the top level names the default here
    project.write_toml(PRECEDENCE_ENV.replace('store = { url = "sqlite:.buldoz/prod.db" }\n', ""))
    text = (root / "buldoz.toml").read_text().replace('[store]\nurl = "sqlite:.buldoz/state.db"\n', "")
    (root / "buldoz.toml").write_text(text)
    assert store_url() == f"sqlite:{root}/.buldoz/state.db"  # built-in default


# --------------------------------------------------------------------------- CL-02


def test_cl02_env_overlay_key_by_key_and_config_flag(project):
    project.write_toml('\n[env.prod]\nconfig = { stage = "prod" }\n')
    ir = _synth(project, "-e", "prod")
    # [env.prod] config replaced stage only: the provider keys of [config] stay
    assert _stage(ir) == "prod"
    [backend] = ir["backends"].values()
    assert backend["config"]["region"] == "eu-west-3"
    # -c overrides one [config] key, typed when it is a TOML value
    ir = _synth(project, "-e", "prod", "-c", "stage=cli", "-s", "demo-dev")
    assert _stage(ir) == "cli"
    unknown = project.bdz("synth", "-e", "staging")
    assert unknown.code == 1 and "staging" in unknown.stderr


# --------------------------------------------------------------------------- CL-03


def test_cl03_target(project):
    assert project.bdz("apply", "--yes").code == 0
    before = {a: r["data"]["observed"] for a, r in project.state().items()}
    exports_before = adapter.exports(project.store_path, STACK)

    plan = project.bdz("plan", "--json", "--target", "net", "-c", "v=2", "-c", "stage=qa", "-s", STACK)
    assert plan.code == 0, plan.stderr
    event = plan.event("plan")
    assert {(a["kind"], a["address"]) for a in event["actions"]} == {("update", "net/other")}
    assert event["subtrees"] == ["net"]
    assert [(s["address"], s["reason"]) for s in event["summary"]["skipped"]] == [("base", "outside target")]
    assert [(b["address"], b["cause"]) for b in event["summary"]["blocked"]] == [("net/named", "outside_target")]

    applied = project.bdz("apply", "--yes", "--json", "--target", "net", "-c", "v=2", "-c", "stage=qa",
                          "-s", STACK)
    assert applied.code == 0, applied.stderr + applied.stdout
    result = applied.event("apply")
    assert {o["address"]: o["status"] for o in result["outcomes"].values()} == {"net/other": "done"}
    after = {a: r["data"]["observed"] for a, r in project.state().items()}
    assert after["net/other"]["Size"] == 2
    assert after["base"] == before["base"] and after["net/named"] == before["net/named"]
    # leases on the target subtree only
    run = adapter.store_info(project.store_path, STACK, result["run_id"])["run"]
    assert run["subtrees"] == ["net"]
    # exports not written, and said so
    assert adapter.exports(project.store_path, STACK) == exports_before
    assert any("exports" in w["message"] for w in event["summary"]["warnings"])

    # a targeted plan file: preconditions cover the target and its dependencies (base), outside the lease
    planned = project.bdz("plan", "--json", "--target", "net", "-c", "v=3", "-s", STACK).event("plan")
    applied = project.bdz("apply", planned["plan_path"], "--json")
    assert applied.code == 0, applied.stderr + applied.stdout
    assert project.state()["net/other"]["data"]["observed"]["Size"] == 3


# --------------------------------------------------------------------------- CL-04


def test_cl04_exit_0_1_2(project):
    assert project.bdz("plan").code == 0  # changes, no --detailed-exitcode
    assert project.bdz("plan", "--detailed-exitcode").code == 2
    assert project.bdz("apply", "--yes").code == 0
    assert project.bdz("apply", "--yes").code == 0  # nothing to do
    assert project.bdz("plan", "--detailed-exitcode").code == 0
    assert project.bdz("plan", "-e", "nope").code == 1
    # a usage error is an error (1), never 2 ("changes planned" for CI)
    bad = project.bdz("plan", "--detailed-exitcode", "--refresh=bogus")
    assert bad.code == 1 and "--refresh" in bad.stderr
    assert project.bdz("plan", "--no-such-flag").code == 1
    bad = project.bdz("plan", "--json", "--refresh=bogus")
    assert bad.code == 1 and bad.events[-1] == {"event": "exit", "code": 1}
    assert bad.events[0]["event"] == "error" and "--refresh" in bad.events[0]["message"]
    assert project.bdz("--version").code == 0
    # apply without a terminal and without --yes: refused before any mutation
    declined = project.bdz("apply", "-c", "v=3", "-s", STACK)
    assert declined.code == 1 and "--yes" in declined.stderr
    assert project.state()["base"]["data"]["observed"]["Size"] == 1


def test_cl04_exit_3_strict(project, control):
    assert project.bdz("apply", "--yes").code == 0
    control.control("mutate", pid=project.state()["base"]["data"]["pid"], patch={"Size": 9})
    result = project.bdz("plan", "--strict", "--json")
    assert result.code == 3
    assert any(f["kind"] == "drift" for f in result.event("plan")["summary"]["strict_findings"])
    assert project.bdz("plan").code == 0  # without --strict the drift is planned for revert


def test_cl04_exit_4_stale_and_already_applied(project):
    assert project.bdz("apply", "--yes").code == 0
    plan = project.bdz("plan", "--json", "-c", "v=2", "-s", STACK)
    path = plan.event("plan")["plan_path"]
    digest = plan.event("plan")["plan_hash"]
    assert project.bdz("apply", path, "--expect-hash", "sha256:" + "0" * 64).code == 1
    assert project.bdz("apply", path, "--expect-hash", digest).code == 0
    again = project.bdz("apply", path)
    assert again.code == 4 and "already applied" in again.stderr

    stale = project.bdz("plan", "--json", "-c", "v=3", "-s", STACK).event("plan")["plan_path"]
    assert project.bdz("apply", "--yes", "-c", "v=4", "-s", STACK).code == 0  # rows change under the plan
    result = project.bdz("apply", stale, "--json")
    assert result.code == 4
    assert result.event("apply")["status"] == "stale"

    # in-process apply pinned to an expected hash that no longer matches: nothing applied
    mismatch = project.bdz("apply", "--yes", "--expect-hash", digest, "-c", "v=5", "-s", STACK)
    assert mismatch.code == 4
    assert project.state()["base"]["data"]["observed"]["Size"] == 4


def test_cl04_exit_5_lease_held(project):
    assert project.bdz("apply", "--yes").code == 0
    release = adapter.hold_lease(project.store_path, STACK)
    try:
        result = project.bdz("apply", "--yes", "--lock-timeout", "PT1S", "-c", "v=2", "-s", STACK)
        assert result.code == 5, result.stderr
        assert "lease" in result.stderr
    finally:
        release()


def test_cl04_exit_6_partial(project, control):
    assert project.bdz("apply", "--yes").code == 0
    control.control("fail", op="update", type="fake:Named", error="Invalid", times=1)
    result = project.bdz("apply", "--yes", "--json", "-c", "v=2", "-s", STACK)
    assert result.code == 6, result.stderr
    statuses = {o["address"]: o["status"] for o in result.event("apply")["outcomes"].values()}
    assert statuses["net/named"] == "failed"
    assert statuses["base"] == "done" and statuses["net/other"] == "done"


# --------------------------------------------------------------------------- CL-05


def test_cl05_provider_kind_twice_is_an_error(project):
    text = (project.root / "buldoz.toml").read_text()
    (project.root / "buldoz.toml").write_text(
        text + '\n[providers.fake]\ncommand = ["python", "-m", "buldoz_fake.provider"]\n')
    result = project.bdz("synth")
    assert result.code == 1 and "fake" in result.stderr

    project.write_toml(
        'tfa = { source = "registry.opentofu.org/hashicorp/random", version = "3.6.3" }\n'
        'tfb = { source = "registry.opentofu.org/hashicorp/random", version = "3.6.3" }\n')
    result = project.bdz("synth")
    assert result.code == 1 and "already declared" in result.stderr


def test_cl05_plain_provider_coexists_with_native_kind(project):
    from buldoz_engine.config import load_project

    project.write_toml('tfrandom = { source = "registry.opentofu.org/hashicorp/random", version = "3.6.3" }\n')
    resolved = load_project(project.root, environ={})
    assert set(resolved.provider_specs) == {"fake", "tfrandom"}
    if os.environ.get("BULDOZ_TEST_REAL_PROVIDERS") != "1":
        pytest.skip("plain provider install needs BULDOZ_TEST_REAL_PROVIDERS=1 (network)")
    providers = resolved.providers()
    assert providers["fake"]["command"][-1] == "buldoz_fake.provider"
    assert providers["tfrandom"]["binary"] and providers["tfrandom"]["command"] == [providers["tfrandom"]["binary"]]


# --------------------------------------------------------------------------- other commands


def test_commands_end_to_end(project):
    assert project.bdz("apply", "--yes").code == 0

    show = project.bdz("show", "net/named")
    assert show.code == 0 and "fake:Named" in show.stdout and "origin: main.py" in show.stdout
    listed = project.bdz("state", "list", "--json").event("rows")["rows"]
    assert {r["address"] for r in listed} == {"base", "net/named", "net/other"}
    plan = project.bdz("plan", "--json", "-c", "v=2", "-s", STACK).event("plan")
    shown = project.bdz("show", plan["plan_path"])
    assert shown.code == 0 and "update" in shown.stdout and plan["plan_hash"] in shown.stdout

    outputs = project.bdz("output", "--json").event("outputs")["outputs"]
    assert outputs["stage"] == "dev" and outputs["base_id"] == project.state()["base"]["data"]["observed"]["Id"]
    assert project.bdz("output", "stage").stdout.strip() == "dev"

    whoami = project.bdz("whoami", "--json")
    assert whoami.code == 0
    assert {p["phase"] for p in whoami.event("whoami")["principals"]} == {"resolve", "observe", "secrets", "apply"}

    assert project.bdz("refresh", "--json").event("refresh")["refreshed"] == 3
    assert project.bdz("refresh", "--target", "net", "--json").event("refresh")["refreshed"] == 2
    assert project.bdz("recover").code == 0
    assert project.bdz("state", "readers").code == 0
    assert project.bdz("state", "keys", "list").code == 0
    assert project.bdz("lock", "verify").code == 0
    assert project.bdz("lock", "prune").code == 0
    rebuilt = project.bdz("state", "rebuild", "--dry-run", "--json")
    assert rebuilt.code == 0 and rebuilt.event("rebuild")["status"] == "dry_run"

    assert project.bdz("registry", "upgrade", "fake").code == 0
    lock = json.loads((project.root / "buldoz.lock").read_text())
    assert "fake" in lock["registries"]

    stubs = project.bdz("sdk", "stubs", "--json")
    assert stubs.code == 0
    stub = (project.root / "typings" / "buldoz" / "providers" / "fake" / "__init__.pyi").read_text()
    assert "class Tagged(_Resource):" in stub and "size: _Output[int]" in stub
    # spec 20 (FN5): function stubs from the bundles, the built-in one included; no provider runs
    typings = project.root / "typings" / "buldoz"
    assert "def split(separator: _Input[str], text: _Input[str]) -> _Output[list[str]]:" in (
        typings / "providers" / "fake" / "fn.pyi").read_text()
    assert "from . import fn as fn" in stub
    assert "def cidrsubnet(" in (typings / "fn.pyi").read_text()

    refused = project.bdz("state", "forget", "net/other", "--confirm", "net/othr")
    assert refused.code == 1
    assert project.bdz("state", "forget", "net/other", "--confirm", "net/other").code == 0
    assert "net/other" not in project.state()

    destroy = project.bdz("apply", "--yes", "--destroy", "--json")
    assert destroy.code == 0, destroy.stderr
    assert {a["kind"] for a in destroy.event("plan")["actions"]} == {"delete"}
    assert project.state() == {}


def test_sdk_stubs_deno_writes_dts(project):
    """F2: a `[project] runtime = "deno"` project gets `.d.ts` stubs, rendered
    by the engine itself (ts_stubs), one file per registry namespace."""
    toml = (project.root / "buldoz.toml").read_text()
    (project.root / "buldoz.toml").write_text(
        toml.replace('entry = "main.py"', 'runtime = "deno"\nentry = "main.ts"'))
    (project.root / "main.ts").write_text("// sdk stubs does not run the program\n")
    stubs = project.bdz("sdk", "stubs", "--json")
    assert stubs.code == 0, stubs.stderr
    assert stubs.event("stubs")["files"] == [str(project.root / "typings" / f"{ns}.d.ts") for ns in ("buldoz", "fake")]
    builtin = (project.root / "typings" / "buldoz.d.ts").read_text()
    assert "interface BuiltinFunctions {" in builtin and "cidrsubnet(prefix: Input<string>" in builtin  # spec 20 FN5
    stub = (project.root / "typings" / "fake.d.ts").read_text()
    assert "parsePort(text: Input<string>): Output<number>;" in stub
    assert 'declare module "@buldoz-dev/buldoz"' in stub and "readonly fake: FakeProviders;" in stub
    assert "readonly size: Output<number>;" in stub  # camelCase Output attributes
    assert "addLifecycleRule(item?: Input<CompositeLifecycleRuleArgs> | Record<string, unknown>)" in stub


def test_init_creates_a_project(tmp_path):
    root = tmp_path / "newinfra"
    result = subprocess.run([str(BDZ), "-C", str(root), "init"], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert (root / "buldoz.toml").is_file() and (root / "main.py").is_file()
    assert ".buldoz/" in (root / ".gitignore").read_text()
    again = subprocess.run([str(BDZ), "-C", str(root), "init"], capture_output=True, text=True)
    assert again.returncode == 1


def test_redaction_of_secrets(project):
    project.write_toml('', entry="secret.py")
    text = (project.root / "buldoz.toml").read_text().replace(
        '[config]\n', '[config]\ndb_password = { secret = "env:DB_PASSWORD" }\n')
    (project.root / "buldoz.toml").write_text(text)
    secret = "very-secret-password-0123"
    env = {"DB_PASSWORD": secret}
    for args in (("plan", "--json"), ("apply", "--yes"), ("apply", "--yes", "--json"), ("state", "show", "secret"),
                 ("plan",)):
        result = project.bdz(*args, env=env)
        assert result.code == 0, (args, result.stderr)
        assert secret not in result.stdout + result.stderr, args


@pytest.mark.parametrize("encryption", ["fields", "full"])
def test_state_hmac_audit_lists_rows_on_a_retired_key(project, encryption):
    """SE-03 (03 § HMAC key): after `state keys rotate --hmac`, rows still hold
    HMACs under the retired key until their next apply. In `full` mode the
    HMACs are inside the sealed payloads: the audit reads them decrypted."""
    project.write_toml('', entry="secret.py")
    text = (project.root / "buldoz.toml").read_text().replace(
        '[config]\n', '[config]\ndb_password = { secret = "env:DB_PASSWORD" }\n')
    (project.root / "buldoz.toml").write_text(text)
    env = {"DB_PASSWORD": "another-secret-password-42", "BULDOZ_PASSPHRASE": "audit-passphrase"}
    init = project.bdz("state", "init", "--kek", "passphrase", "--encryption", encryption, env=env)
    assert init.code == 0, init.stderr
    applied = project.bdz("apply", "--yes", env=env)
    assert applied.code == 0, applied.stderr
    assert project.bdz("state", "hmac-audit", "--json", env=env).event("hmac_audit")["keys"] == []
    assert project.bdz("state", "keys", "rotate", "--hmac", env=env).code == 0
    audit = project.bdz("state", "hmac-audit", "--json", env=env)
    assert audit.code == 0, audit.stderr
    [retired] = audit.event("hmac_audit")["keys"]
    assert retired["status"] == "retired" and any(r.endswith("/secret") for r in retired["references"])


def test_state_show_in_full_mode_without_reveal(project):
    """15 § mode full: the row is sealed; `state show` / `show` without
    --reveal open it (decrypt rights) and render its encrypted fields as
    (sensitive), not "no decrypt rights"."""
    project.write_toml('', entry="secret.py")
    text = (project.root / "buldoz.toml").read_text().replace(
        '[config]\n', '[config]\ndb_password = { secret = "env:DB_PASSWORD" }\n')
    (project.root / "buldoz.toml").write_text(text)
    secret = "full-mode-secret-password-7"
    env = {"DB_PASSWORD": secret, "BULDOZ_PASSPHRASE": "show-passphrase"}
    assert project.bdz("state", "init", "--kek", "passphrase", "--encryption", "full", env=env).code == 0
    assert project.bdz("apply", "--yes", env=env).code == 0
    for args in (("state", "show", "secret"), ("show", "secret")):
        shown = project.bdz(*args, env=env)
        assert shown.code == 0, (args, shown.stderr)
        assert secret not in shown.stdout + shown.stderr
    denied = project.bdz("state", "show", "secret", env={"DB_PASSWORD": secret})  # no passphrase
    assert denied.code == 1
    migrated = project.bdz("state", "migrate", env=env)  # through the sealed view (03 § Migrations)
    assert migrated.code == 0, migrated.stderr
    assert project.bdz("state", "show", "secret", env=env).code == 0


# --------------------------------------------------------------------------- CL-06


def test_cl06_config_overrides_are_text(project):
    """-c / BULDOZ_CONFIG_* values stay text (Pulumi-like): a 12-digit account id
    must not become a number; inline tables still parse (secret refs)."""
    (project.root / "echo.py").write_text(
        "from buldoz import Config, export\n"
        "c = Config()\n"
        "export('account', c.require('account'))\n"
        "export('kind', type(c.require('account')).__name__)\n"
        "export('n', c.require_int('n') + 1)\n"
        "export('table', c.require_object('table'))\n", "utf-8")
    project.write_toml(entry="echo.py")
    ir = _synth(project, "-c", "n=41", "-c", 'table={ a = 1 }', env={"BULDOZ_CONFIG_ACCOUNT": "123456789012"})

    def out(name):
        value = ir["outputs"][name]
        return value["v"] if isinstance(value, dict) and "v" in value else value

    assert out("account") == "123456789012" and out("kind") == "str"
    assert out("n") == 42
    assert out("table") == {"a": 1}


def test_cl06_failed_program_shows_its_stderr(project):
    (project.root / "boom.py").write_text("print('before the failure')\n"
                                          "raise RuntimeError('boom: missing setting xyz')\n", "utf-8")
    project.write_toml(entry="boom.py")
    result = project.bdz("synth")
    assert result.code == 1
    assert "boom: missing setting xyz" in result.stderr
    # ◆ DX audit E9: the program's own report is the error, without the
    # engine's wrapper; what it printed first comes before it (E10)
    assert "SynthError" not in result.stderr and "ProgramFailed" not in result.stderr, result.stderr
    assert result.stderr.index("synth: before the failure") < result.stderr.index("error: ")
    assert "boom: missing setting xyz" in result.stderr.split("error: ", 1)[1]
    as_json = project.bdz("synth", "--json")
    assert "boom: missing setting xyz" in as_json.event("program_output")["stderr"]
    assert "boom: missing setting xyz" in as_json.event("error")["message"]
    assert "SynthError" not in as_json.event("error")["message"]


def test_cl06_other_synth_errors_keep_their_code(project):
    """E9 covers a program that raised; an engine-side synth error (here a
    program exiting 0 without emitting) still names its code."""
    (project.root / "noemit.py").write_text("import os\nos._exit(0)\n", "utf-8")
    project.write_toml(entry="noemit.py")
    result = project.bdz("synth")
    assert result.code == 1 and "SynthError: NoEmit" in result.stderr, result.stderr


LOGGING_PROGRAM = """\
from buldoz import export, log

log.debug("debug detail")
log.info("info line")
log.warn("careful")
print("printed line")
export("x", 1)
"""


def test_program_logs_and_prints_are_shown_on_success(project):
    """◆ DX audit E10: `buldoz.log` records (info and up; debug under -v) and
    what the program printed, as `synth:` lines on stderr — stdout stays the
    command's own (`bdz synth` prints the IR there)."""
    (project.root / "logs.py").write_text(LOGGING_PROGRAM, "utf-8")
    project.write_toml(entry="logs.py")
    plan = project.bdz("plan")
    assert plan.code == 0, plan.stderr
    for line in ("synth: info line", "synth: warning: careful", "synth: printed line"):
        assert line in plan.stderr, plan.stderr
    assert "debug detail" not in plan.stderr + plan.stdout
    assert "synth:" not in plan.stdout
    assert "synth: debug: debug detail" in project.bdz("plan", "-v").stderr

    synth = project.bdz("synth")
    assert synth.code == 0 and json.loads(synth.stdout)["outputs"] == {"x": 1}
    assert "synth: info line" in synth.stderr

    event = project.bdz("plan", "--json").event("synth_output")
    assert [(e["level"], e["message"]) for e in event["logs"]] == [("info", "info line"), ("warning", "careful")]
    assert event["stdout"] == "printed line\n"


def test_cl06_state_init_refuses_a_malformed_store_id(project):
    bad = project.bdz("state", "init", "--store-id", "buldoz-test-infra")
    assert bad.code == 1 and "26 characters" in bad.stderr
    good = project.bdz("state", "init", "--store-id", "a" * 26)
    assert good.code == 0, good.stderr


# --------------------------------------------------------------------------- CL-07 (fix-engine-followups)

EXPORTS_PROGRAM = """\
from buldoz import Config, export
from buldoz.providers import fake

c = Config()
base = fake.Tagged("base", size=1)
export("base_id", base.id)
if c.get("label"):
    export("label", c.get("label"))
"""


def test_cl07_export_only_changes_are_changes(project):
    (project.root / "exports.py").write_text(EXPORTS_PROGRAM, "utf-8")
    project.write_toml(entry="exports.py")
    assert project.bdz("apply", "--yes").code == 0

    plan = project.bdz("plan", "--detailed-exitcode", "-c", "label=a")
    assert plan.code == 2, plan.stderr
    assert "export label: added" in plan.stdout
    assert "Plan: 0 resource changes, 1 export change." in plan.stdout
    event = project.bdz("plan", "--json", "-c", "label=a").event("plan")
    assert event["changes"] == {"resources": 0, "exports": 1}

    applied = project.bdz("apply", "--yes", "-c", "label=a")
    assert applied.code == 0, applied.stderr
    assert "Exports written: label (added)." in applied.stdout
    assert "No changes" not in applied.stdout.split("Plan hash")[-1]
    assert set(adapter.exports(project.store_path, STACK)[0]) == {"base_id", "label"}
    again = project.bdz("plan", "--detailed-exitcode", "-c", "label=a")
    assert again.code == 0 and "No changes." in again.stdout

    # --json: the apply event carries what was written; from a plan file too
    as_json = project.bdz("apply", "--yes", "--json", "-c", "label=b")
    assert as_json.code == 0
    assert as_json.event("apply")["exports"] == [{"name": "label", "change": "changed"}]
    path = project.bdz("plan", "--json").event("plan")["plan_path"]  # label removed
    from_file = project.bdz("apply", path, "--json")
    assert from_file.code == 0, from_file.stderr
    assert from_file.event("apply")["exports"] == [{"name": "label", "change": "removed"}]
    assert set(adapter.exports(project.store_path, STACK)[0]) == {"base_id"}

    # --target: exports are not written, so they are listed as such and not counted
    targeted = project.bdz("plan", "--detailed-exitcode", "--target", "base", "-c", "label=c")
    assert targeted.code == 0, targeted.stdout + targeted.stderr
    assert "export label: added (not written: --target)" in targeted.stdout
    assert "No changes." in targeted.stdout


def test_cl07_rebuild_reports_exports_the_next_apply_writes(project):
    from buldoz_store.sqlite import SQLiteStore

    (project.root / "exports.py").write_text(EXPORTS_PROGRAM, "utf-8")
    project.write_toml(entry="exports.py")
    assert project.bdz("apply", "--yes", "-c", "label=a").code == 0
    old = SQLiteStore.open(project.store_path)
    store_id = old.meta()[0]["store_id"]
    old.close()

    new = ["--store", "sqlite:.buldoz/rebuilt.db"]
    assert project.bdz("state", "init", "--store-id", store_id, *new).code == 0
    rebuilt = project.bdz("state", "rebuild", *new, "-c", "label=a")
    assert rebuilt.code == 0, rebuilt.stderr
    assert "Exports not restored by rebuild: base_id (added), label (added)." in rebuilt.stdout
    as_json = project.bdz("state", "rebuild", "--dry-run", "--json", *new, "-c", "label=a")
    assert {e["name"] for e in as_json.event("rebuild")["exports"]} == {"base_id", "label"}
    # 05 owned_types (proposal): the provider's tag index narrows the sweep unless --no-owner-index
    indexes = {b["owner_index"] for b in as_json.event("rebuild")["search"]["backends"].values()}
    assert indexes and indexes <= {"used", "unsupported"}
    every = project.bdz("state", "rebuild", "--dry-run", "--json", "--no-owner-index", *new, "-c", "label=a")
    assert {b["owner_index"] for b in every.event("rebuild")["search"]["backends"].values()} == {"disabled"}
    assert every.event("rebuild")["rows"] == as_json.event("rebuild")["rows"]

    plan = project.bdz("plan", "--detailed-exitcode", *new, "-c", "label=a")
    assert plan.code == 2 and "2 export changes" in plan.stdout, plan.stdout
    applied = project.bdz("apply", "--yes", *new, "-c", "label=a")
    assert applied.code == 0 and "Exports written: base_id (added), label (added)." in applied.stdout
    assert set(adapter.exports(str(project.root / ".buldoz" / "rebuilt.db"), STACK)[0]) == {"base_id", "label"}


# --------------------------------------------------------------------------- ◆ DX audit E2: keys on first use

LITERAL_PROGRAM = """\
from buldoz import Config
from buldoz.providers import fake

fake.Secretive("secret", owner="owner-1", password="literal-password-" + (Config().get("v") or "0042"))
"""


def _meta(project) -> dict:
    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(project.store_path)
    try:
        return store.meta()[0]
    finally:
        store.close()


def test_first_plan_makes_the_store_keys_it_needs(project):
    """A write-only literal must travel sealed in the plan file: the first
    plan of an empty local store creates the store keys (passphrase KEK)
    instead of failing; without a passphrase it names the command to run."""
    (project.root / "literal.py").write_text(LITERAL_PROGRAM, "utf-8")
    project.write_toml(entry="literal.py")
    refused = project.bdz("plan")
    assert refused.code == 1
    assert "secret Password" in refused.stderr and "bdz state init --kek passphrase" in refused.stderr
    assert not (project.root / ".buldoz" / "plans").exists() or not list((project.root / ".buldoz" / "plans").iterdir())

    env = {"BULDOZ_PASSPHRASE": "first-use-passphrase"}
    plan = project.bdz("plan", "--json", env=env)
    assert plan.code == 0, plan.stderr
    assert plan.event("state_keys_created")["kek"] == "passphrase"
    path = plan.event("plan")["plan_path"]
    assert os.path.exists(path + ".auth")  # authenticated under the new HMAC key
    raw = open(path).read()
    assert "literal-password-0042" not in raw and '"sealed"' in raw
    meta = _meta(project)
    assert meta["encryption"]["kek"].startswith("passphrase:") and "dev_hmac_key" not in meta
    assert [k["stack"] for k in meta["encryption"]["keys"]] == [STACK]

    applied = project.bdz("apply", path, env=env)
    assert applied.code == 0, applied.stderr
    assert project.state()["secret"]["data"]["status"] == "live"
    again = project.bdz("plan", "--detailed-exitcode", env=env)
    assert again.code == 0 and "No changes." in again.stdout, again.stdout + again.stderr
    assert "state_keys_created" not in [e["event"] for e in project.bdz("plan", "--json", env=env).events]
    missing = project.bdz("plan")  # the keys are wrapped by the passphrase now
    assert missing.code == 1 and "BULDOZ_PASSPHRASE" in missing.stderr


def test_state_init_kek_adds_keys_to_a_store_without_them(project):
    """A store used without keys (here applied once) gets them from `state
    init --kek passphrase` instead of "already initialized"; its next plan
    then sends the HMAC-compared values once more, and stops there."""
    (project.root / "literal.py").write_text(LITERAL_PROGRAM, "utf-8")
    project.write_toml(entry="literal.py")
    assert project.bdz("apply", "--yes").code == 0
    store_id = _meta(project)["store_id"]

    # a store with state never gets keys behind the user's back, even with a passphrase at hand
    held = project.bdz("plan", "-c", "v=2", env={"BULDOZ_PASSPHRASE": "not-used"})
    assert held.code == 1 and "bdz state init --kek passphrase" in held.stderr, held.stdout + held.stderr
    assert project.bdz("state", "init").code == 1
    env = {"BULDOZ_PASSPHRASE": "upgrade-passphrase"}
    init = project.bdz("state", "init", "--kek", "passphrase", env=env)
    assert init.code == 0, init.stderr
    assert "Store keys added" in init.stdout and "changed once" in init.stdout
    meta = _meta(project)
    assert meta["store_id"] == store_id and "dev_hmac_key" not in meta and meta["hmac_keys"]
    twice = project.bdz("state", "init", "--kek", "passphrase", env=env)
    assert twice.code == 1 and "with store keys" in twice.stderr

    plan = project.bdz("plan", env=env)
    assert plan.code == 0 and "Plan: 1 update." in plan.stdout, plan.stdout + plan.stderr
    assert project.bdz("apply", "--yes", env=env).code == 0
    again = project.bdz("plan", "--detailed-exitcode", env=env)
    assert again.code == 0, again.stdout + again.stderr


# --------------------------------------------------------------------------- ◆ DX audit E3: bdz destroy


def _on_a_terminal(project, *args: str, answer: str) -> tuple[int, str]:
    """``bdz`` with a terminal on stdin (the confirmation prompts), ``answer`` typed."""
    import pty

    master, slave = pty.openpty()
    proc = subprocess.Popen([str(BDZ), *args], cwd=project.root, env=clean_env(), stdin=slave,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    os.close(slave)
    os.write(master, answer.encode())
    try:
        output, _ = proc.communicate(timeout=180)
    finally:
        os.close(master)
    return proc.returncode, output


def test_destroy_command_and_its_reasons(project):
    assert project.bdz("apply", "--yes").code == 0
    assert all(r["data"]["backend_config"]["kind"] == "fake" for r in project.state().values())
    planned = project.bdz("plan", "--destroy", "--json").event("plan")
    assert {a["reason"] for a in planned["actions"]} == {"destroy"}

    destroyed = project.bdz("destroy", "--yes", "--target", "net")
    assert destroyed.code == 0, destroyed.stderr
    assert "reason: destroy" in destroyed.stdout and "removed from the program" not in destroyed.stdout
    assert set(project.state()) == {"base"}
    assert project.bdz("destroy", "--yes").code == 0
    assert project.state() == {}
    assert project.bdz("destroy", "--yes").code == 0  # nothing left: nothing to do


PROTECTED_PROGRAM = """\
from buldoz import ResourceOptions
from buldoz.providers import fake

fake.Tagged("kept", size=1, opts=ResourceOptions(protect=True))
"""


def test_destroy_refuses_a_protected_resource(project):
    (project.root / "protected.py").write_text(PROTECTED_PROGRAM, "utf-8")
    project.write_toml(entry="protected.py")
    assert project.bdz("apply", "--yes").code == 0
    refused = project.bdz("destroy", "--yes")
    assert refused.code == 1 and "kept is protected and cannot be destroyed" in refused.stderr, refused.stderr
    assert project.state()["kept"]["data"]["status"] == "live"


def test_destroy_a_stack_whose_program_no_longer_synthesizes(project):
    """The stack's rows say what to delete and through which backend
    instance: a broken program can be torn down, on a terminal after a
    confirmation naming the synth error, from a script only with
    --from-state."""
    assert project.bdz("apply", "--yes").code == 0
    (project.root / "main.py").write_text("raise RuntimeError('broken on purpose')\n", "utf-8")

    scripted = project.bdz("destroy", "--yes")
    assert scripted.code == 1
    assert "broken on purpose" in scripted.stderr and "--from-state" in scripted.stderr
    assert len(project.state()) == 3

    code, output = _on_a_terminal(project, "destroy", answer="no\n")
    assert code == 1 and "broken on purpose" in output and "from the stack's state" in output, output
    assert "Plan: 3 delete" in output and len(project.state()) == 3
    code, output = _on_a_terminal(project, "destroy", answer="yes\n")
    assert code == 0, output
    assert project.state() == {}
    assert adapter.exports(project.store_path, STACK)[0] == {}


def test_destroy_from_state_needs_the_rows_backend_instance(project):
    assert project.bdz("apply", "--yes").code == 0
    adapter.patch_row(project.store_path, STACK, "base", {"backend_config": None})  # an older engine's row
    refused = project.bdz("destroy", "--yes", "--from-state")
    assert refused.code == 1 and "base: written by an engine that did not record" in refused.stderr
    assert len(project.state()) == 3
    assert project.bdz("apply", "--yes").code == 0  # nothing to change, the rows are as they were
    adapter.patch_row(project.store_path, STACK, "base", {"backend_config": None})
    destroyed = project.bdz("destroy", "--yes")  # with the program: its IR names the backend instances
    assert destroyed.code == 0, destroyed.stderr
    assert project.state() == {}


# --------------------------------------------------------------------------- ◆ DX audit E4, E5: plan and apply output


def test_plan_and_apply_say_what_they_send_and_what_came_out(project):
    (project.root / "exports.py").write_text(EXPORTS_PROGRAM.replace(
        'base = fake.Tagged("base", size=1)',
        'base = fake.Tagged("base", size=1, tags={"owner": "me"})\nexport("base_name", base.name)'), "utf-8")
    project.write_toml(entry="exports.py")

    plan = project.bdz("plan", "-c", "label=a")
    assert plan.code == 0, plan.stderr
    lines = plan.stdout.splitlines()
    block = lines[lines.index("  + create          base  (fake:Tagged)") + 1:][:4]
    assert block[1:] == [f'      name: "{block[1].split(chr(34))[1]}"', "      size: 1", '      tags.owner: "me"']
    assert not any("buldoz:" in line for line in lines)  # the ownership markers are the engine's
    name = block[1].split('"')[1]
    assert f"  export base_name: added = {name}" in lines
    assert "  export base_id: added = (known after apply: base.id)" in lines
    assert "  export label: added = a" in lines
    event = project.bdz("plan", "--json", "-c", "label=a").event("plan")
    assert {e["name"]: e.get("value") for e in event["exports"]} == {"base_id": None, "base_name": name, "label": "a"}

    applied = project.bdz("apply", "--yes", "-c", "label=a")
    assert applied.code == 0, applied.stderr
    out = applied.stdout.splitlines()
    done = [line for line in out if line.startswith("  done ")]
    assert len(done) == 1 and done[0].startswith("  done      create base (") and done[0].endswith("s)")
    base_id = project.state()["base"]["data"]["observed"]["Id"]
    tail = out[out.index("Outputs:"):]
    assert tail == ["Outputs:", f"  base_id = {base_id}", f"  base_name = {name}", "  label = a", "Apply finished."]

    as_json = project.bdz("apply", "--yes", "--json", "-c", "label=b")
    result = as_json.event("apply")
    assert result["outputs"] == {"base_id": base_id, "base_name": name, "label": "b"}
    nothing = project.bdz("apply", "--yes", "-c", "label=b")
    assert nothing.code == 0 and "Outputs:" not in nothing.stdout  # nothing applied: nothing to report

    updated = project.bdz("apply", "--yes", "--json", "-c", "label=b", "-c", "v=2")
    assert updated.code == 0
    assert all(isinstance(o["seconds"], float) for o in updated.event("apply")["outcomes"].values())


def test_apply_streams_results_as_actions_end(project, control):
    """A slow action does not hold back the lines of the others: results are
    printed in completion order, each with its duration."""
    control.control("lro", type="fake:Named", polls=2, ops=["create"])  # net/named's create: two polls of 0.6 s
    control.control("latency", op="poll", seconds=0.6)
    applied = project.bdz("apply", "--yes")
    assert applied.code == 0, applied.stderr
    done = [line.split()[2] for line in applied.stdout.splitlines() if line.startswith("  done ")]
    assert done[-1] == "net/named", applied.stdout
    assert set(done) == {"base", "net/other", "net/named"}  # as they ended
    slow = next(line for line in applied.stdout.splitlines() if line.startswith("  done      create net/named"))
    assert slow.endswith(" s)") and float(slow.rsplit("(", 1)[1].split()[0]) >= 1.2, slow
    assert "Outputs:" in applied.stdout


# --------------------------------------------------------------------------- #40: synth starts no provider


def test_synth_starts_no_provider_it_does_not_need(project, tmp_path):
    """#40: `bdz synth` of a plain-kind project took 31 s — its providers were
    started beside synth, and a plain provider without its overlay spent 30 s
    in AutoMTLS handshake retries (`SSLV3_ALERT_HANDSHAKE_FAILURE`) that synth
    then threw away. A program that reads nothing through a provider launches
    none: here a provider that would hang is never started."""
    launched = tmp_path / "launched"
    project.write_toml()
    toml = (project.root / "buldoz.toml").read_text()
    head, _, _ = toml.partition("[providers]")
    hangs = f'["python", "-c", "open({str(launched)!r}, \'w\'); import time; time.sleep(120)"]'
    (project.root / "buldoz.toml").write_text(f"{head}[providers]\nfake = {{ command = {hangs} }}\n")
    began = time.perf_counter()
    ir = _synth(project)
    assert time.perf_counter() - began < 20
    assert ir["resources"] and not launched.exists()


# --------------------------------------------------------------------------- FN-06


def test_fn06_function_results_inspected_at_synth_are_locked(project):
    """20 § Synth-time results (FN5): what the program inspects is a `fn:`
    lookup, locked like any other (no backend); `--locked` fails on a miss
    without evaluating anything, so without starting a provider; a hit needs
    no provider either; `bdz lock refresh --kind fn:<ref>` re-resolves."""
    marker = project.root / "spawned"
    project.write_toml(entry="fn.py")
    toml = (project.root / "buldoz.toml").read_text()
    wrapped = f'command = ["sh", "-c", "touch {marker} && exec python -m buldoz_fake.provider"]'
    (project.root / "buldoz.toml").write_text(toml.replace('command = ["python", "-m", "buldoz_fake.provider"]', wrapped))

    assert project.bdz("registry", "upgrade", "fake").code == 0  # the bundle pinned, no entry yet
    miss = project.bdz("synth", "--locked", "--json")
    assert miss.code != 0 and "LockMiss" in miss.stderr + miss.stdout
    assert "fn.py" in miss.stderr + miss.stdout  # the call's origin
    assert not marker.exists() and json.loads((project.root / "buldoz.lock").read_text())["entries"] == {}
    # `bdz plan --locked` starts the configured providers only once synth passed the
    # lock check (decided 12-23): a miss spawns nothing either
    planned = project.bdz("plan", "--locked", "--json")
    assert planned.code != 0 and "LockMiss" in planned.stderr + planned.stdout
    assert not marker.exists()

    ir = _synth(project)
    assert marker.exists()  # fake::split ran in the fake provider
    entries = json.loads((project.root / "buldoz.lock").read_text())["entries"].values()
    by_kind = {e["kind"]: e for e in entries}
    assert set(by_kind) == {"fn:fake::split", "fn:buldoz::cidrhost@1"}
    assert by_kind["fn:fake::split"]["args"] == {"args": [",", "a,b"]} and by_kind["fn:fake::split"]["value"] == ["a", "b"]
    assert by_kind["fn:buldoz::cidrhost@1"]["value"] == "10.0.0.5"
    assert all("backend" not in e for e in entries)
    addresses = {r["address"]: r for r in ir["resources"]}
    assert set(addresses) == {"item-a", "item-b", "host", "lazy"}
    assert addresses["host"]["properties"]["Size"] == len("10.0.0.5")
    assert addresses["lazy"]["properties"]["Target"]["$t"] == "fn"  # passed on, not inspected: no entry

    marker.unlink()
    assert _synth(project, "--locked") == ir
    assert not marker.exists()  # all hits: no provider started

    refreshed = project.bdz("lock", "refresh", "--kind", "fn:fake::split", "--json")
    assert refreshed.code == 0, refreshed.stderr
    assert len(refreshed.event("lock_refreshed")["dropped"]) == 1
    assert marker.exists()
