"""FN-04, FN-05 (apply half) (20 § Unknowns, § Errors; build-order step FN4):
a provider-function call over a value the cloud assigns at create stays an
``fn`` plan value; the executor evaluates it at apply once its arguments are
known — through the run's provider, memoized — and the cloud and the row
hold the computed value; the next plan is empty. The same through a plan
file, whose embedded function entry is all the apply needs (the bundle is
deleted from disk first). A call the provider refuses at apply fails its
action (``Invalid``, one call, no retry), blocks its dependents, and lets
independent branches finish. The fixture program
(fixtures/engine/functions.py, cases ``late`` and ``late_refused``) writes
the IR ``fn`` nodes itself: the frontend's stubs are FN5."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from backend.conftest import control, fake_cloud  # noqa: F401 - fixtures
from engine.conftest import CONFIG, PROGRAMS, SECRETS, Engine

import adapter
from buldoz_core.registry import Bundle
from buldoz_engine.functions import Functions


@pytest.fixture
def engine(tmp_path, fake_cloud, fake_with_functions) -> Engine:  # noqa: F811 - fixture
    """The engine with its own copy of the fake's bundle holding its function entries."""
    program_dir = tmp_path / "prog"
    shutil.copytree(PROGRAMS, program_dir, ignore=shutil.ignore_patterns("__pycache__"))
    e = Engine(program_dir, tmp_path / "state.db", fake_cloud)
    e.registry = tmp_path / "fake-bundle"
    shutil.copytree(fake_with_functions[1], e.registry)
    return e


def counting(engine: Engine) -> Functions:
    """The run's function evaluator, handed by the caller so its counters can be read."""
    return Functions({"fake": Bundle.open(str(engine.registry))})


def ids(engine: Engine) -> dict[str, str]:
    return {a: r["data"]["observed"].get("Id") for a, r in engine.state(include_gone=False).items()}


def test_fn04_late_bound_calls_are_evaluated_at_apply(engine):
    functions = counting(engine)
    planned = engine.run("functions.py", plan_only=True, case="late", settings={"_functions": functions})
    assert planned["status"] == "planned", planned
    [dst] = [a for a in planned["actions"] if a["address"] == "dst"]
    assert dst["after"]["Payload"]["$t"] == "fn" and dst["after"]["Payload"]["fn"] == "fake::concat"
    assert functions.provider_calls == 0  # nothing over the unknown is sent at plan

    functions = counting(engine)
    result = engine.run("functions.py", case="late", settings={"_functions": functions})
    assert result["status"] == "finished", result
    src_id = ids(engine)["src"]
    assert src_id
    rows = engine.state(include_gone=False)
    for address, want in (("dst", f"{src_id}-x"), ("nested", f"{src_id}/y"), ("twice", f"{src_id}-x")):
        data = rows[address]["data"]
        assert data["applied_inputs"]["Payload"] == data["observed"]["Payload"] == want, (address, data)
    # concat(-, id, x) once for two sites, echo(id), concat(/, …): one call each, at apply
    assert functions.provider_calls == 3, functions.provider_calls
    # the calls are pure: the next plan evaluates the same values at plan time, nothing to change
    again = engine.plan("functions.py", case="late")
    assert again["status"] == "planned" and again["actions"] == [] and again["summary"]["counts"] == {}, again


