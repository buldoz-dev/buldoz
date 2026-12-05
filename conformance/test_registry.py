"""RG-01, RG-04 (07-conformance.md § Registry) against the fake bundle and
bundles built from its entries. RG-03 (lazy loading) is an implementation
property: packages/buldoz-core/tests/test_registry.py."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest

import adapter
from conftest import SPECS, load_json

FAKE = SPECS / "fake-registry"


def _fake_entries() -> list[dict]:
    index = load_json(FAKE / "index.json")
    return [load_json(FAKE / "types" / (h.split(":", 1)[1] + ".json")) for h in index.values()]


def test_fake_bundle_opens_and_every_entry_verifies():
    bundle = adapter.open_bundle(str(FAKE))
    assert bundle.ns == "fake" and len(bundle.types()) == 12
    for type_name in bundle.types():
        assert bundle.entry(type_name)["type"] == type_name


def test_rg01_building_twice_gives_the_same_root_and_bytes(tmp_path):
    entries = _fake_entries()
    root_a = adapter.build_bundle(str(tmp_path / "a"), "fake", "2026.12.0", entries)
    root_b = adapter.build_bundle(str(tmp_path / "b"), "fake", "2026.12.0", list(reversed(entries)))
    assert root_a == root_b == load_json(FAKE / "manifest.json")["root"]
    for f in (tmp_path / "a").rglob("*.json"):
        assert f.read_bytes() == (tmp_path / "b" / f.relative_to(tmp_path / "a")).read_bytes()


def test_rg01_changing_one_property_changes_only_that_entry_and_the_root(tmp_path):
    entries = _fake_entries()
    root = adapter.build_bundle(str(tmp_path / "a"), "fake", "v", entries)
    changed = copy.deepcopy(entries)
    target = next(e for e in changed if e["type"] == "fake:Tagged")
    target["timeouts"] = {**target.get("timeouts", {}), "create": "PT45M"}
    root2 = adapter.build_bundle(str(tmp_path / "b"), "fake", "v", changed)
    assert root2 != root
    index_a = json.loads((tmp_path / "a" / "index.json").read_text())
    index_b = json.loads((tmp_path / "b" / "index.json").read_text())
    assert {t for t in index_a if index_a[t] != index_b[t]} == {"fake:Tagged"}


@pytest.fixture
def copied(tmp_path) -> Path:
    dest = tmp_path / "bundle"
    shutil.copytree(FAKE, dest)
    return dest


def _codes(fn) -> list[str]:
    with pytest.raises(adapter.RegistryRejected) as excinfo:
        fn()
    return excinfo.value.codes


def test_rg04_tampered_entry_refused_on_access(copied):
    index = load_json(copied / "index.json")
    file = copied / "types" / (index["fake:Named"].split(":", 1)[1] + ".json")
    entry = json.loads(file.read_text())
    entry["timeouts"] = {"create": "PT1S"}
    file.write_text(json.dumps(entry))
    bundle = adapter.open_bundle(str(copied))  # root still matches: entries load lazily
    assert _codes(lambda: bundle.entry("fake:Named")) == ["registry.entry_hash_mismatch"]
    assert bundle.entry("fake:Tagged")["type"] == "fake:Tagged"  # others unaffected


def test_rg04_tampered_index_refused_on_open(copied):
    index = load_json(copied / "index.json")
    index["fake:Extra"] = index["fake:Tagged"]
    (copied / "index.json").write_bytes(adapter.canonicalize(dict(sorted(index.items()))))
    assert _codes(lambda: adapter.open_bundle(str(copied))) == ["registry.root_mismatch"]


def test_rg04_pinned_root_must_match():
    assert _codes(lambda: adapter.open_bundle(str(FAKE), expected_root="sha256:" + "0" * 64)) == [
        "registry.root_mismatch"
    ]


def test_index_not_in_jcs_form_is_refused(copied):
    index = load_json(copied / "index.json")
    (copied / "index.json").write_text(json.dumps(index, indent=2))
    assert _codes(lambda: adapter.open_bundle(str(copied))) == ["registry.index_invalid"]


def test_missing_entry_file_and_unknown_type(copied):
    index = load_json(copied / "index.json")
    (copied / "types" / (index["fake:Slow"].split(":", 1)[1] + ".json")).unlink()
    bundle = adapter.open_bundle(str(copied))
    assert _codes(lambda: bundle.entry("fake:Slow")) == ["registry.entry_missing"]
    assert _codes(lambda: bundle.entry("fake:Nope")) == ["registry.unknown_type"]
