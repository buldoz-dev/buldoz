"""The fake provider's plain tfplugin6 surface (step 4b): what any Terraform
tool sees, independent of the daemon's ``extension`` flag.

Values travel in either encoding of ``DynamicValue`` (step 4c), and each
response uses the encoding of the request's values:

- **msgpack** (what Terraform and OpenTofu send): real cty values against
  each schema's implied type (``buldoz_plugin.cty``), real cty unknowns,
  dynamic attributes typed as Terraform types literals (lists → tuples).
  A request without values (``UpgradeResourceState`` carries only the stored
  JSON) answers in msgpack once any msgpack request has been seen.
- **JSON** (the contract kit's dialect, kept from step 4b): plain JSON, dynamic
  attributes without cty's ``{"value", "type"}`` wrapper. JSON has no cty
  "unknown": where Terraform would plan one, this provider plans ``null`` and
  lists the attribute in ``planned_private``: ``{"unknown_paths": [["Id"]]}``.

A resource's state always carries **every** schema attribute (``null`` when
unset), as Terraform expects. ``ApplyResourceChange`` fills planned unknowns in.

Unlike the Extension service, ApplyResourceChange **blocks until done**: it
polls the daemon's LROs itself, creates then tags in one call for types
without tag-on-create, and runs every composite step in one call (05 §
Operation mapping, fallback column). Failures become error ``Diagnostic``s
whose ``summary`` is ``"<class>: <code>"`` (e.g. ``"Throttled:
RequestLimitExceeded"``), the text the engine's per-provider pattern table
classifies (05 § Errors in fallback).
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from decimal import Decimal
from typing import Any

from buldoz_plugin import cty
from buldoz_plugin.gen.tfplugin6 import tfplugin6_pb2 as tf
from buldoz_plugin.gen.tfplugin6 import tfplugin6_pb2_grpc as tf_grpc

from .client import CloudError, FakeCloudClient
from .registry import FakeRegistry, TypeSpec
from .tags import tag_map, tags_list

IDENTITY_DATA_SOURCE = "fake_caller_identity"
_CTY = {"string": b'"string"', "integer": b'"number"', "number": b'"number"', "boolean": b'"bool"'}
_POLL_INTERVAL = 0.02
_MAX_POLLS = 3000


# --------------------------------------------------------------------------- lazy maps


class _ByTfName(Mapping[str, TypeSpec]):
    """Terraform type name → ``TypeSpec`` (``registry.types`` stays lazy)."""

    def __init__(self, registry: FakeRegistry, tf_name: Callable[[str], str]):
        self._registry = registry
        self._names = {tf_name(n): n for n in registry.types}

    def __getitem__(self, name: str) -> TypeSpec:
        return self._registry.get(self._names[name])

    def __iter__(self) -> Iterator[str]:
        return iter(self._names)

    def __len__(self) -> int:
        return len(self._names)

    def __contains__(self, name: object) -> bool:
        return name in self._names


class _Lazy(dict):
    """``{tf name: value}`` computed on first use for the names of ``keys``."""

    def __init__(self, compute: Callable[[str], Any], keys: Mapping[str, Any]):
        super().__init__()
        self._compute, self._keys = compute, keys
        self._lock = threading.Lock()

    def __missing__(self, name: str) -> Any:
        if name not in self._keys:
            raise KeyError(name)
        with self._lock:
            if name not in self:
                self[name] = self._compute(name)
            return dict.__getitem__(self, name)

    def get(self, name: str, default: Any = None) -> Any:  # type: ignore[override]
        try:
            return self[name]
        except KeyError:
            return default


# --------------------------------------------------------------------------- naming and schema


def tf_type_name(type_name: str) -> str:
    """fake:TaggedLate → fake_tagged_late (Terraform resource type naming)."""
    _, name = type_name.split(":", 1)
    snake = "".join("_" + c.lower() if c.isupper() else c for c in name).lstrip("_")
    return f"fake_{snake}"


def _computed(spec: TypeSpec, name: str) -> bool:
    """Set by the provider: read-only, provider-computed, or defaulted when the
    configuration leaves it out (Optional+Computed in Terraform terms)."""
    return name in spec.read_only or name in spec.provider_computed or name in spec.defaults


def tf_schema(spec: TypeSpec) -> tf.Schema:
    """One attribute per registry property. Scalars map to cty primitives,
    arrays/objects (and unions such as ``"type": ["string", "object"]``, found
    in CloudFormation schemas) to DynamicPseudoType; read-only → computed only; defaulted
    → optional+computed; sensitive → sensitive; write-only → write_only."""
    required = set(spec.entry.get("schema", {}).get("required", []))
    attributes = []
    for name, prop in sorted(spec.entry.get("schema", {}).get("properties", {}).items()):
        read_only = name in spec.read_only
        attributes.append(tf.Schema.Attribute(
            name=name,
            type=_CTY.get(kind, b'"dynamic"') if isinstance(kind := prop.get("type"), str) else b'"dynamic"',
            required=name in required and not read_only,
            optional=name not in required and not read_only,
            computed=_computed(spec, name),
            sensitive=bool(spec.meta(name).get("sensitive")),
            write_only=name in spec.write_only,
        ))
    return tf.Schema(version=1, block=tf.Schema.Block(attributes=attributes))


def _list_schema() -> tf.Schema:
    """List config: an optional tag filter (owner markers or any tags)."""
    return tf.Schema(version=1, block=tf.Schema.Block(attributes=[
        tf.Schema.Attribute(name="tags", type=b'["map","string"]', optional=True),
    ]))


def _identity_schema(spec: TypeSpec) -> tf.ResourceIdentitySchema:
    return tf.ResourceIdentitySchema(version=1, identity_attributes=[
        tf.ResourceIdentitySchema.IdentityAttribute(name=k, type=b'"string"', required_for_import=True)
        for k in spec.primary
    ])


def _data_source_schema() -> tf.Schema:
    return tf.Schema(version=1, block=tf.Schema.Block(attributes=[
        tf.Schema.Attribute(name=n, type=b'"string"', computed=True) for n in ("account", "partition", "principal")
    ]))


def _provider_schema() -> tf.Schema:
    """``credentials`` (optional, sensitive, dynamic): what the engine hands a
    plain-provider instance for one phase (05 fallback of ``update_credentials``,
    step 17); null = ambient (the account the configuration names)."""
    return tf.Schema(version=1, block=tf.Schema.Block(attributes=[
        *(tf.Schema.Attribute(name=n, type=b'"string"', optional=n == "partition", required=n != "partition")
          for n in ("partition", "account", "region")),
        tf.Schema.Attribute(name="credentials", type=b'"dynamic"', optional=True, sensitive=True),
    ]))


# --------------------------------------------------------------------------- values


MSGPACK, JSON = "msgpack", "json"


def dv(value: Any) -> tf.DynamicValue:
    """A JSON DynamicValue in the contract kit's dialect."""
    return tf.DynamicValue(json=json.dumps(value, ensure_ascii=False).encode("utf-8"))


