"""Terraform state → adoptions: the core of ``bdz import terraform``
(docs/plan/tf-import.md, build steps I1, I3, I4; the command is tfimport_cli).

Nothing here reads the store or the cloud, writes a file or edits
``buldoz.toml`` (``fetch_state`` alone reads the network: the state). It reads a Terraform state (format 4, as a
local file or ``terraform state pull`` writes it) and the converter's
address map (tf-address-map.schema.json), and computes, for every managed
instance of the state, which Buldoz nodes adopt it and by which primary
identifier:

- **plain path** (the node's type is the Terraform type in a plain
  namespace, ``tffake:fake_tagged``): the registry's ``identity.primary``,
  each property read from the state attribute of the same name;
- **native type**: the tfmap ``import`` rule of the bundle pinned for the
  node's namespace (``import`` for the main node, ``target.extra[…].import``
  for ``part: extra:<suffix>``), its ``identifier`` templates evaluated
  over the instance's attributes, an attribute the state lacks parsed back
  from the state's ``id`` by the ``import.id`` format (default ``$id``, or
  ``{json: [...]}``).

What needs a human (no entry, no rule, a missing identity attribute, an
identifier read from a sensitive path, tainted or deposed objects, split
nodes) is reported, never guessed. Values marked sensitive in the state are
listed by path, never with their value (utilities D13).

Also here: the account keys the map's ``accounts`` names, answered from
the state (``accounts``), and where the state is and how it is read
(``state_source``, ``fetch_state``: a file, or one S3 ``GetObject`` with
ambient credentials). The CLI and the files it writes:
``tfimport_cli`` (``bdz import terraform``); the engine side of the
adoption file: ``adopt_file``.

Errors: ``TfImportError`` (``code``: ``import.state_invalid``,
``import.state_version``, ``import.state_encrypted``, ``import.state_unreadable``,
``import.map_invalid``, ``import.usage``).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

__all__ = ["AccountAnswer", "Adoption", "Finding", "ImportResult", "Instance", "StateSource", "TfAddress",
           "TfImportError", "TfState", "accounts", "fetch_state", "import_state", "parse_account", "parse_state",
           "parse_tf_address", "provider_source", "read_state", "slug_keys", "state_source"]


class TfImportError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- Terraform addresses

@dataclass(frozen=True)
class Placeholder:
    """``<name>`` in an address map pattern: ``<i…>`` a count index, ``<k…>`` a for_each key."""

    name: str

    @property
    def numeric(self) -> bool:
        return self.name.startswith("i")


Key = int | str | Placeholder | None


@dataclass(frozen=True)
class TfAddress:
    """A Terraform address: module calls (name, key), then a resource
    (mode, type, name, key), or a module address alone (``resource`` None:
    a ``moved`` block may move whole modules)."""

    modules: tuple[tuple[str, Key], ...]
    resource: tuple[str, str, str, Key] | None

    def has_placeholders(self) -> bool:
        keys = [k for _, k in self.modules] + ([self.resource[3]] if self.resource else [])
        return any(isinstance(k, Placeholder) for k in keys)

    def placeholders(self) -> list[str]:
        keys = [k for _, k in self.modules] + ([self.resource[3]] if self.resource else [])
        return [k.name for k in keys if isinstance(k, Placeholder)]

    def __str__(self) -> str:
        parts = [f"module.{name}{_key_text(key)}" for name, key in self.modules]
        if self.resource is not None:
            mode, type_, name, key = self.resource
            parts.append(f"{'data.' if mode == 'data' else ''}{type_}.{name}{_key_text(key)}")
        return ".".join(parts)


def _key_text(key: Key) -> str:
    if key is None:
        return ""
    if isinstance(key, Placeholder):
        return f"[<{key.name}>]"
    if isinstance(key, int):
        return f"[{key}]"
    return f"[{json.dumps(key, ensure_ascii=False)}]"


_NAME = r"[A-Za-z_][A-Za-z0-9_-]*"
_INDEX = r"\[(?:[0-9]+|\"(?:[^\"\\]|\\.)*\"|<[a-z][a-z0-9_]*>)\]"
_SEGMENT = re.compile(rf"(?P<name>{_NAME})(?P<index>{_INDEX})?")


def _parse_key(index: str | None) -> Key:
    if not index:
        return None
    inner = index[1:-1]
    if inner.startswith("<"):
        return Placeholder(inner[1:-1])
    if inner.startswith('"'):
        return json.loads(inner)
    return int(inner)


def parse_tf_address(text: str) -> TfAddress:
    """``module.a["x"].data.t.n[0]`` → TfAddress. Raises ValueError."""
    pos = 0
    modules: list[tuple[str, Key]] = []

    def segment() -> tuple[str, Key]:
        nonlocal pos
        m = _SEGMENT.match(text, pos)
        if m is None:
            raise ValueError(f"not a Terraform address: {text!r}")
        pos = m.end()
        return m["name"], _parse_key(m["index"])

    def dot() -> bool:
        nonlocal pos
        if pos < len(text) and text[pos] == ".":
            pos += 1
            return True
        return False

    while text.startswith("module.", pos):
        pos += len("module.")
        modules.append(segment())
        if not dot():
            if pos != len(text):
                raise ValueError(f"not a Terraform address: {text!r}")
            return TfAddress(tuple(modules), None)
    mode = "managed"
    if text.startswith("data.", pos):
        mode, pos = "data", pos + len("data.")
    type_, key = segment()
    if key is not None or not dot():
        raise ValueError(f"not a Terraform address: {text!r}")
    name, key = segment()
    if pos != len(text):
        raise ValueError(f"not a Terraform address: {text!r}")
    return TfAddress(tuple(modules), (mode, type_, name, key))


# --------------------------------------------------------------------------- the state

@dataclass(frozen=True)
class Instance:
    """One object of a Terraform state (format 4)."""

    address: TfAddress
    provider: str
    attributes: Mapping[str, Any]
    sensitive: tuple[str, ...] = ()   # attribute paths marked sensitive (``password``, ``a[0].b``)
    status: str | None = None         # "tainted"
    deposed: str | None = None        # a deposed object's key

    @property
    def mode(self) -> str:
        assert self.address.resource is not None
        return self.address.resource[0]

    @property
    def type(self) -> str:
        assert self.address.resource is not None
        return self.address.resource[1]

    @property
    def tf(self) -> str:
        return str(self.address) + (f" (deposed {self.deposed})" if self.deposed else "")


@dataclass(frozen=True)
class TfState:
    serial: int | None
    lineage: str | None
    terraform_version: str | None
    instances: tuple[Instance, ...]
    sensitive_outputs: tuple[str, ...] = ()


def read_state(path: str | Path) -> TfState:
    try:
        doc = json.loads(Path(path).read_bytes())
    except (OSError, ValueError) as exc:
        raise TfImportError("import.state_invalid", f"{path}: {exc}") from None
    return parse_state(doc)


def _sensitive_path(item: Any) -> str | None:
    """A ``sensitive_attributes`` element (a cty path: steps ``{type: get_attr,
    value: name}`` / ``{type: index, value: {value, type}}``) as text."""
    steps = item if isinstance(item, list) else [item]
    out = ""
    for step in steps:
        if not isinstance(step, Mapping):
            return None
        value = step.get("value")
        if step.get("type") == "get_attr" and isinstance(value, str):
            out += f".{value}" if out else value
        elif step.get("type") == "index":
            inner = value.get("value") if isinstance(value, Mapping) else value
            out += f"[{json.dumps(inner, ensure_ascii=False)}]"
        else:
            return None
    return out or None


def parse_state(doc: Any) -> TfState:
    if not isinstance(doc, Mapping):
        raise TfImportError("import.state_invalid", "the Terraform state is not a JSON object")
    if "encrypted_data" in doc or "encryption_version" in doc:
        raise TfImportError("import.state_encrypted",
                            "the state is encrypted (OpenTofu state encryption): decrypt it first "
                            "(`tofu state pull > state.json` with the keys configured)")
    if doc.get("version") != 4:
        raise TfImportError("import.state_version",
                            f"Terraform state format {doc.get('version')!r}: only format 4 (Terraform ≥ 0.12, "
                            "OpenTofu) is read; `terraform state pull` with a current Terraform writes it")
    resources = doc.get("resources") or []
    if not isinstance(resources, list):
        raise TfImportError("import.state_invalid", "resources is not a list")
    instances: list[Instance] = []
    for r in resources:
        if not isinstance(r, Mapping) or not all(isinstance(r.get(k), str) for k in ("mode", "type", "name")):
            raise TfImportError("import.state_invalid", f"a resource lacks mode, type or name: {r!r:.120}")
        try:
            module = parse_tf_address(r["module"]) if r.get("module") else TfAddress((), None)
        except ValueError as exc:
            raise TfImportError("import.state_invalid", f"resource module {r.get('module')!r}: {exc}") from None
        if module.resource is not None or module.has_placeholders():
            raise TfImportError("import.state_invalid", f"resource module {r.get('module')!r} is not a module path")
        for inst in r.get("instances") or []:
            if not isinstance(inst, Mapping):
                raise TfImportError("import.state_invalid", f"{r['type']}.{r['name']}: an instance is not an object")
            key = inst.get("index_key")
            if key is not None and (isinstance(key, bool) or not isinstance(key, int | str)):
                raise TfImportError("import.state_invalid", f"{r['type']}.{r['name']}: index_key {key!r}")
            address = TfAddress(module.modules, (r["mode"], r["type"], r["name"], key))
            if "attributes" not in inst and "attributes_flat" in inst:
                raise TfImportError("import.state_invalid",
                                    f"{address}: attributes_flat (a format-3 instance): run "
                                    "`terraform apply -refresh-only` once to rewrite the state")
            attributes = inst.get("attributes") or {}
            if not isinstance(attributes, Mapping):
                raise TfImportError("import.state_invalid", f"{address}: attributes is not an object")
            sensitive = sorted({p for p in map(_sensitive_path, inst.get("sensitive_attributes") or []) if p})
            instances.append(Instance(address, str(r.get("provider") or ""), attributes, tuple(sensitive),
                                      inst.get("status") or None, inst.get("deposed") or None))
    outputs = doc.get("outputs") or {}
    sensitive_outputs = tuple(sorted(n for n, o in outputs.items() if isinstance(o, Mapping) and o.get("sensitive")))
    serial = doc.get("serial")
    return TfState(serial if isinstance(serial, int) else None, doc.get("lineage"), doc.get("terraform_version"),
                   tuple(instances), sensitive_outputs)


# --------------------------------------------------------------------------- the address map

_KEY_CHARS = re.compile(r"^[A-Za-z0-9_.@+=-]+$")
_KEY_OTHER = re.compile(r"[^A-Za-z0-9_.@+=-]")
_ADDR_PLACEHOLDER = re.compile(r"<([a-z][a-z0-9_]*)>")


def slug_keys(keys: list[str]) -> dict[str, str]:
    """Each for_each key's address key (tf-convert § Deriving addresses, the
    converter's rule): itself when it fits 01's key charset, else its slug
    (other characters → ``-``), plus ``-<8 hex of sha256(key)>`` when two
    keys slug alike."""
    slugs = {k: (k if _KEY_CHARS.match(k) else (_KEY_OTHER.sub("-", k) or "-")) for k in keys}
    counts: dict[str, int] = {}
    for s in slugs.values():
        counts[s] = counts.get(s, 0) + 1
    return {k: (f"{s}-{hashlib.sha256(k.encode('utf-8')).hexdigest()[:8]}" if counts[s] > 1 and s != k else s)
            for k, s in slugs.items()}


@dataclass
class _Entry:
    index: int
    doc: Mapping[str, Any]
    address: TfAddress
    moved_to: TfAddress | None = None

    @property
    def tf(self) -> str:
        return self.doc["tf"]


def _load_map(doc: Any) -> list[_Entry]:
    """The address map's entries, validated (schema and the semantic rules
    (1)–(3) of its description; (4), types in the pinned bundles, per node)."""
    from buldoz_core import schema

    problems = list(schema.validator("tf-address-map").iter_errors(doc))
    if problems:
        p = problems[0]
        where = "/".join(map(str, p.absolute_path))
        raise TfImportError("import.map_invalid", f"tf-address-map.json{' at ' + where if where else ''}: {p.message}")
    entries: list[_Entry] = []
    seen: set[str] = set()
    for i, e in enumerate(doc["entries"]):
        if e["tf"] in seen:
            raise TfImportError("import.map_invalid", f"tf-address-map.json: two entries for {e['tf']}")
        seen.add(e["tf"])
        try:
            address = parse_tf_address(e["tf"])
        except ValueError as exc:
            raise TfImportError("import.map_invalid", f"tf-address-map.json: {exc}") from None
        held = address.placeholders()
        if len(set(held)) != len(held):
            raise TfImportError("import.map_invalid", f"{e['tf']}: a placeholder appears twice")
        targets = [n["address"] for n in e.get("nodes", [])]
        if "property_of" in e:
            targets_extra = [e["property_of"]["address"]]
        else:
            targets_extra = []
        for target in targets:
            if sorted(_ADDR_PLACEHOLDER.findall(target)) != sorted(held):
                raise TfImportError("import.map_invalid",
                                    f"{e['tf']}: node address {target} does not hold the placeholders {held}")
        for target in targets_extra:
            if not set(_ADDR_PLACEHOLDER.findall(target)) <= set(held):
                raise TfImportError("import.map_invalid", f"{e['tf']}: property_of address {target} holds a "
                                    "placeholder its tf lacks")
        if "moved_to" in e and held:
            raise TfImportError("import.map_invalid", f"{e['tf']}: placeholders in a moved entry")
        entry = _Entry(i, e, address)
        if "moved_to" in e:
            try:
                entry.moved_to = parse_tf_address(e["moved_to"])
            except ValueError as exc:
                raise TfImportError("import.map_invalid", f"tf-address-map.json: {exc}") from None
            if (entry.moved_to.resource is None) != (address.resource is None) or entry.moved_to.has_placeholders():
                raise TfImportError("import.map_invalid", f"{e['tf']}: moved_to {e['moved_to']} is not an address of "
                                    "the same kind (resource or module)")
        entries.append(entry)
    # (3) moves form no cycle. The target's own entry is not required here: the
    # moved address is matched again (explicit entries, patterns), and an
    # instance nothing covers is reported.
    moved = {e.tf: e.doc["moved_to"] for e in entries if "moved_to" in e.doc}
    for start in moved:
        seen_tf, current = {start}, moved[start]
        while current in moved:
            if current in seen_tf:
                raise TfImportError("import.map_invalid", f"{start}: moves form a cycle")
            seen_tf.add(current)
            current = moved[current]
    return entries


def _unify(pattern: TfAddress, address: TfAddress) -> dict[str, int | str] | None:
    """The placeholder bindings that make ``pattern`` equal ``address``, or None."""
    if pattern.resource is None or address.resource is None or len(pattern.modules) != len(address.modules):
        return None
    pairs = [((pn, pk), (an, ak)) for (pn, pk), (an, ak) in zip(pattern.modules, address.modules, strict=True)]
    pairs.append(((pattern.resource[:3], pattern.resource[3]), (address.resource[:3], address.resource[3])))
    bound: dict[str, int | str] = {}
    for (pn, pk), (an, ak) in pairs:
        if pn != an:
            return None
        if isinstance(pk, Placeholder):
            if ak is None or isinstance(ak, int) != pk.numeric:
                return None
            bound[pk.name] = ak
        elif pk != ak:
            return None
    return bound


def _module_prefix(src: tuple[tuple[str, Key], ...], modules: tuple[tuple[str, Key], ...]) -> bool:
    """``src`` (a module address) names ``modules``' prefix: every call
    equal, the last one's key absent in ``src`` meaning every instance."""
    n = len(src)
    if n == 0 or len(modules) < n or any(a != b for a, b in zip(src[:-1], modules[:n - 1], strict=True)):
        return False
    (sn, sk), (an, ak) = src[-1], modules[n - 1]
    return sn == an and (sk is None or sk == ak)


