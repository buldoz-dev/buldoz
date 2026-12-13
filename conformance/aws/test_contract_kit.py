"""CF-02 (07 § G) against the native AWS provider on Floci, extension and plain modes.

Checks for roles this slice has no type for are skipped, each with its reason:
no AWS type of the slice lacks tag-on-create (``late_tag``), runs a long
operation through the native APIs (``lro``) or generates a secret (``secret``).
"""

from __future__ import annotations

import pytest

from buldoz_plugin.contract_kit import CHECKS, PLAIN_CHECKS, Kit, PlainKit
from buldoz_plugin.gen.tfplugin6 import tfplugin6_pb2, tfplugin6_pb2_grpc

NO_TYPE_IN_SLICE = {
    "tag_after_create": "every M2 type tags on create (no late_tag type)",
    "lro": "native AWS calls of the slice are synchronous (LROs: M3, Cloud Control)",
    "sensitive_marks": "no type of the slice generates a secret",
    "secrets": "no type of the slice has generated or write-only attributes",
}


def _name(check) -> str:
    return check.__name__.removeprefix("check_").removeprefix("plain_check_")


@pytest.mark.parametrize("check", CHECKS, ids=[_name(c) for c in CHECKS])
def test_cf02_extension_mode(check, provider, driver):
    if _name(check) in NO_TYPE_IN_SLICE:
        pytest.skip(NO_TYPE_IN_SLICE[_name(check)])
    check(Kit(provider.channel, driver))


@pytest.mark.parametrize("encoding", ["json", "msgpack"])
@pytest.mark.parametrize("check", PLAIN_CHECKS, ids=[_name(c) for c in PLAIN_CHECKS])
def test_cf02_plain_mode(check, encoding, provider, driver):
    if _name(check) in NO_TYPE_IN_SLICE:
        pytest.skip(NO_TYPE_IN_SLICE[_name(check)])
    check(PlainKit(provider.channel, driver, encoding=encoding))


def test_tfplugin6_lists_the_seven_types(provider):
    stub = tfplugin6_pb2_grpc.ProviderStub(provider.channel)
    names = sorted(r.type_name for r in stub.GetMetadata(tfplugin6_pb2.GetMetadata.Request()).resources)
    assert names == ["aws_ec2_security_group", "aws_ec2_security_group_ingress", "aws_ec2_subnet", "aws_ec2_vpc",
                     "aws_iam_role", "aws_s3_bucket", "aws_sqs_queue"]
