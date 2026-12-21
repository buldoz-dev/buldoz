"""The built-in functions bundle, the evaluator and the IR helpers of
``buldoz_engine.functions`` (20 § The built-in provider, § Evaluation)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
import yaml

from buldoz_core.ir import semantic_hash as core_semantic_hash
from buldoz_core.registry import Bundle
from buldoz_engine.builtin_functions import CATALOG
from buldoz_engine.config import ConfigError, load_project
from buldoz_engine.function_entries import function_entry, function_refs, type_refs
from buldoz_engine.functions import (
    FunctionFailed,
    Functions,
    builtin_bundle,
    calls,
    has_calls,
    semantic_hash,
)
from buldoz_engine.remote import _Evaluator, _Producer
from buldoz_engine.render import fmt_value

ROOT = Path(__file__).resolve().parents[3]
LAYER = ROOT / "docs" / "specs" / "m0" / "builtin-functions"
SHIPPED = ROOT / "packages" / "buldoz-engine" / "src" / "buldoz_engine" / "builtin_registry"


def test_the_shipped_bundle_is_the_build_of_the_spec_layer(tmp_path):
    """The engine ships docs/specs/m0/builtin-functions built (its root is
    what IRs pin): rebuild with `python -m buldoz_registry build --ns buldoz
    --version 2026.12.0 --out packages/buldoz-engine/src/buldoz_engine/builtin_registry
    curated:docs/specs/m0/builtin-functions` after editing the layer."""
    from buldoz_registry import build, load_layer

    out = tmp_path / "b"
    result = build([load_layer("curated", LAYER)], ns="buldoz", version="2026.12.0", out_dir=out)
    assert result.root == builtin_bundle().root
    built = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    shipped = sorted(p.relative_to(SHIPPED).as_posix() for p in SHIPPED.rglob("*") if p.is_file())
    assert built == shipped
    for name in built:
        if name != "manifest.json":  # its layer source is the path given to the build
            assert (out / name).read_bytes() == (SHIPPED / name).read_bytes(), name


def test_the_catalog_implements_the_bundle():
    bundle = builtin_bundle()
    assert function_refs(bundle.index) == sorted(CATALOG)
    assert type_refs(bundle.index) == []  # functions only
    for ref in CATALOG:
        assert function_entry(bundle, ref)["function"] == ref


def test_evaluation_is_memoized_errors_included():
    functions = Functions()
    assert functions.call("buldoz::sha256@1", ["a"]) == functions.call("buldoz::sha256@1", ["a"])
    assert functions.implementations == 1
    for _ in range(2):
        with pytest.raises(FunctionFailed, match="netnum"):
            functions.call("buldoz::cidrsubnet@1", ["10.0.0.0/16", 8, 300])
    assert functions.implementations == 2
    result = functions.call("buldoz::jsondecode@1", ['{"a": [1]}'])
    result["a"].append(2)  # a caller's copy: the memo keeps its own
    assert functions.call("buldoz::jsondecode@1", ['{"a": [1]}']) == {"a": [1]}


def test_arguments_and_results_are_checked():
    functions = Functions()
    with pytest.raises(FunctionFailed, match="takes 1 argument, 2 given"):
        functions.call("buldoz::sha256@1", ["a", "b"])
    with pytest.raises(FunctionFailed, match="argument 'newbits'"):
        functions.call("buldoz::cidrsubnet@1", ["10.0.0.0/16", "8", 1])
    with pytest.raises(FunctionFailed, match="outside"):
        functions.call("buldoz::jsonencode@1", [{"n": 2**60}])
    with pytest.raises(FunctionFailed, match="not a valid Unicode|lone surrogate"):
        functions.call("buldoz::sha256@1", ["\ud800"])
    assert functions.implementations == 0  # refused before the implementation runs


def test_a_version_this_engine_does_not_implement(tmp_path):
    from buldoz_registry import build, load_layer

    layer = tmp_path / "layer"
    layer.mkdir()
    entry = json.loads((LAYER / "sha256.json").read_text())
    (layer / "sha256.json").write_text(json.dumps({**entry, "function": "buldoz::sha256@2"}))
    build([load_layer("curated", layer)], ns="buldoz", version="9", out_dir=tmp_path / "b")
    functions = Functions({"buldoz": Bundle.open(tmp_path / "b")})
    with pytest.raises(FunctionFailed, match=r"does not implement buldoz::sha256@2 \(it implements "
                                             r"buldoz::sha256@1\)"):
        functions.call("buldoz::sha256@2", ["x"])


def test_calls_and_has_calls():
    inner = {"$t": "fn", "fn": "buldoz::md5@1", "args": ["x"]}
    outer = {"$t": "fn", "fn": "buldoz::sha256@1", "args": [inner]}
    value = {"a": [1, {"$t": "interp", "parts": ["p", outer]}], "l": {"$t": "lit", "v": outer}}
    assert [(p, c["fn"]) for p, c in calls(value, ("x",))] == [
        (("x", "a", 1, "parts", 1), "buldoz::sha256@1"), (("x", "a", 1, "parts", 1, "args", 0), "buldoz::md5@1")]
    assert has_calls(value) and not has_calls({"l": {"$t": "lit", "v": outer}, "n": [1, "s", None]})


def test_semantic_hash_without_calls_is_the_core_hash():
    ir = {"ir_version": "0.1", "stack": "s", "program": {"entry": "x"}, "resources": [
        {"address": "a", "properties": {"P": {"$t": "lit", "v": {"$t": "fn", "origin": 1}}}, "origin": {"line": 1}}]}
    assert semantic_hash(ir) == core_semantic_hash(ir)
    with_call = copy.deepcopy(ir)
    with_call["resources"][0]["properties"]["Q"] = {"$t": "fn", "fn": "buldoz::md5@1", "args": [],
                                                    "origin": {"file": "a.py", "line": 1}}
    stripped = copy.deepcopy(with_call)
    del stripped["resources"][0]["properties"]["Q"]["origin"]
    assert semantic_hash(with_call) == core_semantic_hash(stripped)
    assert "origin" in with_call["resources"][0]["properties"]["Q"]  # the input is left alone


@pytest.mark.parametrize("text", ["true", "yes", "No", "on", "y", "~", "null", "", "10", "010", "0x1F", "1e3", ".5",
                                  "1:20", "2001-12-14", "<<", "=", "a: b", "x #c", "#c", "-x", "key:", "...",
                                  "line\nbreak", "tab\tx", "\u0085", "\u2028", "é", "quote\"s", "it's", "a:b"])
def test_yamlencode_reads_back_under_yaml_1_1_too(text):
    """A string yamlencode writes is read back as that string by PyYAML's
    YAML 1.1 safe loader as well as by yamldecode (1.2 core schema)."""
    out = Functions().call("buldoz::yamlencode@1", [{"k": [text]}])
    assert yaml.safe_load(out) == {"k": [text]}
    assert Functions().call("buldoz::yamldecode@1", [out]) == {"k": [text]}


def test_providers_and_registries_reserve_the_buldoz_key(tmp_path):
    (tmp_path / "buldoz.toml").write_text('[project]\nstack = "demo"\n[providers]\nbuldoz = { command = ["p"] }\n')
    with pytest.raises(ConfigError, match="reserved"):
        load_project(tmp_path, environ={}).providers()
    (tmp_path / "buldoz.toml").write_text('[project]\nstack = "demo"\n[registries]\nbuldoz = "2026.12.0"\n')
    with pytest.raises(ConfigError, match="reserved"):
        load_project(tmp_path, environ={})


def test_rendered_and_read_from_another_stack():
    call = {"$t": "fn", "fn": "buldoz::sha256@1", "args": [{"$t": "unknown", "from": {"address": "a",
                                                                                     "path": ["Id"]}}]}
    assert fmt_value(call) == "buldoz::sha256@1((known after apply: a.Id))"
    evaluator = _Evaluator(_Producer(store=None, bundles={}, consumer=None), mode="synth")
    assert evaluator.value("other", {"$t": "fn", "fn": "buldoz::cidrhost@1", "args": ["10.0.0.0/8", 1]}) == "10.0.0.1"


# --------------------------------------------------------------------------- late binding (FN4)


@pytest.fixture
def executor(tmp_path):
    """An executor whose source ``src`` was created in this run (``Id`` known
    now, ``Secret`` a sensitive attribute): what late binding fills from."""
    from buldoz_engine.execute import Executor
    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(str(tmp_path / "state.db"), auto_init=True)
    ex = Executor(store=store, clients={}, backends={}, ir=None, registries={}, store_id="a" * 26, stack="demo",
                  settings={"_functions": Functions()})
    ex._results["src"] = {"props": {"Id": "i-123", "Secret": "hunter2"}, "sensitive": {"Secret"}}
    yield ex
    store.close()


UNKNOWN_ID = {"$t": "unknown", "from": {"address": "src", "path": ["Id"]}}
AT = {"file": "main.py", "line": 12, "column": 9}


def late(ref, *args):
    return {"$t": "fn", "fn": ref, "args": list(args), "origin": AT}


def test_late_bound_calls_are_evaluated_once_their_arguments_are_known(executor):
    import hashlib

    digest_ = hashlib.sha256(b"i-123").hexdigest()
    call = late("buldoz::sha256@1", UNKNOWN_ID)
    for for_send in (True, False):  # sent and stored alike: a function result is never sensitive
        assert executor._fill(call, "dst", for_send=for_send, path=("P",)) == digest_
    nested = late("buldoz::md5@1", call)
    interp = {"$t": "interp", "parts": ["id=", call]}
    cel = {"$t": "cel", "src": "h.substring(0, 4)", "env": {"h": call}}
    assert executor._fill(interp, "dst", for_send=True, path=("P",)) == f"id={digest_}"
    assert executor._fill(cel, "dst", for_send=True, path=("P",)) == digest_[:4]
    assert executor._fill(nested, "dst", for_send=True, path=("P",)) == hashlib.md5(digest_.encode()).hexdigest()
    assert executor.functions.implementations == 2  # sha256(i-123) once for every site, md5 once
    # a result holding "$t" keys is data, as the planner writes it
    tagged = late("buldoz::jsondecode@1", {"$t": "interp", "parts": ['{"$t": "', UNKNOWN_ID, '"}']})
    assert executor._fill(tagged, "dst", for_send=True, path=("P",)) == {"$t": "lit", "v": {"$t": "i-123"}}


def test_a_late_bound_call_that_fails_fails_its_action_once(executor):
    from buldoz_engine.backend import ProviderError

    call = late("buldoz::cidrsubnet@1", UNKNOWN_ID, 8, 1)
    for _ in range(2):
        with pytest.raises(ProviderError) as exc:
            executor._fill(call, "network/subnet:a", for_send=True, path=("CidrBlock",))
        assert exc.value.error_class == "Invalid" and exc.value.code == "function"
        for part in ("buldoz::cidrsubnet@1", "main.py:12", "network/subnet:a CidrBlock", "prefix"):
            assert part in exc.value.message, exc.value.message
    assert executor.functions.implementations == 1  # the refusal is memoized: never run again
    with pytest.raises(ProviderError, match="no registry bundle for namespace 'fake'"):  # no entry, no call
        executor._fill(late("fake::echo", UNKNOWN_ID), "dst", for_send=True, path=("P",))


def test_a_sensitive_argument_known_at_apply_is_refused(executor):
    from buldoz_engine.backend import ProviderError

    secret = {"$t": "unknown", "from": {"address": "src", "path": ["Secret"]}}
    with pytest.raises(ProviderError, match="argument 1 is sensitive") as exc:
        executor._fill(late("buldoz::sha256@1", secret), "dst", for_send=True, path=("P",))
    assert "hunter2" not in str(exc.value)
    assert executor.functions.implementations == 0


def test_a_plan_file_calling_a_builtin_version_this_engine_lacks_is_refused():
    from buldoz_core import digest
    from buldoz_engine.apply import _late_bound_functions
    from buldoz_engine.planfile import EmbeddedRegistry, PlanFileError

    entry = {**function_entry(builtin_bundle(), "buldoz::sha256@1"), "function": "buldoz::sha256@9"}
    artifact = {"inputs": {"registries": {"buldoz": builtin_bundle().root}},
                "registry": {"buldoz::sha256@9": {"entry_hash": digest(entry), "entry": entry}}}
    registries = EmbeddedRegistry.from_plan(artifact)
    assert registries["buldoz"].functions() == ["buldoz::sha256@9"] and "buldoz::sha256@9" not in registries["buldoz"]
    with pytest.raises(PlanFileError, match=r"buldoz::sha256@9 .* implements buldoz::sha256@1"):
        _late_bound_functions(registries)