def _moved(address: TfAddress, src: TfAddress, to: TfAddress) -> TfAddress | None:
    """``address`` rewritten by a ``moved`` block from ``src`` to ``to``, or
    None when the block does not concern it. An unkeyed ``from`` moved to
    an unkeyed ``to`` moves every instance, keys kept; otherwise the keys
    must be the ones written."""
    if src.resource is None:  # a module move: rewrite the module prefix
        n = len(src.modules)
        if not _module_prefix(src.modules, address.modules):
            return None
        (_, sk), (_, ak) = src.modules[-1], address.modules[n - 1]
        (tn, tk) = to.modules[-1]
        if sk is None and tk is None:
            last = (tn, ak)
        elif sk is None and ak is not None:
            return None
        else:
            last = (tn, tk)
        return TfAddress(to.modules[:-1] + (last,) + address.modules[n:], address.resource)
    if address.resource is None or address.modules != src.modules or address.resource[:3] != src.resource[:3]:
        return None
    assert to.resource is not None
    sk, ak, tk = src.resource[3], address.resource[3], to.resource[3]
    if sk is None and tk is None:
        return TfAddress(to.modules, (*to.resource[:3], ak))
    if sk != ak:
        return None
    return TfAddress(to.modules, to.resource)


# --------------------------------------------------------------------------- results