def from_dv(value: tf.DynamicValue, t: cty.Type | None = None) -> Any:
    """Decode either encoding: msgpack against ``t`` (cty), JSON as plain JSON."""
    if value.msgpack:
        if t is None:
            raise ValueError("a msgpack DynamicValue needs its schema type")
        return cty.decode_msgpack(value.msgpack, t)
    return json.loads(value.json) if value.json else None


def _jsonable(value: Any) -> Any:
    """What the daemon (JSON) can take: unknowns → null, Decimals → int/float."""
    if isinstance(value, cty.Unknown):
        return None
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return value


def _diag(summary: str, detail: str = "", attribute: str | None = None) -> tf.Diagnostic:
    out = tf.Diagnostic(severity=tf.Diagnostic.ERROR, summary=summary, detail=detail)
    if attribute:
        out.attribute.CopyFrom(tf.AttributePath(steps=[tf.AttributePath.Step(attribute_name=attribute)]))
    return out


def _cloud_diag(exc: CloudError) -> tf.Diagnostic:
    return _diag(f"{exc.error_class or 'Fatal'}: {exc.code or 'Error'}", exc.message or "")


class _Unknown:
    """Collects the attributes planned as unknown: a real cty unknown in msgpack;
    null + planned_private in JSON."""

    def __init__(self, wire: str) -> None:
        self.wire = wire
        self.paths: list[list[str]] = []

    def mark(self, state: dict[str, Any], name: str) -> None:
        if self.wire == MSGPACK:
            state[name] = cty.UNKNOWN
            return
        state[name] = None
        self.paths.append([name])

    def private(self) -> bytes:
        return json.dumps({"unknown_paths": sorted(self.paths)}).encode() if self.paths else b""


