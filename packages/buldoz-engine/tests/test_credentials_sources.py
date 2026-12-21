"""The AWS credential sources of 10 (#40): ``assume_role`` and ``profile:<name>``,
offline — a stub STS for AssumeRole, shared config files in ``tmp_path`` for
profiles —, and their expiry (10 § Expiry during long runs). Floci's STS:
``test_credentials_floci.py``."""

from __future__ import annotations

import datetime as dt
import json
import stat
import sys
import time
from typing import Any

import pytest

from buldoz_engine.credentials import (
    REFRESH_MARGIN,
    CredentialError,
    CredentialSources,
    Issued,
    PhaseAuth,
)

ROLE = "arn:aws:iam::222222222222:role/OrganizationAccountAccessRole"
MANAGEMENT = {"access_key_id": "AKIAMANAGEMENT0001", "secret_access_key": "management-secret-0001"}


class StubSts:
    """``assume_role`` answers numbered sessions; records the base keys, region and parameters."""

    def __init__(self, lifetime: float = 3600.0, error: Exception | None = None):
        self.calls: list[dict[str, Any]] = []
        self.lifetime = lifetime
        self.error = error

    def __call__(self, base: Any, region: str) -> StubSts:
        self._context = {"base": None if base is None else dict(base), "region": region}
        return self

    def assume_role(self, **params: Any) -> dict[str, Any]:
        self.calls.append({**self._context, "params": params})
        if self.error is not None:
            raise self.error
        n = len(self.calls)
        expires = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=self.lifetime)
        return {"Credentials": {"AccessKeyId": f"ASIASESSION{n:04d}", "SecretAccessKey": f"session-secret-{n:04d}",
                                "SessionToken": f"session-token-{n:04d}", "Expiration": expires}}


class RecordingClient:
    """The provider side PhaseAuth talks to: what it was handed, and a WhoAmI."""

    def __init__(self) -> None:
        self.handed: list[tuple[str, str, dict[str, Any], float | None]] = []

    def update_credentials(self, backend_id: str, config: Any, phase: str, credentials: Any, *,
                           expires_at: float | None = None) -> None:
        self.handed.append((backend_id, phase, dict(credentials), expires_at))

    def forget_identity(self, backend_id: str, phase: str) -> None:
        pass

    def whoami(self, backend_id: str, config: Any, phase: str = "apply") -> dict[str, Any]:
        return {"principal": f"arn:aws:sts::222222222222:assumed-role/x/{phase}", "identity": {},
                "ownership_codec": None}


def _auth(config: dict[str, Any], sts: StubSts, **kwargs: Any) -> tuple[PhaseAuth, RecordingClient]:
    client = RecordingClient()
    backends = {"aws.member": {"kind": "aws", "config": {"partition": "aws", "account": "222222222222",
                                                         "region": "eu-west-3"}},
                "aws.other": {"kind": "aws", "config": {"partition": "aws", "account": "222222222222",
                                                        "region": "eu-west-3"}}}
    run_id = kwargs.pop("run_id", None)  # PhaseAuth names the sessions so when it makes the sources
    sources = CredentialSources(session_name=f"buldoz-{run_id}" if run_id else None, sts=sts)
    return PhaseAuth(config, {"aws": client}, backends, sources, **kwargs), client


# --------------------------------------------------------------------------- assume_role


def test_assume_role_from_a_base_hands_the_session_with_its_expiry():
    """The management account's credentials (here a `static` base) assume
    OrganizationAccountAccessRole in a member account: STS in the backend's
    region, the 10 parameters, the session handed with ``expires_at``."""
    sts = StubSts()
    secrets: list[str] = []
    config = {"aws.member": {"default": {
        "source": "assume_role", "role_arn": ROLE, "external_id": "ext-0001", "duration": "PT30M",
        "base": {"source": "static", "credentials": MANAGEMENT}}}}
    auth, client = _auth(config, sts, run_id="01JRUNID", on_secret=secrets.append)
    assert PhaseAuth(config, {}, {}, run_id="01JRUNID")._fetch.session_name == "buldoz-01JRUNID"
    who = auth.ensure("aws.member", "observe")
    assert who["principal"].endswith("/observe")
    [call] = sts.calls
    assert call["base"] == MANAGEMENT and call["region"] == "eu-west-3"
    assert call["params"] == {"RoleArn": ROLE, "RoleSessionName": "buldoz-01JRUNID", "DurationSeconds": 1800,
                              "ExternalId": "ext-0001"}
    [(backend, phase, creds, expires_at)] = client.handed
    assert (backend, phase) == ("aws.member", "observe")
    assert creds == {"access_key_id": "ASIASESSION0001", "secret_access_key": "session-secret-0001",
                     "session_token": "session-token-0001"}
    assert expires_at == pytest.approx(time.time() + 3600, abs=5)
    assert auth.expires_at("aws.member", "observe") == expires_at
    # 15: the secret parts reach the run's redactor, the key id does not need to
    assert {"session-secret-0001", "session-token-0001"} <= set(secrets)
    assert "ASIASESSION0001" not in secrets


