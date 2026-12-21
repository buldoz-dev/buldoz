"""FN-03 (provider half), FN-05 (plan half), FN-10 (evaluation), FN-11 (20,
build-order step FN3): a run evaluates provider functions through the run's
provider process — ``CallFunctions`` on a Buldoz provider, one batch per
wave of calls whose arguments are known; ``CallFunction`` per call on a
plain one (the same values) — after the hash check of the functions the run
uses. The fixture program (fixtures/engine/functions.py) writes the IR
``fn`` nodes itself: the frontend's stubs are FN5."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from backend.conftest import control, fake_cloud  # noqa: F401 - fixtures
from engine.conftest import PROGRAMS, Engine

from buldoz_core.registry import Bundle
from buldoz_engine.functions import Functions
from buldoz_engine.plan import PlanError


@pytest.fixture
def engine(tmp_path, fake_cloud, fake_with_functions) -> Engine:  # noqa: F811 - fixture
    """The engine with the fake's bundle holding its function entries."""
    program_dir = tmp_path / "prog"
    shutil.copytree(PROGRAMS, program_dir, ignore=shutil.ignore_patterns("__pycache__"))
    e = Engine(program_dir, tmp_path / "state.db", fake_cloud)
    e.registry = Path(fake_with_functions[1])
    return e


def counting(engine: Engine) -> Functions:
    """The run's function evaluator, handed by the caller so its counters can be read."""
    return Functions({"fake": Bundle.open(str(engine.registry))})


def after(result: dict, address: str) -> dict:
    [action] = [a for a in result["actions"] if a["address"] == address]
    return action["after"]


def test_fn03_provider_calls_give_concrete_plan_values(engine):
    functions = counting(engine)
    result = engine.run("functions.py", plan_only=True, settings={"_functions": functions})
    assert result["status"] == "planned", result
    assert after(result, "a")["Payload"] == "a-b" and after(result, "b")["Payload"] == "a-b"
    assert after(result, "nested")["Payload"] == "x/y"
    assert after(result, "over_ref")["Target"] == "anchor-1:t"
    assert after(result, "many")["Payload"] == "p0,p1,p2,p3,p4"
    # distinct calls: concat(-,a,b) once for two sites; echo x, p0..p4; concat(/,x,y); concat(:,…);
    # concat(,,p0..p4)
    assert functions.provider_calls == 10, functions.provider_calls
    # one batch per wave of each dependency level: [concat(-), echo ×6] then [concat(/), concat(,)];
    # over_ref waits for its anchor's level: [concat(:)]
    assert functions.batches == 3, functions.batches
    assert functions.implementations == 0  # no built-in: nothing runs in the engine


def test_fn03_the_plan_applies_the_values(engine):
    result = engine.run("functions.py")
    assert result["status"] == "finished", result
    data = engine.state(include_gone=False)["many"]["data"]
    assert data["applied_inputs"]["Payload"] == data["observed"]["Payload"] == "p0,p1,p2,p3,p4"
    # the calls are pure: the next plan evaluates the same values, nothing to change
    again = engine.plan("functions.py")
    assert again["status"] == "planned" and again["actions"] == [] and again["summary"]["counts"] == {}, again


def test_fn05_a_refused_call_is_plan_function(engine):
    with pytest.raises(PlanError) as exc:
        engine.run("functions.py", plan_only=True, case="refused")
    assert [d.code for d in exc.value.diagnostics] == ["plan.function"]
    for part in ("fake::parse_port", "functions.py:7", "port Payload", "text: 'http' is not a port number"):
        assert part in str(exc.value), str(exc.value)
    assert engine.state() == {}


def test_fn11_a_used_function_of_another_entry_is_refused(engine, control):  # noqa: F811 - fixture
    functions = counting(engine)
    bad = "sha256:" + "0" * 64
    control.control("functions", hashes={"fake::concat": bad})
    result = engine.run("functions.py", plan_only=True, settings={"_functions": functions})
    assert result["status"] == "refused", result
    want = Bundle.open(str(engine.registry)).index["fake::concat"]
    for part in ("fake::concat", bad, want, "20 § Hash check"):
        assert part in result["message"], result["message"]
    assert functions.provider_calls == 0  # before any call
    # a function the run does not use may differ
    assert engine.run("functions.py", plan_only=True, case="echo")["status"] == "planned"
