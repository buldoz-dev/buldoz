"""Registry build: layers → merged entries → bundle (11 § Layers, § Build output).

Layers, merged in order (later wins): ``generated`` → ``curated`` →
``extracted`` → ``project``. A layer is a directory of overlay files, one
type per file (YAML or JSON, any sub-directory layout, e.g.
``curated/aws/AWS/S3/Bucket.yaml``) or one provider function per file (a
``function`` key instead of ``type``: ``{function: fake::concat, params:
[…], return: {…}}``, 20 § Function entry), plus optional normalizer test
vectors in ``normalizers/vectors.(json|yaml)``. The ``generated`` layer can also be
a directory of CloudFormation resource schemas (``cfn_layer``) or a
recording of a Terraform provider's schema answers (``tfplugin_layer``; its
licence notice is written to the bundle's ``NOTICE.md``).

Merge rules (11 § Overlay files):

- Merge points are the top-level fields of an entry (``schema``,
  ``identity``, …) and each property block under ``properties`` (keyed by
  JSON Pointer; the YAML shorthand ``A/B`` means ``/A/B``). A merge point is
  replaced whole.
- Setting a merge point a lower layer already set needs an ``override``
  ``{base, reason}``: ``base`` = ``digest`` of the lower value it replaces.
  Missing → ``registry.build.override_required``; ``base`` no longer the
  lower value → ``registry.build.stale_override`` (the upstream changed: a
  human must look again). For a property block the override sits inside the
  block; for a top-level field, or to remove a property block (value
  ``null``), it goes in the overlay's ``overrides`` map, keyed by the field
  name or by ``properties/<pointer>``.
- ``null`` with an override removes the lower layer's value.
- ``names`` is derived by the build from the merged schema (``snake_case`` of
  each path's last segment; at the top level a Python keyword or a name
  ``Resource`` reserves gets a trailing ``_``, ``buldoz_core.naming``);
  layers only list the exceptions. **(proposal)**
- ``methods`` (front-end ``set_``/``add_`` methods of compound properties,
  12 § A9) is derived the same way (``methods.py``); layers list the
  exceptions, ``null`` removing one.
- Every merge point records ``{layer, source}`` in ``provenance.json``
  (pointer into the entry; ``"/"`` = the layer that introduced the type).
- Function overlays merge the same way, keyed by the function ref; their
  merge points are their top-level fields (``params`` is replaced whole).
  A function has no ``properties``, ``names`` or ``methods``.

After the merge the ten semantic rules of registry-entry.schema.json are
checked (``checks.py``), every entry is validated against the schema, and
no two types may bind to the same Python class (``binding_collision``);
function entries are validated against function-entry.schema.json and its
rules (``buldoz_engine.function_entries.function_rules``). All diagnostics
are reported together (``BuildError``).

Function entries are written to ``functions/<hex>.json`` and indexed in
``index.json`` under their ref, so the root hash covers them; a bundle
without functions is byte-identical to one built before functions existed.

A Terraform map (``tfmap=``, ``tfmap.py``; 11 § Terraform map) is compiled
from its per-type files, validated against tfmap.schema.json and checked
against the merged entries; it generates the Terraform half of
``classic_aliases`` (a hand alias it contradicts fails the build:
``alias_conflict``) and is written to ``tfmap.json``, listed in the
manifest's ``files``, outside the root. A bundle without one is
byte-identical to one built before tfmaps existed.

``skip_invalid=True`` (generated layers of thousands of types): a type whose
every diagnostic is its own and which only the ``generated`` layer defines
is left out of the bundle and listed in ``BuildResult.skipped`` with its
diagnostics, instead of failing the build; a type a curated (or later) layer
touches still fails it. Types the importer skipped (``Layer.skipped``) are
listed there too. Functions follow the same rule, and so do tfmap entries
(``tfmap:<tf type>``, ``tfmap:data.<tf type>``): an entry from a file with
no curated part is left out with its diagnostics.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path as FsPath
from typing import Any

import yaml

from buldoz_core import Diagnostic, ValidationFailed, canonicalize, digest
from buldoz_core.hashing import digest_bytes
from buldoz_core.naming import binding, property_name
from buldoz_core.registry import write_bundle
from buldoz_engine.function_entries import function_rules, function_validator, is_function_ref

from .cfn import load_cfn_sources
from .checks import check_entries
from .methods import derive_methods, method_kind
from .paths import parse_pointer, pointer, schema_paths, snake_case
from .tfmap import TfmapSource, compile_tfmap, drop_entries, generate_aliases, write_tfmap

__all__ = [
    "LAYER_ORDER",
    "BuildError",
    "BuildResult",
    "Layer",
    "Overlay",
    "base_of",
    "build",
    "cfn_layer",
    "layer_from_docs",
    "load_layer",
    "merge",
    "tfplugin_layer",
]

LAYER_ORDER = ("generated", "curated", "extracted", "project")
_SPECIAL = ("type", "function", "properties", "overrides")
_FUNCTION_RULES = {"function_signature": "registry.build.function_signature",
                   "function_version": "registry.build.function_version",
                   "namespace": "registry.build.overlay_invalid"}


class BuildError(ValidationFailed):
    """The layers cannot be merged into a valid bundle. Codes:

    registry.build.layer_order          layers not in generated → curated → extracted → project order
    registry.build.overlay_invalid      an overlay file is not a mapping with a ``type`` or a ``function``
                                        (one of them), a function overlay with ``properties``, an
                                        entry outside the bundle's namespace
    registry.build.duplicate_overlay    two overlays of the same type (or function) in one layer
    registry.build.override_required    a merge point set by a lower layer, without override
    registry.build.stale_override       override.base is not the hash of the lower value
    registry.build.override_reason      override without a reason
    registry.build.unknown_path         a path that is not a property/attribute of the schema (rule 1)
    registry.build.read_only_overlap    read_only ∩ (create_only ∪ write_only) (rule 2)
    registry.build.composite_coverage   a property covered by zero or several steps (rule 3)
    registry.build.collection_mismatch  collection mode vs child ownership (rule 4)
    registry.build.natural_key_missing  natural_key needed (rule 5)
    registry.build.autoname             several autonamed properties, or not create-only/natural key (rule 6)
    registry.build.unknown_normalizer   normalizer ref not in the engine catalog (rule 7)
    registry.build.missing_vectors      normalizer ref without test vectors (rule 7)
    registry.build.vector_failed        a vector the engine's normalizer does not reproduce (rule 7)
    registry.build.derive_not_read_only derive key that is not a read_only attribute (rule 8)
    registry.build.name_collision       two sibling paths with the same snake_case name (rule 9)
    registry.build.unknown_method       methods lists a path that cannot have a front-end method (rule 10)
    registry.build.method_collision     two front-end methods with one name, or one named like a property (rule 10)
    registry.build.reserved_name        a top-level name that is a Python keyword or reserved by Resource
    registry.build.binding_collision    two types bound to the same Python module and class
    registry.build.function_signature   a variadic parameter that is not the last, or two parameters with
                                        one name (function-entry.schema.json rules 1–2)
    registry.build.function_version     ``@<v>`` on a provider function, or a built-in without one (rule 4)
    registry.build.tfmap_invalid        a tfmap file that is not {generated?, curated?}, an entry failing
                                        tfmap.schema.json, or its rules 3, 4, 7 (no node), 8, 9
    registry.build.tfmap_unknown_type   a tfmap type ref that is not a type of the bundle (rule 1)
    registry.build.tfmap_unknown_path   a tfmap native path, or $self.<Attr>, not in the node's schema (rules 2, 7)
    registry.build.tfmap_autoname       autoname_prefix on a type without an autonamed property (rule 5)
    registry.build.tfmap_method         a method that is not the parent's front-end method there (rule 6)
    registry.build.alias_conflict       a Terraform attribute renamed to two properties of one type, or a
                                        hand-written classic alias the tfmap contradicts (rule 10)
    registry.entry_invalid              merged entry fails registry-entry.schema.json (a type) or
                                        function-entry.schema.json (a function)
    """


@dataclass
class Overlay:
    doc: dict[str, Any]
    source: str  # file path relative to the layer root (provenance)

    @property
    def name(self) -> str | None:
        """The type ref, or the function ref of a function overlay (None if malformed)."""
        if not isinstance(self.doc, Mapping):
            return None
        name = self.doc.get("function", self.doc.get("type"))
        return name if isinstance(name, str) else None


@dataclass
class Layer:
    name: str  # one of LAYER_ORDER
    overlays: list[Overlay]
    vectors: dict[str, Any] = field(default_factory=dict)  # {ref: [vector]}, "cel": [{ref, …}]
    source: str = ""  # where it came from (manifest.layers)
    notes: list[str] = field(default_factory=list)  # importer notes (dropped upstream data)
    skipped: dict[str, str] = field(default_factory=dict)  # importer: {type: reason} left out of the layer
    notice: str = ""  # licence notice of upstream content (tfplugin recordings): the bundle's NOTICE.md
    # 11 § Build output: backend config values front-ends default for this namespace (12 § B6)
    backend_defaults: dict[str, Any] = field(default_factory=dict)

    def hash(self) -> str:
        extra = {"backend_defaults": self.backend_defaults} if self.backend_defaults else {}
        return digest({"overlays": {o.source: o.doc for o in self.overlays}, "vectors": self.vectors, **extra})


@dataclass
class BuildResult:
    root: str
    entries: dict[str, dict[str, Any]]
    provenance: dict[str, Any]
    vectors: dict[str, Any]
    layers: list[dict[str, Any]]
    notes: list[str]
    skipped: dict[str, list[str]] = field(default_factory=dict)  # {type: reasons}, left out of the bundle
    functions: dict[str, dict[str, Any]] = field(default_factory=dict)  # {function ref: entry}
    backend_defaults: dict[str, Any] = field(default_factory=dict)  # manifest.backend_defaults
    tfmap: dict[str, Any] | None = None  # the compiled tfmap.json (11 § Terraform map)


# --------------------------------------------------------------------------- loading layers


def _read(file: FsPath) -> Any:
    text = file.read_text("utf-8")
    return json.loads(text) if file.suffix == ".json" else yaml.safe_load(text)


def _vectors_of(data: Any) -> dict[str, Any]:
    if not isinstance(data, Mapping):
        return {}
    table = data.get("normalizers", data)
    return {k: copy.deepcopy(v) for k, v in table.items() if isinstance(v, list)}


def load_layer(name: str, directory: str | FsPath) -> Layer:
    """A layer directory: every ``*.yaml``/``*.yml``/``*.json`` file is one
    type (or function) overlay, except ``normalizers/vectors.*`` (test vectors) and
    ``README``/``SOURCES`` files."""
    root = FsPath(directory)
    overlays: list[Overlay] = []
    vectors: dict[str, Any] = {}
    for file in sorted(p for p in root.rglob("*") if p.suffix in (".yaml", ".yml", ".json") and p.is_file()):
        rel = file.relative_to(root).as_posix()
        if rel.startswith("normalizers/vectors."):
            vectors = _merge_vectors(vectors, _vectors_of(_read(file)))
            continue
        if file.stem in ("SOURCES", "README"):
            continue
        overlays.append(Overlay(_read(file), rel))
    return Layer(name, overlays, vectors, source=str(root))


def layer_from_docs(name: str, docs: Iterable[tuple[Mapping[str, Any], str]],
                    vectors: Mapping[str, Any] | None = None, source: str = "") -> Layer:
    """In-memory layer (tests, generated content)."""
    return Layer(name, [Overlay(copy.deepcopy(dict(d)), s) for d, s in docs], _vectors_of(dict(vectors or {})),
                 source=source)


def cfn_layer(*sources: str | FsPath, ns: str = "aws") -> Layer:
    """The ``generated`` layer from directories of CloudFormation schemas
    and/or ``CloudformationSchema.zip`` archives, in priority order (a type
    of an earlier source is not taken from a later one). Non-provisionable
    schemas are listed in ``Layer.skipped``."""
    if not sources:
        raise ValueError("cfn_layer needs at least one directory or archive")
    imported, skipped = load_cfn_sources(*sources, ns=ns)
    overlays, notes = [], []
    for overlay, source, type_notes in imported:
        overlays.append(Overlay(overlay, source))
        notes += [f"{overlay['type']}: {n}" for n in type_notes]
    return Layer("generated", overlays, {}, source=" + ".join(str(FsPath(s)) for s in sources), notes=notes,
                 skipped=skipped, backend_defaults={"partition": "aws"})  # CloudFormation: AWS (#40)


def tfplugin_layer(recording: str | FsPath, *, ns: str) -> Layer:
    """The ``generated`` layer from a recording of a Terraform provider's
    schema answers (``tfplugin.record``; JSON, ``.gz`` accepted): its types,
    and its functions when the recording holds ``GetFunctions``. Types
    without a usable identity, and functions the entry cannot describe, are
    listed in ``Layer.skipped``."""
    from .tfplugin import load_recording, notice, schemas_from_recording, tf_functions, tf_overlays

    path = FsPath(recording)
    doc = load_recording(path)
    schemas = schemas_from_recording(doc)
    imported, skipped = tf_overlays(schemas, ns=ns)
    overlays, notes = [], []
    for overlay, tf_type, type_notes in imported:
        overlays.append(Overlay(overlay, f"{path.name}#{tf_type}"))
        notes += [f"{overlay['type']}: {n}" for n in type_notes]
    functions, skipped_functions = tf_functions(schemas, ns=ns)
    overlays += [Overlay(overlay, f"{path.name}#functions/{name}") for overlay, name in functions]
    skipped = {**skipped, **skipped_functions}
    source = f"{path.name} ({doc.get('provider')} {doc.get('version')}, {doc.get('licence')})"
    return Layer("generated", overlays, {}, source=source, notes=notes, skipped=skipped, notice=notice(doc),
                 backend_defaults=provider_backend_defaults(str(doc.get("provider") or "")))


# Backend config defaults of the providers whose resources live in a known
# partition-scoped cloud, by the provider's name (the last segment of its
# registry address, as `environment.default_pass_env`): an AWS provider's
# backends are in partition `aws` unless the program says otherwise (#40).
_PROVIDER_BACKEND_DEFAULTS: dict[str, dict[str, Any]] = {"aws": {"partition": "aws"}}


def provider_backend_defaults(address: str) -> dict[str, Any]:
    """The ``backend_defaults`` a generated layer from the provider at
    ``address`` (``registry.opentofu.org/hashicorp/aws``) carries."""
    return dict(_PROVIDER_BACKEND_DEFAULTS.get(address.rsplit("/", 1)[-1], {}))


def _set_backend_defaults(out_dir: FsPath, defaults: Mapping[str, Any]) -> None:
    """Record ``backend_defaults`` in a written bundle's manifest (11 § Build output)."""
    manifest = json.loads((out_dir / "manifest.json").read_bytes())
    manifest["backend_defaults"] = dict(sorted(defaults.items()))
    (out_dir / "manifest.json").write_bytes(canonicalize(manifest))


