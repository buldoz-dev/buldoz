"""The Terraform map of a bundle (11 § Terraform map, tfmap.schema.json).

Authoring: one file per Terraform type (YAML or JSON), the file name being
the type (``aws_sqs_queue.yaml``); data sources under ``data/``
(``data/aws_vpc.yaml``); provider-level keys (``account_from``) in
``_provider.yaml`` at the top, a plain mapping written by hand. Each file holds a ``generated:`` part, rewritten
by a generator, and a ``curated:`` part, written by hand, which wins:

- per top-level key (``target``, ``ignore``, ``state_only``, ``import``,
  ``verified``: replaced whole);
- per Terraform attribute inside ``attrs``, ``refs`` and ``drop``;
- ``null`` in the curated part removes the generated key.

An entry is ``curated`` when its file has a curated part, else
``generated`` (its ``origin``). ``compile_tfmap`` merges the files into the
compiled document, validates every entry against the schema and checks the
semantic rules against the bundle's merged entries; ``generate_aliases``
writes the Terraform half of ``classic_aliases`` into those entries (rule
10); ``write_tfmap`` adds ``tfmap.json`` (JCS bytes) to a written bundle and
to its manifest's ``files``, outside the root hash.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import cache
from importlib import resources
from pathlib import Path as FsPath
from typing import Any

import yaml

from buldoz_core import Diagnostic, canonicalize
from buldoz_core.hashing import digest_bytes
from buldoz_core.schema import Validator

from .methods import method_kind
from .paths import pointer, schema_node

__all__ = ["TFMAP_FILE", "TFMAP_VERSION", "TfmapFile", "TfmapSource", "compile_tfmap", "generate_aliases",
           "load_tfmap", "merge_parts", "tfmap_from_docs", "tfmap_validator", "write_tfmap"]

TFMAP_VERSION = 1
TFMAP_FILE = "tfmap.json"
KINDS = ("types", "data_sources")
_PARTS = ("generated", "curated")
_PER_ATTR = ("attrs", "refs", "drop")  # merged per Terraform attribute
_PROVIDER_FILE = "_provider"  # provider-level keys
_HEADER_KEYS = ("account_from",)
_REF = re.compile(r"\$\$|\$\{([^}]*)\}|\$([A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_*][A-Za-z0-9_*-]*)*)")
_DIMENSION = {**dict.fromkeys(("ms", "s", "min", "h", "d"), "time"),
              **dict.fromkeys(("B", "KB", "MB", "GB", "TB", "KiB", "MiB", "GiB", "TiB"), "size")}


@cache
def tfmap_schema() -> dict[str, Any]:
    """Packaged copy of docs/specs/m0/tfmap.schema.json (kept identical by a test)."""
    return json.loads(resources.files("buldoz_registry").joinpath("schemas/tfmap.schema.json").read_text("utf-8"))


@cache
def tfmap_validator() -> Validator:
    return Validator(tfmap_schema())


@dataclass
class TfmapFile:
    kind: str  # "types" | "data_sources"
    name: str  # the Terraform type
    doc: Any  # {generated?, curated?}
    source: str  # path relative to the directory


@dataclass
class TfmapSource:
    provider: str  # Terraform registry namespace/type, e.g. hashicorp/aws
    files: list[TfmapFile] = field(default_factory=list)
    source: str = ""
    header: Any = None  # _provider.yaml: provider-level keys (account_from)


def load_tfmap(provider: str, directory: str | FsPath) -> TfmapSource:
    """The per-type files of ``directory`` (README and SOURCES files aside)."""
    root = FsPath(directory)
    files: list[TfmapFile] = []
    header: Any = None
    for file in sorted(root.rglob("*")):
        if not file.is_file() or file.suffix not in (".yaml", ".yml", ".json"):
            continue
        rel = file.relative_to(root).as_posix()
        if file.stem.upper().startswith(("README", "SOURCES")):
            continue
        text = file.read_text("utf-8")
        try:
            doc = json.loads(text) if file.suffix == ".json" else yaml.safe_load(text)
        except (ValueError, yaml.YAMLError) as exc:
            doc = {"__error__": str(exc)}
        if rel == f"{_PROVIDER_FILE}{file.suffix}":
            header = doc
            continue
        kind = "data_sources" if rel.startswith("data/") else "types"
        files.append(TfmapFile(kind, file.stem, doc, rel))
    return TfmapSource(provider, files, str(root), header)


def tfmap_from_docs(provider: str, docs: Iterable[tuple[str, str, Any]], header: Any = None) -> TfmapSource:
    """``docs`` = [(kind, Terraform type, {generated?, curated?})] (tests,
    generators); ``header``: the provider-level keys (``_provider.yaml``)."""
    return TfmapSource(provider, [TfmapFile(kind, name, copy.deepcopy(doc), f"{name}.yaml")
                                  for kind, name, doc in docs], "", copy.deepcopy(header))


def merge_parts(generated: Mapping[str, Any] | None, curated: Mapping[str, Any] | None) -> dict[str, Any]:
    """The entry the two parts give (the curated part wins, see the module docstring)."""
    out: dict[str, Any] = copy.deepcopy(dict(generated or {}))
    for key, value in (curated or {}).items():
        if value is None:
            out.pop(key, None)
        elif key in _PER_ATTR and isinstance(value, Mapping) and isinstance(out.get(key), Mapping):
            merged = dict(out[key])
            for attr, spec in value.items():
                if spec is None:
                    merged.pop(attr, None)
                else:
                    merged[attr] = copy.deepcopy(spec)
            out[key] = merged
        else:
            out[key] = copy.deepcopy(value)
    out["origin"] = "curated" if curated else "generated"
    return out


# --------------------------------------------------------------------------- checks


class _Checker:
    """The semantic rules of tfmap.schema.json against a bundle's entries."""

    def __init__(self, doc: Mapping[str, Any], entries: Mapping[str, Mapping[str, Any]]):
        self.doc = doc
        self.entries = entries
        self.out: list[tuple[str, str, tuple]] = []

    def fail(self, code: str, message: str, where: tuple) -> None:
        self.out.append((code, message, where))

    def known(self, type_ref: Any, where: tuple) -> bool:
        if type_ref in self.entries:
            return True
        self.fail("registry.build.tfmap_unknown_type", f"{type_ref} is not a type of the bundle", where)
        return False

    def path(self, type_ref: str, base: tuple, path: list[str], where: tuple) -> None:
        if schema_node(self.entries[type_ref]["schema"], (*base, *path)) is None:
            self.fail("registry.build.tfmap_unknown_path",
                      f"{pointer((*base, *path))} is not a property or attribute of {type_ref}", where)

    def templates(self, value: Any, self_type: str | None, where: tuple) -> None:
        """Rule 7: ``$self.<Attr>`` names a top-level property or attribute of the node's type."""
        if not isinstance(value, str):
            return
        for match in _REF.finditer(value):
            ref = match.group(1) or match.group(2)
            if not ref or not ref.startswith("self."):
                continue
            if self_type is None:
                self.fail("registry.build.tfmap_invalid", f"{ref!r}: no node for $self here", where)
                continue
            self.path(self_type, (), [ref.split(".")[1]], where)

    def props(self, props: Mapping[str, Any] | None, node_type: str, self_type: str | None, where: tuple) -> None:
        for prop, template in (props or {}).items():
            self.path(node_type, (), [prop], (*where, prop))
            self.templates(template, self_type, (*where, prop))

    def attrs(self, attrs: Mapping[str, Any] | None, node_type: str | None, base: tuple, where: tuple) -> None:
        for name, spec in (attrs or {}).items():
            at = (*where, "attrs", name)
            if "path" in spec and node_type is not None:
                self.path(node_type, base, spec["path"], at)
            if "unit" in spec and _DIMENSION[spec["unit"]["tf"]] != _DIMENSION[spec["unit"]["native"]]:
                self.fail("registry.build.tfmap_invalid", f"{name}: unit {spec['unit']['tf']} → "
                          f"{spec['unit']['native']} crosses dimensions", at)
            if spec.get("tags") and "path" not in spec and node_type is not None \
                    and not (self.entries[node_type].get("ownership") or {}).get("tag_property"):
                self.fail("registry.build.tfmap_invalid", f"{name}: {node_type} has no tag property", at)
            if spec.get("autoname_prefix") and node_type is not None and not any(
                    "autoname" in meta for meta in (self.entries[node_type].get("properties") or {}).values()):
                self.fail("registry.build.tfmap_autoname", f"{name}: {node_type} has no autonamed property", at)
            split = spec.get("split")
            if split and "tf" in split:
                if split["tf"] not in self.doc.get("types", {}):
                    self.fail("registry.build.tfmap_invalid", f"split: {split['tf']} has no entry in this map", at)
                for arg, template in split["args"].items():
                    self.templates(template, node_type, (*at, "split", "args", arg))
            elif split and self.known(split["type"], (*at, "split", "type")):
                self.props(split.get("props"), split["type"], node_type, (*at, "split", "props"))
                self.attrs(split.get("attrs"), split["type"], (), (*at, "split"))

    def node_type(self, entry: Mapping[str, Any], where: tuple) -> tuple[str | None, tuple]:
        """(the type of the node the entry's attributes land on, the base path within it)."""
        target = entry["target"]
        if "type" in target and "mechanism" not in target:
            return (target["type"] if self.known(target["type"], (*where, "target", "type")) else None), ()
        if "property" in target:
            parent = self.doc.get("types", {}).get(target["parent"])
            parent_type = (parent or {}).get("target", {}).get("type")
            if parent is None or "property" in parent["target"] or parent_type is None \
                    or "mechanism" in parent["target"]:
                self.fail("registry.build.tfmap_invalid", f"parent {target['parent']} is not an entry of this "
                          "map whose target is a type", (*where, "target", "parent"))
                return None, ()
            if parent_type not in self.entries:
                return None, ()  # reported on the parent's entry
            return parent_type, tuple(target["property"])
        if "mechanism" in target and "type" in target:
            return (target["type"] if self.known(target["type"], (*where, "target", "type")) else None), ()
        return None, ()

    def type_entry(self, name: str, entry: Mapping[str, Any]) -> None:
        where = ("types", name)
        target = entry["target"]
        node_type, base = self.node_type(entry, where)
        if node_type is not None and "property" in target:
            self.path(node_type, (), target["property"], (*where, "target", "property"))
            prop = schema_node(self.entries[node_type]["schema"], base)
            if "item" in target and not (isinstance(prop, Mapping) and prop.get("type") == "array"):
                self.fail("registry.build.tfmap_invalid", f"item: {pointer(base)} of {node_type} is not a list",
                          (*where, "target", "item"))
            if "method" in target:
                parent_entry = self.entries[node_type]
                key = pointer(base)
                stem = (parent_entry.get("methods") or {}).get(key)
                actual = f"{method_kind(parent_entry, key)}_{stem}" if stem else None
                if actual != target["method"]:
                    self.fail("registry.build.tfmap_method", f"method {target['method']}: {node_type} "
                              f"{key} has {actual or 'no front-end method'}", (*where, "target", "method"))
            self.templates(target.get("item"), node_type, (*where, "target", "item"))
        for i, extra in enumerate(target.get("extra") or []):
            at = (*where, "target", "extra", i)
            if self.known(extra["type"], (*at, "type")):
                self.props(extra["props"], extra["type"], node_type, (*at, "props"))
                if "import" in extra:
                    self.props(extra["import"]["identifier"], extra["type"], None, (*at, "import", "identifier"))
        self.attrs(entry.get("attrs"), node_type, base, where)
        seen: dict[str, str] = {}
        for part in ("attrs", "ignore", "drop", "state_only"):
            for attr in entry.get(part) or ():
                if attr in seen:
                    self.fail("registry.build.tfmap_invalid", f"{attr} is in both {seen[attr]} and {part}",
                              (*where, part, attr))
                seen.setdefault(attr, part)
        self.refs(entry.get("refs"), node_type, where)
        if "import" in entry and node_type is not None and "property" not in target:
            self.props(entry["import"]["identifier"], node_type, None, (*where, "import", "identifier"))

    def refs(self, refs: Mapping[str, Any] | None, node_type: str | None, where: tuple) -> None:
        for name, value in (refs or {}).items():
            if isinstance(value, list):
                if node_type is not None:
                    self.path(node_type, (), value, (*where, "refs", name))
            else:
                self.templates(value, node_type, (*where, "refs", name))

    def data_entry(self, name: str, entry: Mapping[str, Any]) -> None:
        where = ("data_sources", name)
        target = entry["target"]
        node_type = None
        if "type" in target and self.known(target["type"], (*where, "target", "type")):
            node_type = target["type"]
            self.props(target["by"], node_type, None, (*where, "target", "by"))
        self.refs(entry.get("refs"), node_type, where)


