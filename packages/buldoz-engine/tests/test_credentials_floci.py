"""``assume_role`` and ``profile:<name>`` (10, #40) against Floci's STS: the
sessions are real ones, whose identity STS itself answers.

Skipped unless ``BULDOZ_TEST_FLOCI_ENDPOINT`` names a local Floci (README §
Providers); the endpoint reaches botocore through ``AWS_ENDPOINT_URL``."""

from __future__ import annotations

import json
import os
import time
import uuid
from urllib.parse import urlparse

import pytest

from buldoz_engine.credentials import CredentialSources

ENDPOINT = os.environ.get("BULDOZ_TEST_FLOCI_ENDPOINT", "")
ACCOUNT = "000000000000"  # Floci's default account

pytestmark = pytest.mark.skipif(not ENDPOINT, reason="BULDOZ_TEST_FLOCI_ENDPOINT not set (Floci not running)")


@pytest.fixture
def floci(monkeypatch, tmp_path):
    if urlparse(ENDPOINT).hostname not in ("127.0.0.1", "localhost", "::1"):
        raise RuntimeError(f"BULDOZ_TEST_FLOCI_ENDPOINT must be a local Floci URL, got {ENDPOINT!r}")
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ENDPOINT_URL", ENDPOINT)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")  # the ambient chain's keys: Floci's root
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    import botocore.session

    session = botocore.session.Session()
    role = f"bdz-i40-{uuid.uuid4().hex[:8]}"
    trust = {"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Principal": {"AWS": f"arn:aws:iam::{ACCOUNT}:root"}, "Action": "sts:AssumeRole"}]}
    iam = session.create_client("iam", region_name="us-east-1")
    iam.create_role(RoleName=role, AssumeRolePolicyDocument=json.dumps(trust))
    yield session, f"arn:aws:iam::{ACCOUNT}:role/{role}", tmp_path
    iam.delete_role(RoleName=role)


def _caller(session, creds) -> str:
    sts = session.create_client("sts", region_name="eu-west-3", aws_access_key_id=creds["access_key_id"],
                                aws_secret_access_key=creds["secret_access_key"],
                                aws_session_token=creds.get("session_token"))
    return sts.get_caller_identity()["Arn"]


def test_assume_role_from_the_ambient_chain(floci):
    session, role_arn, _ = floci
    sources = CredentialSources(session_name="buldoz-01JFLOCI")
    issued = sources({"source": "assume_role", "role_arn": role_arn, "external_id": "ext-0001", "duration": 900,
                      "region": "eu-west-3"}, "aws.member", "observe")
    assert _caller(session, issued) == f"arn:aws:sts::{ACCOUNT}:assumed-role/{role_arn.rsplit('/', 1)[1]}/buldoz-01JFLOCI"
    assert issued.expires_at == pytest.approx(time.time() + 900, abs=60)


def test_profile_with_a_role_chain(floci):
    """``role_arn`` + ``source_profile``: botocore assumes the role from the
    source profile's keys; the engine hands the session and its expiry."""
    session, role_arn, tmp_path = floci
    (tmp_path / "credentials").write_text("[management]\naws_access_key_id = test\naws_secret_access_key = test\n")
    (tmp_path / "config").write_text(f"[profile member]\nrole_arn = {role_arn}\nsource_profile = management\n"
                                     "role_session_name = buldoz-profile\nregion = eu-west-3\n")
    issued = CredentialSources()({"source": "profile:member"}, "aws.member", "apply")
    assert issued["session_token"] and issued.expires_at is not None and issued.expires_at > time.time()
    assert _caller(session, issued).endswith(f"assumed-role/{role_arn.rsplit('/', 1)[1]}/buldoz-profile")
