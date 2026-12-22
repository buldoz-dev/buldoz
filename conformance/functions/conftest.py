"""Fixtures of the provider-function tests (20): the fake bundle, which holds
the fake's types and its declared functions (docs/specs/m0/fake-functions,
a curated layer of the fake registry since FN5)."""

from __future__ import annotations

import pytest

from conftest import SPECS, load_json


@pytest.fixture(scope="session")
def fake_with_functions():
    """(root, path) of a ``fake`` bundle holding the fake's types and functions."""
    path = SPECS / "fake-registry"
    return load_json(path / "manifest.json")["root"], str(path)
