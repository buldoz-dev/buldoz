"""CF-02 (07 § G): the fake provider passes the contract kit, in extension mode
and in plain mode (extension off, tfplugin6 surface only)."""

from __future__ import annotations

import warnings

import grpc
import pytest

from buldoz_provider.contract_kit import (
    CHECKS,
    PLAIN_CHECKS,
    ContractViolation,
    Kit,
    KitCleanupWarning,
    PlainKit,
    check_create_and_observe,
    check_identify_recover,
    check_permissions,
    plain_check_lifecycle,
)
from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_provider.gen.buldoz.v1 import extension_pb2_grpc as pb_grpc
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2, tfplugin6_pb2_grpc


@pytest.mark.parametrize("check", CHECKS, ids=[c.__name__.removeprefix("check_") for c in CHECKS])
def test_cf02_extension_mode(check, provider, driver):
    check(Kit(provider.channel, driver))


LAGGING = [check_create_and_observe, check_identify_recover, plain_check_lifecycle]


@pytest.mark.parametrize("check", LAGGING, ids=[c.__name__ for c in LAGGING])
def test_cf02_lists_lagging_behind_creates_are_waited_for(check, provider, driver, control):
    """A provider whose searches miss a new object for a while (SQS ListQueues,
    M4 night of 12-16; the fake's ``list_lag``) passes when its driver declares
    ``lag_s``: the kit asks again before concluding. Without it the same
    provider fails the check (the night's failures)."""
    control.control("list_lag", type="fake:Tagged", lists=3)
    if check is plain_check_lifecycle:
        control.control("extension", on=False)
    make = PlainKit if check is plain_check_lifecycle else Kit
    driver.lag_s = 5.0
    check(make(provider.channel, driver))
    driver.lag_s = 0.0
    with pytest.raises(ContractViolation):
        check(make(provider.channel, driver))


THROTTLED = [check_create_and_observe, check_identify_recover, plain_check_lifecycle]


def _throttle(control, times: int, ops: tuple[str, ...]) -> None:
    """The next ``times`` calls ``ops`` on fake:Tagged answer Throttled, as SQS did."""
    for op in ops:
        control.control("fail", op=op, type="fake:Tagged", times=times,
                        error={"class": "Throttled", "code": "RequestThrottled", "message": "Request is throttled.",
                               "retry_after": 0.05})


@pytest.mark.parametrize("check", THROTTLED, ids=[c.__name__ for c in THROTTLED])
def test_cf02_throttled_answers_are_asked_again(check, provider, driver, control):
    """Real AWS throttled the kit's SQS calls (M4 night of 12-17: a recover by
    ``pid_expected`` answered THROTTLED, ``ListResource`` a ``Throttled:
    RequestThrottled`` diagnostic). The kit calls the provider as the engine
    does: a throttled answer is asked again after its ``retry_after`` (the
    error-class checks still see an injected Throttled: test_cf02_*_mode).
    Answers taken as they come, the same provider fails the check. Plain mode
    (real AWS 12-23, 05 § Errors in fallback: Retries inside): the provider
    sends a throttled call again itself, so the check passes with the kit
    asking nothing again — a create whose read-back is throttled included,
    an ApplyResourceChange the kit never asks again."""
    if check is plain_check_lifecycle:
        control.control("extension", on=False)
        calls = control.control("calls")
        since = calls[-1]["seq"] if calls else 0
        _throttle(control, 2, ("read", "list"))
        kit = PlainKit(provider.channel, driver)
        kit.retrying = False
        check(kit)
        sent = [c["op"] for c in control.control("calls", since=since) if c["type"] == "fake:Tagged"]
        assert sent.count("read") >= 3 and sent.count("list") >= 3  # both throttled twice, sent again inside
        return
    ops = ("read", "list")
    _throttle(control, 2, ops)
    check(Kit(provider.channel, driver))
    _throttle(control, 2, ops)
    kit = Kit(provider.channel, driver)
    kit.retrying = False
    with pytest.raises(ContractViolation):
        check(kit)


