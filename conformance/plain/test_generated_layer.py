"""RG-11…RG-13 (07 § Registry): the registry's generated layer from a plain
Terraform provider's schema (11 § Layers, tf-aws step 4) and the
plain-provider overlay generated from the bundle (05 § Plain-provider
overlay). Offline: the fake's tfplugin schema (served in-process) and a
recorded hashicorp/random 3.6.3 schema (registry/upstream/tfplugin, MPL-2.0);
RG-13 checks the recording against the live provider
(BULDOZ_TEST_REAL_PROVIDERS=1)."""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path

import pytest

from buldoz_core.registry import Bundle
from buldoz_engine.backend import BackendClient
from buldoz_engine.plain import ProviderSchemas, load_overlay
from buldoz_fake.plain import QUIRKS_ENV
from buldoz_fake.plain import Provider as FakePlainProvider
from buldoz_fake.registry import FakeRegistry
from buldoz_provider import cty
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf6
from buldoz_registry import (
    base_of,
    build,
    implied_type,
    layer_from_docs,
    plain_overlay,
    tf_overlays,
    tfplugin_layer,
)
from buldoz_registry.tfplugin import load_recording, record, schemas_from_recording, strip_optional

from .conftest import BACKEND, INSTANCE, MARKERS, OVERLAY, REGISTRY, provider_env

ROOT = Path(__file__).resolve().parents[2]
RANDOM = ROOT / "registry" / "upstream" / "tfplugin" / "hashicorp-random-3.6.3.json"
# The bundle of the recording alone: any change of the importer's mapping shows here.
RANDOM_ROOT = "sha256:c8537f125ae14b882f403658d4d925f7a8f0303b6cafc57b97b23cd2a184d3d1"
FAKE_JSON = json.loads(OVERLAY.read_text("utf-8"))


def fake_schemas(monkeypatch, quirks: dict | None = None) -> ProviderSchemas:
    """The fake's tfplugin6 answers, from its plain surface in-process (no daemon)."""
    if quirks:
        monkeypatch.setenv(QUIRKS_ENV, json.dumps(quirks))
    else:
        monkeypatch.delenv(QUIRKS_ENV, raising=False)
    provider = FakePlainProvider(FakeRegistry(REGISTRY))
    return ProviderSchemas(
        6, provider.GetProviderSchema(tf6.GetProviderSchema.Request(), None).SerializeToString(),
        provider.GetMetadata(tf6.GetMetadata.Request(), None).SerializeToString(),
        provider.GetResourceIdentitySchemas(tf6.GetResourceIdentitySchemas.Request(), None).SerializeToString())


def _fake_layers(monkeypatch):
    """generated (the fake's schema) + curated (what a tfplugin schema cannot
    say: tag ownership of dynamic ``Tags``, global location, natural keys),
    with overrides on the generated values."""
    imported, skipped = tf_overlays(fake_schemas(monkeypatch), ns="fake")
    assert skipped == {}
    generated = layer_from_docs("generated", [(o, f"fake#{n}") for o, n, _ in imported])
    registry = Bundle.open(REGISTRY)
    docs = []
    for type_name in registry.types():
        entry = registry.entry(type_name)
        tf_name = FAKE_JSON["types"][type_name]["tf_type"]
        mine = f"fake:{tf_name}"
        overrides = {point: {"base": base_of([generated], mine, point), "reason": "the fake's registry"}
                     for point in ("identity", "ownership")}
        docs.append(({"type": mine, "identity": entry["identity"], "ownership": entry["ownership"],
                      "overrides": overrides}, f"{tf_name}.yaml"))
    return generated, layer_from_docs("curated", docs)


def _fake_base() -> dict:
    base = {k: copy.deepcopy(v) for k, v in FAKE_JSON.items() if k != "types"}
    base["global_config"] = ["region"]
    return base


# --------------------------------------------------------------------------- RG-11 the fake's schema


