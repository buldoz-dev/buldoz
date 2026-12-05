"""RG-05 (normalizer vectors, shared with the Rust engine) and RG-06 (a
normalizer fix changes the diff without migrating state)."""

from __future__ import annotations

import pytest

import adapter
from conftest import FIXTURES, SPECS, load_json

FAKE = load_json(SPECS / "fake-registry" / "normalizers" / "vectors.json")["normalizers"]
CATALOG = load_json(FIXTURES / "normalizers" / "catalog.json")


def _cases():
    for source, table in (("fake-bundle", FAKE), ("catalog", CATALOG["normalizers"])):
        for name, vectors in table.items():
            for i, vector in enumerate(vectors):
                yield pytest.param(name, vector, id=f"{source}:{name}:{i}")
    for i, vector in enumerate(CATALOG["cel"]):
        yield pytest.param(vector["ref"], vector, id=f"catalog:cel:{i}")


@pytest.mark.parametrize(("ref", "vector"), list(_cases()))
def test_rg05_vector(ref, vector):
    assert adapter.normalize(ref, vector["input"], vector.get("args"), vector.get("ctx")) == vector["output"]


def test_every_catalog_normalizer_has_vectors():
    covered = set(FAKE) | set(CATALOG["normalizers"])
    expected = {"json_semantic@1", "iam_policy@1", "iam_principal@1", "case_insensitive@1", "set@1", "cidr@1",
                "dns_name@1", "arn_or_name@1", "number_string@1", "duration@1", "trim@1"}
    assert expected <= covered


def test_unknown_normalizer_is_refused():
    with pytest.raises(adapter.Rejected):
        adapter.normalize("nope@1", "x")


def test_rg06_binding_a_normalizer_changes_the_diff_without_migration():
    """State stores raw values (03): the same stored applied/observed pair
    differs without the normalizer and is equal once it is bound."""
    applied_raw, observed_raw = "10.0.1.5/24", "10.0.1.0/24"  # as sent / as received, unchanged in state
    assert applied_raw != observed_raw  # before: a perpetual diff
    applied = adapter.normalize("cidr@1", applied_raw)
    observed = adapter.normalize("cidr@1", observed_raw)
    assert applied == observed  # after binding cidr@1: equal, nothing in state was rewritten
