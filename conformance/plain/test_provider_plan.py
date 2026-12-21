"""WP-13 (07 § Plain-provider mode; tf-aws step 5): a plain provider's own
plan at plan time. A tfplugin schema says nothing of SDKv2 ``ForceNew`` or
``StateFunc``; ``PlanResourceChange`` does — the fake learns both
(``force_new:<Attr>``, ``state_func:<Attr>``) and the planner asks it for
every create and every update its three-way diff shows."""

from __future__ import annotations

import shutil

import pytest
from engine.conftest import INSTANCE as ENGINE_INSTANCE
from engine.conftest import PROGRAMS, Engine

from buldoz_engine.backend import ProviderError

from .conftest import BACKEND, INSTANCE, MARKERS, plain_providers
from .test_plain import assert_done
from .test_tf_provider import calls_since, last_seq, quirks, start

QUIRKS = {"fake_tagged": ["force_new:Size"], "fake_single": ["state_func:Value"]}


@pytest.fixture
def tf_engine(tmp_path, plain_cloud) -> Engine:
    program_dir = tmp_path / "prog"
    shutil.copytree(PROGRAMS, program_dir, ignore=shutil.ignore_patterns("__pycache__"))
    engine = Engine(program_dir, tmp_path / "state.db", plain_cloud)
    engine.providers = plain_providers(plain_cloud)
    engine.providers["fake"]["env"] = {**engine.providers["fake"]["env"], **quirks(**QUIRKS)}
    return engine


def plans(control, since: int) -> int:
    """PlanResourceChange calls the provider answered since ``since`` (the
    daemon sees none: a plan is the provider's own)."""
    return len([c for c in control.control("calls", since=since) if c["op"] in ("create", "update", "delete")])


def by_address(plan: dict) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for action in plan["actions"]:
        out.setdefault(action["address"], []).append(action)
    return out


# --------------------------------------------------------------------------- the provider surface


def test_wp13_plan_resource_answers_requires_replace_and_the_provider_spelling(plain_cloud, control):
    """``BackendClient.plan_resource``: the apply's request, planned only —
    nothing reaches the cloud."""
    client = start(plain_cloud, env=quirks(**QUIRKS))
    try:
        create = client.plan_resource(BACKEND, INSTANCE, type_name="fake:Single",
                                      desired={"Name": "s-1", "Value": "MiXed"}, ownership_tags=MARKERS)
        assert create["planned"]["Value"] == "mixed" and create["requires_replace"] == []
        done = client.apply(BACKEND, INSTANCE, op="create", type_name="fake:Tagged",
                            desired={"Name": "t-1", "Size": 1}, ownership_tags=MARKERS)
        since = last_seq(control)
        prior = {"applied": {"Name": "t-1", "Size": 1}, "observed": done.properties}
        same = client.plan_resource(BACKEND, INSTANCE, type_name="fake:Tagged", desired={"Name": "t-1", "Size": 1},
                                    identifier=done.identifier, prior=prior, ownership_tags=MARKERS)
        assert same["requires_replace"] == [] and same["planned"]["Endpoint"] == done.properties["Endpoint"]
        bigger = client.plan_resource(BACKEND, INSTANCE, type_name="fake:Tagged",
                                      desired={"Name": "t-1", "Size": 2}, identifier=done.identifier,
                                      prior=prior, ownership_tags=MARKERS)
        assert bigger["requires_replace"] == [["Size"]]
        assert calls_since(control, since) == []  # a plan reaches no cloud
        # the apply of such a change is refused before anything is sent
        with pytest.raises(ProviderError, match="requires replacing") as err:
            client.apply(BACKEND, INSTANCE, op="update", type_name="fake:Tagged", desired={"Name": "t-1", "Size": 2},
                         identifier=done.identifier, prior=prior, ownership_tags=MARKERS)
        assert err.value.code == "RequiresReplace"
        assert calls_since(control, since, op="update") == []
    finally:
        client.close()


def test_wp13_plan_resource_needs_a_plain_provider(client, monkeypatch):
    """Only the fallback layer plans with the provider (an extension provider's
    registry is the plan)."""
    monkeypatch.setattr(client, "_plain", None)  # as a Buldoz provider's client
    with pytest.raises(ProviderError) as err:
        client.plan_resource(BACKEND, INSTANCE, type_name="fake:Single", desired={"Name": "s-1"})
    assert err.value.code == "NoFallback"


