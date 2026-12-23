"""Planner conformance (07 § D: EN-01…05, PL-07, PL-10, FE-15, FE-21; 09
DR-01/02 planner side; 14 moves). Every produced plan is validated against
plan.schema.json."""

from __future__ import annotations

import copy

import pytest

import adapter
from planner.helpers import (
    REGISTRIES,
    STORE_ID,
    autoname,
    check_schema,
    ir,
    node,
    ref,
    simulate_apply,
)


def plan(the_ir, rows=(), **kw):
    return check_schema(adapter.plan(the_ir, rows=list(rows), registries=REGISTRIES, store_id=STORE_ID, **kw))


def codes(fn):
    with pytest.raises(adapter.PlanRejected) as exc:
        fn()
    return exc.value.codes


def kinds(p):
    return [(a["kind"], a["address"]) for a in p["actions"]]


def baseline(the_ir):
    """Rows of a faithful apply of the_ir from an empty stack."""
    return simulate_apply(plan(the_ir), [], the_ir)


def by_address(p, address, kind=None):
    return [a for a in p["actions"] if a["address"] == address and (kind is None or a["kind"] == kind)]


# --------------------------------------------------------------------------- EN-01


ALL_TYPES = ir(
    node("parent", "Parent", {"Name": "p1"}),
    node("parent/rule", "Rule", {"ParentId": ref("parent", "Id"), "Port": 443, "Cidr": "10.0.0.0/8"}),
    node("tagged", "Tagged", {"Name": autoname("tagged"), "Size": 2}),
    node("named", "Named", {"Name": "role-a"}),
    node("composite", "Composite", {"Name": "bucket-a", "Versioning": "Enabled"}),
    node("slow", "Slow", {"Name": "slow-a"}),
    node("single", "Single", {"Name": "single-a", "Value": "v"}),
    node("secretive", "Secretive", {"Owner": "me", "Password": "hunter2"}),
    node("opaque", "Opaque", {"Payload": "x"}),
    node("group", "Additive", {"Name": "g"}),
    node("group/member", "Member", {"GroupId": ref("group", "Id"), "MemberName": "m1"}),
    node("late", "TaggedLate", {"Description": "d"}),
)


def test_en01_creates_every_type_in_dependency_order_then_converges():
    first = plan(ALL_TYPES)
    assert {k for k, _ in kinds(first)} == {"create"}
    assert len(first["actions"]) == len(ALL_TYPES["resources"])
    ids = {a["address"]: a["id"] for a in first["actions"]}
    rule = by_address(first, "parent/rule")[0]
    assert ids["parent"] in rule["after_actions"]
    assert rule["after"]["ParentId"] == {"$t": "unknown", "from": {"address": "parent", "path": ["Id"]}}
    assert ids["group"] in by_address(first, "group/member")[0]["after_actions"]
    assert "hunter2" not in str(first)  # write-only/sensitive literal never in the artifact (PL-12)
    rows = simulate_apply(first, [], ALL_TYPES)
    second = plan(ALL_TYPES, rows)
    assert second["actions"] == [], second["actions"]
    assert all(v != "absent" for v in second["preconditions"]["rows"].values())


def test_en01_plan_hash_is_stable_for_identical_inputs():
    import datetime

    when = datetime.datetime(2026, 12, 5, tzinfo=datetime.UTC)
    a = plan(ALL_TYPES, now=when, nonce="a" * 26)
    b = plan(ALL_TYPES, now=when, nonce="a" * 26)
    from buldoz_core import digest

    assert digest(a) == digest(b)


# --------------------------------------------------------------------------- EN-02 (03 diff table)


SINGLE = ir(node("s", "Single", {"Name": "s1", "Value": "v1"}))
TAGGED = ir(node("t", "Tagged", {"Name": "t1", "Size": 3, "Mode": "fast"}))


def observed_from(rows, address, **changes):
    row = next(r for r in rows if r["address"] == address)
    props = copy.deepcopy(row["data"]["observed"])
    props.update(changes)
    return {address: {"properties": props, "at": "2026-12-05T10:00:00Z", "via": "bulk"}}


def test_en02_in_sync_plans_nothing():
    rows = baseline(SINGLE)
    assert plan(SINGLE, rows, observations=observed_from(rows, "s"))["actions"] == []


