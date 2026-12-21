"""Terraform provider schemas (tfplugin5/6) → `generated` layer, and the
plain-provider overlay generated from a bundle (11 § Layers; tf-aws step 4).

Input: a provider's ``GetProviderSchema`` (+ ``GetMetadata``,
``GetResourceIdentitySchemas``, ``GetFunctions``) answers, as a
**recording**: a JSON document (optionally gzipped) written by ``record``
from a launched provider (``bdz-registry record``), so builds and tests
never launch a provider and never touch the network::

    {"recording": 1, "provider": "registry.opentofu.org/hashicorp/random",
     "version": "3.6.3", "licence": "MPL-2.0", "protocol": 5,
     "GetProviderSchema": {…}, "GetMetadata": {…} | null,
     "GetResourceIdentitySchemas": {…} | null, "GetFunctions": {…}}

``GetFunctions`` is present when the provider answered it (tfplugin 5.5 /
6.5, Terraform 1.8+); absent in a recording made before functions, or of a
provider that does not serve the RPC: then the layer has no functions (the
``functions`` map of ``GetProviderSchema`` is not read, so re-recording is
what brings a provider's functions into its bundle).

Each answer is its proto3 JSON form (``MessageToDict``, proto field names),
except that every ``type`` field (cty type JSON, ``bytes`` on the wire) holds
the type's JSON value instead of base64, so a recording reads as text. A
recording without a ``licence`` is refused: the schema (descriptions
included) is the provider's content, under the provider's licence.

Mapping, one overlay per resource type (``tf_overlays``), type ref
``<ns>:<tf type>`` (``tfrandom:random_id``, 13 § Providers):

==============================  ===============================================
tfplugin                        entry
==============================  ===============================================
attribute type (cty)            ``schema``: string → string, number → number,
                                bool → boolean, list(T) → array, set(T) →
                                array + ``uniqueItems``, map(T) → object with
                                ``additionalProperties``, object({…}) → object
                                with ``properties``, dynamic → ``{}`` (any),
                                tuple → array (noted: element types lost)
nested block                    single/group → object; list → array of objects
                                (``minItems``/``maxItems``), set → + ``uniqueItems``;
                                map → object of objects; v6 nested attributes
                                the same
``required``                    ``schema.required`` (a block: ``min_items`` ≥ 1)
computed, not optional          ``read_only`` (nested paths too, ``*`` for
                                list and set elements)
optional + computed             ``properties[p].provider_computed``
``sensitive``                   ``properties[p].sensitive``
``write_only``                  ``write_only``
``description``                 ``description`` (type and properties)
identity                        ``id`` when the type has one (what SDKv2 and
                                most framework resources read by: tf-aws § 5);
                                else the identity schema's
                                ``required_for_import`` attributes; else the
                                type is skipped. ``assigned: derived`` (and
                                ``natural_key``) only when every identity
                                attribute is required, ``location: regional``
``tags`` map(string), settable  ``ownership``: ``tags``, ``map``, on create,
                                inline, ``idempotency: none``; else
                                ``natural_key`` (derived identity) or
                                ``state_only``
list resource schema            ``observe.bulk``; ``by_owner`` when taggable,
                                ``tag_filter`` ``server`` when the list schema
                                has ``tags``, else ``client``
==============================  ===============================================

One function entry per ``GetFunctions`` function (``tf_functions``, 20 §
Function entry), ref ``<ns>::<name>`` (``tfaws::arn_parse``, no version):

==============================  ===============================================
tfplugin ``Function``           function entry
==============================  ===============================================
``parameters`` (in order)       ``params``: ``{name, schema, description?}``,
                                ``schema`` by the cty mapping above
``variadic_parameter``          a last param with ``variadic: true`` (its
                                ``schema`` is each value's)
``allow_null_value``            ``schema.type`` → ``[<type>, "null"]``
                                (dynamic stays ``{}``)
``return.type``                 ``return.schema``
``summary`` / ``description``   ``summary`` / ``description``
``deprecation_message``         ``deprecated``
==============================  ===============================================

``allow_unknown_values`` and ``description_kind`` are not kept: the engine
never calls a function over an unknown (20 § Unknowns). A function whose
name is not a snake_case function name, a parameter without a usable name,
or a type the entry schema cannot stand for exactly (a tuple: a call could
not be encoded from the entry) is skipped with its reason.

Not in a tfplugin schema (curated layer, or the provider plan at plan time):
create-only paths, defaults, normalizations, ``location: global``,
``list_complete``, a natural identity read through ``read_id``. The implied
cty type of each type is a function of its generated schema
(``implied_type``); the importer checks it equals the provider's
(``block_type``) and notes the types where it cannot (tuples, list or map
blocks holding dynamic attributes).

``plain_overlay(entries, base)`` builds the plain-provider overlay
(05 § Plain-provider overlay) of a bundle: the provider-wide keys from a
hand-written ``base``, one ``types`` entry per bundle type.
"""

