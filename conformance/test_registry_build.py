"""RG-02 (overlay override rules) and RG-01 for built bundles
(07-conformance.md § Registry), through the registry build tool
(11 § Layers, § Overlay files). Layers are directories of overlay files;
the generated layer is the vendored CloudFormation schemas
(registry/upstream/cloudformation)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml

import adapter
from conftest import SPECS, load_json

REPO = SPECS.parent.parent.parent
CFN = REPO / "registry" / "upstream" / "cloudformation"
FAKE = SPECS / "fake-registry"
ROLE = "aws:AWS::IAM::Role"


def _cfn(tmp_path: Path, *files: str) -> Path:
    out = tmp_path / "cfn"
    out.mkdir()
    for name in files:
        shutil.copy(CFN / name, out / name)
    return out


def _layer(tmp_path: Path, name: str, overlays: dict[str, dict], vectors: dict | None = None) -> Path:
    out = tmp_path / name
    for rel, doc in overlays.items():
        file = out / rel
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(yaml.safe_dump(doc, sort_keys=False))
    if vectors is not None:
        (out / "normalizers").mkdir(parents=True, exist_ok=True)
        (out / "normalizers" / "vectors.yaml").write_text(yaml.safe_dump({"normalizers": vectors}))
    out.mkdir(exist_ok=True)
    return out


def _build(tmp_path: Path, layers: list[tuple[str, Path]], out: str = "bundle") -> str:
    return adapter.registry_build([(n, str(d)) for n, d in layers], ns="aws", version="2026.12.1",
                                  out_dir=str(tmp_path / out))


GLOBAL_IDENTITY = {"primary": [["RoleName"]], "location": "global", "assigned": "derived",
                   "natural_key": [["RoleName"]]}


def test_rg02_top_level_field_set_twice_without_override_is_refused(tmp_path):
    cfn = _cfn(tmp_path, "aws-iam-role.json")
    curated = _layer(tmp_path, "curated", {"aws/AWS/IAM/Role.yaml": {"type": ROLE, "identity": GLOBAL_IDENTITY}})
    with pytest.raises(adapter.RegistryBuildFailed) as err:
        _build(tmp_path, [("generated:cfn", cfn), ("curated", curated)])
    assert err.value.codes == ["registry.build.override_required"]
    assert "/identity" in err.value.messages[0] and "generated" in err.value.messages[0]


def test_rg02_override_with_the_current_base_builds_and_records_provenance(tmp_path):
    cfn = _cfn(tmp_path, "aws-iam-role.json")
    base = adapter.registry_base([("generated:cfn", str(cfn))], ns="aws", type_name=ROLE, point="identity")
    curated = _layer(tmp_path, "curated", {"aws/AWS/IAM/Role.yaml": {
        "type": ROLE, "identity": GLOBAL_IDENTITY,
        "overrides": {"identity": {"base": base, "reason": "IAM is a global service"}}}})
    root = _build(tmp_path, [("generated:cfn", cfn), ("curated", curated)])
    bundle = adapter.open_bundle(str(tmp_path / "bundle"), expected_root=root)
    assert bundle.entry(ROLE)["identity"]["location"] == "global"
    provenance = load_json(tmp_path / "bundle" / "provenance.json")["entries"][ROLE]
    assert provenance["/identity"] == {"layer": "curated", "source": "aws/AWS/IAM/Role.yaml"}
    assert provenance["/schema"] == {"layer": "generated", "source": "cfn/aws-iam-role.json"}
    manifest = load_json(tmp_path / "bundle" / "manifest.json")
    assert [layer["layer"] for layer in manifest["layers"]] == ["generated", "curated"]


def test_rg02_stale_base_after_an_upstream_change_names_the_field(tmp_path):
    cfn = _cfn(tmp_path, "aws-iam-role.json")
    base = adapter.registry_base([("generated:cfn", str(cfn))], ns="aws", type_name=ROLE, point="identity")
    curated = _layer(tmp_path, "curated", {"aws/AWS/IAM/Role.yaml": {
        "type": ROLE, "identity": GLOBAL_IDENTITY,
        "overrides": {"identity": {"base": base, "reason": "IAM is a global service"}}}})
    # upstream changes the primary identifier: the override must be looked at again
    doc = json.loads((cfn / "aws-iam-role.json").read_text())
    doc["primaryIdentifier"] = ["/properties/Arn"]
    (cfn / "aws-iam-role.json").write_text(json.dumps(doc))
    with pytest.raises(adapter.RegistryBuildFailed) as err:
        _build(tmp_path, [("generated:cfn", cfn), ("curated", curated)])
    assert err.value.codes == ["registry.build.stale_override"]
    assert "/identity" in err.value.messages[0]


def test_rg02_property_block_override_inline_and_removal_with_null(tmp_path):
    cfn = _cfn(tmp_path, "aws-iam-role.json")
    layers = [("generated:cfn", str(cfn))]
    base = adapter.registry_base(layers, ns="aws", type_name=ROLE, point="properties/Path")
    assert base is not None  # the generated layer moved CFN's default "/" here
    vectors = {"trim@1": [{"input": " / ", "output": "/"}]}

    no_override = _layer(tmp_path, "c1", {"Role.yaml": {
        "type": ROLE, "properties": {"Path": {"default": "/", "normalize": ["trim@1"]}}}}, vectors)
    with pytest.raises(adapter.RegistryBuildFailed) as err:
        _build(tmp_path, [("generated:cfn", cfn), ("curated", no_override)])
    assert err.value.codes == ["registry.build.override_required"]
    assert "/properties/~1Path" in err.value.messages[0]

    inline = _layer(tmp_path, "c2", {"Role.yaml": {"type": ROLE, "properties": {"Path": {
        "default": "/", "normalize": ["trim@1"], "override": {"base": base, "reason": "heredoc paths"}}}}}, vectors)
    _build(tmp_path, [("generated:cfn", cfn), ("curated", inline)], out="b2")
    assert adapter.open_bundle(str(tmp_path / "b2")).entry(ROLE)["properties"]["/Path"] == {
        "default": "/", "normalize": ["trim@1"]}

    removal = _layer(tmp_path, "c3", {"Role.yaml": {"type": ROLE, "properties": {"Path": None},
                                                    "overrides": {"properties/Path": {"base": base,
                                                                                      "reason": "no default"}}}})
    _build(tmp_path, [("generated:cfn", cfn), ("curated", removal)], out="b3")
    assert "/Path" not in (adapter.open_bundle(str(tmp_path / "b3")).entry(ROLE).get("properties") or {})


def test_rg02_override_of_a_field_no_lower_layer_sets_is_refused(tmp_path):
    cfn = _cfn(tmp_path, "aws-iam-role.json")
    curated = _layer(tmp_path, "curated", {"Role.yaml": {
        "type": ROLE, "timeouts": {"create": "PT2M"},
        "overrides": {"timeouts": {"base": "sha256:" + "0" * 64, "reason": "x"}}}})
    with pytest.raises(adapter.RegistryBuildFailed) as err:
        _build(tmp_path, [("generated:cfn", cfn), ("curated", curated)])
    assert err.value.codes == ["registry.build.stale_override"]


def test_rg01_built_bundles_are_deterministic(tmp_path):
    cfn = _cfn(tmp_path, "aws-iam-role.json", "aws-sqs-queue.json")
    root_a = _build(tmp_path, [("generated:cfn", cfn)], out="a")
    root_b = _build(tmp_path, [("generated:cfn", cfn)], out="b")
    assert root_a == root_b
    for f in (tmp_path / "a").rglob("*.json"):
        assert f.read_bytes() == (tmp_path / "b" / f.relative_to(tmp_path / "a")).read_bytes()


def test_fake_bundle_rebuilt_from_a_curated_layer_has_the_fixture_root(tmp_path):
    """The hand-written fixture satisfies every build rule: rebuilding it from
    its own entries as one curated layer, and the fake's declared functions
    as another (20, FN5), gives the same root."""
    index = load_json(FAKE / "index.json")
    overlays = {f"{t.split(':')[1]}.json": load_json(FAKE / "types" / (h.split(":", 1)[1] + ".json"))
                for t, h in index.items() if not t.partition(":")[2].startswith(":")}
    layer = tmp_path / "curated"
    for rel, doc in overlays.items():
        (layer / rel).parent.mkdir(parents=True, exist_ok=True)
        (layer / rel).write_text(json.dumps(doc))
    (layer / "normalizers").mkdir()
    shutil.copy(FAKE / "normalizers" / "vectors.json", layer / "normalizers" / "vectors.json")
    # the fake's declared functions (20, FN5) are the second curated layer
    root = adapter.registry_build([("curated", str(layer)), ("curated", str(SPECS / "fake-functions"))], ns="fake",
                                  version="2026.12.0", out_dir=str(tmp_path / "bundle"))
    assert root == load_json(FAKE / "manifest.json")["root"]


def test_a_plain_aws_kind_synthesizes_with_partition_aws(tmp_path):
    """#40: a bundle generated from a recording of hashicorp/aws (here the
    recorded random provider under that address, namespace `tfaws`) names
    `backend_defaults: {partition: aws}`; synth gives the tfaws backend
    `partition: aws` — it was the namespace, `tfaws`."""
    from buldoz_registry.build import build, tfplugin_layer
    from buldoz_registry.tfplugin import load_recording, write_recording

    recording = tmp_path / "aws.json"
    write_recording(recording, {**load_recording(REPO / "registry" / "upstream" / "tfplugin" /
                                                 "hashicorp-random-3.6.3.json"),
                                "provider": "registry.opentofu.org/hashicorp/aws"})
    bundle = tmp_path / "tfaws"
    result = build([tfplugin_layer(recording, ns="tfaws")], ns="tfaws", version="6.75.0", out_dir=bundle)
    program = tmp_path / "main.py"
    program.write_text(
        "from buldoz import ResourceOptions\nfrom buldoz.providers import tfaws\n"
        'sandbox = tfaws.Provider("sandbox", region="eu-west-1", allowed_account_ids=["992382842455"])\n'
        'tfaws.random_id("suffix", byte_length=4, opts=ResourceOptions(provider=sandbox))\n')
    hello = {"stack": "demo", "project": "demo", "backends": {}, "config": {},
             "registries": {"tfaws": {"root": result.root, "path": str(bundle)}}}
    out = adapter.synth(str(program), hello=hello, answers={}, lock_path=str(tmp_path / "buldoz.lock"))
    assert out["ir"]["backends"]["tfaws.sandbox"]["config"] == {
        "partition": "aws", "account": "992382842455", "region": "eu-west-1"}
