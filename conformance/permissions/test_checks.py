"""PM-05, PM-08, PM-09, PM-10, PM-11 (`check`), PM-13, PM-14, PM-15, PM-17,
PM-18 (`policy`) (18, M7.3): the plan artifact's `permissions`, the checks
(`plan --check-permissions`, the pre-apply check of 08 step 4b, `bdz
permissions check`), runtime `Forbidden` enrichment, `bdz permissions
policy`, secrets and keys requirements."""

from __future__ import annotations

import json
import shutil
import sys
from typing import Any

import pytest
from backend.conftest import REGISTRY
from crash.conftest import Crash
from engine.conftest import CONFIG, INSTANCE, STACK
from planner.helpers import check_schema

import adapter
from buldoz_core import digest
from conftest import FIXTURES
from permissions.test_provider_level import ACCOUNT, BACKEND, Perms, denied, principal

MUTATING = {"create", "update", "delete", "tag", "untag", "put_secret"}
NAMED = f"fake:{ACCOUNT}:Named/"


WARN = '[permissions]\ncheck = "warn"\n'


@pytest.fixture
def bare(project, control, tmp_path) -> Perms:
    """No `[permissions]` section: the defaults (no field, no check)."""
    return Perms(project, control, tmp_path)


@pytest.fixture
def perms(bare) -> Perms:
    """`[permissions] check = "warn"`: plans carry the field, applies check."""
    _append_toml(bare, WARN)
    return bare


def _append_toml(perms: Perms, text: str) -> None:
    path = perms.project.root / "buldoz.toml"
    path.write_text(path.read_text("utf-8") + "\n" + text, "utf-8")


def _set_permissions(perms: Perms, text: str) -> None:
    """Replace the fixture's `[permissions]` body."""
    path = perms.project.root / "buldoz.toml"
    path.write_text(path.read_text("utf-8").replace(WARN, f"[permissions]\n{text}"), "utf-8")


def _stack_documents(perms: Perms, *config: str, drop: str | None = None) -> dict[str, list[dict[str, Any]]]:
    """Stack-mode documents (phase → statements) for ``config``: what planning
    and applying it needs (a plan file's own documents lack the plan run's
    reads, the change feed among them)."""
    doc = perms.show(*(a for c in config for a in ("-c", c)))
    statements = perms.render(doc["requirements"], {BACKEND: {"kind": "fake", "config": {}}})
    if drop:
        statements = {phase: [s for s in items if s["action"] != drop] for phase, items in statements.items()}
    return statements


def _documents(perms: Perms, event: dict[str, Any], *, drop: str | None = None) -> dict[str, list[dict[str, Any]]]:
    """The plan's rendered documents (phase → statements), ``drop``: an action left out."""
    doc = perms.show("--plan", event["plan_path"])
    statements = perms.render(doc["requirements"], adapter.plan_artifact(event["plan_path"])["backends"])
    if drop:
        statements = {phase: [s for s in items if s["action"] != drop] for phase, items in statements.items()}
    return statements


def _mutations(calls: list[dict[str, Any]]) -> list[tuple[str, Any]]:
    return [(c["op"], c.get("type")) for c in calls if c["op"] in MUTATING]


def _run(perms: Perms, run_id: str) -> dict[str, Any]:
    return adapter.store_info(perms.project.store_path, "demo-dev", run_id)["run"]


# --------------------------------------------------------------------------- PM-13


