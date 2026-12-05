"""FE-13, FE-14, FE-16 (front-end half), FE-19, FE-20 (StackReference) —
07-conformance.md § B′, through real synth. FE-15, FE-16's engine
resolution and FE-21 close with the planner (build-order step 7)."""

from __future__ import annotations

import pytest

import adapter
from buldoz_core.hashing import digest


def by_address(ir) -> dict:
    return {r["address"]: r for r in ir["resources"]}


def known(address, path, value):
    return {"params": {"address": address, "path": path}, "result": {"value": value}}


# --------------------------------------------------------------------------- FE-13


def test_fe13_apply_on_a_literal_set_by_the_program_runs_for_real(run):
    result = run("apply_prog.py", {"case": "known-literal"})
    nodes = by_address(result["ir"])
    assert nodes["dst"]["properties"]["Name"] == "alpha-copy"
    assert "known_reads" not in result["ir"]  # no engine call needed
    assert not [c for c in result["resolver_calls"] if c[0] == "known"]


def test_fe13_apply_on_values_the_engine_knows_runs_for_real_and_records_known_reads(run):
    answers = {"known": [known("src", ["Id"], "tg-00000001"), known("auto", ["Name"], "auto-k3f9a2q")]}
    result = run("apply_prog.py", {"case": "known-engine"}, answers=answers)
    nodes = by_address(result["ir"])
    assert nodes["dst"]["properties"]["Name"] == "tg"
    assert nodes["role"]["properties"]["Name"] == "AUTO-K3F9A2Q"
    assert sorted(result["ir"]["known_reads"], key=lambda r: r["address"]) == [
        {"address": "auto", "path": ["Name"], "value_hash": digest("auto-k3f9a2q")},
        {"address": "src", "path": ["Id"], "value_hash": digest("tg-00000001")},
    ]
    sent = [c[1] for c in result["resolver_calls"] if c[0] == "known"]
    assert all("node" in params and params["node"]["address"] == params["address"] for params in sent)


def test_fe13_function_runs_once_per_inputs(run):
    result = run("apply_prog.py", {"case": "once"})
    assert result["ir"]["outputs"]["calls"] == 1


# --------------------------------------------------------------------------- FE-14


def test_fe14_traced_string_becomes_interp(run):
    nodes = by_address(run("apply_prog.py", {"case": "traced-string"})["ir"])
    assert nodes["role"]["properties"]["Target"] == {
        "$t": "interp",
        "parts": ["https://", {"$t": "ref", "address": "src", "path": ["Id"]}, ".example/hook"],
    }


def test_fe14_traced_json_policy_keeps_the_reference(run):
    nodes = by_address(run("apply_prog.py", {"case": "traced-json"})["ir"])
    statement = nodes["role"]["properties"]["Policy"]["Statement"][0]
    assert statement["Resource"] == {"$t": "ref", "address": "src", "path": ["Arn"]}


def test_fe14_output_all_positional_and_keyword(run):
    nodes = by_address(run("apply_prog.py", {"case": "all"})["ir"])
    ref = {"$t": "ref", "address": "src", "path": ["Id"]}
    assert nodes["role"]["properties"]["Target"] == {"$t": "interp", "parts": [ref, "/alpha"]}
    assert nodes["role2"]["properties"]["Target"] == {"$t": "interp", "parts": ["alpha:", ref]}


@pytest.mark.parametrize("case", ["inspect-split", "inspect-len", "inspect-upper", "inspect-drop"])
def test_fe14_inspecting_an_unknown_value_is_an_error_with_both_ways_out(fails, case):
    message, origin = fails("apply_prog.py", {"case": case})
    assert "cel(" in message and "two applies" in message
    assert origin and origin["file"] == "apply_prog.py"


# --------------------------------------------------------------------------- FE-16 (front-end half)


