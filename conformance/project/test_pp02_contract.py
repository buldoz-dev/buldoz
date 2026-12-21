"""PP-02 (19 § Conformance): the sample project provider passes the contract
kit (CF-02) as any provider does — the worker started the way the engine
starts it, ``buldoz.v1`` over go-plugin with AutoMTLS, tfplugin6 alongside;
the checks needing a role a project provider cannot serve (late tag,
derived identity, LRO) are skipped by the kit itself (``Driver.roles``). A
full run of its types through ``bdz`` converges (create, update, replace,
delete; plan empty after each apply); errors raised in the provider map to
their taxonomy classes; the worker dying at C2 on a create of the
observable type (the object made, the answer lost) leaves no duplicate."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from buldoz_provider import launch
from buldoz_provider.contract_kit import CHECKS, CheckSkipped, Kit, Sample

TAXONOMY = ["Transient", "Throttled", "AlreadyExists", "PreconditionFailed", "DependencyViolation",
            "OperationInProgress", "NotFound", "Invalid", "Forbidden", "QuotaExceeded", "Fatal"]


class SampleDriver:
    """The contract kit's view of the sample provider (fixtures/project/hooks)."""

    backend_id = "hooks.default"
    config: dict = {}
    store_id = "kitstore"
    roles = {"tagged", "secret"}  # no late tag, derived identity nor LRO (19 § Conformance)
    global_pids = True  # pids carry no account/region parts (19 § Plan and apply semantics)

    def __init__(self, store: Path):
        self.store = store

    def samples(self) -> dict[str, Sample]:
        return {
            "tagged": Sample(type="hooks:Webhook", desired=lambda s: {"url": f"https://hooks.internal/{s}"},
                             update={"url": "https://hooks.internal/updated"}),
            "secret": Sample(type="hooks:ApiKey", desired=lambda s: {"name": f"key-{s}"}, generated="secret"),
        }

    def expected_identity(self) -> dict[str, str]:
        return {}  # the worker holds no cloud identity (19 § The worker)

    def injectable_classes(self) -> list[str]:
        return list(TAXONOMY)

    def inject(self, op: str, type_name: str, error_class: str) -> str:
        self.store.mkdir(parents=True, exist_ok=True)
        (self.store / "inject.json").write_text(json.dumps({f"{op}:{type_name}": error_class}), "utf-8")
        return f"Injected{error_class}"


@pytest.fixture(scope="module")
def worker(tmp_path_factory):
    """The sample provider's worker, launched as the engine launches it."""
    from conftest import FIXTURES

    root = tmp_path_factory.mktemp("pp02-kit")
    declaration = root / "hooks.json"
    store = root / "store"
    declaration.write_text(json.dumps({"kind": "hooks", "project": str(FIXTURES / "project" / "hooks"),
                                       "code": [], "root": str(root), "allow": {"write": [str(store)]}}), "utf-8")
    client = launch([sys.executable, "-P", "-m", "buldoz_provider.host", str(declaration)],
                    env={**os.environ, "PP_STORE": str(store)}, versions=(6,), timeout=30)
    try:
        yield client, store
    finally:
        assert client.shutdown() == 0


@pytest.mark.parametrize("check", CHECKS, ids=[c.__name__.removeprefix("check_") for c in CHECKS])
def test_pp02_contract_kit(check, worker):
    client, store = worker
    try:
        check(Kit(client.channel, SampleDriver(store)))
    except CheckSkipped as exc:
        pytest.skip(f"PP-02: {exc}")
    # every check cleans up after itself: nothing of the sample's kept (Marker is never touched)
    for type_name in ("Webhook", "ApiKey"):
        file = store / f"{type_name}.json"
        assert not file.is_file() or json.loads(file.read_text("utf-8")) == {}


def _actions(plan: dict) -> list[tuple[str, str]]:
    return sorted((a["kind"], a["address"]) for a in plan["actions"])


