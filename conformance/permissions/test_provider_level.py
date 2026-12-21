"""PM-03, PM-04, PM-06, PM-07, PM-16, PM-19 (18, M7.2): requirements at
provider level (the fake's capability), rendered as `fake-document`s and
enforced by the fake cloud (`enforce_permissions`) under one principal per
phase (file credentials)."""

from __future__ import annotations

import json
import shutil
import sys
from typing import Any

import pytest
from backend.conftest import REGISTRY

import adapter
from buldoz_provider.permissions import selector_covers
from conftest import FIXTURES

ACCOUNT = "000000000001"
BACKEND = "fake.default"
PHASES = ("resolve", "observe", "secrets", "apply")
INSTANCE = {"partition": "fake", "account": ACCOUNT, "region": "eu-west-3"}
SECRET_CONFIG = '[config]\ndb_password = { secret = "env:DB_PASSWORD" }\n'
ENV = {"DB_PASSWORD": "pm-password-0123456789"}


def principal(phase: str) -> str:
    return f"fake:{ACCOUNT}:role/pm-{phase}"


class Perms:
    """A CLI project with one credentials file per phase, and the fake's
    controls."""

    def __init__(self, project, control, tmp_path):
        self.project, self.control = project, control
        extra = []
        for phase in PHASES:
            path = tmp_path / f"{phase}.json"
            path.write_text(json.dumps({"principal": principal(phase), "account": ACCOUNT,
                                        "access_key_id": f"PMAK{phase.upper()}", "secret_key": f"pm-secret-{phase}",
                                        "session": f"{phase}-1"}))
            extra.append(f'[credentials."{BACKEND}".{phase}]\nsource = "file"\npath = "{path}"\n')
        shutil.copy(FIXTURES / "permissions" / "kinds.py", project.root / "kinds.py")
        project.write_toml("\n" + "\n".join(extra), entry="kinds.py")
        path = project.root / "buldoz.toml"
        path.write_text(path.read_text("utf-8").replace("[config]\n", SECRET_CONFIG, 1), "utf-8")
        self.providers = {"fake": {"command": [sys.executable, "-m", "buldoz_fake.provider"],
                                   "env": {"BULDOZ_FAKE_SOCKET": project.socket,
                                           "BULDOZ_FAKE_REGISTRY": str(REGISTRY)}}}
        self.registries = {"fake": str(REGISTRY)}

    def bdz(self, *args: str):
        return self.project.bdz(*args, env=ENV)

    def apply(self, *config: str, ok: bool = True):
        args = [a for c in config for a in ("-c", c)]
        result = self.bdz("apply", "--yes", "--json", *args)
        if ok:
            assert result.code == 0, result.stderr + result.stdout
        return result

    def plan(self, *config: str) -> dict[str, Any]:
        args = [a for c in config for a in ("-c", c)]
        result = self.bdz("plan", "--json", *args)
        assert result.code in (0, 2), result.stderr + result.stdout
        return result.event("plan")

    def show(self, *args: str) -> dict[str, Any]:
        result = self.bdz("permissions", "show", "--json", *args)
        assert result.code == 0, result.stderr + result.stdout
        return result.event("permissions.requirements")

    def render(self, requirements: list[dict[str, Any]], backends: dict[str, Any], **options: Any
               ) -> dict[str, list[dict[str, Any]]]:
        """phase → the statements of its rendered documents."""
        out: dict[str, list[dict[str, Any]]] = {}
        for phase in PHASES:
            reqs = [r for r in requirements if r["phase"] == phase and r["backend"] == BACKEND]
            if not reqs:
                continue
            rendered = adapter.render_permissions(reqs, backends=backends, providers=self.providers,
                                                  registries=self.registries, format="fake-document", **options)
            result = rendered[BACKEND]
            assert result["not_rendered"] == []
            out[phase] = [s for d in result["documents"] for s in json.loads(d["content"])["statements"]]
        return out

    def enforce(self, statements: dict[str, list[dict[str, Any]]]) -> None:
        for phase in PHASES:  # a phase with no requirement: an empty document (nothing allowed)
            self.control.control("enforce_permissions", principal=principal(phase),
                                 document={"version": 1, "statements": statements.get(phase, [])})

    def state(self, stack: str = "demo-dev") -> dict[str, Any]:
        return adapter.state(self.project.store_path, stack, include_gone=False)

    def mark(self) -> int:
        calls = self.control.control("calls")
        return calls[-1]["seq"] if calls else 0

    def calls(self, since: int) -> list[dict[str, Any]]:
        return self.control.control("calls", since=since)


