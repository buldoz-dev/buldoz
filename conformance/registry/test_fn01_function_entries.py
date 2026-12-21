"""FN-01, bundle half (20 § Conformance, build-order step FN1): function
entries in a registry bundle validate against function-entry.schema.json,
index keys with ``::`` after the namespace map to them, the root hash covers
them, building twice gives the same root. The fake's types
(docs/specs/m0/fake-registry) and its functions (docs/specs/m0/fake-functions)
in one bundle; schemas checked with ``jsonschema`` from the spec files, not
through the engine's packaged copy. The stub half (``ns.fn.*``, ``bdz sdk
stubs``) is FN5."""

from __future__ import annotations

import copy
import hashlib
import json

from jsonschema import Draft202012Validator

from buldoz_core.registry import Bundle
from buldoz_engine.function_entries import function_entry, function_refs, type_refs
from buldoz_registry import build, layer_from_docs, load_layer
from conftest import SPECS, load_json

FAKE = SPECS / "fake-registry"
FUNCTIONS = SPECS / "fake-functions"
SCHEMA = Draft202012Validator(load_json(SPECS / "function-entry.schema.json"))


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _layers(functions=None):
    bundle = Bundle.open(FAKE)
    types = layer_from_docs("curated", [(copy.deepcopy(bundle.entry(t)), f"{t}.json") for t in bundle.types()],
                            load_json(FAKE / "normalizers" / "vectors.json"))
    return [types, functions or load_layer("curated", FUNCTIONS)]


def test_fn01_function_entries_in_the_bundle(tmp_path):
    result = build(_layers(), ns="fake", version="0", out_dir=tmp_path / "b")
    out = tmp_path / "b"
    raw_index = (out / "index.json").read_bytes()
    index = json.loads(raw_index)
    declared = {load_json(p)["function"]: load_json(p) for p in FUNCTIONS.glob("*.json")}

    assert function_refs(index) == sorted(declared)
    assert type_refs(index) == Bundle.open(FAKE).types()
    for ref, entry_hash in ((r, index[r]) for r in function_refs(index)):
        data = (out / "functions" / f"{entry_hash.split(':', 1)[1]}.json").read_bytes()
        assert _sha(data) == entry_hash  # content-addressed, stored as its JCS bytes
        entry = json.loads(data)
        assert list(SCHEMA.iter_errors(entry)) == [], ref
        assert entry == declared[ref]
    manifest = load_json(out / "manifest.json")
    assert manifest["root"] == _sha(raw_index.rstrip(b"\n")) == result.root  # the root is the index's hash
    assert sorted(load_json(out / "provenance.json")["entries"]) == sorted(index)

    # the loaders: buldoz-core opens it (root verified), the engine loads function entries lazily
    reads: list[str] = []
    bundle = Bundle.open(out, expected_root=result.root, on_read=lambda p: reads.append(p.name))
    assert reads == ["manifest.json", "index.json"]
    assert function_entry(bundle, "fake::concat") == declared["fake::concat"]
    assert reads[2:] == [f"{index['fake::concat'].split(':', 1)[1]}.json"]


def test_fn01_root_covers_function_entries_and_builds_are_deterministic(tmp_path):
    first = build(_layers(), ns="fake", version="0", out_dir=tmp_path / "a")
    again = build(_layers(), ns="fake", version="0", out_dir=tmp_path / "b")
    assert first.root == again.root
    for name in ("index.json", "manifest.json", "provenance.json"):
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()

    docs = [(load_json(p), p.name) for p in sorted(FUNCTIONS.glob("*.json"))]
    docs = [({**d, "summary": d["summary"] + " (changed)"} if d["function"] == "fake::echo" else d, s)
            for d, s in docs]
    changed = build(_layers(layer_from_docs("curated", docs)), ns="fake", version="0", out_dir=tmp_path / "c")
    assert changed.root != first.root
    a, c = load_json(tmp_path / "a" / "index.json"), load_json(tmp_path / "c" / "index.json")
    assert {k for k in a if a[k] != c[k]} == {"fake::echo"}  # only that entry's hash, and the root

    alone = build(_layers()[:1], ns="fake", version="0")
    # no functions: the bundle of before functions (the fixture's types layer, FN5); with them, the fixture
    assert alone.root == Bundle.open(FAKE).manifest["layers"][0]["hash"]
    assert build(_layers(), ns="fake", version="2026.12.0").root == Bundle.open(FAKE).root
