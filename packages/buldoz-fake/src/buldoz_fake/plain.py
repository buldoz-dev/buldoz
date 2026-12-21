"""The fake provider's plain tfplugin6 surface (step 4b): what any Terraform
tool sees, independent of the daemon's ``extension`` flag.

buldoz-python's registry-driven surface (``buldoz_provider.plain``: value
encodings, schemas, blocking applies, diagnostics) over the daemon; the fake
adds its names (``fake_<type>``, ``fake_caller_identity``) and test knobs:

- ``BULDOZ_FAKE_PLAIN_UNLISTED=<type>,…``: those types get no ``ListResource``
  (WP-05, step 17).
- ``BULDOZ_FAKE_PLAIN_QUIRKS`` = JSON ``{"<tf type>": [quirk, …]}``: what real
  Terraform providers do that the registry-driven surface does not
  (docs/plan/tf-aws.md, measured on hashicorp/aws; WP-10). Quirks, for
  msgpack requests (what the engine and Terraform send):

  - ``read_by_id``: an SDKv2 ``id`` attribute (optional+computed, the value
    of the single primary identifier); ``ReadResource`` reads by ``id`` only:
    a state whose ``id`` is null reads as gone, whatever its other attributes.
  - ``blocks``: two nested blocks, ``rule`` (list) and ``grant`` (set), of
    ``{name}``; like a plugin-framework resource, ``PlanResourceChange``
    refuses a null block in the configuration (Terraform sends absent list
    and set blocks as empty collections). Not stored: read back as planned.
  - ``list_untagged``: listed objects carry no tags (IAM roles: ``ListRoles``
    returns none); a read has them.
  - ``list_no_tag_filter``: the type's list configuration has no ``tags``,
    only ``region``: every object of the type is listed.
  - ``force_new:<Attr>``: SDKv2 ``ForceNew`` on an attribute the registry
    does not mark create-only (a tfplugin schema never says it):
    ``PlanResourceChange`` answers ``requires_replace`` when it changes
    (tf-aws step 5).
  - ``state_func:<Attr>``: SDKv2 ``StateFunc`` lower-casing a string: the
    planned (and so stored) value is the lower-cased configuration, and a
    configuration that lower-cases to the prior value plans no change
    (tf-aws step 5).
  - ``config_only:<Attr>``: an SDKv2 attribute no API holds
    (``force_destroy`` on ``aws_s3_bucket``, docs/plan/tf-aws.md § Step 6
    findings): ``ReadResource`` answers it from the ``current_state`` it is
    sent (null in a state built from the identity alone), ``ListResource``
    answers it null; an apply answers it as planned.

- ``BULDOZ_FAKE_PLAIN_SCHEMA_REQUIRED=1``: the provider does not announce
  ``get_provider_schema_optional`` and refuses ``ConfigureProvider`` on a
  process that was not asked ``GetProviderSchema`` first (older providers).

The fake's functions (docs/specs/m0/fake-functions, ``functions.py``) are
served as Terraform 1.8+ providers serve theirs: ``GetFunctions``,
``CallFunction`` (before and without ``ConfigureProvider``), the
``impure`` control of ``control.functions`` read once per call.
"""

from __future__ import annotations

import json
import os
import threading
from typing import Any

from buldoz_provider import cty
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf
from buldoz_provider.plain import Provider as _RegistryProvider
from buldoz_provider.plain import tf_schema, tf_type_name

from .client import FakeCloudClient
from .functions import fake_functions, impure
from .registry import FakeRegistry

__all__ = ["IDENTITY_DATA_SOURCE", "QUIRKS", "QUIRKS_ENV", "SCHEMA_REQUIRED_ENV", "Provider", "tf_schema",
           "tf_type_name"]

IDENTITY_DATA_SOURCE = "fake_caller_identity"
QUIRKS_ENV = "BULDOZ_FAKE_PLAIN_QUIRKS"
SCHEMA_REQUIRED_ENV = "BULDOZ_FAKE_PLAIN_SCHEMA_REQUIRED"
QUIRKS = frozenset({"read_by_id", "blocks", "list_untagged", "list_no_tag_filter", "force_new", "state_func",
                    "config_only"})
_ARG_QUIRKS = frozenset({"force_new", "state_func", "config_only"})  # "<quirk>:<attribute>"
_BLOCKS = {"rule": tf.Schema.NestedBlock.LIST, "grant": tf.Schema.NestedBlock.SET}


