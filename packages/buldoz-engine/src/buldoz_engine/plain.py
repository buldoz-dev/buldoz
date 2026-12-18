"""Plain-provider mode: the tfplugin fallback layer (05 § Wire protocol, step 17).

A provider whose ``Extension.Describe`` answers ``UNIMPLEMENTED`` is a plain
Terraform provider. ``BackendClient`` then hands every semantic operation to
:class:`PlainBackend`, which maps it to tfplugin6 (or tfplugin5) RPCs with
msgpack ``DynamicValue``s (``buldoz_provider.cty``), following the operation
mapping table of 05:

=================  ==========================================================
semantic op        fallback
=================  ==========================================================
describe           ``GetMetadata`` + ``GetProviderSchema`` +
                   ``GetResourceIdentitySchemas``; the rest from the curated
                   **plain-provider overlay** (types, identity config,
                   ownership codec, identity data source, provider config,
                   diagnostic pattern table)
whoami             ``ReadDataSource`` of the overlay's identity data source
update_credentials one provider instance per (backend, phase), configured
                   with that phase's credentials; restarted on refresh
observe            ``by_owner``: ``ListResource`` (types the provider lists);
                   ``by_ids``: parallel ``ReadResource``; nothing else
identify           plan: identity attributes present in the desired state;
                   recover: ``ListResource`` filtered by the owner markers
apply              ``PlanResourceChange`` + ``ApplyResourceChange``, always
                   ``Done`` (the provider waits internally), whole resource
import             ``ImportResourceState`` + ``ReadResource``
events, poll,      none
secrets
=================  ==========================================================

Pids are built by the engine (05 § Operation mapping):
``<kind>/<identity_config values joined by />/<type>/<JCS of the identity>``.

Diagnostics carry no machine code: the first error diagnostic is classified
by the overlay's pattern table, then the engine's default table; unmatched →
``Fatal`` (05 § Errors in fallback).

Overlay format: docs/plan/step17-plain.md § Overlay (proposal).
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import shutil
import tempfile
import threading
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import grpc

from buldoz_core.jcs import canonical_str
from buldoz_provider import cty
from buldoz_provider.gen.tfplugin5 import tfplugin5_pb2 as tf5
from buldoz_provider.gen.tfplugin5 import tfplugin5_pb2_grpc as tf5_grpc
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf6
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2_grpc as tf6_grpc
from buldoz_provider.goplugin import PluginClient, launch

from .environment import provider_env

if TYPE_CHECKING:  # pragma: no cover
    from .backend import BackendClient

__all__ = ["PlainBackend", "PlainOverlayError", "classify", "find_overlay", "load_overlay", "DEFAULT_PATTERNS"]

OVERLAY_ENV = "BULDOZ_PLAIN_OVERLAYS"  # os.pathsep-separated directories holding <kind>.json

# The engine's default diagnostic table (05 § Errors in fallback), tried after
# the overlay's. Conservative: phrases the large providers' SDKs use; anything
# else is Fatal.
DEFAULT_PATTERNS: list[dict[str, Any]] = [
    {"match": r"(?i)expired ?token|token (has|is) expired|RequestExpired", "class": "Transient",
     "refresh_credentials": True},
    {"match": r"(?i)throttl|rate exceeded|too many requests|RequestLimitExceeded|SlowDown", "class": "Throttled"},
    {"match": r"(?i)\balready exists\b|AlreadyExists|EntityAlreadyExists", "class": "AlreadyExists"},
    {"match": r"(?i)DependencyViolation|has dependen(t|cies)|\bin use\b", "class": "DependencyViolation"},
    {"match": r"(?i)AccessDenied|not authori[sz]ed|UnauthorizedOperation|Forbidden", "class": "Forbidden"},
    {"match": r"(?i)LimitExceeded|quota", "class": "QuotaExceeded"},
    {"match": r"(?i)\bnot found\b|does not exist|NotFound|NoSuch", "class": "NotFound"},
    {"match": r"(?i)ConflictingOperation|OperationInProgress|in progress", "class": "OperationInProgress"},
    {"match": r"(?i)InvalidParameter|ValidationError|\binvalid\b", "class": "Invalid"},
]
_CLASSES = frozenset({"Transient", "Throttled", "AlreadyExists", "PreconditionFailed", "DependencyViolation",
                      "OperationInProgress", "NotFound", "Invalid", "Forbidden", "QuotaExceeded", "Fatal"})


class PlainOverlayError(ValueError):
    """The plain-provider overlay is missing or malformed."""


# --------------------------------------------------------------------------- overlay


def find_overlay(kind: str, extra_dirs: Sequence[str | Path] = ()) -> Path | None:
    """``<kind>.json`` in ``extra_dirs`` then the ``BULDOZ_PLAIN_OVERLAYS`` directories."""
    dirs = [*extra_dirs, *(d for d in os.environ.get(OVERLAY_ENV, "").split(os.pathsep) if d)]
    for d in dirs:
        path = Path(d) / f"{kind}.json"
        if path.is_file():
            return path
    return None


def load_overlay(source: str | Path | Mapping[str, Any]) -> dict[str, Any]:
    """Read and check an overlay (a path or an already loaded mapping)."""
    data = dict(source) if isinstance(source, Mapping) else json.loads(Path(source).read_text("utf-8"))
    for key in ("kind", "types", "identity_config", "ownership_codec"):
        if key not in data:
            raise PlainOverlayError(f"plain-provider overlay: missing {key!r}")
    for name, spec in data["types"].items():
        if not isinstance(spec, Mapping) or not spec.get("tf_type"):
            raise PlainOverlayError(f"plain-provider overlay: type {name!r} needs a tf_type")
    for rule in data.get("diagnostics", []):
        re.compile(rule["match"])
        if rule.get("class") not in _CLASSES and rule.get("class") != "$class":
            raise PlainOverlayError(f"plain-provider overlay: unknown class {rule.get('class')!r}")
    return data


def classify(diagnostics: Sequence[Mapping[str, Any]], table: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """The 05 class of the first error diagnostic: the overlay table, then the
    default table; unmatched → ``Fatal``. A rule: ``{match: regex, field:
    summary|detail|any (default any), class: <class>|"$class", code?: str,
    refresh_credentials?: bool}``; ``$class``/``code`` may come from the named
    groups ``class``/``code`` of the match."""
    errors = [d for d in diagnostics if d.get("severity", "error") == "error"]
    if not errors:
        return {"class": "Fatal", "code": "", "message": "provider failed without a diagnostic"}
    diag = errors[0]
    summary, detail = str(diag.get("summary") or ""), str(diag.get("detail") or "")
    message = summary + (f": {detail}" if detail else "")
    for rule in [*table, *DEFAULT_PATTERNS]:
        field = rule.get("field", "any")
        text = summary if field == "summary" else detail if field == "detail" else f"{summary}\n{detail}"
        m = re.search(rule["match"], text)
        if not m:
            continue
        groups = m.groupdict()
        cls = groups.get("class") if rule.get("class") == "$class" else rule.get("class")
        if cls not in _CLASSES:
            continue
        return {"class": cls, "code": rule.get("code") or groups.get("code") or summary[:80], "message": message,
                "refresh_credentials": bool(rule.get("refresh_credentials"))}
    return {"class": "Fatal", "code": summary[:80], "message": message}


# --------------------------------------------------------------------------- protocol facade


class _TF:
    """tfplugin5 and tfplugin6 behind one set of calls (the v5 names differ:
    ``GetSchema``, ``Configure``, ``ValidateResourceTypeConfig``…; the message
    fields the fallback uses are the same)."""

    def __init__(self, client: PluginClient):
        self.version = client.protocol_version
        if self.version == 5:
            self.pb, self.stub = tf5, tf5_grpc.ProviderStub(client.channel)
        else:
            self.pb, self.stub = tf6, tf6_grpc.ProviderStub(client.channel)
        self.calls: list[str] = []  # RPC names, for the call log (WP-02)

    def _rpc(self, name6: str, name5: str | None = None):
        name = name5 if self.version == 5 and name5 else name6
        self.calls.append(name)
        method = getattr(self.stub, name)

        def call(*args: Any, **kwargs: Any) -> Any:
            try:
                return method(*args, **kwargs)
            except grpc.RpcError as exc:
                raise _rpc_error(name, exc) from None

        return call

    def metadata(self, timeout: float):
        return self._rpc("GetMetadata")(self.pb.GetMetadata.Request(), timeout=timeout)

    def schema(self, timeout: float):
        return self._rpc("GetProviderSchema", "GetSchema")(self.pb.GetProviderSchema.Request(), timeout=timeout)

    def identity_schemas(self, timeout: float):
        return self._rpc("GetResourceIdentitySchemas")(self.pb.GetResourceIdentitySchemas.Request(), timeout=timeout)

    def configure(self, config: bytes, timeout: float):
        req = (self.pb.Configure.Request if self.version == 5 else self.pb.ConfigureProvider.Request)(
            config=self.pb.DynamicValue(msgpack=config), terraform_version="buldoz")
        return self._rpc("ConfigureProvider", "Configure")(req, timeout=timeout)

    def identity(self, data: bytes | None) -> Any:
        return None if data is None else self.pb.ResourceIdentityData(
            identity_data=self.pb.DynamicValue(msgpack=data))

    def read(self, type_name: str, state: bytes, private: bytes, timeout: float, identity: bytes | None = None):
        req = self.pb.ReadResource.Request(type_name=type_name, current_state=self.pb.DynamicValue(msgpack=state),
                                           private=private)
        if identity is not None:
            req.current_identity.CopyFrom(self.identity(identity))
        return self._rpc("ReadResource")(req, timeout=timeout)

    def plan(self, type_name: str, prior: bytes, proposed: bytes, config: bytes, private: bytes, timeout: float,
             identity: bytes | None = None):
        req = self.pb.PlanResourceChange.Request(
            type_name=type_name, prior_state=self.pb.DynamicValue(msgpack=prior),
            proposed_new_state=self.pb.DynamicValue(msgpack=proposed), config=self.pb.DynamicValue(msgpack=config),
            prior_private=private)
        if identity is not None:
            req.prior_identity.CopyFrom(self.identity(identity))
        return self._rpc("PlanResourceChange")(req, timeout=timeout)

    def apply(self, type_name: str, prior: bytes, planned: Any, config: bytes, timeout: float):
        """``planned``: the PlanResourceChange response (state, private, identity)."""
        req = self.pb.ApplyResourceChange.Request(
            type_name=type_name, prior_state=self.pb.DynamicValue(msgpack=prior),
            planned_state=planned.planned_state, config=self.pb.DynamicValue(msgpack=config),
            planned_private=planned.planned_private)
        if planned.HasField("planned_identity"):
            req.planned_identity.CopyFrom(planned.planned_identity)
        return self._rpc("ApplyResourceChange")(req, timeout=timeout)

    def import_(self, type_name: str, identity: bytes | None, id_text: str, timeout: float):
        req = self.pb.ImportResourceState.Request(type_name=type_name, id=id_text)
        if identity is not None:
            req.identity.identity_data.CopyFrom(self.pb.DynamicValue(msgpack=identity))
        return self._rpc("ImportResourceState")(req, timeout=timeout)

    def list_(self, type_name: str, config: bytes, timeout: float) -> Iterator[Any]:
        stream = self._rpc("ListResource")(self.pb.ListResource.Request(
            type_name=type_name, config=self.pb.DynamicValue(msgpack=config), include_resource_object=True),
            timeout=timeout)
        try:
            yield from stream
        except grpc.RpcError as exc:
            raise _rpc_error("ListResource", exc) from None

    def read_data_source(self, type_name: str, config: bytes, timeout: float):
        return self._rpc("ReadDataSource")(self.pb.ReadDataSource.Request(
            type_name=type_name, config=self.pb.DynamicValue(msgpack=config)), timeout=timeout)


def _rpc_error(name: str, exc: grpc.RpcError) -> Exception:
    """A failed RPC (not a diagnostic): the plugin crashed or is unreachable.
    Unavailable / deadline → Transient (retried); anything else → Fatal."""
    from .backend import ProviderError

    code = exc.code() if hasattr(exc, "code") else None
    cls = "Transient" if code in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED) else "Fatal"
    details = exc.details() if hasattr(exc, "details") else str(exc)
    return ProviderError(cls, f"{name} failed: {details}", code=f"rpc:{code.name if code else 'UNKNOWN'}",
                         outcome_unknown=name == "ApplyResourceChange")


def _diags(diagnostics: Any) -> list[dict[str, Any]]:
    out = []
    for d in diagnostics:
        out.append({"severity": "error" if d.severity == d.ERROR else "warning", "summary": d.summary,
                    "detail": d.detail})
    return out


def _jsonable(value: Any) -> Any:
    """cty values → JSON-able: unknowns → None, Decimals → int/float."""
    if isinstance(value, cty.Unknown):
        return None
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return value


def _unscrubbed(value: Any) -> Any:
    """Stored observations hold HMAC/encrypted markers for sensitive values; a
    provider must never receive those: they become null (unknown to us)."""
    if isinstance(value, Mapping):
        if value.get("$t") in ("hmac", "enc"):
            return None
        return {k: _unscrubbed(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_unscrubbed(v) for v in value]
    return value


# --------------------------------------------------------------------------- the adapter


class _Instance:
    """One provider process configured for one (backend, phase)."""

    def __init__(self, client: PluginClient, socket_dir: str):
        self.client = client
        self.socket_dir = socket_dir
        self.tf = _TF(client)

    def close(self) -> None:
        try:
            # the provider answered Shutdown: its teardown is reaped in the background
            self.client.shutdown(wait=False)
        finally:
            shutil.rmtree(self.socket_dir, ignore_errors=True)


class PlainBackend:
    """The semantic operations of ``BackendClient`` over plain tfplugin RPCs."""

    def __init__(self, owner: BackendClient, overlay: Mapping[str, Any]):
        self.owner = owner
        self.overlay = dict(overlay)
        self.kind = owner.kind
        self._timeout = owner._timeout
        self._lock = threading.Lock()
        self._instances: dict[tuple[str, str], _Instance] = {}
        self._starting: dict[tuple[str, str], threading.Lock] = {}  # one launch per key at a time
        self._credentials: dict[tuple[str, str], Any] = {}
        self._types: dict[str, dict[str, Any]] = {k: dict(v) for k, v in self.overlay["types"].items()}
        self._by_tf = {v["tf_type"]: k for k, v in self._types.items()}
        self._patterns = list(self.overlay.get("diagnostics", []))
        self.rpc_log: list[str] = []
        # schema discovery on the process the owner launched for Describe
        assert owner._client is not None
        meta_tf = _TF(owner._client)
        self.protocol_version = meta_tf.version
        schema = meta_tf.schema(self._timeout)
        problems = _diags(schema.diagnostics)
        if any(p["severity"] == "error" for p in problems):
            raise PlainOverlayError(f"GetProviderSchema of {self.kind} failed: {problems}")
        from .backend import ProviderError

        try:
            meta = meta_tf.metadata(self._timeout)
            self._listable = {m.type_name for m in meta.list_resources}
        except ProviderError:  # older providers: no GetMetadata
            self._listable = set()
        self._listable |= set(schema.list_resource_schemas.keys())
        try:
            ids = meta_tf.identity_schemas(self._timeout)
            self._identity_schemas = dict(ids.identity_schemas)
        except ProviderError:  # providers before resource identity
            self._identity_schemas = {}
        self.rpc_log.extend(meta_tf.calls)
        self._provider_type = cty.block_type(schema.provider.block)
        self._resource_types = {k: cty.block_type(v.block) for k, v in schema.resource_schemas.items()}
        self._data_types = {k: cty.block_type(v.block) for k, v in schema.data_source_schemas.items()}
        self._list_types = {k: cty.block_type(v.block) for k, v in schema.list_resource_schemas.items()}
        self._sensitive = {k: {a.name for a in v.block.attributes if a.sensitive}
                           for k, v in schema.resource_schemas.items()}
        self._computed_only = {k: {a.name for a in v.block.attributes if a.computed and not a.optional}
                               for k, v in schema.resource_schemas.items()}
        self._optional_computed = {k: {a.name for a in v.block.attributes if a.computed and a.optional}
                                   for k, v in schema.resource_schemas.items()}
        missing = sorted(t["tf_type"] for t in self._types.values() if t["tf_type"] not in self._resource_types)
        if missing:
            raise PlainOverlayError(f"overlay of {self.kind} names resource types the provider lacks: {missing}")

    # ------------------------------------------------------------------ describe

    def describe(self) -> dict[str, Any]:
        return {
            "kind": self.overlay.get("kind", self.kind),
            "contract": 0,
            "plain": True,
            "protocol_version": self.protocol_version,
            "identity_config": list(self.overlay["identity_config"]),
            "types": {name: "" for name in sorted(self._types)},
            "capabilities": {"events": False, "lro": False, "unowned_since": False, "put_secret": False,
                             "steps": False, "client_token": False},
            "ownership_codec": dict(self.overlay["ownership_codec"]),
            "concurrency": {"max_inflight": int(self.overlay.get("max_inflight") or 8), "rates_per_second": {},
                            "op_family": {}},
        }

    def supports(self, type_name: str, selector: str) -> bool:
        """Can the fallback serve this observe selector for this type?"""
        spec = self._types.get(type_name)
        if spec is None:
            return False
        if selector in ("by_ids", "by_natural_key"):  # a natural key holding the identity reads by id
            return True
        if selector in ("by_owner", "inventory"):
            return spec["tf_type"] in self._listable and bool(spec.get("tag_attribute"))
        return False

    # ------------------------------------------------------------------ instances

    def close(self) -> None:
        with self._lock:
            instances, self._instances = list(self._instances.values()), {}
        for inst in instances:
            try:
                inst.close()
            except Exception:  # noqa: BLE001 - best effort on shutdown
                pass

    def _instance(self, backend_id: str, config: Mapping[str, Any], phase: str) -> _Instance:
        key = (backend_id, phase)
        with self._lock:
            inst = self._instances.get(key)
            starting = self._starting.setdefault(key, threading.Lock())
        if inst is not None and inst.client.process.poll() is None:
            return inst
        with starting:  # concurrent callers (parallel reads, the executor's workers) share one launch
            return self._launch(key, config)

    def _launch(self, key: tuple[str, str], config: Mapping[str, Any]) -> _Instance:
        with self._lock:
            inst = self._instances.get(key)
            creds = self._credentials.get(key)
        if inst is not None and inst.client.process.poll() is None:
            return inst
        socket_dir = tempfile.mkdtemp(prefix="trp-", dir="/tmp")
        os.chmod(socket_dir, 0o700)
        env = provider_env(self.owner._env)  # 13 § Provider environment
        client = launch(self.owner._command, env=env, auto_mtls=self.owner._auto_mtls, versions=(5, 6),
                        socket_dir=socket_dir, timeout=self._timeout)
        inst = _Instance(client, socket_dir)
        try:
            resp = inst.tf.configure(cty.encode_msgpack(self._provider_config(config, creds), self._provider_type),
                                     self._timeout)
            self._raise(resp.diagnostics, inst)
        except BaseException:
            inst.close()
            raise
        with self._lock:
            old = self._instances.get(key)
            self._instances[key] = inst
        if old is not None:
            old.close()
        return inst

    def _provider_config(self, config: Mapping[str, Any], creds: Any) -> dict[str, Any]:
        """The overlay's ``provider_config``: attribute → ``"config.<key>"``,
        ``"credentials"`` (all of them), ``"credentials.<key>"`` or a literal."""
        out: dict[str, Any] = {name: None for name in self._provider_type.attrs}
        for name, source in (self.overlay.get("provider_config") or {}).items():
            value: Any = source
            if isinstance(source, str) and source.startswith("config."):
                value = config.get(source[len("config."):])
            elif source == "credentials":
                value = dict(creds) if isinstance(creds, Mapping) else None
            elif isinstance(source, str) and source.startswith("credentials."):
                value = (creds or {}).get(source[len("credentials."):]) if isinstance(creds, Mapping) else None
            out[name] = value
        return out

    def _log(self, inst: _Instance) -> None:
        calls, inst.tf.calls = inst.tf.calls, []
        with self._lock:
            self.rpc_log.extend(calls)

    def _raise(self, diagnostics: Any, inst: _Instance | None = None) -> None:
        from .backend import ProviderError

        if inst is not None:
            self._log(inst)
        problems = _diags(diagnostics)
        if not any(p["severity"] == "error" for p in problems):
            return
        c = classify(problems, self._patterns)
        raise ProviderError(c["class"], c["message"], code=c["code"],
                            refresh_credentials=c.get("refresh_credentials", False))

    # ------------------------------------------------------------------ identity

    def update_credentials(self, backend_id: str, config: Mapping[str, Any], phase: str,
                           credentials: Mapping[str, Any]) -> None:
        """10 § Backend contract impact: the (backend, phase) instance is
        restarted with the new credentials on its next use."""
        key = (backend_id, phase)
        with self._lock:
            self._credentials[key] = dict(credentials)
            old = self._instances.pop(key, None)
        if old is not None:
            old.close()

    def whoami(self, backend_id: str, config: Mapping[str, Any], phase: str) -> dict[str, Any]:
        from .backend import IdentityUnavailable

        ident = self.overlay.get("identity") or {}
        source = ident.get("data_source")
        if not source or source not in self._data_types:
            raise IdentityUnavailable(
                f"plain provider {self.kind}: the overlay names no identity data source, so the identity of "
                f"backend {backend_id} (phase {phase}) cannot be checked (10 § Identity check)")
        inst = self._instance(backend_id, config, phase)
        t = self._data_types[source]
        resp = inst.tf.read_data_source(source, cty.encode_msgpack({k: None for k in t.attrs}, t), self._timeout)
        self._raise(resp.diagnostics, inst)
        state = _jsonable(cty.decode_msgpack(resp.state.msgpack, t)) or {}
        identity = {k: str(state.get(v)) for k, v in (ident.get("fields") or {}).items() if state.get(v) is not None}
        return {"principal": str(state.get(ident.get("principal", "")) or ""), "identity": identity,
                "ownership_codec": dict(self.overlay["ownership_codec"])}

    # ------------------------------------------------------------------ values

    def _spec(self, type_name: str) -> dict[str, Any]:
        from .backend import ProviderError

        spec = self._types.get(type_name)
        if spec is None:
            raise ProviderError("Invalid", f"type {type_name} is not in the plain-provider overlay of {self.kind}")
        return spec

    def _identity_attrs(self, type_name: str) -> list[str]:
        spec = self._spec(type_name)
        if spec.get("identity"):
            return list(spec["identity"])
        schema = self._identity_schemas.get(spec["tf_type"])
        if schema is not None:
            return [a.name for a in schema.identity_attributes]
        return ["id"]

    def _ident(self, type_name: str, identifier: Any) -> dict[str, Any]:
        """An engine identifier as the identity object (a bare value names the
        single identity attribute, as adopt identifiers may)."""
        if isinstance(identifier, Mapping):
            return dict(identifier)
        return {self._identity_attrs(type_name)[0]: identifier}

    def _identity_bytes(self, tf_type: str, identity: Mapping[str, Any] | None) -> bytes | None:
        schema = self._identity_schemas.get(tf_type)
        if schema is None or not identity:
            return None
        t = cty.object_type({a.name: cty.parse_type(a.type) for a in schema.identity_attributes})
        if any(identity.get(k) is None for k in t.attrs):
            return None
        return cty.encode_msgpack({k: identity.get(k) for k in t.attrs}, t)

    def pid(self, type_name: str, config: Mapping[str, Any], identity: Mapping[str, Any]) -> str:
        """05: ``<kind>/<identity_config values>/<type>/<JCS identity>``; a key the
        type's ``global_config`` lists does not scope it (a global resource) and
        reads ``-``, so every backend sees the same pid."""
        wild = set(self._spec(type_name).get("global_config") or ())
        parts = ["-" if k in wild else str(config.get(k, "")) for k in self.overlay["identity_config"]]
        return "/".join([self.kind, *parts, type_name, canonical_str(dict(identity))])

    def _identity_of(self, type_name: str, state: Mapping[str, Any]) -> dict[str, Any] | None:
        attrs = self._identity_attrs(type_name)
        if any(state.get(a) is None for a in attrs):
            return None
        return {a: state[a] for a in attrs}

    def _full(self, tf_type: str, values: Mapping[str, Any] | None) -> dict[str, Any] | None:
        if values is None:
            return None
        t = self._resource_types[tf_type]
        return {name: values.get(name) for name in t.attrs}

    def _tags_of(self, type_name: str, state: Mapping[str, Any]) -> dict[str, str]:
        spec = self._spec(type_name)
        attr = spec.get("tag_attribute")
        raw = state.get(attr) if attr else None
        if isinstance(raw, list):
            return {str(t.get("Key")): str(t.get("Value")) for t in raw if isinstance(t, Mapping)}
        if isinstance(raw, Mapping):
            return {str(k): str(v) for k, v in raw.items()}
        return {}

    def _with_markers(self, type_name: str, values: dict[str, Any], markers: Mapping[str, str] | None) -> None:
        spec = self._spec(type_name)
        attr = spec.get("tag_attribute")
        if not attr or not markers:
            return
        if spec.get("tag_format") == "map":
            values[attr] = {**(values.get(attr) or {}), **markers}
            return
        tags = [t for t in values.get(attr) or [] if t.get("Key") not in markers]
        tags += [{"Key": k, "Value": v} for k, v in markers.items()]
        values[attr] = sorted(tags, key=lambda t: str(t["Key"]))

    def _keep_foreign(self, type_name: str, values: dict[str, Any], applied: Mapping[str, Any],
                      observed: Mapping[str, Any]) -> None:
        """A plain provider writes the whole resource, so an update would erase
        what others set. Three-way rule (02 § ownership): an attribute Buldoz
        never applied and does not set keeps its observed value; tags others
        added stay, tags Buldoz applied and no longer wants go."""
        spec = self._spec(type_name)
        tf_type = spec["tf_type"]
        tag_attr = spec.get("tag_attribute")
        for name in self._resource_types[tf_type].attrs:
            if name == tag_attr or name in self._computed_only.get(tf_type, set()):
                continue
            if values.get(name) is None and applied.get(name) is None and observed.get(name) is not None:
                values[name] = observed[name]
        if not tag_attr:
            return
        mine = self._tag_map(applied.get(tag_attr))
        wanted = self._tag_map(values.get(tag_attr))
        merged = {k: v for k, v in self._tag_map(observed.get(tag_attr)).items() if k not in mine or k in wanted}
        merged.update(wanted)
        if not merged and values.get(tag_attr) is None:
            return
        if spec.get("tag_format") == "map":
            values[tag_attr] = merged
        else:
            values[tag_attr] = [{"Key": k, "Value": v} for k, v in sorted(merged.items())]

    @staticmethod
    def _tag_map(raw: Any) -> dict[str, str]:
        if isinstance(raw, list):
            return {str(t.get("Key")): str(t.get("Value")) for t in raw if isinstance(t, Mapping)}
        if isinstance(raw, Mapping):
            return {str(k): str(v) for k, v in raw.items()}
        return {}

    def _observation(self, type_name: str, config: Mapping[str, Any], state: Mapping[str, Any],
                     identity: Mapping[str, Any] | None, via: str) -> dict[str, Any] | None:
        spec = self._spec(type_name)
        state = _jsonable(dict(state))
        # the overlay's identity attributes win (stable pids whether or not the
        # provider returns a resource identity); else the provider's identity
        declared = self._identity_of(type_name, state) if spec.get("identity") else None
        identity = declared or (_jsonable(dict(identity)) if identity else self._identity_of(type_name, state))
        if identity is None:
            return None
        props = {k: v for k, v in state.items() if v is not None}
        sensitive = sorted(k for k in self._sensitive.get(spec["tf_type"], set()) if k in props)
        return {"pid": self.pid(type_name, config, identity), "identifier": identity, "type": type_name,
                "properties": props, "sensitive_paths": [[k] for k in sensitive],
                "tags": self._tags_of(type_name, state), "via": via,
                "observed_at": _dt.datetime.now(_dt.UTC)}

    def _decode_identity(self, tf_type: str, data: Any) -> dict[str, Any] | None:
        schema = self._identity_schemas.get(tf_type)
        if schema is None or not (data.msgpack or data.json):
            return None
        t = cty.object_type({a.name: cty.parse_type(a.type) for a in schema.identity_attributes})
        value = cty.decode_msgpack(data.msgpack, t) if data.msgpack else cty.decode_json(data.json, t)
        return _jsonable(value)

    # ------------------------------------------------------------------ observe

    def _read(self, inst: _Instance, type_name: str, config: Mapping[str, Any],
              identifier: Mapping[str, Any]) -> dict[str, Any] | None:
        spec = self._spec(type_name)
        tf_type = spec["tf_type"]
        t = self._resource_types[tf_type]
        identifier = self._ident(type_name, identifier)
        current = self._full(tf_type, identifier)
        resp = inst.tf.read(tf_type, cty.encode_msgpack(current, t), b"", self._timeout,
                            self._identity_bytes(tf_type, identifier))
        self._raise(resp.diagnostics, inst)
        state = cty.decode_msgpack(resp.new_state.msgpack, t) if resp.new_state.msgpack else None
        if not state:
            return None
        identity = self._decode_identity(tf_type, resp.new_identity.identity_data) if resp.HasField(
            "new_identity") else None
        return self._observation(type_name, config, state, identity or identifier, "read")

    def _list(self, inst: _Instance, type_name: str, config: Mapping[str, Any],
              tags: Mapping[str, str]) -> list[dict[str, Any]]:
        spec = self._spec(type_name)
        tf_type = spec["tf_type"]
        lt = self._list_types.get(tf_type)
        list_config = {name: None for name in (lt.attrs if lt is not None else {})}
        for name, source in (self.overlay.get("list_config") or {"tags": "$owner_tags"}).items():
            list_config[name] = dict(tags) if source == "$owner_tags" else source
        out = []
        t = self._resource_types[tf_type]
        stream = inst.tf.list_(tf_type, cty.encode_msgpack(list_config, lt) if lt is not None else b"",
                               self._timeout)
        for event in stream:
            if len(event.diagnostic):
                self._raise(event.diagnostic, inst)
            identity = self._decode_identity(tf_type, event.identity.identity_data) if event.HasField(
                "identity") else None
            if event.resource_object.msgpack:
                state = cty.decode_msgpack(event.resource_object.msgpack, t)
                obs = self._observation(type_name, config, state, identity, "bulk")
            elif identity is not None:
                obs = self._read(inst, type_name, config, identity)
                if obs is not None:
                    obs["via"] = "bulk"
            else:
                obs = None
            if obs is not None and all(obs["tags"].get(k) == v for k, v in tags.items()):
                out.append(obs)
        self._log(inst)
        return out

    def observe(self, backend_id: str, config: Mapping[str, Any], requests: Sequence[Mapping[str, Any]],
                phase: str = "observe") -> list[dict[str, Any]]:
        from .backend import ProviderError

        out = []
        for req in requests:
            slot: dict[str, Any] = {"observations": [], "absent": [], "partial": [], "done": False}
            out.append(slot)
            type_name = req["type"]
            try:
                inst = self._instance(backend_id, config, phase)
                if "by_ids" in req or "by_natural_key" in req:
                    ids = list(req.get("by_ids") or [])
                    if "by_natural_key" in req:  # a key holding the identity attributes reads directly
                        attrs = self._identity_attrs(type_name)
                        for key in req["by_natural_key"]:
                            if not isinstance(key, Mapping) or any(key.get(a) is None for a in attrs):
                                raise ProviderError("Invalid", f"natural key {key!r} of {type_name} does not hold "
                                                    f"its identity {attrs} (plain provider {self.kind})",
                                                    code="NoFallback")
                            ids.append({a: key[a] for a in attrs})

                    def one(identifier: Any, inst: _Instance = inst, type_name: str = type_name) -> Any:
                        try:
                            return identifier, self._read(inst, type_name, config, identifier), None
                        except ProviderError as err:
                            return identifier, None, err

                    with ThreadPoolExecutor(max_workers=max(1, min(8, len(ids) or 1))) as pool:
                        for identifier, obs, exc in pool.map(one, ids):
                            if exc is not None and exc.error_class != "NotFound":
                                slot["partial"].append(exc.to_dict())
                            elif obs is None:
                                slot["absent"].append(identifier)
                            else:
                                slot["observations"].append(obs)
                elif "by_owner" in req and self.supports(type_name, "by_owner"):
                    codec = self.overlay["ownership_codec"]["keys"]
                    tags = {codec["managed_by"]: req["by_owner"]["store"], codec["stack"]: req["by_owner"]["stack"]}
                    slot["observations"] = self._list(inst, type_name, config, tags)
                elif "inventory" in req and self.supports(type_name, "inventory"):
                    # 06 `inventory`: objects no stack manages (no managed-by
                    # marker), filtered by tags and/or identifiers
                    filt = dict(req["inventory"] or {})
                    managed = self.overlay["ownership_codec"]["keys"]["managed_by"]
                    wanted = [self._ident(type_name, i) for i in filt.get("by_ids") or []]
                    slot["observations"] = [
                        o for o in self._list(inst, type_name, config, dict(filt.get("tags") or {}))
                        if managed not in o["tags"] and (not wanted or o["identifier"] in wanted)]
                else:
                    which = next((k for k in req if k != "type"), "?")
                    raise ProviderError("Invalid", f"{which} has no tfplugin fallback for {type_name} "
                                        f"(plain provider {self.kind})", code="NoFallback")
                slot["done"] = True
            except ProviderError as exc:
                slot["partial"].append(exc.to_dict())
        return out

    def identify(self, backend_id: str, config: Mapping[str, Any], *, type_name: str, mode: str,
                 desired: Mapping[str, Any] | None = None, ownership_tags: Mapping[str, str] | None = None,
                 exclude_pids: Sequence[str] = (), **_: Any) -> dict[str, Any]:
        desired = dict(desired or {})
        identity = self._identity_of(type_name, desired)
        if mode == "plan":
            if identity is not None:
                return {"found": {"pid": self.pid(type_name, config, identity), "identifier": identity}}
            return {"unknown_until_create": True}
        inst = self._instance(backend_id, config, "observe")
        if ownership_tags and self.supports(type_name, "by_owner"):
            found = [o for o in self._list(inst, type_name, config, ownership_tags) if o["pid"] not in exclude_pids]
            if len(found) == 1:
                return {"found": {"pid": found[0]["pid"], "identifier": found[0]["identifier"]}}
            if found:
                return {"ambiguous": [{"pid": o["pid"], "identifier": o["identifier"]} for o in found]}
        if identity is not None:
            obs = self._read(inst, type_name, config, identity)
            if obs is not None and obs["pid"] not in exclude_pids:
                return {"found": {"pid": obs["pid"], "identifier": obs["identifier"]}}
        return {"not_found": True}

    # ------------------------------------------------------------------ mutate

    def apply(self, backend_id: str, config: Mapping[str, Any], *, op: str, type_name: str,
              desired: Mapping[str, Any] | None = None, identifier: Any = None,
              prior: Mapping[str, Any] | None = None, ownership_tags: Mapping[str, str] | None = None,
              deadline: Any = None, **_: Any) -> Any:
        """Whole resource, always ``Done`` (05: the provider waits internally,
        so the call may last until the action's ``deadline``; composite steps
        and client tokens do not exist here)."""
        from .backend import Done, ProviderError, mutation_timeout

        spec = self._spec(type_name)
        tf_type = spec["tf_type"]
        t = self._resource_types[tf_type]
        inst = self._instance(backend_id, config, "apply")
        prior = dict(prior or {})
        prior_state = None
        ident = self._ident(type_name, identifier) if identifier is not None else None
        if op != "create":
            observed = _unscrubbed(dict(prior.get("observed") or {}))
            prior_state = self._full(tf_type, {**observed, **(ident or {})})
        if op == "delete":
            config_v = proposed = None
        else:
            values = _unscrubbed(dict(desired or {}))
            if op == "update":
                self._keep_foreign(type_name, values, _unscrubbed(dict(prior.get("applied") or {})), observed)
            self._with_markers(type_name, values, ownership_tags)
            for name in self._computed_only.get(tf_type, set()):
                values.pop(name, None)
            config_v = self._full(tf_type, values)
            proposed = dict(config_v)
            if prior_state is not None:  # ProposedNew: computed values carry over
                for name in self._computed_only.get(tf_type, set()) | self._optional_computed.get(tf_type, set()):
                    if proposed.get(name) is None:
                        proposed[name] = prior_state.get(name)

        def enc(value: Any) -> bytes:
            return cty.encode_msgpack(value, t)

        try:
            planned = inst.tf.plan(tf_type, enc(prior_state), enc(proposed), enc(config_v),
                                   prior.get("private") or b"", self._timeout, self._identity_bytes(tf_type, ident))
            self._raise(planned.diagnostics, inst)
            if op == "update" and len(planned.requires_replace):
                paths = [[s.attribute_name for s in p.steps] for p in planned.requires_replace]
                raise ProviderError("Invalid", f"{type_name}: the provider requires replacing the resource for "
                                    f"{paths}; the registry should mark them create-only", code="RequiresReplace")
            resp = inst.tf.apply(tf_type, enc(prior_state), planned, enc(config_v),
                                 mutation_timeout(self._timeout, deadline))
            self._raise(resp.diagnostics, inst)
        except ProviderError as exc:
            if op == "delete" and exc.error_class == "NotFound" and ident is not None:
                self._confirm_absent(inst, type_name, config, ident, exc)
            raise
        if op == "delete":
            return Done(self.pid(type_name, config, ident or {}), identifier, None)
        state = cty.decode_msgpack(resp.new_state.msgpack, t) if resp.new_state.msgpack else None
        if not state:
            raise ProviderError("Fatal", f"{type_name}: ApplyResourceChange returned no state")
        identity = self._decode_identity(tf_type, resp.new_identity.identity_data) if resp.HasField(
            "new_identity") else None
        obs = self._observation(type_name, config, state, identity, "read")
        if obs is None:
            raise ProviderError("Fatal", f"{type_name}: no identity in the applied state")
        return Done(obs["pid"], obs["identifier"], obs["properties"], obs["sensitive_paths"], resp.private, "")

    def _confirm_absent(self, inst: _Instance, type_name: str, config: Mapping[str, Any],
                        ident: Mapping[str, Any], exc: Exception) -> None:
        """A delete's diagnostic classified ``NotFound`` (which the engine takes
        as success, 05) is only a phrase match ("not found", "does not exist":
        a referenced object may be what is missing): read the object; still
        there → ``Fatal``, so it is never tombstoned while it exists."""
        from .backend import ProviderError

        try:
            still = self._read(inst, type_name, config, ident)
        except ProviderError as err:
            if err.error_class == "NotFound":
                return
            raise ProviderError("Fatal", f"{type_name} {ident}: the delete answered {exc} and the read that "
                                f"should confirm the object is gone failed: {err.message}", code=err.code) from None
        if still is not None:
            raise ProviderError("Fatal", f"{type_name} {ident}: the delete answered {exc}, but the object still "
                                "exists", code=getattr(exc, "code", "")) from None

    def import_(self, backend_id: str, config: Mapping[str, Any], *, type_name: str,
                identifier: Any) -> dict[str, Any]:
        from .backend import ProviderError

        spec = self._spec(type_name)
        tf_type = spec["tf_type"]
        inst = self._instance(backend_id, config, "apply")
        ident = self._ident(type_name, identifier)
        identity_bytes = self._identity_bytes(tf_type, ident)
        id_text = str(next(iter(ident.values()))) if len(ident) == 1 else json.dumps(ident, sort_keys=True)
        resp = inst.tf.import_(tf_type, identity_bytes, id_text, self._timeout)
        self._raise(resp.diagnostics, inst)
        if not resp.imported_resources:
            raise ProviderError("NotFound", f"{type_name} {ident}: nothing imported")
        obs = self._read(inst, type_name, config, ident)
        if obs is None:
            raise ProviderError("NotFound", f"{type_name} {ident} does not exist")
        obs["private"] = b""
        return obs

    def unsupported(self, op: str) -> Any:
        from .backend import ProviderError

        raise ProviderError("Invalid", f"{op} needs a Buldoz provider (plain provider {self.kind} has no "
                            "tfplugin fallback for it, 05 § Operation mapping)", code="NoFallback")

