"""CF-01: every machine-readable contract and example in docs/specs/m0 is
consistent (07-conformance.md § G). Hashes use the real JCS implementation."""

import json
import os
import re
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

import adapter
from conftest import FIXTURES, ROOT, SPECS, load_json

SCHEMAS = {
    name: load_json(SPECS / name)
    for name in ["ir.schema.json", "registry-entry.schema.json", "lock.schema.json", "plan.schema.json",
                 "permissions.schema.json", "function-entry.schema.json", "tfmap.schema.json",
                 "tf-address-map.schema.json", "adopt-file.schema.json"]
}
REGISTRY = Registry().with_resources(
    [(schema["$id"], Resource.from_contents(schema)) for schema in SCHEMAS.values()]
)


def jcs_hash(value) -> str:
    import hashlib

    return "sha256:" + hashlib.sha256(adapter.canonicalize(value)).hexdigest()


def validator(name: str) -> Draft202012Validator:
    return Draft202012Validator(SCHEMAS[name], registry=REGISTRY)


def errors(name: str, doc) -> list[str]:
    return [f"{list(e.absolute_path)}: {e.message[:160]}" for e in validator(name).iter_errors(doc)]


def test_ir01_doc_example_is_the_fixture_and_valid():
    """IR-01: every example in 01-ir.md validates (fixtures/ir/base/example.json
    is that example; the IR vectors themselves run in buldoz-python, on
    buldoz-core: its conformance/test_ir.py)."""
    md = (SPECS / "01-ir.md").read_text("utf-8")
    example = json.loads(re.search(r"## Example\n\n```json\n(.*?)```", md, re.DOTALL).group(1))
    assert example == load_json(FIXTURES / "ir" / "base" / "example.json")
    assert adapter.validate_ir(example) == []


@pytest.mark.parametrize("name", list(SCHEMAS))
def test_schema_is_valid_draft_2020_12(name):
    Draft202012Validator.check_schema(SCHEMAS[name])


def _markdown_files() -> list[Path]:
    return sorted(Path(d) / f for d, _, fs in os.walk(ROOT / "docs") for f in fs if f.endswith(".md"))


def _slug(heading: str) -> str:
    heading = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).strip().lower()
    return re.sub(r"[^\w\- ]", "", heading).replace(" ", "-")


def test_doc_links_and_anchors_resolve():
    anchors = {
        p.resolve(): {_slug(h) for h in re.findall(r"^#+ (.*)$", p.read_text("utf-8"), re.MULTILINE)}
        for p in _markdown_files()
    }
    broken = []
    for p in _markdown_files():
        for target in re.findall(r"\]\(([^)\s]+)\)", p.read_text("utf-8")):
            if target.startswith(("http://", "https://")):
                continue
            path, _, frag = target.partition("#")
            dest = (p.parent / path).resolve() if path else p.resolve()
            if not dest.exists() or (frag and dest.suffix == ".md" and frag not in anchors[dest]):
                broken.append(f"{p.relative_to(ROOT)} -> {target}")
    assert broken == []


def test_strict_json_blocks_parse():
    """```json blocks must parse (alone or as object members); ```jsonc may elide."""
    bad = []
    for p in _markdown_files():
        for block in re.findall(r"```json\n(.*?)```", p.read_text("utf-8"), re.DOTALL):
            text = block.strip()
            for candidate in (text, "{" + text + "}"):
                try:
                    json.loads(candidate)
                    break
                except ValueError:
                    pass
            else:
                bad.append(f"{p.relative_to(ROOT)}: {text[:60]!r}")
    assert bad == []


@pytest.mark.parametrize("path", sorted((SPECS / "examples").glob("registry-entry.*.json")), ids=lambda p: p.name)
def test_registry_entry_examples(path):
    assert errors("registry-entry.schema.json", load_json(path)) == []


def test_function_entry_example_is_20s_and_valid():
    """20 § Function entry: its example is examples/function-entry.cidrsubnet.json, and validates."""
    md = (SPECS / "20-provider-functions.md").read_text("utf-8")
    block = re.search(r"### Function entry \(registry\)\n.*?```jsonc\n(.*?)```", md, re.DOTALL).group(1)
    example = load_json(SPECS / "examples" / "function-entry.cidrsubnet.json")
    assert json.loads(block) == example
    assert errors("function-entry.schema.json", example) == []


@pytest.mark.parametrize("path", sorted((SPECS / "fake-functions").glob("*.json")), ids=lambda p: p.name)
def test_fake_function_entries(path):
    """The fake's function overlays are complete entries (20 § Conformance: the fake declares functions)."""
    entry = load_json(path)
    assert errors("function-entry.schema.json", entry) == []
    assert entry["function"] == f"fake::{path.stem}"


@pytest.mark.parametrize("path", sorted((SPECS / "builtin-functions").glob("*.json")), ids=lambda p: p.name)
def test_builtin_function_entries(path):
    """The built-in catalog's signatures (20 § Catalog) are complete entries, one per file, versioned."""
    entry = load_json(path)
    assert errors("function-entry.schema.json", entry) == []
    assert entry["function"] == f"buldoz::{path.stem}@1"


