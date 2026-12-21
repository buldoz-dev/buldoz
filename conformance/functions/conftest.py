"""Fixtures of the provider-function tests (20): the fake's types and its
declared functions (docs/specs/m0/fake-functions) in one bundle."""

from __future__ import annotations

import copy

import pytest

from buldoz_core.registry import Bundle
from conftest import SPECS, load_json


@pytest.fixture(scope="session")
def fake_with_functions(tmp_path_factory):
    """(root, path) of a ``fake`` bundle holding the fake's types and functions."""
    from buldoz_registry import build, layer_from_docs, load_layer

    fake = Bundle.open(SPECS / "fake-registry")
    types = layer_from_docs("curated", [(copy.deepcopy(fake.entry(t)), f"{t}.json") for t in fake.types()],
                            load_json(SPECS / "fake-registry" / "normalizers" / "vectors.json"))
    out = tmp_path_factory.mktemp("fake-functions") / "bundle"
    result = build([types, load_layer("curated", SPECS / "fake-functions")], ns="fake", version="0", out_dir=out)
    return result.root, str(out)