def test_assume_role_defaults_ambient_base_session_name_duration_and_region():
    sts = StubSts()
    sources = CredentialSources(sts=sts)
    issued = sources({"source": "assume_role", "role_arn": ROLE}, "aws.member", "apply")
    [call] = sts.calls
    assert call["base"] is None  # ambient: the SDK's default chain builds the STS client
    assert call["region"] == "us-east-1"
    assert call["params"]["DurationSeconds"] == 3600 and "ExternalId" not in call["params"]
    assert call["params"]["RoleSessionName"].startswith("buldoz-")
    assert isinstance(issued, Issued) and issued.expires_at is not None


def test_a_chain_of_roles_asks_sts_in_order_with_each_session():
    """``base`` may itself be an assume_role (role chaining): the inner session
    signs the outer AssumeRole, in the same region."""
    sts = StubSts()
    sources = CredentialSources(sts=sts)
    spec = {"source": "assume_role", "role_arn": ROLE, "region": "eu-north-1",
            "base": {"source": "assume_role", "role_arn": "arn:aws:iam::111111111111:role/hop",
                     "base": {"source": "static", "credentials": MANAGEMENT}}}
    issued = sources(spec, "aws.member", "apply")
    first, second = sts.calls
    assert first["params"]["RoleArn"].endswith("role/hop") and first["base"] == MANAGEMENT
    assert second["params"]["RoleArn"] == ROLE and second["base"]["access_key_id"] == "ASIASESSION0001"
    assert first["region"] == second["region"] == "eu-north-1"
    assert issued["access_key_id"] == "ASIASESSION0002"


def test_sessions_are_shared_while_valid_and_asked_again_on_refresh():
    """Two backends (or phases) with the same source share one session; a
    refresh (10 § Expiry: an expired-token error) asks STS again."""
    sts = StubSts()
    spec = {"source": "assume_role", "role_arn": ROLE, "base": {"source": "static", "credentials": MANAGEMENT}}
    auth, client = _auth({"default": {"default": spec}}, sts)
    auth.ensure("aws.member", "observe")
    auth.ensure("aws.other", "observe")  # same region, same spec: the cached session
    assert len(sts.calls) == 1
    auth.refresh("aws", "aws.member", "observe")
    assert len(sts.calls) == 2
    assert client.handed[-1][2]["access_key_id"] == "ASIASESSION0002"


def test_fresh_refreshes_only_credentials_about_to_expire():
    """10 § Expiry during long runs: ``fresh`` (before an executor call or a
    read) is a no-op while the session has more than REFRESH_MARGIN left,
    then asks STS again and hands the new session over."""
    sts = StubSts(lifetime=REFRESH_MARGIN + 60)
    spec = {"source": "assume_role", "role_arn": ROLE, "base": {"source": "static", "credentials": MANAGEMENT}}
    auth, client = _auth({"default": {"default": spec}}, sts)
    auth.fresh("aws.member", "apply")  # nothing handed yet: ensure's job
    assert sts.calls == []
    auth.ensure("aws.member", "apply")
    auth.fresh("aws.member", "apply")
    assert len(sts.calls) == 1 and len(client.handed) == 1
    sts.lifetime = 3600
    auth._expires[("aws.member", "apply")] = time.time() + REFRESH_MARGIN - 1  # the run went on
    auth.fresh("aws.member", "apply")
    assert len(sts.calls) == 2 and client.handed[-1][2]["session_token"] == "session-token-0002"
    assert auth.expires_at("aws.member", "apply") == pytest.approx(time.time() + 3600, abs=5)
    auth.fresh("aws.member", "apply")
    assert len(sts.calls) == 2


def test_static_and_file_credentials_never_expire_so_fresh_does_nothing(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps(MANAGEMENT))
    auth, client = _auth({"default": {"default": {"source": "file", "path": str(path)}}}, StubSts())
    auth.ensure("aws.member", "apply")
    assert client.handed[0][3] is None and auth.expires_at("aws.member", "apply") is None
    auth.fresh("aws.member", "apply")
    assert len(client.handed) == 1


