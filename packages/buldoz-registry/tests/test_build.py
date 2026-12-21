"""Registry build tool: semantic rules, names, CloudFormation import, CLI."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from buldoz_core.registry import Bundle
from buldoz_registry import (
    BuildError,
    build,
    cfn_layer,
    cfn_overlay,
    layer_from_docs,
    schema_paths,
    snake_case,
)
from buldoz_registry.__main__ import main

REPO = Path(__file__).resolve().parents[3]
FAKE = REPO / "docs" / "specs" / "m0" / "fake-registry"
CFN = REPO / "registry" / "upstream" / "cloudformation"
VECTORS = json.loads((FAKE / "normalizers" / "vectors.json").read_text())


def _fake() -> dict[str, dict]:
    bundle = Bundle.open(FAKE)
    return {t: copy.deepcopy(bundle.entry(t)) for t in bundle.types()}


def _codes(entries: dict[str, dict], vectors=VECTORS) -> list[str]:
    layer = layer_from_docs("curated", [(e, f"{t}.json") for t, e in entries.items()], vectors)
    with pytest.raises(BuildError) as err:
        build([layer], ns="fake", version="0")
    return sorted({d.code for d in err.value.diagnostics})


@pytest.mark.parametrize("name,expected", [
    ("QueueName", "queue_name"), ("VpcId", "vpc_id"), ("SSEAlgorithm", "sse_algorithm"),
    ("KeyId", "key_id"), ("deadLetterTargetArn", "dead_letter_target_arn"), ("Arn", "arn"), ("3Thing", "x_3_thing"),
    # acronyms and digits: unchanged by the plural / mixed-case rules
    ("S3Key", "s3_key"), ("KMSKeyId", "kms_key_id"), ("HTTPSRedirect", "https_redirect"), ("ARN", "arn"),
    ("IsACLEnabled", "is_acl_enabled"), ("ExportToCSVOption", "export_to_csv_option"), ("ToS3", "to_s3"),
    ("TransitionToIA", "transition_to_ia"), ("UserIdCount", "user_id_count"), ("IpV6Address", "ip_v6_address"),
    ("Ec2InstanceId", "ec2_instance_id"), ("SupportsClassB", "supports_class_b"),
    # plural acronyms: an uppercase run + "s" ending a word
    ("NotificationARNs", "notification_arns"), ("ARNs", "arns"), ("VPCs", "vpcs"), ("AllowedAllVPCs", "allowed_all_vpcs"),
    ("CNAMEs", "cnames"), ("CallbackURLs", "callback_urls"), ("SecurityGroupsIDs", "security_groups_ids"),
    ("IDs", "ids"), ("SizeInGBs", "size_in_gbs"), ("StorageInTBsLowest", "storage_in_tbs_lowest"),
    ("PreferredCacheClusterAZs", "preferred_cache_cluster_azs"),
    # versioned acronyms and the mixed-case words
    ("IPv6", "ipv6"), ("IPv6CidrBlock", "ipv6_cidr_block"), ("PrivateIPv4Address", "private_ipv4_address"),
    ("DynamoDBv2", "dynamo_dbv2"), ("DDoS", "ddos"), ("AntiDDoSRuleSet", "anti_ddos_rule_set"),
    ("IdCInstanceArn", "idc_instance_arn"), ("IdC", "idc"), ("EnableIoTLogging", "enable_iot_logging"),
    ("OAuth2Credentials", "oauth2_credentials"), ("AllowedOAuthScopes", "allowed_oauth_scopes"), ("ETag", "etag"),
    ("FSxLustreConfig", "fsx_lustre_config"), ("MemoryGiBPerVCpu", "memory_gib_per_vcpu"), ("vCpu", "vcpu"),
    ("GcpMySQLSettings", "gcp_mysql_settings"), ("QnAIntentConfiguration", "qna_intent_configuration"),
])
def test_snake_case(name, expected):
    assert snake_case(name) == expected


def test_schema_paths_follow_refs_and_list_items_and_stop_on_recursion():
    schema = {"type": "object", "properties": {
        "Tags": {"type": "array", "items": {"$ref": "#/definitions/Tag"}},
        "Node": {"$ref": "#/definitions/Node"}},
        "definitions": {"Tag": {"type": "object", "properties": {"Key": {}, "Value": {}}},
                        "Node": {"type": "object", "properties": {"Child": {"$ref": "#/definitions/Node"}}}}}
    assert schema_paths(schema) == [("Tags",), ("Tags", "*", "Key"), ("Tags", "*", "Value"), ("Node",),
                                    ("Node", "Child")]


@pytest.mark.parametrize("mutate,code", [
    (lambda e: e["fake:Tagged"]["create_only"].append(["Nope"]), "registry.build.unknown_path"),
    (lambda e: e["fake:Tagged"]["create_only"].append(["Arn"]), "registry.build.read_only_overlap"),
    (lambda e: e["fake:Composite"]["composite"]["steps"][1]["covers"].append(["Versioning"]),
     "registry.build.composite_coverage"),
    (lambda e: e["fake:Parent"]["collections"]["rules"].update(mode="additive"), "registry.build.collection_mismatch"),
    (lambda e: e["fake:Named"]["identity"].pop("natural_key"), "registry.build.natural_key_missing"),
    (lambda e: e["fake:Tagged"]["properties"]["/Mode"].update(
        autoname={"charset": "[a-z]", "case": "lower", "max_len": 8, "suffix_len": 4}), "registry.build.autoname"),
    (lambda e: e["fake:Tagged"]["properties"]["/Mode"].update(normalize=["nope@1"]),
     "registry.build.unknown_normalizer"),
    (lambda e: e["fake:Tagged"]["properties"]["/Size"].update(normalize=["trim@1"]), "registry.build.missing_vectors"),
    (lambda e: e["fake:Named"]["derive"].update(Name={"cel": "'x'"}), "registry.build.derive_not_read_only"),
    (lambda e: e["fake:Tagged"]["names"].update({"/Labels": "mode"}), "registry.build.name_collision"),
    (lambda e: e["fake:Tagged"]["names"].update({"/Ghost": "ghost"}), "registry.build.unknown_path"),
    (lambda e: e["fake:Tagged"].update(identity={"primary": []}), "registry.entry_invalid"),
    (lambda e: e["fake:Composite"]["methods"].update({"/Versioning": "versioning"}), "registry.build.unknown_method"),
    (lambda e: e["fake:Composite"]["methods"].update({"/Tags": "tag"}), "registry.build.unknown_method"),
    (lambda e: e["fake:Composite"]["methods"].update({"/CorsRules": "lifecycle_rule"}),
     "registry.build.method_collision"),
])
def test_each_semantic_rule_is_enforced(mutate, code):
    entries = _fake()
    mutate(entries)
    assert code in _codes(entries)


def test_vector_that_the_engine_does_not_reproduce_is_refused():
    vectors = copy.deepcopy(VECTORS)
    vectors["normalizers"]["cidr@1"].append({"input": "10.0.0.1/24", "output": "10.0.0.1/24"})
    assert _codes(_fake(), vectors) == ["registry.build.vector_failed"]


def test_layer_order_and_duplicate_overlays():
    entry = _fake()["fake:Opaque"]
    curated = layer_from_docs("curated", [(entry, "a.json")], VECTORS)
    generated = layer_from_docs("generated", [(entry, "b.json")])
    with pytest.raises(BuildError) as err:
        build([curated, generated], ns="fake", version="0")
    assert "registry.build.layer_order" in {d.code for d in err.value.diagnostics}
    twice = layer_from_docs("curated", [(entry, "a.json"), (entry, "b.json")])
    with pytest.raises(BuildError) as err:
        build([twice], ns="fake", version="0")
    assert {d.code for d in err.value.diagnostics} == {"registry.build.duplicate_overlay"}


def test_names_are_derived_and_layers_only_list_exceptions():
    entries = _fake()
    entries["fake:Composite"]["names"] = {"/Encryption/KeyId": "kms_key"}
    layer = layer_from_docs("curated", [(e, f"{t}.json") for t, e in entries.items()], VECTORS)
    result = build([layer], ns="fake", version="0")
    names = result.entries["fake:Composite"]["names"]
    assert names["/Encryption/KeyId"] == "kms_key" and names["/Tags/*/Value"] == "value"


def test_methods_are_derived_and_layers_only_list_exceptions():
    """12 § A9: set_ for top-level objects, add_ for lists (top level or one
    level down in such an object); read-only paths and tags get none."""
    entries = _fake()
    entries["fake:Composite"]["methods"] = {"/LifecycleConfiguration/Rules": "lifecycle_rule", "/Encryption": None}
    for e in entries.values():
        if e["type"] != "fake:Composite":
            e.pop("methods", None)
    layer = layer_from_docs("curated", [(e, f"{t}.json") for t, e in entries.items()], VECTORS)
    result = build([layer], ns="fake", version="0")
    assert result.entries["fake:Composite"]["methods"] == {
        "/CorsRules": "cors_rule", "/LifecycleConfiguration": "lifecycle_configuration",
        "/LifecycleConfiguration/Rules": "lifecycle_rule",
        "/PublicAccessBlockConfiguration": "public_access_block_configuration"}
    assert result.entries["fake:Tagged"]["methods"] == {"/Labels": "label"}  # Tags: the ownership tag property
    assert "methods" not in result.entries["fake:Opaque"]


def test_derived_methods_that_collide_are_left_out():
    entries = {"fake:Single": _fake()["fake:Single"]}
    schema = entries["fake:Single"]["schema"]["properties"]
    schema["AB"] = {"type": "object", "properties": {"Items": {"type": "array", "items": {"type": "string"}}}}
    schema["ABItems"] = {"type": "array", "items": {"type": "string"}}
    schema["Rules"] = {"type": "array", "items": {"type": "string"}}
    schema["AddRule"] = {"type": "string"}
    layer = layer_from_docs("curated", [(entries["fake:Single"], "s.json")], VECTORS)
    methods = build([layer], ns="fake", version="0").entries["fake:Single"].get("methods", {})
    # a_b_item twice, and add_rule is the property name of AddRule: left out
    assert methods == {"/AB": "ab"}


@pytest.mark.parametrize("name,expected", [
    ("rules", "rule"), ("policies", "policy"), ("addresses", "address"), ("statuses", "status"),
    ("ingress", "ingress"), ("status", "status"), ("analysis", "analysis"), ("cors_rules", "cors_rule"),
    ("matches", "match"), ("boxes", "box"), ("access", "access"), ("meshes", "mesh"), ("prefixes", "prefix"),
    ("categories", "category"), ("ties", "tie"), ("buses", "bus"), ("uses", "use"), ("causes", "cause"),
    ("warehouses", "warehouse"), ("responses", "response"), ("licenses", "license"), ("databases", "database"),
    ("analyses", "analysis"), ("bases", "base"), ("sizes", "size"), ("schemas", "schema"), ("data", "data"),
    # irregular and kept words, by table
    ("aliases", "alias"), ("distribution_config_aliases", "distribution_config_alias"), ("criteria", "criterion"),
    ("match_criteria", "match_criterion"), ("lenses", "lens"), ("children", "child"), ("indices", "index"),
    ("axes", "axis"), ("caches", "cache"), ("cookies", "cookie"), ("country_rule_set_sms", "country_rule_set_sms"),
    ("dns", "dns"), ("chatbot_sns", "chatbot_sns"), ("ddos", "ddos"), ("series", "series"), ("alias", "alias"),
    # plural acronyms, one word since snake_case's rule
    ("notification_arns", "notification_arn"), ("vpcs", "vpc"), ("cnames", "cname"), ("callback_urls", "callback_url"),
    ("ids", "id"), ("ips", "ip"),
])
def test_singular(name, expected):
    from buldoz_registry.methods import singular

    assert singular(name) == expected


def test_cfn_overlay_maps_identity_tagging_defaults_and_handlers():
    sqs, notes = cfn_overlay(json.loads((CFN / "aws-sqs-queue.json").read_text()))
    assert notes == []
    assert sqs["type"] == "aws:AWS::SQS::Queue"
    assert sqs["identity"] == {"primary": [["QueueUrl"]], "location": "regional", "assigned": "provider"}
    assert sqs["create_only"] == [["FifoQueue"], ["QueueName"]]
    assert sqs["ownership"] == {"strategy": "tags", "tag_property": ["Tags"], "tag_format": "list_kv",
                                "tag_on_create": True, "tag_api": "separate", "idempotency": "none"}
    assert sqs["observe"]["list_operation"] == "sqs:ListQueues"
    assert sqs["api_calls"]["create"][0] == "sqs:CreateQueue"
    role, _ = cfn_overlay(json.loads((CFN / "aws-iam-role.json").read_text()))
    assert role["identity"]["assigned"] == "derived" and role["identity"]["natural_key"] == [["RoleName"]]
    assert role["properties"]["/Path"] == {"default": "/"}
    assert "default" not in json.dumps(role["schema"])
    ingress, _ = cfn_overlay(json.loads((CFN / "aws-ec2-securitygroupingress.json").read_text()))
    assert ingress["ownership"]["strategy"] == "state_only"


def test_every_vendored_cfn_schema_builds_into_a_valid_bundle(tmp_path):
    result = build([cfn_layer(CFN)], ns="aws", version="0", out_dir=tmp_path)
    bundle = Bundle.open(tmp_path, expected_root=result.root)
    assert len(bundle.types()) == 7
    for type_name in bundle.types():
        assert bundle.entry(type_name)["names"]


def test_vendored_schemas_match_sources():
    import hashlib

    sources = json.loads((CFN / "SOURCES.json").read_text())
    for name, meta in sources["files"].items():
        assert hashlib.sha256((CFN / name).read_bytes()).hexdigest() == meta["sha256"]


def test_cli_build_base_and_failure(tmp_path, capsys):
    assert main(["build", "--ns", "aws", "--version", "0", "--out", str(tmp_path / "b"), f"generated:cfn:{CFN}"]) == 0
    root = capsys.readouterr().out.strip()
    assert Bundle.open(tmp_path / "b").root == root
    assert main(["base", "--type", "aws:AWS::IAM::Role", "--point", "identity", f"generated:cfn:{CFN}"]) == 0
    assert capsys.readouterr().out.startswith("sha256:")
    bad = tmp_path / "curated"
    bad.mkdir()
    (bad / "Role.yaml").write_text("type: aws:AWS::IAM::Role\ntimeouts: {create: PT1M}\nidentity: {primary: [[RoleName]]}\n")
    assert main(["build", "--ns", "aws", "--version", "0", "--out", str(tmp_path / "c"), f"generated:cfn:{CFN}",
                 f"curated:{bad}"]) == 1
    assert "registry.build.override_required" in capsys.readouterr().err


def test_cloudformation_bundles_default_the_partition_to_aws(tmp_path):
    """#40, 11 § Build output: the generated layer from CloudFormation schemas
    carries `backend_defaults: {partition: aws}` to the manifest."""
    result = build([cfn_layer(CFN)], ns="aws", version="0", out_dir=tmp_path / "b")
    assert result.backend_defaults == {"partition": "aws"}
    assert json.loads((tmp_path / "b" / "manifest.json").read_text())["backend_defaults"] == {"partition": "aws"}
    assert Bundle.open(FAKE).manifest["backend_defaults"] == {"partition": "fake"}  # the fake declares its own
