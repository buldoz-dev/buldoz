"""WP-10, WP-11 (07 § Plain-provider mode): what real Terraform providers do
that the fake's registry-driven surface did not (docs/plan/tf-aws.md, measured
on hashicorp/aws 6.75.0), learnt by the fake (``BULDOZ_FAKE_PLAIN_QUIRKS``),
and the lean start of a plain provider (schema cache, plain marker, no
describe process, lazy types)."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from buldoz_engine.backend import BackendClient, PlainProviderUnsupported, ProviderError
from buldoz_engine.plain import (
    PlainOverlayError,
    _fill_blocks,
    _rpc_error,
    load_cached_schemas,
    load_overlay,
    schema_cache_dir,
)
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf

from .conftest import BACKEND, INSTANCE, MARKERS, OVERLAY, provider_env

FOREIGN = {"team": "other"}


def start(cloud: str, overlay: dict | None = None, env: dict | None = None, **kwargs) -> BackendClient:
    return BackendClient("fake", [sys.executable, "-m", "buldoz_fake.provider"],
                         env={**provider_env(cloud), **(env or {})},
                         plain_overlay=overlay if overlay is not None else load_overlay(OVERLAY), **kwargs).start()


def quirks(**by_type: list[str]) -> dict:
    return {"BULDOZ_FAKE_PLAIN_QUIRKS": json.dumps(by_type)}


def overlay_with(**types: dict) -> dict:
    """The fake's overlay with per-type keys added (``fake:Named`` → ``Named=``)."""
    overlay = load_overlay(OVERLAY)
    for short, extra in types.items():
        overlay["types"][f"fake:{short}"].update(extra)
    return overlay


def calls_since(control, since: int, op: str | None = None, type_name: str | None = None) -> list[dict]:
    return [c for c in control.control("calls", since=since)
            if (op is None or c["op"] == op) and (type_name is None or c["type"] == type_name)]


def last_seq(control) -> int:
    calls = control.control("calls")
    return calls[-1]["seq"] if calls else 0


# --------------------------------------------------------------------------- WP-10 reads by id


def test_wp10_sdkv2_reads_by_id_the_engine_fills_it_from_the_natural_identity(plain_cloud, control):
    """hashicorp/aws (SDKv2) reads by ``id`` only: an existing bucket read with
    its natural identity and ``id`` null answered "gone". The overlay's
    ``read_id`` names the attribute; the engine fills it before every read,
    plan/apply of an existing object and import."""
    env = quirks(fake_named=["read_by_id"])
    bare = start(plain_cloud, env=env)
    try:
        done = bare.apply(BACKEND, INSTANCE, op="create", type_name="fake:Named",
                          desired={"Name": "bucket-1", "Target": "t1"}, ownership_tags=MARKERS)
        assert done.identifier == {"Name": "bucket-1"} and done.properties["id"] == "bucket-1"
        # the bug, kept visible: without read_id an existing object reads as absent
        [slot] = bare.observe(BACKEND, INSTANCE, [{"type": "fake:Named", "by_ids": [done.identifier]}])
        assert slot["absent"] == [{"Name": "bucket-1"}] and not slot["observations"]
    finally:
        bare.close()

    client = start(plain_cloud, overlay_with(Named={"read_id": "id"}), env=env)
    try:
        [slot] = client.observe(BACKEND, INSTANCE, [{"type": "fake:Named", "by_ids": [{"Name": "bucket-1"}]}])
        [obs] = slot["observations"]
        assert obs["pid"] == done.pid and obs["properties"]["id"] == "bucket-1" and not slot["absent"]
        # by natural key and recover by identity read the same way
        [slot] = client.observe(BACKEND, INSTANCE, [{"type": "fake:Named", "by_natural_key": [{"Name": "bucket-1"}]}])
        assert [o["pid"] for o in slot["observations"]] == [done.pid]
        assert client.identify(BACKEND, INSTANCE, type_name="fake:Named", mode="recover",
                               desired={"Name": "bucket-1"})["found"]["pid"] == done.pid
        # import by the id text, as `terraform import` passes it
        imported = client.import_(BACKEND, INSTANCE, type_name="fake:Named", identifier={"Name": "bucket-1"})
        assert imported["pid"] == done.pid
        # update and delete from a prior state without id (an older row): filled too
        prior = {k: v for k, v in obs["properties"].items() if k != "id"}
        updated = client.apply(BACKEND, INSTANCE, op="update", type_name="fake:Named",
                               desired={"Name": "bucket-1", "Target": "t1", "Tags": [{"Key": "team", "Value": "a"}]},
                               identifier=done.identifier, ownership_tags=MARKERS,
                               prior={"observed": prior, "applied": {"Name": "bucket-1", "Target": "t1"}})
        assert {"Key": "team", "Value": "a"} in updated.properties["Tags"] and updated.properties["id"] == "bucket-1"
        client.apply(BACKEND, INSTANCE, op="delete", type_name="fake:Named", identifier=done.identifier,
                     prior={"observed": prior})
        assert control.control("objects", type="fake:Named") == []
        [slot] = client.observe(BACKEND, INSTANCE, [{"type": "fake:Named", "by_ids": [{"Name": "bucket-1"}]}])
        assert slot["absent"] == [{"Name": "bucket-1"}]
    finally:
        client.close()