@dataclass(frozen=True)
class Adoption:
    address: str
    type: str
    backend: str
    identifier: dict[str, Any]
    tf: str
    source: str  # "plain identity" | "tfmap import" | "tfmap import, id parsed"

    def to_json(self) -> dict[str, Any]:
        return {"type": self.type, "backend": self.backend, "identifier": self.identifier, "tf": self.tf,
                "source": self.source}


@dataclass(frozen=True)
class Finding:
    """Something that needs a human. ``kind``: ``not_covered``,
    ``no_bundle``, ``unknown_type``, ``no_import_rule``, ``missing_identity``,
    ``sensitive_identifier``, ``split_node``, ``tainted``, ``deposed``,
    ``invalid_address``, ``duplicate_address``, ``parent_not_adopted``,
    ``moved_conflict``."""

    kind: str
    tf: str
    message: str
    address: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {k: v for k, v in (("kind", self.kind), ("tf", self.tf), ("message", self.message),
                                  ("address", self.address)) if v is not None}


@dataclass
class ImportResult:
    state: TfState
    adoptions: dict[str, Adoption] = field(default_factory=dict)
    folded: list[dict[str, Any]] = field(default_factory=list)      # {tf, parent, path, item?}
    skipped: list[dict[str, str]] = field(default_factory=list)     # {tf, reason}
    needs_human: list[Finding] = field(default_factory=list)
    secrets: list[dict[str, Any]] = field(default_factory=list)     # {tf, paths} / {output}
    warnings: list[str] = field(default_factory=list)
    backends_by_provider: dict[str, list[str]] = field(default_factory=dict)

    def report(self) -> dict[str, Any]:
        """The JSON report (no attribute value but identifiers)."""
        managed = sum(1 for i in self.state.instances if i.mode == "managed")
        return {
            "state": {"serial": self.state.serial, "lineage": self.state.lineage,
                      "terraform_version": self.state.terraform_version},
            "summary": {"instances": managed, "adopted": len({a.tf for a in self.adoptions.values()}),
                        "nodes": len(self.adoptions), "folded": len(self.folded), "skipped": len(self.skipped),
                        "needs_human": len(self.needs_human), "secrets": len(self.secrets)},
            "adoptions": {a: self.adoptions[a].to_json() for a in sorted(self.adoptions)},
            "folded": self.folded,
            "skipped": self.skipped,
            "needs_human": [f.to_json() for f in self.needs_human],
            "secrets": self.secrets,
            "warnings": self.warnings,
            "backends_by_provider": self.backends_by_provider,
        }


