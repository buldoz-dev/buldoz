"""FE-01 … FE-12, FE-17, FE-18, FE-20 (07-conformance.md § B′), through real synth."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest

import adapter
from conftest import FIXTURES, load_json

from .conftest import FAKE_BUNDLE

GOLDEN = FIXTURES / "frontend" / "golden"


def by_address(ir) -> dict:
    return {r["address"]: r for r in ir["resources"]}


def semantic(ir) -> dict:
    return {k: v for k, v in ir.items() if k != "program"}


# --------------------------------------------------------------------------- FE-01


def test_fe01_b1_program_matches_golden(run):
    ir = run("b1.py")["ir"]
    golden = GOLDEN / "b1.ir.json"
    if os.environ.get("BULDOZ_REGEN_GOLDEN") == "1":
        golden.write_text(json.dumps(semantic(ir), indent=2, sort_keys=True) + "\n")
    assert semantic(ir) == load_json(golden)


# --------------------------------------------------------------------------- FE-02


def test_fe02_strings_carrying_refs_become_interp(run):
    nodes = by_address(run("tokens.py")["ir"])
    arn = {"$t": "ref", "address": "src", "path": ["Arn"]}
    idref = {"$t": "ref", "address": "src", "path": ["Id"]}
    desc = {a: n["properties"]["Description"] for a, n in nodes.items() if n["type"] == "fake:Parent"}
    assert desc["fstring"] == {"$t": "interp", "parts": ["arn=", arn, "!"]}
    assert desc["str"] == arn  # exactly one token -> the bare value
    assert desc["format"] == {"$t": "interp", "parts": [arn, "-", idref]}
    assert desc["percent"] == {"$t": "interp", "parts": [arn, "/x"]}
    assert desc["concat"] == {"$t": "interp", "parts": ["a", arn, "b"]}
    assert desc["oformat"] == {"$t": "interp", "parts": [arn, ":7"]}
    # Output.json_dumps: the unknown value is JSON-encoded at apply (a cel part
    # over the ref), so the text stays valid JSON whatever it holds (EN-49)
    head, encoded, tail = desc["json"]["parts"]
    assert desc["json"]["$t"] == "interp" and (head, tail) == ('{"arn": ', ', "n": 1}')
    assert encoded["$t"] == "cel" and isinstance(encoded["src"], str) and encoded["env"] == {"v": arn}
    assert desc["plus"] == {"$t": "interp", "parts": ["pre-", arn, "-post"]}
    assert nodes["named"]["properties"]["Policy"] == {"arn": arn, "k": {"x": 1}}


# --------------------------------------------------------------------------- FE-03 / 04 / 05


@pytest.mark.parametrize("case", ["upper", "slice", "ascii"])
def test_fe03_mangled_tokens(fails, case):
    message, origin = fails("failures.py", {"case": case})
    assert "mangled token" in message
    assert origin["file"] == "failures.py"


@pytest.mark.parametrize(("case", "text"), [
    ("map-key", "cannot be a map key"),
    ("name", "cannot depend on a value known only at apply"),
    ("key", "cannot depend on a value known only at apply"),
])
def test_fe04_tokens_refused_outside_values(fails, case, text):
    message, _ = fails("failures.py", {"case": case})
    assert text in message


@pytest.mark.parametrize("case", ["bool", "eq", "len", "iter", "int"])
def test_fe05_unknown_outputs_cannot_be_inspected(fails, case):
    message, origin = fails("failures.py", {"case": case})
    assert "only known at apply" in message and "cel()" in message
    assert origin["file"] == "failures.py"


def test_fe05_known_outputs_can_be_inspected(run):
    nodes = by_address(run("failures.py", {"case": "known-ok"})["ir"])
    assert nodes["p"]["properties"]["Description"] == "abc"


# --------------------------------------------------------------------------- FE-06


@pytest.mark.parametrize(("case", "text"), [
    ("unknown-kwarg", "has no property 'nmae'; did you mean 'name'?"),
    ("missing-required", "missing required property 'port'"),
    ("enum", "must be one of"),
    ("pattern", "does not match"),
    ("read-only", "is read-only"),
    ("set", "unordered collection"),
])
def test_fe06_validation_at_construction(fails, case, text):
    message, origin = fails("failures.py", {"case": case})
    assert text in message
    assert origin["file"] == "failures.py"


def test_fe06_tokenized_strings_skip_pattern_checks(run, program_dir):
    (program_dir / "tok_pattern.py").write_text(
        "from buldoz.providers import fake\n"
        "src = fake.Tagged('src', name='src')\n"
        "fake.Tagged('t', name=f'{src.id}-x')\n"  # Name pattern is ^[a-z0-9-]{1,63}$: not checked on tokens
    )
    nodes = by_address(run("tok_pattern.py")["ir"])
    assert nodes["t"]["properties"]["Name"]["$t"] == "interp"


def test_fe06_pulumi_classic_alias_hint(fails, tmp_path):
    from buldoz_core.registry import Bundle, write_bundle

    fake = Bundle.open(FAKE_BUNDLE)
    entries = [copy.deepcopy(fake.entry(t)) for t in fake.types()]
    tagged = next(e for e in entries if e["type"] == "fake:Tagged")
    tagged["properties"].setdefault("/Name", {})["classic_aliases"] = ["bucket"]
    bundle = tmp_path / "bundle"
    write_bundle(bundle, ns="fake", version="test", entries=entries)
    (tmp_path / "prog").mkdir(exist_ok=True)
    message, _ = fails("failures.py", {"case": "unknown-kwarg"}, bundle=bundle)
    assert "nmae" in message
    prog = tmp_path / "classic.py"
    prog.write_text("from buldoz.providers import fake\nfake.Tagged('t', bucket='x')\n")
    with pytest.raises(adapter.SynthFailed) as excinfo:
        from .conftest import hello_for

        adapter.synth(str(prog), hello=hello_for(None, bundle), answers={}, lock_path=str(tmp_path / "l.lock"))
    messages = " ".join(log["message"] for log in excinfo.value.logs)
    assert "did you mean 'name'? (Pulumi-classic name)" in messages


# --------------------------------------------------------------------------- FE-07 / 08


def test_fe07_origin_through_helpers(run):
    node = by_address(run("origins.py")["ir"])["via-helpers"]
    assert node["origin"]["file"] == "helpers.py" and node["origin"]["line"] == 9
    assert [f["file"] for f in node["origin"]["stack"]] == ["origins.py", "helpers.py", "helpers.py"]


def test_fe08_declaration_order_does_not_matter(run):
    a, b = run("order_a.py")["ir"], run("order_b.py")["ir"]
    strip = lambda ir: {**semantic(ir), "resources": [  # noqa: E731
        {k: v for k, v in n.items() if k != "origin"} for n in ir["resources"]]}
    assert adapter.canonicalize(strip(a)) == adapter.canonicalize(strip(b))
    assert [r["address"] for r in a["resources"]] == ["a", "b", "c"]


# --------------------------------------------------------------------------- FE-09 / 10


def test_fe09_ownership_tags_refused(fails):
    message, _ = fails("failures.py", {"case": "buldoz-tag"})
    assert "ownership markers" in message


def test_fe09_default_tags_merged_resource_wins(run):
    nodes = by_address(run("options.py")["ir"])
    assert nodes["base"]["properties"]["Tags"] == [{"Key": "stage", "Value": "dev"}, {"Key": "team", "Value": "infra"}]
    assert nodes["tagged"]["properties"]["Tags"] == [{"Key": "stage", "Value": "dev"}, {"Key": "team", "Value": "app"}]


def test_fe10_several_providers_without_default(fails):
    message, _ = fails("two_providers.py", {"fake:region": None, "fake:account": None})
    assert "several fake providers" in message


def test_fe10_default_provider_from_config(run):
    ir = run("b1.py")["ir"]
    assert set(ir["backends"]) == {"fake.default"}
    assert ir["backends"]["fake.default"]["config"] == {"account": "000000000001", "partition": "fake",
                                                       "region": "eu-west-3"}


# --------------------------------------------------------------------------- FE-11 / 12


def test_fe11_only_used_entries_are_read(run):
    logs = run("lazy.py")["logs"]
    assert any(log["message"] == "entries-read: ['fake:Parent']" for log in logs)


def test_fe12_lookup_through_api_fills_lock_hash(run):
    answers = {"lookup": [{"kind": "lookup:fake.get_config", "args": {"env": "dev"}, "value": {"size": 3}}]}
    result = run("lookup_prog.py", answers=answers)
    assert by_address(result["ir"])["sized"]["properties"]["Size"] == 3
    assert result["ir"]["lock_hash"] == result["lock_hash"]  # engine cross-check passed too


def test_fe12_testing_synth_in_process(program_dir):
    from buldoz.testing import synth

    from .conftest import BASE_CONFIG

    ir = synth(program_dir / "b1.py", config=BASE_CONFIG, stack="demo", project="shop",
               registries={"fake": FAKE_BUNDLE})
    assert semantic(ir) == load_json(GOLDEN / "b1.ir.json")
    from buldoz.synth import RpcError

    with pytest.raises(RpcError) as excinfo:
        synth(program_dir / "lookup_prog.py", config=BASE_CONFIG, registries={"fake": FAKE_BUNDLE})
    assert excinfo.value.code == "LockMiss"
    lock = program_dir / "buldoz.lock"
    lock.write_text(json.dumps({"lock_version": 1, "entries": {"sha256:" + "1" * 64: {
        "kind": "lookup:fake.get_config", "args": {"env": "dev"}, "value": {"size": 9},
        "backend": {"kind": "fake"}, "resolved_at": "2026-12-05T00:00:00Z"}}}))
    ir = synth(program_dir / "lookup_prog.py", config=BASE_CONFIG, registries={"fake": FAKE_BUNDLE}, lock=lock)
    assert by_address(ir)["sized"]["properties"]["Size"] == 9


# --------------------------------------------------------------------------- FE-17 / 18


def test_fe17_resource_options_to_ir(run):
    nodes = by_address(run("options.py")["ir"])
    life = {a: n.get("lifecycle", {}) for a, n in nodes.items()}
    assert life["protect"] == {"protect": True}
    assert life["retain"] == {"retain_on_delete": True}
    assert life["ignore"] == {"ignore_changes": [["Size"], ["Tags", 0, "Value"]]}
    assert life["roc"] == {"replace_on_paths": [["Name"]]}
    assert life["trigger"] == {"replace_on": [{"$t": "ref", "address": "base", "path": ["Arn"]}]}
    assert life["dbr"] == {"create_before_destroy": False}
    assert life["deps"] == {"depends_on": ["base"]}
    assert life["timeouts"] == {"timeouts": {"create": "PT30M", "delete": "PT1H"}}
    assert nodes["aliased"]["aliases"] == [{"address": "old"}, {"address": "aliased", "stack": "legacy"},
                                           {"address": "raw/addr"}]
    assert nodes["imported"]["adopt"] == {"identifier": {"Name": "imported-bucket"}}
    assert nodes["secretout"]["sensitive_paths"] == [["Endpoint"]]
    assert nodes["keyed:eu-west-3a"]["backend"] == "fake.paris"
    assert all(n["backend"] == "fake.paris" for n in nodes.values())


@pytest.mark.parametrize(("case", "text"), [
    ("transformations", "no resource transformations"),
    ("deleted_with", "deleted_with is not supported"),
    ("version", "buldoz.toml"),
    ("credentials", "credentials are not part of the program"),
    ("dynamic", "write a project provider"),
    ("duplicate", "is declared twice"),
    ("bad-name", "invalid resource name"),
])
def test_fe18_unsupported_and_invalid(fails, case, text):
    message, _ = fails("failures.py", {"case": case})
    assert text in message


# --------------------------------------------------------------------------- FE-20


def test_fe20_config_stack_project(run):
    ir = run("config_prog.py")["ir"]
    desc = by_address(ir)["p"]["properties"]["Description"]
    assert desc == "shop/demo/dev/dflt/42/True/eu-west-3"
    assert ir["outputs"]["password"] == {"$t": "secret", "ref": "env:DB_PASSWORD"}


def test_programs_do_not_write_bytecode(run, program_dir):
    run("b1.py")
    assert not any(p.name == "__pycache__" for p in Path(program_dir).rglob("*"))
