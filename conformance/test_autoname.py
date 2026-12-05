"""FE-16, engine half (12 § A5): autoname resolution vectors."""

from __future__ import annotations

import pytest

import adapter
from conftest import FIXTURES, load_json

VECTORS = load_json(FIXTURES / "autoname" / "vectors.json")


@pytest.mark.parametrize("case", VECTORS["cases"], ids=[c["id"] for c in VECTORS["cases"]])
def test_fe16_autoname_vector(case):
    assert adapter.resolve_autoname(case) == case["expected"]


@pytest.mark.parametrize("case", VECTORS["errors"], ids=[c["id"] for c in VECTORS["errors"]])
def test_fe16_autoname_refused(case):
    with pytest.raises(adapter.Rejected):
        adapter.resolve_autoname(case)


def test_fe16_properties():
    by_id = {c["id"]: c for c in VECTORS["cases"]}
    same = dict(by_id["lower-gen0"])
    assert adapter.resolve_autoname(same) == adapter.resolve_autoname(dict(same))  # deterministic
    assert by_id["lower-gen0"]["expected"] != by_id["lower-gen1-new-name"]["expected"]  # replace → new name
    assert by_id["fifo-ending-applies"]["expected"].endswith(".fifo")
    assert not by_id["fifo-ending-skipped"]["expected"].endswith(".fifo")
    assert len(by_id["max-len-exact"]["expected"]) == by_id["max-len-exact"]["spec"]["max_len"]