def test_rg11_fake_schema_imports_every_type_with_its_flags(monkeypatch):
    schemas = fake_schemas(monkeypatch)
    imported, skipped = tf_overlays(schemas, ns="fake")
    assert skipped == {} and all(notes == [] for _, _, notes in imported)
    by_tf = {name: overlay for overlay, name, _ in imported}
    assert set(by_tf) == {spec["tf_type"] for spec in FAKE_JSON["types"].values()}

    secretive = by_tf["fake_secretive"]
    assert secretive["type"] == "fake:fake_secretive"
    assert secretive["read_only"] == [["Id"], ["Secret"]] and secretive["write_only"] == [["Password"]]
    assert secretive["properties"] == {"/Password": {"sensitive": True}, "/Secret": {"sensitive": True}}
    assert secretive["identity"] == {"primary": [["Id"]], "location": "regional", "assigned": "provider"}
    assert secretive["ownership"] == {"strategy": "state_only", "idempotency": "none"}  # Tags is dynamic: curated
    assert secretive["observe"] == {"bulk": True, "selectors": ["by_ids"], "tag_filter": "none"}
    assert by_tf["fake_tagged"]["properties"]["/Size"] == {"provider_computed": True}  # defaulted: optional+computed
    member = by_tf["fake_member"]  # the identity schema (no id): every attribute required → derived
    assert member["identity"]["assigned"] == "derived"
    assert member["identity"]["natural_key"] == member["identity"]["primary"] == [["GroupId"], ["MemberName"]]
    assert member["ownership"]["strategy"] == "natural_key" and member["observe"]["bulk"] is False

    # the implied cty type of each type is what its generated schema stands for
    response = schemas.provider_schema
    for overlay, name, _ in imported:
        assert implied_type(overlay["schema"]) == strip_optional(cty.block_type(response.resource_schemas[name].block))

    # the generated layer alone builds (rules and entry schema hold)
    result = build([layer_from_docs("generated", [(o, n) for o, n, _ in imported])], ns="fake", version="0")
    assert len(result.entries) == len(FAKE_JSON["types"])


def test_rg11_quirks_id_nested_blocks_and_list_schemas(monkeypatch):
    """What hashicorp/aws resources look like (the fake's quirks): an SDKv2
    ``id`` becomes the identity (what the provider reads by), list and set
    blocks become arrays of objects."""
    schemas = fake_schemas(monkeypatch, {"fake_named": ["read_by_id", "blocks"], "fake_parent": ["list_no_tag_filter"]})
    imported, _ = tf_overlays(schemas, ns="fake")
    named = {n: o for o, n, _ in imported}["fake_named"]
    assert named["identity"] == {"primary": [["id"]], "location": "regional", "assigned": "provider"}
    assert named["properties"]["/id"] == {"provider_computed": True}
    rule, grant = named["schema"]["properties"]["rule"], named["schema"]["properties"]["grant"]
    assert rule == {"type": "array", "items": {"type": "object", "properties": {"name": {"type": "string"}}}}
    assert grant == {**rule, "uniqueItems": True}
    t = implied_type(named["schema"])
    assert t == strip_optional(cty.block_type(schemas.provider_schema.resource_schemas["fake_named"].block))
    assert t.attrs["grant"] == cty.SetType(cty.object_type({"name": cty.STRING}))


def test_rg11_overlay_generated_from_the_bundle_is_the_fakes(monkeypatch, tmp_path):
    """generated + curated → bundle → overlay: the checked-in fake overlay
    (types keyed by their tf type), plus ``list_complete: false`` for every
    listed type (02: absent = each listed object is read)."""
    generated, curated = _fake_layers(monkeypatch)
    root = build([generated, curated], ns="fake", version="0", out_dir=tmp_path / "b").root
    bundle = Bundle.open(tmp_path / "b", expected_root=root)
    entries = {t: bundle.entry(t) for t in bundle.types()}
    overlay = plain_overlay(entries, _fake_base())
    assert {k: v for k, v in overlay.items() if k != "types"} == \
        {k: v for k, v in FAKE_JSON.items() if k != "types"}
    listed = {t for t, e in entries.items() if e["observe"]["bulk"]}
    assert {t for t, spec in overlay["types"].items() if spec.get("list_complete") is False} == listed
    mine = {spec["tf_type"]: {k: v for k, v in spec.items() if k != "list_complete"}
            for spec in overlay["types"].values()}
    theirs = {spec["tf_type"]: spec for spec in FAKE_JSON["types"].values()}
    assert mine == theirs
    # curated per-type keys win over the generated ones
    base = _fake_base()
    base["types"] = {"fake:fake_parent": {"list_complete": True, "list_config": {}}}
    parent = plain_overlay(entries, base)["types"]["fake:fake_parent"]
    assert parent["list_complete"] is True and parent["list_config"] == {}
    with pytest.raises(ValueError, match="not in the bundle"):
        plain_overlay(entries, {**_fake_base(), "types": {"fake:nope": {}}})
    with pytest.raises(ValueError, match="needs global_config"):
        plain_overlay(entries, {k: v for k, v in _fake_base().items() if k != "global_config"})


