"""The semantic rules of registry-entry.schema.json (its top-level
description), checked by the build on merged entries that already pass the
JSON schema. Each finding is a ``Diagnostic`` with a ``registry.build.*``
code (listed on ``BuildError``)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from buldoz_core import Diagnostic, canonicalize

from .methods import method_kind, method_names
from .paths import parse_pointer, schema_node

__all__ = ["check_entries"]


def _exists(schema: Mapping[str, Any], path: list[Any] | tuple[Any, ...]) -> bool:
    return schema_node(schema, tuple(path)) is not None


def _paths_of(entry: Mapping[str, Any]) -> list[tuple[str, list[Any]]]:
    """(where, path) of every path value in the entry that must exist in the schema."""
    out: list[tuple[str, list[Any]]] = []
    for key in ("create_only", "read_only", "write_only"):
        out += [(key, p) for p in entry.get(key) or []]
    ident = entry.get("identity") or {}
    out += [("identity.primary", p) for p in ident.get("primary") or []]
    out += [("identity.natural_key", p) for p in ident.get("natural_key") or []]
    own = entry.get("ownership") or {}
    if own.get("tag_property"):
        out.append(("ownership.tag_property", own["tag_property"]))
    if own.get("marker_property"):
        out.append(("ownership.marker_property", own["marker_property"]))
    if (own.get("parent") or {}).get("ref_property"):
        out.append(("ownership.parent.ref_property", own["parent"]["ref_property"]))
    for step in (entry.get("composite") or {}).get("steps") or []:
        out += [(f"composite.{step.get('name')}.covers", p) for p in step.get("covers") or []]
    for key in entry.get("properties") or {}:
        out.append((f"properties {key}", list(parse_pointer(key))))
    for key in entry.get("derive") or {}:
        out.append((f"derive {key}", [key]))
    return out


def _check_entry(entry: Mapping[str, Any], diags: list[Diagnostic]) -> None:
    type_name = entry["type"]
    schema = entry.get("schema") or {}

    def bad(code: str, message: str, *path: Any) -> None:
        diags.append(Diagnostic(code, f"{type_name}: {message}", (type_name, *path)))

    # (1) every path refers to a property or attribute of the schema
    for where, path in _paths_of(entry):
        if not _exists(schema, path):
            bad("registry.build.unknown_path", f"{where}: {path} is not a property or attribute of the schema")

    # (2) read_only disjoint from create_only / write_only
    read_only = [list(p) for p in entry.get("read_only") or []]
    for key in ("create_only", "write_only"):
        for p in entry.get(key) or []:
            if list(p) in read_only:
                bad("registry.build.read_only_overlap", f"{p} is both read_only and {key}", key)

    # (3) composite: every non-read-only top-level property covered exactly once
    composite = entry.get("composite")
    if composite:
        counts: dict[str, list[str]] = {}
        for step in composite.get("steps") or []:
            for p in step.get("covers") or []:
                counts.setdefault(str(p[0]), []).append(step.get("name"))
        read_only_top = {str(p[0]) for p in read_only if len(p) == 1}
        for prop in (schema.get("properties") or {}):
            if prop in read_only_top:
                continue
            steps = counts.get(prop, [])
            if len(steps) != 1:
                bad("registry.build.composite_coverage",
                    f"{prop} is covered by {len(steps)} composite steps ({', '.join(map(str, steps)) or 'none'})",
                    "composite")

    # (5) natural keys
    own = entry.get("ownership") or {}
    natural = (entry.get("identity") or {}).get("natural_key")
    if own.get("strategy") == "natural_key" and not natural:
        bad("registry.build.natural_key_missing", "ownership strategy natural_key needs identity.natural_key")
    if own.get("idempotency") == "natural_key" and not natural:
        bad("registry.build.natural_key_missing", "ownership idempotency natural_key needs identity.natural_key")

    # (6) autoname: at most one, on a natural-key or create-only property
    autonamed = [k for k, m in (entry.get("properties") or {}).items() if "autoname" in m]
    if len(autonamed) > 1:
        bad("registry.build.autoname", f"several autonamed properties: {', '.join(autonamed)}")
    allowed = [list(p) for p in (natural or [])] + [list(p) for p in entry.get("create_only") or []]
    for key in autonamed:
        if list(parse_pointer(key)) not in allowed:
            bad("registry.build.autoname", f"autonamed {key} is neither in identity.natural_key nor create_only",
                "properties", key)

    # (8) derive keys are read_only attributes
    for key in entry.get("derive") or {}:
        if [key] not in read_only:
            bad("registry.build.derive_not_read_only", f"derive {key} is not a read_only attribute", "derive", key)

    # (9) no two sibling paths with the same snake_case name
    siblings: dict[tuple[tuple[str, ...], str], str] = {}
    for key, name in (entry.get("names") or {}).items():
        parent = tuple(parse_pointer(key)[:-1])
        other = siblings.get((parent, name))
        if other is not None:
            bad("registry.build.name_collision", f"{other} and {key} both map to {name!r}", "names", key)
        siblings[(parent, name)] = key

    # (10) front-end methods: each on a path that can have one, no two with one name, none named like a property
    methods = entry.get("methods") or {}
    for key in methods:
        if method_kind(entry, key) is None:
            bad("registry.build.unknown_method", f"methods lists {key}, which cannot have a front-end method",
                "methods", key)
    top = {name for key, name in (entry.get("names") or {}).items() if key.count("/") == 1}
    for name, keys in method_names(entry, methods).items():
        if len(keys) > 1:
            bad("registry.build.method_collision", f"{' and '.join(keys)} both get the method {name}()", "methods", keys[-1])
        if name in top:
            bad("registry.build.method_collision", f"the method {name}() of {keys[0]} is also a property name",
                "methods", keys[0])


def _check_collections(entries: Mapping[str, Mapping[str, Any]], ns: str, diags: list[Diagnostic]) -> None:
    """(4) a collection's child declares parent_exclusive with this parent iff mode is exclusive."""
    for type_name, entry in entries.items():
        for name, coll in (entry.get("collections") or {}).items():
            child_type = coll.get("child")
            child = entries.get(child_type)
            where = (type_name, "collections", name)
            if child is None:
                if str(child_type).startswith(f"{ns}:"):
                    diags.append(Diagnostic("registry.build.collection_mismatch",
                                            f"{type_name}: collection {name} child {child_type} is not in the bundle",
                                            where))
                continue
            own = child.get("ownership") or {}
            is_exclusive_child = own.get("strategy") == "parent_exclusive" and \
                (own.get("parent") or {}).get("type") == type_name
            if (coll.get("mode") == "exclusive") != is_exclusive_child:
                diags.append(Diagnostic(
                    "registry.build.collection_mismatch",
                    f"{type_name}: collection {name} is {coll.get('mode')} but {child_type} "
                    f"{'is' if is_exclusive_child else 'is not'} parent_exclusive under it", where))
            if not _exists(child.get("schema") or {}, coll.get("parent_property") or []):
                diags.append(Diagnostic("registry.build.unknown_path",
                                        f"{type_name}: collection {name} parent_property "
                                        f"{coll.get('parent_property')} is not a property of {child_type}", where))
        own = entry.get("ownership") or {}
        if own.get("strategy") == "parent_exclusive":
            parent_type = (own.get("parent") or {}).get("type")
            parent = entries.get(parent_type)
            if parent is not None and not any(
                c.get("child") == type_name and c.get("mode") == "exclusive"
                for c in (parent.get("collections") or {}).values()
            ):
                diags.append(Diagnostic(
                    "registry.build.collection_mismatch",
                    f"{type_name}: parent_exclusive under {parent_type}, which declares no exclusive collection of it",
                    (type_name, "ownership")))


