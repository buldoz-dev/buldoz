"""Credentials per phase (10, docs/plan/step12-credentials.md).

The program says *where* (backend config); this module says *as whom*. The
configuration is the ``[credentials]`` table of 13 (``buldoz.toml`` parsing
is step 18: until then it comes in ``run(settings={"credentials": …})``)::

    {"default": {"default": {"source": "ambient"}},
     "<backend id>": {"<phase>": {"source": …, …}, "default": {…}}}

Resolution order for (backend, phase) (10 § Configuration):
``"<backend>".<phase>`` → ``"<backend>".default`` → ``default.<phase>`` →
``default.default`` → ambient.

Sources implemented by the prototype:

- ``ambient``: nothing is handed to the provider; it uses its own default
  chain (the fake: the account the backend config names).
- ``static``: ``{"credentials": {...}}`` handed as is (tests).
- ``file``: ``{"path": "..."}``: a JSON object read at every fetch, so a
  refresh sees a new session (tests; also how a CI job can drop short-lived
  credentials next to the run). A missing or unreadable file is a fetch
  failure.

The AWS sources of 10 (#40), through botocore:

- ``profile:<name>``: the named AWS CLI/SDK profile of the shared config
  and credentials files (static keys, ``credential_process``, SSO,
  ``role_arn`` + ``source_profile`` chains). The ``AWS_ACCESS_KEY_ID``
  family of environment variables is not read (botocore skips it for an
  explicit profile), nor are the instance or container roles a profile
  without credentials would fall back to.
- ``assume_role``: STS ``AssumeRole`` with the credentials of ``base``
  (``"ambient"`` — the SDK default chain, environment variables included —,
  ``"profile:<name>"``, or a table holding any source, another
  ``assume_role`` included), ``role_arn``, optional ``external_id``,
  ``session_name`` (default ``buldoz-<run id>``), ``duration`` (seconds or
  ISO 8601, default 1 h) and ``region`` (the STS region; default the
  backend config's, else ``us-east-1``). E.g. the management account's
  credentials assuming ``OrganizationAccountAccessRole`` in a member account.

``web_identity`` is not implemented yet: refused with a clear message,
never silently treated as ambient.

Credentials that expire (STS sessions) carry ``expires_at``: handed to
Buldoz providers with ``UpdateCredentials``, and fetched again
``REFRESH_MARGIN`` seconds before it (``PhaseAuth.fresh``, 10 § Expiry
during long runs) as well as after a provider error flagged
``refresh_credentials``.

``PhaseAuth`` is the per-run object the engine asks before the first call of
a phase on a backend instance: it fetches the credentials, hands them to the
provider (``UpdateCredentials``), checks ``WhoAmI`` against the backend
config, and remembers the principal for ``runs.actor``. Credentials live in
memory only: nothing here is ever written to state, journal, plan, lock file
or logs (CR-06); their secret parts are handed to the run's redactor (15).
"""

from __future__ import annotations

import datetime as _dt
import json
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .backend import BackendClient, IdentityMismatch

__all__ = [
    "PHASES",
    "PROVIDER_PHASES",
    "REFRESH_MARGIN",
    "CredentialError",
    "CredentialSources",
    "CredentialsExpired",
    "Issued",
    "PhaseAuth",
    "credential_spec",
    "fetch_credentials",
]

PHASES = ("resolve", "observe", "secrets", "apply", "state_read", "state_write")
PROVIDER_PHASES = ("resolve", "observe", "secrets", "apply")  # state_* never reach a provider
_AMBIENT: Mapping[str, Any] = {"source": "ambient"}
_LATER = ("web_identity",)
REFRESH_MARGIN = 300.0  # seconds before expiry a phase's credentials are fetched again (10 § Expiry)
_DEFAULT_DURATION = 3600  # STS AssumeRole's own default
# what a profile without credentials falls back to in botocore's chain: never what `profile:<name>` means
_NOT_A_PROFILE = frozenset({"env", "iam-role", "container-role", "boto-config"})
# keys whose values are secrets (15 § Redaction), whatever the source
_SECRET_KEY_PARTS = ("secret", "token", "password")


class CredentialError(RuntimeError):
    """Credentials of a phase could not be obtained (fetch or refresh failed)."""

    def __init__(self, backend_id: str, phase: str, message: str):
        super().__init__(f"credentials for phase {phase} of backend {backend_id}: {message}")
        self.backend_id, self.phase = backend_id, phase