def test_fe16_omitted_names_become_autoname_values(run):
    nodes = by_address(run("autoname_prog.py")["ir"])
    assert nodes["Orders_Queue.v2"]["properties"]["Name"] == {
        "$t": "autoname", "prefix": "orders-queue-v2", "suffix_len": 7}
    long = nodes["x" * 80]["properties"]["Name"]
    assert long["prefix"] == "x" * 55 and long["suffix_len"] == 7  # 63 - 7 - 1: prefix cut, never the suffix
    assert nodes["Role.Main"]["properties"]["Name"] == {"$t": "autoname", "prefix": "Role-Main", "suffix_len": 7}
    assert nodes["given"]["properties"]["Name"] == "explicit-name"


def test_fe16_autoname_answered_by_the_engine_flows_into_apply(run):
    answers = {"known": [known("src", ["Id"], "tg-00000001"), known("auto", ["Name"], "auto-k3f9a2q")]}
    nodes = by_address(run("apply_prog.py", {"case": "known-engine"}, answers=answers)["ir"])
    assert nodes["auto"]["properties"]["Name"]["$t"] == "autoname"  # the IR keeps the autoname value
    assert nodes["role"]["properties"]["Name"] == "AUTO-K3F9A2Q"     # the program saw the resolved name


# --------------------------------------------------------------------------- FE-19


def test_fe19_components_prefix_addresses_and_propagate_providers(run):
    ir = run("components_prog.py")["ir"]
    nodes = by_address(ir)
    assert set(nodes) == {
        "prod/prod-vpc", "prod/subnets/a", "dr/dr-vpc", "dr/subnets/a", "region:eu/bucket", "region:eu/inner/deep"}
    assert nodes["prod/prod-vpc"]["backend"] == "fake.default"
    assert nodes["dr/dr-vpc"]["backend"] == "fake.second"
    assert nodes["dr/subnets/a"]["backend"] == "fake.second"  # nested component inherits providers
    assert [c["type"] for c in nodes["prod/subnets/a"]["origin"]["components"]] == [
        "acme:index:Network", "acme:index:Subnets"]


def test_fe19_component_declared_twice(fails):
    message, _ = fails("components_prog.py", {"case": "duplicate"})
    assert "component 'prod' is declared twice" in message


# --------------------------------------------------------------------------- FE-20 (StackReference)


def test_fe20_stack_reference_exports_and_resources(run):
    answers = {"stack_read": [
        {"params": {"stack": "net", "export": "vpc_id"}, "result": {"value": "vpc-123"}},
        {"params": {"stack": "net", "export": "db_password"},
         "result": {"handle": {"$t": "secret", "ref": "buldoz-export:net/db_password"}}},
        {"params": {"stack": "net", "address": "net/vpc", "path": []},
         "result": {"value": {"CidrBlock": "10.0.0.0/16", "VpcId": "vpc-123"}}},
    ]}
    ir = run("stackref_prog.py", answers=answers)["ir"]
    nodes = by_address(ir)
    assert nodes["app"]["properties"]["Name"] == "app-vpc-123"
    assert nodes["app"]["properties"]["Labels"] == ["10.0.0.0/16"]
    assert nodes["db"]["properties"]["Password"] == {"$t": "secret", "ref": "buldoz-export:net/db_password"}
    assert ["Password"] in nodes["db"].get("sensitive_paths", [])
    reads = sorted(ir["stack_reads"], key=lambda r: (r.get("export", ""), r.get("address", "")))
    assert reads == [
        {"stack": "net", "address": "net/vpc", "path": [],
         "value_hash": digest({"CidrBlock": "10.0.0.0/16", "VpcId": "vpc-123"})},
        {"stack": "net", "export": "db_password",
         "value_hash": digest({"$t": "secret", "ref": "buldoz-export:net/db_password"})},
        {"stack": "net", "export": "vpc_id", "value_hash": digest("vpc-123")},
    ]


def test_fe20_missing_export_fails_with_lookup_failed(run):
    with pytest.raises(adapter.SynthFailed) as excinfo:
        run("stackref_prog.py", answers={"stack_read": []})
    assert excinfo.value.code in ("LookupFailed", "ProgramFailed")