def test_pp02_full_run_converges(project):
    """Create, update, replace, delete — every apply leaves an empty plan."""
    project.program('hook = hooks.Webhook("deploy", url="https://a", labels={"team": "x"})\n'
                    'hooks.Marker("seed", note="one")\n'
                    'hooks.ApiKey("key", name="ci")\n')
    project.ok("apply", "--yes")
    assert _actions(project.plan()) == []
    [hook] = project.objects("Webhook").values()
    assert hook["url"] == "https://a" and hook["labels"]["team"] == "x"
    assert hook["labels"]["buldoz:address"] == "deploy"  # the markers, written with the create
    key_row = project.row("key")
    assert key_row["observed"]["secret"] != {} and "sk-" not in json.dumps(key_row)  # generated: encrypted/HMAC

    # update (Webhook and Marker have update), plan empty after
    project.program('hook = hooks.Webhook("deploy", url="https://b", labels={"team": "x"})\n'
                    'hooks.Marker("seed", note="two")\n'
                    'hooks.ApiKey("key", name="ci")\n')
    assert _actions(project.plan()) == [("update", "deploy"), ("update", "seed")]
    project.ok("apply", "--yes")
    assert _actions(project.plan()) == []
    assert [v["url"] for v in project.objects("Webhook").values()] == ["https://b"]

    # replace: create_only inputs (Marker.slot, ApiKey.name: no update)
    before = set(project.objects("ApiKey"))
    project.program('hook = hooks.Webhook("deploy", url="https://b", labels={"team": "x"})\n'
                    'hooks.Marker("seed", note="two", slot="s2")\n'
                    'hooks.ApiKey("key", name="ci-2")\n')
    plan = project.plan()
    assert {a["address"] for a in plan["actions"] if a["kind"] == "replace.create"} == {"key", "seed"}
    project.ok("apply", "--yes")
    assert _actions(project.plan()) == []
    after = project.objects("ApiKey")
    assert len(after) == 1 and not set(after) & before  # the old key deleted, a new one made
    assert [h["op"] for h in project.marker_history()] == ["create", "update", "create", "delete"]

    # delete: the program declares none of them
    project.program('export("nothing", "declared")\n')
    assert {a["kind"] for a in project.plan()["actions"]} == {"delete"}
    project.ok("apply", "--yes")
    assert _actions(project.plan()) == []
    assert project.objects("Webhook") == {} and project.objects("ApiKey") == {} and project.objects("Marker") == {}
    assert project.marker_history()[-1] == {"op": "delete", "marker_id": project.marker_history()[-1]["marker_id"],
                                            "note": "two"}  # the delete got the row's applied inputs


@pytest.mark.parametrize(("error_class", "retried"), [("Invalid", False), ("Throttled", True), ("Fatal", False)])
def test_pp02_errors_map_to_their_taxonomy_class(project, error_class, retried):
    project.program('hooks.Webhook("deploy", url="https://a")\n')
    project.control("inject", {"create:hooks:Webhook": error_class})
    result = project.bdz("apply", "--yes", "--json")
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    outcomes = [o for e in events if e.get("event") == "apply" for o in e["outcomes"].values()
                if o["address"] == "deploy"]
    if retried:  # 05: Throttled is retried by the executor (the injection is one shot)
        assert result.code == 0, result.stdout + result.stderr
        assert len(project.objects("Webhook")) == 1
        return
    assert result.code != 0
    [failed] = [o for o in outcomes if o.get("status") == "failed"]
    assert failed["error"]["class"] == error_class
    assert failed["error"]["raw"]["code"] == f"Injected{error_class}"
    assert project.objects("Webhook") == {}


def test_pp02_worker_crash_at_c2_on_a_create_leaves_no_duplicate(project):
    """The worker makes the object, then dies before answering (C2: the call
    sent, no answer). The engine starts the worker again and finds the object
    by its markers (tags ownership, 03 § Recover) — never a second create."""
    project.program('hooks.Webhook("deploy", url="https://a")\n')
    project.control("crash", {"create:hooks:Webhook": True})
    project.bdz("apply", "--yes")  # whatever this run concludes, the next one converges
    project.ok("apply", "--yes")
    assert _actions(project.plan()) == []
    [hook] = project.objects("Webhook").values()
    assert project.row("deploy")["identifier"] == {"hook_id": hook["hook_id"]}
    assert len(list(project.ran.glob("*"))) >= 2  # the dead worker was started again