def test_rg11_generated_overlay_drives_the_engine(monkeypatch, tmp_path, plain_cloud, control):
    """The generated overlay serves a lifecycle through the plain path: create
    with markers, owner search (each listed object read), read, delete."""
    generated, curated = _fake_layers(monkeypatch)
    result = build([generated, curated], ns="fake", version="0")
    overlay = plain_overlay(result.entries, _fake_base())
    client = BackendClient("fake", [sys.executable, "-m", "buldoz_fake.provider"],
                           env=provider_env(plain_cloud), plain_overlay=overlay).start()
    try:
        done = client.apply(BACKEND, INSTANCE, op="create", type_name="fake:fake_tagged",
                            desired={"Name": "gen", "Size": 1}, ownership_tags=MARKERS)
        owner = {"by_owner": {"store": MARKERS["buldoz:managed-by"], "stack": MARKERS["buldoz:stack"]}}
        [slot] = client.observe(BACKEND, INSTANCE, [{"type": "fake:fake_tagged", **owner}])
        assert [o["pid"] for o in slot["observations"]] == [done.pid]
        [slot] = client.observe(BACKEND, INSTANCE, [{"type": "fake:fake_tagged", "by_ids": [done.identifier]}])
        assert slot["observations"][0]["properties"]["Name"] == "gen"
        client.apply(BACKEND, INSTANCE, op="delete", type_name="fake:fake_tagged", identifier=done.identifier,
                     prior={"observed": slot["observations"][0]["properties"]})
        assert control.control("objects", type="fake:Tagged") == []
    finally:
        client.close()


# --------------------------------------------------------------------------- RG-12 a recorded provider schema


def test_rg12_recorded_random_schema_builds_offline(tmp_path):
    layer = tfplugin_layer(RANDOM, ns="tfrandom")
    assert layer.skipped == {"tfrandom:random_bytes": "no id attribute and no identity schema attribute required "
                                                      "for import among the resource's attributes"}
    assert layer.notes == []
    first = build([layer], ns="tfrandom", version="3.6.3", out_dir=tmp_path / "a")
    again = build([tfplugin_layer(RANDOM, ns="tfrandom")], ns="tfrandom", version="3.6.3", out_dir=tmp_path / "b")
    assert first.root == again.root == RANDOM_ROOT  # deterministic (RG-01), and pinned
    assert first.skipped == {"tfrandom:random_bytes": [layer.skipped["tfrandom:random_bytes"]]}
    assert load_recording(RANDOM)["GetFunctions"] == {} and first.functions == {}  # served, none declared

    bundle = Bundle.open(tmp_path / "a", expected_root=first.root)
    assert bundle.types() == [f"tfrandom:random_{n}" for n in
                              ("id", "integer", "password", "pet", "shuffle", "string", "uuid")]
    password = bundle.entry("tfrandom:random_password")
    assert password["identity"] == {"primary": [["id"]], "location": "regional", "assigned": "provider"}
    assert password["ownership"] == {"strategy": "state_only", "idempotency": "none"}
    assert password["observe"] == {"bulk": False, "selectors": ["by_ids"], "tag_filter": "none"}
    assert password["read_only"] == [["bcrypt_hash"], ["id"], ["result"]]
    assert password["properties"]["/result"] == {"sensitive": True}
    assert password["properties"]["/lower"] == {"provider_computed": True}
    assert password["schema"]["required"] == ["length"]
    assert password["schema"]["properties"]["keepers"]["additionalProperties"] == {"type": "string"}
    assert password["names"]["/number"] == "number"
    shuffle = bundle.entry("tfrandom:random_shuffle")["schema"]["properties"]
    assert shuffle["input"]["type"] == "array" and shuffle["input"]["items"] == {"type": "string"}
    assert bundle.entry("tfrandom:random_shuffle")["methods"] == {"/input": "input"}  # add_input (12 § A9)

    # MPL content keeps its notice: the bundle's NOTICE.md, the manifest's layer source, provenance
    notice = (tmp_path / "a" / "NOTICE.md").read_text("utf-8")
    assert "registry.opentofu.org/hashicorp/random 3.6.3" in notice and "Mozilla Public License, v. 2.0" in notice
    manifest = json.loads((tmp_path / "a" / "manifest.json").read_text("utf-8"))
    assert manifest["layers"][0]["source"] == \
        "hashicorp-random-3.6.3.json (registry.opentofu.org/hashicorp/random 3.6.3, MPL-2.0)"
    provenance = json.loads((tmp_path / "a" / "provenance.json").read_text("utf-8"))
    assert provenance["entries"]["tfrandom:random_id"]["/schema"] == \
        {"layer": "generated", "source": "hashicorp-random-3.6.3.json#random_id"}

    # implied cty types: the generated schema stands for the provider's wire type
    response = schemas_from_recording(load_recording(RANDOM)).provider_schema
    for type_name in bundle.types():
        block = response.resource_schemas[type_name.split(":", 1)[1]].block
        assert implied_type(bundle.entry(type_name)["schema"]) == strip_optional(cty.block_type(block))

    # the overlay generated from the bundle is WP-01's hand-written one, for every type
    base = {"kind": "tfrandom", "provider": "registry.opentofu.org/hashicorp/random", "launch": {"auto_mtls": False},
            "identity_config": [],
            "ownership_codec": {"keys": {"managed_by": "buldoz:managed-by", "stack": "buldoz:stack",
                                         "address": "buldoz:address"},
                                "value_charset": ".", "value_max": 256, "case_sensitive": True}}
    overlay = plain_overlay({t: bundle.entry(t) for t in bundle.types()}, base)
    assert overlay["types"]["tfrandom:random_id"] == {"tf_type": "random_id", "identity": ["id"]}
    assert all(spec == {"tf_type": t.split(":")[1], "identity": ["id"]} for t, spec in overlay["types"].items())