def _merge_vectors(a: Mapping[str, Any], b: Mapping[str, Any]) -> dict[str, Any]:
    out = {k: list(v) for k, v in a.items()}
    for ref, items in b.items():
        seen = {canonicalize(v) for v in out.get(ref, [])}
        for item in items:
            if canonicalize(item) not in seen:
                out.setdefault(ref, []).append(copy.deepcopy(item))
                seen.add(canonicalize(item))
    return out


# --------------------------------------------------------------------------- merging


def _point(field_name: str) -> str:
    return pointer((field_name,))


def _prop_point(prop_pointer: str) -> str:
    return pointer(("properties", prop_pointer))


def _canonical_prop_key(key: str) -> str:
    return pointer(parse_pointer(key))


@dataclass
class _State:
    fields: dict[str, dict[str, Any]] = field(default_factory=dict)  # type -> field -> value
    blocks: dict[str, dict[str, Any]] = field(default_factory=dict)  # type -> pointer -> block
    provenance: dict[str, dict[str, dict[str, str]]] = field(default_factory=dict)
    diagnostics: list[Diagnostic] = field(default_factory=list)


def _set(state: _State, store: dict[str, Any], key: str, value: Any, override: Any, *, type_name: str,
         point: str, layer: Layer, overlay: Overlay) -> None:
    where = (type_name, point)
    present = key in store
    if present:
        if override is None:
            prev = state.provenance.get(type_name, {}).get(point, {})
            state.diagnostics.append(Diagnostic(
                "registry.build.override_required",
                f"{type_name} {point}: set by {prev.get('layer')} ({prev.get('source')}) and again by "
                f"{layer.name} ({overlay.source}) without override {{base, reason}}; base = {digest(store[key])}",
                where))
            return
        if not isinstance(override, Mapping) or override.get("base") != digest(store[key]):
            state.diagnostics.append(Diagnostic(
                "registry.build.stale_override",
                f"{type_name} {point}: override in {layer.name} ({overlay.source}) has base "
                f"{(override or {}).get('base') if isinstance(override, Mapping) else override!r}, the lower value "
                f"is now {digest(store[key])}: the upstream changed, look again", where))
            return
        if not override.get("reason"):
            state.diagnostics.append(Diagnostic(
                "registry.build.override_reason", f"{type_name} {point}: override without a reason", where))
            return
    elif override is not None:
        state.diagnostics.append(Diagnostic(
            "registry.build.stale_override",
            f"{type_name} {point}: override in {layer.name} ({overlay.source}) but no lower layer sets it", where))
        return
    prov = state.provenance.setdefault(type_name, {})
    if value is None:
        store.pop(key, None)
        prov.pop(point, None)
        return
    store[key] = copy.deepcopy(value)
    prov[point] = {"layer": layer.name, "source": overlay.source}


