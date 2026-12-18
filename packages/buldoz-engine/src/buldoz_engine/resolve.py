"""Resolve: the "Registry" validation layer of the IR and type pinning
(docs/specs/m0/01-ir.md § Validation layers, § Type ref).

``resolve(ir, registries)`` takes an IR that passed the Shape and Graph
layers (``buldoz_core.ir.validate_ir``) and the opened registry bundles by
namespace, and returns ``(resolved_ir, diagnostics)``. The resolved IR is a
copy whose node types are **fully pinned** (the plan is computed on it).

Pinning (01 § Type ref): a ref that is a key of the bundle's index is
pinned to itself. An unversioned ref ``ns:Name`` with no such key resolves
to ``ns:Name@<v>`` when the bundle holds exactly one versioned key for it, or
to ``manifest.defaults["ns:Name"]`` when it holds several; otherwise it is an
error. Bundles whose types are unversioned (the fake bundle, AWS) pin every
ref to itself; the pinned registry revision is the IR's ``registries`` root.

Diagnostic codes (stable):

=========================  ==================================================
ir.registry_missing        no bundle for the type's namespace
ir.registry_root_mismatch  IR ``registries[ns]`` differs from the bundle root
ir.registry_invalid        the bundle refused the type entry (hash, schema)
ir.unknown_type            type not in the pinned registry
ir.type_version_ambiguous  unversioned ref, several versions, no default
ir.unknown_property        property not in the type's schema
ir.read_only_property      a read-only attribute is set by the program
ir.required_missing        a required property is absent (and not autonamed)
ir.ref_path_invalid        ref path not a property/attribute of the target
ir.ref_path_empty          a ref with ``path: []`` (◆ DX audit E6): it named the
                           whole attribute map, never a value a property takes
ir.property_path_invalid   lifecycle/sinks/sensitive path not a property
ir.create_only_ignored     a create-only property is behind ignore_changes
ir.cel_invalid             a ``cel`` value does not compile
=========================  ==================================================
"""

from __future__ import annotations

import copy
from collections.abc import Iterator, Mapping
from typing import Any

from buldoz_core import Diagnostic
from buldoz_core.registry import Bundle, RegistryError

from .cel import CelError, check

__all__ = ["pin_type", "resolve"]

Path = tuple[str | int, ...]


def pin_type(type_ref: str, bundle: Bundle) -> tuple[str | None, str | None]:
    """(pinned key, error code) for a type ref in a bundle."""
    if type_ref in bundle:
        return type_ref, None
    if "@" in type_ref:
        return None, "ir.unknown_type"
    candidates = [t for t in bundle.types() if t.startswith(type_ref + "@")]
    if len(candidates) == 1:
        return candidates[0], None
    if not candidates:
        return None, "ir.unknown_type"
    default = bundle.manifest.get("defaults", {}).get(type_ref)
    if default in candidates:
        return default, None
    return None, "ir.type_version_ambiguous"


def resolve(ir: Mapping[str, Any], registries: Mapping[str, Bundle]) -> tuple[dict[str, Any], list[Diagnostic]]:
    resolved = copy.deepcopy(dict(ir))
    diags: list[Diagnostic] = []
    nodes = resolved.get("resources", [])
    entries: dict[str, dict[str, Any]] = {}  # address -> entry

    # 1. pin types, load entries
    for i, node in enumerate(nodes):
        origin = node.get("origin")
        ns = node["type"].split(":", 1)[0]
        bundle = registries.get(ns)
        at = ("resources", i, "type")
        if bundle is None:
            diags.append(Diagnostic("ir.registry_missing", f"no registry bundle for namespace {ns!r}", at, origin))
            continue
        pinned_root = resolved.get("registries", {}).get(ns)
        if pinned_root != bundle.root:
            diags.append(
                Diagnostic(
                    "ir.registry_root_mismatch",
                    f"IR pins {ns} registry {pinned_root}, the opened bundle is {bundle.root}",
                    ("registries", ns),
                    origin,
                )
            )
        pinned, code = pin_type(node["type"], bundle)
        if code:
            diags.append(Diagnostic(code, f"type {node['type']!r} in registry {ns}@{bundle.version}", at, origin))
            continue
        try:
            entries[node["address"]] = bundle.entry(pinned)
        except RegistryError as exc:
            diags.append(Diagnostic("ir.registry_invalid", str(exc), at, origin))
            continue
        node["type"] = pinned

    # 2. per-node registry checks
    for i, node in enumerate(nodes):
        entry = entries.get(node["address"])
        if entry is None:
            continue
        diags.extend(_check_node(i, node, entry))

    # 3. ref paths against their targets
    for i, node in enumerate(nodes):
        for path, ref in _refs(node.get("properties", {}), ("resources", i, "properties")):
            if not ref["path"]:
                continue  # ir.ref_path_empty, below
            target = entries.get(ref["address"])
            if target is None:
                continue
            if ref["path"] and not _schema_path_valid(target, list(ref["path"])):
                diags.append(
                    Diagnostic(
                        "ir.ref_path_invalid",
                        f"{ref['address']} ({target['type']}) has no attribute {list(ref['path'])}",
                        path,
                        node.get("origin"),
                    )
                )

    # 4. ◆ (review of 12-18, DX audit E6) no ref names a whole resource: the
    # identifier is a ref to its primary identifier path (12 § A4)
    scopes: list[tuple[Any, Path, Any]] = [(resolved.get("outputs") or {}, ("outputs",), None)]
    for i, node in enumerate(nodes):
        scopes.append((node.get("properties", {}), ("resources", i, "properties"), node.get("origin")))
        scopes.append((node.get("lifecycle", {}), ("resources", i, "lifecycle"), node.get("origin")))
    for value, at, origin in scopes:
        for path, ref in _refs(value, at):
            if not ref.get("path"):
                diags.append(Diagnostic(
                    "ir.ref_path_empty",
                    f"ref to {ref['address']} has an empty path: name an attribute (the identifier is "
                    "its primary identifier path)", path, origin))
    return resolved, diags