@pytest.fixture
def perms(project, control, tmp_path) -> Perms:
    return Perms(project, control, tmp_path)


def denied(calls: list[dict[str, Any]]) -> list[tuple[str, str, Any]]:
    return [(c["op"], c.get("action"), c.get("resource")) for c in calls if c.get("error") == "AccessDenied"]


def used(requirement: dict[str, Any], calls: list[dict[str, Any]]) -> bool:
    """A call of the run needed this requirement's action on a resource its
    selector covers (a list's need has no resource: `any` only)."""
    for call in calls:
        for need in call.get("needs") or []:
            if need["action"] != requirement["action"]:
                continue
            if need["resource"] is None:
                if requirement["resource"].get("any"):
                    return True
            elif selector_covers(requirement["resource"], need["resource"]):
                return True
    return False


# --------------------------------------------------------------------------- PM-03 / PM-04


def _setup_kinds(perms: Perms) -> None:
    """dev at v=1; the composite `partial` left partial (its versioning step
    fails) then converged outside on that step (a resume); prod's mover; the
    object to adopt made out of band."""
    perms.apply("v=1")
    perms.control.control("fail", op="update", type="fake:Composite", step="versioning", error="Invalid", times=1)
    assert perms.apply("v=1", "partial=yes", ok=False).code != 0
    [obj] = [o for o in perms.control.control("objects", type="fake:Composite")
             if o["properties"]["Name"] == "pm-partial"]
    perms.control.control("mutate", pid=obj["pid"], patch={"Versioning": "Enabled",
                                                           "Encryption": {"Algorithm": "AES256"}})
    perms.apply("stage=prod")
    perms.control.control("create", instance=INSTANCE, type="fake:Named",
                          properties={"Name": "pm-legacy", "Target": "t", "Tags": []})


KINDS = {("cbd", "replace.create"), ("cbd", "replace.delete"), ("comp", "update"), ("dbr", "replace.create"),
         ("dbr", "replace.delete"), ("fresh", "create"), ("gone", "delete"), ("kept", "release"),
         ("late", "create"), ("legacy", "adopt"), ("mover", "move"), ("new", "move"), ("partial", "resume"),
         ("upd", "update")}


def test_pm03_pm04_every_action_kind_under_the_rendered_documents(perms):
    _setup_kinds(perms)
    event = perms.plan("v=2", "partial=yes")
    assert {(a["address"], a["kind"]) for a in event["actions"]} == KINDS
    doc = perms.show("--plan", event["plan_path"])
    assert doc["coverage"][BACKEND]["level"] == "provider"
    artifact = adapter.plan_artifact(event["plan_path"])
    statements = perms.render(doc["requirements"], artifact["backends"])
    assert set(statements) == {"observe", "apply"}
    perms.enforce(statements)  # resolve and secrets: empty documents (the run needs nothing there)

    # PM-03: the apply succeeds under the documents, no call refused
    since = perms.mark()
    result = perms.bdz("apply", "--yes", "--json", event["plan_path"])
    calls = perms.calls(since)
    assert denied(calls) == [], result.stderr
    assert result.code == 0, result.stderr + result.stdout
    assert {c["principal"] for c in calls} <= {principal("observe"), principal("apply")}
    assert all(c.get("needs") for c in calls if c["op"] != "whoami")  # every cloud call authorized

    # PM-04: every non-contingent requirement is used by a call; contingent ones are flagged only
    assert [r for r in doc["requirements"] if not r["contingent"] and not used(r, calls)] == []
    contingent = [r for r in doc["requirements"] if r["contingent"]]
    assert contingent and {w["operation"] for r in contingent for w in r["why"]} == {"identify:recover"}