def _known(value: Any) -> Any:
    """Unknowns → null (an object keeps every attribute)."""
    if isinstance(value, dict):
        return {k: None if cty.is_unknown(v) else v for k, v in value.items()}
    return value


# --------------------------------------------------------------------------- servicer


class Provider(tf_grpc.ProviderServicer):
    # Hooks for providers reusing this registry-driven surface (buldoz_aws):
    # Terraform type naming, the curated identity data source, default partition.
    identity_data_source = IDENTITY_DATA_SOURCE
    default_partition = "fake"

    @staticmethod
    def tf_name(type_name: str) -> str:
        return tf_type_name(type_name)

    def __init__(self, registry: FakeRegistry, socket_path: str | None = None):
        self._registry = registry
        self._socket = socket_path
        self._local = threading.local()
        self._instance: dict[str, Any] | None = None  # set by ConfigureProvider
        self._credentials: dict[str, Any] | None = None  # ConfigureProvider's ``credentials`` (step 17)
        # Terraform name → spec, loaded on first use: a provider of thousands of
        # types starts in the time it takes to read the bundle index.
        self._by_tf: Mapping[str, TypeSpec] = _ByTfName(registry, self.tf_name)
        self._listable_names: list[str] | None = None
        self._seen_msgpack = False  # sticky: answers value-less requests in msgpack
        # Implied (wire) types of each schema, for msgpack (computed on first use).
        self._resource_types = _Lazy(lambda n: cty.block_type(tf_schema(self._by_tf[n]).block), self._by_tf)
        self._identity_types = _Lazy(lambda n: cty.object_type({k: cty.STRING for k in self._by_tf[n].primary}),
                                     self._by_tf)
        self._provider_type = cty.block_type(_provider_schema().block)
        self._data_type = cty.block_type(_data_source_schema().block)
        self._list_type = cty.block_type(_list_schema().block)

    @property
    def _listable(self) -> list[str]:
        """Types with a ListResource (reads every entry, first use only).
        BULDOZ_FAKE_PLAIN_UNLISTED=<type>,…: those types get none, like provider
        resources without list support (WP-05, step 17)."""
        if self._listable_names is None:
            unlisted = {t for t in os.environ.get("BULDOZ_FAKE_PLAIN_UNLISTED", "").split(",") if t}
            self._listable_names = sorted(n for n, s in self._by_tf.items()
                                          if s.bulk and "by_owner" in s.selectors and s.name not in unlisted)
        return self._listable_names

    # -- plumbing ----------------------------------------------------------------

    def _cloud(self) -> FakeCloudClient:
        client = getattr(self._local, "client", None)
        if client is None:
            client = self._local.client = FakeCloudClient(self._socket, timeout=None)
        return client

    def _call(self, op: str, /, **params: Any) -> Any:
        """A daemon call, attributed to this instance's credentials (ambient when
        none). A plain provider never learns the engine's phase: ``phase`` is
        null and ``surface`` says the call came through tfplugin."""
        out = {k: _jsonable(v) for k, v in params.items() if v is not None}
        out["auth"] = {"phase": None, "credentials": self._credentials, "surface": "tfplugin"}
        return self._cloud().cloud(op, **out)

    # -- value encoding (step 4c) ------------------------------------------------

    def _wire(self, *values: tf.DynamicValue) -> str:
        """The encoding to answer in: the request's, else msgpack once seen."""
        for value in values:
            if value.msgpack:
                self._seen_msgpack = True
                return MSGPACK
        for value in values:
            if value.json:
                return JSON
        return MSGPACK if self._seen_msgpack else JSON

    @staticmethod
    def _out(value: Any, t: cty.Type, wire: str) -> tf.DynamicValue:
        if wire == MSGPACK:
            return tf.DynamicValue(msgpack=cty.encode_msgpack(value, t))
        return dv(_jsonable(value))

    def _spec(self, tf_name: str) -> TypeSpec | None:
        return self._by_tf.get(tf_name)

    def _settle(self, result: dict[str, Any]) -> dict[str, Any]:
        """Block on an LRO (plain providers never return Pending)."""
        for _ in range(_MAX_POLLS):
            if "done" in result:
                return result["done"]
            time.sleep(_POLL_INTERVAL)
            result = self._call("poll", token=result["pending"]["token"])
        raise CloudError({"class": "Fatal", "code": "LroTimeout", "message": "operation did not finish"})

    def _state(self, spec: TypeSpec, view: dict[str, Any], carry: dict[str, Any] | None = None) -> dict[str, Any]:
        """Full state object: every schema attribute; write-only attributes are
        never stored; generated secrets come from the create response (``carry``)."""
        props = view.get("properties", {})
        state = {name: props.get(name) for name in spec.entry.get("schema", {}).get("properties", {})}
        for name in spec.generated_secrets:
            state[name] = (carry or {}).get(name)
        for name in spec.write_only:
            state[name] = None
        return state

    def _identity(self, spec: TypeSpec, state: dict[str, Any] | None, wire: str) -> tf.ResourceIdentityData | None:
        if not state or any(state.get(k) is None or cty.is_unknown(state.get(k)) for k in spec.primary):
            return None
        return tf.ResourceIdentityData(identity_data=self._out(
            {k: state[k] for k in spec.primary}, self._identity_types[self.tf_name(spec.name)], wire))

    # -- metadata / schema ---------------------------------------------------------

    def GetMetadata(self, request, context):  # noqa: N802
        listable = self._listable
        return tf.GetMetadata.Response(
            server_capabilities=tf.ServerCapabilities(get_provider_schema_optional=True),
            resources=[tf.GetMetadata.ResourceMetadata(type_name=n) for n in sorted(self._by_tf)],
            data_sources=[tf.GetMetadata.DataSourceMetadata(type_name=self.identity_data_source)],
            list_resources=[tf.GetMetadata.ListResourceMetadata(type_name=n) for n in listable],
        )

    def GetProviderSchema(self, request, context):  # noqa: N802
        provider = _provider_schema()
        listable = self._listable
        return tf.GetProviderSchema.Response(
            provider=provider,
            resource_schemas={n: tf_schema(s) for n, s in sorted(self._by_tf.items())},
            data_source_schemas={self.identity_data_source: _data_source_schema()},
            list_resource_schemas={n: _list_schema() for n in sorted(listable)},
            server_capabilities=tf.ServerCapabilities(get_provider_schema_optional=True),
        )

    def GetResourceIdentitySchemas(self, request, context):  # noqa: N802
        return tf.GetResourceIdentitySchemas.Response(
            identity_schemas={n: _identity_schema(s) for n, s in sorted(self._by_tf.items())})

    # -- provider config -------------------------------------------------------------

    @staticmethod
    def _provider_config_diags(config: Any) -> list[tf.Diagnostic]:
        if not isinstance(config, dict):
            return [_diag("Invalid: ProviderConfig", "provider configuration must be an object")]
        diags = [_diag("Invalid: MissingAttribute", f"{k} is required", k) for k in ("account", "region")
                 if not config.get(k)]
        diags += [_diag("Invalid: UnknownAttribute", f"unknown attribute {k}", k) for k in config
                  if k not in ("partition", "account", "region", "credentials")]
        creds = config.get("credentials")
        if creds is not None and not cty.is_unknown(creds) and not isinstance(creds, dict):
            diags.append(_diag("Invalid: Credentials", "credentials must be an object", "credentials"))
        diags += [_diag("Invalid: UnknownValue", f"{k} must be known when the provider is configured", k)
                  for k in config if cty.is_unknown(config[k])]
        return diags

    def ValidateProviderConfig(self, request, context):  # noqa: N802
        self._wire(request.config)
        return tf.ValidateProviderConfig.Response(diagnostics=self._provider_config_diags(
            from_dv(request.config, self._provider_type)))

    def ConfigureProvider(self, request, context):  # noqa: N802
        self._wire(request.config)
        config = from_dv(request.config, self._provider_type)
        diags = self._provider_config_diags(config)
        if not diags:
            self._instance = {"partition": config.get("partition") or self.default_partition,
                              "account": config["account"], "region": config["region"]}
            creds = config.get("credentials")
            self._credentials = _jsonable(creds) if isinstance(creds, dict) else None
        return tf.ConfigureProvider.Response(diagnostics=diags)

    def StopProvider(self, request, context):  # noqa: N802
        return tf.StopProvider.Response()

    def _not_configured(self) -> tf.Diagnostic:
        return _diag("Invalid: ProviderNotConfigured", "ConfigureProvider must succeed first")

    # -- resource config ---------------------------------------------------------------

    def _config_diags(self, spec: TypeSpec | None, tf_name: str, config: Any) -> list[tf.Diagnostic]:
        if spec is None:
            return [_diag("Invalid: UnknownResourceType", f"unknown resource type {tf_name}")]
        if config is None:
            return []
        names = set(spec.entry.get("schema", {}).get("properties", {}))
        diags = [_diag("Invalid: UnknownAttribute", f"unknown attribute {k}", k) for k in config if k not in names]
        diags += [_diag("Invalid: ReadOnlyAttribute", f"{k} is set by the provider", k)
                  for k in config if k in spec.read_only and config[k] is not None]
        return diags

    def ValidateResourceConfig(self, request, context):  # noqa: N802
        spec = self._spec(request.type_name)
        self._wire(request.config)
        config = from_dv(request.config, self._resource_types.get(request.type_name)) if spec else None
        return tf.ValidateResourceConfig.Response(diagnostics=self._config_diags(spec, request.type_name, config))

    def UpgradeResourceState(self, request, context):  # noqa: N802
        """Schema version 1 is the only one: the stored state is returned as is.
        Terraform stores state as cty JSON (dynamic attributes wrapped in
        ``{"value", "type"}``); the contract kit stores its own JSON dialect."""
        t = self._resource_types.get(request.type_name)
        if t is None:
            return tf.UpgradeResourceState.Response(diagnostics=[
                _diag("Invalid: UnknownResourceType", request.type_name)])
        wire = self._wire()
        raw = request.raw_state.json
        try:
            state = (cty.decode_json(raw, t) if wire == MSGPACK else json.loads(raw)) if raw else None
        except (ValueError, cty.CtyError) as exc:
            return tf.UpgradeResourceState.Response(diagnostics=[_diag("Invalid: StoredState", str(exc))])
        return tf.UpgradeResourceState.Response(upgraded_state=self._out(state, t, wire))

    # -- read ------------------------------------------------------------------------------

    def ReadResource(self, request, context):  # noqa: N802
        spec = self._spec(request.type_name)
        instance = self._instance
        if spec is None or instance is None:
            return tf.ReadResource.Response(diagnostics=[
                self._not_configured() if spec else _diag("Invalid: UnknownResourceType", request.type_name)])
        t = self._resource_types[request.type_name]
        wire = self._wire(request.current_state)
        current = from_dv(request.current_state, t)
        if not current:
            return tf.ReadResource.Response(new_state=self._out(None, t, wire))
        identifier = {k: current.get(k) for k in spec.primary}
        try:
            view = self._call("read", instance=instance, type=spec.name, identifier=identifier)
        except CloudError as exc:
            if exc.error_class == "NotFound":  # gone: Terraform removes it from state
                return tf.ReadResource.Response(new_state=self._out(None, t, wire))
            return tf.ReadResource.Response(new_state=request.current_state, diagnostics=[_cloud_diag(exc)])
        state = self._state(spec, view, carry=current)
        response = tf.ReadResource.Response(new_state=self._out(state, t, wire), private=request.private)
        identity = self._identity(spec, state, wire)
        if identity is not None:
            response.new_identity.CopyFrom(identity)
        return response

    # -- plan ------------------------------------------------------------------------------

    def PlanResourceChange(self, request, context):  # noqa: N802
        spec = self._spec(request.type_name)
        if spec is None:
            return tf.PlanResourceChange.Response(diagnostics=[_diag("Invalid: UnknownResourceType", request.type_name)])
        t = self._resource_types[request.type_name]
        wire = self._wire(request.config, request.proposed_new_state, request.prior_state)
        prior = from_dv(request.prior_state, t)
        proposed = from_dv(request.proposed_new_state, t)
        config = from_dv(request.config, t) or {}
        diags = self._config_diags(spec, request.type_name, config)
        if diags:
            return tf.PlanResourceChange.Response(diagnostics=diags)
        if proposed is None:  # destroy
            return tf.PlanResourceChange.Response(planned_state=self._out(None, t, wire))
        names = list(spec.entry.get("schema", {}).get("properties", {}))
        planned = {n: proposed.get(n) for n in names}
        unknown = _Unknown(wire)
        defaults = spec.defaults
        for name in names:  # Optional+Computed defaults are known at plan time
            if name in defaults and name not in spec.read_only and config.get(name) is None:
                planned[name] = defaults[name]
        for name in spec.write_only:
            planned[name] = None  # never in state; the value travels in config only
        response = tf.PlanResourceChange.Response()
        if not prior:  # create: everything the provider sets is unknown
            for name in names:
                if (name in spec.read_only or name in spec.provider_computed) and name not in spec.write_only:
                    unknown.mark(planned, name)
        else:
            replace = [n for n in sorted(spec.create_only) if prior.get(n) != planned.get(n)]
            changed = [n for n in names if n not in spec.read_only and n not in spec.write_only
                       and prior.get(n) != planned.get(n)]
            if replace:
                response.requires_replace.extend(
                    tf.AttributePath(steps=[tf.AttributePath.Step(attribute_name=n)]) for n in replace)
                for name in names:
                    if name in spec.read_only or name in spec.provider_computed:
                        unknown.mark(planned, name)
            elif changed:
                for name in names:
                    if name in spec.read_only:
                        planned[name] = prior.get(name)
                for name in spec.provider_computed:
                    unknown.mark(planned, name)  # recomputed on every write
            else:
                planned = {n: prior.get(n) for n in names}  # no-op: exactly the prior state
                for name in spec.write_only:
                    planned[name] = None
        response.planned_state.CopyFrom(self._out(planned, t, wire))
        response.planned_private = unknown.private()
        identity = self._identity(spec, planned, wire)
        if identity is not None:
            response.planned_identity.CopyFrom(identity)
        return response

    # -- apply -----------------------------------------------------------------------------

    def ApplyResourceChange(self, request, context):  # noqa: N802
        spec = self._spec(request.type_name)
        instance = self._instance
        if spec is None or instance is None:
            return tf.ApplyResourceChange.Response(diagnostics=[
                self._not_configured() if spec else _diag("Invalid: UnknownResourceType", request.type_name)])
        t = self._resource_types[request.type_name]
        wire = self._wire(request.planned_state, request.config, request.prior_state)
        prior = from_dv(request.prior_state, t)
        planned = _known(from_dv(request.planned_state, t))  # planned unknowns are what apply fills in
        config = from_dv(request.config, t) or {}
        try:
            if planned is None:
                self._delete(spec, instance, prior)
                return tf.ApplyResourceChange.Response(new_state=self._out(None, t, wire))
            if not prior:
                return self._create(spec, instance, planned, config, wire)
            return self._update(spec, instance, prior, planned, config, wire)
        except CloudError as exc:
            return tf.ApplyResourceChange.Response(new_state=request.prior_state, diagnostics=[_cloud_diag(exc)])

    def _writable(self, spec: TypeSpec, values: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        """What to send: settable attributes; write-only ones come from config."""
        out = {k: v for k, v in values.items() if k not in spec.read_only and v is not None}
        for name in spec.write_only:
            if config.get(name) is not None:
                out[name] = config[name]
            else:
                out.pop(name, None)
        return out

    def _respond(self, spec: TypeSpec, view: dict[str, Any], carry: dict[str, Any] | None, wire: str,
                 diags: list[tf.Diagnostic] | None = None) -> tf.ApplyResourceChange.Response:
        state = self._state(spec, view, carry)
        t = self._resource_types[self.tf_name(spec.name)]
        response = tf.ApplyResourceChange.Response(new_state=self._out(state, t, wire), diagnostics=diags or [])
        identity = self._identity(spec, state, wire)
        if identity is not None:
            response.new_identity.CopyFrom(identity)
        return response

    def _create(self, spec, instance, planned, config, wire) -> tf.ApplyResourceChange.Response:
        props = self._writable(spec, planned, config)
        tags = props.pop(spec.tag_property, None) if spec.tag_property else None
        steps = [s for s in spec.steps if s["name"] not in ("create", "tags")]
        if spec.steps:  # composite: the create step first, every other step after
            create_covers = {str(p[0]) for s in spec.steps if s["name"] == "create" for p in s.get("covers", [])}
            create_props = {k: v for k, v in props.items() if k in create_covers}
        else:
            create_props = dict(props)
        if tags and spec.tag_on_create:
            create_props[spec.tag_property] = tags
        done = self._settle(self._call("create", instance=instance, type=spec.name, properties=create_props))
        generated = done.get("generated") or {}
        identifier = done["identifier"]
        try:  # the object exists now: a later failure leaves it in state, tainted by Terraform
            if tags and not spec.tag_on_create:
                if spec.steps:
                    self._settle(self._call("update", instance=instance, type=spec.name, identifier=identifier,
                                            properties={spec.tag_property: tags}, step="tags"))
                else:
                    self._settle(self._call("tag", instance=instance, type=spec.name, identifier=identifier,
                                            tags=tags_list(tag_map(tags))))
            for step in steps:
                covers = [str(p[0]) for p in step.get("covers", [])]
                if any(props.get(k) is not None for k in covers):
                    self._settle(self._call("update", instance=instance, type=spec.name, identifier=identifier,
                                            properties={k: props.get(k) for k in covers}, step=step["name"]))
        except CloudError as exc:
            view = self._call("read", instance=instance, type=spec.name, identifier=identifier)
            return self._respond(spec, view, generated, wire, [_cloud_diag(exc)])
        view = self._call("read", instance=instance, type=spec.name, identifier=identifier)
        return self._respond(spec, view, generated, wire)

    def _update(self, spec, instance, prior, planned, config, wire) -> tf.ApplyResourceChange.Response:
        identifier = {k: prior.get(k) for k in spec.primary}
        names = list(spec.entry.get("schema", {}).get("properties", {}))
        changed = {n for n in names if n not in spec.read_only and prior.get(n) != planned.get(n)}
        changed |= {n for n in spec.write_only if config.get(n) is not None}
        tag = spec.tag_property
        if spec.steps:
            for step in spec.steps:
                if step["name"] == "create":
                    continue
                covers = [str(p[0]) for p in step.get("covers", [])]
                if changed & set(covers):
                    self._settle(self._call("update", instance=instance, type=spec.name, identifier=identifier,
                                            properties={k: planned.get(k) for k in covers}, step=step["name"]))
        else:
            props = {n: planned.get(n) for n in changed if n != tag and n not in spec.write_only}
            props.update({n: config[n] for n in spec.write_only if config.get(n) is not None})
            if tag and tag in changed and spec.tag_api == "inline":
                props[tag] = planned.get(tag) or []
            if props:
                self._settle(self._call("update", instance=instance, type=spec.name, identifier=identifier,
                                        properties=props))
            if tag and tag in changed and spec.tag_api != "inline":
                before = tag_map(prior.get(tag))
                after = tag_map(planned.get(tag))
                dropped = sorted(set(before) - set(after))
                changed_tags = [{"Key": k, "Value": v} for k, v in sorted(after.items()) if before.get(k) != v]
                if dropped:
                    self._settle(self._call("untag", instance=instance, type=spec.name, identifier=identifier,
                                            keys=dropped))
                if changed_tags:
                    self._settle(self._call("tag", instance=instance, type=spec.name, identifier=identifier,
                                            tags=changed_tags))
        view = self._call("read", instance=instance, type=spec.name, identifier=identifier)
        return self._respond(spec, view, prior, wire)

    def _delete(self, spec, instance, prior) -> None:
        if not prior:
            return
        identifier = {k: prior.get(k) for k in spec.primary}
        try:
            self._settle(self._call("delete", instance=instance, type=spec.name, identifier=identifier))
        except CloudError as exc:
            if exc.error_class != "NotFound":  # already gone is success for a delete
                raise

    # -- import / list ---------------------------------------------------------------------

    def ImportResourceState(self, request, context):  # noqa: N802
        spec = self._spec(request.type_name)
        instance = self._instance
        if spec is None or instance is None:
            return tf.ImportResourceState.Response(diagnostics=[
                self._not_configured() if spec else _diag("Invalid: UnknownResourceType", request.type_name)])
        identity_data = request.identity.identity_data
        wire = self._wire(identity_data)
        if identity_data.json or identity_data.msgpack:
            identifier = from_dv(identity_data, self._identity_types[request.type_name])
        elif len(spec.primary) == 1:
            identifier = {spec.primary[0]: request.id}
        else:
            try:
                identifier = json.loads(request.id)
            except ValueError:
                return tf.ImportResourceState.Response(diagnostics=[_diag(
                    "Invalid: ImportId", f"{request.type_name} needs a JSON object id with {spec.primary}")])
        try:
            view = self._call("read", instance=instance, type=spec.name, identifier=identifier)
        except CloudError as exc:
            return tf.ImportResourceState.Response(diagnostics=[_cloud_diag(exc)])
        state = self._state(spec, view)
        imported = tf.ImportResourceState.ImportedResource(
            type_name=request.type_name, state=self._out(state, self._resource_types[request.type_name], wire))
        identity = self._identity(spec, state, wire)
        if identity is not None:
            imported.identity.CopyFrom(identity)
        return tf.ImportResourceState.Response(imported_resources=[imported])

    def ValidateListResourceConfig(self, request, context):  # noqa: N802
        spec = self._spec(request.type_name)
        if spec is None or not (spec.bulk and "by_owner" in spec.selectors):
            return tf.ValidateListResourceConfig.Response(diagnostics=[
                _diag("Invalid: NotListable", f"{request.type_name} cannot be listed")])
        self._wire(request.config)
        config = from_dv(request.config, self._list_type) or {}
        diags = [_diag("Invalid: UnknownAttribute", f"unknown attribute {k}", k) for k in config if k != "tags"]
        return tf.ValidateListResourceConfig.Response(diagnostics=diags)

    def ListResource(self, request, context) -> Iterator[tf.ListResource.Event]:  # noqa: N802
        spec = self._spec(request.type_name)
        instance = self._instance
        if spec is None or instance is None or request.type_name not in self._listable:
            yield tf.ListResource.Event(diagnostic=[
                self._not_configured() if spec and instance is None
                else _diag("Invalid: NotListable", f"{request.type_name} cannot be listed")])
            return
        wire = self._wire(request.config)
        config = from_dv(request.config, self._list_type) or {}
        try:
            found = self._call("list", instance=instance, type=spec.name,
                               selector={"by_owner": {"tags": config.get("tags") or {}}})
        except CloudError as exc:
            yield tf.ListResource.Event(diagnostic=[_cloud_diag(exc)])
            return
        for n, view in enumerate(found["items"]):
            if request.limit and n >= request.limit:
                return
            state = self._state(spec, view)
            event = tf.ListResource.Event(display_name=view["pid"])
            identity = self._identity(spec, state, wire)
            if identity is not None:
                event.identity.CopyFrom(identity)
            if request.include_resource_object:
                event.resource_object.CopyFrom(self._out(state, self._resource_types[request.type_name], wire))
            yield event

    # -- data source -------------------------------------------------------------------------

    def ValidateDataResourceConfig(self, request, context):  # noqa: N802
        diags = [] if request.type_name == self.identity_data_source else [
            _diag("Invalid: UnknownDataSource", request.type_name)]
        return tf.ValidateDataResourceConfig.Response(diagnostics=diags)

    def ReadDataSource(self, request, context):  # noqa: N802
        if request.type_name != self.identity_data_source:
            return tf.ReadDataSource.Response(diagnostics=[_diag("Invalid: UnknownDataSource", request.type_name)])
        wire = self._wire(request.config)
        if self._instance is None:
            return tf.ReadDataSource.Response(diagnostics=[self._not_configured()])
        try:
            who = self._call("whoami", credentials=self._credentials or {
                "account": self._instance["account"], "partition": self._instance["partition"]})
        except CloudError as exc:
            return tf.ReadDataSource.Response(diagnostics=[_cloud_diag(exc)])
        return tf.ReadDataSource.Response(state=self._out({
            "account": who["identity"]["account"], "partition": who["identity"]["partition"],
            "principal": who["principal"],
        }, self._data_type, wire))
