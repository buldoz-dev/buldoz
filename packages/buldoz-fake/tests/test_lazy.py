"""The provider surfaces load registry entries on first use (a provider of
thousands of types starts in the time it takes to read its index), and tag
property values work in both registry formats."""

from __future__ import annotations

from pathlib import Path

import pytest

from buldoz_fake.plain import Provider
from buldoz_fake.registry import FakeRegistry
from buldoz_fake.tags import tag_map, tags_in_format, tags_list

REGISTRY = Path(__file__).resolve().parents[3] / "docs" / "specs" / "m0" / "fake-registry"


def test_registry_and_plain_surface_read_entries_on_first_use():
    registry = FakeRegistry(REGISTRY)
    plain = Provider(registry, None)
    assert registry.bundle._entries == {}  # noqa: SLF001 - nothing read but the index
    assert "fake:Tagged" in registry.types and len(registry.types) == len(registry.bundle.index)
    assert registry.get("fake:Tagged").primary == ["Id"]
    assert set(registry.bundle._entries) == {"fake:Tagged"}  # noqa: SLF001
    assert plain._spec("fake_tagged").name == "fake:Tagged"  # noqa: SLF001
    assert plain._resource_types["fake_tagged"] is plain._resource_types["fake_tagged"]  # noqa: SLF001 - cached
    assert plain._resource_types.get("fake_nope") is None  # noqa: SLF001
    with pytest.raises(KeyError):
        registry.get("fake:Nope")
    assert registry.children_of("fake:Parent") == [("fake:Rule", "ParentId")]


def test_tag_values_in_both_formats():
    assert tag_map([{"Key": "a", "Value": "1"}]) == tag_map({"a": "1"}) == {"a": "1"}
    assert tag_map(None) == {}
    assert tags_in_format({"b": "2", "a": "1"}, "map") == {"a": "1", "b": "2"}
    assert tags_in_format({"a": "1"}, "list_kv") == tags_list({"a": "1"}) == [{"Key": "a", "Value": "1"}]


def test_plain_schema_union_types_are_dynamic():
    """CloudFormation schemas have properties typed ``["string", "object"]``: dynamic in tfplugin6."""
    import dataclasses

    from buldoz_fake.plain import tf_schema

    spec = FakeRegistry(REGISTRY).get("fake:Tagged")
    schema = {**spec.entry["schema"], "properties": {**spec.entry["schema"]["properties"],
                                                     "Union": {"type": ["string", "object"]}}}
    union = dataclasses.replace(spec, entry={**spec.entry, "schema": schema})
    attributes = {a.name: a.type for a in tf_schema(union).block.attributes}
    assert attributes["Union"] == b'"dynamic"' and attributes["Id"] == b'"string"'
