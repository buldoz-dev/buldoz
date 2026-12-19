"""Terraform provider schemas (tfplugin5/6) → `generated` layer, and the
plain-provider overlay generated from a bundle (11 § Layers; tf-aws step 4).

Input: a provider's ``GetProviderSchema`` (+ ``GetMetadata``,
``GetResourceIdentitySchemas``) answers, as a **recording**: a JSON document
(optionally gzipped) written by ``record`` from a launched provider
(``bdz-registry record``), so builds and tests never launch a provider and
never touch the network::

    {"recording": 1, "provider": "registry.opentofu.org/hashicorp/random",
     "version": "3.6.3", "licence": "MPL-2.0", "protocol": 5,
     "GetProviderSchema": {…}, "GetMetadata": {…} | null,
     "GetResourceIdentitySchemas": {…} | null}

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
           "schemas_from_recording", "strip_optional", "tf_overlays", "write_recording"]

RECORDING_VERSION = 1
_ANSWERS = (("schema", "GetProviderSchema"), ("metadata", "GetMetadata"),
            ("identity", "GetResourceIdentitySchemas"))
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
    return ProviderSchemas(protocol, parts["schema"], parts["metadata"], parts["identity"])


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


def fetch(command: Sequence[str], *, timeout: float = 60.0) -> ProviderSchemas:
    """Launch a plain provider (no AutoMTLS: Go providers, 05), ask its three
    schema answers, stop it."""
    from buldoz_engine.environment import provider_env
    from buldoz_engine.plain import fetch_schemas
    from buldoz_provider.goplugin import launch

    socket_dir = tempfile.mkdtemp(prefix="bdz-registry-")
    os.chmod(socket_dir, 0o700)
    try:
        client = launch(list(command), env=provider_env(), auto_mtls=False, versions=(5, 6),
                        socket_dir=socket_dir, timeout=timeout)
        try:
            schemas, _ = fetch_schemas(client, timeout)
        finally:
            client.shutdown()
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)
    return schemas


def notice(doc: Mapping[str, Any]) -> str:
    """The licence notice a bundle generated from this recording carries."""
    text = (f"Generated layer from the schema of {doc.get('provider')} {doc.get('version')} "
            f"(tfplugin GetProviderSchema): attribute names, types and descriptions are the provider's "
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