def _patched(doc, path: list, value):
    """A deep copy of ``doc`` with ``value`` at ``path`` (``...``: removed)."""
    out = json.loads(json.dumps(doc))
    node = out
    for key in path[:-1]:
        node = node[key]
    if value is ...:
        del node[path[-1]]
    else:
        node[path[-1]] = value
    return out


TFMAP_EXAMPLE = load_json(SPECS / "examples" / "tfmap.example.json")
ADDRESS_MAP_EXAMPLE = load_json(SPECS / "examples" / "tf-address-map.example.json")


def test_tfmap_example_and_the_fake_bundles_tfmap_are_valid():
    """11 § Terraform map: the example (every target kind, transform and
    structure) and the fake bundle's compiled tfmap.json validate."""
    assert errors("tfmap.schema.json", TFMAP_EXAMPLE) == []
    assert errors("tfmap.schema.json", load_json(SPECS / "fake-registry" / "tfmap.json")) == []


@pytest.mark.parametrize(("path", "value"), [
    (["tfmap_version"], 2),
    (["provider"], "registry.opentofu.org/hashicorp/aws"),
    (["types", "aws_sqs_queue", "attrs", "redrive_policy", "codec"], "gzip"),
    (["types", "aws_sqs_queue", "attrs", "visibility_timeout_seconds"],
     {"path": ["VisibilityTimeout"], "codec": "number_string", "unit": {"tf": "s", "native": "min"}}),
    (["types", "aws_sqs_queue", "attrs", "name"], {"path": ["QueueName"], "split": {"tf": "x", "args": {"a": "b"}}}),
    (["types", "aws_sqs_queue", "attrs", "name"], {"path": []}),
    (["types", "aws_sqs_queue", "attrs", "name.prefix-ok.x y"], {"path": ["QueueName"]}),
    (["types", "aws_sqs_queue", "import", "identifier", "QueueUrl"], "costs $5"),
    (["types", "aws_sqs_queue", "origin"], ...),
    (["types", "aws_sqs_queue", "description"], "a description: never in a tfmap"),
    (["types", "AWS_Queue"], {"target": {"type": "aws:AWS::SQS::Queue"}, "origin": "generated"}),
    (["types", "aws_acm_certificate_validation", "target"], {"mechanism": "settle"}),
    (["types", "aws_default_vpc", "target"], {"mechanism": "adopt_default"}),
    (["types", "aws_s3_bucket_versioning", "target", "parent_by"], ...),
    (["types", "aws_s3_bucket_versioning", "target", "method"], "versioning"),
    (["types", "aws_s3_bucket_versioning", "attrs", "versioning_configuration.mfa_delete", "value"], {"map": [["x"]]}),
    (["types", "aws_internet_gateway", "target", "extra", 0, "props"], ...),
    (["data_sources", "aws_caller_identity", "target", "backend", "account_id"], "zone"),
    (["data_sources", "aws_vpc", "target", "by"], {}),
    (["account_from"], {"attr": "arn"}),
    (["account_from", "attr"], "arn.inner"),
    (["account_from", "exclude"], "aws_cloudwatch_event_target"),
    (["account_from", "exclude"], ["aws_x", "aws_x"]),
])
def test_tfmap_schema_refuses(path, value):
    assert errors("tfmap.schema.json", _patched(TFMAP_EXAMPLE, path, value)) != []


def test_tf_address_map_example_is_valid():
    """tf-convert.md § Format: every entry kind (nodes, patterns, slugged
    keys, extra parts, folded property, moved resource and module, skips)."""
    assert errors("tf-address-map.schema.json", ADDRESS_MAP_EXAMPLE) == []


@pytest.mark.parametrize(("path", "value"), [
    (["address_map_version"], 2),
    (["stack"], ...),
    (["stack"], "a/b"),
    (["source", "sources_hash"], "md5:0"),
    (["tfmaps", "AWS"], "sha256:" + "0" * 64),
    (["entries", 1, "skip"], "and nodes"),
    (["entries", 1, "nodes"], []),
    (["entries", 1, "tf"], "aws_iam_role"),
    (["entries", 1, "tf"], "aws_iam_role.worker[a]"),
    (["entries", 1, "tf"], "module.worker"),
    (["entries", 1, "nodes", 0, "address"], "worker[0]"),
    (["entries", 1, "nodes", 0, "address"], "worker:<K>"),
    (["entries", 1, "nodes", 0, "backend"], "AWS.default"),
    (["entries", 1, "nodes", 0, "part"], "main"),
    (["entries", 1, "nodes", 0, "region"], "eu-west-3"),
    (["entries", 2, "key"], "hash"),
    (["entries", 3, "property_of", "path"], []),
    (["entries", 5, "skip"], ""),
    (["state", "backend"], "gcs"),
    (["state"], {"backend": "s3", "bucket": "b"}),
    (["state"], {"backend": "local", "bucket": "b"}),
    (["accounts", "AWS.x"], "x_account"),
    (["accounts", "aws.audit"], "audit account"),
])
def test_tf_address_map_schema_refuses(path, value):
    assert errors("tf-address-map.schema.json", _patched(ADDRESS_MAP_EXAMPLE, path, value)) != []