# --------------------------------------------------------------------------- templates (tfmap)

_REF = re.compile(r"\$\$|\$\{(?P<braced>[A-Za-z_*][A-Za-z0-9_*.-]*)\}|\$(?P<bare>[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_*][A-Za-z0-9_*-]*)*)")


class _Missing(Exception):
    def __init__(self, ref: str):
        super().__init__(ref)
        self.ref = ref


def _template_parts(template: str) -> list[str | tuple[str]]:
    """Literal text and ``(reference,)`` tuples."""
    parts: list[str | tuple[str]] = []
    pos = 0
    for m in _REF.finditer(template):
        if m.start() > pos:
            parts.append(template[pos:m.start()])
        if m.group(0) == "$$":
            parts.append("$")
        else:
            parts.append((m["braced"] or m["bare"],))
        pos = m.end()
    if pos < len(template):
        parts.append(template[pos:])
    merged: list[str | tuple[str]] = []
    for p in parts:
        if isinstance(p, str) and merged and isinstance(merged[-1], str):
            merged[-1] += p
        else:
            merged.append(p)
    return merged


def _tf_ref(ref: str) -> str:
    """A template reference as a Terraform attribute path (``tf.`` dropped);
    ``self.``/``item`` refer to the program, not to the state: refused."""
    if ref.startswith("tf."):
        return ref[3:]
    if ref == "item" or ref.startswith(("item.", "self.")):
        raise _Missing(ref)
    return ref


def _lookup(attributes: Mapping[str, Any], path: str) -> Any:
    value: Any = attributes
    for seg in path.split("."):
        if isinstance(value, list) and len(value) == 1:  # a single nested block
            value = value[0]
        if not isinstance(value, Mapping) or value.get(seg) is None:
            raise _Missing(path)
        value = value[seg]
    return value


