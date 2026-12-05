"""CF-02 (07 § G): the fake provider passes the contract kit, in extension mode
and in plain mode (extension off, tfplugin6 surface only)."""

from __future__ import annotations

import grpc
import pytest

from buldoz_plugin.contract_kit import CHECKS, PLAIN_CHECKS, Kit, PlainKit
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


@pytest.mark.parametrize("check", PLAIN_CHECKS, ids=[c.__name__.removeprefix("plain_check_") for c in PLAIN_CHECKS])
def test_cf02_plain_mode(check, provider, driver, control):
    """Extension switched off: everything goes through plain tfplugin6 (07 § Plain-provider mode)."""
    control.control("extension", on=False)
    check(PlainKit(provider.channel, driver))


def test_plain_surface_works_whatever_the_extension_flag(provider, driver):
    """A plain Terraform tool always uses tfplugin6: it must not depend on the extension flag."""
    from buldoz_plugin.contract_kit import plain_check_lifecycle

    plain_check_lifecycle(PlainKit(provider.channel, driver))


def test_wp07_curated_identity_data_source(provider, driver, control):
    """WP-07 groundwork: whoami in plain mode reads the curated identity data source."""
    control.control("extension", on=False)
    kit = PlainKit(provider.channel, driver)
    kit.configure()
    response = kit.stub.ReadDataSource(tfplugin6_pb2.ReadDataSource.Request(type_name="fake_caller_identity"))
    assert not [d for d in response.diagnostics if d.severity == tfplugin6_pb2.Diagnostic.ERROR]
    import json

    state = json.loads(response.state.json)
    assert state["account"] == "111111111111" and state["partition"] == "fake" and state["principal"]


def test_plain_resource_ops_need_configure(provider, driver):
    stub = tfplugin6_pb2_grpc.ProviderStub(provider.channel)
    response = stub.ReadResource(tfplugin6_pb2.ReadResource.Request(
        type_name="fake_tagged", current_state=tfplugin6_pb2.DynamicValue(json=b'{"Id": "x"}')))
    assert [d.summary for d in response.diagnostics] == ["Invalid: ProviderNotConfigured"]