# --------------------------------------------------------------------------- the engine


def test_wp13_force_new_attribute_plans_a_replace(tf_engine, control):
    """An attribute the provider forces a new object for, which the registry
    does not mark create-only: the plan shows a replace (not an update the
    apply would refuse), and the dependent's input is unknown."""
    assert_done(tf_engine.run("provider_plan.py"))
    plan = tf_engine.plan("provider_plan.py", size="2")
    actions = by_address(plan)
    assert {a["kind"] for a in actions["sized"]} == {"replace.create", "replace.delete"}
    [create] = [a for a in actions["sized"] if a["kind"] == "replace.create"]
    assert "the provider requires a new object for Size" in create["reason"]
    assert "spelled" not in actions  # StateFunc: no change
    assert [a["kind"] for a in actions["dep"]] == ["update"]  # the new object's endpoint
    result = tf_engine.run("provider_plan.py", size="2")
    assert_done(result)
    assert tf_engine.plan("provider_plan.py", size="2")["actions"] == []


def test_wp13_state_func_attribute_converges_without_a_perpetual_diff(tf_engine, control):
    """A value the provider stores in its own spelling: applied once, then no
    action (no perpetual revert), no normalizer suspect; a change the
    provider takes as no change is written as applied (``record``), sending
    nothing."""
    result = tf_engine.run("provider_plan.py")
    assert_done(result)
    assert result["suspects"] == []
    [obj] = [o for o in control.control("objects", type="fake:Single") if o["properties"]["Name"] == "spelled-1"]
    assert obj["properties"]["Value"] == "hello"  # the provider's spelling
    since = last_seq(control)
    assert tf_engine.plan("provider_plan.py")["actions"] == []
    plan = tf_engine.plan("provider_plan.py", value="HELLO")
    [action] = by_address(plan)["spelled"]
    assert action["kind"] == "record" and action["reason"] == "the provider plans no change"
    assert_done(tf_engine.run("provider_plan.py", value="HELLO"))
    assert plans(control, since) == 0  # nothing sent
    assert tf_engine.plan("provider_plan.py", value="HELLO")["actions"] == []
    # a real change still goes out, in the provider's spelling
    assert [a["kind"] for a in by_address(tf_engine.plan("provider_plan.py", value="Bye"))["spelled"]] == ["update"]
    assert_done(tf_engine.run("provider_plan.py", value="Bye"))
    [obj] = [o for o in control.control("objects", type="fake:Single") if o["properties"]["Name"] == "spelled-1"]
    assert obj["properties"]["Value"] == "bye"


def test_wp13_no_provider_call_when_the_engine_sees_no_change(tf_engine, control, monkeypatch):
    """Speed: an engine noop asks the provider nothing; a create or update
    does, a dependency level at a time."""
    from buldoz_engine import provider_plan

    seen: list[list[str]] = []
    real = provider_plan.ProviderPlans.plan_many

    def spy(self, requests, **kwargs):
        seen.append(sorted(r.address for r in requests))
        return real(self, requests, **kwargs)

    monkeypatch.setattr(provider_plan.ProviderPlans, "plan_many", spy)
    tf_engine.plan("provider_plan.py")
    assert seen == [["sized", "spelled"], ["dep"]]  # creates: level by level
    assert_done(tf_engine.run("provider_plan.py"))
    seen.clear()
    tf_engine.plan("provider_plan.py", value="hello")  # the provider's spelling: the engine sees no change
    assert seen == []


def test_wp13_an_update_the_provider_replaces_at_apply_is_exceeded(tf_engine, control, monkeypatch):
    """A plan made without the provider's plan (deferred, or the provider
    changed since): the apply's own provider plan requires a new object —
    nothing is sent, the action is ``exceeded`` (08 § Envelope rule), its
    journal entry closed; the next plan carries out the replace."""
    from buldoz_engine import run as run_mod

    assert_done(tf_engine.run("provider_plan.py"))
    monkeypatch.setattr(run_mod, "ProviderPlans", lambda *a, **k: None)  # the registry alone
    since = last_seq(control)
    result = tf_engine.run("provider_plan.py", size="2")
    [outcome] = [o for o in result["outcomes"].values() if o["address"] == "sized"]
    assert outcome["status"] == "exceeded" and "requires replacing" in outcome["error"]["message"]
    assert calls_since(control, since, op="update", type_name="fake:Tagged") == []
    entries = [e for e in tf_engine.journal(result["run_id"]) if e["address"] == "sized"]
    assert entries and {e["status"] for e in entries} == {"abandoned"}, entries  # closed: recover has nothing
    monkeypatch.undo()
    assert {a["kind"] for a in by_address(tf_engine.plan("provider_plan.py", size="2"))["sized"]} == \
        {"replace.create", "replace.delete"}


