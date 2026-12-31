"""`bdz import terraform` end to end (docs/plan/tf-import.md, decided
12-31): objects made in the fake cloud as Terraform would have, a
synthetic state naming them and the converter's address map; the import
writes the adoption file and the account key, `bdz plan --strict` holds
only adopts that match, `bdz apply` adopts them and the next plan is
empty. Nothing here reads the network but the fake."""

from __future__ import annotations

import json
from typing import Any

INSTANCE = {"partition": "fake", "account": "000000000001", "region": "eu-west-3"}
FAKE = 'provider["registry.opentofu.org/buldoz/fake"]'


def _objects(control) -> dict[str, dict[str, Any]]:
    return {name: control.control("create", instance=INSTANCE, type="fake:Tagged",
                                  properties={"Name": f"legacy-{name}", "Size": 3})
            for name in ("small", "large", "single")}


def _instance(obj: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"schema_version": 0, "sensitive_attributes": [], **extra,
            "attributes": {"Id": obj["identifier"]["Id"], "Name": obj["properties"]["Name"],
                           "Arn": obj["properties"]["Arn"], "Size": 3}}


def _state(objs: dict[str, dict[str, Any]], *, tainted: bool = False, extra: list | None = None) -> dict[str, Any]:
    return {"version": 4, "terraform_version": "1.9.8", "serial": 7, "lineage": "11111111-2222", "outputs": {},
            "resources": [
                {"mode": "data", "type": "fake_caller_identity", "name": "current", "provider": FAKE,
                 "instances": [{"schema_version": 0, "attributes": {"account": "000000000001", "partition": "fake"}}]},
                {"mode": "managed", "type": "fake_tagged", "name": "sized", "provider": FAKE, "each": "map",
                 "instances": [_instance(objs[k], index_key=k) for k in ("small", "large")]},
                {"mode": "managed", "type": "fake_tagged", "name": "single", "provider": FAKE,
                 "instances": [_instance(objs["single"], **({"status": "tainted"} if tainted else {}))]},
                *(extra or [])]}


MAP = {
    "address_map_version": 1, "source": {"root": ".", "sources_hash": "sha256:" + "0" * 64}, "stack": "demo",
    "accounts": {"fake.default": "default_account"},
    "entries": [
        {"tf": "data.fake_caller_identity.current", "skip": "data source"},
        {"tf": "fake_tagged.single", "nodes": [{"address": "single", "type": "fake:Tagged", "backend": "fake.default"}]},
        {"tf": "fake_tagged.sized[<k>]",
         "nodes": [{"address": "sized:<k>", "type": "fake:Tagged", "backend": "fake.default"}]},
    ],
}


def _setup(project, state: dict[str, Any], *, account: str = "") -> None:
    project.write_toml(entry="tf_import.py")
    toml = project.root / "buldoz.toml"
    toml.write_text(toml.read_text().replace("[config]\n", f'[config]\ndefault_account = "{account}"\n', 1))
    (project.root / "tf-address-map.json").write_text(json.dumps(MAP))
    (project.root / "terraform.tfstate").write_text(json.dumps(state))


def test_import_then_a_strict_plan_adopts_everything_unchanged(project, control):
    objs = _objects(control)
    _setup(project, _state(objs))
    dry = project.bdz("import", "terraform", "--state", "terraform.tfstate", "--dry-run")
    assert dry.code == 0, dry.stderr
    assert not (project.root / "tf-import").exists() and 'default_account = ""' in (project.root / "buldoz.toml").read_text()

    done = project.bdz("import", "terraform", "--state", "terraform.tfstate", "--json")
    assert done.code == 0, (done.stdout, done.stderr)
    report = done.event("import.report")
    assert report["summary"]["nodes"] == 3 and report["needs_human"] == []
    assert report["accounts"] == [{"key": "default_account", "backends": ["fake.default"], "outcome": "filled",
                                   "sources": ["data.fake_caller_identity.current"]}]
    adoption = json.loads((project.root / "tf-import" / "demo-dev.json").read_text())
    assert adoption["stack"] == "demo-dev" and adoption["source"]["serial"] == 7
    assert {a: e["identifier"] for a, e in adoption["adopt"].items()} == {
        "sized:small": {"Id": objs["small"]["identifier"]["Id"]},
        "sized:large": {"Id": objs["large"]["identifier"]["Id"]},
        "single": {"Id": objs["single"]["identifier"]["Id"]}}
    toml = (project.root / "buldoz.toml").read_text()
    assert 'adopt = "tf-import/{stack}.json"' in toml
    assert 'default_account = "000000000001"  # filled by bdz import terraform' in toml

    plan = project.bdz("plan", "--strict")
    assert plan.code == 0, (plan.stdout, plan.stderr)
    assert plan.stdout.count("the object matches the program") == 3, plan.stdout
    applied = project.bdz("apply", "--yes")
    assert applied.code == 0, (applied.stdout, applied.stderr)
    assert sorted(project.state()) == ["single", "sized:large", "sized:small"]
    again = project.bdz("plan", "--strict", "--detailed-exitcode", "--json")
    assert again.code == 0, (again.stdout, again.stderr)
    warnings = [w["message"] for w in again.event("plan")["summary"]["warnings"]]
    assert any("tf-import/demo-dev.json" in w and "can be deleted" in w for w in warnings), warnings
    # idempotent: the same state and map write the same file
    assert project.bdz("import", "terraform", "--state", "terraform.tfstate").code == 0
    assert json.loads((project.root / "tf-import" / "demo-dev.json").read_text()) == adoption


