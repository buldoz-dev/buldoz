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
                                a list, ``map`` for an object or a
                                ``patternProperties`` map), ``tag_on_create``
                                from ``tagOnCreate``, ``tag_api: separate`` when
                                tagging lists permissions, ``idempotency: none``;
                                not taggable, or tags nested deeper than a
                                top-level property → ``natural_key`` when the
                                identity is ``derived``, else ``state_only``
``handlers``                    ``api_calls`` (``create``, ``read``, ``delete``,
                                ``observe`` = list, ``update:all`` = update) and
                                ``observe`` (``bulk`` iff a list handler that
                                needs no parent property in its
                                ``handlerSchema``; selectors ``by_ids`` +
                                ``by_owner`` when taggable and bulk,
                                ``tag_filter: client``)
==============================  ===============================================

Upstream paths that do not resolve in the schema, and read-only paths also
listed as create-only or write-only, are dropped and reported in
``notes`` so the importer never produces an entry the build rejects.

Which schemas become entries (``provisionable``): only types with ``create``
and ``read`` handlers (no handlers = ``NON_PROVISIONABLE``; without a read
handler nothing can read the object back) and a top-level
``primaryIdentifier`` (pids, ``TypeSpec`` and the front-end key on top-level
properties). The others are *skipped* with a reason, never an error, so a
whole archive imports (``load_cfn_sources``: directories of schemas and the
public ``CloudformationSchema.zip`` itself, read in memory).
"""

from __future__ import annotations

import copy
import json
import zipfile
from collections.abc import Mapping
from pathlib import Path as FsPath
from typing import Any

from .paths import pointer, schema_node, schema_paths

__all__ = ["cfn_overlay", "load_cfn_dir", "load_cfn_sources", "provisionable"]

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


def _tag_format(node: Mapping[str, Any]) -> str | None:
    """``list_kv`` for a list of {Key, Value}, ``map`` for an object (a
    ``patternProperties`` map has no ``type`` upstream), else None."""
    kind = node.get("type")
    if kind == "array" or "items" in node:
        return "list_kv"
    if kind == "object" or isinstance(node.get("additionalProperties"), Mapping) or "properties" in node:
        return "map"
    return None


def provisionable(doc: Mapping[str, Any]) -> str | None:
    """None when the schema describes a type Cloud Control can provision and
    read back, else the reason it is skipped."""
    handlers = doc.get("handlers") or {}
    if not isinstance(handlers, Mapping) or "create" not in handlers:
        return "no create handler (non-provisionable)"
    if "read" not in handlers:
        return "no read handler"
    return None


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
    if any(len(p) != 1 for p in primary):
        raise ValueError(f"{doc.get('typeName')}: nested primaryIdentifier {primary} (identities key on "
                         "top-level properties)")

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
    taggable = bool(tagging.get("taggable", False)) and bool(tag_text) and tag_text.startswith("/properties/")
    fmt = None
    if taggable:
        tag_path = tag_text[len("/properties/"):].split("/")
        tag_node = schema_node(schema, tuple(tag_path)) or {}
        fmt = _tag_format(tag_node)
        if len(tag_path) != 1:  # TagSpecifications/*/Tags: engine, front-end and providers tag one property
            notes.append(f"tagging: tag property {tag_text} is not a top-level property, ownership without tags")
            taggable = False
        elif fmt is None:
            notes.append(f"tagging: tag property {tag_text} is neither a list nor a map, ownership without tags")
            taggable = False
    if taggable:
        ownership: dict[str, Any] = {
            "strategy": "tags", "tag_property": tag_path, "tag_format": fmt,
            "tag_on_create": bool(tagging.get("tagOnCreate", True)),
            "tag_api": "separate" if tagging.get("permissions") else "inline",
            "idempotency": "none",
        }
    elif identity["assigned"] == "derived":
        # the user names the object (primary = natural key): the stack owns it by that name (02)
        ownership = {"strategy": "natural_key", "idempotency": "none"}
    else:
        ownership = {"strategy": "state_only", "idempotency": "none"}

    listable = "list" in handlers
    needs = [str(r) for r in ((handlers.get("list") or {}).get("handlerSchema") or {}).get("required") or []]
    bulk = listable and not needs
    if listable and needs:
        notes.append(f"handlers.list needs {needs}: no bulk observe without a parent (by_ids only)")
    selectors = ["by_ids"] + (["by_owner"] if taggable and bulk else [])
    observe: dict[str, Any] = {"bulk": bulk, "selectors": selectors,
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
    file name; ``SOURCES.json`` skipped) → [(overlay, source, notes)].
    Non-provisionable schemas are left out (``load_cfn_sources`` reports them)."""
    return load_cfn_sources(directory, ns=ns)[0]


def _documents(source: FsPath) -> list[tuple[str, bytes]]:
    """(source name, bytes) of every schema of a directory or a zip archive
    (read in memory; member names must be flat ``*.json``)."""
    if source.is_dir():
        return [(f"{source.name}/{f.name}", f.read_bytes()) for f in sorted(source.glob("*.json"))
                if f.name != "SOURCES.json"]
    out = []
    with zipfile.ZipFile(source) as archive:
        for info in sorted(archive.infolist(), key=lambda i: i.filename):
            name = info.filename
            if info.is_dir() or not name.endswith(".json") or "/" in name or "\\" in name or name.startswith("."):
                raise ValueError(f"{source.name}: unexpected member {name!r} (flat *.json schemas expected)")
            out.append((f"{source.name}/{name}", archive.read(info)))
    return out


def load_cfn_sources(*sources: str | FsPath, ns: str = "aws") -> tuple[list[tuple[dict[str, Any], str, list[str]]],
                                                                        dict[str, str]]:
    """Schemas from directories and/or ``CloudformationSchema.zip`` archives,
    in priority order: a type found in an earlier source is not taken again
    from a later one (pinned per-file schemas before a fresh archive).

    Returns ([(overlay, source, notes)] sorted by type, {type: reason}) — the
    second item lists the schemas that were skipped (``provisionable``,
    unusable identity) instead of failing the import."""
    seen: dict[str, str] = {}
    out: list[tuple[dict[str, Any], str, list[str]]] = []
    skipped: dict[str, str] = {}
    for raw in sources:
        for name, data in _documents(FsPath(raw)):
            doc = json.loads(data)
            type_name = f"{ns}:{doc.get('typeName')}"
            if type_name in seen or type_name in skipped:
                continue
            reason = provisionable(doc)
            if reason is None:
                try:
                    overlay, notes = cfn_overlay(doc, ns=ns)
                except ValueError as exc:
                    reason = str(exc).split(": ", 1)[-1]
            if reason is not None:
                skipped[type_name] = reason
                continue
            seen[type_name] = name
            out.append((overlay, name, notes))
    out.sort(key=lambda item: item[0]["type"])
    return out, dict(sorted(skipped.items()))
