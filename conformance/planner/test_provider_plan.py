"""The planner with a plain provider's own plans (tf-aws step 5; 08 § Plain
providers): a stub oracle stands for ``provider_plan.ProviderPlans`` — what
the planner does with ``requires_replace``, paths the provider leaves as they
are, planned values, refusals and requests it defers."""

from __future__ import annotations

import copy

import pytest

import adapter
from buldoz_engine.backend import ProviderError
from buldoz_engine.provider_plan import Answer, Deferred
from planner.helpers import REGISTRIES, STORE_ID, check_schema, ir, node, ref, simulate_apply


class Oracle:
    """``answer(request) -> Answer | Exception``, for every type (all plain)."""

    def __init__(self, answer):
        self.answer = answer
        self.requests: list[list[str]] = []

    def serves(self, node):
        return True

    def plan_many(self, requests, *, plain, rows):
        self.requests.append(sorted(r.address for r in requests))
        return {r.address: self.answer(r) for r in requests}


def echo(req, **planned):
    """The provider plans the desired values over the prior state (no
    opinion of its own), ``planned`` overriding."""
    prior = copy.deepcopy(req.observed) if req.observed is not None else None
    after = {**(prior or {}), **{k: v for k, v in req.desired.items()}, **planned}
    return Answer(requires_replace=[], planned=after, prior=prior)


def plan(the_ir, rows=(), oracle=None, **kw):
    return check_schema(adapter.plan(the_ir, rows=list(rows), registries=REGISTRIES, store_id=STORE_ID,
                                     provider_plans=oracle, **kw))


def baseline(the_ir):
    return simulate_apply(plan(the_ir), [], the_ir)


def observed_from(rows, address, **changes):
    row = next(r for r in rows if r["address"] == address)
    props = copy.deepcopy(row["data"]["observed"])
    props.update(changes)
    return {address: {"properties": props, "at": "2026-12-05T10:00:00Z", "via": "bulk"}}


def actions(p, address):
    return [a for a in p["actions"] if a["address"] == address]


SIZED = ir(node("t", "Tagged", {"Name": "t1", "Size": 1}))


def test_requires_replace_is_a_replace():
    rows = baseline(SIZED)
    oracle = Oracle(lambda req: Answer(requires_replace=[["Size"]], planned=dict(req.desired), prior=req.observed))
    p = plan(ir(node("t", "Tagged", {"Name": "t1", "Size": 2})), rows, oracle)
    assert {a["kind"] for a in actions(p, "t")} == {"replace.create", "replace.delete"}
    assert "the provider requires a new object for Size" in actions(p, "t")[0]["reason"]
    assert oracle.requests == [["t"]]


def test_no_call_when_the_engine_sees_no_change():
    rows = baseline(SIZED)
    oracle = Oracle(lambda req: pytest.fail("asked the provider about an unchanged object"))
    assert plan(SIZED, rows, oracle)["actions"] == []
    assert oracle.requests == []


def test_a_change_the_provider_takes_as_none_is_recorded():
    """The program spells a value the provider normalizes (StateFunc): the
    provider plans the prior value — written as applied, nothing sent."""
    the_ir = ir(node("s", "Single", {"Name": "s1", "Value": "v1"}))
    rows = baseline(the_ir)
    oracle = Oracle(lambda req: echo(req, Value=req.observed["Value"]))
    p = plan(ir(node("s", "Single", {"Name": "s1", "Value": "V1"})), rows, oracle)
    [action] = p["actions"]
    assert action["kind"] == "record" and action["reason"] == "the provider plans no change"
    assert action["after"]["Value"] == "V1"  # applied_inputs := D


