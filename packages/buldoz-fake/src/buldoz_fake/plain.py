"""The fake provider's plain tfplugin6 surface (step 4b): what any Terraform
tool sees, independent of the daemon's ``extension`` flag.

Values are JSON ``DynamicValue``s (``DynamicValue.json``); cty msgpack comes
in step 4c. A resource's state is a JSON object with **every** schema
attribute (``null`` when unset), as Terraform expects.

JSON has no cty "unknown". Where Terraform would plan an unknown, this
provider plans ``null`` and lists the attribute in ``planned_private``:
``{"unknown_paths": [["Id"], ["Arn"]]}`` (step 4c replaces this with real cty
unknowns in msgpack). ``ApplyResourceChange`` then fills them in.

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
import threading
import time
from collections.abc import Iterator
from typing import Any

from buldoz_plugin.gen.tfplugin6 import tfplugin6_pb2 as tf
from buldoz_plugin.gen.tfplugin6 import tfplugin6_pb2_grpc as tf_grpc

from .client import CloudError, FakeCloudClient
from .registry import FakeRegistry, TypeSpec

IDENTITY_DATA_SOURCE = "fake_caller_identity"
_CTY = {"string": b'"string"', "integer": b'"number"', "number": b'"number"', "boolean": b'"bool"'}
_POLL_INTERVAL = 0.02
_MAX_POLLS = 3000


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
    arrays/objects to DynamicPseudoType; read-only → computed only; defaulted
    → optional+computed; sensitive → sensitive; write-only → write_only."""
    required = set(spec.entry.get("schema", {}).get("required", []))
    attributes = []
    for name, prop in sorted(spec.entry.get("schema", {}).get("properties", {}).items()):
        read_only = name in spec.read_only
        attributes.append(tf.Schema.Attribute(
            name=name,
            type=_CTY.get(prop.get("type", ""), b'"dynamic"'),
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


# --------------------------------------------------------------------------- values


def dv(value: Any) -> tf.DynamicValue:
    return tf.DynamicValue(json=json.dumps(value, ensure_ascii=False).encode("utf-8"))


def from_dv(value: tf.DynamicValue) -> Any:
    if value.msgpack and not value.json:
        raise ValueError("msgpack DynamicValue is not supported yet (step 4c); send JSON")
    return json.loads(value.json) if value.json else None


def _diag(summary: str, detail: str = "", attribute: str | None = None) -> tf.Diagnostic:
    out = tf.Diagnostic(severity=tf.Diagnostic.ERROR, summary=summary, detail=detail)
    if attribute:
        out.attribute.CopyFrom(tf.AttributePath(steps=[tf.AttributePath.Step(attribute_name=attribute)]))
    return out


def _cloud_diag(exc: CloudError) -> tf.Diagnostic:
    return _diag(f"{exc.error_class or 'Fatal'}: {exc.code or 'Error'}", exc.message or "")


class _Unknown:
    """Collects the attributes planned as unknown (null + planned_private)."""

    def __init__(self) -> None:
        self.paths: list[list[str]] = []

    def mark(self, state: dict[str, Any], name: str) -> None:
        state[name] = None
        self.paths.append([name])

    def private(self) -> bytes:
        return json.dumps({"unknown_paths": sorted(self.paths)}).encode() if self.paths else b""


# --------------------------------------------------------------------------- servicer


class Provider(tf_grpc.ProviderServicer):
    def __init__(self, registry: FakeRegistry, socket_path: str | None = None):
        self._registry = registry
        self._socket = socket_path
        self._local = threading.local()
        self._instance: dict[str, Any] | None = None  # set by ConfigureProvider
        self._by_tf = {tf_type_name(n): s for n, s in registry.types.items()}

    # -- plumbing ----------------------------------------------------------------

    def _cloud(self) -> FakeCloudClient:
        client = getattr(self._local, "client", None)
        if client is None:
            client = self._local.client = FakeCloudClient(self._socket, timeout=None)
        return client

    def _call(self, op: str, /, **params: Any) -> Any:
        return self._cloud().cloud(op, **{k: v for k, v in params.items() if v is not None})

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

    @staticmethod
    def _identity(spec: TypeSpec, state: dict[str, Any] | None) -> tf.ResourceIdentityData | None:
        if not state or any(state.get(k) is None for k in spec.primary):
            return None
        return tf.ResourceIdentityData(identity_data=dv({k: state[k] for k in spec.primary}))

    # -- metadata / schema ---------------------------------------------------------

    def GetMetadata(self, request, context):  # noqa: N802
        listable = [n for n, s in sorted(self._by_tf.items()) if s.bulk and "by_owner" in s.selectors]
        return tf.GetMetadata.Response(
            server_capabilities=tf.ServerCapabilities(get_provider_schema_optional=True),
            resources=[tf.GetMetadata.ResourceMetadata(type_name=n) for n in sorted(self._by_tf)],
            data_sources=[tf.GetMetadata.DataSourceMetadata(type_name=IDENTITY_DATA_SOURCE)],
            list_resources=[tf.GetMetadata.ListResourceMetadata(type_name=n) for n in listable],
        )

    def GetProviderSchema(self, request, context):  # noqa: N802
        provider = tf.Schema(version=1, block=tf.Schema.Block(attributes=[
            tf.Schema.Attribute(name=n, type=b'"string"', optional=n == "partition", required=n != "partition")
            for n in ("partition", "account", "region")
        ]))
        listable = [n for n, s in self._by_tf.items() if s.bulk and "by_owner" in s.selectors]
        return tf.GetProviderSchema.Response(
            provider=provider,
            resource_schemas={n: tf_schema(s) for n, s in sorted(self._by_tf.items())},
            data_source_schemas={IDENTITY_DATA_SOURCE: _data_source_schema()},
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
                  if k not in ("partition", "account", "region")]
        return diags

    def ValidateProviderConfig(self, request, context):  # noqa: N802
        return tf.ValidateProviderConfig.Response(diagnostics=self._provider_config_diags(from_dv(request.config)))

    def ConfigureProvider(self, request, context):  # noqa: N802
        config = from_dv(request.config)
        diags = self._provider_config_diags(config)
        if not diags:
            self._instance = {"partition": config.get("partition") or "fake",
                              "account": config["account"], "region": config["region"]}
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
        return tf.ValidateResourceConfig.Response(diagnostics=self._config_diags(
            self._spec(request.type_name), request.type_name, from_dv(request.config)))

    def UpgradeResourceState(self, request, context):  # noqa: N802
        state = json.loads(request.raw_state.json) if request.raw_state.json else None
        return tf.UpgradeResourceState.Response(upgraded_state=dv(state))

    # -- read ------------------------------------------------------------------------------

    def ReadResource(self, request, context):  # noqa: N802
        spec = self._spec(request.type_name)
        instance = self._instance
        if spec is None or instance is None:
            return tf.ReadResource.Response(diagnostics=[
                self._not_configured() if spec else _diag("Invalid: UnknownResourceType", request.type_name)])
        current = from_dv(request.current_state)
        if not current:
            return tf.ReadResource.Response(new_state=dv(None))
        identifier = {k: current.get(k) for k in spec.primary}
        try:
            view = self._call("read", instance=instance, type=spec.name, identifier=identifier)
        except CloudError as exc:
            if exc.error_class == "NotFound":  # gone: Terraform removes it from state
                return tf.ReadResource.Response(new_state=dv(None))
            return tf.ReadResource.Response(new_state=request.current_state, diagnostics=[_cloud_diag(exc)])
        state = self._state(spec, view, carry=current)
        response = tf.ReadResource.Response(new_state=dv(state), private=request.private)
        identity = self._identity(spec, state)
        if identity is not None:
            response.new_identity.CopyFrom(identity)
        return response

    # -- plan ------------------------------------------------------------------------------

    def PlanResourceChange(self, request, context):  # noqa: N802
        spec = self._spec(request.type_name)
        if spec is None:
            return tf.PlanResourceChange.Response(diagnostics=[_diag("Invalid: UnknownResourceType", request.type_name)])
        prior = from_dv(request.prior_state)
        proposed = from_dv(request.proposed_new_state)
        config = from_dv(request.config) or {}
        diags = self._config_diags(spec, request.type_name, config)
        if diags:
            return tf.PlanResourceChange.Response(diagnostics=diags)
        if proposed is None:  # destroy
            return tf.PlanResourceChange.Response(planned_state=dv(None))
        names = list(spec.entry.get("schema", {}).get("properties", {}))
        planned = {n: proposed.get(n) for n in names}
        unknown = _Unknown()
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
        response.planned_state.CopyFrom(dv(planned))
        response.planned_private = unknown.private()
        identity = self._identity(spec, planned)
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
        prior = from_dv(request.prior_state)
        planned = from_dv(request.planned_state)
        config = from_dv(request.config) or {}
        try:
            if planned is None:
                self._delete(spec, instance, prior)
                return tf.ApplyResourceChange.Response(new_state=dv(None))
            if not prior:
                return self._create(spec, instance, planned, config)
            return self._update(spec, instance, prior, planned, config)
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

    def _respond(self, spec: TypeSpec, view: dict[str, Any], carry: dict[str, Any] | None,
                 diags: list[tf.Diagnostic] | None = None) -> tf.ApplyResourceChange.Response:
        state = self._state(spec, view, carry)
        response = tf.ApplyResourceChange.Response(new_state=dv(state), diagnostics=diags or [])
        identity = self._identity(spec, state)
        if identity is not None:
            response.new_identity.CopyFrom(identity)
        return response

    def _create(self, spec, instance, planned, config) -> tf.ApplyResourceChange.Response:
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
                                            tags=tags))
            for step in steps:
                covers = [str(p[0]) for p in step.get("covers", [])]
                if any(props.get(k) is not None for k in covers):
                    self._settle(self._call("update", instance=instance, type=spec.name, identifier=identifier,
                                            properties={k: props.get(k) for k in covers}, step=step["name"]))
        except CloudError as exc:
            view = self._call("read", instance=instance, type=spec.name, identifier=identifier)
            return self._respond(spec, view, generated, [_cloud_diag(exc)])
        view = self._call("read", instance=instance, type=spec.name, identifier=identifier)
        return self._respond(spec, view, generated)

    def _update(self, spec, instance, prior, planned, config) -> tf.ApplyResourceChange.Response:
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
                before = {t["Key"]: t["Value"] for t in prior.get(tag) or []}
                after = {t["Key"]: t["Value"] for t in planned.get(tag) or []}
                dropped = sorted(set(before) - set(after))
                changed_tags = [{"Key": k, "Value": v} for k, v in sorted(after.items()) if before.get(k) != v]
                if dropped:
                    self._settle(self._call("untag", instance=instance, type=spec.name, identifier=identifier,
                                            keys=dropped))
                if changed_tags:
                    self._settle(self._call("tag", instance=instance, type=spec.name, identifier=identifier,
                                            tags=changed_tags))
        view = self._call("read", instance=instance, type=spec.name, identifier=identifier)
        return self._respond(spec, view, prior)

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
        if request.identity.identity_data.json:
            identifier = from_dv(request.identity.identity_data)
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
        imported = tf.ImportResourceState.ImportedResource(type_name=request.type_name, state=dv(state))
        identity = self._identity(spec, state)
        if identity is not None:
            imported.identity.CopyFrom(identity)
        return tf.ImportResourceState.Response(imported_resources=[imported])

    def ValidateListResourceConfig(self, request, context):  # noqa: N802
        spec = self._spec(request.type_name)
        if spec is None or not (spec.bulk and "by_owner" in spec.selectors):
            return tf.ValidateListResourceConfig.Response(diagnostics=[
                _diag("Invalid: NotListable", f"{request.type_name} cannot be listed")])
        config = from_dv(request.config) or {}
        diags = [_diag("Invalid: UnknownAttribute", f"unknown attribute {k}", k) for k in config if k != "tags"]
        return tf.ValidateListResourceConfig.Response(diagnostics=diags)

    def ListResource(self, request, context) -> Iterator[tf.ListResource.Event]:  # noqa: N802
        spec = self._spec(request.type_name)
        instance = self._instance
        if spec is None or instance is None or not (spec.bulk and "by_owner" in spec.selectors):
            yield tf.ListResource.Event(diagnostic=[
                self._not_configured() if spec and instance is None
                else _diag("Invalid: NotListable", f"{request.type_name} cannot be listed")])
            return
        config = from_dv(request.config) or {}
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
            identity = self._identity(spec, state)
            if identity is not None:
                event.identity.CopyFrom(identity)
            if request.include_resource_object:
                event.resource_object.CopyFrom(dv(state))
            yield event

    # -- data source -------------------------------------------------------------------------

    def ValidateDataResourceConfig(self, request, context):  # noqa: N802
        diags = [] if request.type_name == IDENTITY_DATA_SOURCE else [
            _diag("Invalid: UnknownDataSource", request.type_name)]
        return tf.ValidateDataResourceConfig.Response(diagnostics=diags)

    def ReadDataSource(self, request, context):  # noqa: N802
        if request.type_name != IDENTITY_DATA_SOURCE:
            return tf.ReadDataSource.Response(diagnostics=[_diag("Invalid: UnknownDataSource", request.type_name)])
        if self._instance is None:
            return tf.ReadDataSource.Response(diagnostics=[self._not_configured()])
        try:
            who = self._call("whoami", credentials={"account": self._instance["account"],
                                                    "partition": self._instance["partition"]})
        except CloudError as exc:
            return tf.ReadDataSource.Response(diagnostics=[_cloud_diag(exc)])
        return tf.ReadDataSource.Response(state=dv({
            "account": who["identity"]["account"], "partition": who["identity"]["partition"],
            "principal": who["principal"],
        }))