from __future__ import annotations

import base64
import copy
import gzip
import json
import os
import re
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path as FsPath
from typing import Any

from google.protobuf import json_format

from buldoz_engine.plain import ProviderSchemas, load_overlay
from buldoz_provider import cty
from buldoz_provider.gen.tfplugin5 import tfplugin5_pb2 as tf5
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf6

from .paths import pointer

__all__ = ["RECORDING_VERSION", "fetch", "implied_type", "load_recording", "notice", "plain_overlay", "record",
           "schemas_from_recording", "strip_optional", "tf_functions", "tf_overlays", "write_recording"]

RECORDING_VERSION = 1
_ANSWERS = (("schema", "GetProviderSchema"), ("metadata", "GetMetadata"),
            ("identity", "GetResourceIdentitySchemas"))
_FUNCTIONS = "GetFunctions"  # present iff answered (module docstring)
_FN_NAME = re.compile(r"^[a-z][a-z0-9_]*$")  # 20 § Reference grammar
_PARAM_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")  # function-entry.schema.json
_SINGLE, _LIST, _SET, _MAP, _GROUP = 1, 2, 3, 4, 5  # NestedBlock / Object nesting modes (v5 and v6)


# --------------------------------------------------------------------------- recordings


def _readable(node: Any) -> Any:
    """``MessageToDict`` output with every ``type`` (base64 cty type JSON) as its JSON value."""
    if isinstance(node, dict):
        return {k: json.loads(base64.b64decode(v)) if k == "type" and isinstance(v, str) else _readable(v)
                for k, v in node.items()}
    if isinstance(node, list):
        return [_readable(v) for v in node]
    return node