def test_rg12_recording_round_trips_and_needs_a_licence():
    doc = load_recording(RANDOM)
    schemas = schemas_from_recording(doc)
    assert schemas.protocol == 5 and schemas.identity == b""
    assert record(schemas, provider=doc["provider"], version=doc["version"], licence=doc["licence"]) == doc
    with pytest.raises(ValueError, match="licence"):
        schemas_from_recording({**doc, "licence": ""})


# --------------------------------------------------------------------------- RG-13 the recording is the provider's


def _semantic(doc: dict) -> dict:
    """A recording without the order of GetMetadata's lists (the provider's map order)."""
    out = copy.deepcopy(doc)
    for value in (out.get("GetMetadata") or {}).values():
        if isinstance(value, list):
            value.sort(key=lambda v: json.dumps(v, sort_keys=True))
    return out


@pytest.mark.skipif(os.environ.get("BULDOZ_TEST_REAL_PROVIDERS") != "1",
                    reason="BULDOZ_TEST_REAL_PROVIDERS!=1 (needs network)")
def test_rg13_recording_equals_the_live_provider_and_its_overlay_works(tmp_path):
    from buldoz_provider.install import install
    from buldoz_registry.tfplugin import fetch

    path, _ = install("registry.opentofu.org/hashicorp/random", "3.6.3")
    doc = load_recording(RANDOM)
    live = record(fetch([str(path)]), provider=doc["provider"], version=doc["version"], licence=doc["licence"])
    assert _semantic(live) == _semantic(doc)

    result = build([tfplugin_layer(RANDOM, ns="tfrandom")], ns="tfrandom", version="3.6.3")
    overlay = plain_overlay(result.entries, {
        "kind": "tfrandom", "provider": doc["provider"], "launch": {"auto_mtls": False}, "identity_config": [],
        "ownership_codec": {"keys": {"managed_by": "buldoz:managed-by", "stack": "buldoz:stack",
                                     "address": "buldoz:address"},
                            "value_charset": ".", "value_max": 256, "case_sensitive": True}})
    client = BackendClient("tfrandom", [str(path)], plain_overlay=load_overlay(overlay)).start()
    try:
        done = client.apply("r", {}, op="create", type_name="tfrandom:random_password", desired={"length": 12})
        assert len(done.properties["result"]) == 12
        [slot] = client.observe("r", {}, [{"type": "tfrandom:random_password", "by_ids": [done.identifier]}])
        assert slot["observations"][0]["pid"] == done.pid
    finally:
        client.close()