# --------------------------------------------------------------------------- PM-06


def _as(phase: str) -> dict[str, Any]:
    return {"phase": phase, "credentials": {"principal": principal(phase), "account": ACCOUNT}}


def _tags(obj: dict[str, Any]) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in obj["properties"].get("Tags") or []}


def _kv(tags: dict[str, str]) -> list[dict[str, str]]:
    return [{"Key": k, "Value": v} for k, v in sorted(tags.items())]


def _refused(perms: Perms, op: str, **params: Any) -> bool:
    from buldoz_fake.client import CloudError

    try:
        perms.control.cloud(op, instance=INSTANCE, auth=_as("apply"), **params)
    except CloudError as exc:
        assert "AccessDenied" in str(exc) or "not authorized" in str(exc), exc
        return True
    return False


def _object(perms: Perms, type_name: str, **props: Any) -> dict[str, Any]:
    return next(o for o in perms.control.control("objects", type=type_name)
                if all(o["properties"].get(k) == v for k, v in props.items()))


@pytest.mark.parametrize("scope_tags", [True, False])
def test_pm06_ownership_scoping(perms, scope_tags):
    perms.apply("v=1")
    own = _object(perms, "fake:Tagged", Name="pm-upd")
    markers = {k: v for k, v in _tags(own).items() if k in ("buldoz:managed-by", "buldoz:stack", "buldoz:address")}
    assert markers["buldoz:stack"] == "demo-dev"
    # objects of the type carrying another stack's, and another store's, markers
    foreign = {}
    for name, patch in (("other-stack", {"buldoz:stack": "demo-qa"}), ("other-store", {"buldoz:managed-by": "zz"})):
        made = perms.control.control("create", instance=INSTANCE, type="fake:Tagged",
                                     properties={"Name": f"pm-{name}", "Size": 1,
                                                 "Tags": _kv({**markers, **patch, "buldoz:address": name})})
        foreign[name] = made["identifier"]

    doc = perms.show("-c", "v=2", *(() if scope_tags else ("--no-scope-tags",)))  # v=2: a TaggedLate too
    statements = perms.render(doc["requirements"], {BACKEND: {"kind": "fake", "config": {}}}, scope_tags=scope_tags)
    update = [s for s in statements["apply"] if s["action"] == "fake:UpdateTagged"]
    # stack mode: the type's pattern (the foreign objects are under it: only the conditions tell them apart)
    assert [s["resource"] for s in update] == [{"pattern": f"fake:{ACCOUNT}:Tagged/*"}]
    perms.enforce(statements)
    blocked = []
    for name, ident in foreign.items():
        if _refused(perms, "update", type="fake:Tagged", identifier=ident, properties={"Size": 3}):
            blocked.append(("update", name))
        if _refused(perms, "delete", type="fake:Tagged", identifier=ident):
            blocked.append(("delete", name))
    if scope_tags:  # another stack's, another store's objects: refused; this stack's own: allowed
        assert blocked == [("update", "other-stack"), ("delete", "other-stack"), ("update", "other-store"),
                           ("delete", "other-store")]
    else:  # no ownership conditions: the selector alone decides
        assert blocked == []
    assert not _refused(perms, "update", type="fake:Tagged", identifier=own["identifier"], properties={"Size": 3})

    # tag_on_create: the create carries the markers as request tags
    stack_markers = {k: markers[k] for k in ("buldoz:managed-by", "buldoz:stack")}
    created = {"Name": "pm-new", "Size": 1, "Tags": _kv({**stack_markers, "buldoz:address": "new"})}
    assert not _refused(perms, "create", type="fake:Tagged", properties=created)
    bare = {"Name": "pm-bare", "Size": 1, "Tags": _kv({"buldoz:address": "bare"})}
    assert _refused(perms, "create", type="fake:Tagged", properties=bare) is scope_tags
    alien = {"Name": "pm-alien", "Size": 1, "Tags": _kv({**stack_markers, "buldoz:stack": "demo-qa"})}
    assert _refused(perms, "create", type="fake:Tagged", properties=alien) is scope_tags

    # create-then-tag: the create unconditioned, its tag call request-tagged
    late = perms.control.cloud("create", instance=INSTANCE, type="fake:TaggedLate",
                               properties={"Description": "late"}, auth=_as("apply"))
    ident = late["done"]["identifier"]
    assert _refused(perms, "tag", type="fake:TaggedLate", identifier=ident,
                    tags=_kv({**stack_markers, "buldoz:stack": "demo-qa"})) is scope_tags
    assert not _refused(perms, "tag", type="fake:TaggedLate", identifier=ident,
                        tags=_kv({**stack_markers, "buldoz:address": "late"}))
    if scope_tags:
        conditions = {s["action"]: s["conditions"] for s in statements["apply"]
                      if s["action"] in ("fake:CreateTaggedLate", "fake:CreateTagged")}
        assert conditions["fake:CreateTaggedLate"] == []
        assert {c["kind"] for c in conditions["fake:CreateTagged"]} == {"request_tag"}