def compile_tfmap(source: TfmapSource, entries: Mapping[str, Mapping[str, Any]]) -> tuple[
        dict[str, Any], dict[tuple[str, str], list[Diagnostic]], list[Diagnostic]]:
    """(the compiled document, diagnostics per entry ``(kind, tf type)``,
    diagnostics of the map as a whole). An entry with diagnostics is still
    in the document; the caller fails the build or leaves it out."""
    whole: list[Diagnostic] = []
    per: dict[tuple[str, str], list[Diagnostic]] = {}
    doc: dict[str, Any] = {"tfmap_version": TFMAP_VERSION, "provider": source.provider, "types": {}}
    header_at = ("tfmap", f"{_PROVIDER_FILE}.yaml")
    if source.header is not None:
        if not isinstance(source.header, Mapping) or set(source.header) - set(_HEADER_KEYS):
            whole.append(Diagnostic("registry.build.tfmap_invalid", f"{_PROVIDER_FILE}.yaml: expected a mapping of "
                                    f"{', '.join(_HEADER_KEYS)}", header_at))
        else:
            doc.update(copy.deepcopy(dict(source.header)))
            account_from = source.header.get("account_from")
            fmt = account_from.get("format") if isinstance(account_from, Mapping) else None
            if isinstance(fmt, str):  # rule 11
                refs = [m.group(1) or m.group(2) for m in _REF.finditer(fmt) if m.group(0) != "$$"]
                if refs.count("account") != 1:
                    whole.append(Diagnostic("registry.build.tfmap_invalid", f"{_PROVIDER_FILE}.yaml: "
                                            "account_from.format must reference $account exactly once", header_at))
    data: dict[str, Any] = {}
    seen: dict[tuple[str, str], str] = {}
    for file in source.files:
        key = (file.kind, file.name)
        at = ("tfmap", file.source)
        diags = per.setdefault(key, [])
        if key in seen:
            whole.append(Diagnostic("registry.build.tfmap_invalid", f"{file.source}: {file.name} is also in "
                                    f"{seen[key]}", at))
            continue
        seen[key] = file.source
        doc_ = file.doc
        if not isinstance(doc_, Mapping) or not doc_ or set(doc_) - set(_PARTS) or any(
                doc_.get(p) is not None and not isinstance(doc_.get(p), Mapping) for p in _PARTS):
            detail = doc_.get("__error__") if isinstance(doc_, Mapping) and "__error__" in doc_ else \
                "expected a mapping with generated: and/or curated: mappings"
            diags.append(Diagnostic("registry.build.tfmap_invalid", f"{file.source}: {detail}", at))
            continue
        (doc["types"] if file.kind == "types" else data)[file.name] = merge_parts(doc_.get("generated"),
                                                                                doc_.get("curated"))
    if data:
        doc["data_sources"] = data
    doc["types"] = dict(sorted(doc["types"].items()))
    if data:
        doc["data_sources"] = dict(sorted(data.items()))

    validator = tfmap_validator()
    header = {k: v for k, v in doc.items() if k not in KINDS}
    for err in validator.iter_errors({**header, "types": {}}):
        whole.append(Diagnostic("registry.build.tfmap_invalid", f"tfmap: {err.message}", ("tfmap",
                                                                                          *err.absolute_path)))
    valid: dict[str, dict[str, Any]] = {"types": {}, "data_sources": {}}
    neutral = {"tfmap_version": TFMAP_VERSION, "provider": "x/x", "types": {}}  # header errors are reported once
    for kind in KINDS:
        for name, entry in (doc.get(kind) or {}).items():
            errors = list(validator.iter_errors({**neutral, kind: {name: entry}}))
            for err in errors:
                per.setdefault((kind, name), []).append(Diagnostic(
                    "registry.build.tfmap_invalid", f"tfmap {kind}.{name}: {err.message}",
                    ("tfmap", *err.absolute_path)))
            if not errors:
                valid[kind][name] = entry
    checker = _Checker({"types": doc["types"]}, entries)
    for name, entry in valid["types"].items():
        checker.type_entry(name, entry)
    for name, entry in valid["data_sources"].items():
        checker.data_entry(name, entry)
    for code, message, where in checker.out:
        kind, name = where[0], where[1]
        per.setdefault((kind, name), []).append(Diagnostic(code, f"tfmap {kind}.{name}: {message}",
                                                           ("tfmap", *where)))
    return doc, {k: v for k, v in per.items() if v}, whole


