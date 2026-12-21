"""FN-06 (engine half): a function result the program inspects at synth is a
``lookup`` of kind ``fn:<pinned ref>`` (20 § Synth-time results), through the
real synth subprocess: resolve mode evaluates a miss once and writes an entry
with no backend; strict mode answers from the lock, and on a miss fails
``LockMiss`` with the call's origin without evaluating anything. The
front-ends' halves (what triggers a lookup) are the ``fn-*`` A8 cases."""

from __future__ import annotations

import json
import shutil

import pytest

import adapter
from buldoz_engine.lock import lock_key
from conftest import FIXTURES

SPLIT = ["fn:fake::split", None, {"args": [",", "a,b"]}]
SUBNET = ["fn:buldoz::cidrsubnet@1", None, {"args": ["10.0.0.0/16", 8, 3]}]
ANSWERS = {"function": [{"fn": "fake::split", "args": [",", "a,b"], "value": ["a", "b"]}]}


@pytest.fixture
def program(tmp_path):
    dest = tmp_path / "prog"
    shutil.copytree(FIXTURES / "synth", dest, ignore=shutil.ignore_patterns("__pycache__"))
    return dest


def run(program, *calls, mode="resolve", answers=ANSWERS):
    hello = {"stack": "demo", "project": "demo", "backends": {}, "config": {"calls": [list(c) for c in calls]}}
    return adapter.synth(str(program / "fn_call.py"), hello=hello, answers=answers,
                         lock_path=str(program / "buldoz.lock"), mode=mode)


def values(result):
    return result["ir"]["resources"][0]["properties"]["Values"]


def test_fn06_resolve_evaluates_once_and_locks_without_backend(program):
    first = run(program, SPLIT, SUBNET)
    assert values(first) == [["a", "b"], "10.0.3.0/24"]  # the provider answer; the built-in evaluated in-engine
    assert first["resolver_calls"] == [("function", {"fn": "fake::split", "args": [",", "a,b"]}),
                                       ("function", {"fn": "buldoz::cidrsubnet@1", "args": ["10.0.0.0/16", 8, 3]})]
    entries = json.loads((program / "buldoz.lock").read_text())["entries"]
    assert sorted(e["kind"] for e in entries.values()) == ["fn:buldoz::cidrsubnet@1", "fn:fake::split"]
    assert all("backend" not in e and set(e["args"]) == {"args"} for e in entries.values())
    # the key: sha256(JCS([kind, null, args, null])) (06 § lookup), the same in every front-end
    for key, entry in entries.items():
        assert key == lock_key(entry["kind"], None, entry["args"], None)
    assert set(first["consumed"]) == set(entries)

    again = run(program, SPLIT, SUBNET, mode="strict")
    assert again["resolver_calls"] == [] and values(again) == values(first)
    assert again["lock_hash"] == first["lock_hash"]


def test_fn06_strict_miss_is_lock_miss_with_origin_and_evaluates_nothing(program):
    with pytest.raises(adapter.SynthFailed) as excinfo:
        run(program, SUBNET, mode="strict")
    assert excinfo.value.code == "LockMiss"
    assert excinfo.value.data["origin"] == {"file": "fn_call.py", "line": 7}
    assert excinfo.value.resolver_calls == []
    assert not (program / "buldoz.lock").exists()


def test_fn06_a_failing_call_is_lookup_failed_and_writes_nothing(program):
    answers = {"function": [{"fn": "fake::split", "args": [",", "a,b"], "error": "no"}]}
    with pytest.raises(adapter.SynthFailed) as excinfo:
        run(program, SPLIT, answers=answers)
    assert excinfo.value.code == "LookupFailed" and "fake::split" in str(excinfo.value)
    with pytest.raises(adapter.SynthFailed) as excinfo:  # a deterministic built-in error, the same way
        run(program, ["fn:buldoz::cidrsubnet@1", None, {"args": ["10.0.0.0/16", 8, 300]}])
    assert excinfo.value.code == "LookupFailed"
    assert not (program / "buldoz.lock").exists()


def test_fn06_a_tagged_result_cannot_be_locked(program):
    answers = {"function": [{"fn": "fake::echo", "args": [1], "value": {"$t": "secret", "ref": "ssm:/x"}}]}
    with pytest.raises(adapter.SynthFailed) as excinfo:
        run(program, ["fn:fake::echo", None, {"args": [1]}], answers=answers)
    assert excinfo.value.code == "LookupFailed" and "$t" in str(excinfo.value)


@pytest.mark.parametrize("call", [
    ["fn:fake::split", {"kind": "fake"}, {"args": [",", "a"]}],  # a backend
    ["fn:fake::split", None, [",", "a"]],  # args not {"args": [...]}
    ["fn:fake::split", None, {"args": [",", "a"], "x": 1}],
    ["fn:fake:Split", None, {"args": []}],  # not a function ref
    ["fn:buldoz::sha256", None, {"args": ["a"]}],  # a built-in ref unpinned
    ["fn:fake::split@1", None, {"args": [",", "a"]}],  # a provider ref versioned
], ids=["backend", "args-list", "args-extra", "type-ref", "builtin-unpinned", "provider-versioned"])
def test_fn06_malformed_calls_are_invalid_args(program, call):
    with pytest.raises(adapter.SynthFailed) as excinfo:
        run(program, call)
    assert excinfo.value.code == "InvalidArgs"
    assert excinfo.value.resolver_calls == []