def _merge_into(state: _State, layers: Sequence[Layer]) -> None:
    last = -1
    for layer in layers:
        if layer.name not in LAYER_ORDER:
            state.diagnostics.append(Diagnostic("registry.build.layer_order", f"unknown layer {layer.name!r}"))
            continue
        rank = LAYER_ORDER.index(layer.name)
        if rank < last:
            state.diagnostics.append(Diagnostic(
                "registry.build.layer_order", f"layer {layer.name} after {LAYER_ORDER[last]}: order is "
                + " → ".join(LAYER_ORDER)))
        last = max(last, rank)
        seen: set[str] = set()
        for overlay in layer.overlays:
            doc = overlay.doc
            problem = _overlay_problem(doc)
            if problem:
                state.diagnostics.append(Diagnostic(
                    "registry.build.overlay_invalid", f"{layer.name} {overlay.source}: {problem}"))
                continue
            type_name = overlay.name
            if type_name in seen:
                state.diagnostics.append(Diagnostic(
                    "registry.build.duplicate_overlay", f"{type_name}: two overlays in layer {layer.name}",
                    (type_name,)))
                continue
            seen.add(type_name)
            fields = state.fields.setdefault(type_name, {})
            blocks = state.blocks.setdefault(type_name, {})
            prov = state.provenance.setdefault(type_name, {})
            prov.setdefault("/", {"layer": layer.name, "source": overlay.source})
            overrides = dict(doc.get("overrides") or {})
            for key, value in doc.items():
                if key in _SPECIAL:
                    continue
                _set(state, fields, key, value, overrides.get(key), type_name=type_name, point=_point(key),
                     layer=layer, overlay=overlay)
            for raw_key, block in (doc.get("properties") or {}).items():
                key = _canonical_prop_key(raw_key)
                override = None
                if isinstance(block, Mapping) and "override" in block:
                    block = {k: v for k, v in block.items() if k != "override"}
                    override = dict(doc["properties"][raw_key]["override"])
                else:
                    override = overrides.get(f"properties{key}") or overrides.get(f"properties/{raw_key}")
                _set(state, blocks, key, block, override, type_name=type_name, point=_prop_point(key),
                     layer=layer, overlay=overlay)


