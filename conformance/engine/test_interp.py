"""EN-49 (07 § D, proposal): a string built from a value known only at apply.

``Output.json_dumps({"arn": src.arn, "n": 1})`` with ``src`` created in the
same run: the frontend emits a ``cel`` part that JSON-encodes the ARN (FE-02);
the plan keeps it as an expression over the unknown ARN and the executor
evaluates it once the ARN is known (08 § Unknowns). Before, the plan replaced
the expression by the bare unknown and the ARN was sent unquoted: invalid
JSON in the cloud, then a perpetual replace (review of 12-18)."""

from __future__ import annotations

import json

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

import adapter
from conftest import SPECS, load_json
from engine.conftest import CONFIG, SECRETS

PROGRAM = "interp.py"


def by_address(result) -> dict[str, dict]:
    return {o["address"]: o for o in result["outcomes"].values()}


def description(control, name: str) -> str:
    [obj] = [o for o in control.control("objects", type="fake:Parent") if o["properties"].get("Name") == name]
    return obj["properties"]["Description"]


def test_en49_json_dumps_over_an_unknown_is_valid_json_at_apply(engine, control):
    plan = engine.plan(PROGRAM, case="json")
    [doc] = [a for a in plan["actions"] if a["address"] == "doc"]
    head, part, tail = doc["after"]["Description"]["parts"]
    assert (head, tail) == ('{"arn": ', ', "n": 1}')
    assert part["$t"] == "cel" and part["env"] == {"v": {"$t": "unknown", "from": {"address": "src",
                                                                                  "path": ["Arn"]}}}

    result = engine.run(PROGRAM, case="json")
    assert result["status"] == "finished", result
    assert {o["status"] for o in by_address(result).values()} == {"done"}
    [src] = control.control("objects", type="fake:Tagged")
    text = description(control, "doc")
    assert json.loads(text) == {"arn": src["properties"]["Arn"], "n": 1}, text
    assert engine.state()["doc"]["data"]["applied_inputs"]["Description"] == text
    # planned with the ARN known now: the same text, nothing to do
    assert engine.plan(PROGRAM, case="json")["actions"] == []


def test_en49_through_a_plan_file(engine, control, tmp_path):
    """The same through ``plan`` then ``apply --plan``: the plan file carries
    the expression (plan.schema.json ``plan_cel``) and its unknown."""
    job = {"program": str(engine.program_dir / PROGRAM), "stack": engine.stack,
           "store": f"sqlite:{engine.store_path}", "providers": engine.providers,
           "registries": {"fake": str(engine.registry)}, "config": {**CONFIG, "case": "json"},
           "secrets": SECRETS, "answers": {"secrets": list(SECRETS)}, "plan_dir": str(tmp_path / "plans")}
    code, out, err = adapter.engine_command("plan", job, str(tmp_path / "job.json"))
    assert code == 0, (out, err[-2000:])
    artifact = json.loads(open(out["plan_path"]).read())
    assert [u["value"] for u in artifact["unknowns"]] == [{"address": "src", "path": ["Arn"]}]
    schemas = [load_json(SPECS / f) for f in ("plan.schema.json", "ir.schema.json", "registry-entry.schema.json")]
    registry = Registry().with_resources([(s["$id"], Resource.from_contents(s)) for s in schemas])
    assert [e.message for e in Draft202012Validator(schemas[0], registry=registry).iter_errors(artifact)] == []
    from buldoz_core.schema import packaged_schema

    if "plan_cel" not in packaged_schema("plan.schema.json")["$defs"]:  # the engine reads plan files with it
        pytest.skip("buldoz-python's copy of plan.schema.json predates plan_cel: sync it, bump BULDOZ_PYTHON_REV")
    code, out, err = adapter.engine_command("apply", job, str(tmp_path / "job.json"), "--plan", out["plan_path"])
    assert out.get("status") == "finished", (code, out, err[-2000:])
    [src] = control.control("objects", type="fake:Tagged")
    assert json.loads(description(control, "doc")) == {"arn": src["properties"]["Arn"], "n": 1}