def test_wp10_read_id_is_checked_against_the_schema(plain_cloud):
    with pytest.raises(PlainOverlayError, match="read_id 'ident' is not an attribute"):
        start(plain_cloud, overlay_with(Named={"read_id": "ident"}), env=quirks(fake_named=["read_by_id"]))
    with pytest.raises(PlainOverlayError, match="needs a read_id_format"):
        start(plain_cloud, overlay_with(Member={"read_id": "GroupId"}))
    with pytest.raises(PlainOverlayError, match="read_id_format without read_id"):
        load_overlay(overlay_with(Named={"read_id_format": "{Name}"}))


def test_overlay_types_the_provider_lacks_are_refused_when_used(plain_cloud):
    """An overlay naming a resource type the provider's schema lacks (an older
    provider than the overlay; a Buldoz provider with its extension off serving
    a plan file's subset bundle) does not refuse the provider: the types it has
    work, that one is refused when used, naming the missing resource type."""
    overlay = load_overlay(OVERLAY)
    overlay["types"]["fake:Gone"] = {"tf_type": "fake_gone", "identity": ["Id"]}
    client = start(plain_cloud, overlay)
    try:
        assert "fake:Gone" not in client.description["types"]
        [gone, named] = client.observe(BACKEND, INSTANCE, [{"type": "fake:Gone", "by_ids": [{"Id": "g-1"}]},
                                                           {"type": "fake:Named", "by_ids": [{"Name": "n-1"}]}])
        [error] = gone["partial"]
        assert error["raw"]["code"] == "NoFallback" and "no resource type fake_gone" in error["message"]
        assert named["absent"] == [{"Name": "n-1"}] and not named["partial"]
    finally:
        client.close()


def test_a_create_failing_after_making_its_object_names_it(plain_cloud, control):
    """Terraform's rule: an ``ApplyResourceChange`` create answering an error
    *and* a new state made the object (kept in state, tainted). Here the tag
    call after the create fails: the error names the object (``identifier``,
    05 § apply), so the executor keeps it instead of creating another (F5)."""
    control.control("fail", op="tag", type="fake:TaggedLate", error="Forbidden", times=1)
    client = start(plain_cloud)
    try:
        with pytest.raises(ProviderError) as caught:
            client.apply(BACKEND, INSTANCE, op="create", type_name="fake:TaggedLate",
                         desired={"Description": "late-1"}, ownership_tags=MARKERS)
        [obj] = control.control("objects", type="fake:TaggedLate")
        assert caught.value.error_class == "Forbidden" and caught.value.identifier == obj["identifier"]
        # a create that made nothing names nothing
        control.control("fail", op="create", type="fake:TaggedLate", error="Invalid", times=1)
        with pytest.raises(ProviderError) as caught:
            client.apply(BACKEND, INSTANCE, op="create", type_name="fake:TaggedLate",
                         desired={"Description": "late-2"}, ownership_tags=MARKERS)
        assert caught.value.error_class == "Invalid" and caught.value.identifier is None
    finally:
        client.close()


