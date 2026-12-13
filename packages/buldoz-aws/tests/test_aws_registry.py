"""The checked-in AWS bundle is the build of the curated entries, and every
registry type has a driver (and every driver a registry type)."""

from __future__ import annotations

import json

from buldoz_aws.cloud import pid_for
from buldoz_aws.provider import BUNDLE, tf_name
from buldoz_aws.registry.build import build
from buldoz_aws.types import DRIVERS
from buldoz_core.registry import Bundle
from buldoz_fake.provider import identifier_from_pid
from buldoz_fake.registry import FakeRegistry


def test_bundle_is_up_to_date(tmp_path):
    root = build(tmp_path / "bundle")
    manifest = json.loads((BUNDLE / "manifest.json").read_text())
    assert manifest["root"] == root, "stale bundle: run `uv run python -m buldoz_aws.registry.build`"
    for path in (tmp_path / "bundle").rglob("*"):
        if path.is_file():
            assert (BUNDLE / path.relative_to(tmp_path / "bundle")).read_bytes() == path.read_bytes(), path


def test_every_type_has_a_driver():
    assert set(Bundle.open(BUNDLE).types()) == set(DRIVERS)


def test_pid_format_round_trips():
    registry = FakeRegistry(BUNDLE)
    instance = {"partition": "aws", "account": "123456789012", "region": "eu-west-3"}
    queue = registry.get("aws:AWS::SQS::Queue")
    url = "https://sqs.eu-west-3.amazonaws.com/123456789012/jobs"
    pid = pid_for(queue, instance, {"QueueUrl": url})
    assert pid == "aws/aws/123456789012/eu-west-3/AWS::SQS::Queue/https%3A%2F%2Fsqs.eu-west-3.amazonaws.com%2F123456789012%2Fjobs"
    assert identifier_from_pid(queue, pid) == {"QueueUrl": url}
    role = registry.get("aws:AWS::IAM::Role")
    assert pid_for(role, instance, {"RoleName": "worker"}) == "aws/aws/123456789012/-/AWS::IAM::Role/worker"


def test_terraform_type_names():
    assert [tf_name(t) for t in sorted(DRIVERS)] == [
        "aws_ec2_security_group", "aws_ec2_security_group_ingress", "aws_ec2_subnet", "aws_ec2_vpc",
        "aws_iam_role", "aws_s3_bucket", "aws_sqs_queue"]


def test_bundle_layers_and_provenance():
    """The bundle is the generated CloudFormation layer plus the curated
    overlays (step 16); the manifest names both, sources repo-relative."""
    manifest = json.loads((BUNDLE / "manifest.json").read_text())
    assert [(lay["layer"], lay["source"]) for lay in manifest["layers"]] == [
        ("generated", "registry/upstream/cloudformation"), ("curated", "registry/aws/curated")]
    provenance = json.loads((BUNDLE / "provenance.json").read_text())
    entries = provenance.get("entries", provenance)
    # upstream values kept as is (no curated override)
    assert entries["aws:AWS::EC2::VPC"]["/identity"]["layer"] == "generated"
    assert entries["aws:AWS::EC2::Subnet"]["/ownership"]["layer"] == "generated"
    # reviewed values come from the curated overlay of the type
    assert entries["aws:AWS::SQS::Queue"]["/schema"] == {"layer": "curated", "source": "AWS/SQS/Queue.yaml"}


def test_upstream_change_fails_the_build_as_stale_override(tmp_path):
    """Refreshing the vendored CloudFormation schemas must make every
    override whose upstream value moved fail loudly (11 § Overlay files)."""
    import pytest

    from buldoz_aws.registry import build as aws_build
    from buldoz_registry.build import BuildError, cfn_layer, load_layer
    from buldoz_registry.build import build as build_layers

    generated = cfn_layer(aws_build.UPSTREAM)
    queue = next(o for o in generated.overlays if o.doc["type"] == "aws:AWS::SQS::Queue")
    queue.doc["schema"]["properties"]["NewUpstreamProperty"] = {"type": "string"}
    with pytest.raises(BuildError) as raised:
        build_layers([generated, load_layer("curated", aws_build.CURATED)], ns="aws", version="0")
    codes = {(d.code, tuple(d.path[:2])) for d in raised.value.diagnostics}
    assert ("registry.build.stale_override", ("aws:AWS::SQS::Queue", "/schema")) in codes