def _render(template: str, attributes: Mapping[str, Any]) -> tuple[Any, set[str]]:
    """The template's value over ``attributes`` (a lone reference keeps its
    type) and the attribute paths it read. Raises _Missing."""
    parts = _template_parts(template)
    used: set[str] = set()
    values = []
    for p in parts:
        if isinstance(p, tuple):
            path = _tf_ref(p[0])
            used.add(path)
            values.append(_lookup(attributes, path))
        else:
            values.append(p)
    if len(parts) == 1 and isinstance(parts[0], tuple):
        return values[0], used
    out = ""
    for v in values:
        if isinstance(v, Mapping | list):
            raise _Missing(template)
        out += v if isinstance(v, str) else json.dumps(v)
    return out, used


def _parse_id(format_: Any, text: Any) -> dict[str, Any]:
    """The attributes an import id holds, by its format: a template parsed
    back (literal text separates the references) or ``{json: [...]}``."""
    if not isinstance(text, str):
        return {}
    if isinstance(format_, Mapping):
        try:
            doc = json.loads(text)
        except ValueError:
            return {}
        return {k: doc[k] for k in format_.get("json", []) if isinstance(doc, Mapping) and k in doc}
    parts = _template_parts(format_)
    pattern, names = "", []
    for i, p in enumerate(parts):
        if isinstance(p, tuple):
            try:
                names.append(_tf_ref(p[0]))
            except _Missing:
                return {}
            pattern += "(.+)" if i == len(parts) - 1 else "(.+?)"
        else:
            pattern += re.escape(p)
    m = re.fullmatch(pattern, text, re.DOTALL)
    if m is None:
        return {}
    return {n: m.group(j + 1) for j, n in enumerate(names) if "." not in n}


def _sensitive(paths: tuple[str, ...], used: set[str]) -> list[str]:
    hit = []
    for u in used:
        for p in paths:
            if p == u or p.startswith(u + ".") or p.startswith(u + "[") or u.startswith(p + "."):
                hit.append(u)
                break
    return sorted(hit)


# --------------------------------------------------------------------------- identities

def _identify(instance: Instance, node: Mapping[str, Any], bundles: Mapping[str, Any],
              address: str) -> tuple[dict[str, Any], str] | Finding:
    """The node's primary identifier from the instance, with its source, or
    the finding that stops it."""
    tf = instance.tf
    type_ref: str = node["type"]
    ns, local = type_ref.split(":", 1)
    bundle = bundles.get(ns)
    if bundle is None:
        return Finding("no_bundle", tf, f"{address}: no registry bundle pinned for namespace {ns!r} ({type_ref})",
                       address)
    if type_ref not in bundle:
        return Finding("unknown_type", tf, f"{address}: {type_ref} is not a type of the {ns} bundle", address)
    part = node.get("part")
    if part is None and local.split("@", 1)[0] == instance.type:
        primary = bundle.entry(type_ref).get("identity", {}).get("primary") or []
        if not primary or any(len(p) != 1 for p in primary):
            return Finding("no_import_rule", tf, f"{address}: {type_ref} has no top-level primary identifier "
                           f"({primary})", address)
        names = [p[0] for p in primary]
        missing = [n for n in names if instance.attributes.get(n) is None]
        if missing:
            return Finding("missing_identity", tf, f"{address}: the state has no {', '.join(missing)} for "
                           f"{type_ref}'s identity", address)
        hit = _sensitive(instance.sensitive, set(names))
        if hit:
            return Finding("sensitive_identifier", tf, f"{address}: the identity reads {', '.join(hit)}, marked "
                           "sensitive in the state: a secret is never written as an identifier", address)
        return {n: instance.attributes[n] for n in names}, "plain identity"
    if part is not None and part.startswith("split:"):
        return Finding("split_node", tf, f"{address}: a node split out of {part[6:]}: its identifier is not in "
                       "the Terraform state (tf-import ◆8)", address)
    tfmap = bundle.tfmap()
    entry = tfmap.types.get(instance.type) if tfmap is not None else None
    if entry is None:
        return Finding("no_import_rule", tf, f"{address}: the {ns} bundle's tfmap has no entry for "
                       f"{instance.type}", address)
    if part is None:
        rule = entry.get("import")
    else:
        suffix = part.split(":", 1)[1]
        extra = next((x for x in (entry.get("target", {}).get("extra") or []) if x.get("suffix") == suffix), None)
        rule = extra.get("import") if extra is not None else None
    if not rule:
        return Finding("no_import_rule", tf, f"{address}: the tfmap entry for {instance.type} has no import rule"
                       + (f" for {part}" if part else ""), address)
    attributes = dict(instance.attributes)
    source = "tfmap import"
    used: set[str] = set()
    parsed: dict[str, Any] | None = None
    identifier: dict[str, Any] = {}
    for prop, template in sorted(rule["identifier"].items()):
        try:
            value, read = _render(template, attributes)
        except _Missing:
            if parsed is None:  # attributes the state lacks: from the import id
                parsed = _parse_id(rule.get("id", "$id"), instance.attributes.get("id"))
                used.add("id")
                attributes.update({k: v for k, v in parsed.items() if attributes.get(k) is None})
                source = "tfmap import, id parsed"
            try:
                value, read = _render(template, attributes)
            except _Missing as exc:
                return Finding("missing_identity", tf, f"{address}: {prop} = {template!r} needs {exc.ref}, which "
                               "the state does not hold (nor its id)", address)
        used |= read
        identifier[prop] = value
    hit = _sensitive(instance.sensitive, used)
    if hit:
        return Finding("sensitive_identifier", tf, f"{address}: the identifier reads {', '.join(hit)}, marked "
                       "sensitive in the state: a secret is never written as an identifier", address)
    return identifier, source


