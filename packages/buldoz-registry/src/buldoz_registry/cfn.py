"""CloudFormation resource schema → `generated` layer overlay (11 § Layers).

``cfn_overlay(doc, ns="aws")`` turns one CloudFormation resource provider
schema (``aws-sqs-queue.json`` from the public ``CloudformationSchema.zip``)
into an overlay document for the ``generated`` layer: a complete, valid
entry built only from what the upstream schema says. Whatever needs a human
(ownership idempotency, collections, composites, normalizers, observe
selectors beyond the obvious, ``location: global``) is left to the
``curated`` layer, which overrides generated fields with ``override.base``
so that an upstream change is noticed.

Mapping (02 § Type entry):

==============================  ===============================================
CloudFormation                  entry
==============================  ===============================================
``typeName``                    ``type`` = ``<ns>:<typeName>``
``properties``, ``definitions``  ``schema`` reduced to the entry's JSON Schema
                                subset (unknown keywords dropped,
                                ``patternProperties`` maps → ``additionalProperties``)
``default`` anywhere            moved to ``properties[<pointer>].default``
``primaryIdentifier``           ``identity.primary``; ``assigned: derived``
                                (and ``natural_key`` = primary) when no primary
                                path is read-only, else ``provider``;
                                ``location: regional``
``createOnly/readOnly/writeOnlyProperties``  ``create_only``/``read_only``/``write_only``
``tagging``                     ``ownership``: ``tags`` strategy (``list_kv`` for
                                a list, ``map`` for an object), ``tag_on_create``
                                from ``tagOnCreate``, ``tag_api: separate`` when
                                tagging lists permissions, ``idempotency: none``;
                                not taggable → ``state_only``
``handlers``                    ``api_calls`` (``create``, ``read``, ``delete``,
                                ``observe`` = list, ``update:all`` = update) and
                                ``observe`` (``bulk`` iff a list handler;
                                selectors ``by_ids`` + ``by_owner`` when taggable
                                and listable, ``tag_filter: client``)
==============================  ===============================================

Upstream paths that do not resolve in the schema, and read-only paths also
listed as create-only or write-only, are dropped and reported in
``notes`` so the importer never produces an entry the build rejects.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from pathlib import Path as FsPath
from typing import Any

from .paths import pointer, schema_node, schema_paths

__all__ = ["cfn_overlay", "load_cfn_dir"]

_KEEP = ("type", "enum", "pattern", "minLength", "maxLength", "minimum", "maximum", "minItems", "maxItems",
         "uniqueItems", "properties", "required", "additionalProperties", "items", "$ref", "format")
_TYPES = {"string", "integer", "number", "boolean", "object", "array"}


def _clean(node: Any) -> dict[str, Any]:
    """Reduce one property schema to registry-entry.schema.json's prop_schema."""
    if not isinstance(node, Mapping):
        return {}
    out: dict[str, Any] = {}
    for key in _KEEP:
        if key not in node:
            continue
        value = node[key]
        if key == "type":
            types = [value] if isinstance(value, str) else [t for t in value if isinstance(t, str)]
            types = sorted({t for t in types if t in _TYPES}, key=types.index)
            if not types:
                continue
            out["type"] = types[0] if len(types) == 1 else types
        elif key == "properties":
            if isinstance(value, Mapping):
                out["properties"] = {k: _clean(v) for k, v in value.items()}
        elif key == "items":
            if isinstance(value, Mapping):
                out["items"] = _clean(value)
        elif key == "additionalProperties":
            out[key] = value if isinstance(value, bool) else _clean(value)
        elif key == "required":
            if isinstance(value, list):
                out[key] = list(dict.fromkeys(v for v in value if isinstance(v, str)))
        elif key in ("minimum", "maximum"):
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                out[key] = value
        elif key in ("minLength", "maxLength", "minItems", "maxItems"):
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                out[key] = value
        elif key == "uniqueItems":
            if isinstance(value, bool):
                out[key] = value
        elif key == "enum":
            if isinstance(value, list) and value:
                out[key] = list(value)
        elif key == "$ref":
            if isinstance(value, str) and value.startswith("#/definitions/"):
                out[key] = value
        elif isinstance(value, str):  # pattern, format
            out[key] = value
    pattern_props = node.get("patternProperties")
    if isinstance(pattern_props, Mapping) and pattern_props and not isinstance(out.get("additionalProperties"), dict):
        # a map (tags as {k: v}, attributes): keys are free, values follow the first pattern's schema
        out["additionalProperties"] = _clean(next(iter(pattern_props.values())))
    return out


def _paths(raw: list[str] | None, schema: Mapping[str, Any], notes: list[str], what: str) -> list[list[str]]:
    out: list[list[str]] = []
    for text in raw or []:
        if not text.startswith("/properties/"):
            notes.append(f"{what}: {text} is not a property path, dropped")
            continue
        path = tuple(text[len("/properties/"):].split("/"))
        if schema_node(schema, path) is None:
            notes.append(f"{what}: {text} does not resolve in the schema, dropped")
            continue
        if list(path) not in out:
            out.append(list(path))
    return out


def _main_operation(perms: list[str], short: str, shapes: tuple[str, ...]) -> str:
    """The handler permission that is the type's own call (``ec2:DescribeVpcs``
    for ``AWS::EC2::VPC``), else one naming the type, else the first."""
    actions = {p.split(":", 1)[-1].lower(): p for p in perms}
    for shape in shapes:
        hit = actions.get(shape.format(short).lower())
        if hit:
            return hit
    named = [p for p in perms if short.lower() in p.lower()]
    return (named or perms)[0]