# --------------------------------------------------------------------------- PM-07


def test_pm07_lists_never_tag_scoped_and_phase_violation(perms):
    perms.apply("v=1")
    own = _object(perms, "fake:Tagged", Name="pm-upd")
    markers = {k: v for k, v in _tags(own).items() if k.startswith("buldoz:")}
    for i, patch in enumerate(({"buldoz:stack": "demo-qa"}, {"buldoz:managed-by": "zz"}, {})):
        tags = {**markers, **patch, "buldoz:address": f"foreign{i}"} if patch else {"team": "none"}
        perms.control.control("create", instance=INSTANCE, type="fake:Tagged",
                              properties={"Name": f"pm-foreign-{i}", "Size": 1, "Tags": _kv(tags)})

    doc = perms.show()
    lists = [r for r in doc["requirements"] if r["action"].startswith("fake:List")]
    assert lists and all(r["phase"] == "observe" and r["resource"] == {"any": True} and r["conditions"] == []
                         for r in lists)
    perms.enforce(perms.render(doc["requirements"], {BACKEND: {"kind": "fake", "config": {}}}))
    since = perms.mark()
    plan = perms.bdz("plan", "--json", "-c", "v=1", "--refresh", "full")
    calls = perms.calls(since)
    assert denied(calls) == [], plan.stderr
    assert plan.code == 0, plan.stderr + plan.stdout
    assert plan.event("plan")["actions"] == []  # every row found, nothing absent: the lists were complete
    by_owner = [c for c in calls if c["op"] == "list" and c["selector"] == "by_owner"]
    assert {c["type"] for c in by_owner} >= {"fake:Tagged", "fake:Composite", "fake:Named"}
    assert all(c["principal"] == principal("observe") for c in calls if c["op"] == "list")
    assert "partial" not in (plan.stdout + plan.stderr).lower()

    # a provider answering a write for `observe`: refused, never rendered
    perms.control.control("enforce_permissions", principal=principal("observe"), document=None)
    perms.control.control("permissions", mode="on", inject={"phase": "observe", "action": "fake:DeleteTagged"})
    result = perms.bdz("permissions", "show", "--json")
    assert result.code != 0
    assert "permissions.phase_violation" in result.stdout + result.stderr
    assert "fake:DeleteTagged" in result.stdout + result.stderr


# --------------------------------------------------------------------------- PM-16


def _resources(doc: dict[str, Any], address: str, operation: str) -> list[dict[str, Any]]:
    return [r["resource"] for r in doc["requirements"] if r["phase"] == "apply"
            and any(w.get("address") == address and w["operation"] == operation for w in r["why"])]