# --------------------------------------------------------------------------- import

def _substitute(template: str, bound: Mapping[str, int | str], slugs: Mapping[str, Mapping[str, str]],
                key_rule: str) -> str:
    def one(m: re.Match[str]) -> str:
        name = m.group(1)
        value = bound[name]
        if isinstance(value, int):
            return str(value)
        if key_rule == "slug":
            return slugs[name][value]
        if not _KEY_CHARS.match(value):
            raise _Missing(value)
        return value

    return _ADDR_PLACEHOLDER.sub(one, template)


def import_state(state: TfState, address_map: Mapping[str, Any], bundles: Mapping[str, Any]) -> ImportResult:
    """Every managed instance of ``state`` matched through ``address_map``
    (explicit entries, then patterns; moved addresses followed; skips
    honoured) and identified through ``bundles`` (namespace → opened
    ``Bundle``, the project's pinned registries)."""
    entries = _load_map(address_map)
    result = ImportResult(state)
    for ns, digest in sorted((address_map.get("tfmaps") or {}).items()):
        bundle = bundles.get(ns)
        have = (bundle.manifest.get("files") or {}).get("tfmap.json") if bundle is not None else None
        if have != digest:
            result.warnings.append(f"the conversion used the {ns} tfmap {digest}; the pinned bundle's is "
                                   f"{have or 'absent'}: identifiers follow the pinned map's import rules")
    explicit = {e.address: e for e in entries if not e.address.has_placeholders() and "moved_to" not in e.doc
                and e.address.resource is not None}
    patterns = [e for e in entries if e.address.has_placeholders() and e.address.resource is not None]
    module_skips = [e for e in entries if e.address.resource is None and "skip" in e.doc]
    moves = [e for e in entries if e.moved_to is not None]
    present = {i.address for i in state.instances if i.deposed is None}

    def resolve(address: TfAddress) -> tuple[TfAddress, _Entry, dict[str, int | str]] | None:
        hops = 0
        while True:
            entry = explicit.get(address)
            if entry is not None:
                return address, entry, {}
            matches = [(e, b) for e in patterns if (b := _unify(e.address, address)) is not None]
            if len(matches) > 1:
                raise TfImportError("import.map_invalid", f"{address}: matched by several patterns "
                                    f"({', '.join(e.tf for e, _ in matches)})")
            if matches:
                return address, matches[0][0], matches[0][1]
            skip = next((e for e in module_skips if _module_prefix(e.address.modules, address.modules)), None)
            if skip is not None:
                return address, skip, {}
            target = next((to for m in moves if (to := _moved(address, m.address, m.moved_to)) is not None), None)
            if target is None or hops > len(moves):
                return None
            address, hops = target, hops + 1

    matched: list[tuple[Instance, _Entry, dict[str, int | str]]] = []
    for inst in state.instances:
        if inst.sensitive:
            result.secrets.append({"tf": inst.tf, "paths": list(inst.sensitive)})
        found = resolve(inst.address)
        if inst.mode == "data":
            reason = found[1].doc.get("skip", "data source") if found else "data source"
            result.skipped.append({"tf": inst.tf, "reason": reason})
            continue
        if found is None:
            result.needs_human.append(Finding("not_covered", inst.tf, f"{inst.tf}: no address map entry covers "
                                              "it: nobody manages it once Terraform is retired"))
            continue
        target, entry, bound = found
        if target != inst.address and target in present:
            result.needs_human.append(Finding("moved_conflict", inst.tf, f"{inst.tf} moved to {target}, which "
                                              "the state also holds"))
            continue
        if "skip" in entry.doc:
            result.skipped.append({"tf": inst.tf, "reason": entry.doc["skip"]})
            continue
        if inst.deposed is not None:
            result.needs_human.append(Finding("deposed", inst.tf, f"{inst.tf}: a deposed object (a failed "
                                              "create-before-destroy): let Terraform finish it first"))
            continue
        if inst.status == "tainted":
            result.needs_human.append(Finding("tainted", inst.tf, f"{inst.tf} is tainted: Terraform would "
                                              "replace it (terraform apply, or untaint it)"))
            continue
        matched.append((inst, entry, bound))
    for name in state.sensitive_outputs:
        result.secrets.append({"output": name})

    # for_each keys slugged per (entry, placeholder), collisions among the state's keys
    keys: dict[tuple[int, str], set[str]] = {}
    for _, entry, bound in matched:
        for name, value in bound.items():
            if isinstance(value, str):
                keys.setdefault((entry.index, name), set()).add(value)
    slugs = {k: slug_keys(sorted(v)) for k, v in keys.items()}

    providers: dict[str, set[str]] = {}
    folded: list[tuple[Instance, _Entry, str]] = []
    for inst, entry, bound in matched:
        entry_slugs = {name: slugs.get((entry.index, name), {}) for name in bound}
        rule = entry.doc.get("key", "verbatim")
        if "property_of" in entry.doc:
            try:
                parent = _substitute(entry.doc["property_of"]["address"], bound, entry_slugs, rule)
            except _Missing as exc:
                result.needs_human.append(Finding("invalid_address", inst.tf, f"{inst.tf}: key {exc.ref!r} is "
                                                  "outside 01's key charset and the entry keeps keys verbatim"))
                continue
            folded.append((inst, entry, parent))
            continue
        for node in entry.doc["nodes"]:
            try:
                address = _substitute(node["address"], bound, entry_slugs, rule)
            except _Missing as exc:
                result.needs_human.append(Finding("invalid_address", inst.tf, f"{inst.tf}: key {exc.ref!r} is "
                                                  "outside 01's key charset and the entry keeps keys verbatim"))
                continue
            if address in result.adoptions:
                result.needs_human.append(Finding("duplicate_address", inst.tf, f"{inst.tf} and "
                                                  f"{result.adoptions[address].tf} both map to {address}", address))
                continue
            outcome = _identify(inst, node, bundles, address)
            if isinstance(outcome, Finding):
                result.needs_human.append(outcome)
                continue
            identifier, source = outcome
            result.adoptions[address] = Adoption(address, node["type"], node["backend"], identifier, inst.tf, source)
            providers.setdefault(inst.provider, set()).add(node["backend"])
    for inst, entry, parent in folded:
        spec = entry.doc["property_of"]
        item: dict[str, Any] = {"tf": inst.tf, "parent": parent, "path": list(spec["path"])}
        if parent not in result.adoptions:
            result.needs_human.append(Finding("parent_not_adopted", inst.tf, f"{inst.tf} is folded into {parent}, "
                                              "which this import does not adopt", parent))
            continue
        if spec.get("item"):
            try:
                item["item"], _ = _render(spec["item"], inst.attributes)
            except _Missing as exc:
                result.needs_human.append(Finding("missing_identity", inst.tf, f"{inst.tf}: its item "
                                                  f"{spec['item']!r} needs {exc.ref}, which the state does not hold",
                                                  parent))
                continue
        result.folded.append(item)
    result.backends_by_provider = {p: sorted(b) for p, b in sorted(providers.items())}
    result.needs_human.sort(key=lambda f: (f.tf, f.kind, f.address or ""))
    result.skipped.sort(key=lambda s: s["tf"])
    result.folded.sort(key=lambda f: f["tf"])
    return result


