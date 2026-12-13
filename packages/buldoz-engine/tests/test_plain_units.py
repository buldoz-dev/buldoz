"""Units of the plain-provider fallback layer (step 17): overlay loading and
diagnostic classification."""

from __future__ import annotations

import json

import pytest

from buldoz_engine.plain import DEFAULT_PATTERNS, PlainOverlayError, classify, find_overlay, load_overlay

MINIMAL = {"kind": "acme", "identity_config": ["account"], "ownership_codec": {"keys": {}},
           "types": {"acme:Thing": {"tf_type": "acme_thing"}}}


@pytest.mark.parametrize(("summary", "detail", "expected"), [
    ("creating bucket", "operation error S3: CreateBucket, api error SlowDown: reduce your request rate", "Throttled"),
    ("Error: creating role", "EntityAlreadyExists: Role with name x already exists.", "AlreadyExists"),
    ("deleting subnet", "DependencyViolation: The subnet has dependencies", "DependencyViolation"),
    ("reading queue", "AccessDenied: not authorized to perform sqs:GetQueueAttributes", "Forbidden"),
    ("reading thing", "NoSuchEntity: The role cannot be found", "NotFound"),
    ("creating vpc", "VpcLimitExceeded: maximum number of VPCs reached", "QuotaExceeded"),
    ("calling api", "ExpiredToken: The security token included in the request is expired", "Transient"),
    ("Plugin did not respond", "the plugin crashed", "Fatal"),
])
def test_default_table(summary, detail, expected):
    got = classify([{"severity": "error", "summary": summary, "detail": detail}])
    assert got["class"] == expected
    assert got.get("refresh_credentials", False) == (expected == "Transient")


def test_overlay_rules_come_first_and_named_groups_fill_class_and_code():
    table = [{"match": r"^(?P<class>Invalid): (?P<code>\w+)$", "field": "summary", "class": "$class"}]
    got = classify([{"summary": "Invalid: BadName", "detail": "already exists"}], table)
    assert got == {"class": "Invalid", "code": "BadName", "message": "Invalid: BadName: already exists",
                   "refresh_credentials": False}


def test_field_restricts_the_match():
    table = [{"match": "boom", "field": "detail", "class": "Transient"}]
    assert classify([{"summary": "boom", "detail": "quiet"}], table)["class"] == "Fatal"
    assert classify([{"summary": "quiet", "detail": "boom"}], table)["class"] == "Transient"


def test_first_error_diagnostic_wins_warnings_ignored():
    diags = [{"severity": "warning", "summary": "throttled a bit"}, {"severity": "error", "summary": "kaboom"}]
    assert classify(diags)["class"] == "Fatal"


def test_default_patterns_compile_and_name_known_classes():
    assert all(rule["class"] for rule in DEFAULT_PATTERNS)


def test_load_overlay_checks(tmp_path):
    assert load_overlay(MINIMAL)["kind"] == "acme"
    with pytest.raises(PlainOverlayError, match="missing 'types'"):
        load_overlay({k: v for k, v in MINIMAL.items() if k != "types"})
    with pytest.raises(PlainOverlayError, match="needs a tf_type"):
        load_overlay({**MINIMAL, "types": {"acme:Thing": {}}})
    with pytest.raises(PlainOverlayError, match="unknown class"):
        load_overlay({**MINIMAL, "diagnostics": [{"match": "x", "class": "Oops"}]})
    path = tmp_path / "acme.json"
    path.write_text(json.dumps(MINIMAL), "utf-8")
    assert load_overlay(path) == MINIMAL


def test_find_overlay(tmp_path, monkeypatch):
    (tmp_path / "acme.json").write_text(json.dumps(MINIMAL), "utf-8")
    monkeypatch.delenv("BULDOZ_PLAIN_OVERLAYS", raising=False)
    assert find_overlay("acme") is None
    assert find_overlay("acme", [tmp_path]) == tmp_path / "acme.json"
    monkeypatch.setenv("BULDOZ_PLAIN_OVERLAYS", str(tmp_path))
    assert find_overlay("acme") == tmp_path / "acme.json"
    assert find_overlay("other") is None