def test_en02_config_change_is_an_update():
    rows = baseline(SINGLE)
    changed = ir(node("s", "Single", {"Name": "s1", "Value": "v2"}))
    [action] = plan(changed, rows)["actions"]
    assert action["kind"] == "update" and action["envelope"] == "update"
    assert {"path": ["Value"], "class": "config", "before": "v1", "after": "v2"} in action["diff"]


def test_en02_drift_is_reverted_and_a_strict_finding():
    rows = baseline(SINGLE)
    p = plan(SINGLE, rows, observations=observed_from(rows, "s", Value="edited"))
    [action] = p["actions"]
    assert action["kind"] == "revert"
    assert action["diff"][0]["class"] == "drift" and action["diff"][0]["observed"] == "edited"
    assert [f["kind"] for f in p["summary"]["strict_findings"]] == ["drift"]
    assert codes(lambda: plan(SINGLE, rows, observations=observed_from(rows, "s", Value="edited"),
                              strict=True)) == ["plan.strict_findings"]


def test_en02_converged_outside_is_recorded():
    rows = baseline(SINGLE)
    changed = ir(node("s", "Single", {"Name": "s1", "Value": "v2"}))
    [action] = plan(changed, rows, observations=observed_from(rows, "s", Value="v2"))["actions"]
    assert action["kind"] == "record" and action["envelope"] == "record"


def test_en02_change_plus_drift_updates_and_reports():
    rows = baseline(SINGLE)
    changed = ir(node("s", "Single", {"Name": "s1", "Value": "v2"}))
    p = plan(changed, rows, observations=observed_from(rows, "s", Value="edited"))
    [action] = p["actions"]
    assert action["kind"] == "update" and action["diff"][0]["class"] == "drift"
    assert p["summary"]["strict_findings"][0]["kind"] == "drift"


def test_en02_foreign_tags_are_owned_by_others():
    rows = baseline(SINGLE)
    obs = observed_from(rows, "s")
    obs["s"]["properties"]["Tags"] = obs["s"]["properties"]["Tags"] + [{"Key": "team", "Value": "ops"}]
    assert plan(SINGLE, rows, observations=obs)["actions"] == []


def test_en02_removed_property_with_default_is_reset():
    rows = baseline(TAGGED)
    without_size = ir(node("t", "Tagged", {"Name": "t1", "Mode": "fast"}))
    [action] = plan(without_size, rows)["actions"]
    assert action["kind"] == "update"
    assert [e["class"] for e in action["diff"]] == ["reset"]


def test_en02_removed_property_without_default_stops_managing():
    rows = baseline(SINGLE)
    without_value = ir(node("s", "Single", {"Name": "s1"}))
    [action] = plan(without_value, rows)["actions"]
    assert action["kind"] == "record"


ENCRYPTED = ir(node("c", "Composite", {"Name": "c1", "Encryption": {"Algorithm": "AES256"},
                                       "CorsRules": [{"AllowedMethods": ["GET"], "AllowedOrigins": ["*"]}]}))


def test_en02_removed_property_of_a_step_with_a_reset_is_reset():
    """02 § Composite: the step runs without the property (its reset call);
    03: we applied it, so removing it from the program removes it."""
    rows = baseline(ENCRYPTED)
    without = ir(node("c", "Composite", {"Name": "c1",
                                         "CorsRules": [{"AllowedMethods": ["GET"], "AllowedOrigins": ["*"]}]}))
    [action] = plan(without, rows)["actions"]
    assert action["kind"] == "update" and action["steps"] == ["encryption"]
    assert action["diff"] == [{"path": ["Encryption", "Algorithm"], "class": "reset", "before": "AES256"}]
    assert plan(without, simulate_apply(plan(without, rows), rows, without))["actions"] == []


def test_en02_removed_property_of_a_step_without_reset_stops_managing():
    rows = baseline(ENCRYPTED)
    without = ir(node("c", "Composite", {"Name": "c1", "Encryption": {"Algorithm": "AES256"}}))
    [action] = plan(without, rows)["actions"]
    assert action["kind"] == "record" and "steps" not in action


def test_en02_step_property_set_by_others_and_never_applied_is_left_alone():
    rows = baseline(ir(node("c", "Composite", {"Name": "c1"})))
    obs = observed_from(rows, "c", Encryption={"Algorithm": "KMS", "KeyId": "k1"})
    assert plan(ir(node("c", "Composite", {"Name": "c1"})), rows, observations=obs)["actions"] == []


