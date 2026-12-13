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

The AWS sources of 10 (``profile:<name>``, ``web_identity``,
``assume_role``) need STS and come with the native AWS backend (M2): they are
refused with a clear message, never silently treated as ambient.

``PhaseAuth`` is the per-run object the engine asks before the first call of
a phase on a backend instance: it fetches the credentials, hands them to the
provider (``UpdateCredentials``), checks ``WhoAmI`` against the backend
config, and remembers the principal for ``runs.actor``. Credentials live in
memory only: nothing here is ever written to state, journal, plan, lock file
or logs (CR-06).
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .backend import BackendClient, IdentityMismatch

__all__ = [
    "PHASES",
    "PROVIDER_PHASES",
    "CredentialError",
    "CredentialsExpired",
    "PhaseAuth",
    "credential_spec",
    "fetch_credentials",
]

PHASES = ("resolve", "observe", "secrets", "apply", "state_read", "state_write")
PROVIDER_PHASES = ("resolve", "observe", "secrets", "apply")  # state_* never reach a provider
_AMBIENT: Mapping[str, Any] = {"source": "ambient"}
_LATER = ("profile", "web_identity", "assume_role")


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


def fetch_credentials(spec: Mapping[str, Any], backend_id: str, phase: str) -> dict[str, Any] | None:
    """Credentials for ``spec`` now; None = ambient (nothing handed to the provider)."""
    source = str(spec.get("source", "ambient"))
    if source == "ambient":
        return None
    if source == "static":
        creds = spec.get("credentials")
        if not isinstance(creds, Mapping):
            raise CredentialError(backend_id, phase, "source static needs a `credentials` table")
        return dict(creds)
    if source == "file":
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
    if source.split(":", 1)[0] in _LATER:
        raise CredentialError(backend_id, phase, f"source {source!r} needs STS: it comes with the native AWS "
                                                 "backend (M2); use ambient, static or file for now")
    raise CredentialError(backend_id, phase, f"unknown credential source {source!r}")


class PhaseAuth:
    """Per-run identities: ``ensure(backend, phase)`` before the first call of
    that phase on that backend instance; ``refresh`` on expiry (10 § Expiry)."""

    def __init__(self, config: Mapping[str, Any] | None, clients: Mapping[str, BackendClient],
                 backends: Mapping[str, Mapping[str, Any]],
                 fetch: Callable[[Mapping[str, Any], str, str], dict[str, Any] | None] = fetch_credentials):
        self.config = config or {}
        self.clients = clients
        self.backends = backends
        self._fetch = fetch
        self._who: dict[tuple[str, str], dict[str, Any]] = {}
        self._lock = threading.Lock()

    def _client(self, backend_id: str) -> tuple[BackendClient, Mapping[str, Any]]:
        spec = self.backends[backend_id]
        client = self.clients.get(spec["kind"])
        if client is None:
            raise ValueError(f"no provider for backend kind {spec['kind']!r} ({backend_id})")
        return client, spec.get("config", {})

    def _hand(self, backend_id: str, phase: str) -> None:
        client, config = self._client(backend_id)
        creds = self._fetch(credential_spec(self.config, backend_id, phase), backend_id, phase)
        if creds is not None:
            client.update_credentials(backend_id, config, phase, creds)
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
        self._hand(backend_id, phase)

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
