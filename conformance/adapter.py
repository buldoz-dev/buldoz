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


# ---------------------------------------------------------------------------- synth (06, SY-*)


class SynthFailed(Exception):
    """Synth failed; ``code`` is the 06 error code (LockMiss, Timeout, InvalidIR, NoEmit, ...)."""

    def __init__(self, code: str, message: str, data: Any, logs: list, resolver_calls: list, stderr: str):
        super().__init__(f"{code}: {message}")
        self.code, self.data, self.logs, self.resolver_calls, self.stderr = code, data, logs, resolver_calls, stderr


def synth(entry: str, *, hello: dict[str, Any], answers: dict[str, Any], lock_path: str,
          mode: str = "resolve", timeout: float = 30.0) -> dict[str, Any]:
    """Run one synth of ``entry`` with a resolver answering from ``answers``
    (plain JSON, see buldoz_engine.resolver.StaticResolver). Returns
    ``{ir, ir_hash, lock_hash, consumed, logs, resolver_calls, lock_written}``."""
    from buldoz_engine import LockFile, StaticResolver, SynthError, run_synth

    resolver = StaticResolver(answers=answers)
    lock = LockFile.load(lock_path)
    try:
        result = run_synth(entry, hello=hello, resolver=resolver, lock=lock, mode=mode, timeout=timeout)
    except SynthError as exc:
        raise SynthFailed(exc.code, exc.message, exc.data, exc.logs, resolver.calls, exc.stderr) from exc
    return {"ir": result.ir, "ir_hash": result.ir_hash, "lock_hash": result.lock_hash, "consumed": result.consumed,
            "logs": result.logs, "resolver_calls": resolver.calls, "lock_written": result.lock_written}


# --------------------------------------------------------------------------- planner (step 7)


def normalize(ref: Any, value: Any, args: dict[str, Any] | None = None, ctx: dict[str, Any] | None = None) -> Any:
    """Apply one normalizer reference (11 § Catalog)."""
    from buldoz_engine.normalize import NormalizerError, apply

    try:
        return apply(ref, value, args, ctx)
    except NormalizerError as exc:
        raise Rejected(str(exc)) from exc


def resolve_autoname(case: dict[str, Any]) -> str:
    """Resolve an ``autoname`` IR value (12 § A5) from a vector-shaped case."""
    from buldoz_engine.autoname import AutonameError
    from buldoz_engine.autoname import resolve_autoname as _resolve_autoname

    try:
        return _resolve_autoname(
            case["value"], case["spec"], store_id=case["store_id"], stack=case["stack"], address=case["address"],
            generation=case["generation"], props=case.get("props"), ctx=case.get("ctx"),
        )
    except AutonameError as exc:
        raise Rejected(str(exc)) from exc


def resolve_ir(ir: dict[str, Any], bundles: dict[str, str]) -> tuple[dict[str, Any], list[str]]:
    """Registry layer + type pinning (01): (resolved IR, sorted diagnostic codes)."""
    from buldoz_engine.resolve import resolve

    registries = {ns: Bundle.open(path) for ns, path in bundles.items()}
    resolved, diags = resolve(ir, registries)
    return resolved, sorted({d.code for d in diags})


# --------------------------------------------------------------------------- planner (step 7)


class PlanRejected(Rejected):
    """The planner refused; ``codes`` are plan.* diagnostic codes."""

    def __init__(self, codes: list[str], message: str, artifact: dict[str, Any] | None = None):
        super().__init__(message)
        self.codes = codes
        self.artifact = artifact


def plan(ir: dict[str, Any], *, rows: list[dict[str, Any]] | None, registries: dict[str, str],
         store_id: str, **kwargs: Any) -> dict[str, Any]:
    """Pure planner: IR + rows (store wire form) + bundles (ns -> path) → artifact."""
    from buldoz_engine.plan import PlanError
    from buldoz_engine.plan import plan as _plan

    bundles = {ns: Bundle.open(path) for ns, path in registries.items()}
    try:
        return _plan(ir, rows=rows or [], registries=bundles, store_id=store_id, **kwargs)
    except PlanError as exc:
        raise PlanRejected([d.code for d in exc.diagnostics], str(exc), exc.artifact) from exc


def known(ir: dict[str, Any], *, rows: list[dict[str, Any]] | None, registries: dict[str, str],
          store_id: str, params: dict[str, Any]) -> dict[str, Any]:
    """The planner's answer to a synth `known` request."""
    from buldoz_engine.knowledge import Knowledge

    bundles = {ns: Bundle.open(path) for ns, path in registries.items()}
    nodes = {n["address"]: n for n in ir["resources"]}
    entries = {a: bundles[n["type"].split(":", 1)[0]].entry(n["type"]) for a, n in nodes.items()}
    ctx = {a: {k: ir["backends"][n["backend"]]["config"].get(k, "") for k in ("partition", "account", "region")}
           for a, n in nodes.items()}
    rowmap = {r["address"]: r["data"] for r in rows or []}
    return Knowledge(nodes=nodes, entries=entries, ctx=ctx, rows=rowmap, observations=None,
                     store_id=store_id, stack=ir["stack"]).known(params)