def test_wp13_an_order_only_set_difference_is_no_change():
    """A cty set decodes in wire order: the provider's planned set and its
    prior state compare as sets (the registry's arrays without a ``set@1``
    binding, tf-aws step 4)."""
    from buldoz_engine.plain import sets_sorted
    from buldoz_engine.provider_plan import Answer, filter_diff
    from buldoz_provider import cty

    t = cty.object_type({"names": cty.SetType(cty.STRING),
                         "grants": cty.SetType(cty.object_type({"name": cty.STRING})),
                         "order": cty.ListType(cty.STRING)})
    prior = sets_sorted({"names": ["b", "a"], "grants": [{"name": "y"}, {"name": "x"}], "order": ["b", "a"]}, t)
    planned = sets_sorted({"names": ["a", "b"], "grants": [{"name": "x"}, {"name": "y"}], "order": ["a", "b"]}, t)
    answer = Answer(requires_replace=[], planned=planned, prior=prior)
    entries = [{"path": [p], "class": "config", "before": None, "after": None} for p in ("names", "grants", "order")]
    kept, dropped = filter_diff(entries, answer, {})
    assert [e["path"] for e in dropped] == [["names"], ["grants"]] and [e["path"] for e in kept] == [["order"]]


# --------------------------------------------------------------------------- #40: adopt


def test_wp13_adopt_is_planned_by_the_provider_from_the_object_read(tf_engine, control, monkeypatch):
    """An adopt's update is planned by the provider too, from the object the
    adopt read (the imported prior): what it plans as it is (its own
    spelling) is no difference, and its planned values are what dependents
    see — an attribute it keeps is known at plan, one it replans unknown."""
    from buldoz_engine import provider_plan

    seen: list[list[str]] = []
    real = provider_plan.ProviderPlans.plan_many

    def spy(self, requests, **kwargs):
        seen.append(sorted(r.address for r in requests))
        return real(self, requests, **kwargs)

    monkeypatch.setattr(provider_plan.ProviderPlans, "plan_many", spy)
    control.control("create", instance=ENGINE_INSTANCE, type="fake:Single", properties={"Name": "legacy-s", "Value": "hello"})
    plan = tf_engine.plan("adopt.py", case="single")  # the program spells it HELLO: StateFunc, the same value
    [action] = by_address(plan)["legacy_s"]
    assert action["kind"] == "adopt" and action["diff"] == []
    assert ["anchor", "legacy_s"] in seen
    assert tf_engine.run("adopt.py", plan_only=True, strict=True, case="single")["status"] != "strict"
    [action] = by_address(tf_engine.plan("adopt.py", case="single", value="bye"))["legacy_s"]
    assert action["diff"] == [{"path": ["Value"], "class": "config", "before": "hello", "after": "bye"}]

    seen.clear()
    obj = control.control("create", instance=ENGINE_INSTANCE, type="fake:Tagged", properties={"Name": "legacy-t", "Size": 2})
    plan = tf_engine.plan("adopt.py", case="tagged", legacy_id=obj["identifier"]["Id"])
    assert "legacy_t" in seen[0] and ["consumer", "follower"] in seen  # the adopt first, its dependents after
    actions = by_address(plan)
    assert actions["legacy_t"][0]["diff"] == []
    assert actions["consumer"][0]["after"]["Target"] == obj["properties"]["Arn"]  # planned as it is
    [label] = actions["follower"][0]["after"]["Labels"]  # recomputed on every write: planned unknown
    assert label["$t"] == "unknown" and label["from"] == {"address": "legacy_t", "path": ["Endpoint"]}
    assert_done(tf_engine.run("adopt.py", case="tagged", legacy_id=obj["identifier"]["Id"]))