def _check_node(i: int, node: Mapping[str, Any], entry: Mapping[str, Any]) -> Iterator[Diagnostic]:
    origin = node.get("origin")
    schema = entry["schema"]
    known = set(schema.get("properties", {}))
    read_only = {p[0] for p in entry.get("read_only", []) if p}
    meta = entry.get("properties", {})
    base: Path = ("resources", i)

    props = node.get("properties", {})
    for name in props:
        if name not in known:
            yield Diagnostic(
                "ir.unknown_property", f"{entry['type']} has no property {name!r}", base + ("properties", name), origin
            )
        elif name in read_only:
            yield Diagnostic(
                "ir.read_only_property",
                f"{name!r} is a read-only attribute of {entry['type']}; it cannot be set",
                base + ("properties", name),
                origin,
            )
    for name in schema.get("required", []):
        if name in read_only or name in props:
            continue
        if "autoname" in meta.get("/" + name, {}):
            continue  # the front-end omits it only to emit an autoname; absent = missing
        yield Diagnostic(
            "ir.required_missing", f"{entry['type']} requires {name!r}", base + ("properties",), origin
        )

    lifecycle = node.get("lifecycle", {})
    for key in ("ignore_changes", "replace_on_paths"):
        paths = lifecycle.get(key, [])
        if paths == "all":
            continue
        for j, p in enumerate(paths):
            if not _schema_path_valid(entry, list(p)):
                yield Diagnostic(
                    "ir.property_path_invalid",
                    f"{key}: {list(p)} is not a property of {entry['type']}",
                    base + ("lifecycle", key, j),
                    origin,
                )
    for j, p in enumerate(node.get("sensitive_paths", [])):
        if not _schema_path_valid(entry, list(p)):
            yield Diagnostic(
                "ir.property_path_invalid", f"sensitive_paths: {list(p)} is not an attribute", base + ("sensitive_paths", j), origin
            )
    for attr in node.get("sinks", {}):
        if not _schema_path_valid(entry, attr.split(".")):
            yield Diagnostic(
                "ir.property_path_invalid", f"sinks: {attr!r} is not an attribute", base + ("sinks", attr), origin
            )

    ignored = lifecycle.get("ignore_changes", [])
    for create_only in entry.get("create_only", []):
        hit = ignored == "all" or any(_prefix_related(list(p), list(create_only)) for p in ignored)
        if hit:
            yield Diagnostic(
                "ir.create_only_ignored",
                f"create-only {list(create_only)} cannot be behind ignore_changes (a change must replace)",
                base + ("lifecycle", "ignore_changes"),
                origin,
            )

    for path, value in _cel_values(props, base + ("properties",)):
        try:
            check(value["src"], list(value.get("env", {})))
        except CelError as exc:
            yield Diagnostic("ir.cel_invalid", str(exc), path, origin)


def _prefix_related(a: list[Any], b: list[Any]) -> bool:
    n = min(len(a), len(b))
    return a[:n] == b[:n]


def _schema_path_valid(entry: Mapping[str, Any], path: list[Any]) -> bool:
    """Is ``path`` a property or attribute of the entry's schema? Free-form
    objects/arrays (no declared properties/items) accept any rest of path."""
    schema = entry["schema"]
    root = schema
    node: Any = schema
    for segment in path:
        node = _deref(node, root)
        if isinstance(segment, int) or (isinstance(segment, str) and segment == "*"):
            items = node.get("items") if isinstance(node, Mapping) else None
            if items is None:
                return _free_form(node)
            node = items
            continue
        properties = node.get("properties") if isinstance(node, Mapping) else None
        if properties is None:
            return _free_form(node)
        if segment not in properties:
            return False
        node = properties[segment]
    return True


def _free_form(node: Any) -> bool:
    if not isinstance(node, Mapping):
        return True
    t = node.get("type")
    return t in (None, "object", "array") or (isinstance(t, list) and ("object" in t or "array" in t))


def _deref(node: Any, root: Mapping[str, Any]) -> Any:
    while isinstance(node, Mapping) and "$ref" in node:
        ref = node["$ref"]
        if not ref.startswith("#/"):
            return {}
        target: Any = root
        for part in ref[2:].split("/"):
            target = target.get(part, {}) if isinstance(target, Mapping) else {}
        node = target
    return node


def _refs(value: Any, path: Path) -> Iterator[tuple[Path, Mapping[str, Any]]]:
    if isinstance(value, Mapping):
        tag = value.get("$t")
        if tag == "ref":
            yield path, value
            return
        if tag == "lit":
            return
        for k, v in value.items():
            yield from _refs(v, path + (k,))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _refs(v, path + (i,))


def _cel_values(value: Any, path: Path) -> Iterator[tuple[Path, Mapping[str, Any]]]:
    if isinstance(value, Mapping):
        tag = value.get("$t")
        if tag == "cel":
            yield path, value
        if tag == "lit":
            return
        for k, v in value.items():
            yield from _cel_values(v, path + (k,))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _cel_values(v, path + (i,))

