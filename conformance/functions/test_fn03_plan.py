"""FN-03 (built-ins; provider functions through their provider:
test_fn03_provider.py), FN-05 (plan half, built-ins): function calls are evaluated by the planner
(20 § Evaluation at plan time). Known arguments → the concrete value in the
plan — an ``fn`` over a literal, over a ref to an existing row, nested,
inside an ``interp`` and a ``cel`` env; each distinct call is evaluated once
(memoized by argument hash); built-ins run in the engine (the planner here
is given no provider at all). A failing call refuses the plan,
``plan.function``, naming the ref, the call site, the address and the path."""

from __future__ import annotations

import hashlib

import pytest
from planner.helpers import REGISTRIES, STORE_ID, check_schema, ir, node, ref, row

import adapter

BUILTIN_ROOT = adapter.builtin_functions_root()
AT = {"file": "main.py", "line": 12, "column": 9}


def fn(f, *args, origin=AT):
    return {"$t": "fn", "fn": f, "args": list(args), **({"origin": origin} if origin else {})}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def doc(*nodes, **extra):
    out = ir(*nodes, **extra)
    out["registries"]["buldoz"] = BUILTIN_ROOT
    return out


def plan(the_ir, rows=None, **kw):
    artifact, evaluations = adapter.plan_counting_functions(the_ir, rows=rows or [], registries=kw.pop(
        "registries", REGISTRIES), store_id=STORE_ID, **kw)
    return check_schema(artifact), evaluations


def after(artifact, address):
    [action] = [a for a in artifact["actions"] if a["address"] == address]
    return action["after"]


def refused(the_ir, rows=None, **kw):
    with pytest.raises(adapter.PlanRejected) as exc:
        plan(the_ir, rows, **kw)
    return exc.value


def test_fn03_known_arguments_give_concrete_plan_values():
    the_ir = doc(
        node("lit", "Opaque", {"Payload": fn("buldoz::sha256", "abc")}),  # unversioned: pinned at resolve
        node("nested", "Opaque", {"Payload": fn("buldoz::base64encode@1", fn("buldoz::sha256@1", "abc"))}),
        node("interp", "Opaque", {"Payload": {"$t": "interp", "parts": [
            "net=", fn("buldoz::cidrsubnet@1", "10.0.0.0/16", 8, 3), " list=", fn("buldoz::jsondecode@1", "[1,2]")]}}),
        node("cel", "Opaque", {"Payload": {"$t": "cel", "src": "h.substring(0, 8) + '-' + string(n)",
                                           "env": {"h": fn("buldoz::sha256@1", "abc"),
                                                   "n": fn("buldoz::jsondecode@1", "7")}}}),
        node("map", "Named", {"Name": "m", "Target": "t", "Policy": fn("buldoz::yamldecode@1", "a: [1, x]\nb: ~")}),
    )
    artifact, _ = plan(the_ir)
    import base64

    assert after(artifact, "lit")["Payload"] == sha("abc")
    assert after(artifact, "nested")["Payload"] == base64.b64encode(sha("abc").encode()).decode()
    assert after(artifact, "interp")["Payload"] == "net=10.0.3.0/24 list=[1, 2]"
    assert after(artifact, "cel")["Payload"] == sha("abc")[:8] + "-7"
    assert after(artifact, "map")["Policy"] == {"a": [1, "x"], "b": None}
    assert artifact["unknowns"] == []
    assert artifact["inputs"]["registries"]["buldoz"] == BUILTIN_ROOT


def test_fn03_over_a_ref_to_an_existing_row():
    the_ir = doc(node("src", "Single", {"Name": "src", "Value": "v1"}),
                 node("dst", "Opaque", {"Payload": fn("buldoz::sha256@1", ref("src", "Value"))}))
    rows = [row("src", "Single", {"Name": "src", "Value": "v1"})]
    artifact, _ = plan(the_ir, rows)
    assert after(artifact, "dst")["Payload"] == sha("v1")
    # the source changes in the same plan: its desired value is known, the call is evaluated over it
    the_ir["resources"][1]["properties"]["Value"] = "v2"
    assert after(plan(the_ir, rows)[0], "dst")["Payload"] == sha("v2")