def cfn_overlay(doc: Mapping[str, Any], *, ns: str = "aws") -> tuple[dict[str, Any], list[str]]:
    """(overlay document for the generated layer, notes about dropped data)."""
    notes: list[str] = []
    raw_schema = {
        "type": "object",
        "properties": copy.deepcopy(doc.get("properties") or {}),
        "definitions": copy.deepcopy(doc.get("definitions") or {}),
    }

    # defaults, read before the schema is reduced (02: moved to properties.<path>.default)
    defaults: dict[str, Any] = {}
    for path in schema_paths(raw_schema):
        node = schema_node(raw_schema, path)
        if isinstance(node, Mapping) and "default" in node:
            defaults[pointer(path)] = copy.deepcopy(node["default"])

    schema: dict[str, Any] = {"type": "object", "properties": {k: _clean(v) for k, v in raw_schema["properties"].items()}}
    if isinstance(doc.get("required"), list) and doc["required"]:
        schema["required"] = list(dict.fromkeys(doc["required"]))
    if isinstance(doc.get("additionalProperties"), bool):
        schema["additionalProperties"] = doc["additionalProperties"]
    definitions = {}
    for name, node in raw_schema["definitions"].items():
        if name.replace("_", "a").isalnum():
            definitions[name] = _clean(node)
        else:
            notes.append(f"definition {name!r} has a name the entry schema does not allow, dropped")
    if definitions:
        schema["definitions"] = definitions

    read_only = _paths(doc.get("readOnlyProperties"), schema, notes, "readOnlyProperties")
    create_only = [p for p in _paths(doc.get("createOnlyProperties"), schema, notes, "createOnlyProperties")
                   if p not in read_only]
    write_only = [p for p in _paths(doc.get("writeOnlyProperties"), schema, notes, "writeOnlyProperties")
                  if p not in read_only]
    for kind, raw in (("createOnlyProperties", doc.get("createOnlyProperties")),
                      ("writeOnlyProperties", doc.get("writeOnlyProperties"))):
        for text in raw or []:
            if text.startswith("/properties/") and text[len("/properties/"):].split("/") in read_only:
                notes.append(f"{kind}: {text} is also read-only, kept as read-only only")
    primary = _paths(doc.get("primaryIdentifier"), schema, notes, "primaryIdentifier")
    if not primary:
        raise ValueError(f"{doc.get('typeName')}: no usable primaryIdentifier")

    identity: dict[str, Any] = {"primary": primary, "location": "regional"}
    if any(p in read_only for p in primary):
        identity["assigned"] = "provider"
    else:
        identity["assigned"] = "derived"
        identity["natural_key"] = [list(p) for p in primary]

    handlers = doc.get("handlers") or {}

    def perms(name: str) -> list[str]:
        return list(dict.fromkeys((handlers.get(name) or {}).get("permissions") or []))

    tagging = doc.get("tagging") or {}
    tag_text = tagging.get("tagProperty") or ("/properties/Tags" if "Tags" in schema["properties"] else None)
    taggable = bool(tagging.get("taggable", False)) and tag_text and tag_text.startswith("/properties/")
    if taggable:
        tag_path = tag_text[len("/properties/"):].split("/")
        tag_node = schema_node(schema, tuple(tag_path)) or {}
        fmt = "map" if tag_node.get("type") == "object" else "list_kv"
        ownership: dict[str, Any] = {
            "strategy": "tags", "tag_property": tag_path, "tag_format": fmt,
            "tag_on_create": bool(tagging.get("tagOnCreate", True)),
            "tag_api": "separate" if tagging.get("permissions") else "inline",
            "idempotency": "none",
        }
    else:
        ownership = {"strategy": "state_only", "idempotency": "none"}

    listable = "list" in handlers
    selectors = ["by_ids"] + (["by_owner"] if taggable and listable else [])
    observe: dict[str, Any] = {"bulk": listable, "selectors": selectors,
                               "tag_filter": "client" if "by_owner" in selectors else "none"}
    short = str(doc["typeName"]).split("::")[-1]
    if perms("list"):
        observe["list_operation"] = _main_operation(perms("list"), short, ("Describe{}s", "List{}s", "Describe{}"))
    if perms("read"):
        observe["read_operation"] = _main_operation(perms("read"), short, ("Get{}", "Describe{}s", "Describe{}"))

    api_calls = {key: perms(handler) for key, handler in
                 (("create", "create"), ("read", "read"), ("update:all", "update"), ("delete", "delete"),
                  ("observe", "list")) if perms(handler)}

    overlay: dict[str, Any] = {"type": f"{ns}:{doc['typeName']}", "entry_version": "0.1"}
    if isinstance(doc.get("description"), str):
        overlay["description"] = doc["description"]
    overlay["schema"] = schema
    if create_only:
        overlay["create_only"] = create_only
    if read_only:
        overlay["read_only"] = read_only
    if write_only:
        overlay["write_only"] = write_only
    overlay["identity"] = identity
    overlay["ownership"] = ownership
    overlay["observe"] = observe
    if api_calls:
        overlay["api_calls"] = api_calls
    if defaults:
        overlay["properties"] = {ptr: {"default": value} for ptr, value in defaults.items()}
    return overlay, notes


def load_cfn_dir(directory: str | FsPath, *, ns: str = "aws") -> list[tuple[dict[str, Any], str, list[str]]]:
    """Every ``*.json`` CloudFormation schema of ``directory`` (sorted by
    file name; ``SOURCES.json`` skipped) → [(overlay, source, notes)]."""
    out = []
    root = FsPath(directory)
    for file in sorted(root.glob("*.json")):
        if file.name == "SOURCES.json":
            continue
        doc = json.loads(file.read_text("utf-8"))
        overlay, notes = cfn_overlay(doc, ns=ns)
        out.append((overlay, f"{root.name}/{file.name}", notes))
    return out