def test_an_object_that_differs_is_a_strict_finding(project, control):
    _setup(project, _state(_objects(control)), account="000000000001")
    assert project.bdz("import", "terraform", "--state", "terraform.tfstate").code == 0
    strict = project.bdz("plan", "--strict", "--json", "-c", "size=4")
    assert strict.code == 3
    kinds = {f["kind"] for f in strict.event("plan")["summary"]["strict_findings"]}
    assert kinds == {"adopt_differs"}


def test_a_file_the_program_contradicts_is_refused(project, control):
    objs = _objects(control)
    _setup(project, _state(objs), account="000000000001")
    assert project.bdz("import", "terraform", "--state", "terraform.tfstate").code == 0
    path = project.root / "tf-import" / "demo-dev.json"
    doc = json.loads(path.read_text())
    doc["adopt"]["gone"] = dict(doc["adopt"]["single"])
    path.write_text(json.dumps(doc))
    refused = project.bdz("plan")
    assert refused.code == 1 and "gone" in refused.stderr and "declares no resource" in refused.stderr, refused.stderr
    del doc["adopt"]["gone"]
    doc["adopt"]["single"]["type"] = "fake:Named"
    path.write_text(json.dumps(doc))
    refused = project.bdz("plan")
    assert refused.code == 1 and "fake:Named" in refused.stderr, refused.stderr


def test_tainted_objects_refuse_the_import(project, control):
    _setup(project, _state(_objects(control), tainted=True))
    refused = project.bdz("import", "terraform", "--state", "terraform.tfstate")
    assert refused.code == 1 and "tainted" in refused.stderr
    assert not (project.root / "tf-import").exists()
    assert "adopt =" not in (project.root / "buldoz.toml").read_text()


def test_needs_a_human_is_exit_3_with_the_file_written(project, control):
    other = {"mode": "managed", "type": "fake_named", "name": "stray", "provider": FAKE,
             "instances": [{"schema_version": 0, "attributes": {"Name": "stray", "Arn": "arn:x"},
                            "sensitive_attributes": [[{"type": "get_attr", "value": "Policy"}]]}]}
    _setup(project, _state(_objects(control), extra=[other]))
    done = project.bdz("import", "terraform", "--state", "terraform.tfstate")
    assert done.code == 3, (done.stdout, done.stderr)
    assert "not_covered: fake_named.stray" in done.stdout
    assert "Secrets read from plaintext state (1)" in done.stdout and "fake_named.stray: Policy" in done.stdout
    assert (project.root / "tf-import" / "demo-dev.json").is_file()


def test_fail_on_secrets_and_an_account_set_elsewhere(project, control):
    objs = _objects(control)
    secret = {"mode": "managed", "type": "fake_tagged", "name": "single", "provider": FAKE,
              "instances": [{**_instance(objs["single"]),
                             "sensitive_attributes": [[{"type": "get_attr", "value": "Name"}]]}]}
    state = _state(objs)
    state["resources"][2] = secret
    _setup(project, state, account="000000000001")
    assert project.bdz("import", "terraform", "--state", "terraform.tfstate").code == 0
    assert project.bdz("import", "terraform", "--state", "terraform.tfstate", "--fail-on-secrets").code == 3
    _setup(project, state, account="000000000009")
    (project.root / "tf-import" / "demo-dev.json").unlink()
    conflict = project.bdz("import", "terraform", "--state", "terraform.tfstate")
    assert conflict.code == 1 and "another account" in conflict.stderr
    assert "000000000001" not in conflict.stderr  # the account read is not printed
    assert not (project.root / "tf-import" / "demo-dev.json").exists()