def _overlay_problem(doc: Any) -> str | None:
    """Why ``doc`` is not an overlay of one type or one function (None: it is)."""
    if not isinstance(doc, Mapping):
        return "not a mapping with a type"
    has_type, has_function = "type" in doc, "function" in doc
    if has_type == has_function:
        return "not a mapping with a type" if not has_type else "both a type and a function: one overlay each"
    name = doc["function" if has_function else "type"]
    if not isinstance(name, str):
        return "not a mapping with a type" if has_type else "function is not a string"
    if has_type and is_function_ref(name):
        return f"type {name!r}: a type ref has one ':' (a function overlay names it under `function`)"
    if has_function:
        if not is_function_ref(name):
            return f"function {name!r} is not a function ref <ns>::<name>"
        if "properties" in doc:
            return f"function {name}: a function has no properties (its fields are top-level)"
    return None


def merge(layers: Sequence[Layer]) -> tuple[dict[str, dict[str, Any]], dict[str, Any], list[Diagnostic]]:
    """(entries before names/finalization, provenance, merge diagnostics).
    Entries of types and of functions (keyed by their ref) together."""
    state = _State()
    _merge_into(state, layers)
    entries: dict[str, dict[str, Any]] = {}
    for type_name in sorted(state.fields):
        if is_function_ref(type_name):
            entries[type_name] = {"function": type_name, **state.fields[type_name]}
            continue
        entry: dict[str, Any] = {"type": type_name, **state.fields[type_name]}
        if state.blocks.get(type_name):
            entry["properties"] = dict(sorted(state.blocks[type_name].items()))
        entries[type_name] = entry
    provenance = {"provenance_version": 1,
                  "entries": {t: dict(sorted(p.items())) for t, p in sorted(state.provenance.items())}}
    return entries, provenance, state.diagnostics


