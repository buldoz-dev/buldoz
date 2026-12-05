"""CF-02 (07 § G): the fake provider passes the contract kit, in extension mode."""

from __future__ import annotations

import grpc
import pytest

from buldoz_plugin.contract_kit import CHECKS, Kit
from buldoz_plugin.gen.tfplugin6 import tfplugin6_pb2, tfplugin6_pb2_grpc
from buldoz_plugin.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_plugin.gen.buldoz.v1 import extension_pb2_grpc as pb_grpc


@pytest.mark.parametrize("check", CHECKS, ids=[c.__name__.removeprefix("check_") for c in CHECKS])
def test_cf02_extension_mode(check, provider, driver):
    check(Kit(provider.channel, driver))


def test_extension_off_makes_every_extension_rpc_unimplemented(provider, control):
    """Plain-provider mode hook (07 § Plain-provider mode): 4b builds the fallback on it."""
    stub = pb_grpc.ExtensionStub(provider.channel)
    assert stub.Describe(pb.DescribeRequest()).kind == "fake"
    control.control("extension", on=False)
    with pytest.raises(grpc.RpcError) as caught:
        stub.Describe(pb.DescribeRequest())
    assert caught.value.code() == grpc.StatusCode.UNIMPLEMENTED
    with pytest.raises(grpc.RpcError) as caught:
        stub.WhoAmI(pb.WhoAmIRequest())
    assert caught.value.code() == grpc.StatusCode.UNIMPLEMENTED


def test_tfplugin6_metadata_and_schema_list_every_fake_type(provider):
    stub = tfplugin6_pb2_grpc.ProviderStub(provider.channel)
    metadata = stub.GetMetadata(tfplugin6_pb2.GetMetadata.Request())
    names = sorted(r.type_name for r in metadata.resources)
    assert len(names) == 12 and "fake_tagged_late" in names
    schema = stub.GetProviderSchema(tfplugin6_pb2.GetProviderSchema.Request())
    tagged = {a.name: a for a in schema.resource_schemas["fake_tagged"].block.attributes}
    assert tagged["Id"].computed and not tagged["Id"].optional
    assert tagged["Endpoint"].computed  # provider_computed
    secretive = {a.name: a for a in schema.resource_schemas["fake_secretive"].block.attributes}
    assert secretive["Password"].write_only and secretive["Secret"].sensitive