def _wire(node: Any) -> Any:
    """Inverse of ``_readable``: ``type`` values back to base64 cty type JSON."""
    if isinstance(node, dict):
        return {k: base64.b64encode(json.dumps(v, separators=(",", ":")).encode()).decode() if k == "type"
                else _wire(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_wire(v) for v in node]
    return node


def _pb(protocol: int) -> Any:
    if protocol not in (5, 6):
        raise ValueError(f"tfplugin protocol {protocol!r}: 5 or 6 expected")
    return tf5 if protocol == 5 else tf6


def record(schemas: ProviderSchemas, *, provider: str, version: str, licence: str) -> dict[str, Any]:
    """The recording of ``schemas`` (see the module docstring)."""
    if not licence:
        raise ValueError("a recording needs the provider's licence (SPDX id, e.g. MPL-2.0)")
    pb = _pb(schemas.protocol)
    doc: dict[str, Any] = {"recording": RECORDING_VERSION, "provider": provider, "version": version,
                           "licence": licence, "protocol": schemas.protocol}
    for attr, message in _ANSWERS:
        raw = getattr(schemas, attr)
        doc[message] = _readable(json_format.MessageToDict(
            getattr(pb, message).Response.FromString(raw), preserving_proto_field_name=True)) if raw else None
    if schemas.functions is not None:
        doc[_FUNCTIONS] = _readable(json_format.MessageToDict(
            pb.GetFunctions.Response.FromString(schemas.functions), preserving_proto_field_name=True))
    return doc


def schemas_from_recording(doc: Mapping[str, Any]) -> ProviderSchemas:
    """The wire answers of a recording (what the engine's schema cache holds)."""
    if doc.get("recording") != RECORDING_VERSION:
        raise ValueError(f"not a tfplugin recording (version {RECORDING_VERSION})")
    if not doc.get("licence"):
        raise ValueError("recording without a licence: refused (the schema is the provider's content)")
    protocol = int(doc.get("protocol") or 0)
    pb = _pb(protocol)
    parts: dict[str, bytes] = {}
    for attr, message in _ANSWERS:
        body = doc.get(message)
        parts[attr] = b"" if body is None else json_format.ParseDict(
            _wire(body), getattr(pb, message).Response()).SerializeToString(deterministic=True)
    if not parts["schema"]:
        raise ValueError("recording without a GetProviderSchema answer")
    functions = None
    if doc.get(_FUNCTIONS) is not None:
        functions = json_format.ParseDict(_wire(doc[_FUNCTIONS]), pb.GetFunctions.Response()).SerializeToString(
            deterministic=True)
    return ProviderSchemas(protocol, parts["schema"], parts["metadata"], parts["identity"], functions)


def load_recording(path: str | FsPath) -> dict[str, Any]:
    data = FsPath(path).read_bytes()
    if str(path).endswith(".gz"):
        data = gzip.decompress(data)
    return json.loads(data)


def write_recording(path: str | FsPath, doc: Mapping[str, Any]) -> None:
    """Deterministic: the same answers give the same bytes (gzip without a timestamp)."""
    data = (json.dumps(doc, indent=1, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    if str(path).endswith(".gz"):
        data = gzip.compress(data, mtime=0)
    FsPath(path).write_bytes(data)


def fetch(command: Sequence[str], *, timeout: float = 60.0, env: Mapping[str, str] | None = None,
          auto_mtls: bool = False) -> ProviderSchemas:
    """Launch a plain provider (no AutoMTLS by default: Go providers, 05),
    ask its three schema answers and its function signatures, stop it.
    ``env``: variables on top of the provider allowlist (13 § Provider
    environment)."""
    from buldoz_engine.environment import provider_env
    from buldoz_engine.plain import fetch_schemas
    from buldoz_provider.goplugin import launch

    socket_dir = tempfile.mkdtemp(prefix="bdz-registry-")
    os.chmod(socket_dir, 0o700)
    try:
        client = launch(list(command), env=provider_env(env), auto_mtls=auto_mtls, versions=(5, 6),
                        socket_dir=socket_dir, timeout=timeout)
        try:
            schemas, _ = fetch_schemas(client, timeout, functions=True)
        finally:
            client.shutdown()
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)
    return schemas


def notice(doc: Mapping[str, Any]) -> str:
    """The licence notice a bundle generated from this recording carries."""
    functions = bool((doc.get(_FUNCTIONS) or {}).get("functions"))
    text = (f"Generated layer from the schema of {doc.get('provider')} {doc.get('version')} "
            f"(tfplugin GetProviderSchema{', GetFunctions' if functions else ''}): attribute names, types and "
            f"descriptions{' (of functions and their parameters too)' if functions else ''} are the provider's "
            f"content, licence {doc.get('licence')}. Ship this bundle under that licence, apart from "
            "Apache-2.0 content (11 § Layers).")
    if doc.get("licence") == "MPL-2.0":
        text += ("\n\nThis Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0. "
                 "If a copy of the MPL was not distributed with this file, You can obtain one at "
                 "https://mozilla.org/MPL/2.0/.")
    return text + "\n"


# --------------------------------------------------------------------------- schema → entry


def _type_schema(raw: Any, notes: list[str], where: str) -> dict[str, Any]:
    if raw == "string":
        return {"type": "string"}
    if raw == "number":
        return {"type": "number"}
    if raw == "bool":
        return {"type": "boolean"}
    if raw == "dynamic":
        return {}
    if isinstance(raw, list) and raw:
        kind = raw[0]
        if kind in ("list", "set"):
            out = {"type": "array", "items": _type_schema(raw[1], notes, where)}
            if kind == "set":
                out["uniqueItems"] = True
            return out
        if kind == "map":
            return {"type": "object", "additionalProperties": _type_schema(raw[1], notes, where)}
        if kind == "object":
            return {"type": "object",
                    "properties": {k: _type_schema(v, notes, f"{where}/{k}") for k, v in raw[1].items()}}
        if kind == "tuple":
            notes.append(f"{where}: tuple type, element types not representable (array)")
            return {"type": "array"}
    raise ValueError(f"{where}: invalid cty type {raw!r}")


class _Walk:
    """One resource schema → the entry's schema and per-path facts."""

    def __init__(self, notes: list[str]):
        self.notes = notes
        self.read_only: list[list[str]] = []
        self.write_only: list[list[str]] = []
        self.meta: dict[str, dict[str, Any]] = {}

    def block(self, block: Any, path: tuple[str, ...], flags: bool) -> dict[str, Any]:
        props: dict[str, Any] = {}
        required: list[str] = []
        for attr in block.attributes:
            props[attr.name] = self.attribute(attr, path + (attr.name,), flags)
            if attr.required:
                required.append(attr.name)
        for nested in getattr(block, "block_types", ()):
            p = path + (nested.type_name,)
            props[nested.type_name] = self.nested(nested.nesting, nested.block, p, flags,
                                                  nested.min_items, nested.max_items)
            if nested.block.description:
                props[nested.type_name]["description"] = nested.block.description
            if nested.min_items >= 1 and nested.nesting in (_SINGLE, _LIST, _SET):
                required.append(nested.type_name)
        out: dict[str, Any] = {"type": "object", "properties": props}
        if required:
            out["required"] = required
        return out

    def nested(self, nesting: int, block: Any, path: tuple[str, ...], flags: bool, min_items: int = 0,
               max_items: int = 0) -> dict[str, Any]:
        where = pointer(path)
        if nesting in (_SINGLE, _GROUP):
            return self.block(block, path, flags)
        if nesting in (_LIST, _SET):
            out: dict[str, Any] = {"type": "array", "items": self.block(block, path + ("*",), flags)}
            if nesting == _SET:
                out["uniqueItems"] = True
            if min_items > 0:
                out["minItems"] = min_items
            if max_items > 0:
                out["maxItems"] = max_items
            return out
        if nesting == _MAP:
            if flags and _has_flags(block):
                self.notes.append(f"{where}: map nesting, flags of its attributes (computed, sensitive, "
                                  "write-only) not representable per path")
            return {"type": "object", "additionalProperties": self.block(block, path + ("*",), False)}
        raise ValueError(f"{where}: invalid nesting mode {nesting}")

    def attribute(self, attr: Any, path: tuple[str, ...], flags: bool) -> dict[str, Any]:
        where = pointer(path)
        fields = attr.DESCRIPTOR.fields_by_name
        if "nested_type" in fields and attr.HasField("nested_type"):  # tfplugin6 nested attributes
            obj = attr.nested_type
            schema = self.nested(obj.nesting, obj, path, flags, obj.min_items, obj.max_items)
        else:
            schema = _type_schema(json.loads(attr.type), self.notes, where)
        if attr.description:
            schema["description"] = attr.description
        if not flags:
            return schema
        if attr.computed and not attr.optional and not attr.required:
            self.read_only.append(list(path))
        elif attr.computed and attr.optional:
            self.meta.setdefault(where, {})["provider_computed"] = True
        if attr.sensitive:
            self.meta.setdefault(where, {})["sensitive"] = True
        if getattr(attr, "write_only", False):
            self.write_only.append(list(path))
        return schema


def _has_flags(block: Any) -> bool:
    for attr in block.attributes:
        if attr.computed or attr.sensitive or getattr(attr, "write_only", False):
            return True
    return any(_has_flags(n.block) for n in getattr(block, "block_types", ()))


def strip_optional(t: cty.Type) -> cty.Type:
    """``t`` without optional-attribute markers (type constraints only, never on the wire)."""
    if isinstance(t, cty.ObjectType):
        return cty.object_type({k: strip_optional(v) for k, v in t.attributes})
    if isinstance(t, cty.ListType):
        return cty.ListType(strip_optional(t.element))
    if isinstance(t, cty.SetType):
        return cty.SetType(strip_optional(t.element))
    if isinstance(t, cty.MapType):
        return cty.MapType(strip_optional(t.element))
    if isinstance(t, cty.TupleType):
        return cty.TupleType(tuple(strip_optional(e) for e in t.elements))
    return t


def implied_type(schema: Mapping[str, Any]) -> cty.Type:
    """The cty type a generated entry schema stands for (the inverse of the
    mapping above): what ``DynamicValue``s of the type are encoded against.
    ``ValueError`` for what the mapping cannot express (a tuple)."""
    kind = schema.get("type")
    if kind is None or isinstance(kind, list):
        return cty.DYNAMIC
    if kind == "string":
        return cty.STRING
    if kind in ("number", "integer"):
        return cty.NUMBER
    if kind == "boolean":
        return cty.BOOL
    if kind == "array":
        items = schema.get("items")
        if not isinstance(items, Mapping):
            raise ValueError("an array without items (a cty tuple) has no implied type here")
        element = implied_type(items)
        return cty.SetType(element) if schema.get("uniqueItems") else cty.ListType(element)
    if kind == "object":
        extra = schema.get("additionalProperties")
        if "properties" not in schema and isinstance(extra, Mapping):
            return cty.MapType(implied_type(extra))
        return cty.object_type({k: implied_type(v) for k, v in (schema.get("properties") or {}).items()})
    raise ValueError(f"no cty type for JSON Schema type {kind!r}")


def _is_tags(attr: Any) -> bool:
    return attr.name == "tags" and (attr.optional or attr.required) and attr.type \
        and json.loads(attr.type) == ["map", "string"]


def _overlay(ns: str, name: str, schema: Any, identity_schema: Any, list_schema: Any,
             notes: list[str]) -> dict[str, Any] | str:
    """One type's overlay, or the reason it is skipped."""
    block = schema.block
    walk = _Walk(notes)
    entry_schema = walk.block(block, (), True)
    top = {a.name: a for a in block.attributes}

    if "id" in top:
        primary = ["id"]
    else:
        wanted = [a.name for a in getattr(identity_schema, "identity_attributes", ()) if a.required_for_import]
        primary = [n for n in wanted if n in top]
        if not primary:
            return ("no id attribute and no identity schema attribute required for import among the "
                    "resource's attributes")
        if len(primary) < len(wanted):
            notes.append(f"identity schema attributes {[n for n in wanted if n not in top]} are not resource "
                         "attributes, left out of the identity")
    identity: dict[str, Any] = {"primary": [[n] for n in primary], "location": "regional"}
    if all(top[n].required for n in primary):
        identity["assigned"] = "derived"
        identity["natural_key"] = [[n] for n in primary]
    else:
        identity["assigned"] = "provider"

    tags = top.get("tags")
    taggable = tags is not None and _is_tags(tags)
    if taggable:
        ownership: dict[str, Any] = {"strategy": "tags", "tag_property": ["tags"], "tag_format": "map",
                                     "tag_on_create": True, "tag_api": "inline", "idempotency": "none"}
    elif identity["assigned"] == "derived":
        ownership = {"strategy": "natural_key", "idempotency": "none"}
    else:
        ownership = {"strategy": "state_only", "idempotency": "none"}

    bulk = list_schema is not None
    observe: dict[str, Any] = {"bulk": bulk, "selectors": ["by_ids"], "tag_filter": "none"}
    if bulk and taggable:
        observe["selectors"].append("by_owner")
        list_attrs = {a.name for a in list_schema.block.attributes}
        observe["tag_filter"] = "server" if "tags" in list_attrs else "client"

    try:
        mine = implied_type(entry_schema)
    except ValueError as exc:
        notes.append(f"implied cty type not representable: {exc}")
    else:
        if mine != strip_optional(cty.block_type(block)):
            notes.append("implied cty type differs from the provider's (a list or map block holding dynamic "
                         "attributes is dynamic on the wire)")

    overlay: dict[str, Any] = {"type": f"{ns}:{name}", "entry_version": "0.1"}
    if block.description:
        overlay["description"] = block.description
    overlay["schema"] = entry_schema
    if walk.read_only:
        overlay["read_only"] = walk.read_only
    if walk.write_only:
        overlay["write_only"] = walk.write_only
    overlay["identity"] = identity
    overlay["ownership"] = ownership
    overlay["observe"] = observe
    if walk.meta:
        overlay["properties"] = dict(sorted(walk.meta.items()))
    return overlay


def tf_overlays(schemas: ProviderSchemas, *, ns: str) -> tuple[list[tuple[dict[str, Any], str, list[str]]],
                                                               dict[str, str]]:
    """([(overlay, tf type name, notes)] sorted by type, {type: reason skipped})."""
    response = schemas.provider_schema
    errors = [d.summary for d in response.diagnostics if d.severity == tf5.Diagnostic.ERROR]  # same value in v6
    if errors:
        raise ValueError(f"GetProviderSchema answered errors: {errors}")
    identities = schemas.identity_schemas
    identity_by_type = dict(identities.identity_schemas) if identities is not None else {}
    listed = dict(response.list_resource_schemas)
    out: list[tuple[dict[str, Any], str, list[str]]] = []
    skipped: dict[str, str] = {}
    for name in sorted(response.resource_schemas):
        notes: list[str] = []
        result = _overlay(ns, name, response.resource_schemas[name], identity_by_type.get(name),
                          listed.get(name), notes)
        if isinstance(result, str):
            skipped[f"{ns}:{name}"] = result
            continue
        out.append((result, name, notes))
    return out, skipped


# --------------------------------------------------------------------------- function signatures → entries


def _exact_schema(raw_type: bytes | str, where: str) -> dict[str, Any] | str:
    """The entry schema of a cty type constraint, or why it cannot stand for
    the type exactly (a call encodes its arguments from the entry)."""
    notes: list[str] = []
    try:
        raw = json.loads(raw_type)
        schema = _type_schema(raw, notes, where)
        exact = implied_type(schema) == strip_optional(cty.parse_type(raw_type))
    except ValueError as exc:
        return f"{where}: type {raw_type!r} not representable in a function entry ({exc})"
    if notes or not exact:
        return f"{where}: type {raw_type if isinstance(raw_type, str) else raw_type.decode()} not representable " \
               "exactly in a function entry"
    return schema


def _function_param(param: Any, where: str, *, variadic: bool = False) -> dict[str, Any] | str:
    if not _PARAM_NAME.match(param.name):
        return f"{where}: parameter name {param.name!r} is not an identifier"
    schema = _exact_schema(param.type, f"{where}/{param.name}")
    if isinstance(schema, str):
        return schema
    if param.allow_null_value and "type" in schema:
        schema = {**schema, "type": [schema["type"], "null"]}
    out: dict[str, Any] = {"name": param.name, "schema": schema}
    if param.description:
        out["description"] = param.description
    if variadic:
        out["variadic"] = True
    return out


def _function_overlay(ns: str, name: str, fn: Any) -> dict[str, Any] | str:
    """One function's overlay, or the reason it is skipped."""
    if not _FN_NAME.match(name):
        return f"function name {name!r} is not snake_case ([a-z][a-z0-9_]*)"
    params: list[dict[str, Any]] = []
    given = [(p, False) for p in fn.parameters]
    if fn.HasField("variadic_parameter"):
        given.append((fn.variadic_parameter, True))
    for param, variadic in given:
        out = _function_param(param, name, variadic=variadic)
        if isinstance(out, str):
            return out
        params.append(out)
    if len({p["name"] for p in params}) != len(params):
        return "two parameters with one name"
    returned = getattr(fn, "return")
    schema = _exact_schema(returned.type, f"{name}/return")
    if isinstance(schema, str):
        return schema
    overlay: dict[str, Any] = {"function": f"{ns}::{name}"}
    if fn.summary:
        overlay["summary"] = fn.summary
    if fn.description:
        overlay["description"] = fn.description
    if fn.deprecation_message:
        overlay["deprecated"] = fn.deprecation_message
    overlay["params"] = params
    overlay["return"] = {"schema": schema}
    return overlay


def tf_functions(schemas: ProviderSchemas, *, ns: str) -> tuple[list[tuple[dict[str, Any], str]], dict[str, str]]:
    """([(overlay, function name)] sorted by name, {function ref: reason skipped})
    from the ``GetFunctions`` answer (none when it was not recorded)."""
    response = schemas.function_signatures
    if response is None:
        return [], {}
    errors = [d.summary for d in response.diagnostics if d.severity == tf5.Diagnostic.ERROR]  # same value in v6
    if errors:
        raise ValueError(f"GetFunctions answered errors: {errors}")
    out: list[tuple[dict[str, Any], str]] = []
    skipped: dict[str, str] = {}
    for name in sorted(response.functions):
        result = _function_overlay(ns, name, response.functions[name])
        if isinstance(result, str):
            skipped[f"{ns}::{name}"] = result
        else:
            out.append((result, name))
    return out, skipped


# --------------------------------------------------------------------------- overlay from a bundle


def plain_overlay(entries: Mapping[str, Mapping[str, Any]], base: Mapping[str, Any]) -> dict[str, Any]:
    """The plain-provider overlay of a bundle's ``entries`` (type → entry).

    ``base`` holds the provider-wide keys (``kind``, ``provider``,
    ``launch``, ``identity_config``, ``provider_config``, ``identity``,
    ``list_config``, ``ownership_codec``, ``max_inflight``, ``diagnostics``),
    ``global_config`` (the ``identity_config`` keys a ``location: global``
    type does not have) and optional curated ``types`` keys (``read_id``,
    ``list_config``…), merged key by key over the generated ones. Per type:
    ``tf_type`` = the type ref's name after ``<kind>:``, ``identity`` = the
    entry's primary attributes, ``global_config`` for global types,
    ``tag_attribute``/``tag_format`` from the ownership's tag property,
    ``list_complete: false`` for listed types unless the entry's
    ``observe.list_complete`` is true (02: absent = the backend reads each
    listed object)."""
    kind = base.get("kind")
    if not isinstance(kind, str) or not kind:
        raise ValueError("overlay base: missing kind")
    curated = dict(base.get("types") or {})
    unknown = sorted(set(curated) - set(entries))
    if unknown:
        raise ValueError(f"overlay base: types {unknown} are not in the bundle")
    global_keys = base.get("global_config")
    types: dict[str, Any] = {}
    for type_name in sorted(entries):
        entry = entries[type_name]
        prefix, _, local = type_name.partition(":")
        if prefix != kind or not local:
            raise ValueError(f"{type_name}: not a {kind}:<tf type> type ref")
        primary = entry["identity"]["primary"]
        if any(len(p) != 1 for p in primary):
            raise ValueError(f"{type_name}: identity on nested paths {primary}")
        spec: dict[str, Any] = {"tf_type": local.split("@", 1)[0], "identity": [str(p[0]) for p in primary]}
        if entry["identity"].get("location") == "global":
            if not global_keys:
                raise ValueError(f"{type_name} is global: the overlay base needs global_config")
            spec["global_config"] = list(global_keys)
        own = entry.get("ownership") or {}
        if own.get("tag_property"):
            if len(own["tag_property"]) != 1:
                raise ValueError(f"{type_name}: tag property {own['tag_property']} is not top-level")
            spec["tag_attribute"] = str(own["tag_property"][0])
            spec["tag_format"] = own["tag_format"]
        observe = entry.get("observe") or {}
        if observe.get("bulk") and observe.get("list_complete") is not True:
            spec["list_complete"] = False
        spec.update(copy.deepcopy(curated.get(type_name) or {}))
        types[type_name] = spec
    out = {k: copy.deepcopy(v) for k, v in base.items() if k not in ("types", "global_config")}
    out["types"] = types
    return load_overlay(out)