def test_pm16_narrowing(perms):
    named = f"fake:{ACCOUNT}:Named/"
    perms.apply("v=1")
    stack = perms.show("-c", "auto=yes")
    # derived identity: exact; a Tagged create: the type's pattern; an autoname: its prefix
    assert _resources(stack, "dbr", "create") == [{"exact": named + "pm-dbr-1"}]
    assert _resources(stack, "dbr", "delete") == [{"exact": named + "pm-dbr-1"}]
    assert _resources(stack, "upd", "create") == [{"pattern": f"fake:{ACCOUNT}:Tagged/*"}]
    [auto] = _resources(stack, "auto", "create")
    assert set(auto) == {"pattern"} and auto["pattern"].startswith(named + "auto") and auto["pattern"].endswith("*")
    assert auto["pattern"] != named + "*"

    event = perms.plan("v=1", "auto=yes", "size=5")
    assert {(a["address"], a["kind"]) for a in event["actions"]} == {("auto", "create"), ("upd", "update")}
    plan = perms.show("--plan", event["plan_path"])
    actions = adapter.plan_artifact(event["plan_path"])["actions"]
    name = next(a for a in actions if a["address"] == "auto")["after"]["Name"]
    assert name.startswith("auto") and _resources(plan, "auto", "create") == [{"exact": named + name}]
    upd = perms.state()["upd"]["data"]["identifier"]["Id"]
    assert _resources(plan, "upd", "update:attributes")  # the update and its read, on the object only
    assert all(r == {"exact": f"fake:{ACCOUNT}:Tagged/{upd}"} for r in _resources(plan, "upd", "update:attributes"))


# --------------------------------------------------------------------------- PM-19


def test_pm19_move_between_stacks(perms):
    perms.apply("v=1")
    perms.apply("stage=prod")
    mover = _object(perms, "fake:Tagged", Name="pm-mover")
    assert _tags(mover)["buldoz:stack"] == "demo-prod"
    event = perms.plan("v=1", "mover=yes")
    assert {(a["address"], a["kind"]) for a in event["actions"]} == {("mover", "move")}
    doc = perms.show("--plan", event["plan_path"])
    [rewrite] = [r for r in doc["requirements"] if r["action"] == "fake:TagResource"]
    stack_conditions = {(c["kind"], tuple(c["values"])) for c in rewrite["conditions"] if c["key"] == "buldoz:stack"}
    assert stack_conditions == {("resource_tag", ("demo-prod",)), ("request_tag", ("demo-dev",))}
    assert rewrite["resource"] == {"exact": f"fake:{ACCOUNT}:Tagged/{mover['identifier']['Id']}"}

    backends = adapter.plan_artifact(event["plan_path"])["backends"]
    planned = perms.render(doc["requirements"], backends)
    dest = perms.render(perms.show("-c", "v=1")["requirements"], backends)  # each stack's own document
    source = perms.render(perms.show("-c", "stage=prod")["requirements"], backends)
    markers = {k: v for k, v in _tags(mover).items() if k.startswith("buldoz:")}
    rewritten = _kv({**markers, "buldoz:stack": "demo-dev", "buldoz:address": "mover"})
    # the destination's own document (its stack on the resource) and the source's (the marker guard: an
    # ordinary tag call may not touch the marker keys) each refuse the rewrite
    for document in (dest["apply"], source["apply"]):
        perms.control.control("enforce_permissions", principal=principal("apply"),
                              document={"version": 1, "statements": document})
        assert _refused(perms, "tag", type="fake:Tagged", identifier=mover["identifier"], tags=rewritten)
    assert _tags(_object(perms, "fake:Tagged", Name="pm-mover"))["buldoz:stack"] == "demo-prod"

    # the move itself, under the plan's documents: both stacks in one statement
    perms.enforce(planned)
    since = perms.mark()
    result = perms.bdz("apply", "--yes", "--json", event["plan_path"])
    assert denied(perms.calls(since)) == [], result.stderr
    assert result.code == 0, result.stderr + result.stdout
    tags = _tags(_object(perms, "fake:Tagged", Name="pm-mover"))
    assert (tags["buldoz:stack"], tags["buldoz:address"]) == ("demo-dev", "mover")