# --------------------------------------------------------------------------- WP-10 lists


def test_wp10_list_config_per_type_and_incomplete_list_objects(plain_cloud, control):
    """No hashicorp/aws list configuration has a tag filter, list schemas differ
    per type (``region`` is unknown to ``aws_iam_role``'s), and IAM roles are
    listed without their tags: per-type ``list_config`` (keys the list schema
    lacks dropped, ``{}`` honoured) and ``list_complete: false`` (read each
    listed object)."""
    env = quirks(fake_parent=["list_untagged", "list_no_tag_filter"])
    wide = {"tags": "$owner_tags", "region": "config.region"}
    overlay = load_overlay(OVERLAY)
    overlay["list_config"] = wide
    client = start(plain_cloud, overlay, env=env)
    try:
        ours = client.apply(BACKEND, INSTANCE, op="create", type_name="fake:Parent", desired={"Name": "role-ours"},
                            ownership_tags=MARKERS)
        client.apply(BACKEND, INSTANCE, op="create", type_name="fake:Parent", desired={"Name": "role-foreign"},
                     ownership_tags=FOREIGN)
        tagged = client.apply(BACKEND, INSTANCE, op="create", type_name="fake:Tagged",
                              desired={"Name": "queue", "Size": 1}, ownership_tags=MARKERS)
        plain = client._plain
        # keys a type's list schema lacks are dropped: region for Tagged, tags for Parent
        assert plain._list_config("fake:Tagged", INSTANCE, MARKERS) == {"tags": MARKERS}
        assert plain._list_config("fake:Parent", INSTANCE, MARKERS) == {"region": "eu-west-3"}
        owner = {"by_owner": {"store": MARKERS["buldoz:managed-by"], "stack": MARKERS["buldoz:stack"]}}
        # list objects without tags: the owner filter misses ours (the measured hashicorp/aws IAM gap)
        [parents, tagged_slot] = client.observe(BACKEND, INSTANCE, [{"type": "fake:Parent", **owner},
                                                                    {"type": "fake:Tagged", **owner}])
        assert parents["done"] and parents["observations"] == []
        assert [o["pid"] for o in tagged_slot["observations"]] == [tagged.pid]
    finally:
        client.close()

    overlay["types"]["fake:Parent"].update({"list_complete": False, "list_config": {}})
    client = start(plain_cloud, overlay, env=env)
    try:
        assert client._plain._list_config("fake:Parent", INSTANCE, MARKERS) == {"region": None}  # {} honoured
        since = last_seq(control)
        [parents] = client.observe(BACKEND, INSTANCE, [{"type": "fake:Parent", **owner}])
        assert [o["pid"] for o in parents["observations"]] == [ours.pid]
        assert parents["observations"][0]["via"] == "bulk"
        assert parents["observations"][0]["tags"]["buldoz:stack"] == MARKERS["buldoz:stack"]
        calls = calls_since(control, since, type_name="fake:Parent")
        assert [c["op"] for c in calls].count("list") == 1 and [c["op"] for c in calls].count("read") == 2
        # recover by markers and inventory take the same path
        found = client.identify(BACKEND, INSTANCE, type_name="fake:Parent", mode="recover", desired={},
                                ownership_tags={k: MARKERS[k] for k in ("buldoz:managed-by", "buldoz:stack")})
        assert found["found"]["pid"] == ours.pid
        [inventory] = client.observe(BACKEND, INSTANCE, [{"type": "fake:Parent", "inventory": {}}])
        assert [o["properties"]["Name"] for o in inventory["observations"]] == ["role-foreign"]
    finally:
        client.close()


# --------------------------------------------------------------------------- WP-10 nested blocks