# --------------------------------------------------------------------------- accounts (tf-import ◆6)

_PROVIDER_SOURCE = re.compile(r'provider\["([^"]+)"\]')


def provider_source(provider: str) -> str | None:
    """``provider["registry.terraform.io/hashicorp/aws"].ops`` → ``hashicorp/aws``."""
    m = _PROVIDER_SOURCE.search(provider)
    if m is None:
        return None
    parts = m.group(1).split("/")
    return "/".join(parts[-2:]) if len(parts) >= 2 else None


def parse_account(rule: Mapping[str, Any], value: Any) -> str | None:
    """The account an ``account_from`` format reads in ``value`` (each
    reference any text, possibly empty; the last one greedy), or None."""
    if not isinstance(value, str):
        return None
    parts = _template_parts(rule["format"])
    pattern, names = "", []
    last = max((i for i, p in enumerate(parts) if isinstance(p, tuple)), default=-1)
    for i, p in enumerate(parts):
        if isinstance(p, tuple):
            names.append(p[0])
            pattern += "(.*)" if i == last else "(.*?)"
        else:
            pattern += re.escape(p)
    m = re.fullmatch(pattern, value, re.DOTALL)
    if m is None or "account" not in names:
        return None
    return m.group(names.index("account") + 1) or None


@dataclass(frozen=True)
class AccountAnswer:
    """What the state says of one account config key."""

    key: str
    backends: tuple[str, ...]
    account: str | None        # None: no source, or sources disagree
    sources: tuple[str, ...]   # Terraform addresses read
    problem: str | None = None


def accounts(result: ImportResult, address_map: Mapping[str, Any],
             tfmaps: Mapping[str, Any]) -> list[AccountAnswer]:
    """Each key of the map's ``accounts`` (backend → config key) answered
    from the state: the tfmap's backend-fact data sources (``account``)
    read under the backend's Terraform provider(s), else the tfmap's
    ``account_from`` rule over those providers' managed instances (but
    the types it excludes). All
    answers must agree. ``tfmaps``: Terraform provider source
    (``hashicorp/aws``) → ``TfMap``. Account values are never in messages."""
    by_backend = {}
    for provider, backends in result.backends_by_provider.items():
        for backend in backends:
            by_backend.setdefault(backend, set()).add(provider)
    keys: dict[str, list[str]] = {}
    for backend, key in sorted((address_map.get("accounts") or {}).items()):
        keys.setdefault(key, []).append(backend)
    out: list[AccountAnswer] = []
    instances = result.state.instances
    for key, backends in sorted(keys.items()):
        providers = set().union(*(by_backend.get(b, set()) for b in backends))
        found: dict[str, set[str]] = {}  # account → addresses
        for inst in instances:
            if inst.mode != "data" or inst.provider not in providers:
                continue
            tfmap = tfmaps.get(provider_source(inst.provider) or "")
            entry = (tfmap.data_sources if tfmap is not None else {}).get(inst.type) or {}
            for attr, fact in ((entry.get("target") or {}).get("backend") or {}).items():
                value = inst.attributes.get(attr)
                if fact == "account" and isinstance(value, str) and value:
                    found.setdefault(value, set()).add(inst.tf)
        if not found:
            for inst in instances:
                if inst.mode != "managed" or inst.provider not in providers or inst.deposed:
                    continue
                tfmap = tfmaps.get(provider_source(inst.provider) or "")
                rule = getattr(tfmap, "account_from", None) if tfmap is not None else None
                if rule and inst.type not in (rule.get("exclude") or ()):  # exclude: attr names no own account
                    account = parse_account(rule, inst.attributes.get(rule["attr"]))
                    if account:
                        found.setdefault(account, set()).add(inst.tf)
        sources = tuple(sorted(set().union(*found.values()))) if found else ()
        if len(found) == 1:
            out.append(AccountAnswer(key, tuple(backends), next(iter(found)), sources))
        elif not found:
            why = ("no resource of this import uses its backend(s)" if not providers else
                   "the state holds no caller-identity data source of its provider and no resource whose "
                   "attribute names an account (the tfmap's account_from)")
            out.append(AccountAnswer(key, tuple(backends), None, (), f"{key} ({', '.join(backends)}): {why}: "
                                     "set it by hand"))
        else:
            out.append(AccountAnswer(key, tuple(backends), None, sources,
                                     f"{key} ({', '.join(backends)}): the state names {len(found)} different "
                                     f"accounts ({', '.join(sources)}): set it by hand"))
    return out