@pytest.mark.parametrize("check", CHECKS + PLAIN_CHECKS, ids=[c.__name__ for c in CHECKS + PLAIN_CHECKS])
def test_cf02_every_check_deletes_what_it_created(check, provider, driver, control):
    """Each check deletes what it created, pass or fail (the buldoz-aws nightly
    swept the kit's objects night after night, and the fixed stacks kit-import
    and kit-plan grew into conflicts no rebuild resolves): the fake holds no
    object afterwards. A check failing after its create (plain lifecycle, a
    list that lags without lag_s) still deletes it."""
    plain = check in PLAIN_CHECKS
    if plain:
        control.control("extension", on=False)
    make = PlainKit if plain else Kit
    with warnings.catch_warnings():
        warnings.simplefilter("error", KitCleanupWarning)
        check(make(provider.channel, driver))
    assert control.control("objects") == []
    if check is plain_check_lifecycle or check is check_create_and_observe:
        control.control("list_lag", type="fake:Tagged", lists=3)
        with pytest.raises(ContractViolation):
            check(make(provider.channel, driver))
        assert control.control("objects") == []


def test_cf02_permissions_check_catches_a_write_for_observe(provider, driver, control):
    """CF-02 addition (18, M7.2): a provider answering a write for a read-only
    phase fails the kit; without the capability the check passes (nothing to
    check); the pure RPCs made no cloud call (else the check fails too)."""
    control.control("permissions", mode="on", inject={"phase": "observe", "action": "fake:DeleteTagged"})
    with pytest.raises(ContractViolation, match="read-only phase"):
        check_permissions(Kit(provider.channel, driver))
    control.control("permissions", mode="off")
    stub = pb_grpc.ExtensionStub(provider.channel)
    assert not stub.Describe(pb.DescribeRequest()).capabilities.HasField("permissions")
    check_permissions(Kit(provider.channel, driver))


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


@pytest.mark.parametrize("encoding", ["json", "msgpack"])
@pytest.mark.parametrize("check", PLAIN_CHECKS, ids=[c.__name__.removeprefix("plain_check_") for c in PLAIN_CHECKS])
def test_cf02_plain_mode(check, encoding, provider, driver, control):
    """Extension switched off: everything goes through plain tfplugin6 (07 § Plain-provider mode),
    with JSON values or with cty msgpack values as Terraform sends them (step 4c)."""
    control.control("extension", on=False)
    check(PlainKit(provider.channel, driver, encoding=encoding))


def test_plain_msgpack_answers_in_msgpack_with_real_unknowns(provider, driver):
    """A msgpack request gets a msgpack answer; a create plan carries cty unknowns, no planned_private."""
    from buldoz_provider import cty

    kit = PlainKit(provider.channel, driver, encoding="msgpack")
    kit.configure()
    config = kit.config("fake_tagged", {"Name": "unk-msgpack", "Size": 2})
    plan = kit.plan("fake_tagged", None, config)
    assert plan.planned_state.msgpack and not plan.planned_state.json and not plan.planned_private
    planned = kit.value(plan.planned_state, "resource", "fake_tagged")
    assert planned["Id"] == cty.UNKNOWN and planned["Endpoint"] == cty.UNKNOWN
    assert planned["Mode"] == "safe" and planned["Size"] == 2  # defaults are known at plan time
    # A value-less request (UpgradeResourceState carries only stored cty JSON) answers in msgpack too.
    stored = cty.encode_json({**config, "Id": "x", "Tags": [{"Key": "k", "Value": "v"}]},
                             kit.type_of("resource", "fake_tagged"))
    upgraded = kit.stub.UpgradeResourceState(tfplugin6_pb2.UpgradeResourceState.Request(
        type_name="fake_tagged", version=1, raw_state=tfplugin6_pb2.RawState(json=stored)))
    assert upgraded.upgraded_state.msgpack
    assert kit.value(upgraded.upgraded_state, "resource", "fake_tagged")["Tags"] == [{"Key": "k", "Value": "v"}]


def test_plain_surface_works_whatever_the_extension_flag(provider, driver):
    """A plain Terraform tool always uses tfplugin6: it must not depend on the extension flag."""
    from buldoz_provider.contract_kit import plain_check_lifecycle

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