def test_en02_step_property_removed_outside_too_is_recorded():
    """D = ·, A ≠ ·, O = ·: converged outside, no reset call."""
    rows = baseline(ENCRYPTED)
    obs = observed_from(rows, "c")
    obs["c"]["properties"].pop("Encryption")
    without = ir(node("c", "Composite", {"Name": "c1",
                                         "CorsRules": [{"AllowedMethods": ["GET"], "AllowedOrigins": ["*"]}]}))
    [action] = plan(without, rows, observations=obs)["actions"]
    assert action["kind"] == "record" and "steps" not in action


def test_en02_ignore_changes():
    rows = baseline(SINGLE)
    ignored = ir(node("s", "Single", {"Name": "s1", "Value": "v1"}, lifecycle={"ignore_changes": [["Value"]]}))
    assert plan(ignored, rows, observations=observed_from(rows, "s", Value="edited"))["actions"] == []


def test_en02_create_only_change_is_a_replace():
    rows = baseline(TAGGED)
    renamed = ir(node("t", "Tagged", {"Name": "t2", "Size": 3, "Mode": "fast"}))
    p = plan(renamed, rows)
    assert [k for k, _ in kinds(p)] == ["replace.create", "replace.delete"]
    assert p["actions"][0]["replace"]["mode"] == "cbd"  # provider-assigned identity: create before destroy
    assert p["actions"][0]["id"] in p["actions"][1]["after_actions"]


def test_en02_sensitive_compared_through_hmac():
    base_ir = ir(node("x", "Secretive", {"Owner": "me", "Password": "one"}))
    rows = baseline(base_ir)
    assert plan(base_ir, rows)["actions"] == []
    changed = ir(node("x", "Secretive", {"Owner": "me", "Password": "two"}))
    [action] = plan(changed, rows)["actions"]
    assert action["kind"] == "update"
    assert "two" not in str(action) and action["after"]["Password"]["$t"] == "hmac"


def test_en02_secret_ref_without_secrets_is_unknown():
    secret_ir = ir(node("x", "Secretive", {"Owner": "me", "Password": {"$t": "secret", "ref": "env:PW"}}))
    with_secret = plan(secret_ir, secrets={"env:PW": "s3cret"})
    rows = simulate_apply(with_secret, [], secret_ir)
    assert plan(secret_ir, rows, secrets={"env:PW": "s3cret"})["actions"] == []
    p = plan(secret_ir, rows, secrets=None)
    [action] = p["actions"]
    assert action["kind"] == "update" and p["inputs"]["no_secrets"] is True
    assert action["after"]["Password"]["$t"] == "unknown"


def test_en02_applied_unknown_rows_are_unverified():
    rows = baseline(SINGLE)
    rows[0]["data"]["applied_unknown"] = True
    rows[0]["data"]["applied_inputs"] = None
    changed = ir(node("s", "Single", {"Name": "s1", "Value": "v2"}))
    p = plan(changed, rows)
    [action] = p["actions"]
    assert action["diff"][0]["class"] == "unverified"
    assert p["summary"]["strict_findings"] == []


# --------------------------------------------------------------------------- EN-03


def test_en03_derived_arn_is_concrete_in_dependents():
    the_ir = ir(node("named", "Named", {"Name": "role-a"}),
                node("single", "Single", {"Name": "s", "Value": ref("named", "Arn")}))
    p = plan(the_ir)
    single = by_address(p, "single")[0]
    assert single["after"]["Value"] == "arn:fake:fake::111122223333:named/role-a"
    assert p["unknowns"] == []


def test_known_answers_match_the_plan():
    the_ir = ir(node("named", "Named", {"Name": "role-a"}), node("t", "Tagged", {"Name": autoname("t")}))
    answer = adapter.known(the_ir, rows=[], registries=REGISTRIES, store_id=STORE_ID,
                           params={"address": "named", "path": ["Arn"]})
    assert answer["value"] == "arn:fake:fake::111122223333:named/role-a"
    assert "unknown" in adapter.known(the_ir, rows=[], registries=REGISTRIES, store_id=STORE_ID,
                                      params={"address": "t", "path": ["Id"]})
    name = adapter.known(the_ir, rows=[], registries=REGISTRIES, store_id=STORE_ID,
                         params={"address": "t", "path": ["Name"]})["value"]
    assert name.startswith("t-") and by_address(plan(the_ir), "t")[0]["after"]["Name"] == name