def test_drift_the_provider_takes_as_none_plans_nothing():
    """The object reads back in the provider's spelling: no revert, no strict
    drift finding."""
    the_ir = ir(node("s", "Single", {"Name": "s1", "Value": "Mixed"}))
    rows = baseline(the_ir)
    oracle = Oracle(lambda req: echo(req, Value=req.observed["Value"]))
    p = plan(the_ir, rows, oracle, observations=observed_from(rows, "s", Value="mixed"), strict=True)
    assert p["actions"] == [] and p["summary"]["strict_findings"] == []
    # without the provider's plan: a revert, every plan
    assert [a["kind"] for a in plan(the_ir, rows, observations=observed_from(rows, "s", Value="mixed"))["actions"]] \
        == ["revert"]


def test_only_the_paths_the_provider_changes_stay():
    """A DiffSuppressFunc-like provider: of two changed paths, the one it
    plans as it is drops out of the update."""
    the_ir = ir(node("t", "Tagged", {"Name": "t1", "Size": 1, "Mode": "fast"}))
    rows = baseline(the_ir)
    oracle = Oracle(lambda req: echo(req, Mode=req.observed["Mode"]))
    p = plan(ir(node("t", "Tagged", {"Name": "t1", "Size": 2, "Mode": "safe"})), rows, oracle)
    [action] = p["actions"]
    assert action["kind"] == "update" and [d["path"] for d in action["diff"]] == [["Size"]]


def test_requires_replace_on_a_value_that_may_not_change_is_a_possible_replace():
    """The desired value is unknown and may keep its value (an updated
    object's provider-computed attribute): the envelope allows a replace,
    the apply decides with the value known (08 § Envelope rule)."""
    def build(size):
        return ir(node("t", "Tagged", {"Name": "t1", "Size": size}),
                  node("s", "Single", {"Name": "s1", "Value": ref("t", "Endpoint")}))

    rows = baseline(build(1))
    oracle = Oracle(lambda req: Answer(requires_replace=[["Value"]] if req.address == "s" else [],
                                       planned=dict(req.desired), prior=req.observed))
    p = plan(build(2), rows, oracle)
    [s] = actions(p, "s")
    assert s["kind"] == "update" and s["envelope"] == "replace"
    assert oracle.requests == [["t"], ["s"]]  # a dependency level at a time


def test_planned_values_are_what_dependents_see():
    """A create's planned values: a default the provider fills is known to a
    dependent; an attribute it plans unknown stays unknown."""
    the_ir = ir(node("t", "Tagged", {"Name": "t1"}),
                node("s", "Single", {"Name": "s1", "Value": ref("t", "Mode")}),
                node("e", "Single", {"Name": "e1", "Value": ref("t", "Endpoint")}))
    oracle = Oracle(lambda req: echo(req, Mode="safe", Endpoint={"$t": "unknown"})
                    if req.address == "t" else echo(req))
    p = plan(the_ir, (), oracle)
    assert actions(p, "s")[0]["after"]["Value"] == "safe"
    assert actions(p, "e")[0]["after"]["Value"]["$t"] == "unknown"
    assert oracle.requests == [["t"], ["e", "s"]]


def test_a_refused_provider_plan_refuses_the_plan():
    rows = baseline(SIZED)
    oracle = Oracle(lambda req: ProviderError("Invalid", "Size: expected at most 100", code="ValidationError"))
    with pytest.raises(adapter.PlanRejected) as exc:
        plan(ir(node("t", "Tagged", {"Name": "t1", "Size": 2})), rows, oracle)
    assert exc.value.codes == ["plan.provider"] and "Size: expected at most 100" in str(exc.value)


def test_a_deferred_request_is_planned_by_the_engine_with_a_warning():
    rows = baseline(SIZED)
    oracle = Oracle(lambda req: Deferred("a secret this plan does not resolve (--no-secrets)"))
    p = plan(ir(node("t", "Tagged", {"Name": "t1", "Size": 2})), rows, oracle)
    assert [a["kind"] for a in p["actions"]] == ["update"]
    [warning] = [w["message"] for w in p["summary"]["warnings"] if "provider's own plan" in w["message"]]
    assert warning.endswith("(08 § Envelope rule)") and ": t;" in warning