def test_fn03_the_same_call_is_evaluated_once():
    call = fn("buldoz::sha256@1", "abc")
    the_ir = doc(
        node("a", "Opaque", {"Payload": call}),
        node("b", "Opaque", {"Payload": fn("buldoz::sha256@1", "abc", origin={"file": "other.py", "line": 3})}),
        node("c", "Opaque", {"Payload": {"$t": "interp", "parts": [call, "-", call]}}),
        node("d", "Opaque", {"Payload": fn("buldoz::md5@1", call)}),
    )
    artifact, evaluations = plan(the_ir)
    assert evaluations == 2  # sha256("abc") once (four sites, two origins), md5 over it once
    assert after(artifact, "c")["Payload"] == f"{sha('abc')}-{sha('abc')}"


def test_fn03_an_ir_without_calls_evaluates_nothing():
    _, evaluations = plan(doc(node("a", "Opaque", {"Payload": "x"})))
    assert evaluations == 0


def test_fn03_replace_on_and_exports():
    the_ir = doc(node("a", "Opaque", {"Payload": "x"},
                      lifecycle={"replace_on": [fn("buldoz::sha256@1", "k")]}),
                 outputs={"digest": fn("buldoz::sha256@1", ref("a", "Payload"))})
    artifact, _ = plan(the_ir)
    [node_a] = [n for a, n in artifact["nodes"].items() if a == "a"]
    assert node_a["replace_on"] == [sha("k")]
    [export] = artifact["exports"]
    assert export["after"]["fn"] == "buldoz::sha256@1"  # a definition, evaluated where it is read (16)


# --------------------------------------------------------------------------- errors (FN-05, plan half)


def test_fn05_a_failing_call_is_plan_function():
    the_ir = doc(node("network/subnet:a", "Opaque", {"Payload": fn("buldoz::cidrsubnet@1", "10.0.0.0/16", 8,
                                                                    300)}))
    exc = refused(the_ir)
    assert exc.codes == ["plan.function"]
    message = str(exc)
    for part in ("buldoz::cidrsubnet@1", "main.py:12", "network/subnet:a", "Payload",
                 "netnum: 300 does not fit in 8 new bits"):
        assert part in message, message
    assert exc.artifact is None


def test_fn05_a_call_over_a_value_known_only_at_apply_is_refused_until_fn4():
    # Opaque's Id is assigned by the cloud at create: unknown in this plan
    the_ir = doc(node("src", "Opaque", {"Payload": "p"}),
                 node("dst", "Opaque", {"Payload": fn("buldoz::sha256@1", ref("src", "Id"))}))
    exc = refused(the_ir)
    assert exc.codes == ["plan.function"] and "FN4" in str(exc) and "dst" in str(exc)


def test_fn05_a_provider_function_without_its_provider_is_plan_function(fake_with_functions):
    # provider functions are evaluated by their provider (test_fn03_provider.py): a planner given none
    root, path = fake_with_functions
    the_ir = ir(node("a", "Opaque", {"Payload": fn("fake::concat", "-", "a", "b")}))
    the_ir["registries"] = {"fake": root, "buldoz": BUILTIN_ROOT}
    exc = refused(the_ir, registries={"fake": path})
    assert exc.codes == ["plan.function"] and "fake::concat" in str(exc)
    assert "no provider of namespace 'fake'" in str(exc)


def test_fn05_a_registry_refusal_is_plan_registry():
    exc = refused(doc(node("a", "Opaque", {"Payload": fn("buldoz::sha256@1", 1)})))
    assert exc.codes == ["plan.registry"] and "ir.fn_arg_type" in str(exc)