# --------------------------------------------------------------------------- EN-04 / FE-21


def test_en04_replace_on_value_change_replaces():
    the_ir = ir(node("s", "Single", {"Name": "s1", "Value": "v"}, lifecycle={"replace_on": ["image-1"]}))
    rows = baseline(the_ir)
    from buldoz_core import digest

    rows[0]["data"]["replace_on_hash"] = digest(["image-0"])
    p = plan(the_ir, rows)
    assert [k for k, _ in kinds(p)] == ["replace.create", "replace.delete"]
    # a row written before per-trigger hashes (03 replace_on_hash): one change, unnamed
    assert by_address(p, "s", "replace.create")[0]["reason"].startswith("some trigger changed")
    rows[0]["data"]["replace_on_hash"] = digest(["image-1"])
    assert plan(the_ir, rows)["actions"] == []


def test_en04_replace_on_reason_names_the_trigger_that_changed():
    """19 PP4 open question 3 (decided 12-23): one digest per entry
    (``replace_on_hashes``): the reason names the trigger by its position and
    what it is (a ref by its address and path, a literal by its JSON)."""
    from buldoz_core import digest

    lifecycle = {"replace_on": ["image-1", {"$t": "ref", "address": "t", "path": ["Endpoint"]}]}
    the_ir = ir(node("t", "Tagged", {"Name": "t1"}), node("s", "Single", {"Name": "s1", "Value": "v"},
                                                         lifecycle=lifecycle))
    rows = baseline(the_ir)
    s = next(r for r in rows if r["address"] == "s")
    endpoint = next(r for r in rows if r["address"] == "t")["data"]["observed"]["Endpoint"]
    s["data"]["replace_on_hashes"] = [digest("image-1"), digest(endpoint)]
    assert plan(the_ir, rows)["actions"] == []
    s["data"]["replace_on_hashes"] = [digest("image-0"), digest(endpoint)]
    assert by_address(plan(the_ir, rows), "s", "replace.create")[0]["reason"] == 'trigger 1 ("image-1") changed'
    s["data"]["replace_on_hashes"] = [digest("image-1"), digest("old-endpoint")]
    assert by_address(plan(the_ir, rows), "s", "replace.create")[0]["reason"] == "trigger 2 (t.Endpoint) changed"
    s["data"]["replace_on_hashes"] = [digest("image-1")]
    assert by_address(plan(the_ir, rows), "s", "replace.create")[0]["reason"] == "trigger 2 (t.Endpoint) added"
    s["data"]["replace_on_hashes"] = [digest("image-1"), digest(endpoint), digest("x")]
    assert by_address(plan(the_ir, rows), "s", "replace.create")[0]["reason"] == "trigger 3 removed"


def test_en04_literal_natural_key_replaces_delete_first():
    the_ir = ir(node("named", "Named", {"Name": "role-a", "Target": "x"}))
    rows = baseline(the_ir)
    changed = ir(node("named", "Named", {"Name": "role-a", "Target": "y"}))
    p = plan(changed, rows)
    create, delete = by_address(p, "named", "replace.create")[0], by_address(p, "named", "replace.delete")[0]
    assert create["replace"]["mode"] == "dbr" and delete["id"] in create["after_actions"]


def test_fe21_cbd_with_literal_natural_key_is_an_error():
    the_ir = ir(node("named", "Named", {"Name": "role-a", "Target": "x"}))
    rows = baseline(the_ir)
    changed = ir(node("named", "Named", {"Name": "role-a", "Target": "y"}, lifecycle={"create_before_destroy": True}))
    assert codes(lambda: plan(changed, rows)) == ["plan.cbd_natural_key"]


def _acyclic(p) -> bool:
    edges = {a["id"]: set(a["after_actions"]) for a in p["actions"]}
    done: set[str] = set()
    while True:
        ready = {i for i, deps in edges.items() if i not in done and deps <= done}
        if not ready:
            return len(done) == len(edges)
        done |= ready


def _runs_before(p, first, then) -> bool:
    """``first`` (kind, address) is a transitive predecessor of ``then``."""
    by_id = {a["id"]: a for a in p["actions"]}
    ids = {(a["kind"], a["address"]): a["id"] for a in p["actions"]}
    todo, seen = [ids[then]], set()
    while todo:
        for dep in by_id[todo.pop()]["after_actions"]:
            if dep == ids[first]:
                return True
            if dep not in seen:
                seen.add(dep)
                todo.append(dep)
    return False


