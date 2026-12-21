"""Function entries in bundles (20 § Function entry): refs vs type refs, the
schema's semantic rules, the lazy, verified loader."""

from __future__ import annotations

import json
from importlib import resources
from pathlib import Path

import pytest

from buldoz_core import canonicalize, digest
from buldoz_core.registry import Bundle, RegistryError, write_bundle
from buldoz_engine.function_entries import (
    function_entry,
    function_refs,
    function_rules,
    function_validator,
    is_function_ref,
    type_refs,
)

SPECS = Path(__file__).resolve().parents[3] / "docs" / "specs" / "m0"
CONCAT = {"function": "fake::concat", "summary": "Joins strings.",
          "params": [{"name": "separator", "schema": {"type": "string"}},
                     {"name": "parts", "schema": {"type": "string"}, "variadic": True}],
          "return": {"schema": {"type": "string"}}}


def test_packaged_schema_is_the_spec():
    packaged = resources.files("buldoz_engine").joinpath("schemas/function-entry.schema.json").read_bytes()
    assert packaged == (SPECS / "function-entry.schema.json").read_bytes()


def test_function_refs_are_told_from_type_refs_by_the_double_colon_after_the_namespace():
    keys = ["aws:AWS::S3::Bucket", "fake:Tagged", "tfaws:aws_s3_bucket", "aws::arn_parse", "buldoz::cidrsubnet@1"]
    assert [is_function_ref(k) for k in keys] == [False, False, False, True, True]
    assert type_refs(keys) == ["aws:AWS::S3::Bucket", "fake:Tagged", "tfaws:aws_s3_bucket"]
    assert function_refs(keys) == ["aws::arn_parse", "buldoz::cidrsubnet@1"]


@pytest.mark.parametrize("entry", [
    CONCAT,
    {"function": "buldoz::cidrsubnet@1", "params": [], "return": {"schema": {}}},
    {"function": "fake::coalesce", "params": [{"name": "v", "schema": {"type": ["string", "null"]}}],
     "return": {"schema": {"type": "object", "additionalProperties": {"type": "array", "items": {}}}}},
])
def test_valid_entries(entry):
    assert list(function_validator().iter_errors(entry)) == []
    assert function_rules(entry) == []


@pytest.mark.parametrize("entry", [
    {**CONCAT, "function": "fake:concat"},                       # a type ref
    {**CONCAT, "function": "fake::Concat"},                      # not snake_case
    {**CONCAT, "function": "fake::concat@v1"},                   # version: digits
    {**CONCAT, "normalize": ["trim@1"]},                         # a function has no object
    {**CONCAT, "params": [{"name": "x", "schema": {"type": "null"}}]},  # null only within a type array
    {**CONCAT, "params": [{"name": "x-y", "schema": {}}]},
    {k: v for k, v in CONCAT.items() if k != "return"},
])
def test_invalid_entries(entry):
    assert list(function_validator().iter_errors(entry)) != []


def test_semantic_rules():
    bad = {**CONCAT, "params": [{**CONCAT["params"][1]}, {**CONCAT["params"][0], "name": "parts"}]}
    rules = function_rules(bad, ns="other")
    assert [r for r, _, _ in rules] == ["function_signature", "function_signature", "namespace"]
    assert "variadic but not the last" in rules[0][1] and "two parameters named 'parts'" in rules[1][1]
    assert [r for r, _, _ in function_rules({**CONCAT, "function": "fake::concat@1"})] == ["function_version"]
    assert [r for r, _, _ in function_rules({**CONCAT, "function": "buldoz::concat"})] == ["function_version"]
    assert function_rules({**CONCAT, "function": "buldoz::concat@2"}, ns="buldoz") == []


def _bundle(tmp_path: Path, *entries: dict) -> Path:
    """A types-only bundle (buldoz-core's writer) with function entries added the 11 way."""
    write_bundle(tmp_path, ns="fake", version="0", entries=[])
    index = json.loads((tmp_path / "index.json").read_bytes())
    (tmp_path / "functions").mkdir()
    for entry in entries:
        data = canonicalize(entry)
        index[entry["function"]] = digest(entry)
        (tmp_path / "functions" / f"{digest(entry).split(':', 1)[1]}.json").write_bytes(data)
    (tmp_path / "index.json").write_bytes(canonicalize(index))
    manifest = json.loads((tmp_path / "manifest.json").read_bytes())
    manifest["root"] = digest(index)
    (tmp_path / "manifest.json").write_bytes(canonicalize(manifest))
    return tmp_path


def test_loader_is_lazy_verified_and_cached(tmp_path):
    reads: list[str] = []
    bundle = Bundle.open(_bundle(tmp_path, CONCAT), on_read=lambda p: reads.append(p.name))
    assert reads == ["manifest.json", "index.json"]  # opening reads no function entry
    assert function_entry(bundle, "fake::concat") == CONCAT
    assert function_entry(bundle, "fake::concat") == CONCAT
    assert reads[2:] == [f"{digest(CONCAT).split(':', 1)[1]}.json"]  # read once
    with pytest.raises(RegistryError) as err:
        function_entry(bundle, "fake::nope")
    assert err.value.diagnostics[0].code == "registry.unknown_function"
    with pytest.raises(RegistryError):
        function_entry(bundle, "fake:Tagged")  # a type ref is not a function, even if indexed


@pytest.mark.parametrize(("change", "code"), [
    ("delete", "registry.entry_missing"),
    ("tamper", "registry.entry_hash_mismatch"),
])
def test_loader_refuses_a_missing_or_tampered_entry(tmp_path, change, code):
    root = _bundle(tmp_path, CONCAT)
    file = root / "functions" / f"{digest(CONCAT).split(':', 1)[1]}.json"
    if change == "delete":
        file.unlink()
    else:
        file.write_bytes(canonicalize({**CONCAT, "summary": "changed"}))
    with pytest.raises(RegistryError) as err:
        function_entry(Bundle.open(root), "fake::concat")
    assert err.value.diagnostics[0].code == code


@pytest.mark.parametrize(("entry", "code"), [
    ({**CONCAT, "params": "nope"}, "registry.entry_invalid"),
    ({**CONCAT, "function": "fake::concat@1"}, "registry.entry_invalid"),  # rule 4
    ({**CONCAT, "function": "other::concat"}, "registry.entry_invalid"),   # rule 3: another namespace
])
def test_loader_validates_entries(tmp_path, entry, code):
    with pytest.raises(RegistryError) as err:
        function_entry(Bundle.open(_bundle(tmp_path, entry)), entry["function"])
    assert err.value.diagnostics[0].code == code


def test_loader_refuses_an_entry_indexed_under_another_ref(tmp_path):
    root = _bundle(tmp_path, CONCAT)
    index = json.loads((root / "index.json").read_bytes())
    index["fake::join"] = index.pop("fake::concat")
    (root / "index.json").write_bytes(canonicalize(index))
    manifest = json.loads((root / "manifest.json").read_bytes())
    (root / "manifest.json").write_bytes(canonicalize({**manifest, "root": digest(index)}))
    with pytest.raises(RegistryError) as err:
        function_entry(Bundle.open(root), "fake::join")
    assert err.value.diagnostics[0].code == "registry.entry_type_mismatch"