def _diag(summary: str, detail: str) -> tf.Diagnostic:
    return tf.Diagnostic(severity=tf.Diagnostic.ERROR, summary=summary, detail=detail)


def _dec(value: tf.DynamicValue, t: cty.Type) -> Any:
    return cty.decode_msgpack(value.msgpack, t) if value.msgpack else None


def _dv(value: Any, t: cty.Type) -> tf.DynamicValue:
    return tf.DynamicValue(msgpack=cty.encode_msgpack(value, t))


def _list_no_tags_schema() -> tf.Schema:
    return tf.Schema(version=1, block=tf.Schema.Block(attributes=[
        tf.Schema.Attribute(name="region", type=b'"string"', optional=True)]))


class Provider(_RegistryProvider):
    identity_data_source = IDENTITY_DATA_SOURCE
    default_partition = "fake"

    def __init__(self, registry: FakeRegistry, socket_path: str | None = None):
        super().__init__(registry, functions=fake_functions())
        self._socket = socket_path
        self._local = threading.local()
        self._quirks: dict[str, set[str]] = {k: set(v) for k, v in json.loads(
            os.environ.get(QUIRKS_ENV) or "{}").items()}
        for name, quirks in self._quirks.items():
            unknown = {q for q in quirks if q.split(":", 1)[0] not in QUIRKS
                       or (q.split(":", 1)[0] in _ARG_QUIRKS) != (":" in q)}
            if unknown:
                raise ValueError(f"{QUIRKS_ENV}: unknown quirks {sorted(unknown)} for {name}")
            props = self._by_tf[name].entry.get("schema", {}).get("properties", {})
            missing = sorted(q for q in quirks if ":" in q and q.split(":", 1)[1] not in props)
            if missing:
                raise ValueError(f"{QUIRKS_ENV}: {missing}: no such attribute on {name}")
            if "read_by_id" in quirks and len(self._by_tf[name].primary) != 1:
                raise ValueError(f"{QUIRKS_ENV}: read_by_id needs a single primary identifier ({name})")
        self._schema_required = os.environ.get(SCHEMA_REQUIRED_ENV) == "1"
        self._schema_asked = False
        self._ext_types: dict[str, cty.ObjectType] = {}

    def _unlisted(self) -> set[str]:
        """BULDOZ_FAKE_PLAIN_UNLISTED=<type>,…: those types get no ListResource,
        like provider resources without list support (WP-05, step 17)."""
        return {t for t in os.environ.get("BULDOZ_FAKE_PLAIN_UNLISTED", "").split(",") if t}

    def _cloud(self) -> FakeCloudClient:
        client = getattr(self._local, "client", None)
        if client is None:
            client = self._local.client = FakeCloudClient(self._socket, timeout=None)
        return client

    # -- quirks (docs/plan/tf-aws.md) ---------------------------------------------

    def _extended(self, name: str) -> tf.Schema:
        """The type's schema with its quirks' attributes and blocks."""
        quirks = self._quirks.get(name, set())
        schema = tf.Schema()
        schema.CopyFrom(tf_schema(self._by_tf[name]))
        if "read_by_id" in quirks:  # SDKv2: every resource has an optional+computed id
            schema.block.attributes.append(tf.Schema.Attribute(name="id", type=b'"string"', optional=True,
                                                               computed=True))
        if "blocks" in quirks:
            child = tf.Schema.Block(attributes=[tf.Schema.Attribute(name="name", type=b'"string"', optional=True)])
            for block, nesting in _BLOCKS.items():
                schema.block.block_types.append(tf.Schema.NestedBlock(type_name=block, block=child, nesting=nesting))
        return schema

    def _ext(self, name: str) -> cty.ObjectType:
        t = self._ext_types.get(name)
        if t is None:
            t = self._ext_types[name] = cty.block_type(self._extended(name).block)
        return t

    def _split(self, name: str, value: Any) -> tuple[Any, dict[str, Any]]:
        """(the registry-driven value, the quirks' attributes)."""
        if not isinstance(value, dict):
            return value, {}
        value = dict(value)
        extras = {k: value.pop(k) for k in ("id", *_BLOCKS) if k in value}
        return value, extras

    def _join(self, name: str, state: Any, blocks: dict[str, Any] | None = None) -> Any:
        """A registry-driven state with the quirks' attributes: ``id`` from the
        primary identifier, blocks as given (unknown or absent → empty)."""
        if not isinstance(state, dict):
            return state
        quirks = self._quirks.get(name, set())
        state = dict(state)
        if "read_by_id" in quirks:
            primary = state.get(self._by_tf[name].primary[0])
            state["id"] = None if primary is None or cty.is_unknown(primary) else str(cty.plain(primary))
        if "blocks" in quirks:
            for block in _BLOCKS:
                value = (blocks or {}).get(block)
                state[block] = value if isinstance(value, list) else []
        return state

    def _attrs(self, name: str, quirk: str) -> list[str]:
        """The attributes ``<quirk>:<attribute>`` names for ``name``."""
        return sorted(q.split(":", 1)[1] for q in self._quirks.get(name, ()) if q.startswith(quirk + ":"))

    def _quirky(self, name: str, *values: tf.DynamicValue) -> bool:
        return bool(self._quirks.get(name)) and any(v.msgpack for v in values)

    # -- schema --------------------------------------------------------------------------

    def GetMetadata(self, request, context):  # noqa: N802
        response = super().GetMetadata(request, context)
        if self._schema_required:
            response.server_capabilities.get_provider_schema_optional = False
        return response

    def call_function(self, function, args):  # 20: the impure control (FN-09)
        result = super().call_function(function, args)
        if self._socket is None:  # in process, no daemon: no controls
            return result
        names = self._cloud().cloud("config").get("impure_functions") or []
        return impure(result) if function.ref.split("::", 1)[1] in names else result

    def GetProviderSchema(self, request, context):  # noqa: N802
        self._schema_asked = True
        response = super().GetProviderSchema(request, context)
        if self._schema_required:
            response.server_capabilities.get_provider_schema_optional = False
        for name, quirks in self._quirks.items():
            if name not in response.resource_schemas:
                continue
            response.resource_schemas[name].CopyFrom(self._extended(name))
            if "list_no_tag_filter" in quirks and name in response.list_resource_schemas:
                response.list_resource_schemas[name].CopyFrom(_list_no_tags_schema())
        return response

    def ConfigureProvider(self, request, context):  # noqa: N802
        if self._schema_required and not self._schema_asked:
            return tf.ConfigureProvider.Response(diagnostics=[_diag(
                "Invalid: SchemaFirst", "GetProviderSchema must be called before ConfigureProvider "
                "(this provider does not announce get_provider_schema_optional)")])
        return super().ConfigureProvider(request, context)

    # -- resources -----------------------------------------------------------------------

    def ReadResource(self, request, context):  # noqa: N802
        name = request.type_name
        if not self._quirky(name, request.current_state):
            return super().ReadResource(request, context)
        ext, base = self._ext(name), self._resource_types[name]
        current, extras = self._split(name, _dec(request.current_state, ext))
        if current and "read_by_id" in self._quirks[name]:
            if extras.get("id") is None:  # SDKv2: an empty d.Id() is a resource gone from state
                return tf.ReadResource.Response(new_state=_dv(None, ext))
            current[self._by_tf[name].primary[0]] = extras["id"]  # read by id, whatever else the state says
        forwarded = tf.ReadResource.Request()
        forwarded.CopyFrom(request)
        forwarded.current_state.CopyFrom(_dv(current, base))
        response = super().ReadResource(forwarded, context)
        state = self._join(name, _dec(response.new_state, base), extras)
        if isinstance(state, dict):
            for attr in self._attrs(name, "config_only"):  # no API holds it: the state sent is all there is
                state[attr] = (current or {}).get(attr)
        response.new_state.CopyFrom(_dv(state, ext))
        return response

    def PlanResourceChange(self, request, context):  # noqa: N802
        name = request.type_name
        if not self._quirky(name, request.config, request.proposed_new_state, request.prior_state):
            return super().PlanResourceChange(request, context)
        ext, base = self._ext(name), self._resource_types[name]
        prior, prior_extras = self._split(name, _dec(request.prior_state, ext))
        proposed, _ = self._split(name, _dec(request.proposed_new_state, ext))
        config, config_extras = self._split(name, _dec(request.config, ext))
        if config is not None and "blocks" in self._quirks[name]:
            nulls = sorted(b for b in _BLOCKS if config_extras.get(b) is None)
            if nulls:  # a plugin-framework resource refuses what Terraform never sends
                return tf.PlanResourceChange.Response(diagnostics=[_diag(
                    "Invalid: NullBlock", f"blocks {nulls} are null: absent list and set blocks are empty "
                    "collections")])
        if isinstance(proposed, dict):
            for attr in self._attrs(name, "state_func"):  # SDKv2 StateFunc: the planned value is f(config)
                value = proposed.get(attr)
                if isinstance(value, str) and not cty.is_unknown(value):
                    proposed[attr] = value.lower()
        forwarded = tf.PlanResourceChange.Request()
        forwarded.CopyFrom(request)
        forwarded.prior_state.CopyFrom(_dv(prior, base))
        forwarded.proposed_new_state.CopyFrom(_dv(proposed, base))
        forwarded.config.CopyFrom(_dv(config, base))
        response = super().PlanResourceChange(forwarded, context)
        planned = _dec(response.planned_state, base) if response.planned_state.msgpack else None
        if isinstance(prior, dict) and isinstance(planned, dict):
            listed = {tuple(s.attribute_name for s in p.steps) for p in response.requires_replace}
            for attr in self._attrs(name, "force_new"):  # SDKv2 ForceNew: any change is a new object
                after, before = planned.get(attr), prior.get(attr)
                if (attr,) not in listed and (cty.is_unknown(after) or cty.plain(after) != cty.plain(before)):
                    response.requires_replace.append(tf.AttributePath(steps=[
                        tf.AttributePath.Step(attribute_name=attr)]))
        if isinstance(planned, dict):
            planned = self._join(name, planned, config_extras)
            if "read_by_id" in self._quirks[name]:
                keep = prior and not len(response.requires_replace) and prior_extras.get("id") is not None
                planned["id"] = prior_extras["id"] if keep else cty.UNKNOWN
            if "blocks" in self._quirks[name]:
                for block in _BLOCKS:
                    planned[block] = config_extras.get(block)
        if response.planned_state.msgpack:
            response.planned_state.CopyFrom(_dv(planned, ext))
        return response

    def ApplyResourceChange(self, request, context):  # noqa: N802
        name = request.type_name
        if not self._quirky(name, request.planned_state, request.config, request.prior_state):
            return super().ApplyResourceChange(request, context)
        ext, base = self._ext(name), self._resource_types[name]
        prior, _ = self._split(name, _dec(request.prior_state, ext))
        planned, planned_extras = self._split(name, _dec(request.planned_state, ext))
        config, _ = self._split(name, _dec(request.config, ext))
        forwarded = tf.ApplyResourceChange.Request()
        forwarded.CopyFrom(request)
        forwarded.prior_state.CopyFrom(_dv(prior, base))
        forwarded.planned_state.CopyFrom(_dv(planned, base))
        forwarded.config.CopyFrom(_dv(config, base))
        response = super().ApplyResourceChange(forwarded, context)
        if response.new_state.msgpack:
            response.new_state.CopyFrom(_dv(self._join(name, _dec(response.new_state, base), planned_extras), ext))
        return response

    def ImportResourceState(self, request, context):  # noqa: N802
        response = super().ImportResourceState(request, context)
        name = request.type_name
        if self._quirks.get(name):
            for imported in response.imported_resources:
                if imported.state.msgpack:
                    imported.state.CopyFrom(_dv(self._join(name, _dec(imported.state, self._resource_types[name])),
                                                self._ext(name)))
        return response

    def ListResource(self, request, context):  # noqa: N802
        name = request.type_name
        quirks = self._quirks.get(name, set())
        if not quirks:
            yield from super().ListResource(request, context)
            return
        forwarded = request
        if "list_no_tag_filter" in quirks and request.config.msgpack:
            forwarded = tf.ListResource.Request()
            forwarded.CopyFrom(request)
            forwarded.config.CopyFrom(_dv({"tags": None}, self._list_type))  # no filter: everything listed
        spec = self._by_tf[name]
        base, ext = self._resource_types[name], self._ext(name)
        for event in super().ListResource(forwarded, context):
            if event.resource_object.msgpack:
                state = self._join(name, _dec(event.resource_object, base))
                if "list_untagged" in quirks and isinstance(state, dict) and spec.tag_property:
                    state[spec.tag_property] = []  # the list API returns no tags
                if isinstance(state, dict):
                    for attr in self._attrs(name, "config_only"):  # a listed object starts from no state
                        state[attr] = None
                event.resource_object.CopyFrom(_dv(state, ext))
            yield event