def test_dependent_of_a_dbr_replace_is_replaced_dbr_too():
    """Simulation finding F2 (seed 8): a Tagged replaced delete-before-replace
    and a Parent whose create-only Description is its Arn: the Parent's
    replace, left create-before-destroy, waited for its own delete (a cycle,
    every action blocked, plan after plan). It is delete-before-replace too:
    delete Parent, delete Tagged, create Tagged, create Parent."""
    def program(name, **lifecycle):
        return ir(node("t", "Tagged", {"Name": name}, lifecycle={"create_before_destroy": False}),
                  node("p", "Parent", {"Name": "p1", "Description": ref("t", "Arn")}, lifecycle=lifecycle))

    rows = baseline(program("t1"))
    p = plan(program("t2"), rows)
    assert _acyclic(p), [(a["id"], a["kind"], a["address"], a["after_actions"]) for a in p["actions"]]
    assert by_address(p, "p", "replace.create")[0]["replace"]["mode"] == "dbr"
    order = [("replace.delete", "p"), ("replace.delete", "t"), ("replace.create", "t"), ("replace.create", "p")]
    for first, then in zip(order, order[1:], strict=False):
        assert _runs_before(p, first, then), (first, then)
    assert codes(lambda: plan(program("t2", create_before_destroy=True), rows)) == ["plan.replace_order"]


def test_old_object_is_deleted_after_its_replaced_dependents_old_object():
    """Simulation finding F16 (seed 5209): a Tagged replaced create-before-
    destroy and a Parent whose create-only Description is its Arn, replaced
    too. The old Tagged's delete waited for the new Parent only, not for the
    old Parent's delete: the old Parent still referenced it, and a serial
    executor (or a crash in between) deleted it under its dependent."""
    def program(name):
        return ir(node("t", "Tagged", {"Name": name}),
                  node("p", "Parent", {"Name": "p1", "Description": ref("t", "Arn")}))

    p = plan(program("t2"), baseline(program("t1")))
    assert _acyclic(p)
    assert _runs_before(p, ("replace.delete", "p"), ("replace.delete", "t"))


def test_fe21_autonamed_natural_key_defaults_to_cbd_with_a_new_name():
    the_ir = ir(node("named", "Named", {"Name": autoname("role"), "Target": "x"}))
    rows = baseline(the_ir)
    old_name = rows[0]["data"]["applied_inputs"]["Name"]
    changed = ir(node("named", "Named", {"Name": autoname("role"), "Target": "y"}))
    p = plan(changed, rows)
    create = by_address(p, "named", "replace.create")[0]
    assert create["replace"]["mode"] == "cbd" and create["after"]["Name"] != old_name


# --------------------------------------------------------------------------- EN-05 / PL-07 / PL-10


def test_en05_protect_blocks_replace_and_delete():
    protected = ir(node("t", "Tagged", {"Name": "t1"}, lifecycle={"protect": True}))
    rows = baseline(protected)
    renamed = ir(node("t", "Tagged", {"Name": "t2"}, lifecycle={"protect": True}))
    assert codes(lambda: plan(renamed, rows)) == ["plan.protected"]
    rows[0]["data"]["lifecycle"] = {"protect": True}
    assert codes(lambda: plan(ir(), rows)) == ["plan.protected"]


def test_pl07_certain_unknown_on_create_only_path_is_a_replace():
    the_ir = ir(node("parent", "Parent", {"Name": "p1"}),
                node("parent/rule", "Rule", {"ParentId": ref("parent", "Id"), "Port": 1, "Cidr": "10.0.0.0/8"}))
    rows = baseline(the_ir)
    renamed = ir(node("parent", "Parent", {"Name": "p2"}),
                 node("parent/rule", "Rule", {"ParentId": ref("parent", "Id"), "Port": 1, "Cidr": "10.0.0.0/8"}))
    p = plan(renamed, rows)
    assert ("replace.create", "parent/rule") in kinds(p)
    [flow] = [u for u in p["unknowns"] if u["value"] == {"address": "parent", "path": ["Id"]}]
    assert {f["certain"] for f in flow["flows_into"]} == {True}