class CredentialsExpired(CredentialError):
    """Still expired after the one refresh 10 § Expiry allows: the run stops
    cleanly (journal entries stay open for ``recover``)."""


def credential_spec(config: Mapping[str, Any] | None, backend_id: str, phase: str) -> Mapping[str, Any]:
    """The source of (backend, phase) through 10's fallback chain."""
    config = config or {}
    for outer, inner in ((backend_id, phase), (backend_id, "default"), ("default", phase), ("default", "default")):
        section = config.get(outer)
        if isinstance(section, Mapping) and isinstance(section.get(inner), Mapping):
            return section[inner]
    return _AMBIENT


class Issued(dict):
    """Credentials handed to a provider (a plain mapping of their values),
    with ``expires_at`` (epoch seconds; None: they do not expire, or the
    source does not say). ``repr`` never shows the values (15)."""

    def __init__(self, values: Mapping[str, Any], expires_at: float | None = None):
        super().__init__(values)
        self.expires_at = expires_at

    def __repr__(self) -> str:
        return f"Issued(<{', '.join(sorted(self))}>, expires_at={self.expires_at!r})"

    __str__ = __repr__


def secret_parts(creds: Mapping[str, Any] | None) -> list[str]:
    """The values of ``creds`` that are secrets (``secret_access_key``,
    ``session_token``…): what the run's redactor learns (15)."""
    return [str(v) for k, v in (creds or {}).items()
            if isinstance(v, str) and any(part in k.lower() for part in _SECRET_KEY_PARTS)]


def _aws_keys(material: Mapping[str, Any]) -> dict[str, str]:
    """``UpdateCredentials``' AWS shape (05: ``access_key_id``,
    ``secret_access_key``, ``session_token``) as botocore's client arguments."""
    keys = {"aws_access_key_id": material.get("access_key_id"),
            "aws_secret_access_key": material.get("secret_access_key")}
    if material.get("session_token"):
        keys["aws_session_token"] = material["session_token"]
    return keys


