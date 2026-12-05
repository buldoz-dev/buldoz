"""The only place the conformance suite touches an implementation.

Build-order constraint 1: the suite drives the engine from outside. Until the
`bdz` CLI exists (step 6), these functions call the Python prototype
in-process. When it does, each one becomes a subprocess call
(`bdz internal canonicalize`, `bdz internal validate-ir`, ...) and the tests do
not change — which is also how the Rust engine will run this suite.
"""

from __future__ import annotations

from typing import Any

from buldoz_core import canonicalize as _canonicalize
from buldoz_core.ir import semantic_hash as _semantic_hash
from buldoz_core.ir import validate_ir as _validate_ir
from buldoz_core.jcs import CanonicalizationError
from buldoz_core.registry import Bundle, RegistryError, write_bundle


class Rejected(Exception):
    """The implementation refused the input (e.g. non-I-JSON for JCS)."""


def canonicalize(value: Any) -> bytes:
    try:
        return _canonicalize(value)
    except CanonicalizationError as exc:
        raise Rejected(str(exc)) from exc


def validate_ir(doc: Any) -> list[dict[str, Any]]:
    """Diagnostics as plain data: ``[{"code", "path", "message", "origin", "related"}]``."""
    return [
        {
            "code": d.code,
            "path": list(d.path),
            "message": d.message,
            "origin": d.origin,
            "related": list(d.related),
        }
        for d in _validate_ir(doc)
    ]


def semantic_hash(doc: dict[str, Any]) -> str:
    return _semantic_hash(doc)


class RegistryRejected(Rejected):
    """A bundle was refused; ``codes`` are the registry.* diagnostic codes."""

    def __init__(self, codes: list[str], message: str):
        super().__init__(message)
        self.codes = codes


class _BundleView:
    def __init__(self, bundle: Bundle):
        self._bundle = bundle
        self.root, self.ns, self.version = bundle.root, bundle.ns, bundle.version

    def types(self) -> list[str]:
        return self._bundle.types()

    def entry(self, type_name: str) -> dict[str, Any]:
        try:
            return self._bundle.entry(type_name)
        except RegistryError as exc:
            raise RegistryRejected([d.code for d in exc.diagnostics], str(exc)) from exc


def open_bundle(path: str, expected_root: str | None = None) -> _BundleView:
    try:
        return _BundleView(Bundle.open(path, expected_root=expected_root))
    except RegistryError as exc:
        raise RegistryRejected([d.code for d in exc.diagnostics], str(exc)) from exc


def build_bundle(out_dir: str, ns: str, version: str, entries: list[dict[str, Any]]) -> str:
    """Write a bundle of compiled entries; returns the root hash."""
    return write_bundle(out_dir, ns=ns, version=version, entries=entries)
