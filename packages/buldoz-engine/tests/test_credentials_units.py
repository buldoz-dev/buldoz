"""Unit checks of credentials per phase (10, step 12); behaviour end to end is CR-* in conformance."""

import json

import pytest

from buldoz_engine.credentials import (
    CredentialError,
    SecretValues,
    credential_spec,
    fetch_credentials,
    secret_refs,
)


def test_resolution_order_backend_phase_then_backend_default_then_global():
    config = {
        "default": {"default": {"source": "static", "credentials": {"n": "dd"}},
                    "apply": {"source": "static", "credentials": {"n": "d-apply"}}},
        "aws.paris": {"observe": {"source": "static", "credentials": {"n": "b-observe"}},
                      "default": {"source": "static", "credentials": {"n": "b-default"}}},
    }
    assert credential_spec(config, "aws.paris", "observe")["credentials"]["n"] == "b-observe"
    assert credential_spec(config, "aws.paris", "apply")["credentials"]["n"] == "b-default"
    assert credential_spec(config, "aws.ohio", "apply")["credentials"]["n"] == "d-apply"
    assert credential_spec(config, "aws.ohio", "observe")["credentials"]["n"] == "dd"
    assert credential_spec({}, "aws.ohio", "observe") == {"source": "ambient"}
    assert credential_spec(None, "x", "apply") == {"source": "ambient"}


def test_sources(tmp_path):
    assert fetch_credentials({"source": "ambient"}, "b", "apply") is None
    assert fetch_credentials({"source": "static", "credentials": {"a": 1}}, "b", "apply") == {"a": 1}
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"session": "s1", "secret_key": "TOPSECRET"}))
    assert fetch_credentials({"source": "file", "path": str(path)}, "b", "apply")["session"] == "s1"
    path.write_text(json.dumps({"session": "s2", "secret_key": "TOPSECRET"}))  # a refresh reads it again
    assert fetch_credentials({"source": "file", "path": str(path)}, "b", "apply")["session"] == "s2"


def test_failures_name_the_phase_never_the_content(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("TOPSECRET not json")
    with pytest.raises(CredentialError) as exc:
        fetch_credentials({"source": "file", "path": str(path)}, "aws.paris", "apply")
    assert "phase apply of backend aws.paris" in str(exc.value) and "TOPSECRET" not in str(exc.value)
    with pytest.raises(CredentialError, match="missing"):
        fetch_credentials({"source": "file", "path": str(tmp_path / "missing.json")}, "b", "observe")
    with pytest.raises(CredentialError, match="not implemented yet"):
        fetch_credentials({"source": "web_identity"}, "b", "apply")
    with pytest.raises(CredentialError, match="role_arn"):
        fetch_credentials({"source": "assume_role"}, "b", "apply")
    with pytest.raises(CredentialError, match="profile:<name>"):
        fetch_credentials({"source": "profile"}, "b", "apply")
    with pytest.raises(CredentialError, match="unknown credential source"):
        fetch_credentials({"source": "carrier-pigeon"}, "b", "apply")


def test_secret_values_explicit_first_and_absent_refs_are_missing_keys():
    values = SecretValues({"env:DB": "pw"})
    assert values["env:DB"] == "pw" and "env:DB" in values
    assert "env:OTHER" not in values and "ssm:/x" not in values  # no provider: absent, not an error
    with pytest.raises(KeyError):
        values["ssm:/x"]


def test_secret_refs_finds_secrets_hmacs_and_unresolved_secrets():
    plan = {"after": {"P": {"$t": "unknown", "from": {"address": "s", "path": ["P"]}, "secret": "ssm:/a"},
                      "Q": [{"$t": "hmac", "k": "k", "v": "00", "ref": "ssm:/b"}],
                      "R": {"$t": "secret", "ref": "env:C"}, "S": {"$t": "unknown", "from": {}}}}
    assert secret_refs(plan) == {"ssm:/a", "ssm:/b", "env:C"}