def base_of(layers: Sequence[Layer], type_name: str, point: str) -> str | None:
    """``override.base`` to write for ``point`` (``schema``, ``identity``,
    ``properties/A/B``) of ``type_name`` on top of ``layers``."""
    entries, _, _ = merge(layers)
    entry = entries.get(type_name)
    if entry is None:
        return None
    if point.startswith("properties"):
        key = _canonical_prop_key(point[len("properties"):] or "/")
        value = (entry.get("properties") or {}).get(key)
    else:
        value = entry.get(point.lstrip("/"))
    return None if value is None else digest(value)


# --------------------------------------------------------------------------- finalizing


def _with_names(entry: dict[str, Any], diagnostics: list[Diagnostic]) -> dict[str, Any]:
    """``names`` = derived snake_case for every schema path, overlaid with the
    layers' exceptions (rule 9 coverage holds by construction)."""
    schema = entry.get("schema") or {}
    derived = {pointer(p): snake_case(str(p[-1])) if len(p) > 1 else property_name(snake_case(str(p[0])))
               for p in schema_paths(schema)}
    given = entry.get("names") or {}
    for key, name in given.items():
        if key not in derived:
            diagnostics.append(Diagnostic(
                "registry.build.unknown_path", f"{entry['type']}: names lists {key}, not a path of the schema",
                (entry["type"], "names", key)))
        elif key.count("/") == 1 and isinstance(name, str) and property_name(name) != name:
            diagnostics.append(Diagnostic(
                "registry.build.reserved_name",
                f"{entry['type']}: names gives {key} the name {name!r}, a Python keyword or a name Resource "
                f"reserves; use {property_name(name)!r}", (entry["type"], "names", key)))
    names = {**derived, **{k: v for k, v in given.items() if k in derived}}
    out = dict(entry)
    out["names"] = dict(sorted(names.items()))
    out.setdefault("entry_version", "0.1")
    return out