def test_pl10_possible_replace_of_protected_resource_is_an_error():
    def build(size, protect):
        return ir(node("t", "Tagged", {"Name": "t1", "Size": size}),
                  node("named", "Named", {"Name": "role-a", "Target": ref("t", "Endpoint")},
                       lifecycle={"protect": protect}))

    rows = baseline(build(1, False))
    p = plan(build(2, False), rows)  # Tagged updated → its provider_computed Endpoint may change
    named = by_address(p, "named")[0]
    assert named["kind"] == "update" and named["envelope"] == "replace"
    rows = baseline(build(1, True))
    assert codes(lambda: plan(build(2, True), rows)) == ["plan.protected"]


# --------------------------------------------------------------------------- FE-15


def test_fe15_known_read_changed_by_the_same_plan():
    the_ir = ir(node("named", "Named", {"Name": "role-a", "Target": "x"}))
    rows = baseline(the_ir)
    from buldoz_core import digest

    read = {"address": "named", "path": ["Arn"], "value_hash": digest("arn:fake:fake::111122223333:named/role-a")}
    ok = ir(node("named", "Named", {"Name": "role-a", "Target": "x"}), known_reads=[read])
    assert plan(ok, rows)["actions"] == []
    renamed = ir(node("named", "Named", {"Name": "role-b", "Target": "x"}), known_reads=[read])
    assert codes(lambda: plan(renamed, rows)) == ["plan.known_read_changed"]


# --------------------------------------------------------------------------- DR (planner side)


def test_dr_deleted_outside_is_recreated_and_a_strict_finding():
    rows = baseline(SINGLE)
    p = plan(SINGLE, rows, observations={"s": {"absent": True, "at": "2026-12-05T10:00:00Z", "via": "read"}})
    [action] = p["actions"]
    assert action["kind"] == "create" and action["reason"] == "deleted outside"
    assert p["summary"]["strict_findings"][0]["kind"] == "drift"


def test_blocked_rows_are_listed_and_strict():
    rows = baseline(SINGLE)
    rows[0]["data"]["status"] = "creating"
    p = plan(SINGLE, rows)
    assert p["actions"] == [] and p["summary"]["blocked"][0]["cause"] == "creating"
    assert codes(lambda: plan(SINGLE, rows, strict=True)) == ["plan.strict_findings"]


# --------------------------------------------------------------------------- removals, moves


def test_removed_resources_are_deleted_after_their_dependents():
    rows = baseline(ALL_TYPES)
    p = plan(ir(), rows)
    ids = {a["address"]: a for a in p["actions"]}
    assert {a["kind"] for a in p["actions"]} == {"delete"}
    assert ids["parent/rule"]["id"] in ids["parent"]["after_actions"]
    assert ids["group/member"]["id"] in ids["group"]["after_actions"]


def test_retain_on_delete_releases():
    the_ir = ir(node("s", "Single", {"Name": "s1"}, lifecycle={"retain_on_delete": True}))
    rows = baseline(the_ir)
    assert kinds(plan(ir(), rows)) == [("release", "s")]


def test_alias_moves_instead_of_destroy_and_create():
    rows = baseline(SINGLE)
    moved = ir(node("renamed", "Single", {"Name": "s1", "Value": "v1"}, aliases=[{"address": "s"}]))
    p = plan(moved, rows)
    kinds_ = kinds(p)
    assert ("move", "renamed") in kinds_ and not any(k == "delete" for k, _ in kinds_)
    assert not any(k == "create" for k, _ in kinds_)


def test_alias_whose_source_was_deleted_outside_creates_instead_of_moving():
    """Simulation finding F11 (seeds 1162, 1857, 3910): a rename of an object
    deleted outside planned a move whose marker rewrite failed NotFound at
    every apply. The source observed absent: no move — a create at the new
    address, the source row released (tombstone `vanished`), whatever its
    lifecycle (never a delete, never plan.protected)."""
    rows = baseline(ir(node("s", "Single", {"Name": "s1", "Value": "v1"}, lifecycle={"protect": True})))
    moved = ir(node("renamed", "Single", {"Name": "s1", "Value": "v1"}, aliases=[{"address": "s"}]))
    p = plan(moved, rows, observations={"s": {"absent": True}})
    assert sorted(kinds(p)) == [("create", "renamed"), ("release", "s")]
    assert "deleted outside" in by_address(p, "renamed")[0]["reason"]
    assert any(f["kind"] == "drift" and f["address"] == "s" for f in p["summary"]["strict_findings"])


