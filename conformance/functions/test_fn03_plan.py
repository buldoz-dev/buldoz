"""FN-03 (built-ins; provider functions through their provider:
test_fn03_provider.py), FN-04 (the plan half: ``fn`` plan values; the apply
half: test_fn04_late.py), FN-05 (plan half, built-ins): function calls are evaluated by the planner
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


def test_fn04_a_call_over_a_value_known_only_at_apply_stays_an_fn_plan_value():
    # Opaque's Id is assigned by the cloud at create: unknown in this plan (20 § Unknowns)
    the_ir = doc(
        node("src", "Opaque", {"Payload": "p"}),
        node("dst", "Opaque", {"Payload": fn("buldoz::sha256@1", ref("src", "Id"))}),
        node("nested", "Opaque", {"Payload": fn("buldoz::base64encode@1", fn("buldoz::md5", ref("src", "Id")))}),
        node("interp", "Opaque", {"Payload": {"$t": "interp", "parts": [
            "id=", fn("buldoz::sha1@1", ref("src", "Id")), " net=", fn("buldoz::cidrsubnet@1", "10.0.0.0/16", 8, 3)]}}),
        node("known", "Opaque", {"Payload": fn("buldoz::sha256@1", "abc")}),
    )
    artifact, evaluations = plan(the_ir)  # check_schema: plan_fn, the embedded function entries
    unknown = {"$t": "unknown", "from": {"address": "src", "path": ["Id"]}}
    assert after(artifact, "dst")["Payload"] == {"$t": "fn", "fn": "buldoz::sha256@1", "args": [unknown],
                                                 "origin": AT}
    # bottom-up: the inner call is kept too, pinned
    assert after(artifact, "nested")["Payload"] == {"$t": "fn", "fn": "buldoz::base64encode@1", "origin": AT,
                                                    "args": [{"$t": "fn", "fn": "buldoz::md5@1", "args": [unknown],
                                                              "origin": AT}]}
    # the known part of an interp is text, the late-bound call stays a part
    assert after(artifact, "interp")["Payload"] == {"$t": "interp", "parts": [
        "id=", {"$t": "fn", "fn": "buldoz::sha1@1", "args": [unknown], "origin": AT}, " net=", "10.0.3.0/24"]}
    assert after(artifact, "known")["Payload"] == sha("abc")
    assert evaluations == 2  # cidrsubnet and sha256("abc"): nothing over the unknown runs at plan
    # listed in unknowns, certain: false — a new Id is certainly new, a function of it need not differ
    [entry] = artifact["unknowns"]
    assert entry["value"] == {"address": "src", "path": ["Id"]}
    flows = {(f["action"], tuple(f["path"])): f for f in entry["flows_into"]}
    assert len(flows) == 3 and all(f["certain"] is False and f["effect"] == "update" for f in flows.values())
    # the entries of the calls left for apply are embedded; a call evaluated at plan is not
    from buldoz_engine.functions import builtin_bundle

    embedded = sorted(k for k in artifact["registry"] if "::" in k)
    assert embedded == ["buldoz::base64encode@1", "buldoz::md5@1", "buldoz::sha1@1", "buldoz::sha256@1"]
    for ref_ in embedded:
        assert artifact["registry"][ref_]["entry_hash"] == builtin_bundle().index[ref_]
        assert artifact["registry"][ref_]["entry"]["function"] == ref_


def test_fn04_a_call_on_a_create_only_path_may_replace():
    """A ref to a new object's Id on a create-only path is a certain replace
    (08 § Unknowns); the same through a function is a possible one: the
    envelope is raised to replace, the apply judges the concrete value."""
    rows = [row("n", "Named", {"Name": "n", "Target": "t"})]

    def named(target):
        return doc(node("src", "Opaque", {"Payload": "p"}), node("n", "Named", {"Name": "n", "Target": target}))

    plain, _ = plan(named(ref("src", "Id")), rows)
    assert sorted(a["kind"] for a in plain["actions"] if a["address"] == "n") == ["replace.create", "replace.delete"]
    through, _ = plan(named(fn("buldoz::sha256@1", ref("src", "Id"))), rows)
    [action] = [a for a in through["actions"] if a["address"] == "n"]
    assert action["kind"] == "update" and action["envelope"] == "replace", action
    [flow] = [f for u in through["unknowns"] for f in u["flows_into"] if f["action"] == action["id"]]
    assert flow["effect"] == "replace" and flow["certain"] is False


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