def _with_methods(entry: dict[str, Any], diagnostics: list[Diagnostic]) -> dict[str, Any]:
    """``methods`` = the derived front-end methods of compound properties
    (``methods.py``, 12 § A9), overlaid with the layers' exceptions (a stem,
    or ``null`` to remove one). Collisions left after the layers are rule
    10's (``checks.py``)."""
    given = entry.get("methods") or {}
    methods = derive_methods(entry)
    for key, stem in given.items():
        if method_kind(entry, key) is None:
            diagnostics.append(Diagnostic(
                "registry.build.unknown_method",
                f"{entry['type']}: methods lists {key}, which is neither a top-level object property nor a list "
                "property (top level or in one) that can have a front-end method", (entry["type"], "methods", key)))
        elif stem is None:
            methods.pop(key, None)
        else:
            methods[key] = stem
    out = dict(entry)
    out.pop("methods", None)
    if methods:
        out["methods"] = dict(sorted(methods.items()))
    return out


def _referenced(entries: Mapping[str, Mapping[str, Any]]) -> tuple[set[str], list[str]]:
    named: set[str] = set()
    cel: list[str] = []
    for entry in entries.values():
        for meta in (entry.get("properties") or {}).values():
            for ref in meta.get("normalize") or []:
                if isinstance(ref, str):
                    named.add(ref)
                elif isinstance(ref, Mapping) and isinstance(ref.get("cel"), str):
                    if ref["cel"] not in cel:
                        cel.append(ref["cel"])
    return named, cel