def test_pm13_plan_artifact_permissions_under_plan_hash(perms):
    perms.apply("v=1")
    event = perms.plan("v=1", "auto=yes", "size=5")
    artifact = adapter.plan_artifact(event["plan_path"])
    field = artifact["permissions"]
    check_schema(artifact)
    # covered by plan_hash: the hash of the whole artifact, the field included
    assert digest(artifact) == event["plan_hash"]
    assert digest({k: v for k, v in artifact.items() if k != "permissions"}) != event["plan_hash"]
    # the same requirements `permissions show --plan` lists, never a check result
    shown = perms.show("--plan", event["plan_path"])
    key = lambda r: adapter.canonicalize([r["backend"], r["phase"], r["action"], r["resource"], r["conditions"]])  # noqa: E731
    assert sorted(map(key, field["requirements"])) == sorted(map(key, shown["requirements"]))
    assert field["coverage"][BACKEND]["level"] == "provider"
    assert field["coverage"][BACKEND]["codec"] == "instance"  # the instance's own markers (WhoAmI)
    assert not {"results", "decision", "principals"} & set(field)
    create = [r for r in field["requirements"] if r["action"] == "fake:CreateNamed"]
    assert [r["resource"] for r in create] == [{"exact": NAMED + next(
        a["after"]["Name"] for a in artifact["actions"] if a["address"] == "auto")}]

    # principals and credentials changed between plan and apply: the plan file still applies (as CR-07)
    _append_toml(perms, f'[permissions.principals."{BACKEND}"]\napply = "fake:{ACCOUNT}:role/someone-else"\n')
    for phase in ("observe", "apply"):
        path = perms.project.root.parent / f"{phase}.json"
        data = json.loads(path.read_text("utf-8"))
        path.write_text(json.dumps({**data, "secret_key": f"rotated-{phase}", "session": f"{phase}-2"}))
    applied = perms.bdz("apply", "--yes", "--json", event["plan_path"])
    assert applied.code == 0, applied.stderr + applied.stdout
    assert applied.event("apply")["plan_hash"] == event["plan_hash"]


def test_defaults_no_field_no_check_call(bare):
    """Owner default 12-19 (speed first): without `[permissions]` a plan
    computes no field and an apply makes no check call; `record = true`
    gives the field alone; `--permissions-check` on a plan file without the
    field is a warning, not a call."""
    bare.apply("v=1")
    event = bare.plan("v=1", "size=5")
    assert "permissions" not in adapter.plan_artifact(event["plan_path"])
    since = bare.mark()
    applied = bare.bdz("apply", "--yes", "--json", "--permissions-check", "warn", event["plan_path"])
    assert applied.code == 0, applied.stderr + applied.stdout
    assert [c for c in bare.calls(since) if c["op"] == "simulate"] == []
    assert any(w.get("kind") == "permissions" and "no `permissions` field" in w["message"]
               for w in applied.event("apply")["warnings"])
    assert [e for e in applied.events if e.get("event") == "permissions.check"] == []
    since = bare.mark()
    assert bare.bdz("apply", "--yes", "-c", "v=1", "-c", "size=6").code == 0
    assert [c for c in bare.calls(since) if c["op"] == "simulate"] == []
    _append_toml(bare, "[permissions]\nrecord = true\n")
    recorded = bare.plan("v=1", "size=7")
    field = adapter.plan_artifact(recorded["plan_path"])["permissions"]
    assert field["requirements"]  # without the check's own requirement: no check is on
    assert "fake:SimulatePrincipalPolicy" not in {r["action"] for r in field["requirements"]}
    since = bare.mark()
    assert bare.bdz("apply", "--yes", recorded["plan_path"]).code == 0
    assert [c for c in bare.calls(since) if c["op"] == "simulate"] == []


def test_pm13_no_field_without_the_capability(perms):
    perms.apply("v=1")
    perms.control.control("permissions", mode="off")
    event = perms.plan("v=1", "size=5")
    assert "permissions" not in adapter.plan_artifact(event["plan_path"])
    since = perms.mark()
    applied = perms.bdz("apply", "--yes", "--json", event["plan_path"])
    assert applied.code == 0, applied.stderr + applied.stdout
    assert [c for c in perms.calls(since) if c["op"] == "simulate"] == []  # no field: no check


# --------------------------------------------------------------------------- PM-08


def test_pm08_enforce_aborts_before_any_mutating_call(perms):
    perms.apply("v=1")
    event = perms.plan("v=1", "auto=yes", "size=5")
    assert {(a["address"], a["kind"]) for a in event["actions"]} == {("auto", "create"), ("upd", "update")}
    perms.enforce(_documents(perms, event, drop="fake:CreateNamed"))
    since = perms.mark()
    result = perms.bdz("apply", "--yes", "--json", "--permissions-check", "enforce", event["plan_path"])
    calls = perms.calls(since)
    assert result.code == 1, result.stderr + result.stdout
    assert _mutations(calls) == [] and denied(calls) == []
    assert {c["principal"] for c in calls if c["op"] == "simulate"} == {principal("observe")}  # check_with
    message = result.event("apply")["message"]
    name = next(a["after"]["Name"] for a in adapter.plan_artifact(event["plan_path"])["actions"]
                if a["address"] == "auto")
    for part in ("apply.permissions_denied", "fake:CreateNamed", NAMED + name, "needed by auto (create",
                 principal("apply"), "phase apply"):
        assert part in message, (part, message)
    check = result.event("permissions.check")
    assert check["counts"]["denied"] == 1
    run = _run(perms, result.event("apply")["run_id"])
    assert run["summary"]["aborted"] == "permissions" and run["status"] == "failed"
    assert run["summary"]["permissions_check"]["counts"]["denied"] == 1

    # granted: the same plan file applies
    perms.enforce(_documents(perms, event))
    again = perms.bdz("apply", "--yes", "--json", "--permissions-check", "enforce", event["plan_path"])
    assert again.code == 0, again.stderr + again.stdout
    assert denied(perms.calls(since)) == []