def test_wp10_absent_list_and_set_blocks_are_sent_empty(plain_cloud, control):
    """The engine sent null for absent nested blocks; Terraform sends empty
    collections, and a plugin-framework resource refuses null."""
    client = start(plain_cloud, env=quirks(fake_tagged=["blocks"]))
    try:
        done = client.apply(BACKEND, INSTANCE, op="create", type_name="fake:Tagged",
                            desired={"Name": "blocks", "Size": 1}, ownership_tags=MARKERS)
        assert done.properties["rule"] == [] and done.properties["grant"] == []
        [slot] = client.observe(BACKEND, INSTANCE, [{"type": "fake:Tagged", "by_ids": [done.identifier]}])
        [obs] = slot["observations"]
        client.apply(BACKEND, INSTANCE, op="update", type_name="fake:Tagged", desired={"Name": "blocks", "Size": 2},
                     identifier=done.identifier, prior={"observed": obs["properties"],
                                                        "applied": {"Name": "blocks", "Size": 1}},
                     ownership_tags=MARKERS)
        client.apply(BACKEND, INSTANCE, op="delete", type_name="fake:Tagged", identifier=done.identifier,
                     prior={"observed": obs["properties"]})
        assert control.control("objects", type="fake:Tagged") == []
    finally:
        client.close()


def test_fill_blocks_follows_terraform_nesting_modes():
    leaf = tf.Schema.Block(attributes=[tf.Schema.Attribute(name="k", type=b'"string"', optional=True)])
    inner = tf.Schema.Block(attributes=[tf.Schema.Attribute(name="a", type=b'"string"', optional=True)],
                            block_types=[tf.Schema.NestedBlock(type_name="deep", block=leaf,
                                                               nesting=tf.Schema.NestedBlock.LIST)])
    nb = tf.Schema.NestedBlock
    block = tf.Schema.Block(block_types=[nb(type_name=n, block=inner, nesting=m) for n, m in (
        ("l", nb.LIST), ("s", nb.SET), ("m", nb.MAP), ("g", nb.GROUP), ("one", nb.SINGLE))])
    assert _fill_blocks(block, {"l": None, "s": None, "m": None, "g": None, "one": None}) == {
        "l": [], "s": [], "m": {}, "g": {"a": None, "deep": []}, "one": None}
    given = _fill_blocks(block, {"l": [{"a": "x", "deep": None}], "s": [], "m": {"k": {"a": None}},
                                 "g": None, "one": {"a": "y"}})
    assert given["l"] == [{"a": "x", "deep": []}] and given["m"] == {"k": {"a": None, "deep": []}}
    assert given["one"] == {"a": "y", "deep": []}


# --------------------------------------------------------------------------- WP-10 provider-wide tags


@pytest.mark.parametrize(("setting", "refused"), [
    ({"default_tags": {"tags": {"buldoz:stack": "dev"}}}, "default_tags sets 'buldoz:stack'"),
    ({"default_tags": [{"tags": {"buldoz:address": "x", "team": "a"}}]}, "default_tags sets 'buldoz:address'"),
    ({"ignore_tags": [{"keys": ["buldoz:managed-by"]}]}, "ignore_tags.keys holds 'buldoz:managed-by'"),
    ({"ignore_tags": {"key_prefixes": ["buldoz"]}}, "ignore_tags.key_prefixes holds 'buldoz'"),
    ({"ignore_tags": {"key_prefixes": [""]}}, "ignore_tags.key_prefixes holds ''"),
    ({"default_tags": {"tags": {"team": "a"}}, "ignore_tags": {"keys": ["kubernetes.io/x"]}}, None),
])
def test_wp10_provider_tags_on_marker_keys_are_refused(setting, refused):
    overlay = load_overlay(OVERLAY)
    overlay["provider_config"].update(setting)
    if refused is None:
        load_overlay(overlay)
        return
    with pytest.raises(PlainOverlayError, match=refused.replace("(", r"\(")):
        load_overlay(overlay)