def _binding_collisions(entries: Mapping[str, Mapping[str, Any]]) -> list[Diagnostic]:
    """Types bound to the same Python module + class (12 § B2): each one of
    them gets a diagnostic (none wins by accident of ordering)."""
    groups: dict[tuple[str | None, str], list[str]] = {}
    for type_name in sorted(entries):
        groups.setdefault(binding(type_name), []).append(type_name)
    out = []
    for (service, cls), names in groups.items():
        if len(names) > 1:
            where = f"{service}.{cls}" if service else cls
            out += [Diagnostic("registry.build.binding_collision",
                               f"{t}: binds to {where} like {', '.join(n for n in names if n != t)}", (t,))
                    for t in names]
    return out


def _generated_only(type_name: str, layers: Sequence[Layer]) -> bool:
    return not any(o.name == type_name for layer in layers if layer.name != "generated" for o in layer.overlays)


def _check_functions(functions: Mapping[str, Mapping[str, Any]], ns: str) -> list[Diagnostic]:
    """function-entry.schema.json and its semantic rules, per function."""
    validator = function_validator()
    out: list[Diagnostic] = []
    for ref, entry in functions.items():
        errors = sorted(validator.iter_errors(entry), key=lambda e: [str(x) for x in e.absolute_path])
        out += [Diagnostic("registry.entry_invalid", f"{ref}: {e.message}", (ref, *e.absolute_path)) for e in errors]
        if not errors:
            out += [Diagnostic(_FUNCTION_RULES[rule], message, path)
                    for rule, message, path in function_rules(entry, ns=ns)]
    return out


def _add_functions(out_dir: FsPath, functions: Mapping[str, Mapping[str, Any]]) -> str:
    """Write ``functions/<hex>.json`` (JCS bytes) next to a written bundle,
    index them under their refs and re-root the manifest; the new root."""
    (out_dir / "functions").mkdir(parents=True, exist_ok=True)
    index = json.loads((out_dir / "index.json").read_bytes())
    for ref, entry in functions.items():
        data = canonicalize(entry)
        entry_hash = digest_bytes(data)
        index[ref] = entry_hash
        (out_dir / "functions" / f"{entry_hash.split(':', 1)[1]}.json").write_bytes(data)
    data = canonicalize(index)
    (out_dir / "index.json").write_bytes(data)
    root = digest_bytes(data)
    manifest = json.loads((out_dir / "manifest.json").read_bytes())
    manifest["root"] = root
    (out_dir / "manifest.json").write_bytes(canonicalize(manifest))
    return root