def test_pm08_enforce_without_a_plan_file_and_from_config(perms):
    """`bdz apply` planning in the same run (step 4b alone) and `[permissions]
    check = "enforce"`; a bad `[permissions]` value is a config error."""
    perms.apply("v=1")
    perms.enforce(_stack_documents(perms, "v=1", "auto=yes", "size=5", drop="fake:CreateNamed"))
    _set_permissions(perms, 'check = "enforce"\n')
    since = perms.mark()
    result = perms.bdz("apply", "--yes", "--json", "-c", "v=1", "-c", "auto=yes", "-c", "size=5")
    assert result.code == 1, result.stderr + result.stdout
    assert _mutations(perms.calls(since)) == []
    assert "fake:CreateNamed" in result.event("apply")["message"]
    path = perms.project.root / "buldoz.toml"
    path.write_text(path.read_text("utf-8").replace('check = "enforce"', 'check = "maybe"'))
    bad = perms.bdz("plan", "-c", "v=1")
    assert bad.code == 1 and "permissions" in bad.stderr and "maybe" in bad.stderr, bad.stderr


# --------------------------------------------------------------------------- PM-09


def test_pm09_warn_then_forbidden_enriched(perms):
    perms.apply("v=1")
    event = perms.plan("v=1", "auto=yes", "size=5")
    perms.enforce(_documents(perms, event, drop="fake:CreateNamed"))
    result = perms.bdz("apply", "--yes", "--json", event["plan_path"])  # warn: the default
    assert result.code != 0
    assert result.event("permissions.check")["counts"]["denied"] == 1
    applied = result.event("apply")
    assert any(w.get("kind") == "permissions" and "fake:CreateNamed" in w["message"] for w in applied["warnings"])
    outcomes = {o["address"]: o for o in applied["outcomes"].values()}
    assert outcomes["upd"]["status"] == "done"  # the apply proceeded
    error = json.dumps(outcomes["auto"])
    assert "Forbidden" in error and "needed: fake:CreateNamed on " + NAMED in error, error
    assert "auto create" in error

    # the capability off: the cloud's message only
    for phase in ("resolve", "observe", "secrets", "apply"):
        perms.control.control("enforce_permissions", principal=principal(phase), document=None)
    perms.control.control("permissions", mode="off")
    plain = perms.plan("v=1", "size=6")
    perms.control.control("enforce_permissions", principal=principal("apply"),
                          document={"version": 1, "statements": []})
    result = perms.bdz("apply", "--yes", "--json", plain["plan_path"])
    assert result.code != 0
    error = json.dumps(result.event("apply")["outcomes"])
    assert "Forbidden" in error and "needed:" not in error, error
    assert not [e for e in result.events if e.get("event") == "permissions.check"]


# --------------------------------------------------------------------------- PM-10


def test_pm10_unknown_decisions(perms):
    perms.apply("v=1")
    perms.enforce(_stack_documents(perms, "v=1", "auto=yes", "size=5"))
    perms.control.control("check_answer", match={"action": "fake:UpdateTagged"}, decision="unknown",
                          reason="implicit context")
    for mode in ("warn", "enforce"):  # a warning, never an abort
        plan = perms.plan("v=1", "auto=yes", "size=5")
        result = perms.bdz("apply", "--yes", "--json", "--permissions-check", mode, plan["plan_path"])
        assert result.code == 0, result.stderr + result.stdout
        assert result.event("permissions.check")["counts"]["unknown"] >= 1
        assert any("unknown" in w["message"] for w in result.event("apply")["warnings"])
        perms.apply("v=1")  # back: the next plan has the same actions
    # permissions.unknown = "fail": an abort under enforce, before any mutating call
    _set_permissions(perms, 'check = "warn"\nunknown = "fail"\n')
    plan = perms.plan("v=1", "auto=yes", "size=5")
    since = perms.mark()
    result = perms.bdz("apply", "--yes", "--json", "--permissions-check", "enforce", plan["plan_path"])
    assert result.code == 1 and _mutations(perms.calls(since)) == []
    assert "fake:UpdateTagged" in result.event("apply")["message"]
    # a contingent denial never aborts
    perms.control.control("check_answer")
    perms.control.control("check_answer", match={"contingent": True}, decision="denied")
    result = perms.bdz("apply", "--yes", "--json", "--permissions-check", "enforce", plan["plan_path"])
    assert result.code == 0, result.stderr + result.stdout
    assert result.event("permissions.check")["counts"]["contingent_denied"] >= 1