def _check_normalizers(entries: Mapping[str, Mapping[str, Any]], vectors: Mapping[str, Any],
                       check_vectors: bool, diags: list[Diagnostic]) -> None:
    """(7) every normalizer ref exists in the engine catalog and has vectors in the bundle."""
    from buldoz_engine.normalize import CATALOG, NormalizerError, apply

    cel_vectors = [v for v in vectors.get("cel", []) if isinstance(v, Mapping)]
    checked: set[str] = set()
    for type_name, entry in entries.items():
        for key, meta in (entry.get("properties") or {}).items():
            for ref in meta.get("normalize") or []:
                where = (type_name, "properties", key, "normalize")
                if isinstance(ref, str):
                    if ref not in CATALOG:
                        diags.append(Diagnostic("registry.build.unknown_normalizer",
                                                f"{type_name} {key}: {ref} is not in the engine catalog", where))
                        continue
                    if not vectors.get(ref):
                        diags.append(Diagnostic("registry.build.missing_vectors",
                                                f"{type_name} {key}: no test vectors for {ref}", where))
                elif not any(canonicalize(v.get("ref")) == canonicalize(ref) for v in cel_vectors):
                    diags.append(Diagnostic("registry.build.missing_vectors",
                                            f"{type_name} {key}: no test vectors for cel {ref.get('cel')!r}", where))
    if not check_vectors:
        return
    for ref, items in vectors.items():
        for i, vector in enumerate(items):
            if not isinstance(vector, Mapping):
                continue
            use = vector.get("ref") if ref == "cel" else ref
            label = f"{ref}[{i}]"
            if label in checked or (isinstance(use, str) and use not in CATALOG):
                continue
            checked.add(label)
            try:
                got = apply(use, vector.get("input"), vector.get("args"), vector.get("ctx"))
            except NormalizerError as exc:
                diags.append(Diagnostic("registry.build.vector_failed", f"vector {label}: {exc}", ("vectors", ref, i)))
                continue
            if canonicalize(got) != canonicalize(vector.get("output")):
                diags.append(Diagnostic("registry.build.vector_failed",
                                        f"vector {label}: got {got!r}, expected {vector.get('output')!r}",
                                        ("vectors", ref, i)))


def check_entries(entries: Mapping[str, Mapping[str, Any]], *, ns: str, vectors: Mapping[str, Any],
                  check_vectors: bool = True) -> list[Diagnostic]:
    diags: list[Diagnostic] = []
    for entry in entries.values():
        _check_entry(entry, diags)
    _check_collections(entries, ns, diags)
    _check_normalizers(entries, vectors, check_vectors, diags)
    return diags
