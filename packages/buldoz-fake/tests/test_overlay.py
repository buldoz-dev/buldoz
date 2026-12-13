"""The checked-in plain-provider overlay of the fake matches its registry (step 17)."""

from __future__ import annotations

from pathlib import Path

from buldoz_engine.plain import classify, load_overlay
from buldoz_fake.overlay import OVERLAY_DIR, build, render
from buldoz_fake.registry import FakeRegistry

REGISTRY = Path(__file__).resolve().parents[3] / "docs" / "specs" / "m0" / "fake-registry"


def test_checked_in_overlay_is_generated_from_the_registry():
    expected = render(build(FakeRegistry(REGISTRY)))
    assert (OVERLAY_DIR / "fake.json").read_text("utf-8") == expected, \
        "regenerate: python -m buldoz_fake.overlay docs/specs/m0/fake-registry"


def test_overlay_loads_and_covers_every_fake_type():
    overlay = load_overlay(OVERLAY_DIR / "fake.json")
    assert set(overlay["types"]) == set(FakeRegistry(REGISTRY).types)
    assert overlay["types"]["fake:Named"]["global_config"] == ["region"]
    assert "tag_attribute" not in overlay["types"]["fake:Opaque"]


def test_fake_diagnostics_classify_to_their_class():
    table = load_overlay(OVERLAY_DIR / "fake.json")["diagnostics"]
    got = classify([{"summary": "QuotaExceeded: TooManyBuckets", "detail": "limit 10"}], table)
    assert got["class"] == "QuotaExceeded" and got["code"] == "TooManyBuckets"