# --------------------------------------------------------------------------- PM-14


def test_pm14_plan_check_permissions_strict(perms):
    perms.apply("v=1")
    perms.enforce(_stack_documents(perms, "v=1", "auto=yes", "size=5", drop="fake:CreateNamed"))
    strict = perms.bdz("plan", "--json", "--check-permissions", "--strict", "-c", "v=1", "-c", "auto=yes",
                       "-c", "size=5")
    assert strict.code == 3, strict.stderr + strict.stdout
    findings = strict.event("plan")["summary"]["strict_findings"]
    assert [f["kind"] for f in findings if f["kind"] == "permission_denied"] == ["permission_denied"]
    assert "fake:CreateNamed" in json.dumps(findings)
    loose = perms.bdz("plan", "--json", "--check-permissions", "-c", "v=1", "-c", "auto=yes", "-c", "size=5")
    assert loose.code == 0, loose.stderr + loose.stdout  # the usual exit code
    assert "fake:CreateNamed" in json.dumps(loose.events)
    assert any(e.get("event") == "warning" and "denied" in e["message"] for e in loose.events)
    check = loose.event("permissions.check")
    assert check["counts"]["denied"] == 1 and check["principals"][BACKEND]["apply"] == principal("apply")
    text = perms.bdz("plan", "--check-permissions", "-c", "v=1", "-c", "auto=yes", "-c", "size=5")
    assert "Permissions (apply as " + principal("apply") in text.stdout, text.stdout
    assert "DENIED" in text.stdout and "fake:CreateNamed" in text.stdout
    # the written plan file carries no check result
    artifact = adapter.plan_artifact(loose.event("plan")["plan_path"])
    assert "denied" not in json.dumps(artifact["permissions"])


# --------------------------------------------------------------------------- PM-11 `check`, `permissions check`


def test_pm11_check_without_provider_check_is_unknown(perms):
    perms.apply("v=1")
    perms.control.control("permissions", mode="check_off")
    result = perms.bdz("permissions", "check", "--json", "-c", "v=1", "-c", "size=5")
    assert result.code == 0, result.stderr + result.stdout
    check = result.event("permissions.check")
    assert check["results"] and {r["decision"] for r in check["results"]} == {"unknown"}
    assert {r["reason"] for r in check["results"]} == {f"unknown for backend {BACKEND} (provider has no "
                                                         "permission check)"}
    assert perms.bdz("permissions", "check", "--fail-on-unknown", "-c", "v=1").code == 3


def test_permissions_check_command(perms):
    perms.apply("v=1")
    doc = perms.show("-c", "v=1")
    statements = perms.render(doc["requirements"], {BACKEND: {"kind": "fake", "config": {}}})
    perms.enforce(statements)
    ok = perms.bdz("permissions", "check", "--json")
    assert ok.code == 0, ok.stderr + ok.stdout
    counts = ok.event("permissions.check")["counts"]
    assert counts["denied"] == 0 and counts["allowed"] > 0
    perms.enforce({**statements, "observe": [s for s in statements["observe"]
                                             if not s["action"].startswith("fake:ListTagged")]})
    refused = perms.bdz("permissions", "check", "--phase", "observe")
    assert refused.code == 3, refused.stderr + refused.stdout
    assert "fake:ListTagged" in refused.stdout and principal("observe") in refused.stdout
    named = perms.bdz("permissions", "check", "--json", "--phase", "observe",
                      "--principal", f"{BACKEND}=fake:{ACCOUNT}:role/pm-apply")
    assert {r["principal"] for r in named.event("permissions.check")["results"]} == {principal("apply")}


# --------------------------------------------------------------------------- PM-15, PM-18 `policy`


