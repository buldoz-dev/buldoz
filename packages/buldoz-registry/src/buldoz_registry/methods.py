"""Front-end methods of compound properties (12 § A9, 11 § Front-end methods).

An entry's ``methods`` maps a JSON Pointer to a method *stem* (snake_case,
the Python spelling of ``names``):

- a top-level object property (declared ``properties``) gets
  ``set_<stem>``: its stem is the property's name (``/Encryption`` →
  ``encryption`` → ``set_encryption``);
- a list property (with ``items``) at the top level, or one level down in
  such an object, gets ``add_<stem>``: its stem is the singular of the
  path's names joined by ``_`` (``/CorsRules`` → ``cors_rule``,
  ``/LifecycleConfiguration/Rules`` → ``lifecycle_configuration_rule``).

Read-only paths and the ownership tag property get none. The build derives
every stem; a layer lists only the exceptions, keyed by pointer like
``names`` (``/LifecycleConfiguration/Rules: lifecycle_rule``), ``null``
removing a method. Derived methods whose names collide are left out (a
layer can name them); collisions after the layers are rule 10's build
error.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .paths import Path, parse_pointer, pointer, schema_node

__all__ = ["derive_methods", "method_kind", "method_names", "singular"]

_ES_ENDINGS = ("sses", "xes", "ches", "shes", "uses")
_KEEP_ENDINGS = ("ss", "us", "is")


def singular(name: str) -> str:
    """English singular of a snake_case list name, by rule: ``policies`` →
    ``policy``, ``addresses`` → ``address``, ``rules`` → ``rule``; ``ingress``,
    ``status`` and words not ending in ``s`` are kept. Irregular words are a
    layer's exception."""
    if name.endswith("ies") and len(name) > 3:
        return name[:-3] + "y"
    if name.endswith(_ES_ENDINGS):
        return name[:-2]
    if name.endswith("s") and not name.endswith(_KEEP_ENDINGS) and len(name) > 1:
        return name[:-1]
    return name


def _is_object(node: Mapping[str, Any] | None) -> bool:
    return isinstance(node, Mapping) and isinstance(node.get("properties"), Mapping) and bool(node["properties"])


def _is_list(node: Mapping[str, Any] | None) -> bool:
    return isinstance(node, Mapping) and isinstance(node.get("items"), Mapping)


def method_kind(entry: Mapping[str, Any], key: str) -> str | None:
    """``"set"``, ``"add"`` or None (no method can live at ``key``)."""
    path = parse_pointer(key)
    if not path or "*" in path or len(path) > 2:
        return None
    if [path[0]] in _excluded(entry) or list(path) in _read_only(entry):
        return None
    schema = entry.get("schema") or {}
    node = schema_node(schema, path)
    if len(path) == 1 and _is_object(node):
        return "set"
    if _is_list(node) and (len(path) == 1 or _is_object(schema_node(schema, path[:1]))):
        return "add"
    return None


def _read_only(entry: Mapping[str, Any]) -> list[list[Any]]:
    return [list(p) for p in entry.get("read_only") or []]


def _excluded(entry: Mapping[str, Any]) -> list[list[Any]]:
    tag = (entry.get("ownership") or {}).get("tag_property")
    return [*_read_only(entry), *([list(tag)] if tag and len(tag) == 1 else [])]


def _candidates(entry: Mapping[str, Any]) -> list[Path]:
    schema = entry.get("schema") or {}
    out: list[Path] = []
    for top in schema.get("properties") or {}:
        out.append((top,))
        node = schema_node(schema, (top,))
        if _is_object(node):
            out += [(top, sub) for sub in node["properties"]]
    return out


def method_names(entry: Mapping[str, Any], methods: Mapping[str, str]) -> dict[str, list[str]]:
    """Method name (``set_x`` / ``add_x``) → the pointers that would get it."""
    out: dict[str, list[str]] = {}
    for key, stem in methods.items():
        kind = method_kind(entry, key)
        if kind is not None:
            out.setdefault(f"{kind}_{stem}", []).append(key)
    return out


def derive_methods(entry: Mapping[str, Any]) -> dict[str, str]:
    """The derived ``methods`` of an entry (with ``names`` already derived),
    colliding derivations left out."""
    names: Mapping[str, str] = entry.get("names") or {}
    derived: dict[str, str] = {}
    for path in _candidates(entry):
        key = pointer(path)
        kind = method_kind(entry, key)
        if kind is None:
            continue
        parts = [names.get(pointer(path[: i + 1])) for i in range(len(path))]
        if not all(parts):
            continue
        derived[key] = parts[0] if kind == "set" else singular("_".join(parts))  # type: ignore[arg-type]
    top = {name for key, name in names.items() if key.count("/") == 1}
    clashes = {name for name, keys in method_names(entry, derived).items() if len(keys) > 1 or name in top}
    return {k: s for k, s in derived.items() if f"{method_kind(entry, k)}_{s}" not in clashes}
