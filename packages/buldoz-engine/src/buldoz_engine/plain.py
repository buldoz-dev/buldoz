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
                   ``by_ids``: parallel ``ReadResource``; nothing else. A
                   read of a row's object sends its last provider state
                   and private (the engine's ``prior_of``, tf-aws step 6),
                   any other read a state built from the identity
identify           plan: identity attributes present in the desired state;
                   recover: ``ListResource`` filtered by the owner markers
plan_resource      ``PlanResourceChange`` on the ``observe`` instance, the
                   apply's request planned only (tf-aws step 5)
apply              ``PlanResourceChange`` + ``ApplyResourceChange``, always
                   ``Done`` (the provider waits internally), whole resource;
                   ``requires_replace`` on an update → ``RequiresReplace``,
                   nothing sent
import             ``ImportResourceState`` + ``ReadResource``
call_function      one ``CallFunction`` per call, on a process never
                   configured (20 § Plain mapping row): msgpack values typed
                   by the function entry's signature; ``FunctionError`` →
                   the call's refusal
events, poll,      none
secrets
=================  ==========================================================

Pids are built by the engine (05 § Operation mapping):
``<kind>/<identity_config values joined by />/<type>/<JCS of the identity>``.

Diagnostics carry no machine code: the first error diagnostic is classified
by the overlay's pattern table, then the engine's default table; unmatched →
``Fatal`` (05 § Errors in fallback).

Overlay format: docs/plan/step17-plain.md § Overlay (proposal), with the
per-type keys of docs/plan/tf-aws.md (``read_id``, ``list_config``,
``list_complete``).

Start (tf-aws.md § Design 2): the provider's raw ``GetProviderSchema`` /
``GetMetadata`` / ``GetResourceIdentitySchemas`` answers are cached under a
key naming the binary (the zip sha256 of an installed provider), with the
plain marker: a later start launches nothing and asks nothing (no
``Describe`` probe). Without a cached copy, the process that answered
``Describe`` becomes the first (backend, phase) instance. Per-type cty types
are built on first use.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import struct
import tempfile
import threading
import zlib
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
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

__all__ = ["PlainBackend", "PlainOverlayError", "ProviderSchemas", "check_provider_tags", "classify",
           "fetch_schemas", "find_overlay", "load_cached_schemas", "load_overlay", "marked_plain",
           "schema_cache_dir", "store_schemas", "DEFAULT_PATTERNS"]

OVERLAY_ENV = "BULDOZ_PLAIN_OVERLAYS"  # os.pathsep-separated directories holding <kind>.json
SCHEMA_CACHE_ENV = "BULDOZ_SCHEMA_CACHE"  # directory of the schema cache (default: <XDG cache>/buldoz/schemas)
STDERR_IN_ERRORS = 20  # last plugin stderr lines (already filtered by level) quoted when a provider dies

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
    if "list_config" in data and not isinstance(data["list_config"], Mapping):
        raise PlainOverlayError("plain-provider overlay: list_config must be an object")
    for name, spec in data["types"].items():
        if not isinstance(spec, Mapping) or not spec.get("tf_type"):
            raise PlainOverlayError(f"plain-provider overlay: type {name!r} needs a tf_type")
        if "list_config" in spec and not isinstance(spec["list_config"], Mapping):
            raise PlainOverlayError(f"plain-provider overlay: type {name!r}: list_config must be an object")
        if "read_id" in spec and not (isinstance(spec["read_id"], str) and spec["read_id"]):
            raise PlainOverlayError(f"plain-provider overlay: type {name!r}: read_id must name an attribute")
        if "read_id_format" in spec and "read_id" not in spec:
            raise PlainOverlayError(f"plain-provider overlay: type {name!r}: read_id_format without read_id")
    for rule in data.get("diagnostics", []):
        re.compile(rule["match"])
        if rule.get("class") not in _CLASSES and rule.get("class") != "$class":
            raise PlainOverlayError(f"plain-provider overlay: unknown class {rule.get('class')!r}")
    # literal values only here; references (config.<key>, credentials) are checked once resolved
    check_provider_tags({k: v for k, v in (data.get("provider_config") or {}).items() if not isinstance(v, str)},
                        data["ownership_codec"])
    return data


def _as_blocks(value: Any) -> list[Any]:
    """A provider-config block as Terraform encodes it: one object, or a list
    of them (``default_tags`` is a list block of at most one element)."""
    if value is None or isinstance(value, str):
        return []
    if isinstance(value, Mapping):
        return [value]
    return list(value) if isinstance(value, list | tuple) else []


def check_provider_tags(provider_config: Mapping[str, Any], codec: Mapping[str, Any]) -> None:
    """Refuse a provider configuration whose ``default_tags`` set, or whose
    ``ignore_tags`` hide, a Buldoz marker key (tf-aws.md § 4): the markers are
    merged per resource into its tag attribute, and a provider-wide tag or an
    ignored key would stamp every object (imported ones too) or make ours
    invisible to owner searches. Raises ``PlainOverlayError``."""
    fold = (lambda s: s) if codec.get("case_sensitive", True) else str.lower
    markers = {fold(str(k)) for k in (codec.get("keys") or {}).values() if k}
    problems = []
    for block in _as_blocks(provider_config.get("default_tags")):
        tags = block.get("tags") if isinstance(block, Mapping) and "tags" in block else block
        if isinstance(tags, Mapping):
            problems += [f"default_tags sets {k!r}" for k in tags if fold(str(k)) in markers]
    for block in _as_blocks(provider_config.get("ignore_tags")):
        if not isinstance(block, Mapping):
            continue
        problems += [f"ignore_tags.keys holds {k!r}" for k in block.get("keys") or () if fold(str(k)) in markers]
        problems += [f"ignore_tags.key_prefixes holds {p!r}" for p in block.get("key_prefixes") or ()
                     if any(m.startswith(fold(str(p))) for m in markers)]
    if problems:
        raise PlainOverlayError("plain-provider configuration must leave the Buldoz marker keys "
                                f"({', '.join(sorted(markers))}) alone: {'; '.join(problems)}")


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
        self.client = client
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
                raise _rpc_error(name, exc, self.client) from None

        return call

    def _raw(self, name6: str, name5: str | None, request: Any, timeout: float) -> bytes:
        """A unary call answered as the response's wire bytes (what the schema
        cache stores; parsing is the caller's)."""
        name = name5 if self.version == 5 and name5 else name6
        self.calls.append(name)
        method = self.client.channel.unary_unary(f"/tfplugin{self.version}.Provider/{name}",
                                                 request_serializer=type(request).SerializeToString,
                                                 response_deserializer=None)
        try:
            return method(request, timeout=timeout)
        except grpc.RpcError as exc:
            raise _rpc_error(name, exc, self.client) from None

    def metadata_raw(self, timeout: float) -> bytes:
        return self._raw("GetMetadata", None, self.pb.GetMetadata.Request(), timeout)

    def schema_raw(self, timeout: float) -> bytes:
        return self._raw("GetProviderSchema", "GetSchema", self.pb.GetProviderSchema.Request(), timeout)

    def identity_schemas_raw(self, timeout: float) -> bytes:
        return self._raw("GetResourceIdentitySchemas", None, self.pb.GetResourceIdentitySchemas.Request(), timeout)

    def functions_raw(self, timeout: float) -> bytes:
        return self._raw("GetFunctions", None, self.pb.GetFunctions.Request(), timeout)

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
            raise _rpc_error("ListResource", exc, self.client) from None

    def call_function(self, name: str, arguments: list[bytes], timeout: float):
        """tfplugin ``CallFunction`` (5.5 / 6.5: the same message in both)."""
        return self._rpc("CallFunction")(self.pb.CallFunction.Request(
            name=name, arguments=[self.pb.DynamicValue(msgpack=a) for a in arguments]), timeout=timeout)

    def read_data_source(self, type_name: str, config: bytes, timeout: float):
        return self._rpc("ReadDataSource")(self.pb.ReadDataSource.Request(
            type_name=type_name, config=self.pb.DynamicValue(msgpack=config)), timeout=timeout)


def _rpc_error(name: str, exc: grpc.RpcError, client: PluginClient | None = None) -> Exception:
    """A failed RPC (not a diagnostic): the plugin crashed or is unreachable.
    Unavailable / deadline → Transient (retried); anything else → Fatal. A
    plugin that exited is quoted: the last lines of its stderr tail
    (``goplugin`` keeps no log line below info: a Terraform provider logs at
    trace whatever ``TF_LOG`` says)."""
    from .backend import ProviderError

    code = exc.code() if hasattr(exc, "code") else None
    cls = "Transient" if code in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED) else "Fatal"
    details = exc.details() if hasattr(exc, "details") else str(exc)
    message = f"{name} failed: {details}"
    if client is not None and client.process.poll() is not None:
        tail = "".join(client.stderr_tail().splitlines(keepends=True)[-STDERR_IN_ERRORS:]).strip()
        message += f" (provider exited with code {client.process.returncode}" + (
            f"; its stderr ends with:\n{tail})" if tail else ")")
    return ProviderError(cls, message, code=f"rpc:{code.name if code else 'UNKNOWN'}",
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


def planned_json(value: Any) -> Any:
    """A decoded cty value as JSON, a planned unknown kept as ``{"$t":
    "unknown"}`` (``_jsonable`` turns it into null, which a comparison would
    take for a known null)."""
    if isinstance(value, cty.Unknown):
        return {"$t": "unknown"}
    value = cty.plain(value)
    if isinstance(value, cty.Unknown):
        return {"$t": "unknown"}
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: planned_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [planned_json(v) for v in value]
    return value


def sets_sorted(value: Any, t: Any) -> Any:
    """A ``planned_json`` value with the elements of its cty sets in one order
    (canonical JSON): a set decodes as a list in wire order, and a provider
    may plan a set in another order than its prior state — equal sets must
    compare equal (step 5's no-change suppression of order-only diffs).
    Dynamic values are left as they are (their type travels on the wire)."""
    if value is None or (isinstance(value, dict) and value.get("$t") == "unknown"):
        return value
    if isinstance(t, cty.SetType) and isinstance(value, list):
        items = [sets_sorted(v, t.element) for v in value]
        return sorted(items, key=lambda v: json.dumps(v, sort_keys=True, default=str))
    if isinstance(t, cty.ListType) and isinstance(value, list):
        return [sets_sorted(v, t.element) for v in value]
    if isinstance(t, cty.MapType) and isinstance(value, dict):
        return {k: sets_sorted(v, t.element) for k, v in value.items()}
    if isinstance(t, cty.ObjectType) and isinstance(value, dict):
        attrs = t.attrs
        return {k: sets_sorted(v, attrs[k]) if k in attrs else v for k, v in value.items()}
    if isinstance(t, cty.TupleType) and isinstance(value, list) and len(value) == len(t.elements):
        return [sets_sorted(v, et) for v, et in zip(value, t.elements, strict=True)]
    return value


def _has_unknown(value: Any) -> bool:
    if isinstance(value, cty.Unknown):
        return True
    if isinstance(value, dict):
        return any(_has_unknown(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_unknown(v) for v in value)
    return False


def _unscrubbed(value: Any) -> Any:
    """Stored observations hold HMAC/encrypted markers for sensitive values; a
    provider must never receive those: they become null (unknown to us). The
    engine resolves the ones it can first (SC-12: an encrypted prior value
    decrypted, an HMAC whose plaintext the run holds), so only what it
    cannot give is left here."""
    if isinstance(value, Mapping):
        if value.get("$t") in ("hmac", "enc"):
            return None
        return {k: _unscrubbed(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_unscrubbed(v) for v in value]
    return value


def _replace_paths(planned: Any) -> list[list[Any]]:
    """``requires_replace`` as engine paths (attribute names, element keys)."""
    out = []
    for path in planned.requires_replace:
        steps: list[Any] = []
        for step in path.steps:
            which = step.WhichOneof("selector")
            steps.append(getattr(step, which) if which else "")
        out.append(steps)
    return out


# --------------------------------------------------------------------------- schemas and their cache


@dataclass
class ProviderSchemas:
    """A plain provider's schema answers as wire bytes (``b""``: the provider
    does not implement that RPC), parsed on demand. 1,775 resource types of
    hashicorp/aws: 6.7 MB, parsed in ≈ 15 ms; their cty types are built per
    type on first use (``PlainBackend._facts``). ``functions``: the
    ``GetFunctions`` answer, asked only when recording a provider for the
    registry (``fetch_schemas(functions=True)``; 20 § Where entries come
    from); None = not asked, or not served (the engine's cache never holds
    it: function signatures reach the engine through the bundle)."""

    protocol: int
    schema: bytes
    metadata: bytes = b""
    identity: bytes = b""
    functions: bytes | None = None
    _parsed: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def _parse(self, which: str, message: str) -> Any:
        if which not in self._parsed:
            raw = getattr(self, which)
            pb = tf5 if self.protocol == 5 else tf6
            self._parsed[which] = getattr(pb, message).Response.FromString(raw) if raw else None
        return self._parsed[which]

    @property
    def provider_schema(self) -> Any:
        return self._parse("schema", "GetProviderSchema")

    @property
    def provider_metadata(self) -> Any:
        return self._parse("metadata", "GetMetadata")

    @property
    def identity_schemas(self) -> Any:
        return self._parse("identity", "GetResourceIdentitySchemas")

    @property
    def function_signatures(self) -> Any:
        """The parsed ``GetFunctions`` answer, or None (not asked, not served)."""
        if self.functions is None:
            return None
        if "functions" not in self._parsed:
            pb = tf5 if self.protocol == 5 else tf6
            self._parsed["functions"] = pb.GetFunctions.Response.FromString(self.functions)
        return self._parsed["functions"]

    @property
    def schema_optional(self) -> bool:
        """``get_provider_schema_optional``: the provider serves a process
        that was never asked for its schema. Without it (or without
        ``GetMetadata``, older providers), every process launched gets a
        ``GetProviderSchema`` before ``ConfigureProvider``, as Terraform does."""
        for msg in (self.provider_metadata, self.provider_schema):
            if msg is not None and msg.HasField("server_capabilities") \
                    and msg.server_capabilities.get_provider_schema_optional:
                return True
        return False


def fetch_schemas(client: PluginClient, timeout: float, *,
                  functions: bool = False) -> tuple[ProviderSchemas, list[str]]:
    """Ask a launched plain provider for its schema, metadata and resource
    identity schemas (the last two are optional RPCs), and with ``functions``
    its function signatures (``GetFunctions``, optional: Terraform 1.8+
    providers; what ``bdz-registry record`` records). Returns the schemas and
    the RPC names called; an error diagnostic → ``PlainOverlayError``."""
    from .backend import ProviderError

    tf = _TF(client)
    schemas = ProviderSchemas(client.protocol_version, tf.schema_raw(timeout))
    problems = _diags(schemas.provider_schema.diagnostics)
    if any(p["severity"] == "error" for p in problems):
        raise PlainOverlayError(f"GetProviderSchema failed: {problems}")
    try:
        schemas.metadata = tf.metadata_raw(timeout)
    except ProviderError:  # older providers: no GetMetadata
        pass
    try:
        schemas.identity = tf.identity_schemas_raw(timeout)
    except ProviderError:  # providers before resource identity
        pass
    if functions:
        try:
            schemas.functions = tf.functions_raw(timeout)
        except ProviderError:  # providers before provider functions (tfplugin 5.5 / 6.5)
            pass
    return schemas, tf.calls


def schema_cache_dir() -> Path:
    """``BULDOZ_SCHEMA_CACHE``, else ``<XDG_CACHE_HOME or ~/.cache>/buldoz/schemas``
    (beside the installed providers, not inside their verified directories)."""
    explicit = os.environ.get(SCHEMA_CACHE_ENV)
    if explicit:
        return Path(explicit)
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "buldoz" / "schemas"


_CACHE_MAGIC = b"BULDOZ-PLAIN-SCHEMAS 1\n"  # the plain marker: a file in this format says "plain provider"


def _cache_file(key: str) -> Path:
    """``sha256:<hex>`` (an installed provider's zip) → ``<hex>.plain``; any
    other key is hashed into a file name."""
    if re.fullmatch(r"sha256:[0-9a-f]{64}", key):
        name = key.split(":", 1)[1]
    else:
        name = "k-" + hashlib.sha256(key.encode("utf-8")).hexdigest()
    return schema_cache_dir() / f"{name}.plain"


def marked_plain(key: str) -> bool:
    """Does the schema cache hold the plain marker of the binary ``key``
    names (an earlier run found it a plain Terraform provider)?"""
    try:
        with _cache_file(key).open("rb") as f:
            return f.read(len(_CACHE_MAGIC)) == _CACHE_MAGIC
    except OSError:
        return False


def load_cached_schemas(key: str) -> ProviderSchemas | None:
    """The cached schemas of the binary ``key`` names, or None (absent, or
    unreadable: a damaged entry is removed and fetched again)."""
    path = _cache_file(key)
    try:
        data = path.read_bytes()
    except OSError:
        return None
    try:
        if not data.startswith(_CACHE_MAGIC):
            raise ValueError("not a schema cache file")
        pos = len(_CACHE_MAGIC)
        (size,) = struct.unpack_from(">I", data, pos)
        header = json.loads(data[pos + 4:pos + 4 + size])
        if header.get("key") != key or not header.get("plain"):
            raise ValueError("another key")
        payload = zlib.decompress(data[pos + 4 + size:])
        lengths = [int(header["lengths"][k]) for k in ("schema", "metadata", "identity")]
        if sum(lengths) != len(payload):
            raise ValueError("truncated")
        parts, at = [], 0
        for n in lengths:
            parts.append(payload[at:at + n])
            at += n
        schemas = ProviderSchemas(int(header["protocol"]), *parts)
        schemas.provider_schema  # noqa: B018 - parse now: a damaged entry must fail here
        return schemas
    except Exception:  # noqa: BLE001 - any damage: drop the entry, the caller asks the provider again
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        return None


def store_schemas(key: str, schemas: ProviderSchemas) -> Path | None:
    """Cache ``schemas`` under ``key`` (best effort: an unwritable cache only
    costs the next start a provider launch). Atomic: a reader sees the old
    entry, the new one or none."""
    path = _cache_file(key)
    header = json.dumps({"key": key, "plain": True, "protocol": schemas.protocol,
                         "lengths": {"schema": len(schemas.schema), "metadata": len(schemas.metadata),
                                     "identity": len(schemas.identity)}}, sort_keys=True).encode("utf-8")
    body = zlib.compress(schemas.schema + schemas.metadata + schemas.identity, 6)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(_CACHE_MAGIC + struct.pack(">I", len(header)) + header + body)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except OSError:
        return None
    return path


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


@dataclass
class _Facts:
    """What the fallback needs of one resource type's schema, built on first
    use (0.5 ms a type instead of 1 s for the 1,775 of hashicorp/aws)."""

    type: cty.ObjectType
    block: Any  # Schema.Block
    sensitive: set[str]
    computed_only: set[str]
    optional_computed: set[str]
    write_only: set[str] = field(default_factory=set)


# Schema.NestedBlock.NestingMode values (identical in tfplugin5 and 6)
_SINGLE, _LIST, _SET, _MAP, _GROUP = 1, 2, 3, 4, 5


def _fill_blocks(block: Any, value: Any) -> Any:
    """``value`` (an object of ``block``) with absent nested blocks as
    Terraform sends them: list and set blocks → empty collections, map blocks
    → an empty map, group blocks → an object of nulls (and so on inside);
    single blocks stay null. SDKv2 resources take null; framework resources
    may refuse it (tf-aws.md, "what did not" 8)."""
    if not isinstance(value, dict) or not len(block.block_types):
        return value
    for nested in block.block_types:
        name, mode, child = nested.type_name, nested.nesting, nested.block
        current = value.get(name)
        if current is None:
            if mode in (_LIST, _SET):
                value[name] = []
            elif mode == _MAP:
                value[name] = {}
            elif mode == _GROUP:
                value[name] = _fill_blocks(child, {a.name: None for a in child.attributes})
        elif mode in (_LIST, _SET) and isinstance(current, list):
            value[name] = [_fill_blocks(child, dict(v)) if isinstance(v, Mapping) else v for v in current]
        elif mode == _MAP and isinstance(current, Mapping):
            value[name] = {k: _fill_blocks(child, dict(v)) if isinstance(v, Mapping) else v
                           for k, v in current.items()}
        elif mode in (_SINGLE, _GROUP) and isinstance(current, Mapping):
            value[name] = _fill_blocks(child, dict(current))
    return value


def _format_id(template: str, identity: Mapping[str, Any]) -> str | None:
    """``read_id_format`` (``"{GroupId}/{MemberName}"``) over the identity; a
    missing attribute → None."""
    try:
        return re.sub(r"\{(\w+)\}", lambda m: str(identity[m.group(1)]), template)
    except KeyError:
        return None


class PlainBackend:
    """The semantic operations of ``BackendClient`` over plain tfplugin RPCs.

    ``schemas``: the provider's (``fetch_schemas`` or the cache)."""

    def __init__(self, owner: BackendClient, overlay: Mapping[str, Any], schemas: ProviderSchemas, *,
                 rpc_log: Sequence[str] = ()):
        self.owner = owner
        self.overlay = dict(overlay)
        self.kind = owner.kind
        self._launch_timeout = owner._timeout  # a process launch (and its handshake): as at start
        self._lock = threading.Lock()
        self._instances: dict[tuple[str, str], _Instance] = {}
        self._starting: dict[tuple[str, str], threading.Lock] = {}  # one launch per key at a time
        self._credentials: dict[tuple[str, str], Any] = {}
        self._types: dict[str, dict[str, Any]] = {k: dict(v) for k, v in self.overlay["types"].items()}
        self._by_tf = {v["tf_type"]: k for k, v in self._types.items()}
        self._patterns = list(self.overlay.get("diagnostics", []))
        self.rpc_log: list[str] = list(rpc_log)
        self.schemas = schemas
        self.protocol_version = schemas.protocol
        self._spare: _Instance | None = None  # see adopt
        # instances replaced by new credentials: calls already sent on them
        # finish there (a refresh before expiry, 10 § Expiry); closed with the backend
        self._retired: list[_Instance] = []
        schema = schemas.provider_schema
        self._schema = schema
        meta = schemas.provider_metadata
        self._listable = {m.type_name for m in meta.list_resources} if meta is not None else set()
        self._listable |= set(schema.list_resource_schemas.keys())
        ids = schemas.identity_schemas
        self._identity_schemas = dict(ids.identity_schemas) if ids is not None else {}
        self._schema_optional = schemas.schema_optional
        self._facts_cache: dict[str, _Facts] = {}
        self._cty_cache: dict[tuple[str, str], cty.ObjectType] = {}
        # Overlay types this provider's schema lacks (an older provider than
        # the overlay; a Buldoz provider with its extension off serving the
        # subset bundle of a plan file) are not served: refused when used
        # (``_spec``), not at start, so the types it has still work.
        self._unserved = {name: spec["tf_type"] for name, spec in self._types.items()
                          if spec["tf_type"] not in schema.resource_schemas}
        for name in self._unserved:
            del self._types[name]
        for name, spec in self._types.items():
            read_id = spec.get("read_id")
            if not read_id:
                continue
            if read_id not in {a.name for a in schema.resource_schemas[spec["tf_type"]].block.attributes}:
                raise PlainOverlayError(f"overlay of {self.kind}: {name}: read_id {read_id!r} is not an attribute "
                                        f"of {spec['tf_type']}")
            if not spec.get("read_id_format") and len(self._identity_attrs(name)) != 1:
                raise PlainOverlayError(f"overlay of {self.kind}: {name}: a read_id over several identity "
                                        "attributes needs a read_id_format")

    @property
    def _timeout(self) -> float:
        """The ordinary call timeout: the owner's, as set now (05 § apply: an
        apply's RPC lasts its deadline plus one of these)."""
        return self.owner._timeout

    def adopt(self, client: PluginClient, socket_dir: str) -> None:
        """Take the process that answered the schema (never configured) as
        the first (backend, phase) instance, instead of stopping it and
        launching another (tf-aws.md § Design 2: no describe process)."""
        with self._lock:
            old, self._spare = self._spare, _Instance(client, socket_dir)
        if old is not None:
            old.close()

    # ------------------------------------------------------------------ schema, lazily

    def _facts(self, tf_type: str) -> _Facts:
        facts = self._facts_cache.get(tf_type)
        if facts is None:
            block = self._schema.resource_schemas[tf_type].block
            facts = _Facts(cty.block_type(block), block,
                           {a.name for a in block.attributes if a.sensitive},
                           {a.name for a in block.attributes if a.computed and not a.optional},
                           {a.name for a in block.attributes if a.computed and a.optional},
                           {a.name for a in block.attributes if getattr(a, "write_only", False)})
            with self._lock:
                facts = self._facts_cache.setdefault(tf_type, facts)
        return facts

    def _cty(self, kind: str, name: str) -> cty.ObjectType | None:
        """The implied type of a data source (``data``), list resource
        (``list``), resource identity (``identity``: built once, not per
        read) or the provider configuration (``provider``); None when the
        provider has no such schema."""
        key = (kind, name)
        t = self._cty_cache.get(key)
        if t is None:
            if kind == "identity":
                schema = self._identity_schemas.get(name)
                if schema is None:
                    return None
                t = cty.object_type({a.name: cty.parse_type(a.type) for a in schema.identity_attributes})
                with self._lock:
                    return self._cty_cache.setdefault(key, t)
            if kind == "provider":
                block = self._schema.provider.block
            else:
                schemas = self._schema.data_source_schemas if kind == "data" else self._schema.list_resource_schemas
                if name not in schemas:
                    return None
                block = schemas[name].block
            t = cty.block_type(block)
            with self._lock:
                t = self._cty_cache.setdefault(key, t)
        return t

    # ------------------------------------------------------------------ describe

    def describe(self) -> dict[str, Any]:
        return {
            "kind": self.overlay.get("kind", self.kind),
            "contract": 0,
            "plain": True,
            "protocol_version": self.protocol_version,
            "identity_config": list(self.overlay["identity_config"]),
            "types": {name: "" for name in sorted(self._types)},
            "functions": {},  # 20 § Hash check: the engine built the entries itself (generated layer)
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
            instances += self._retired
            self._retired = []
            if self._spare is not None:
                instances.append(self._spare)
                self._spare = None
        for inst in instances:
            try:
                inst.close()
            except Exception:  # noqa: BLE001 - best effort on shutdown
                pass

    def _function_instance(self) -> _Instance:
        """The process serving function calls (20 § No credentials, no
        phase): never configured, as Terraform calls provider functions —
        the process that answered the schema when it is still unused, else
        one launched for them (asked its schema first when the provider
        does not announce ``get_provider_schema_optional``)."""
        key = ("", "functions")
        with self._lock:
            inst = self._instances.get(key)
            starting = self._starting.setdefault(key, threading.Lock())
        if inst is not None and inst.client.process.poll() is None:
            return inst
        with starting:
            with self._lock:
                inst = self._instances.get(key)
                if inst is not None and inst.client.process.poll() is None:
                    return inst
                spare, self._spare = self._spare, None
            if spare is not None and spare.client.process.poll() is None:
                inst = spare
            else:
                if spare is not None:
                    spare.close()
                socket_dir = tempfile.mkdtemp(prefix="trp-", dir="/tmp")
                os.chmod(socket_dir, 0o700)
                try:
                    client = launch(self.owner._command, env=provider_env(self.owner._env),
                                    auto_mtls=self.owner._auto_mtls, versions=(5, 6), socket_dir=socket_dir,
                                    timeout=self._launch_timeout)
                except BaseException:
                    shutil.rmtree(socket_dir, ignore_errors=True)
                    raise
                inst = _Instance(client, socket_dir)
                try:
                    if not self._schema_optional:
                        inst.tf.schema_raw(self._timeout)
                except BaseException:
                    inst.close()
                    raise
            with self._lock:
                self._instances[key] = inst
            return inst

    def call_functions(self, calls: Sequence[tuple[str, Mapping[str, Any], list[Any]]]) -> list[tuple[bool, Any]]:
        """20 § Plain mapping row: one ``CallFunction`` per call on the
        unconfigured function process, arguments and result as msgpack
        ``DynamicValue``s typed by the entry's signature (the generated layer
        built it from the recorded ``GetFunctions``); a ``FunctionError`` is
        the call's refusal (``Invalid``, deterministic)."""
        from buldoz_provider.functions import FunctionError, decode_result, encode_arguments

        inst = self._function_instance()
        out: list[tuple[bool, Any]] = []
        try:
            for ref, entry, args in calls:
                try:
                    arguments = encode_arguments(entry, args)
                except (FunctionError, cty.CtyError) as exc:
                    out.append((False, str(exc)))
                    continue
                resp = inst.tf.call_function(ref.split("::", 1)[1], arguments, self._timeout)
                if resp.HasField("error") and resp.error.text:
                    out.append((False, resp.error.text))
                    continue
                try:
                    out.append((True, decode_result(entry, resp.result.msgpack)))
                except (cty.CtyError, ValueError) as exc:
                    out.append((False, f"the provider's result does not decode as the return type: {exc}"))
        finally:
            self._log(inst)
        return out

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
        provider_config = self._provider_config(config, creds)  # refused before any launch
        with self._lock:  # the process that answered the schema, never configured yet: no launch
            spare, self._spare = self._spare, None
        if spare is not None and spare.client.process.poll() is None:
            inst = spare
        else:
            if spare is not None:
                spare.close()
            socket_dir = tempfile.mkdtemp(prefix="trp-", dir="/tmp")
            os.chmod(socket_dir, 0o700)
            env = provider_env(self.owner._env)  # 13 § Provider environment
            try:
                client = launch(self.owner._command, env=env, auto_mtls=self.owner._auto_mtls, versions=(5, 6),
                                socket_dir=socket_dir, timeout=self._launch_timeout)
            except BaseException:
                shutil.rmtree(socket_dir, ignore_errors=True)
                raise
            inst = _Instance(client, socket_dir)
        try:
            if inst.client.protocol_version != self.protocol_version:
                from .backend import BackendError

                if self.owner._schema_key:  # a stale entry (the key should name one binary): asked again next time
                    with contextlib.suppress(OSError):
                        _cache_file(self.owner._schema_key).unlink(missing_ok=True)
                raise BackendError(f"provider {self.kind} negotiated protocol {inst.client.protocol_version}, its "
                                   f"schemas were read with {self.protocol_version}: the cached entry is dropped, "
                                   "run again")
            if not self._schema_optional and inst is not spare:
                # no get_provider_schema_optional: the provider expects its schema asked first
                inst.tf.schema_raw(self._timeout)
            resp = inst.tf.configure(cty.encode_msgpack(provider_config, self._cty("provider", "")), self._timeout)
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
        ``"credentials"`` (all of them), ``"credentials.<key>"`` or a literal.
        ``default_tags`` / ``ignore_tags`` touching a marker key are refused
        (``check_provider_tags``)."""
        out: dict[str, Any] = {name: None for name in self._cty("provider", "").attrs}
        for name, source in (self.overlay.get("provider_config") or {}).items():
            out[name] = self._resolve(source, config, creds)
        check_provider_tags(out, self.overlay["ownership_codec"])
        return out

    @staticmethod
    def _resolve(source: Any, config: Mapping[str, Any], creds: Any = None,
                 owner_tags: Mapping[str, str] | None = None) -> Any:
        """An overlay value: ``config.<key>`` (backend config), ``credentials``
        / ``credentials.<key>`` (the phase's), ``$owner_tags`` (list configs:
        the marker filter), else the literal."""
        if not isinstance(source, str):
            return source
        if source.startswith("config."):
            return config.get(source[len("config."):])
        if source == "credentials":
            return dict(creds) if isinstance(creds, Mapping) else None
        if source.startswith("credentials."):
            return creds.get(source[len("credentials."):]) if isinstance(creds, Mapping) else None
        if source == "$owner_tags" and owner_tags is not None:
            return dict(owner_tags)
        return source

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
        restarted with the new credentials on its next use. The old process is
        retired, not stopped: calls in flight on it (other workers, when the
        credentials are refreshed before they expire) finish there; it is
        stopped with the backend."""
        key = (backend_id, phase)
        with self._lock:
            self._credentials[key] = dict(credentials)
            old = self._instances.pop(key, None)
            if old is not None:
                self._retired.append(old)

    def whoami(self, backend_id: str, config: Mapping[str, Any], phase: str) -> dict[str, Any]:
        from .backend import IdentityUnavailable

        ident = self.overlay.get("identity") or {}
        source = ident.get("data_source")
        t = self._cty("data", source) if source else None
        if t is None:
            raise IdentityUnavailable(
                f"plain provider {self.kind}: the overlay names no identity data source, so the identity of "
                f"backend {backend_id} (phase {phase}) cannot be checked (10 § Identity check)")
        inst = self._instance(backend_id, config, phase)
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
            if type_name in self._unserved:
                raise ProviderError("Invalid", f"type {type_name}: provider {self.kind} has no resource type "
                                    f"{self._unserved[type_name]} (its plain-provider overlay names it)",
                                    code="NoFallback")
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
        t = self._cty("identity", tf_type) if identity else None
        if t is None:
            return None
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
        """Every schema attribute (null when unset), absent list/set/map/group
        blocks as Terraform sends them (``_fill_blocks``)."""
        if values is None:
            return None
        facts = self._facts(tf_type)
        return _fill_blocks(facts.block, {name: values.get(name) for name in facts.type.attrs})

    def _with_read_id(self, type_name: str, values: dict[str, Any] | None,
                      identity: Mapping[str, Any] | None) -> dict[str, Any] | None:
        """Fill the overlay's ``read_id`` attribute from the identity when it
        is null: an SDKv2 resource reads (and imports) by ``id`` only, a state
        with ``id`` null reads as gone (tf-aws.md, "what did not" 1). Its value:
        ``read_id_format`` over the identity, else the single identity value."""
        spec = self._spec(type_name)
        attr = spec.get("read_id")
        if values is None or not attr or values.get(attr) is not None or not identity:
            return values
        values[attr] = self._read_id_value(type_name, identity)
        return values

    def _read_id_value(self, type_name: str, identity: Mapping[str, Any]) -> str | None:
        spec = self._spec(type_name)
        if spec.get("read_id_format"):
            return _format_id(spec["read_id_format"], identity)
        value = identity.get(self._identity_attrs(type_name)[0])
        return None if value is None else str(value)

    def _provider_set(self, type_name: str) -> set[str]:
        """Attributes never sent in a configuration: computed-only ones and
        the ``read_id`` attribute (the provider's id; SDKv2 marks it
        optional+computed, Terraform configurations never set it)."""
        spec = self._spec(type_name)
        out = set(self._facts(spec["tf_type"]).computed_only)
        if spec.get("read_id"):
            out.add(spec["read_id"])
        return out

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
        if not attr or not markers or _has_unknown(values.get(attr)):  # tags known at apply only: as they are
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
        provider_set = self._provider_set(type_name)
        for name in self._facts(tf_type).type.attrs:
            if name == tag_attr or name in provider_set:
                continue
            if values.get(name) is None and applied.get(name) is None and observed.get(name) is not None:
                values[name] = observed[name]
        if not tag_attr or _has_unknown(values.get(tag_attr)):  # a plan-time request: tags known at apply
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
        sensitive = sorted(k for k in self._facts(spec["tf_type"]).sensitive if k in props)
        return {"pid": self.pid(type_name, config, identity), "identifier": identity, "type": type_name,
                "properties": props, "sensitive_paths": [[k] for k in sensitive],
                "tags": self._tags_of(type_name, state), "via": via,
                "observed_at": _dt.datetime.now(_dt.UTC)}

    def _decode_identity(self, tf_type: str, data: Any) -> dict[str, Any] | None:
        t = self._cty("identity", tf_type) if (data.msgpack or data.json) else None
        if t is None:
            return None
        value = cty.decode_msgpack(data.msgpack, t) if data.msgpack else cty.decode_json(data.json, t)
        return _jsonable(value)

    # ------------------------------------------------------------------ observe

    def _current(self, type_name: str, identifier: Mapping[str, Any],
                 prior: Mapping[str, Any] | None) -> tuple[bytes, bytes]:
        """``(current_state, private)`` of a ``ReadResource``: the object's
        last provider state and private blob when the engine has them (a
        refresh of a row, 05 § observe: SDKv2 resources keep from it what no
        API returns — config-only attributes, ``timeouts``, an equivalent
        policy's spelling), else a state built from the identity alone
        (rebuild, import, owner search). A prior the current schema cannot
        encode (a provider upgrade changed an attribute's type) is dropped."""
        tf_type = self._spec(type_name)["tf_type"]
        t = self._facts(tf_type).type
        if prior and prior.get("observed"):
            # refresh_prior (provider_plan.py) has resolved every stored marker
            values = {**prior["observed"], **identifier}
            try:
                state = cty.encode_msgpack(self._with_read_id(type_name, self._full(tf_type, values), identifier), t)
                return state, bytes(prior.get("private") or b"")
            except (TypeError, ValueError, KeyError, OverflowError):
                pass
        current = self._with_read_id(type_name, self._full(tf_type, identifier), identifier)
        return cty.encode_msgpack(current, t), b""

    def _read(self, inst: _Instance, type_name: str, config: Mapping[str, Any],
              identifier: Mapping[str, Any], prior: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        spec = self._spec(type_name)
        tf_type = spec["tf_type"]
        t = self._facts(tf_type).type
        identifier = self._ident(type_name, identifier)
        current, private = self._current(type_name, identifier, prior)
        resp = inst.tf.read(tf_type, current, private, self._timeout, self._identity_bytes(tf_type, identifier))
        self._raise(resp.diagnostics, inst)
        state = cty.decode_msgpack(resp.new_state.msgpack, t) if resp.new_state.msgpack else None
        if not state:
            return None
        identity = self._decode_identity(tf_type, resp.new_identity.identity_data) if resp.HasField(
            "new_identity") else None
        return self._observation(type_name, config, state, identity or identifier, "read")

    def _list(self, inst: _Instance, type_name: str, config: Mapping[str, Any],
              tags: Mapping[str, str], prior_of: Any = None) -> list[dict[str, Any]]:
        """``ListResource``, results filtered by ``tags`` (no list config has a
        tag filter on hashicorp/aws: every object of the type comes back). A
        type whose list objects are incomplete (``list_complete: false``: IAM
        roles are listed without their tags) has each listed object read —
        from its row's last provider state when ``prior_of`` (identity → the
        prior, or None) has one (a refresh, as ``by_ids``)."""
        from .backend import ProviderError

        spec = self._spec(type_name)
        tf_type = spec["tf_type"]
        lt = self._cty("list", tf_type)
        list_config = self._list_config(type_name, config, tags)
        complete = spec.get("list_complete", True) is not False
        t = self._facts(tf_type).type
        listed: list[dict[str, Any]] = []
        to_read: list[dict[str, Any]] = []
        stream = inst.tf.list_(tf_type, cty.encode_msgpack(list_config, lt) if lt is not None else b"",
                               self._timeout)
        for event in stream:
            if len(event.diagnostic):
                self._raise(event.diagnostic, inst)
            identity = self._decode_identity(tf_type, event.identity.identity_data) if event.HasField(
                "identity") else None
            state = cty.decode_msgpack(event.resource_object.msgpack, t) if event.resource_object.msgpack else None
            if state and complete:
                obs = self._observation(type_name, config, state, identity, "bulk")
                if obs is not None:
                    listed.append(obs)
                continue
            # read it: the overlay's identity from the object when it has one, else the provider's
            ident = (self._identity_of(type_name, _jsonable(dict(state))) if state else None) or identity
            if ident is not None:
                to_read.append(ident)
        if to_read:
            def one(ident: dict[str, Any]) -> dict[str, Any] | None:
                try:
                    return self._read(inst, type_name, config, ident,
                                      prior_of(ident) if prior_of is not None else None)
                except ProviderError as exc:
                    if exc.error_class == "NotFound":  # deleted since it was listed
                        return None
                    raise

            workers = max(1, min(int(self.overlay.get("max_inflight") or 8), len(to_read)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for obs in pool.map(one, to_read):
                    if obs is not None:
                        obs["via"] = "bulk"
                        listed.append(obs)
        self._log(inst)
        return [o for o in listed if all(o["tags"].get(k) == v for k, v in tags.items())]

    def _list_config(self, type_name: str, config: Mapping[str, Any],
                     tags: Mapping[str, str]) -> dict[str, Any] | None:
        """The type's ``list_config`` if it has one (``{}`` included: no
        filter), else the overlay's, else ``{tags: $owner_tags}``; keys this
        type's list schema lacks are dropped (list schemas differ per type:
        ``region`` is unknown to ``aws_iam_role``'s)."""
        spec = self._spec(type_name)
        lt = self._cty("list", spec["tf_type"])
        if lt is None:
            return None
        if "list_config" in spec:
            template = spec["list_config"]
        elif "list_config" in self.overlay:
            template = self.overlay["list_config"]
        else:
            template = {"tags": "$owner_tags"}
        out: dict[str, Any] = {name: None for name in lt.attrs}
        for name, source in template.items():
            if name in lt.attrs:
                out[name] = self._resolve(source, config, owner_tags=tags)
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
                    prior_of = req.get("prior_of")
                    if "by_natural_key" in req:  # a key holding the identity attributes reads directly
                        attrs = self._identity_attrs(type_name)
                        for key in req["by_natural_key"]:
                            if not isinstance(key, Mapping) or any(key.get(a) is None for a in attrs):
                                raise ProviderError("Invalid", f"natural key {key!r} of {type_name} does not hold "
                                                    f"its identity {attrs} (plain provider {self.kind})",
                                                    code="NoFallback")
                            ids.append({a: key[a] for a in attrs})

                    def one(identifier: Any, inst: _Instance = inst, type_name: str = type_name,
                            prior_of: Any = prior_of) -> Any:
                        prior = prior_of(identifier) if prior_of is not None else None
                        try:
                            return identifier, self._read(inst, type_name, config, identifier, prior), None
                        except ProviderError as err:
                            return identifier, None, err

                    with ThreadPoolExecutor(max_workers=max(1, min(8, len(ids) or 1))) as pool:
                        for identifier, obs, exc in pool.map(one, ids):
                            if exc is not None and exc.error_class != "NotFound":
                                # the item that failed: only it is read again (05 § observe ◆)
                                slot["partial"].append({**exc.to_dict(), "identifier": identifier})
                            elif obs is None:
                                slot["absent"].append(identifier)
                            else:
                                slot["observations"].append(obs)
                elif "by_owner" in req and self.supports(type_name, "by_owner"):
                    codec = self.overlay["ownership_codec"]["keys"]
                    tags = {codec["managed_by"]: req["by_owner"]["store"], codec["stack"]: req["by_owner"]["stack"]}
                    slot["observations"] = self._list(inst, type_name, config, tags, req.get("prior_of"))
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

    def _change(self, inst: _Instance, type_name: str, config: Mapping[str, Any], *, op: str,
                desired: Mapping[str, Any] | None, ident: Mapping[str, Any] | None,
                prior: Mapping[str, Any], ownership_tags: Mapping[str, str] | None) -> tuple[Any, Any, Any]:
        """``(prior_state, proposed_new_state, config)`` of a create, update or
        delete, as Terraform builds them — one function for the plan-time
        ``plan_resource`` and the apply, so the provider plans the same request
        twice. Desired values may hold ``cty.UNKNOWN`` (a plan-time request:
        values known at apply only)."""
        from .backend import ProviderError

        spec = self._spec(type_name)
        tf_type = spec["tf_type"]
        facts = self._facts(tf_type)
        prior_state = None
        observed: dict[str, Any] = {}
        if op != "create":
            observed = _unscrubbed(dict(prior.get("observed") or {}))
            if op == "update" and not observed and ident is not None:
                # no prior state given (the retag of a create whose tag call
                # failed): a whole-resource write starts from the object as it is
                obs = self._read(inst, type_name, config, ident)
                if obs is None:
                    raise ProviderError("NotFound", f"{type_name} {ident} does not exist")
                observed = dict(obs["properties"])
            prior_state = self._with_read_id(type_name, self._full(tf_type, {**observed, **(ident or {})}), ident)
        if op == "delete":
            return prior_state, None, None
        values = _unscrubbed(dict(desired or {}))
        if op == "update":
            # presence only (05 § apply ◆ nested members): an applied HMAC is applied
            self._keep_foreign(type_name, values, dict(prior.get("applied") or {}), observed)
        self._with_markers(type_name, values, ownership_tags)
        provider_set = self._provider_set(type_name)
        for name in provider_set:
            values.pop(name, None)
        config_v = self._full(tf_type, values)
        proposed = dict(config_v)
        if prior_state is not None:  # ProposedNew: computed values carry over
            for name in provider_set | facts.optional_computed:
                if proposed.get(name) is None:
                    proposed[name] = prior_state.get(name)
        return prior_state, proposed, config_v

    def plan_resource(self, backend_id: str, config: Mapping[str, Any], *, type_name: str,
                      desired: Mapping[str, Any], identifier: Any = None, prior: Mapping[str, Any] | None = None,
                      ownership_tags: Mapping[str, str] | None = None) -> dict[str, Any]:
        """05 § ``plan_resource`` (tf-aws step 5): ``PlanResourceChange`` at
        plan time, on the ``observe`` instance (a plan holds observe
        credentials only), for a create (``identifier`` None) or an update of
        the object ``identifier`` names. The request is the apply's
        (``_change``). Returns ``{planned, prior, requires_replace,
        sensitive, write_only}``: ``planned``/``prior`` as JSON with planned
        unknowns ``{"$t": "unknown"}`` — **plaintext** for sensitive
        attributes (the caller keeps them out of the plan) —,
        ``requires_replace`` as paths. An error diagnostic → ``ProviderError``."""
        spec = self._spec(type_name)
        tf_type = spec["tf_type"]
        facts = self._facts(tf_type)
        t = facts.type
        inst = self._instance(backend_id, config, "observe")
        prior = dict(prior or {})
        ident = self._ident(type_name, identifier) if identifier is not None else None
        op = "create" if ident is None else "update"
        prior_state, proposed, config_v = self._change(inst, type_name, config, op=op, desired=desired, ident=ident,
                                                       prior=prior, ownership_tags=ownership_tags)
        resp = inst.tf.plan(tf_type, cty.encode_msgpack(prior_state, t), cty.encode_msgpack(proposed, t),
                            cty.encode_msgpack(config_v, t), prior.get("private") or b"", self._timeout,
                            self._identity_bytes(tf_type, ident))
        self._raise(resp.diagnostics, inst)
        planned = cty.decode_msgpack(resp.planned_state.msgpack, t) if resp.planned_state.msgpack else None
        return {"planned": sets_sorted(planned_json(planned), t) or {},
                "prior": sets_sorted(planned_json(prior_state), t),
                "requires_replace": _replace_paths(resp), "sensitive": sorted(facts.sensitive),
                "write_only": sorted(facts.write_only)}

    def apply(self, backend_id: str, config: Mapping[str, Any], *, op: str, type_name: str,
              desired: Mapping[str, Any] | None = None, identifier: Any = None,
              prior: Mapping[str, Any] | None = None, ownership_tags: Mapping[str, str] | None = None,
              deadline: Any = None, **_: Any) -> Any:
        """Whole resource, always ``Done`` (05: the provider waits internally,
        so the call may last until the action's ``deadline``; composite steps
        and client tokens do not exist here). ``Done.planned``: the
        provider's planned state (the post-apply check compares with it)."""
        from .backend import Done, ProviderError, mutation_timeout

        spec = self._spec(type_name)
        tf_type = spec["tf_type"]
        t = self._facts(tf_type).type
        inst = self._instance(backend_id, config, "apply")
        prior = dict(prior or {})
        ident = self._ident(type_name, identifier) if identifier is not None else None

        def enc(value: Any) -> bytes:
            return cty.encode_msgpack(value, t)

        try:
            prior_state, proposed, config_v = self._change(inst, type_name, config, op=op, desired=desired,
                                                           ident=ident, prior=prior, ownership_tags=ownership_tags)
            planned = inst.tf.plan(tf_type, enc(prior_state), enc(proposed), enc(config_v),
                                   prior.get("private") or b"", self._timeout, self._identity_bytes(tf_type, ident))
            self._raise(planned.diagnostics, inst)
            if op == "update" and len(planned.requires_replace):
                # nothing sent: the plan showed an in-place change (planned without
                # the provider, or the object changed since): 08 § Envelope rule
                raise ProviderError("Invalid", f"{type_name}: the provider requires replacing the resource for "
                                    f"{_replace_paths(planned)}, which the plan does not show",
                                    code="RequiresReplace")
            resp = inst.tf.apply(tf_type, enc(prior_state), planned, enc(config_v),
                                 mutation_timeout(self._timeout, deadline))
            try:
                self._raise(resp.diagnostics, inst)
            except ProviderError as exc:
                if op == "create":
                    # Terraform: a failed create answering a new state made the object
                    # (kept in state, tainted), e.g. its tag call failed after the
                    # create; the error names it, as 05 § apply has it (F5)
                    exc.identifier = self._made(type_name, tf_type, t, resp)
                raise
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
        planned_state = cty.decode_msgpack(planned.planned_state.msgpack, t) if planned.planned_state.msgpack \
            else None
        return Done(obs["pid"], obs["identifier"], obs["properties"], obs["sensitive_paths"], resp.private, "",
                    planned=planned_json(planned_state) if isinstance(planned_state, dict) else None)

    def _made(self, type_name: str, tf_type: str, t: cty.ObjectType, resp: Any) -> dict[str, Any] | None:
        """The identity of the object a failed ``ApplyResourceChange`` create
        answered (its non-null new state), else None (nothing was made)."""
        state = cty.decode_msgpack(resp.new_state.msgpack, t) if resp.new_state.msgpack else None
        if not state:
            return None
        identity = self._decode_identity(tf_type, resp.new_identity.identity_data) if resp.HasField(
            "new_identity") else None
        if self._spec(type_name).get("identity") or not identity:  # as _observation picks it
            identity = self._identity_of(type_name, _jsonable(dict(state))) or identity
        return identity or None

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
        if spec.get("read_id"):  # an SDKv2 resource imports by its id, as `terraform import` passes it
            id_text = self._read_id_value(type_name, ident) or ""
        elif len(ident) == 1:
            id_text = str(next(iter(ident.values())))
        else:
            id_text = json.dumps(ident, sort_keys=True)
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