def test_pm15_render_splitting(perms, tmp_path):
    perms.apply("v=1")
    out = tmp_path / "docs"
    result = perms.bdz("permissions", "policy", "--phase", "apply", "--out", str(out))
    assert result.code == 0, result.stderr + result.stdout
    whole = json.loads((out / "index.json").read_text("utf-8"))
    assert [d["file"] for d in whole["documents"]] == [f"{BACKEND}.apply.1.json"]
    size = max(len(json.dumps(s, sort_keys=True)) for s in json.loads(
        (out / whole["documents"][0]["file"]).read_text("utf-8"))["statements"])
    _append_toml(perms, f'[permissions.render.fake]\nmax_document_size = {size * 3}\n')
    split = tmp_path / "split"
    assert perms.bdz("permissions", "policy", "--phase", "apply", "--out", str(split)).code == 0
    index = json.loads((split / "index.json").read_text("utf-8"))
    files = [d["file"] for d in index["documents"]]
    assert len(files) > 1 and files == [f"{BACKEND}.apply.{n}.json" for n in range(1, len(files) + 1)]
    for item in index["documents"]:
        assert len((split / item["file"]).read_bytes()) <= size * 3 + 1  # its content, a newline
    covered = sorted(i for d in index["documents"] for i in d["requirements"])
    assert covered == list(range(len(index["requirements"])))
    again = tmp_path / "again"
    assert perms.bdz("permissions", "policy", "--phase", "apply", "--out", str(again)).code == 0
    assert json.loads((again / "index.json").read_text("utf-8")) == index  # deterministic
    # one requirement larger than the limit: not rendered, said, never dropped
    path = perms.project.root / "buldoz.toml"
    path.write_text(path.read_text("utf-8").replace(f"max_document_size = {size * 3}", "max_document_size = 40"))
    tiny = perms.bdz("permissions", "policy", "--phase", "apply", "--json")
    assert tiny.code == 0, tiny.stderr
    listed = tiny.event("permissions.documents")
    assert listed["not_rendered"] and all(n["reason"] for n in listed["not_rendered"])
    assert "not rendered" in tiny.stdout + tiny.stderr


def test_pm18_policy_needs_no_credentials(perms, tmp_path):
    perms.apply("v=1")
    for phase in ("resolve", "observe", "secrets", "apply"):  # no credential works: none is asked
        (perms.project.root.parent / f"{phase}.json").unlink()
    event_plan = tmp_path / "unused"
    since = perms.mark()
    for args in (("--phase", "observe,apply"), ("--format", "json"), ("--merge-phases", "--phase", "observe,apply")):
        result = perms.bdz("permissions", "policy", *args)
        assert result.code == 0, result.stderr + result.stdout
        assert "pm-apply" not in result.stdout and "PMAK" not in result.stdout + result.stderr
        assert "pm-observe" not in result.stdout + result.stderr
    assert {c["op"] for c in perms.calls(since)} <= {"config"}, perms.calls(since)
    native = perms.bdz("permissions", "policy", "--phase", "observe,apply", "--out", str(tmp_path / "o"))
    index = json.loads((tmp_path / "o" / "index.json").read_text("utf-8"))
    assert {d["phase"] for d in index["documents"]} == {"observe", "apply"} and native.code == 0
    merged = perms.bdz("permissions", "policy", "--merge-phases", "--phase", "observe,apply", "--out",
                       str(tmp_path / "m"))
    assert merged.code == 0
    index = json.loads((tmp_path / "m" / "index.json").read_text("utf-8"))
    assert {d["phase"] for d in index["documents"]} == {"apply"}
    assert event_plan.exists() is False


def test_policy_text_output(perms):
    perms.apply("v=1")
    result = perms.bdz("permissions", "policy", "--phase", "observe")
    assert result.code == 0, result.stderr
    assert result.stdout.startswith(f"# {BACKEND}.observe.1.json: buldoz-demo-dev")
    body = result.stdout.split("\n", 1)[1]
    assert json.loads(body)["statements"]


# --------------------------------------------------------------------------- PM-17