def test_wp10_provider_tags_from_the_backend_config_are_refused_before_launch(plain_cloud):
    overlay = load_overlay(OVERLAY)
    overlay["provider_config"]["default_tags"] = "config.default_tags"  # a reference: checked once resolved
    client = start(plain_cloud, overlay)
    try:
        with pytest.raises(PlainOverlayError, match="default_tags sets 'buldoz:stack'"):
            client.whoami(BACKEND, {**INSTANCE, "default_tags": {"tags": {"buldoz:stack": "x"}}}, "observe")
        assert client._plain._instances == {}
    finally:
        client.close()


# --------------------------------------------------------------------------- WP-10 stderr


def test_wp10_a_dead_provider_is_quoted_from_its_filtered_stderr_tail():
    class Exited(Exception):
        def code(self):
            import grpc

            return grpc.StatusCode.UNAVAILABLE

        def details(self):
            return "Socket closed"

    lines = "".join(f"line {i}\n" for i in range(50)) + "panic: boom\n"
    client = SimpleNamespace(process=SimpleNamespace(poll=lambda: 2, returncode=2), stderr_tail=lambda: lines)
    err = _rpc_error("ReadResource", Exited(), client)
    assert isinstance(err, ProviderError) and err.error_class == "Transient"
    assert "exited with code 2" in err.message and err.message.endswith("panic: boom)")
    assert "line 30\n" not in err.message and "line 31\n" in err.message  # the last 20 lines only


# --------------------------------------------------------------------------- WP-11 schema cache