def drop_entries(doc: dict[str, Any], keys: Iterable[tuple[str, str]]) -> None:
    for kind, name in keys:
        (doc.get(kind) or {}).pop(name, None)
    if "data_sources" in doc and not doc["data_sources"]:
        del doc["data_sources"]


# --------------------------------------------------------------------------- classic_aliases (rule 10)


def _renames(doc: Mapping[str, Any], entries: Mapping[str, Mapping[str, Any]]) -> Iterable[tuple[str, str, str, str]]:
    """(type ref, alias, property pointer, Terraform type) for every top-level rename."""
    for tf_type, entry in doc.get("types", {}).items():
        target = entry.get("target", {})
        type_ref = target.get("type")
        if "mechanism" in target or type_ref not in entries:
            continue
        names = entries[type_ref].get("names") or {}
        tag_property = (entries[type_ref].get("ownership") or {}).get("tag_property")
        for attr, spec in (entry.get("attrs") or {}).items():
            path = spec.get("path") or (tag_property if spec.get("tags") else None)
            if "." in attr or not path or len(path) != 1:
                continue
            key = pointer((path[0],))
            if attr != path[0] and attr != names.get(key):
                yield type_ref, attr, key, tf_type


def generate_aliases(doc: Mapping[str, Any], entries: dict[str, dict[str, Any]],
                     provenance: dict[str, Any] | None = None, sources: Mapping[str, str] | None = None,
                     ) -> list[Diagnostic]:
    """Rule 10: add the Terraform half of ``classic_aliases`` to ``entries``
    (in place; hand-written aliases first, generated ones after, sorted),
    recording ``{layer: tfmap, source}`` in ``provenance``; the conflicts."""
    by_type: dict[str, dict[str, dict[str, str]]] = {}  # type -> alias -> pointer -> tf type
    for type_ref, alias, key, tf_type in _renames(doc, entries):
        by_type.setdefault(type_ref, {}).setdefault(alias, {}).setdefault(key, tf_type)
    out: list[Diagnostic] = []
    for type_ref, aliases in sorted(by_type.items()):
        props = entries[type_ref].get("properties") or {}
        for alias, keys in sorted(aliases.items()):
            if len(keys) > 1:
                out.append(Diagnostic("registry.build.alias_conflict", f"{type_ref}: Terraform attribute {alias} "
                                      f"maps to {sorted(keys)} ({sorted(set(keys.values()))})", (type_ref,)))
                continue
            [key] = keys
            for other, meta in props.items():
                if other != key and alias in (meta.get("classic_aliases") or []):
                    out.append(Diagnostic(
                        "registry.build.alias_conflict", f"{type_ref}: hand-written alias {alias} of {other} "
                        f"contradicts the tfmap ({keys[key]}.{alias} → {key})", (type_ref, "properties", other)))
    if out:
        return out
    for type_ref, aliases in sorted(by_type.items()):
        entry = entries[type_ref] = copy.deepcopy(entries[type_ref])
        props = entry.setdefault("properties", {})
        for key in sorted({k for keys in aliases.values() for k in keys}):
            meta = props.setdefault(key, {})
            hand = list(meta.get("classic_aliases") or [])
            new = sorted(a for a, keys in aliases.items() if key in keys and a not in hand)
            if not new:
                continue
            meta["classic_aliases"] = hand + new
            if provenance is not None:
                tf_types = sorted({aliases[a][key] for a in new})
                provenance.setdefault("entries", {}).setdefault(type_ref, {})[
                    pointer(("properties", key, "classic_aliases"))] = {
                    "layer": "tfmap", "source": ", ".join((sources or {}).get(t, f"{t}.yaml") for t in tf_types)}
        entry["properties"] = dict(sorted(props.items()))
    return out


# --------------------------------------------------------------------------- output


def write_tfmap(out_dir: str | FsPath, doc: Mapping[str, Any]) -> str:
    """Write ``tfmap.json`` (JCS bytes) into a written bundle and list it in
    the manifest's ``files``; the root does not change. Its hash."""
    out = FsPath(out_dir)
    data = canonicalize(doc)
    (out / TFMAP_FILE).write_bytes(data)
    file_hash = digest_bytes(data)
    manifest = json.loads((out / "manifest.json").read_bytes())
    manifest.setdefault("files", {})[TFMAP_FILE] = file_hash
    (out / "manifest.json").write_bytes(canonicalize(manifest))
    return file_hash