@pytest.fixture
def kms(tmp_path, fake_cloud, control):
    """The secrets program with a store ref read through the fake (`ssm:`), a
    sink, and store keys wrapped by the fake's KMS."""

    class Kms:
        ref = f"ssm:{BACKEND}@/pm/db"

        def __init__(self):
            self.control = control
            self.store_path = str(tmp_path / "state.db")
            self.program = tmp_path / "prog"
            shutil.copytree(FIXTURES / "secrets", self.program, ignore=shutil.ignore_patterns("__pycache__"))
            self.providers = {"fake": {"command": [sys.executable, "-m", "buldoz_fake.provider"],
                                       "env": {"BULDOZ_FAKE_SOCKET": fake_cloud,
                                               "BULDOZ_FAKE_REGISTRY": str(REGISTRY)}}}
            self.settings = {"permissions": {"record": True},
                             "encryption": {"kek": f"kms:{BACKEND}@key/primary", "mode": "fields",
                                            "backends": {BACKEND: {"kind": "fake",
                                                                   "config": dict(INSTANCE)}}}}
            control.cloud("put_secret", uri="ssm:/pm/db", value="pm-db-password-0123456789")

        def run(self, plan_only: bool = False, **cfg: str) -> dict[str, Any]:
            return adapter.run(str(self.program / "main.py"), stack=STACK, store_path=self.store_path,
                               providers=self.providers, registries={"fake": str(REGISTRY)},
                               config={**CONFIG, "db_password": {"secret": self.ref}, **cfg}, secrets={},
                               plan_only=plan_only, settings=self.settings)

    return Kms()


def test_pm17_secrets_and_keys(kms):
    first = kms.run()
    assert first["status"] == "finished", first["message"]
    planned = kms.run(plan_only=True, with_sink="1")
    assert {(a["address"], a["kind"]) for a in planned["actions"]} == {("sunk", "create")}
    reqs = planned["permissions"]["requirements"]
    by_op: dict[str, list[dict[str, Any]]] = {}
    for r in reqs:
        for w in r["why"]:
            by_op.setdefault(w["operation"], []).append(r)
    [get] = by_op["get_secret"]
    assert (get["backend"], get["phase"], get["action"], get["resource"]) == (
        BACKEND, "secrets", "fake:GetSecretValue", {"exact": "ssm:/pm/db"})
    assert [w["note"] for w in get["why"]] == [kms.ref]
    [put] = by_op["put_secret"]  # the sink of the created `sunk`
    assert (put["phase"], put["action"], put["resource"]) == ("apply", "fake:PutSecretValue",
                                                              {"exact": "ssm:/sc/sunk"})
    assert [(w["address"], w["action_id"]) for w in put["why"]] == [
        ("sunk", next(a["id"] for a in planned["actions"] if a["address"] == "sunk"))]
    unwraps = by_op["unwrap_key"]
    stacks = {c["values"][0] for r in unwraps for c in r["conditions"] if c["key"].endswith("stack")}
    assert stacks == {STACK, "*"}  # the stack's data key, the store's HMAC key: conditioned on the context
    assert all(r["phase"] == "secrets" and r["action"] == "fake:Decrypt" and r["resource"] == {"exact": "key/primary"}
               for r in unwraps)
    assert "wrap_key" not in by_op  # the stack's data key exists


# --------------------------------------------------------------------------- PM-05


@pytest.fixture
def crash(tmp_path, fake_cloud, control) -> Crash:
    harness = Crash(tmp_path, fake_cloud, control)
    harness.converge(kind="none")
    return harness


def test_pm05_contingent_identify_recover(crash):
    planned = crash.apply(plan_only=True, settings={"permissions": {"record": True}}, kind="named")
    reqs = planned["permissions"]["requirements"]
    contingent = [r for r in reqs if r["contingent"]]
    assert {w["operation"] for r in contingent for w in r["why"]} == {"identify:recover"}

    def documents(requirements):
        rendered = adapter.render_permissions(requirements, backends={BACKEND: {"kind": "fake", "config": {}}},
                                              providers=crash.providers, registries={"fake": str(REGISTRY)},
                                              format="fake-document")
        return [s for d in rendered[BACKEND]["documents"] for s in json.loads(d["content"])["statements"]]

    crash.crash_held("C2", "create", "fake:Named", kind="named")
    crash.control.control("enforce_permissions", principal="ambient",
                          document={"version": 1, "statements": documents([r for r in reqs if not r["contingent"]])})
    with pytest.raises(Exception) as exc:
        crash.recover(kind="named")
    assert "Forbidden" in str(exc.value) and "identify:recover" in str(exc.value), exc.value
    crash.control.control("enforce_permissions", principal="ambient",
                          document={"version": 1, "statements": documents(reqs)})
    report = crash.recover(kind="named")
    assert [e["resolution"] for e in report["entries"]] == ["done"], report
    assert crash.row("res")["status"] == "live"
