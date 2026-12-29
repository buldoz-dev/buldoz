"""Engine-side backend client (docs/specs/m0/05-backend.md, step 8a).

One ``BackendClient`` per backend *kind* (one provider process): it is
launched through go-plugin (``buldoz_provider.goplugin.launch``, AutoMTLS on),
negotiates the ``buldoz.v1`` extension with ``Describe`` (a provider without
it is a plain Terraform provider: the fallback layer is build-order step 17,
see below), checks the identity of every (backend
instance, phase) with ``WhoAmI`` (10 § Identity check) and exposes the
semantic operations as Python calls returning plain data.

A project provider's worker (19, ``project=True``) is the same client: a
worker found dead is started again before the next call (at most
``WORKER_RESTARTS`` times per client: the journal and recover rules cover
the call whose answer was lost), and ``upgrade_state`` sends tfplugin6
``UpgradeResourceState`` on its channel (19 § State).

A provider without the extension is a plain Terraform provider: with a
plain-provider overlay (``plain_overlay`` or ``BULDOZ_PLAIN_OVERLAYS``) every
operation goes through the tfplugin fallback layer of ``plain.py`` (step 17);
without one it is refused (``PlainProviderUnsupported``).

Errors from the provider raise ``ProviderError`` carrying the 05 taxonomy
class (``Transient``, ``Throttled``, … ``Fatal``); the executor decides the
reaction (05 § Error taxonomy).
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import os
import random
import shutil
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import grpc
from google.protobuf import timestamp_pb2

from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_provider.gen.buldoz.v1 import extension_pb2_grpc as pb_grpc
from buldoz_provider.goplugin import PluginClient, PluginError, launch

from . import perf
from . import plain as _plain
from .environment import provider_env
from .progress import OFF

__all__ = [
    "BackendClient",
    "BackendError",
    "IdentityMismatch",
    "IdentityUnavailable",
    "PlainProviderUnsupported",
    "ProviderError",
    "Pending",
    "Done",
    "ReadRetry",
    "RegistryMismatch",
    "binary_hash",
    "check_function_entries",
    "check_registry_entries",
    "describe_errors",
]

log = logging.getLogger("buldoz.engine.backend")

ERROR_CLASSES = {
    pb.Error.TRANSIENT: "Transient",
    pb.Error.THROTTLED: "Throttled",
    pb.Error.ALREADY_EXISTS: "AlreadyExists",
    pb.Error.PRECONDITION_FAILED: "PreconditionFailed",
    pb.Error.DEPENDENCY_VIOLATION: "DependencyViolation",
    pb.Error.OPERATION_IN_PROGRESS: "OperationInProgress",
    pb.Error.NOT_FOUND: "NotFound",
    pb.Error.INVALID: "Invalid",
    pb.Error.FORBIDDEN: "Forbidden",
    pb.Error.QUOTA_EXCEEDED: "QuotaExceeded",
    pb.Error.FATAL: "Fatal",
}
_PHASES = {"resolve": pb.PHASE_RESOLVE, "observe": pb.PHASE_OBSERVE, "secrets": pb.PHASE_SECRETS,
           "apply": pb.PHASE_APPLY}
_OPS = {"create": pb.ApplyRequest.CREATE, "update": pb.ApplyRequest.UPDATE, "delete": pb.ApplyRequest.DELETE}
# 19 § The worker: how many times a project provider's dead worker is started again
WORKER_RESTARTS = 3


class BackendError(RuntimeError):
    """The backend cannot be used (launch, negotiation, identity)."""


class PlainProviderUnsupported(BackendError):
    """The provider has no buldoz.v1 extension and no plain-provider overlay."""


class RegistryMismatch(BackendError):
    """A provider implements another registry entry than the one the run uses
    for a type (05 § describe)."""


class IdentityMismatch(BackendError):
    """WhoAmI names another account than the backend config (10 § Identity check)."""


class IdentityUnavailable(IdentityMismatch):
    """The identity cannot be checked: a plain provider whose overlay names no
    identity data source (05 fallback of ``whoami``: refused)."""


class ProviderError(Exception):
    """A provider call failed; ``error_class`` is the 05 taxonomy class."""

    def __init__(self, error_class: str, message: str, *, code: str = "", http_status: int = 0,
                 retry_after: float | None = None, refresh_credentials: bool = False, correlation_id: str = "",
                 outcome_unknown: bool = False, identifier: Any = None):
        super().__init__(f"{error_class}: {code + ': ' if code else ''}{message}")
        self.error_class = error_class
        self.code = code
        self.message = message
        self.http_status = http_status
        self.retry_after = retry_after
        self.refresh_credentials = refresh_credentials
        self.correlation_id = correlation_id
        # The mutation may have happened: the provider got the call and its
        # answer was lost (RPC deadline, provider gone, an LRO past its deadline).
        self.outcome_unknown = outcome_unknown
        # A create that made its object, then failed (the tag call of a
        # create-then-tag type, a plain provider's read-back after the create):
        # the object's identifier, whatever the type's tagging (05 § apply, F5).
        self.identifier = identifier
        # a project worker's lines while it served the call (19 § The worker)
        self.output: list[str] = []

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"class": self.error_class, "message": self.message,
                               "raw": {"code": self.code, "message": self.message, "http_status": self.http_status}}
        if self.correlation_id:
            out["correlation_id"] = self.correlation_id
        if self.retry_after is not None:
            out["retry_after"] = self.retry_after
        if self.refresh_credentials:
            out["refresh_credentials"] = True
        if self.outcome_unknown:
            out["outcome_unknown"] = True
        if self.identifier is not None:
            out["identifier"] = self.identifier
        return out


def mutation_timeout(base: float, deadline: _dt.datetime | None) -> float:
    """gRPC timeout of an ``Apply`` / ``Poll`` (05 § apply): the action's
    deadline (sent in the request, the provider stops waiting at it) plus one
    ordinary call timeout of margin, never less than that call timeout. A
    provider waiting for a resource to settle may take minutes: the engine
    must not give up on a call the provider is still carrying out."""
    if deadline is None:
        return base
    remaining = (deadline - _dt.datetime.now(_dt.UTC)).total_seconds()
    return max(remaining, 0.0) + base


def mutation_rpc_error(name: str, exc: grpc.RpcError) -> ProviderError:
    """A failed ``Apply`` / ``Poll`` RPC (no answer from the provider): the
    mutation may have happened. ``DEADLINE_EXCEEDED`` / ``UNAVAILABLE`` →
    ``Transient``, anything else ``Fatal`` (05 § Errors in fallback); both
    with ``outcome_unknown`` but for a request refused before any work."""
    code = exc.code() if hasattr(exc, "code") else None
    cls = "Transient" if code in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED) else "Fatal"
    details = exc.details() if hasattr(exc, "details") else str(exc)
    refused = code in (grpc.StatusCode.UNIMPLEMENTED, grpc.StatusCode.INVALID_ARGUMENT)
    return ProviderError(cls, f"{name} failed: {details}", code=f"rpc:{code.name if code else 'UNKNOWN'}",
                         outcome_unknown=not refused)


def observe_rpc_error(exc: grpc.RpcError) -> ProviderError:
    """A failed ``ObserveBatch`` RPC: ``DEADLINE_EXCEEDED`` / ``UNAVAILABLE`` →
    ``Transient``, anything else ``Fatal`` (05 § Error taxonomy, as for
    ``Apply``, ``Poll`` and ``OwnedTypes``). A read changes nothing: no
    ``outcome_unknown``."""
    code = exc.code() if hasattr(exc, "code") else None
    cls = "Transient" if code in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED) else "Fatal"
    details = exc.details() if hasattr(exc, "details") else str(exc)
    return ProviderError(cls, f"ObserveBatch failed: {details or code}",
                         code=f"rpc:{code.name if code else 'UNKNOWN'}")


# 05 § observe, silence timeout (decided, Antoine 12-26): botocore's read timeout,
# so one slow AWS call never cuts a stream; no cap on a stream that keeps progressing
OBSERVE_SILENCE_S = 60.0


def observe_silence_error(seconds: float) -> ProviderError:
    """05 § observe, silence timeout: a provider declaring
    ``capabilities.observe_progress`` sent nothing for ``seconds`` —
    ``Transient``, as a passed deadline."""
    return ProviderError("Transient", f"ObserveBatch: no message for {seconds:g} s (silence timeout)",
                         code="rpc:SILENCE")


class _SilenceWatch:
    """Cancels an ``ObserveBatch`` stream once ``seconds`` pass without a message
    (05 § observe, silence timeout); ``fired`` tells the caller why it ended."""

    def __init__(self, stream: Any, seconds: float):
        self._stream, self._seconds = stream, seconds
        self._last = time.monotonic()
        self._stopped = threading.Event()
        self.fired = False
        threading.Thread(target=self._run, daemon=True, name="observe-silence").start()

    def heard(self) -> None:
        self._last = time.monotonic()

    def stop(self) -> None:
        self._stopped.set()

    def _run(self) -> None:
        while not self._stopped.wait(max(0.0, self._last + self._seconds - time.monotonic())):
            if time.monotonic() - self._last >= self._seconds:
                self.fired = True
                self._stream.cancel()
                return


@dataclass
class Done:
    pid: str
    identifier: Any
    properties: dict[str, Any] | None
    sensitive_paths: list[list[Any]] = field(default_factory=list)
    private: bytes = b""
    etag: str = ""
    # plain providers: the planned state the provider applied (unknowns as
    # {"$t": "unknown"}); the post-apply check takes its spelling as intended
    planned: dict[str, Any] | None = None
    # a project worker's lines while it served the call (19 § The worker)
    output: list[str] = field(default_factory=list)


@dataclass
class Pending:
    lro_token: str
    identifier: Any
    retry_after: float
    output: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- helpers


def _jv(value: Any) -> pb.JsonValue:
    return pb.JsonValue(json=json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _from_jv(value: pb.JsonValue) -> Any:
    return json.loads(value.json) if value.json else None


def _path(path: pb.AttributePath) -> list[Any]:
    out: list[Any] = []
    for step in path.steps:
        which = step.WhichOneof("selector")
        out.append(getattr(step, which) if which else None)
    return out


def _error(err: pb.Error) -> ProviderError:
    retry = err.retry_after.ToTimedelta().total_seconds() if err.HasField("retry_after") else None
    return ProviderError(
        ERROR_CLASSES.get(err.__getattribute__("class"), "Fatal"),
        err.message or err.raw.message,
        code=err.raw.code,
        http_status=err.raw.http_status,
        retry_after=retry,
        refresh_credentials=err.refresh_credentials,
        correlation_id=err.correlation_id,
        identifier=json.loads(err.identifier.json) if err.HasField("identifier") and err.identifier.json else None,
    )


def _ts(when: _dt.datetime | float | None) -> timestamp_pb2.Timestamp | None:
    if when is None:
        return None
    out = timestamp_pb2.Timestamp()
    if isinstance(when, _dt.datetime):
        out.FromDatetime(when.astimezone(_dt.UTC).replace(tzinfo=None))
    else:
        out.FromNanoseconds(int(when * 1e9))
    return out


def _backend(backend_id: str, config: Mapping[str, Any]) -> pb.BackendConfig:
    return pb.BackendConfig(backend_id=backend_id, config=_jv(dict(config)))


def _observation(obs: pb.Observation) -> dict[str, Any]:
    out = {
        "pid": obs.pid,
        "identifier": _from_jv(obs.identifier),
        "type": obs.type,
        "properties": _from_jv(obs.properties.value) or {},
        "sensitive_paths": [_path(p) for p in obs.properties.sensitive_paths],
        "tags": dict(obs.tags),
        "via": {pb.Observation.BULK: "bulk", pb.Observation.READ: "read"}.get(obs.via, "read"),
    }
    if obs.etag:
        out["etag"] = obs.etag
    if obs.HasField("observed_at"):
        out["observed_at"] = obs.observed_at.ToDatetime(tzinfo=_dt.UTC)
    return out


def _operation(result: pb.OperationResult) -> Done | Pending:
    which = result.WhichOneof("result")
    if which == "error":
        raise _error(result.error)
    if which == "pending":
        retry = result.pending.retry_after.ToTimedelta().total_seconds() if result.pending.HasField(
            "retry_after") else 0.1
        return Pending(result.pending.lro_token, _from_jv(result.pending.identifier), retry)
    if which == "done":
        done = result.done
        props = _from_jv(done.properties.value) if done.HasField("properties") else None
        return Done(done.pid, _from_jv(done.identifier), props,
                    [_path(p) for p in done.properties.sensitive_paths], done.private, done.etag)
    raise ProviderError("Fatal", "empty OperationResult")


# --------------------------------------------------------------------------- read retries

# 05 § observe ◆: the classes an incomplete read is retried for.
_READ_RETRIED = frozenset({"Transient", "Throttled"})


@dataclass(frozen=True)
class ReadRetry:
    """05 § observe ◆ (proposal, real AWS 12-18): how a read answered
    ``Partial`` with a retryable class is read again. The executor's settings
    (05 § Executor details): ``max_attempts`` reads at most, pauses of
    ``retry_after`` when the provider gives one, else jittered exponential
    backoff (``retry_base`` · 2^attempt, capped by ``retry_cap``).

    ◆ (real AWS 12-28) A ``Throttled`` read without ``retry_after`` backs off
    on the throttle scale (``throttle_base`` · 2^attempt, capped by
    ``throttle_cap``: the plain kit's pauses, 05 § Retries inside): the
    connect-timeout scale (≤ 7.1 s over 8 reads, ~3.5 s expected) re-sent
    IAM role listings into a throttle that outlasted it, each re-read a whole
    listing of ~20 calls."""

    max_attempts: int = 8
    base: float = 0.05
    cap: float = 2.0
    throttle_base: float = 0.25
    throttle_cap: float = 4.0

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any]) -> ReadRetry:
        return cls(max(1, int(settings.get("max_attempts", 8))), float(settings.get("retry_base", 0.05)),
                   float(settings.get("retry_cap", 2.0)), float(settings.get("throttle_retry_base", 0.25)),
                   float(settings.get("throttle_retry_cap", 4.0)))

    def pause(self, attempt: int, retry_after: float, throttled: bool = False) -> float:
        """Seconds to wait after the ``attempt``-th read failed (``throttled``:
        one of its errors is ``Throttled``)."""
        if retry_after > 0:
            return retry_after
        base, cap = (self.throttle_base, self.throttle_cap) if throttled else (self.base, self.cap)
        return random.uniform(0.0, min(cap, base * (2 ** attempt)))


def _key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _retryable(slot: Mapping[str, Any]) -> bool:
    """Incomplete only for retryable reasons: a credential refresh was already
    tried once (10 § Expiry), any other class would answer the same again."""
    return bool(slot["partial"]) and all(e.get("class") in _READ_RETRIED and not e.get("refresh_credentials")
                                         for e in slot["partial"])


def _reread(request: Mapping[str, Any], slot: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """``(request to send again, keep the answers already given)``. A ``by_ids``
    read sends again only the identifiers left without an answer (neither
    observed nor absent) or named by an error (``identifier``: the provider
    says which item failed); any other selector, or a ``by_ids`` read whose
    every identifier was answered, is read again whole (a partial listing
    proves nothing about what it did not return)."""
    if "by_ids" not in request:
        return dict(request), False
    answered = {_key(o.get("identifier")) for o in slot["observations"]} | {_key(a) for a in slot["absent"]}
    failed = {_key(e["identifier"]) for e in slot["partial"] if e.get("identifier") is not None}
    left = [i for i in request["by_ids"] if _key(i) not in answered or _key(i) in failed]
    if not left:
        return dict(request), False
    return {**request, "by_ids": left}, True


def _merged(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    """The answers of a ``by_ids`` read completed by the re-read of its failed
    identifiers: the new answer wins for an object read twice (same pid)."""
    pids = {o.get("pid") for o in after["observations"]}
    absent = {_key(a) for a in after["absent"]}
    return {"observations": [o for o in before["observations"] if o.get("pid") not in pids] + after["observations"],
            "absent": [a for a in before["absent"] if _key(a) not in absent] + after["absent"],
            "partial": list(after["partial"]), "done": after["done"]}


def _describe_read(request: Mapping[str, Any], whole: Mapping[str, Any]) -> str:
    selector = next((k for k in request if k != "type"), "?")
    if selector == "by_ids" and len(request["by_ids"]) != len(whole.get("by_ids") or ()):
        return f"{request['type']} by_ids ({len(request['by_ids'])} of {len(whole['by_ids'])})"
    return f"{request['type']} {selector}"


def describe_errors(errors: Sequence[Mapping[str, Any]]) -> str:
    """``"Throttled ThrottlingException, Transient"``: the distinct reasons of observe errors."""
    seen: dict[str, None] = {}
    for e in errors:
        code = (e.get("raw") or {}).get("code") or ""
        seen.setdefault(f"{e.get('class')}{' ' + code if code else ''}", None)
    return ", ".join(seen)


# --------------------------------------------------------------------------- client


def check_registry_entries(clients: Mapping[str, Any], expected: Mapping[str, str]) -> None:
    """05 § describe ◆: ``expected`` maps each type the run uses to the
    entry hash of the registry entry it plans or applies with; the provider
    of its namespace (the backend kind, 13 § Providers) must report the same
    ``registry_entry_hash`` at ``Describe``, else ``RegistryMismatch``,
    before any call for that type. A difference means the provider process
    loaded another copy of its package or bundle than the engine (a stale
    install, another ``sys.path``): it would build its calls from another
    entry (a property the plan sends that the provider's entry calls
    read-only is dropped). A type the provider reports without a hash (a
    plain Terraform provider: the engine builds its entries itself) or does
    not report is not checked here."""
    for type_name, want in sorted(expected.items()):
        kind = type_name.split(":", 1)[0]
        client = clients.get(kind)
        description = getattr(client, "description", None) or {}
        got = (description.get("types") or {}).get(type_name)
        if got and got != want:
            raise RegistryMismatch(
                f"provider {kind} serves registry entry {got} for {type_name}, the plan uses {want}: "
                "the provider and the engine see different provider packages/bundles")


def check_function_entries(clients: Mapping[str, Any], expected: Mapping[str, str]) -> None:
    """20 § Hash check: ``expected`` maps each provider function the run
    evaluates to the hash of the function entry the engine evaluates it
    with; the provider of its namespace must report the same
    ``registry_entry_hash`` in ``Describe.functions``, else
    ``RegistryMismatch`` naming both, before any call for that function. A
    function the provider does not list (a plain Terraform provider lists
    none: the engine built the entries itself) is not compared, nor is a
    function the run does not use."""
    for ref, want in sorted(expected.items()):
        kind = ref.split("::", 1)[0]
        description = getattr(clients.get(kind), "description", None) or {}
        got = (description.get("functions") or {}).get(ref)
        if got and got != want:
            raise RegistryMismatch(
                f"provider {kind} serves function entry {got} for {ref}, the run evaluates it with {want}: "
                "the provider and the engine see different provider packages/bundles (20 § Hash check)")


def binary_hash(command: Sequence[str], binary: str | None = None) -> str:
    """sha256 of the provider binary a command starts: ``binary`` if given
    (a provider run through an interpreter names its entry file), else the
    command's executable as ``PATH`` resolves it."""
    path = binary or shutil.which(command[0]) or command[0]
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


class BackendClient:
    """One provider process serving one backend kind."""

    def __init__(self, kind: str, command: Sequence[str], *, env: Mapping[str, str] | None = None,
                 timeout: float = 30.0, binary: str | None = None,
                 plain_overlay: str | os.PathLike[str] | Mapping[str, Any] | None = None,
                 schema_key: str | None = None, pin: str | None = None, project: bool = False):
        self.kind = kind
        # 19: a project provider's worker (``pin`` is its code fingerprint)
        self.project = project
        self._restarts = 0
        # The plan's pin for this binary when the caller vouches for it (an
        # installed provider: this platform's zip hash in buldoz.lock, the
        # installer verified the executable against it), else None: the
        # binary is hashed (13 § Providers, 08 § Artifact).
        self._pin = pin
        self._overlay_source = plain_overlay
        # Names the binary for the plain-provider schema cache (an installed
        # provider: "sha256:<zip>"); None: no cache (tf-aws.md § Design 2).
        self._schema_key = schema_key
        self._overlay: dict[str, Any] | None = None
        self._plain: _plain.PlainBackend | None = None
        self._auto_mtls = True
        self._command = list(command)
        self._binary = binary
        self._env = dict(env) if env is not None else None
        self._timeout = timeout
        self._silence = OBSERVE_SILENCE_S  # 05 § observe: ObserveBatch with observe_progress
        self._client: PluginClient | None = None
        self._socket_dir: str | None = None
        self._stub: pb_grpc.ExtensionStub | None = None
        self.description: dict[str, Any] | None = None
        self._identities: dict[tuple[str, str], dict[str, Any]] = {}
        self._lock = threading.Lock()
        # 10 § Expiry for the calls the executor does not drive (observe,
        # identify, events, secrets): ``refresher(backend_id, phase)`` hands the
        # phase fresh credentials; the call is retried once (step 12).
        self.refresher: Any = None
        # 10 § Expiry during long runs: ``freshener(backend_id, phase)`` before a
        # read refreshes credentials that expire soon (PhaseAuth.fresh)
        self.freshener: Any = None
        # 05 § observe ◆: incomplete reads of a retryable class are read again
        # (the run sets it from its settings, ReadRetry.from_settings).
        self.read_retry = ReadRetry()
        # 13 § Status line: the run's reporter (a re-read's pause shows as a warning)
        self.progress: Any = OFF
        # 19 § The worker: a project worker's lines per Apply (project_providers.ActionLines)
        self._action_lines: Any = None

    @property
    def binary_hash(self) -> str:
        """The pin of 08 § Artifact ``inputs.providers`` (13 § Providers): the
        lock's pin when given (no hash of the executable), else the binary's
        sha256."""
        return self._pin or binary_hash(self._command, self._binary)

    # ------------------------------------------------------------------ lifecycle

    @property
    def plain(self) -> bool:
        """True when the provider runs through the tfplugin fallback (step 17)."""
        return self._plain is not None

    @property
    def plain_overlay(self) -> dict[str, Any] | None:
        """The plain-provider overlay a plain provider runs with (its
        ``permissions`` section: 18 level 2); None with the extension."""
        return self._overlay if self._plain is not None else None

    @property
    def rpc_log(self) -> list[str]:
        """The tfplugin RPCs made in plain mode, in order (WP-02)."""
        return list(self._plain.rpc_log) if self._plain is not None else []

    def supports(self, type_name: str, selector: str) -> bool:
        """Can ``observe`` serve ``selector`` for ``type_name``? Always true with
        the extension; in plain mode only ``by_ids`` and, for types the
        provider lists, ``by_owner`` (05 § Operation mapping)."""
        return self._plain is None or self._plain.supports(type_name, selector)

    def start(self) -> BackendClient:
        """Negotiate the provider. A plain provider whose schemas are cached
        (``schema_key``) starts without any process: no ``Describe`` probe,
        its (backend, phase) instances are launched on first use."""
        try:
            return self._start()
        except BaseException:
            self.close()  # never leave a provider process behind a failed start
            raise

    def _start(self) -> BackendClient:
        source = self._overlay_source if self._overlay_source is not None else _plain.find_overlay(self.kind)
        self._overlay = _plain.load_overlay(source) if source is not None else None
        # Go Terraform providers announce P-521 certificates the gRPC TLS stack
        # refuses: their overlay turns AutoMTLS off (step 4b).
        self._auto_mtls = bool(((self._overlay or {}).get("launch") or {}).get("auto_mtls", True))
        if self._overlay is not None and self._schema_key:
            with perf.phase("provider.schema_cache"):
                cached = _plain.load_cached_schemas(self._schema_key)
            if cached is not None:  # the plain marker: no Describe probe, no process
                self._plain = _plain.PlainBackend(self, self._overlay, cached)
                self.description = self._plain.describe()
                return self
        if self._overlay is None and self._schema_key and _plain.marked_plain(self._schema_key):
            # #40 (multicloud probe G11): a binary known to be a plain Terraform provider is never
            # launched with AutoMTLS (its P-521 certificate fails the handshake after 30 s)
            raise PlainProviderUnsupported(self._no_overlay())
        self._socket_dir = tempfile.mkdtemp(prefix="trb-", dir="/tmp")
        os.chmod(self._socket_dir, 0o700)
        env = provider_env(self._env)  # 13 § Provider environment: an allowlist, never os.environ
        with perf.phase("provider.launch"):
            try:
                command, env = self._launch_command(env)
                self._client = launch(command, env=env, auto_mtls=self._auto_mtls, versions=(5, 6),
                                      socket_dir=self._socket_dir, timeout=self._timeout, **self._worker_output())
            except PluginError as exc:
                if self._overlay is None and "could not connect" in str(exc):
                    # the AutoMTLS handshake a plain Terraform provider cannot complete
                    raise PlainProviderUnsupported(f"{exc}: {self._no_overlay()}") from None
                if self.project:
                    from .project_providers import deno_lock_hint

                    hint = deno_lock_hint(str(exc))  # a Deno worker's lock check (19 § Import boundary)
                    if hint:
                        raise PluginError(f"{exc}{hint}") from None
                raise
        self._stub = perf.wrap_stub(pb_grpc.ExtensionStub(self._client.channel))
        with perf.phase("provider.describe"):
            self.description = self._describe()
        return self

    def _launch_command(self, env: dict[str, str]) -> tuple[list[str], dict[str, str]]:
        """The command and environment of one launch: a Deno project worker's
        own directory (socket, temp dir) is fresh per launch
        (``project_providers.worker_launch``)."""
        if not self.project:
            return self._command, env
        from .project_providers import worker_launch

        assert self._socket_dir is not None
        command, launched = worker_launch(self._command, env, self._socket_dir)
        return command, launched if launched is not None else env

    def _worker_output(self) -> dict[str, Any]:
        """19 § The worker: a project worker's output becomes log lines."""
        if not self.project:
            return {}
        from .project_providers import ActionLines, worker_output

        if self._action_lines is None:
            self._action_lines = ActionLines()
        return {"on_stderr": worker_output(self.kind, self._action_lines)}

    def close(self) -> None:
        if self._plain is not None:
            self._plain.close()
            self._plain = None
        if self._client is not None:
            try:
                # Shutdown answered (every earlier RPC too); the provider's own
                # teardown (25-65 ms for a Python one) is reaped in the background
                self._client.shutdown(wait=False)
            finally:
                self._client = None
        if self._socket_dir:
            shutil.rmtree(self._socket_dir, ignore_errors=True)
            self._socket_dir = None

    def __enter__(self) -> BackendClient:
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @property
    def stub(self) -> pb_grpc.ExtensionStub:
        if self._stub is None:
            raise BackendError(f"backend {self.kind} is not started")
        if self.project:
            self._revive()
        return self._stub

    def _revive(self) -> None:
        """19 § The worker: a project provider's worker that died (a crash, a
        kill) is started again before the next call, at most
        ``WORKER_RESTARTS`` times; past that the calls fail ``UNAVAILABLE``
        (``Transient``)."""
        client = self._client
        if client is None or client.process.poll() is None:
            return
        with self._lock:
            if self._client is not client or self._restarts >= WORKER_RESTARTS:
                return
            self._restarts += 1
            log.warning("project provider %s: worker exited (code %s); starting it again (%d of %d)", self.kind,
                        client.process.returncode, self._restarts, WORKER_RESTARTS)
            try:
                client.channel.close()
            except Exception:  # noqa: BLE001 - the process is gone already
                pass
            command, env = self._launch_command(provider_env(self._env))
            self._client = launch(command, env=env, auto_mtls=self._auto_mtls, versions=(5, 6),
                                  socket_dir=self._socket_dir, timeout=self._timeout, **self._worker_output())
            self._stub = perf.wrap_stub(pb_grpc.ExtensionStub(self._client.channel))

    def upgrade_state(self, type_name: str, version: int, state: Mapping[str, Any]) -> dict[str, Any]:
        """19 § State: tfplugin6 ``UpgradeResourceState`` of a project
        provider's row recorded at ``version``; the upgraded state. A refusal
        (a state newer than the code, no ``upgrade``) raises ``ProviderError``
        with the class its diagnostic names."""
        from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf
        from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2_grpc as tf_grpc

        _ = self.stub  # started, revived
        assert self._client is not None
        request = tf.UpgradeResourceState.Request(
            type_name=type_name, version=int(version),
            raw_state=tf.RawState(json=json.dumps(dict(state), ensure_ascii=False).encode("utf-8")))
        try:
            resp = tf_grpc.ProviderStub(self._client.channel).UpgradeResourceState(request, timeout=self._timeout)
        except grpc.RpcError as exc:
            raise ProviderError("Fatal", f"UpgradeResourceState failed: {exc.details() or exc.code()}",
                                code=f"rpc:{exc.code().name}") from None
        errors = [d for d in resp.diagnostics if d.severity == tf.Diagnostic.ERROR]
        if errors:
            summary = errors[0].summary
            cls, _, code = summary.partition(": ")
            raise ProviderError(cls if cls in ERROR_CLASSES.values() else "Fatal", errors[0].detail or summary,
                                code=code or summary)
        return json.loads(resp.upgraded_state.json) if resp.upgraded_state.json else {}

    def _describe(self) -> dict[str, Any]:
        try:
            resp = self.stub.Describe(pb.DescribeRequest(), timeout=self._timeout)
        except grpc.RpcError as exc:
            if exc.code() == grpc.StatusCode.UNIMPLEMENTED:
                if self._overlay is None:
                    raise PlainProviderUnsupported(self._no_overlay()) from None
                return self._start_plain()
            raise BackendError(f"Describe failed for {self.kind}: {exc}") from None
        conc = resp.concurrency
        return {
            "kind": resp.kind,
            "contract": resp.contract,
            "identity_config": list(resp.identity_config),
            "types": {k: v.registry_entry_hash for k, v in resp.types.items()},
            "functions": {k: v.registry_entry_hash for k, v in resp.functions.items()},  # 20 § Hash check
            "capabilities": {
                "events": resp.capabilities.events, "lro": resp.capabilities.lro,
                "unowned_since": resp.capabilities.unowned_since, "put_secret": resp.capabilities.put_secret,
                "owned_types": resp.capabilities.owned_types,
                "observe_progress": resp.capabilities.observe_progress,  # 05 § observe, silence timeout
                "permissions": _permissions_capability(resp.capabilities),
            },
            "ownership_codec": _codec(resp.ownership_codec),
            "concurrency": {
                "max_inflight": conc.max_inflight or 8,
                "rates_per_second": dict(conc.rates_per_second),
                # type ref → op ("create"/"update"/"delete"/"observe"/"step:<name>") → family
                "op_family": {t: dict(f.by_op) for t, f in conc.op_family.items()},
            },
        }

    def _no_overlay(self) -> str:
        return (f"provider for {self.kind!r} has no buldoz.v1 extension (plain Terraform provider) and no "
                f"plain-provider overlay ({_plain.OVERLAY_ENV}/{self.kind}.json or the provider's plain_overlay "
                "setting)")

    def _start_plain(self) -> dict[str, Any]:
        """The process that answered ``Describe`` is a plain provider: read its
        schemas (cached under ``schema_key``), then hand the process to the
        fallback layer as its first (backend, phase) instance: one launch
        fewer per command (tf-aws.md § Design 2)."""
        assert self._client is not None and self._overlay is not None
        schemas, calls = _plain.fetch_schemas(self._client, self._timeout)
        if self._schema_key:
            _plain.store_schemas(self._schema_key, schemas)
        self._plain = _plain.PlainBackend(self, self._overlay, schemas, rpc_log=calls)
        self._plain.adopt(self._client, self._socket_dir or "")
        self._client, self._socket_dir, self._stub = None, None, None
        return self._plain.describe()

    # ------------------------------------------------------------------ functions (20)

    def call_functions(self, calls: Sequence[tuple[str, Mapping[str, Any], list[Any]]]) -> list[tuple[bool, Any]]:
        """Evaluate provider function calls ``[(ref, entry, args)]``:
        ``[(True, value) | (False, message)]`` in order (20 § Wire protocol).
        With the extension, one ``CallFunctions`` batch; a plain provider,
        one tfplugin ``CallFunction`` per call (arguments typed by
        ``entry``'s signature). No backend, no phase, no credentials: served
        before and without any of them. A failed request raises
        ``ProviderError``."""
        if not calls:
            return []
        if self._plain is not None:
            return self._plain.call_functions(calls)
        request = pb.CallFunctionsRequest(calls=[
            pb.CallFunctionsRequest.Call(call_id=i + 1, function=ref.split("::", 1)[1], args=[_jv(a) for a in args])
            for i, (ref, _, args) in enumerate(calls)])
        try:
            resp = self.stub.CallFunctions(request, timeout=self._timeout)
        except grpc.RpcError as exc:
            raise ProviderError("Fatal", f"CallFunctions failed: {exc.details() or exc.code()}",
                                code=f"rpc:{exc.code().name}") from None
        by_id = {r.call_id: r for r in resp.results}
        out: list[tuple[bool, Any]] = []
        for i, (ref, _, _) in enumerate(calls):
            result = by_id.get(i + 1)
            if result is None:
                out.append((False, f"provider {self.kind} answered no result for {ref} (call_id {i + 1})"))
            elif result.WhichOneof("result") == "error":
                out.append((False, result.error.message or ERROR_CLASSES.get(getattr(result.error, "class"), "Fatal")))
            else:
                try:
                    out.append((True, _from_jv(result.value)))
                except ValueError as exc:
                    out.append((False, f"provider {self.kind} answered a value that is not JSON for {ref}: {exc}"))
        return out

    # ------------------------------------------------------------------ identity

    def whoami(self, backend_id: str, config: Mapping[str, Any], phase: str = "apply") -> dict[str, Any]:
        """WhoAmI for (backend instance, phase), checked against the backend config
        (10 § Identity check); cached per (backend, phase) for the client's life."""
        key = (backend_id, phase)
        with self._lock:
            if key in self._identities:
                return self._identities[key]
        def ask() -> dict[str, Any]:
            if self._plain is not None:
                return self._plain.whoami(backend_id, config, phase)
            resp = self.stub.WhoAmI(pb.WhoAmIRequest(phase=_PHASES[phase], backend=_backend(backend_id, config)),
                                    timeout=self._timeout)
            if resp.HasField("error"):
                raise _error(resp.error)
            return {"principal": resp.principal, "identity": dict(resp.identity),
                    "ownership_codec": _codec(resp.ownership_codec) if resp.HasField("ownership_codec") else None}

        got = self._whoami_retried(lambda: self._refreshing(backend_id, phase, ask))
        identity = got["identity"]
        mismatch = {k: (v, config.get(k)) for k, v in identity.items() if k in config and str(config[k]) != v}
        if mismatch:
            details = ", ".join(f"{k}={v!r} (backend config says {c!r})" for k, (v, c) in sorted(mismatch.items()))
            raise IdentityMismatch(f"credentials for phase {phase} of backend {backend_id} point to {details}")
        out = {"principal": got["principal"], "identity": identity,
               "ownership_codec": got["ownership_codec"] or (self.description or {}).get("ownership_codec")}
        with self._lock:
            self._identities[key] = out
        return out

    def update_credentials(self, backend_id: str, config: Mapping[str, Any], phase: str,
                           credentials: Mapping[str, Any], *, expires_at: float | None = None) -> None:
        """Hand (backend, phase) its credentials (10 § Backend contract impact),
        with their expiry (epoch seconds) when they have one. The values are
        sensitive: they cross the plugin channel only."""
        if self._plain is not None:  # one instance per (backend, phase), restarted
            self._plain.update_credentials(backend_id, config, phase, credentials)
            self.forget_identity(backend_id, phase)
            return
        request = pb.UpdateCredentialsRequest(
            phase=_PHASES[phase], backend=_backend(backend_id, config), credentials=_jv(dict(credentials)))
        if expires_at is not None:
            request.expires_at.CopyFrom(_ts(expires_at))
        resp = self.stub.UpdateCredentials(request, timeout=self._timeout)
        if resp.HasField("error"):
            raise _error(resp.error)
        self.forget_identity(backend_id, phase)

    def forget_identity(self, backend_id: str, phase: str) -> None:
        """Drop the cached ``WhoAmI`` of (backend, phase): new credentials, new check."""
        with self._lock:
            self._identities.pop((backend_id, phase), None)

    def _whoami_retried(self, call: Any) -> Any:
        """``call()`` sent again on ``Transient`` / ``Throttled``, with the pauses
        of ``read_retry`` (05 § observe ◆): WhoAmI is a read, and real AWS 12-19
        answered one with a connect timeout to STS that failed a whole run."""
        policy = self.read_retry
        for attempt in range(policy.max_attempts):
            try:
                return call()
            except ProviderError as exc:
                if exc.error_class not in _READ_RETRIED or attempt + 1 >= policy.max_attempts:
                    raise
                time.sleep(policy.pause(attempt, exc.retry_after or 0.0, exc.error_class == "Throttled"))
        raise AssertionError("unreachable")

    def _refreshing(self, backend_id: str, phase: str, call: Any) -> Any:
        """``call()`` with one credential refresh on an expired-credentials error."""
        try:
            return call()
        except ProviderError as exc:
            if not exc.refresh_credentials or self.refresher is None:
                raise
        self.refresher(backend_id, phase)
        return call()

    # ------------------------------------------------------------------ observe

    def observe(self, backend_id: str, config: Mapping[str, Any], requests: Sequence[Mapping[str, Any]],
                phase: str = "observe", *, attempts: int | None = None,
                deadline: float | None = None) -> list[dict[str, Any]]:
        """``requests``: ``{type, by_ids: [...] | by_owner: {store, stack} | children_of: {...} |
        by_natural_key: [...] | unowned_since: {since: epoch seconds}}``.
        Returns one ``{observations, absent, partial: [errors], done}`` per request, in order.

        05 § observe ◆: a request answered ``Partial`` only with ``Transient``
        / ``Throttled`` errors is read again (``by_ids``: its unanswered
        identifiers only, ``_reread``), with the pauses of ``read_retry``, up
        to ``attempts`` reads (default ``read_retry.max_attempts``; 1: no
        retry) and never pausing past ``deadline`` (``time.monotonic()``).
        Errors still there after retries carry ``attempts``."""
        requests = list(requests)
        out = self._observe_once(backend_id, config, requests, phase)
        policy = self.read_retry
        limit = max(1, policy.max_attempts if attempts is None else attempts)
        tries = [1] * len(requests)
        attempt = 1
        while attempt < limit:
            again = {i: _reread(req, slot) for i, (req, slot) in enumerate(zip(requests, out, strict=True))
                     if _retryable(slot)}
            if not again:
                break
            errors = [e for i in again for e in out[i]["partial"]]
            throttled = any(e.get("class") == "Throttled" for e in errors)
            pause = policy.pause(attempt, max(float(e.get("retry_after") or 0.0) for e in errors), throttled)
            if deadline is not None and time.monotonic() + pause > deadline:
                log.info("observe %s on %s: %s; not read again (deadline)", backend_id, self.kind,
                         describe_errors(errors))
                break
            for i, (req, _) in sorted(again.items()):
                log.info("observe %s %s: %s; read again in %.2f s (attempt %d of %d)", backend_id,
                         _describe_read(req, requests[i]), describe_errors(out[i]["partial"]), pause,
                         attempt + 1, limit)
            with self.progress.waiting(("observe", threading.get_ident()),
                                       "throttled, retrying" if throttled else "read incomplete, retrying",
                                       seconds=pause, warning=True):
                time.sleep(pause)
            attempt += 1
            order = sorted(again)
            answers = self._observe_once(backend_id, config, [again[i][0] for i in order], phase)
            for i, answer in zip(order, answers, strict=True):
                tries[i] += 1
                out[i] = _merged(out[i], answer) if again[i][1] else answer
        for i, slot in enumerate(out):
            if tries[i] > 1 and slot["partial"]:
                for error in slot["partial"]:
                    error["attempts"] = tries[i]
                log.info("observe %s %s: still %s after %d attempts: incomplete", backend_id,
                         _describe_read(requests[i], requests[i]), describe_errors(slot["partial"]), tries[i])
        return out

    def _observe_once(self, backend_id: str, config: Mapping[str, Any], requests: list[Mapping[str, Any]],
                      phase: str) -> list[dict[str, Any]]:
        """One read of ``requests`` (and one more after a credential refresh, 10 § Expiry)."""
        if self.freshener is not None:
            self.freshener(backend_id, phase)
        if self._plain is not None:
            plain = self._plain
            out = plain.observe(backend_id, config, requests, phase)
            if any(p.get("refresh_credentials") for slot in out for p in slot["partial"]) and self.refresher:
                self.refresher(backend_id, phase)
                out = plain.observe(backend_id, config, requests, phase)
            return out
        msgs = []
        for i, req in enumerate(requests):
            msg = pb.ObserveRequest(request_id=i, type=req["type"])
            if "by_ids" in req:
                msg.by_ids.identifiers.extend(_jv(v) for v in req["by_ids"])
            elif "by_owner" in req:
                msg.by_owner.encoded_store_id = req["by_owner"]["store"]
                msg.by_owner.encoded_stack = req["by_owner"]["stack"]
            elif "children_of" in req:
                msg.children_of.parent_pid = req["children_of"]["parent_pid"]
                msg.children_of.collection = req["children_of"].get("collection", "")
            elif "by_natural_key" in req:
                msg.by_natural_key.keys.extend(_jv(v) for v in req["by_natural_key"])
            elif "unowned_since" in req:  # orphan suspects (03 § Recover)
                msg.unowned_since.since.FromNanoseconds(int(float(req["unowned_since"]["since"]) * 1e9))
            elif "inventory" in req:  # unowned resources for synth (06 `inventory`, resolve phase)
                msg.inventory.filter.CopyFrom(_jv(req["inventory"] or {}))
            else:
                raise ValueError(f"unsupported observe selector in {req!r}")
            msgs.append(msg)
        if not msgs:
            return []
        out = self._observe_batch(backend_id, config, msgs, phase)
        expired = any(p.get("refresh_credentials") for slot in out for p in slot["partial"])
        if expired and self.refresher is not None:
            self.refresher(backend_id, phase)  # 10 § Expiry: refresh, read again once
            out = self._observe_batch(backend_id, config, msgs, phase)
        return out

    def _observe_batch(self, backend_id: str, config: Mapping[str, Any], msgs: list[Any],
                       phase: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [{"observations": [], "absent": [], "partial": [], "done": False} for _ in msgs]
        request = pb.ObserveBatchRequest(phase=_PHASES[phase], backend=_backend(backend_id, config), requests=msgs)
        # 05 § observe, silence timeout (decided, Antoine 12-26): a provider sending
        # Progress per page or listing step is cut off only after OBSERVE_SILENCE_S
        # without any message; any other has the call timeout on the whole stream
        moving = bool(((self.description or {}).get("capabilities") or {}).get("observe_progress"))
        stream = self.stub.ObserveBatch(request, timeout=None if moving else self._timeout)
        watch = _SilenceWatch(stream, self._silence) if moving else None
        try:
            for resp in stream:
                if watch is not None:
                    watch.heard()
                slot = out[resp.request_id]
                which = resp.WhichOneof("result")
                if which == "observation":
                    slot["observations"].append(_observation(resp.observation))
                elif which == "absent":
                    slot["absent"].append(_from_jv(resp.absent.identifier))
                elif which == "partial":
                    slot["partial"].append(_error(resp.partial.error).to_dict())
                elif which == "done":
                    slot["done"] = True
                # "progress": liveness only (the watch heard it); unknown members are skipped
        except grpc.RpcError as exc:
            # 05 § observe: a stream that fails before a request's Done (the call
            # timeout or the silence timeout passed, the plugin is gone) leaves that
            # request Partial, with the failed RPC's class (§ Error taxonomy:
            # DEADLINE_EXCEEDED / UNAVAILABLE / silence → Transient, else Fatal),
            # never an exception out of the read: the read retries take a Transient
            # one (real AWS, 12-25: a Cloud Control ListResources answered after
            # ~38 s; the owner sweep's stream passed its 30 s and the uncaught error
            # ended `state rebuild`)
            error = (observe_silence_error(self._silence) if watch is not None and watch.fired
                     else observe_rpc_error(exc)).to_dict()
            for slot in out:
                if not slot["done"]:
                    slot["partial"].append(dict(error))
        finally:
            if watch is not None:
                watch.stop()
        return out

    def events(self, backend_id: str, config: Mapping[str, Any], cursor: str = "",
               types: Sequence[str] = (), max_events: int = 0) -> dict[str, Any] | None:
        """05 § events: changes after ``cursor`` (``""`` = start from now).
        ``{events: [{pid, kind, at}], cursor, expired}``; None when the provider
        has no change feed (``capabilities.events`` false)."""
        if not ((self.description or {}).get("capabilities") or {}).get("events"):
            return None
        def ask() -> Any:
            resp = self.stub.Events(pb.EventsRequest(phase=pb.PHASE_OBSERVE, backend=_backend(backend_id, config),
                                                     cursor=cursor, types=list(types), max_events=max_events),
                                    timeout=self._timeout)
            if resp.HasField("error"):
                raise _error(resp.error)
            return resp

        resp = self._refreshing(backend_id, "observe", ask)
        kinds = {pb.Event.CHANGED: "changed", pb.Event.DELETED: "deleted"}
        return {"events": [{"pid": e.pid, "kind": kinds.get(e.kind, "changed"),
                            "at": e.at.ToDatetime(tzinfo=_dt.UTC)} for e in resp.events],
                "cursor": resp.cursor, "expired": resp.cursor_expired}

    def owned_types(self, backend_id: str, config: Mapping[str, Any], *, store: str,
                    stack: str) -> dict[str, list[str]] | None:
        """05 § owned_types (proposal): ``{types, complete_for}`` — the registry
        types holding objects with both encoded markers, and the types that
        answer is complete for. None when the provider does not serve it
        (capability off, plain provider, or an RPC it does not implement).
        Raises ``ProviderError`` when the index could not be read."""
        if self._plain is not None or not ((self.description or {}).get("capabilities") or {}).get("owned_types"):
            return None

        def ask() -> Any:
            try:
                resp = self.stub.OwnedTypes(pb.OwnedTypesRequest(
                    phase=pb.PHASE_OBSERVE, backend=_backend(backend_id, config), encoded_store_id=store,
                    encoded_stack=stack), timeout=self._timeout)
            except grpc.RpcError as exc:
                if exc.code() == grpc.StatusCode.UNIMPLEMENTED:
                    return None
                raise ProviderError("Transient" if exc.code() in (grpc.StatusCode.UNAVAILABLE,
                                                                  grpc.StatusCode.DEADLINE_EXCEEDED) else "Fatal",
                                    f"OwnedTypes: {exc.details() or exc.code()}") from None
            if resp.HasField("error"):
                raise _error(resp.error)
            return resp

        resp = self._refreshing(backend_id, "observe", ask)
        if resp is None:
            return None
        return {"types": sorted(resp.types), "complete_for": sorted(resp.complete_for)}

    # ------------------------------------------------------------------ mutate

    def apply(self, backend_id: str, config: Mapping[str, Any], *, op: str, type_name: str,
              desired: Mapping[str, Any] | None = None, identifier: Any = None, step: str = "",
              prior: Mapping[str, Any] | None = None, ownership_tags: Mapping[str, str] | None = None,
              client_token: str = "", deadline: _dt.datetime | None = None) -> Done | Pending:
        if self._plain is not None:  # whole resource, no step, no client token (05)
            return self._plain.apply(backend_id, config, op=op, type_name=type_name, desired=desired,
                                     identifier=identifier, prior=prior, ownership_tags=ownership_tags,
                                     deadline=deadline)
        prior = prior or {}
        req = pb.ApplyRequest(
            phase=pb.PHASE_APPLY, backend=_backend(backend_id, config), op=_OPS[op], step=step or "",
            type=type_name, desired=_jv(dict(desired or {})),
            prior=pb.Prior(applied=_jv(prior.get("applied") or {}), observed=_jv(prior.get("observed") or {}),
                           private=prior.get("private") or b"", etag=prior.get("etag") or "",
                           owned_tags=sorted(prior.get("owned_tags") or [])),
            ownership_tags=dict(ownership_tags or {}), client_token=client_token,
        )
        if identifier is not None:
            req.identifier.CopyFrom(_jv(identifier))
        if deadline is not None:
            req.deadline.CopyFrom(_ts(deadline))
        lines = self._action_lines if self.project else None
        tag = lines.open(client_token) if lines is not None else None
        answered = False
        try:
            answer = self.stub.Apply(req, timeout=mutation_timeout(self._timeout, deadline))
            answered = True
        except grpc.RpcError as exc:
            error = mutation_rpc_error("Apply", exc)
            error.output = lines.close(tag, answered=False) if lines is not None else []
            raise error from None
        output = lines.close(tag, answered=answered) if lines is not None else []
        try:
            result = _operation(answer)
        except ProviderError as exc:
            exc.output = output  # 19 § The worker: shown under the failed action
            raise
        if output:
            result.output = output  # the apply output folds them under the action (19 PP4-2)
        return result

    def plan_resource(self, backend_id: str, config: Mapping[str, Any], *, type_name: str,
                      desired: Mapping[str, Any], identifier: Any = None, prior: Mapping[str, Any] | None = None,
                      ownership_tags: Mapping[str, str] | None = None) -> dict[str, Any]:
        """05 § ``plan_resource``: the provider's own plan of a create
        (``identifier`` None) or an update, at plan time (``observe`` phase).
        Plain providers only (``PlanResourceChange``); a Buldoz provider's
        types are planned by the engine from the registry."""
        if self._plain is None:
            raise ProviderError("Invalid", f"plan_resource: provider {self.kind} plans with the registry (05)",
                                code="NoFallback")
        plain = self._plain
        return self._refreshing(backend_id, "observe", lambda: plain.plan_resource(
            backend_id, config, type_name=type_name, desired=desired, identifier=identifier, prior=prior,
            ownership_tags=ownership_tags))

    def poll(self, backend_id: str, config: Mapping[str, Any], *, type_name: str, lro_token: str,
             deadline: _dt.datetime | None = None) -> Done | Pending:
        if self._plain is not None:
            return self._plain.unsupported("poll")
        req = pb.PollRequest(phase=pb.PHASE_APPLY, backend=_backend(backend_id, config), type=type_name,
                             lro_token=lro_token)
        if deadline is not None:
            req.deadline.CopyFrom(_ts(deadline))
        try:
            answer = self.stub.Poll(req, timeout=mutation_timeout(self._timeout, deadline))
        except grpc.RpcError as exc:
            raise mutation_rpc_error("Poll", exc) from None
        return _operation(answer)

    def identify(self, backend_id: str, config: Mapping[str, Any], *, type_name: str, mode: str,
                 desired: Mapping[str, Any] | None = None, client_token: str = "",
                 ownership_tags: Mapping[str, str] | None = None, pid_expected: str = "",
                 identifier_hint: Any = None, exclude_pids: Sequence[str] = ()) -> dict[str, Any]:
        if self._plain is not None:
            plain = self._plain
            return self._refreshing(backend_id, "observe", lambda: plain.identify(
                backend_id, config, type_name=type_name, mode=mode, desired=desired,
                ownership_tags=ownership_tags, exclude_pids=exclude_pids))
        req = pb.IdentifyRequest(
            phase=pb.PHASE_OBSERVE, backend=_backend(backend_id, config), type=type_name,
            mode=pb.IdentifyRequest.PLAN if mode == "plan" else pb.IdentifyRequest.RECOVER,
            desired=_jv(dict(desired or {})), client_token=client_token,
            ownership_tags=dict(ownership_tags or {}), pid_expected=pid_expected,
            exclude_pids=list(exclude_pids),
        )
        if identifier_hint is not None:
            req.identifier_hint.CopyFrom(_jv(identifier_hint))
        def ask() -> Any:
            resp = self.stub.Identify(req, timeout=self._timeout)
            if resp.WhichOneof("result") == "error":
                raise _error(resp.error)
            return resp

        resp = self._refreshing(backend_id, "observe", ask)
        which = resp.WhichOneof("result")
        if which == "found":
            return {"found": {"pid": resp.found.pid, "identifier": _from_jv(resp.found.identifier)}}
        if which == "ambiguous":
            return {"ambiguous": [{"pid": c.pid, "identifier": _from_jv(c.identifier)}
                                  for c in resp.ambiguous.candidates]}
        if which == "unknown_until_create":
            return {"unknown_until_create": True}
        return {"not_found": True}

    def import_(self, backend_id: str, config: Mapping[str, Any], *, type_name: str,
                identifier: Any) -> dict[str, Any]:
        if self._plain is not None:
            return self._plain.import_(backend_id, config, type_name=type_name, identifier=identifier)
        resp = self.stub.Import(pb.ImportRequest(phase=pb.PHASE_APPLY, backend=_backend(backend_id, config),
                                                 type=type_name, identifier=_jv(identifier)), timeout=self._timeout)
        if resp.HasField("error"):
            raise _error(resp.error)
        out = _observation(resp.observation)
        out["private"] = resp.private
        return out

    def put_secret(self, backend_id: str, config: Mapping[str, Any], *, uri: str, value: str, pid: str,
                   generation: int, ownership_tags: Mapping[str, str] | None = None) -> str:
        if self._plain is not None:
            return self._plain.unsupported("put_secret")
        resp = self.stub.PutSecret(pb.PutSecretRequest(
            phase=pb.PHASE_APPLY, backend=_backend(backend_id, config), uri=uri, value=value.encode("utf-8"),
            pid=pid, generation=generation, ownership_tags=dict(ownership_tags or {}),
        ), timeout=self._timeout)
        if resp.HasField("error"):
            raise _error(resp.error)
        return resp.version

    def secret_meta(self, backend_id: str, config: Mapping[str, Any], *, uri: str) -> dict[str, Any] | None:
        """Tags of the secret at a sink URI: ``{pid, generation, version}``, None if absent."""
        if self._plain is not None:
            return self._plain.unsupported("secret_meta")

        def ask() -> Any:
            resp = self.stub.SecretMeta(pb.SecretMetaRequest(phase=pb.PHASE_OBSERVE,
                                                             backend=_backend(backend_id, config), uri=uri),
                                        timeout=self._timeout)
            if resp.HasField("error"):
                raise _error(resp.error)
            return resp

        resp = self._refreshing(backend_id, "observe", ask)
        if not resp.exists:
            return None
        return {"pid": resp.pid, "generation": int(resp.generation), "version": resp.version}

    def get_secret(self, backend_id: str, config: Mapping[str, Any], *, uri: str) -> str:
        """The value of a secret this provider serves (``secrets`` phase, step 12).
        Raises ``ProviderError`` (``NotFound`` when absent). Sensitive: the
        caller keeps it in memory only."""
        if self._plain is not None:
            return self._plain.unsupported("get_secret")

        def ask() -> Any:
            resp = self.stub.GetSecret(pb.GetSecretRequest(phase=pb.PHASE_SECRETS, backend=_backend(backend_id, config),
                                                           uri=uri), timeout=self._timeout)
            if resp.HasField("error"):
                raise _error(resp.error)
            return resp

        return self._refreshing(backend_id, "secrets", ask).value.decode("utf-8")

    def wrap_key(self, backend_id: str, config: Mapping[str, Any], *, key_uri: str, plaintext: bytes,
                 context: Mapping[str, str]) -> bytes:
        """15 § Keys (step 14): wrap a store key under a KEK this provider serves (``secrets`` phase)."""
        if self._plain is not None:
            return self._plain.unsupported("wrap_key")

        def ask() -> Any:
            resp = self.stub.WrapKey(pb.WrapKeyRequest(phase=pb.PHASE_SECRETS, backend=_backend(backend_id, config),
                                                       key_uri=key_uri, plaintext=plaintext, context=dict(context)),
                                     timeout=self._timeout)
            if resp.HasField("error"):
                raise _error(resp.error)
            return resp

        return self._refreshing(backend_id, "secrets", ask).wrapped

    def unwrap_key(self, backend_id: str, config: Mapping[str, Any], *, key_uri: str, wrapped: bytes,
                   context: Mapping[str, str]) -> bytes:
        """The plaintext key (memory only); ``Forbidden`` without decrypt rights for ``context``."""
        if self._plain is not None:
            return self._plain.unsupported("unwrap_key")

        def ask() -> Any:
            resp = self.stub.UnwrapKey(pb.UnwrapKeyRequest(phase=pb.PHASE_SECRETS,
                                                           backend=_backend(backend_id, config), key_uri=key_uri,
                                                           wrapped=wrapped, context=dict(context)),
                                       timeout=self._timeout)
            if resp.HasField("error"):
                raise _error(resp.error)
            return resp

        return self._refreshing(backend_id, "secrets", ask).plaintext


def _permissions_capability(caps: pb.Capabilities) -> dict[str, Any] | None:
    """18 (proposal, M7.2): what the provider serves of the permissions capability; None: nothing."""
    if not caps.HasField("permissions"):
        return None
    perm = caps.permissions
    return {"requirements": perm.requirements, "render_formats": list(perm.render_formats), "check": perm.check,
            "condition_kinds": [pb.ConditionKind.Name(k).lower() for k in perm.condition_kinds]}


def _codec(codec: pb.OwnershipCodec) -> dict[str, Any]:
    return {
        "keys": {"managed_by": codec.keys.managed_by, "stack": codec.keys.stack, "address": codec.keys.address},
        "value_charset": codec.value_charset,
        "value_max": codec.value_max or 256,
        "case_sensitive": codec.case_sensitive,
    }
