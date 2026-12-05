"""Registry bundles (docs/specs/m0/11-registry-format.md § Build output).

A bundle is a directory::

    manifest.json            ns, version, root, files {path: hash}, layers, engine
    index.json               {type: entry hash}, stored as its JCS bytes
    types/<hex>.json         one compiled entry per type, stored as its JCS bytes
    normalizers/vectors.json test vectors of every referenced normalizer
    provenance.json          where each field came from

``Bundle.open`` reads only ``manifest.json`` and ``index.json`` and checks
that the root hash is the hash of the index (and, if given, the root pinned
by the IR / lock file). Type entries are read on first use, checked against
their index hash and validated against registry-entry.schema.json, then
cached: startup cost grows with the types a program uses, not with the size
of the provider (RG-03).

``write_bundle`` produces a bundle from already-compiled entries,
deterministically. Merging layers into entries (overrides, provenance) is
the registry build tool of build-order step 16.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from .diagnostics import Diagnostic, ValidationFailed
from .hashing import digest, digest_bytes
from .jcs import canonicalize

__all__ = ["Bundle", "RegistryError", "registry_entry_schema", "write_bundle"]

MANIFEST_VERSION = 1


class RegistryError(ValidationFailed):
    """A bundle that cannot be trusted or used; carries diagnostics with codes:

    registry.manifest_invalid    manifest.json missing or malformed
    registry.root_mismatch       root != hash(index), or != the pinned root
    registry.index_invalid       index.json malformed or not stored as JCS bytes
    registry.unknown_type        the type is not in the index
    registry.entry_missing       types/<hex>.json absent
    registry.entry_hash_mismatch entry content does not match its index hash
    registry.entry_invalid       entry fails registry-entry.schema.json
    registry.entry_type_mismatch entry's "type" differs from its index key
    registry.file_hash_mismatch  a side file differs from manifest.files
    """

    @classmethod
    def one(cls, code: str, message: str, path: tuple = ()) -> RegistryError:
        return cls([Diagnostic(code, message, path)])


@cache
def registry_entry_schema() -> dict[str, Any]:
    """Packaged copy of docs/specs/m0/registry-entry.schema.json (kept identical by a test)."""
    text = resources.files("buldoz_core").joinpath("schemas/registry-entry.schema.json").read_text("utf-8")
    return json.loads(text)


@cache
def _entry_validator() -> Draft202012Validator:
    return Draft202012Validator(registry_entry_schema())


def _hex(entry_hash: str) -> str:
    return entry_hash.split(":", 1)[1]


@dataclass
class Bundle:
    """An opened, root-verified bundle. Entries load lazily."""

    path: Path
    manifest: dict[str, Any]
    index: dict[str, str]
    _entries: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)
    # Test hook: called with every file path the bundle reads (RG-03 counts reads).
    on_read: Callable[[Path], None] | None = field(default=None, repr=False)

    # ------------------------------------------------------------------ opening

    @classmethod
    def open(
        cls,
        path: str | Path,
        *,
        expected_root: str | None = None,
        on_read: Callable[[Path], None] | None = None,
    ) -> Bundle:
        path = Path(path)

        def read(name: str) -> bytes:
            file = path / name
            if on_read:
                on_read(file)
            return file.read_bytes()

        try:
            manifest = json.loads(read("manifest.json"))
        except (OSError, ValueError) as exc:
            raise RegistryError.one("registry.manifest_invalid", f"{path}/manifest.json: {exc}") from None
        for key in ("ns", "version", "root"):
            if not isinstance(manifest.get(key), str):
                raise RegistryError.one("registry.manifest_invalid", f"manifest.json lacks {key!r}", (key,))

        try:
            raw_index = read("index.json")
            index = json.loads(raw_index)
        except (OSError, ValueError) as exc:
            raise RegistryError.one("registry.index_invalid", f"{path}/index.json: {exc}") from None
        if not isinstance(index, dict) or not all(isinstance(v, str) for v in index.values()):
            raise RegistryError.one("registry.index_invalid", "index.json must map type names to entry hashes")
        if canonicalize(index) != raw_index.rstrip(b"\n"):
            raise RegistryError.one("registry.index_invalid", "index.json is not stored as its JCS bytes")

        root = digest(index)
        if manifest["root"] != root:
            raise RegistryError.one(
                "registry.root_mismatch", f"manifest root {manifest['root']} != hash of index {root}", ("root",)
            )
        if expected_root is not None and expected_root != root:
            raise RegistryError.one(
                "registry.root_mismatch", f"bundle root {root} != pinned root {expected_root}", ("root",)
            )
        return cls(path, manifest, index, on_read=on_read)

    # ------------------------------------------------------------------ accessors

    @property
    def ns(self) -> str:
        return self.manifest["ns"]

    @property
    def version(self) -> str:
        return self.manifest["version"]

    @property
    def root(self) -> str:
        return self.manifest["root"]

    def types(self) -> list[str]:
        return sorted(self.index)

    def __contains__(self, type_name: str) -> bool:
        return type_name in self.index

    def entry(self, type_name: str) -> dict[str, Any]:
        """The compiled entry of ``type_name``, verified on first access."""
        cached = self._entries.get(type_name)
        if cached is not None:
            return cached
        expected = self.index.get(type_name)
        if expected is None:
            raise RegistryError.one(
                "registry.unknown_type", f"{type_name!r} is not in registry {self.ns}@{self.version}"
            )
        file = self.path / "types" / f"{_hex(expected)}.json"
        try:
            if self.on_read:
                self.on_read(file)
            entry = json.loads(file.read_bytes())
        except FileNotFoundError:
            raise RegistryError.one("registry.entry_missing", f"{file} is missing") from None
        actual = digest(entry)
        if actual != expected:
            raise RegistryError.one(
                "registry.entry_hash_mismatch", f"{type_name}: entry hash {actual} != index {expected}"
            )
        errors = sorted(_entry_validator().iter_errors(entry), key=lambda e: list(e.absolute_path))
        if errors:
            raise RegistryError(
                [Diagnostic("registry.entry_invalid", f"{type_name}: {e.message}", tuple(e.absolute_path)) for e in errors]
            )
        if entry.get("type") != type_name:
            raise RegistryError.one(
                "registry.entry_type_mismatch", f"index key {type_name!r} but entry type {entry.get('type')!r}"
            )
        self._entries[type_name] = entry
        return entry

    def side_file(self, relpath: str) -> Any:
        """A side file (normalizer vectors, provenance), checked against manifest.files."""
        expected = self.manifest.get("files", {}).get(relpath)
        file = self.path / relpath
        if self.on_read:
            self.on_read(file)
        data = file.read_bytes()
        value = json.loads(data)
        if expected is not None and expected not in (digest_bytes(data), digest(value)):
            raise RegistryError.one("registry.file_hash_mismatch", f"{relpath} does not match manifest.files")
        return value


def write_bundle(
    out_dir: str | Path,
    *,
    ns: str,
    version: str,
    entries: Iterable[Mapping[str, Any]],
    vectors: Mapping[str, Any] | None = None,
    provenance: Mapping[str, Any] | None = None,
    layers: list[dict[str, Any]] | None = None,
) -> str:
    """Write a bundle of compiled ``entries``; return its root hash.

    Deterministic: the same entries always give byte-identical files and the
    same root (RG-01). Entries are validated against the schema first."""
    out = Path(out_dir)
    (out / "types").mkdir(parents=True, exist_ok=True)
    index: dict[str, str] = {}
    for entry in entries:
        errors = list(_entry_validator().iter_errors(entry))
        if errors:
            raise RegistryError(
                [Diagnostic("registry.entry_invalid", f"{entry.get('type')}: {e.message}", tuple(e.absolute_path)) for e in errors]
            )
        type_name = entry["type"]
        if type_name in index:
            raise RegistryError.one("registry.index_invalid", f"type {type_name!r} given twice")
        entry_hash = digest(entry)
        index[type_name] = entry_hash
        (out / "types" / f"{_hex(entry_hash)}.json").write_bytes(canonicalize(entry))
    index = dict(sorted(index.items()))
    (out / "index.json").write_bytes(canonicalize(index))
    root = digest(index)

    files: dict[str, str] = {}
    side = {
        "normalizers/vectors.json": vectors or {"vectors_version": 1, "normalizers": {}},
        "provenance.json": provenance or {"provenance_version": 1, "entries": {}},
    }
    for relpath, value in side.items():
        target = out / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        data = canonicalize(value)
        target.write_bytes(data)
        files[relpath] = digest_bytes(data)
    manifest = {
        "manifest_version": MANIFEST_VERSION,
        "ns": ns,
        "version": version,
        "root": root,
        "files": files,
        "layers": layers or [],
        "engine": {"registry_entry": "0.1"},
    }
    (out / "manifest.json").write_bytes(canonicalize(manifest))
    return root