def test_assume_role_failures_name_the_role_never_a_secret():
    from botocore.exceptions import ClientError

    denied = ClientError({"Error": {"Code": "AccessDenied", "Message": "not authorized to perform sts:AssumeRole"}},
                         "AssumeRole")
    sources = CredentialSources(sts=StubSts(error=denied))
    spec = {"source": "assume_role", "role_arn": ROLE, "base": {"source": "static", "credentials": MANAGEMENT}}
    with pytest.raises(CredentialError) as exc:
        sources(spec, "aws.member", "apply")
    message = str(exc.value)
    assert "phase apply of backend aws.member" in message and ROLE in message and "AccessDenied" in message
    assert "management-secret-0001" not in message
    with pytest.raises(CredentialError, match="holds no AWS keys"):
        CredentialSources(sts=StubSts())({"source": "assume_role", "role_arn": ROLE,
                                          "base": {"source": "static", "credentials": {"account": "1"}}}, "b", "apply")
    with pytest.raises(CredentialError, match="duration"):
        CredentialSources(sts=StubSts())({"source": "assume_role", "role_arn": ROLE, "duration": "soon"}, "b", "apply")
    with pytest.raises(CredentialError, match="role_arn"):
        CredentialSources(sts=StubSts())({"source": "assume_role", "role_arn": "OrganizationAccountAccessRole"},
                                         "b", "apply")


def test_issued_credentials_never_show_their_values():
    issued = Issued({"access_key_id": "AKIA0001", "secret_access_key": "TOPSECRET"}, expires_at=1.0)
    assert "TOPSECRET" not in repr(issued) and "TOPSECRET" not in str(issued) and "TOPSECRET" not in f"{issued}"
    assert issued["secret_access_key"] == "TOPSECRET"


# --------------------------------------------------------------------------- profile:<name>


@pytest.fixture
def aws_files(tmp_path, monkeypatch):
    """Shared config and credentials files of their own; the environment's
    keys set to other values (a profile never reads them); no instance
    metadata service (a profile without keys must not fall back to it)."""
    config, credentials = tmp_path / "config", tmp_path / "credentials"
    config.write_text("")
    credentials.write_text("")
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_ROLE_ARN", "AWS_WEB_IDENTITY_TOKEN_FILE",
                 "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_CREDENTIALS_FULL_URI"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAFROMTHEENVIRON")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "environ-secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "environ-token")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    return config, credentials


def test_profile_with_static_keys_ignores_the_environment(aws_files):
    _, credentials = aws_files
    credentials.write_text("[dev]\naws_access_key_id = AKIAPROFILEDEV\naws_secret_access_key = dev-secret\n")
    issued = CredentialSources()({"source": "profile:dev"}, "aws.dev", "observe")
    assert issued == {"access_key_id": "AKIAPROFILEDEV", "secret_access_key": "dev-secret"}
    assert issued.expires_at is None


def test_profile_with_credential_process_carries_its_expiry(aws_files, tmp_path):
    config, _ = aws_files
    expires = (dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)).replace(microsecond=0)
    script = tmp_path / "creds.py"
    script.write_text("import json\nprint(json.dumps({'Version': 1, 'AccessKeyId': 'ASIAPROCESS',"
                      " 'SecretAccessKey': 'process-secret', 'SessionToken': 'process-token',"
                      f" 'Expiration': '{expires.isoformat().replace('+00:00', 'Z')}'}}))\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    config.write_text(f"[profile ci]\ncredential_process = {sys.executable} {script}\n")
    issued = CredentialSources()({"source": "profile:ci"}, "aws.ci", "apply")
    assert issued == {"access_key_id": "ASIAPROCESS", "secret_access_key": "process-secret",
                      "session_token": "process-token"}
    assert issued.expires_at == pytest.approx(expires.timestamp(), abs=1)


def test_a_missing_profile_or_one_without_keys_is_refused(aws_files):
    config, _ = aws_files
    with pytest.raises(CredentialError, match="'nope' not found"):
        CredentialSources()({"source": "profile:nope"}, "aws.dev", "observe")
    config.write_text("[profile empty]\nregion = eu-west-3\n")
    with pytest.raises(CredentialError, match="'empty' holds no credentials"):
        CredentialSources()({"source": "profile:empty"}, "aws.dev", "observe")


def test_a_profile_can_be_the_base_of_assume_role(aws_files):
    _, credentials = aws_files
    credentials.write_text("[management]\naws_access_key_id = AKIAMGMT\naws_secret_access_key = mgmt-secret\n")
    sts = StubSts()
    CredentialSources(sts=sts)({"source": "assume_role", "role_arn": ROLE, "base": "profile:management"},
                               "aws.member", "apply")
    assert sts.calls[0]["base"] == {"access_key_id": "AKIAMGMT", "secret_access_key": "mgmt-secret"}