# --------------------------------------------------------------------------- where the state is

@dataclass(frozen=True)
class StateSource:
    """A state to read: ``path`` (local) or ``bucket``/``key`` (S3)."""

    shown: str  # for messages and the adoption file: a path or an s3:// URL, never credentials
    path: Path | None = None
    bucket: str | None = None
    key: str | None = None
    region: str | None = None
    endpoint: str | None = None


def _s3_source(bucket: str, key: str, region: str | None, endpoint: str | None) -> StateSource:
    from urllib.parse import urlencode

    query = urlencode({k: v for k, v in (("region", region), ("endpoint", endpoint)) if v})
    return StateSource(f"s3://{bucket}/{key}" + (f"?{query}" if query else ""), None, bucket, key, region, endpoint)


def state_source(state: str | None, address_map: Mapping[str, Any], map_dir: Path, *,
                 workspace: str | None = None, cwd: Path | None = None) -> StateSource:
    """``--state`` (a path, or ``s3://bucket/key?region=…&endpoint=…``), else
    the map's ``state`` (its local paths relative to ``source.root``, from
    the map's directory), with ``--workspace`` (map's backend only)."""
    from urllib.parse import parse_qs, urlparse

    if state is not None:
        if workspace not in (None, "default"):
            raise TfImportError("import.state_invalid", "--workspace selects a workspace of the map's backend; "
                                "--state names the state itself")
        if state.startswith("s3://"):
            u = urlparse(state)
            q = parse_qs(u.query)
            if not u.netloc or not u.path.strip("/"):
                raise TfImportError("import.state_invalid", f"{state}: expected s3://<bucket>/<key>")
            return _s3_source(u.netloc, u.path.lstrip("/"), (q.get("region") or [None])[0],
                              (q.get("endpoint") or [None])[0])
        path = (cwd or Path.cwd()) / state
        return StateSource(state, path)
    backend = address_map.get("state")
    if backend is None:
        raise TfImportError("import.state_invalid", "the address map records no Terraform backend (a conversion "
                            "older than its state field): name the state with --state")
    ws = workspace or "default"
    if backend["backend"] == "s3":
        key = backend["key"] if ws == "default" else \
            f"{backend.get('workspace_key_prefix', 'env:')}/{ws}/{backend['key']}"
        return _s3_source(backend["bucket"], key, backend.get("region"), backend.get("endpoint"))
    root = (map_dir / address_map["source"]["root"]).resolve()
    rel = backend.get("path", "terraform.tfstate") if ws == "default" else \
        f"{backend.get('workspace_dir', 'terraform.tfstate.d')}/{ws}/terraform.tfstate"
    path = root / rel
    try:
        shown = str(path.relative_to((cwd or Path.cwd()).resolve()))
    except ValueError:
        shown = str(path)
    return StateSource(shown, path)


def fetch_state(source: StateSource, *, client: Any = None) -> TfState:
    """Read the state: a file, or one S3 ``GetObject`` with the ambient AWS
    credentials (tf-import ◆5). Read only: no lock is taken or read."""
    if source.path is not None:
        if not source.path.is_file():
            raise TfImportError("import.state_unreadable", f"{source.shown}: no such file")
        return read_state(source.path)
    if client is None:
        import boto3
        from botocore.config import Config

        client = boto3.client("s3", region_name=source.region or "us-east-1", endpoint_url=source.endpoint,
                              config=Config(s3={"addressing_style": "path"} if source.endpoint else {},
                                            retries={"max_attempts": 4, "mode": "standard"}))
    try:
        body = client.get_object(Bucket=source.bucket, Key=source.key)["Body"].read()
    except Exception as exc:  # noqa: BLE001 - botocore's errors: named, never with credentials
        code = getattr(exc, "response", {}).get("Error", {}).get("Code") if hasattr(exc, "response") else None
        raise TfImportError("import.state_unreadable",
                            f"{source.shown}: {code or exc.__class__.__name__}"
                            + ("" if code else f" ({exc})")) from None
    try:
        doc = json.loads(body)
    except ValueError as exc:
        raise TfImportError("import.state_invalid", f"{source.shown}: {exc}") from None
    return parse_state(doc)