ADOPT_FILE_EXAMPLE = load_json(SPECS / "examples" / "adopt-file.example.json")


def test_adopt_file_example_is_valid():
    """tf-import.md § The adoption file."""
    assert errors("adopt-file.schema.json", ADOPT_FILE_EXAMPLE) == []


@pytest.mark.parametrize(("path", "value"), [
    (["adopt_file_version"], 2),
    (["source", "kind"], "pulumi"),
    (["adopt", "jobs", "identifier"], {}),
    (["adopt", "jobs", "backend"], ...),
    (["adopt", "jobs", "properties"], {"QueueName": "jobs"}),
    (["adopt", "jobs[0]"], {"type": "aws:AWS::SQS::Queue", "backend": "aws.default", "identifier": {"a": 1}}),
])
def test_adopt_file_schema_refuses(path, value):
    assert errors("adopt-file.schema.json", _patched(ADOPT_FILE_EXAMPLE, path, value)) != []


def test_lock_example_and_key_derivation():
    lock = load_json(SPECS / "examples" / "buldoz.lock.example.json")
    assert errors("lock.schema.json", lock) == []
    for key, entry in lock["entries"].items():
        source_hash = (entry.get("source") or {}).get("hash")
        assert key == jcs_hash([entry["kind"], entry.get("backend"), entry.get("args"), source_hash]), key


def test_plan_example_and_embedded_entries():
    plan = load_json(SPECS / "examples" / "plan.example.json")
    assert errors("plan.schema.json", plan) == []
    for type_name, embedded in plan.get("registry", {}).items():
        assert embedded["entry_hash"] == jcs_hash(embedded["entry"]), type_name


class TestFakeRegistryBundle:
    root = SPECS / "fake-registry"

    def test_root_and_entry_hashes(self):
        raw_index = (self.root / "index.json").read_bytes()
        index = json.loads(raw_index)
        assert adapter.canonicalize(index) == raw_index.rstrip(b"\n"), "index.json must be stored as JCS bytes"
        manifest = load_json(self.root / "manifest.json")
        assert manifest["root"] == jcs_hash(index)
        types = {k: v for k, v in index.items() if not k.partition(":")[2].startswith(":")}
        assert types, "empty bundle"
        for type_name, entry_hash in types.items():
            entry = load_json(self.root / "types" / (entry_hash.split(":", 1)[1] + ".json"))
            assert jcs_hash(entry) == entry_hash, type_name
            assert errors("registry-entry.schema.json", entry) == [], type_name
        # 20 (FN5): the fake's declared functions are in the bundle, as the overlays give them
        functions = {k: v for k, v in index.items() if k.partition(":")[2].startswith(":")}
        assert sorted(functions) == sorted(f"fake::{p.stem}" for p in (SPECS / "fake-functions").glob("*.json"))
        for ref, entry_hash in functions.items():
            entry = load_json(self.root / "functions" / (entry_hash.split(":", 1)[1] + ".json"))
            assert jcs_hash(entry) == entry_hash, ref
            assert entry == load_json(SPECS / "fake-functions" / f"{ref.split('::')[1]}.json"), ref
            assert errors("function-entry.schema.json", entry) == [], ref

    def test_manifest_file_hashes(self):
        import hashlib

        manifest = load_json(self.root / "manifest.json")
        for rel, expected in manifest.get("files", {}).items():
            data = (self.root / rel).read_bytes()
            raw = "sha256:" + hashlib.sha256(data).hexdigest()
            assert expected in (raw, jcs_hash(json.loads(data))), rel

    def test_every_referenced_normalizer_has_vectors(self):
        vectors = load_json(self.root / "normalizers" / "vectors.json")["normalizers"]
        index = json.loads((self.root / "index.json").read_text("utf-8"))
        missing = set()
        for type_name, entry_hash in index.items():
            if type_name.partition(":")[2].startswith(":"):  # a function (20): no normalizers
                continue
            entry = load_json(self.root / "types" / (entry_hash.split(":", 1)[1] + ".json"))
            for meta in entry.get("properties", {}).values():
                for ref in meta.get("normalize", []):
                    if isinstance(ref, str) and ref not in vectors:
                        missing.add(ref)
        assert missing == set()


def test_extension_proto_compiles(tmp_path):
    grpc_tools = pytest.importorskip("grpc_tools")
    from grpc_tools import protoc

    proto_root = SPECS / "proto"
    rc = protoc.main(
        [
            "protoc",
            f"-I{proto_root}",
            f"-I{Path(grpc_tools.__file__).parent / '_proto'}",
            f"--python_out={tmp_path}",
            str(proto_root / "buldoz" / "v1" / "extension.proto"),
        ]
    )
    assert rc == 0