def test_retained_child_of_a_deleted_exclusive_parent_is_refused():
    """Simulation finding F6 (seeds 689, 3428): a parent removed from the
    program is deleted while a child of its collection (exclusive or
    additive), removed with it, is released (retain_on_delete): the child
    stays under the parent, whose
    delete meets DependencyViolation at every apply. Refused (keep the parent
    or drop retain_on_delete); a retained parent, or a released child already
    deleted outside, is fine."""
    def program(parent_life=None, rule_life=None):
        return ir(node("parent", "Parent", {"Name": "p1"}, lifecycle=parent_life or {}),
                  node("parent/rule", "Rule", {"ParentId": ref("parent", "Id"), "Port": 443, "Cidr": "10.0.0.0/8"},
                       lifecycle=rule_life or {}))

    rows = baseline(program(rule_life={"retain_on_delete": True}))
    assert codes(lambda: plan(ir(), rows)) == ["plan.retained_child"]
    assert sorted(kinds(plan(ir(), rows, observations={"parent/rule": {"absent": True}}))) == [
        ("delete", "parent"), ("release", "parent/rule")]
    both = baseline(program(parent_life={"retain_on_delete": True}, rule_life={"retain_on_delete": True}))
    assert sorted(kinds(plan(ir(), both))) == [("release", "parent"), ("release", "parent/rule")]
    # an additive collection's parent is blocked by its children too (seed 3428)
    group = baseline(ir(node("group", "Additive", {"Name": "g"}),
                        node("group/member", "Member", {"GroupId": ref("group", "Id"), "MemberName": "m"},
                             lifecycle={"retain_on_delete": True})))
    assert codes(lambda: plan(ir(), group)) == ["plan.retained_child"]


def test_moved_out_awaits_instead_of_deleting():
    rows = baseline(SINGLE)
    p = plan(ir(moved_out=[{"address": "s", "to_stack": "other"}]), rows)
    assert kinds(p) == [("await_move", "s")]


def test_deposed_objects_are_deleted_after_their_dependents_actions():
    """A CBD replace whose dependent's update failed leaves the old object
    deposed and still referenced: the next run deletes it only after the
    dependent's action (review of 12-18, finding 4), as R5 waits for them;
    a removed dependent row's delete too."""
    def program(allow):
        return ir(node("src", "Tagged", {"Name": "src-1"}),
                  node("consumer", "Named", {"Name": "role-c", "Target": ref("src", "Endpoint"),
                                             "Policy": {"Version": "1", "Allow": [allow]}}))

    rows = baseline(program("a"))
    for r in rows:
        if r["address"] == "src":
            r["data"]["deposed"] = [{"pid": "fake/src/old", "identifier": {"Id": "old"}, "status": "live"}]
    p = plan(program("b"), rows)
    [update] = by_address(p, "consumer", "update")
    [deposed] = [a for a in p["actions"] if a.get("reason") == "deposed"]
    assert update["id"] in deposed["after_actions"]
    p = plan(ir(node("src", "Tagged", {"Name": "src-1"})), rows)
    [removed] = by_address(p, "consumer", "delete")
    [deposed] = [a for a in p["actions"] if a.get("reason") == "deposed"]
    assert removed["id"] in deposed["after_actions"]


def test_deletes_of_one_address_run_one_at_a_time():
    """Simulation finding F17 (seed 1): a tainted row (a replace) that also
    keeps deposed objects: the replace's delete and the deposed deletes ran
    in parallel, each rewriting the row (`deposed`): StoreConflict, the run
    aborted. They are chained."""
    the_ir = ir(node("t", "Tagged", {"Name": "t1"}))
    rows = baseline(the_ir)
    rows[0]["data"]["status"] = "tainted"
    rows[0]["data"]["deposed"] = [{"pid": f"fake/t/old{i}", "identifier": {"Id": f"old{i}"}, "status": "live"}
                                  for i in range(2)]
    p = plan(the_ir, rows)
    assert _acyclic(p)
    deletes = {a["id"]: set(a["after_actions"]) for a in p["actions"] if a["kind"] in ("replace.delete", "delete")}
    assert len(deletes) == 3
    # a chain: every delete but the first waits for another one
    assert sorted(len(after & deletes.keys()) for after in deletes.values()) == [0, 1, 1], deletes