def build(layers: Sequence[Layer], *, ns: str, version: str, out_dir: str | FsPath | None = None,
          check_vectors: bool = True, skip_invalid: bool = False,
          backend_defaults: Mapping[str, Any] | None = None, tfmap: TfmapSource | None = None) -> BuildResult:
    """Merge ``layers``, check, and (with ``out_dir``) write the bundle.

    ``tfmap``: the Terraform map's per-type files (``load_tfmap``), compiled
    into ``tfmap.json`` (11 § Terraform map): outside the root, except for
    the ``classic_aliases`` it generates in the entries.

    ``backend_defaults`` (11 § Build output, #40): the manifest's backend
    config defaults, over those the layers carry (a later layer wins per
    key); none at all: the manifest has no ``backend_defaults``.

    Deterministic: the same layers give the same entries, root and files
    (RG-01). Raises ``BuildError`` with every diagnostic found; with
    ``skip_invalid``, a generated-only type's own diagnostics leave the type
    out instead (``BuildResult.skipped``)."""
    raw, provenance, diagnostics = merge(layers)
    functions = {f: e for f, e in raw.items() if is_function_ref(f)}
    entries = {t: _with_methods(_with_names(e, diagnostics), diagnostics) for t, e in raw.items()
               if not is_function_ref(t)}
    for type_name in list(entries):
        if not type_name.startswith(f"{ns}:"):
            diagnostics.append(Diagnostic("registry.build.overlay_invalid",
                                          f"{type_name} is not in namespace {ns!r}", (type_name,)))

    vectors: dict[str, Any] = {}
    for layer in layers:
        vectors = _merge_vectors(vectors, layer.vectors)

    from buldoz_core.schema import validator as schema_validator  # compiled once per process

    validator = schema_validator("registry-entry")
    valid: dict[str, dict[str, Any]] = {}
    for type_name, entry in entries.items():
        errors = sorted(validator.iter_errors(entry), key=lambda e: [str(x) for x in e.absolute_path])
        for err in errors:
            diagnostics.append(Diagnostic("registry.entry_invalid", f"{type_name}: {err.message}",
                                          (type_name, *err.absolute_path)))
        if not errors:
            valid[type_name] = entry
    diagnostics += check_entries(valid, ns=ns, vectors=vectors, check_vectors=check_vectors)
    diagnostics += _binding_collisions(entries)
    if functions:
        diagnostics += _check_functions(functions, ns)

    skipped: dict[str, list[str]] = {t: [reason] for layer in layers for t, reason in layer.skipped.items()}
    if skip_invalid and diagnostics:
        own: dict[str, list[Diagnostic]] = {}
        for diag in diagnostics:
            if diag.path and (diag.path[0] in entries or diag.path[0] in functions):
                own.setdefault(str(diag.path[0]), []).append(diag)
        dropped = {t for t in own if _generated_only(t, layers)}
        for type_name in sorted(dropped):
            skipped[type_name] = [f"{d.code}: {d.message}" for d in own[type_name]]
            entries.pop(type_name, None)
            functions.pop(type_name, None)
            provenance["entries"].pop(type_name, None)
        diagnostics = [d for d in diagnostics if not (d.path and d.path[0] in dropped)]
    tfmap_doc: dict[str, Any] | None = None
    if tfmap is not None:
        tfmap_doc, per_entry, whole = compile_tfmap(tfmap, {t: e for t, e in entries.items() if t in valid})
        diagnostics += whole
        origins = {(f.kind, f.name): f for f in tfmap.files}
        dropped_maps = set()
        for key, diags in per_entry.items():
            file = origins.get(key)
            curated = isinstance(file.doc, Mapping) and file.doc.get("curated") if file else True
            if skip_invalid and not curated:
                dropped_maps.add(key)
                skipped[f"tfmap:{'data.' if key[0] == 'data_sources' else ''}{key[1]}"] = [
                    f"{d.code}: {d.message}" for d in diags]
            else:
                diagnostics += diags
        drop_entries(tfmap_doc, dropped_maps)
        if not per_entry.keys() - dropped_maps and not whole:
            sources = {f.name: f.source for f in tfmap.files if f.kind == "types"}
            diagnostics += generate_aliases(tfmap_doc, entries, provenance, sources)
    if diagnostics:
        raise BuildError(diagnostics)
    skipped = dict(sorted(skipped.items()))

    named, cel = _referenced(entries)
    out_vectors: dict[str, Any] = {ref: vectors[ref] for ref in sorted(named) if ref in vectors}
    cel_vectors = [v for v in vectors.get("cel", []) if isinstance(v, Mapping) and
                   isinstance(v.get("ref"), Mapping) and v["ref"].get("cel") in cel]
    if cel_vectors:
        out_vectors["cel"] = cel_vectors
    vectors_doc = {"vectors_version": 1, "normalizers": out_vectors}
    layer_meta = [{"layer": layer.name, "source": layer.source, "hash": layer.hash()} for layer in layers]
    notes = [n for layer in layers for n in layer.notes]
    defaults: dict[str, Any] | None = None
    for given in [*(layer.backend_defaults for layer in layers), backend_defaults]:
        if given:
            defaults = {**(defaults or {}), **given}
    if out_dir is not None:
        root = write_bundle(out_dir, ns=ns, version=version, entries=entries.values(), vectors=vectors_doc,
                            provenance=provenance, layers=layer_meta)
        if functions:  # 11 § Build output: indexed under their refs, covered by the root
            root = _add_functions(FsPath(out_dir), functions)
        if defaults is not None:
            _set_backend_defaults(FsPath(out_dir), defaults)
        if tfmap_doc is not None:  # 11 § Terraform map: listed in files, outside the root
            write_tfmap(FsPath(out_dir), tfmap_doc)
        notices = [layer.notice for layer in layers if layer.notice]
        if notices:  # not part of the root: the licence of upstream content travels with the files
            (FsPath(out_dir) / "NOTICE.md").write_text("\n".join(notices), "utf-8")
    else:
        root = digest({**{t: digest(e) for t, e in entries.items()}, **{f: digest(e) for f, e in functions.items()}})
    return BuildResult(root, entries, provenance, vectors_doc, layer_meta, notes, skipped,
                       dict(sorted(functions.items())), dict(sorted((defaults or {}).items())), tfmap_doc)