def _epoch(value: Any) -> float | None:
    if isinstance(value, _dt.datetime):
        return (value if value.tzinfo else value.replace(tzinfo=_dt.UTC)).timestamp()
    if isinstance(value, str):
        try:
            return _epoch(_dt.datetime.fromisoformat(value.replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def _botocore_error(exc: BaseException) -> str:
    """A botocore failure, for a message: the AWS error code and message
    (they never carry key material), else the exception's class; a
    ``credential_process``'s own output is never quoted."""
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        error = response.get("Error") or {}
        return f"{error.get('Code', type(exc).__name__)}: {error.get('Message', '')}".rstrip(": ")
    if type(exc).__name__ == "CredentialRetrievalError":
        return f"{type(exc).__name__} (the credential process failed)"
    return f"{type(exc).__name__}: {exc}"


class CredentialSources:
    """Fetches credentials for a source spec (``fetch_credentials``' job),
    with the run's state: the default STS session name (``buldoz-<run
    id>``) and, per spec, the last expiring credentials issued (an STS
    session is not asked again for every (backend, phase) sharing it while
    it has more than ``REFRESH_MARGIN`` left; ``forget`` drops it, so a
    refresh asks again).

    ``session``: a factory of botocore sessions (tests); ``sts``:
    ``(base keys | None, region) → client`` with ``assume_role`` (tests)."""

    def __init__(self, *, session_name: str | None = None, session: Callable[..., Any] | None = None,
                 sts: Callable[[Mapping[str, Any] | None, str], Any] | None = None):
        self.session_name = session_name or f"buldoz-{uuid.uuid4().hex[:16]}"
        self._session = session
        self._sts = sts
        self._issued: dict[str, Issued] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(spec: Mapping[str, Any]) -> str:
        return json.dumps(spec, sort_keys=True, default=str)

    def forget(self, spec: Mapping[str, Any]) -> None:
        """Drop the cached credentials of ``spec`` and of its bases."""
        with self._lock:
            self._issued.pop(self._key(spec), None)
        base = spec.get("base")
        if isinstance(base, Mapping):
            self.forget(base)
        elif isinstance(base, str):
            self.forget({"source": base})

    def __call__(self, spec: Mapping[str, Any], backend_id: str, phase: str) -> Issued | None:
        """Credentials for ``spec`` now; None = ambient (nothing handed to the provider)."""
        source = str(spec.get("source", "ambient"))
        if source == "ambient":
            return None
        if source == "static":
            creds = spec.get("credentials")
            if not isinstance(creds, Mapping):
                raise CredentialError(backend_id, phase, "source static needs a `credentials` table")
            return Issued(creds)
        if source == "file":
            return Issued(self._file(spec, backend_id, phase))
        if source.startswith("profile:") or source == "assume_role":
            key = self._key(spec)
            with self._lock:
                cached = self._issued.get(key)
            if cached is not None and cached.expires_at is not None \
                    and cached.expires_at - time.time() > REFRESH_MARGIN:
                return cached
            issued = (self._profile(source[len("profile:"):], backend_id, phase) if source != "assume_role"
                      else self._assume_role(spec, backend_id, phase))
            if issued.expires_at is not None:
                with self._lock:
                    self._issued[key] = issued
            return issued
        if source == "profile":
            raise CredentialError(backend_id, phase, "source profile names its profile: `profile:<name>`")
        if source.split(":", 1)[0] in _LATER:
            raise CredentialError(backend_id, phase, f"source {source!r} is not implemented yet; use "
                                                     "ambient, profile:<name>, assume_role, static or file")
        raise CredentialError(backend_id, phase, f"unknown credential source {source!r}")

    @staticmethod
    def _file(spec: Mapping[str, Any], backend_id: str, phase: str) -> dict[str, Any]:
        path = spec.get("path")
        if not path:
            raise CredentialError(backend_id, phase, "source file needs a `path`")
        try:
            creds = json.loads(Path(str(path)).read_text("utf-8"))
        except (OSError, ValueError) as exc:
            # the message names the file, never its content
            raise CredentialError(backend_id, phase, f"cannot read {path} ({type(exc).__name__})") from None
        if not isinstance(creds, dict):
            raise CredentialError(backend_id, phase, f"{path} does not hold a JSON object")
        return creds

    def _botocore(self, profile: str | None = None) -> Any:
        if self._session is not None:
            return self._session(profile=profile)
        import botocore.session

        return botocore.session.Session(profile=profile)

    def _profile(self, name: str, backend_id: str, phase: str) -> Issued:
        """``profile:<name>``: botocore resolves the profile (keys, process,
        SSO, role chains); the environment's keys never stand in for it."""
        if not name:
            raise CredentialError(backend_id, phase, "source profile:<name> names no profile")
        import botocore.exceptions

        try:
            found = self._botocore(name).get_credentials()
            frozen = found.get_frozen_credentials() if found is not None else None
        except botocore.exceptions.ProfileNotFound:
            raise CredentialError(backend_id, phase, f"AWS profile {name!r} not found (shared config and "
                                                     "credentials files)") from None
        except (botocore.exceptions.BotoCoreError, botocore.exceptions.ClientError) as exc:
            raise CredentialError(backend_id, phase,
                                  f"AWS profile {name!r}: {_botocore_error(exc)}") from None
        if frozen is None or found.method in _NOT_A_PROFILE or not frozen.access_key:
            raise CredentialError(backend_id, phase, f"AWS profile {name!r} holds no credentials")
        creds = {"access_key_id": frozen.access_key, "secret_access_key": frozen.secret_key}
        if frozen.token:
            creds["session_token"] = frozen.token
        return Issued(creds, _epoch(getattr(found, "_expiry_time", None)))

    def _client(self, base: Mapping[str, Any] | None, region: str) -> Any:
        if self._sts is not None:
            return self._sts(base, region)
        session = self._botocore()
        if base is None:  # ambient: the SDK default chain (10 § Configuration)
            return session.create_client("sts", region_name=region)
        return session.create_client("sts", region_name=region, **_aws_keys(base))

    def _assume_role(self, spec: Mapping[str, Any], backend_id: str, phase: str) -> Issued:
        role_arn = spec.get("role_arn")
        if not isinstance(role_arn, str) or not role_arn.startswith("arn:"):
            raise CredentialError(backend_id, phase, "source assume_role needs a `role_arn` (an IAM role ARN)")
        region = str(spec.get("region") or "us-east-1")
        raw_base = spec.get("base", "ambient")
        base_spec: dict[str, Any] = {"source": raw_base} if isinstance(raw_base, str) else dict(raw_base or {})
        if base_spec.get("source") == "assume_role" and "region" not in base_spec:
            base_spec["region"] = region  # a chain asks the same regional STS endpoint
        base = self(base_spec, backend_id, phase)
        if base is not None and not (base.get("access_key_id") and base.get("secret_access_key")):
            raise CredentialError(backend_id, phase, "the base of assume_role holds no AWS keys "
                                                     "(access_key_id, secret_access_key)")
        try:
            from .observe import parse_duration

            duration = int(parse_duration(spec.get("duration", _DEFAULT_DURATION)))
        except ValueError as exc:
            raise CredentialError(backend_id, phase, f"assume_role duration: {exc}") from None
        params: dict[str, Any] = {"RoleArn": role_arn, "DurationSeconds": duration,
                                  "RoleSessionName": str(spec.get("session_name") or self.session_name)[:64]}
        if spec.get("external_id"):
            params["ExternalId"] = str(spec["external_id"])
        try:
            answer = self._client(base, region).assume_role(**params)
        except Exception as exc:  # noqa: BLE001 - botocore's errors and the transport's
            if not type(exc).__module__.startswith(("botocore", "urllib3")):
                raise
            raise CredentialError(backend_id, phase,
                                  f"AssumeRole {role_arn}: {_botocore_error(exc)}") from None
        c = answer["Credentials"]
        return Issued({"access_key_id": c["AccessKeyId"], "secret_access_key": c["SecretAccessKey"],
                       "session_token": c["SessionToken"]}, _epoch(c.get("Expiration")))


def fetch_credentials(spec: Mapping[str, Any], backend_id: str, phase: str) -> Issued | None:
    """Credentials for ``spec`` now (no cache); None = ambient (nothing handed to the provider)."""
    return CredentialSources()(spec, backend_id, phase)


class PhaseAuth:
    """Per-run identities: ``ensure(backend, phase)`` before the first call of
    that phase on that backend instance; ``fresh`` before later calls (a no-op
    unless the credentials expire within ``REFRESH_MARGIN``); ``refresh`` on
    expiry (10 § Expiry).

    ``run_id`` names the STS sessions (``buldoz-<run id>``); ``on_secret``
    receives every secret value fetched (the run's redactor, 15)."""

    def __init__(self, config: Mapping[str, Any] | None, clients: Mapping[str, BackendClient],
                 backends: Mapping[str, Mapping[str, Any]],
                 fetch: Callable[[Mapping[str, Any], str, str], dict[str, Any] | None] | None = None, *,
                 run_id: str | None = None, on_secret: Callable[[str], None] | None = None):
        self.config = config or {}
        self.clients = clients
        self.backends = backends
        self._fetch = fetch if fetch is not None else CredentialSources(
            session_name=f"buldoz-{run_id}" if run_id else None)
        self._on_secret = on_secret or (lambda value: None)
        self._who: dict[tuple[str, str], dict[str, Any]] = {}
        self._expires: dict[tuple[str, str], float] = {}  # (backend, phase) → expires_at of what was handed
        self._refreshing: dict[tuple[str, str], threading.Lock] = {}
        self._lock = threading.Lock()

    def _client(self, backend_id: str) -> tuple[BackendClient, Mapping[str, Any]]:
        spec = self.backends[backend_id]
        client = self.clients.get(spec["kind"])
        if client is None:
            raise ValueError(f"no provider for backend kind {spec['kind']!r} ({backend_id})")
        return client, spec.get("config", {})

    def _spec(self, backend_id: str, phase: str, config: Mapping[str, Any]) -> Mapping[str, Any]:
        spec = credential_spec(self.config, backend_id, phase)
        if spec.get("source") == "assume_role" and not spec.get("region") and config.get("region"):
            # the backend's regional STS endpoint (real AWS 12-19: the global one timed out)
            spec = {**spec, "region": config["region"]}
        return spec

    def _hand(self, backend_id: str, phase: str, *, again: bool = False) -> None:
        client, config = self._client(backend_id)
        if getattr(client, "project", False):
            # 19 § The worker (decided 12-21): a project provider holds no cloud
            # identity — UpdateCredentials is never sent; cloud credentials reach
            # it only through its declared pass_env
            return
        spec = self._spec(backend_id, phase, config)
        if again and hasattr(self._fetch, "forget"):
            self._fetch.forget(spec)  # a refresh asks the source, not its cache
        creds = self._fetch(spec, backend_id, phase)
        expires_at = getattr(creds, "expires_at", None)
        if creds is not None:
            for value in secret_parts(creds):
                self._on_secret(value)
            client.update_credentials(backend_id, config, phase, creds, expires_at=expires_at)
        with self._lock:
            if expires_at is None:
                self._expires.pop((backend_id, phase), None)
            else:
                self._expires[(backend_id, phase)] = float(expires_at)
        client.forget_identity(backend_id, phase)

    def ensure(self, backend_id: str, phase: str) -> dict[str, Any]:
        """Credentials handed and identity checked for (backend, phase), once per
        run: ``{principal, identity, ownership_codec}``. Raises
        ``IdentityMismatch`` (wrong account: nothing of that phase is called)
        or ``CredentialError``."""
        if phase not in PROVIDER_PHASES:
            raise ValueError(f"phase {phase!r} never reaches a provider")
        key = (backend_id, phase)
        with self._lock:
            if key in self._who:
                return self._who[key]
        self._hand(backend_id, phase)
        client, config = self._client(backend_id)
        who = client.whoami(backend_id, config, phase=phase)
        with self._lock:
            self._who[key] = who
        return who

    def refresh(self, kind: str, backend_id: str, phase: str) -> None:
        """Fetch the phase's credentials again and hand them over (10 § Expiry).
        Ambient credentials are the provider's own chain: nothing to hand.
        Raises ``CredentialError`` if the source fails."""
        with self._refresh_lock(backend_id, phase):
            self._hand(backend_id, phase, again=True)

    def expires_at(self, backend_id: str, phase: str) -> float | None:
        """When the credentials handed for (backend, phase) expire (epoch seconds), if they do."""
        with self._lock:
            return self._expires.get((backend_id, phase))

    def fresh(self, backend_id: str, phase: str) -> None:
        """10 § Expiry during long runs: before a call, credentials that expire
        within ``REFRESH_MARGIN`` are fetched again from their source (an STS
        session from its base) and handed over; concurrent callers share one
        refresh. A no-op for credentials without an expiry, or not handed yet
        (``ensure`` does that). Raises ``CredentialError`` if the source fails:
        the run stops cleanly, as for a failed refresh."""
        expires = self.expires_at(backend_id, phase)
        if expires is None or expires - time.time() > REFRESH_MARGIN:
            return
        with self._refresh_lock(backend_id, phase):
            expires = self.expires_at(backend_id, phase)  # another caller may have refreshed meanwhile
            if expires is not None and expires - time.time() <= REFRESH_MARGIN:
                self._hand(backend_id, phase, again=True)

    def _refresh_lock(self, backend_id: str, phase: str) -> threading.Lock:
        with self._lock:
            return self._refreshing.setdefault((backend_id, phase), threading.Lock())

    def principals(self) -> dict[str, dict[str, str]]:
        """``{phase: {backend id: principal}}`` for ``runs.actor`` (10 § Identity check)."""
        out: dict[str, dict[str, str]] = {}
        with self._lock:
            for (backend_id, phase), who in sorted(self._who.items()):
                out.setdefault(phase, {})[backend_id] = who.get("principal", "")
        return out


# --------------------------------------------------------------------------- secrets phase


class SecretValues(Mapping[str, Any]):
    """Secret refs → plaintext for one run (15, ``secrets`` phase).

    Explicit values first (``run(secrets=…)``: tests, ``env:`` refs of local
    runs), then store refs (``ssm:``/``secretsmanager:``, 01 § Secret refs)
    read through the provider of their backend (``GetSecret``) after
    ``ensure(backend, "secrets")``. A ref that does not exist is simply absent
    (``in`` is False), like a missing key; values are cached for the run and
    never leave memory."""

    _SCHEMES = ("ssm", "secretsmanager")

    def __init__(self, explicit: Mapping[str, Any] | None, *, auth: PhaseAuth | None = None,
                 on_value: Any = None, remote: Any = None):
        self._explicit = dict(explicit or {})
        # 16 (step 14b): ``buldoz:`` / ``buldoz-export:`` handles of other
        # stacks, resolved by ``remote.RemoteSecrets`` (set by the run).
        self.remote = remote
        # 15 § Redaction: every plaintext handed out is registered (Redactor.add)
        self._on_value = on_value or (lambda value: None)
        self._auth = auth
        self._cache: dict[str, Any] = {}
        self._absent: set[str] = set()
        self._lock = threading.Lock()

    def _backend_of(self, ref: str) -> tuple[str, str] | None:
        scheme, _, rest = ref.partition(":")
        if scheme not in self._SCHEMES or self._auth is None:
            return None
        backend, at, path = rest.partition("@")
        if at:
            return backend, f"{scheme}:{path}"
        # 01: the program's only backend of kind aws, else aws.default
        aws = sorted(b for b, spec in self._auth.backends.items() if spec.get("kind") == "aws")
        if len(aws) == 1:
            return aws[0], ref
        return ("aws.default", ref) if "aws.default" in self._auth.backends else None

    def __getitem__(self, ref: str) -> Any:
        if ref in self._explicit:
            self._on_value(self._explicit[ref])
            return self._explicit[ref]
        with self._lock:
            if ref in self._cache:
                return self._cache[ref]
            if ref in self._absent:
                raise KeyError(ref)
        if ref.startswith(("buldoz:", "buldoz-export:")):
            if self.remote is None:
                raise KeyError(ref)
            value = self.remote(ref)  # RemoteSecretError (not KeyError): the run stops with its message
            with self._lock:
                self._cache[ref] = value
            self._on_value(value)
            return value
        target = self._backend_of(ref)
        if target is None or self._auth is None:
            raise KeyError(ref)
        backend_id, uri = target
        from .backend import ProviderError

        self._auth.ensure(backend_id, "secrets")
        client, config = self._auth._client(backend_id)
        try:
            value = client.get_secret(backend_id, config, uri=uri)
        except ProviderError as exc:
            if exc.error_class != "NotFound":
                raise
            with self._lock:
                self._absent.add(ref)
            raise KeyError(ref) from None
        with self._lock:
            self._cache[ref] = value
        self._on_value(value)
        return value

    def __contains__(self, ref: object) -> bool:
        if not isinstance(ref, str):
            return False
        try:
            self[ref]
        except KeyError:
            return False
        return True

    def __iter__(self):
        with self._lock:
            return iter(sorted({*self._explicit, *self._cache}))

    def __len__(self) -> int:
        with self._lock:
            return len({*self._explicit, *self._cache})


def secret_refs(value: Any) -> set[str]:
    """Every secret ref a plan or IR fragment names (``secret`` values, ``hmac`` stand-ins)."""
    out: set[str] = set()
    if isinstance(value, list):
        for item in value:
            out |= secret_refs(item)
    elif isinstance(value, Mapping):
        if value.get("$t") in ("secret", "hmac") and isinstance(value.get("ref"), str):
            out.add(value["ref"])
        if value.get("$t") == "unknown" and isinstance(value.get("secret"), str):
            out.add(value["secret"])
        for item in value.values():
            out |= secret_refs(item)
    return out


# --------------------------------------------------------------------------- resolve phase


class ProviderResolver:
    """A synth ``Resolver`` serving ``inventory`` (06) from the provider of
    the backend, with ``resolve``-phase credentials (10); everything else —
    and inventories of kinds without a provider, or without a backend id —
    is delegated to ``base``."""

    def __init__(self, base: Any, *, clients: Mapping[str, BackendClient], auth: PhaseAuth):
        self._base = base
        self._clients = clients
        self._auth = auth
        self.calls: list[tuple[str, Any]] = []

    def inventory(self, backend: Mapping[str, Any], type_ref: str, filter: Any) -> Any:
        from .resolver import Resolved, ResolveFailed

        kind, backend_id = backend.get("kind"), backend.get("id")
        client = self._clients.get(str(kind))
        if client is None or not backend_id:
            return self._base.inventory(backend, type_ref, filter)
        self._auth.backends.setdefault(str(backend_id), {"kind": kind, "config": dict(backend.get("config") or {})})
        self._auth.ensure(str(backend_id), "resolve")
        config = self._auth.backends[str(backend_id)].get("config", {})
        [result] = client.observe(str(backend_id), config, [{"type": type_ref, "inventory": filter or {}}],
                                  phase="resolve")
        self.calls.append(("inventory", {"backend": backend_id, "type": type_ref, "filter": filter}))
        if result["partial"] or not result["done"]:
            raise ResolveFailed(f"inventory of {type_ref} on {backend_id} is incomplete", raw=result["partial"])
        items = [{"pid": o["pid"], "properties": o["properties"], "tags": o.get("tags", {})}
                 for o in sorted(result["observations"], key=lambda o: o["pid"])]
        return Resolved({"items": items})

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


__all__ += ["IdentityMismatch", "ProviderResolver", "SecretValues", "secret_refs"]
