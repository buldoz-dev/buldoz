"""Post-apply perpetual-diff check (suspects.py, step 16)."""

from __future__ import annotations

from buldoz_engine.suspects import perpetual_diff_suspects

ENTRY = {
    "read_only": [["Arn"]],
    "write_only": [["Password"]],
    "ownership": {"strategy": "tags", "tag_property": ["Tags"], "tag_format": "list_kv"},
    "properties": {
        "/Mode": {"normalize": ["case_insensitive@1"]},
        "/Cidr": {"normalize": ["cidr@1"]},
        "/Size": {"default": 1},
        "/Token": {"sensitive": True},
    },
}


def _check(sent, returned):
    return perpetual_diff_suspects(address="a", type_name="fake:T", entry=ENTRY, sent=sent, returned=returned,
                                   ctx={})


def test_normalized_equivalents_and_defaults_are_not_suspects():
    assert _check({"Mode": "fast", "Cidr": "10.0.0.1/24", "Size": 1},
                  {"Mode": "FAST", "Cidr": "10.0.0.0/24", "Arn": "arn:x"}) == []


def test_spelling_difference_without_normalizer_and_ignored_field_are_suspects():
    found = _check({"Name": "web", "Size": 3}, {"Name": "WEB"})
    assert [(s["path"], s["sent"], s["returned"]) for s in found] == [(["Name"], "web", "WEB"), (["Size"], 3, None)]


def test_tags_compare_only_the_keys_sent_and_secrets_are_never_compared():
    sent = {"Tags": [{"Key": "team", "Value": "core"}], "Password": "p", "Token": "t",
            "Ref": {"$t": "hmac", "k": "plan", "v": "x"}}
    returned = {"Tags": [{"Key": "other", "Value": "x"}, {"Key": "team", "Value": "core"}]}
    assert _check(sent, returned) == []
    found = _check({"Tags": [{"Key": "team", "Value": "core"}]}, {"Tags": [{"Key": "team", "Value": "Core"}]})
    assert [s["path"] for s in found] == [["Tags", "team"]]