@pytest.fixture
def cache(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "schemas"
    monkeypatch.setenv("BULDOZ_SCHEMA_CACHE", str(path))
    return path


def test_wp11_cached_schemas_start_without_a_process(plain_cloud, control, cache):
    """First start: Describe, then the schemas are read once and cached under
    the key; the process that answered becomes the first (backend, phase)
    instance (no describe process). Next start: the plain marker says
    "plain", no process is launched before the first call, no schema RPC."""
    first = start(plain_cloud, schema_key="test:fake")
    try:
        assert first.plain and first._client is None and first._plain._spare is not None
        assert {"GetProviderSchema", "GetMetadata", "GetResourceIdentitySchemas"} <= set(first.rpc_log)
        assert list(cache.iterdir()) and load_cached_schemas("test:fake") is not None
        first.whoami(BACKEND, INSTANCE, "observe")
        assert first._plain._spare is None and len(first._plain._instances) == 1  # adopted, not launched
        described = first.description
    finally:
        first.close()

    began = time.perf_counter()
    second = start(plain_cloud, schema_key="test:fake")
    elapsed = time.perf_counter() - began
    try:
        assert second.plain and second._client is None and second._plain._spare is None
        assert second.description == described and second.rpc_log == []
        assert elapsed < 0.25, elapsed  # no process: reading the cache (measured ≈ 1 ms)
        assert second._plain._facts_cache == {}  # cty types are built per type on first use
        done = second.apply(BACKEND, INSTANCE, op="create", type_name="fake:Tagged",
                            desired={"Name": "cached", "Size": 1}, ownership_tags=MARKERS)
        assert set(second._plain._facts_cache) == {"fake_tagged"}
        [slot] = second.observe(BACKEND, INSTANCE, [{"type": "fake:Tagged", "by_ids": [done.identifier]}])
        assert [o["pid"] for o in slot["observations"]] == [done.pid]
        assert "GetProviderSchema" not in second.rpc_log  # get_provider_schema_optional: never asked
        assert second.rpc_log.count("ConfigureProvider") == 2  # one process per (backend, phase)
    finally:
        second.close()


def test_wp11_a_plain_marker_without_an_overlay_is_refused_before_any_launch(plain_cloud, cache, monkeypatch,
                                                                              tmp_path):
    """#40 (multicloud probe G11): a binary the schema cache marks plain, its
    overlay not found, is refused at once. It used to be launched with
    AutoMTLS, which a Go provider's P-521 certificate fails: 30 s of TLS
    handshake retries (`bdz synth` without BULDOZ_PLAIN_OVERLAYS)."""
    start(plain_cloud, schema_key="test:marked").close()  # an earlier run marked it plain
    monkeypatch.delenv("BULDOZ_PLAIN_OVERLAYS", raising=False)
    launched = tmp_path / "launched"
    hangs = [sys.executable, "-c", f"open({str(launched)!r}, 'w'); import time; time.sleep(60)"]
    client = BackendClient("fake", hangs, schema_key="test:marked")
    began = time.perf_counter()
    with pytest.raises(PlainProviderUnsupported, match="plain_overlay"):
        client.start()
    assert time.perf_counter() - began < 1 and not launched.exists()


def test_wp11_a_damaged_cache_entry_is_fetched_again(plain_cloud, cache):
    start(plain_cloud, schema_key="sha256:" + "0" * 64).close()
    [entry] = list(cache.iterdir())
    assert entry.name == "0" * 64 + ".plain"  # an installed provider's zip hash names its entry
    entry.write_bytes(entry.read_bytes()[:-20])
    client = start(plain_cloud, schema_key="sha256:" + "0" * 64)
    try:
        assert "GetProviderSchema" in client.rpc_log  # asked again
        assert load_cached_schemas("sha256:" + "0" * 64) is not None  # and rewritten
    finally:
        client.close()
    assert schema_cache_dir() == cache


def test_wp11_without_get_provider_schema_optional_each_process_is_asked_first(plain_cloud, cache):
    env = {"BULDOZ_FAKE_PLAIN_SCHEMA_REQUIRED": "1"}
    start(plain_cloud, env=env, schema_key="test:required").close()
    client = start(plain_cloud, env=env, schema_key="test:required")
    try:
        assert not client._plain._schema_optional
        client.whoami(BACKEND, INSTANCE, "observe")
        client.whoami(BACKEND, INSTANCE, "apply")
        log = client.rpc_log
        assert log.count("GetProviderSchema") == 2
        assert [n for n in log if n in ("GetProviderSchema", "ConfigureProvider")] == [
            "GetProviderSchema", "ConfigureProvider"] * 2
    finally:
        client.close()


def test_wp11_no_key_no_cache_still_no_describe_process(plain_cloud, control, cache):
    client = start(plain_cloud)
    try:
        client.whoami(BACKEND, INSTANCE, "observe")
        client.whoami(BACKEND, INSTANCE, "apply")
        assert len(client._plain._instances) == 2 and client._plain._spare is None
        assert client.rpc_log.count("ConfigureProvider") == 2
    finally:
        client.close()
    assert not cache.exists()


# --------------------------------------------------------------------------- WP-10 end to end


def test_wp10_engine_run_converges_with_terraform_provider_behaviours(tmp_path, plain_cloud, control):
    """Every fake type through the engine, three of them behaving like
    hashicorp/aws resources: converges, then plans nothing, refreshed or not."""
    import shutil

    from engine.conftest import PROGRAMS, Engine

    from .conftest import plain_providers
    from .test_plain import assert_done

    overlay = overlay_with(Named={"read_id": "id"}, Parent={"list_complete": False, "list_config": {}})
    path = tmp_path / "tfstyle.json"
    path.write_text(json.dumps(overlay), "utf-8")
    program_dir = tmp_path / "prog"
    shutil.copytree(PROGRAMS, program_dir, ignore=shutil.ignore_patterns("__pycache__"))
    engine = Engine(program_dir, tmp_path / "state.db", plain_cloud)
    engine.providers = plain_providers(plain_cloud)
    engine.providers["fake"]["plain_overlay"] = str(path)
    engine.providers["fake"]["env"] = {**engine.providers["fake"]["env"], **quirks(
        fake_named=["read_by_id"], fake_tagged=["blocks"], fake_parent=["list_untagged", "list_no_tag_filter"])}
    assert_done(engine.run("all_types.py"))
    assert engine.plan("all_types.py")["actions"] == []
    since = last_seq(control)
    assert engine.run("all_types.py", plan_only=True, settings={"refresh": {"max_age": 0}})["actions"] == []
    assert sorted(c["op"] for c in calls_since(control, since, type_name="fake:Parent")) == ["list", "read"]