def test_fn04_through_a_plan_file_with_the_bundle_deleted(engine, tmp_path):
    job = {"program": str(engine.program_dir / "functions.py"), "stack": engine.stack,
           "store": f"sqlite:{engine.store_path}", "providers": engine.providers,
           "registries": {"fake": str(engine.registry)}, "config": {**CONFIG, "case": "late"},
           "secrets": SECRETS, "answers": {"secrets": list(SECRETS)}, "plan_dir": str(tmp_path / "plans")}
    code, out, err = adapter.engine_command("plan", job, str(tmp_path / "job.json"))
    assert code == 0, (out, err[-2000:])
    artifact = json.loads(Path(out["plan_path"]).read_text())
    [dst] = [a for a in artifact["actions"] if a["address"] == "dst"]
    assert dst["after"]["Payload"] == {"$t": "fn", "fn": "fake::concat", "origin": {
        "file": "functions.py", "line": 1, "column": 1}, "args": [
        "-", {"$t": "unknown", "from": {"address": "src", "path": ["Id"]}}, "x"]}
    flows = [f for u in artifact["unknowns"] for f in u["flows_into"]]
    assert flows and all(f["certain"] is False for f in flows)
    embedded = {k: v for k, v in artifact["registry"].items() if "::" in k}
    want = Bundle.open(str(engine.registry))
    assert sorted(embedded) == ["fake::concat", "fake::echo"]
    assert all(v["entry_hash"] == want.index[k] for k, v in embedded.items())
    from buldoz_core.schema import packaged_schema

    if "plan_fn" not in packaged_schema("plan.schema.json")["$defs"]:  # the engine reads plan files with it
        pytest.skip("buldoz-python's copy of plan.schema.json predates plan_fn: sync it, bump BULDOZ_PYTHON_REV")

    shutil.rmtree(engine.registry)  # 08: apply needs the plan, not the bundle
    code, out, err = adapter.engine_command("apply", job, str(tmp_path / "job.json"), "--plan", out["plan_path"])
    assert out.get("status") == "finished", (code, out, err[-2000:])
    rows = engine.state(include_gone=False)
    src_id = rows["src"]["data"]["observed"]["Id"]
    assert rows["dst"]["data"]["observed"]["Payload"] == f"{src_id}-x"
    assert rows["nested"]["data"]["observed"]["Payload"] == f"{src_id}/y"


def test_fn04_a_tampered_function_entry_is_refused(engine, tmp_path):
    """The embedded entry is checked against its hash and the entry schema
    before anything starts (planfile.registry)."""
    from buldoz_core import canonicalize, digest
    from buldoz_engine.planfile import EmbeddedRegistry, PlanFileError

    job = {"program": str(engine.program_dir / "functions.py"), "stack": engine.stack,
           "store": f"sqlite:{engine.store_path}", "providers": engine.providers,
           "registries": {"fake": str(engine.registry)}, "config": {**CONFIG, "case": "late"},
           "secrets": SECRETS, "answers": {"secrets": list(SECRETS)}, "plan_dir": str(tmp_path / "plans")}
    code, out, err = adapter.engine_command("plan", job, str(tmp_path / "job.json"))
    assert code == 0, (out, err[-2000:])
    artifact = json.loads(Path(out["plan_path"]).read_text())
    item = artifact["registry"]["fake::concat"]
    item["entry"]["summary"] = "changed"
    with pytest.raises(PlanFileError, match="does not match its hash"):
        EmbeddedRegistry.from_plan(artifact)
    item["entry_hash"] = digest(item["entry"])
    item["entry"]["params"][0]["variadic"] = True  # variadic but not the last
    item["entry_hash"] = digest(item["entry"])
    with pytest.raises(PlanFileError, match="variadic but not the last"):
        EmbeddedRegistry.from_plan(artifact)
    assert canonicalize(artifact)  # still a document: only the entry is wrong


def test_fn05_a_call_refused_at_apply_fails_its_action(engine):
    functions = counting(engine)
    result = engine.run("functions.py", case="late_refused", settings={"_functions": functions})
    assert result["status"] == "failed", result
    by_address = {o["address"]: o for o in result["outcomes"].values()}
    port = by_address["port"]
    assert port["status"] == "failed" and port["error"]["class"] == "Invalid", port
    for part in ("fake::parse_port", "functions.py:9", "port Payload", "is not a port number"):
        assert part in port["error"]["message"], port["error"]["message"]
    assert by_address["after_port"]["status"] == "blocked", by_address["after_port"]
    assert by_address["src"]["status"] == "done" and by_address["independent"]["status"] == "done"
    assert functions.provider_calls == 1  # deterministic: one call, never retried
    rows = engine.state(include_gone=False)
    assert "port" not in rows and "after_port" not in rows and {"src", "independent"} <= set(rows)
    # nothing was journaled for the failed action: it failed before its intent
    assert not [e for e in engine.journal(result["run_id"]) if e["address"] == "port"]
