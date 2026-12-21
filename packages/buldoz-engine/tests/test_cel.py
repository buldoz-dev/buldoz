"""The engine's CEL (cel-expr-python): derive expressions of the registry
examples, semantics the planner relies on, and agreement with the fake
daemon's cel_lite subset."""

from __future__ import annotations

import glob
import json
from pathlib import Path

import pytest

from buldoz_engine.cel import CelError, check, evaluate

SPECS = Path(__file__).resolve().parents[3] / "docs" / "specs" / "m0"
CTX = {"partition": "aws", "account": "123456789012", "region": "eu-west-3"}


def _derives():
    files = glob.glob(str(SPECS / "examples" / "registry-entry.*.json"))
    index = json.loads((SPECS / "fake-registry" / "index.json").read_text())
    files += [str(SPECS / "fake-registry" / "types" / (h.split(":", 1)[1] + ".json"))
              for t, h in index.items() if not t.partition(":")[2].startswith(":")]  # types, not functions (20)
    for f in files:
        entry = json.loads(Path(f).read_text())
        for attr, expr in entry.get("derive", {}).items():
            yield pytest.param(entry, attr, expr["cel"], id=f"{entry['type']}.{attr}")


@pytest.mark.parametrize(("entry", "attr", "source"), list(_derives()))
def test_every_registry_derive_compiles_and_evaluates(entry, attr, source):
    props = {name: "x" for name in entry["schema"]["properties"]}
    assert isinstance(evaluate(source, {"props": props, **CTX}), str)


def test_semantics_used_by_the_planner():
    assert evaluate("has(props.F) && props.F", {"props": {"F": True}}) is True
    assert evaluate("has(props.F) && props.F", {"props": {}}) is False
    assert evaluate("[1, 2].map(x, x * 2)", {}) == [2, 4]
    assert evaluate("{'a': size('abc')}", {}) == {"a": 3}
    assert evaluate("'abc'.startsWith('a') ? 'y' : 'n'", {}) == "y"


@pytest.mark.parametrize("source", ["1 + 2.5", "props.Missing", "'a' + 1"])
def test_errors_raise(source):
    with pytest.raises(CelError):
        evaluate(source, {"props": {}})


def test_check_compiles_without_values():
    check("x + y", ["x", "y"])
    with pytest.raises(CelError):
        check("x +", ["x"])


def test_fake_cel_lite_agrees():
    """Every derive the fake daemon evaluates with its subset gives the same
    value here (the planner and the fake must derive identical ARNs)."""
    from buldoz_fake.cel_lite import evaluate as lite

    index = json.loads((SPECS / "fake-registry" / "index.json").read_text())
    for t, h in index.items():
        if t.partition(":")[2].startswith(":"):  # a function ref (20)
            continue
        entry = json.loads((SPECS / "fake-registry" / "types" / (h.split(":", 1)[1] + ".json")).read_text())
        for expr in entry.get("derive", {}).values():
            env = {"props": {"Name": "thing"}, **CTX}
            assert evaluate(expr["cel"], env) == lite(expr["cel"], env)
