"""Unit tests of the Cloud Control helpers (M3): mode choice, LRO tokens, failures."""

from __future__ import annotations

import pytest

from buldoz_aws import cloudcontrol
from buldoz_fake.client import CloudError

INSTANCE = {"partition": "aws", "account": "000000000000", "region": "eu-west-3"}


def test_mode_default_native_and_opt_in():
    assert cloudcontrol.mode(INSTANCE, "aws:AWS::SQS::Queue") == "native"
    cc = {**INSTANCE, "api": {"AWS::SQS::Queue": "cloudcontrol"}}
    assert cloudcontrol.mode(cc, "aws:AWS::SQS::Queue") == "cloudcontrol"
    assert cloudcontrol.mode(cc, "aws:AWS::EC2::VPC") == "native"


def test_mode_star_skips_unsupported_explicit_refused():
    star = {**INSTANCE, "api": {"*": "cloudcontrol"}}
    assert cloudcontrol.mode(star, "aws:AWS::EC2::VPC") == "cloudcontrol"
    assert cloudcontrol.mode(star, "aws:AWS::EC2::SecurityGroupIngress") == "native"
    with pytest.raises(CloudError) as exc:
        cloudcontrol.mode({**INSTANCE, "api": {"AWS::S3::Bucket": "cloudcontrol"}}, "aws:AWS::S3::Bucket")
    assert exc.value.error_class == "Invalid"
    with pytest.raises(CloudError):
        cloudcontrol.mode({**INSTANCE, "api": {"*": "fast"}}, "aws:AWS::SQS::Queue")


def test_token_roundtrip_is_self_contained():
    token = cloudcontrol.encode_token({**INSTANCE, "api": {"*": "cloudcontrol"}}, "delete", "aws:AWS::EC2::VPC",
                                      "rt-1", {"VpcId": "vpc-1"})
    assert token.startswith("cc1:")
    assert cloudcontrol.decode_token(token) == {
        "instance": INSTANCE, "op": "delete", "type": "aws:AWS::EC2::VPC", "request_token": "rt-1",
        "identifier": {"VpcId": "vpc-1"}}
    for bad in ("", "lro-1", "cc1:!!!", "cc1:e30"):
        with pytest.raises(CloudError) as exc:
            cloudcontrol.decode_token(bad)
        assert exc.value.code == "BadLroToken"


@pytest.mark.parametrize(("code", "cls"), [
    ("Throttling", "Throttled"), ("AlreadyExists", "AlreadyExists"), ("NotFound", "NotFound"),
    ("ServiceInternalError", "Transient"), ("InvalidRequest", "Invalid"), (None, "Fatal"), ("Weird", "Fatal"),
])
def test_failure_classes(code, cls):
    event = {"OperationStatus": "FAILED", "Operation": "CREATE", "RequestToken": "rt"}
    if code:
        event["ErrorCode"] = code
    assert cloudcontrol.failure(event).error_class == cls


def test_identifier_mapping():
    assert cloudcontrol.identifier_of(["QueueUrl"], "http://h/1/q|x") == {"QueueUrl": "http://h/1/q|x"}
    assert cloudcontrol.identifier_of(["A", "B"], "a|b") == {"A": "a", "B": "b"}
    assert cloudcontrol.cc_identifier(["A", "B"], {"A": "a", "B": "b"}) == "a|b"
    with pytest.raises(CloudError):
        cloudcontrol.identifier_of(["A", "B"], "a")
