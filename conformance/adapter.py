"""The only place the conformance suite touches an implementation.

Build-order constraint 1: the suite drives the engine from outside. Until the
`bdz` CLI exists (step 6), these functions call the Python prototype
in-process. When it does, each one becomes a subprocess call
(`bdz internal canonicalize`, `bdz internal validate-ir`, ...) and the tests do
not change — which is also how the Rust engine will run this suite.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from buldoz_core import canonicalize as _canonicalize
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
    """01 § Document envelope: without program, diagnostics and every origin
    (nodes' and, 20, function calls')."""
    from buldoz_engine.functions import semantic_hash as _engine_semantic_hash

    return _engine_semantic_hash(doc)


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


class RegistryBuildFailed(Exception):
    """The registry build tool refused the layers; ``codes`` are its diagnostic codes."""

    def __init__(self, codes: list[str], messages: list[str]):
        super().__init__("\n".join(messages))
        self.codes, self.messages = codes, messages


def registry_build(layers: list[tuple[str, str]], *, ns: str, version: str, out_dir: str,
                   backend_defaults: dict[str, Any] | None = None) -> str:
    """``bdz-registry build`` (11 § Layers): ``layers`` = [(layer name, directory)],
    a directory being overlay files (YAML/JSON) or, for ``generated:cfn``,
    CloudFormation schemas; ``backend_defaults``: ``--backend-default`` (11 §
    Build output). Returns the bundle root; raises RegistryBuildFailed."""
    from buldoz_registry import BuildError, build, cfn_layer, load_layer

    loaded = [cfn_layer(d, ns=ns) if name == "generated:cfn" else load_layer(name, d) for name, d in layers]
    try:
        return build(loaded, ns=ns, version=version, out_dir=out_dir, backend_defaults=backend_defaults).root
    except BuildError as exc:
        raise RegistryBuildFailed([d.code for d in exc.diagnostics], [str(d) for d in exc.diagnostics]) from exc


def fake_backend_defaults() -> dict[str, Any]:
    """The fake registry's ``backend_defaults`` (``partition: fake``), for a
    bundle rebuilt from its types: they live in its manifest, not in a layer."""
    path = Path(__file__).resolve().parents[1] / "docs" / "specs" / "m0" / "fake-registry" / "manifest.json"
    return dict(json.loads(path.read_text("utf-8"))["backend_defaults"])


def registry_base(layers: list[tuple[str, str]], *, ns: str, type_name: str, point: str) -> str | None:
    """The ``override.base`` an overlay must carry to replace ``point`` (``bdz-registry base``)."""
    from buldoz_registry import base_of, cfn_layer, load_layer

    loaded = [cfn_layer(d, ns=ns) if name == "generated:cfn" else load_layer(name, d) for name, d in layers]
    return base_of(loaded, type_name, point)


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


def call_function(ref: str, args: list[Any]) -> Any:
    """Evaluate one pinned function call over plain JSON arguments (20 §
    Catalog: the built-in ``buldoz::`` functions); a refusal raises Rejected."""
    from buldoz_engine.functions import FunctionFailed, Functions

    try:
        return Functions().call(ref, args)
    except FunctionFailed as exc:
        raise Rejected(str(exc)) from exc


def builtin_functions_root() -> str:
    """The root of the engine's built-in ``buldoz`` functions bundle (an IR pins it in ``registries.buldoz``)."""
    from buldoz_engine.functions import builtin_bundle

    return builtin_bundle().root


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


def plan_counting_functions(ir: dict[str, Any], *, rows: list[dict[str, Any]] | None, registries: dict[str, str],
                            store_id: str, **kwargs: Any) -> tuple[dict[str, Any], int]:
    """``plan``, and how many function evaluations it ran (20 § Evaluation:
    memoized by argument hash, so the distinct calls)."""
    from buldoz_engine.functions import Functions

    functions = Functions({ns: Bundle.open(path) for ns, path in registries.items()})
    settings = {**kwargs.pop("settings", {}), "_functions": functions}
    artifact = plan(ir, rows=rows, registries=registries, store_id=store_id, settings=settings, **kwargs)
    return artifact, functions.implementations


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


# --------------------------------------------------------------------------- engine (step 8)


def run(program: str, *, stack: str, store_path: str, providers: dict[str, Any], registries: dict[str, str],
        config: dict[str, Any] | None = None, secrets: dict[str, Any] | None = None,
        answers: dict[str, Any] | None = None, plan_only: bool = False, project: str = "shop",
        settings: dict[str, Any] | None = None, strict: bool = False, recover_only: bool = False,
        refresh: str = "auto", refresh_only: bool = False, no_secrets: bool = False,
        store_read_only: bool = False, mode: str = "resolve",
        lock_path: str | None = None) -> dict[str, Any]:
    """One engine run (synth → observe → plan → execute) against a SQLite
    store at ``store_path`` (created if missing). ``providers``: kind ->
    ``{"command": [...], "env": {...}}``. ``refresh``: auto | full | none (09);
    ``refresh_only``: ``bdz refresh``; ``no_secrets``: ``--no-secrets`` (10);
    ``store_read_only``: the store is handed with read access only (CR-03:
    state_write credentials absent). ``settings["credentials"]``: 13's
    ``[credentials]`` table. Returns plain data:
    ``{status, plan_hash, run_id, actions, outcomes, summary, message, …}``."""
    from buldoz_engine.run import run as _run
    from buldoz_store.api import ReadOnlyStore
    from buldoz_store.sqlite import SQLiteStore

    opened = SQLiteStore.open(store_path, auto_init=True)
    store = ReadOnlyStore(opened) if store_read_only else opened
    try:
        result = _run(program, stack=stack, store=store, providers=providers, registries=registries,
                      project=project, config=config, secrets=secrets, answers=answers, settings=settings,
                      plan_only=plan_only, strict=strict, recover_only=recover_only, refresh=refresh,
                      refresh_only=refresh_only, no_secrets=no_secrets, mode=mode, lock_path=lock_path)
    finally:
        opened.close()
    return {"status": result.status, "plan_hash": result.plan_hash, "run_id": result.run_id,
            "actions": result.actions, "outcomes": result.outcomes, "summary": result.plan["summary"],
            "stats": result.execution.stats if result.execution is not None else {},
            "message": result.message, "refresh": result.plan.get("inputs", {}).get("refresh"),
            "preconditions": result.plan.get("preconditions", {}), "inputs": result.plan.get("inputs", {}),
            "recovery": result.recovery.to_dict() if result.recovery is not None else None,
            "suspects": result.execution.suspects if result.execution is not None else [],
            # 16 (step 14b): export changes, what the stack reads, the IR's reads and hash
            "exports": result.plan.get("exports", []), "stack_reads": result.plan.get("stack_reads", []),
            "ir_stack_reads": (result.ir or {}).get("stack_reads", []),
            "ir_hash": result.plan.get("inputs", {}).get("ir_hash"),
            "execution": result.execution.summary if result.execution is not None else None,
            # 18 (M7.3): the plan artifact's `permissions` field, the pre-apply check's result
            "permissions": result.plan.get("permissions"), "permissions_check": result.permissions_check}


def exports(store_path: str, stack: str) -> tuple[dict[str, Any], int | None]:
    """The stored export set of ``stack`` and its version (16: definitions, no values)."""
    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(store_path)
    try:
        return store.get_exports(stack)
    finally:
        store.close()


def readers(store_path: str, stack: str) -> dict[str, list[dict[str, Any]]]:
    """``readers`` entries of producer ``stack``: consumer -> entries (16)."""
    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(store_path)
    try:
        return store.list_readers(stack)
    finally:
        store.close()


def rebuild(program: str | None, *, stack: str, store_path: str, providers: dict[str, Any],
            registries: dict[str, str], backends: dict[str, Any] | None = None,
            config: dict[str, Any] | None = None, secrets: dict[str, Any] | None = None,
            answers: dict[str, Any] | None = None, project: str = "shop", settings: dict[str, Any] | None = None,
            dry_run: bool = False, prune: bool = False, store_id: str | None = None) -> dict[str, Any]:
    """``bdz state rebuild`` (03 § Rebuild, step 13) against a SQLite store at
    ``store_path``. ``program`` None: without the IR (``backends`` then names
    the backend instances). ``store_id``: create a missing store under that
    id (``bdz state init --store-id``). Returns the report as plain data:
    ``{status, run_id, rows, kept, conflicts, vanished, moved, partial, unproven, coverage, message}``."""
    from buldoz_engine.rebuild import rebuild as _rebuild
    from buldoz_store.sqlite import SQLiteStore

    if store_id is not None and not Path(store_path).exists():
        SQLiteStore.init(store_path, {"store_id": store_id}).close()
    store = SQLiteStore.open(store_path, auto_init=True)
    try:
        report = _rebuild(program, stack=stack, store=store, providers=providers, registries=registries,
                          backends=backends, project=project, config=config, secrets=secrets, answers=answers,
                          settings=settings, dry_run=dry_run, prune=prune)
    finally:
        store.close()
    return report.to_dict()


def engine_process(command: str, job: dict[str, Any], job_path: str, fault: str | None = None,
                   env: dict[str, str] | None = None):
    """Start the engine as its own process (step 9: crash tests SIGKILL it):
    ``command`` is ``run`` or ``recover``; ``job`` is written to ``job_path``.
    ``fault`` sets ``BULDOZ_FAULT`` (07 § Fault hooks). The process leads its
    own process group, so killing the group also kills the providers it
    started (a whole-host crash). Returns the ``subprocess.Popen``."""
    import os
    import subprocess
    import sys

    Path(job_path).write_text(json.dumps(job), "utf-8")
    full_env = {**os.environ, **(env or {}), "BULDOZ_TEST_FAULTS": "1"}
    full_env.pop("BULDOZ_FAULT", None)
    if fault:
        full_env["BULDOZ_FAULT"] = fault
    return subprocess.Popen([sys.executable, "-m", "buldoz_engine", command, "--job", job_path], env=full_env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)


def engine_command(command: str, job: dict[str, Any], job_path: str, *args: str,
                   timeout: float = 300) -> tuple[int, dict[str, Any], str]:
    """Run ``python -m buldoz_engine <command> --job <job_path> <args…>`` to
    completion in a fresh process (step 10: ``plan`` writes a plan file,
    ``apply --plan`` applies one). Returns ``(exit status, JSON result, stderr)``."""
    import os
    import subprocess
    import sys

    Path(job_path).write_text(json.dumps(job), "utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("BULDOZ_FAULT", "BULDOZ_TEST_FAULTS")}
    proc = subprocess.run([sys.executable, "-m", "buldoz_engine", command, "--job", job_path, *args],
                          env=env, capture_output=True, timeout=timeout, cwd=str(Path(job_path).parent))
    out = proc.stdout.decode().strip().splitlines()
    return proc.returncode, (json.loads(out[-1]) if out else {}), proc.stderr.decode()


def journal(store_path: str, run_id: str) -> list[dict[str, Any]]:
    """Every journal entry of a run, in order."""
    from buldoz_store.api import NotFound
    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(store_path)
    entries = []
    try:
        seq = 1
        while True:
            try:
                entry, _ = store.get_journal(run_id, seq)
            except NotFound:
                return entries
            entries.append(entry)
            seq += 1
    finally:
        store.close()


def state(store_path: str, stack: str, include_gone: bool = True) -> dict[str, dict[str, Any]]:
    """Rows of ``stack`` by address (wire form)."""
    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(store_path)
    try:
        return {r.address: r.to_wire() for r in store.list_resources(stack, include_gone=include_gone)}
    finally:
        store.close()


def store_info(store_path: str, stack: str, run_id: str | None = None) -> dict[str, Any]:
    """``{store_id, open_journal, run}`` of a SQLite store."""
    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(store_path)
    try:
        return {"store_id": store.meta()[0]["store_id"], "open_journal": store.open_journal(stack),
                "run": store.get_run(run_id) if run_id else None}
    finally:
        store.close()


def patch_row(store_path: str, stack: str, address: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Overwrite fields of a row's data under an exclusive lease (test seeding:
    e.g. the ``applied_unknown`` rows `rebuild` leaves, before step 13 exists).
    Returns the row (wire form) after the write."""
    import os
    import socket

    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(store_path)
    try:
        lease = store.acquire(stack, "", "exclusive", {"run_id": "test-seed", "host": socket.gethostname(),
                                                       "pid": os.getpid()}, 30.0)
        try:
            row = store.get_resource(stack, address)
            data = {**row.data, **patch}
            return store.put_resource(stack, address, data, row.row_version, lease.fence).to_wire()
        finally:
            store.release(lease)
    finally:
        store.close()


def store_meta(store_path: str) -> dict[str, Any]:
    """The store's ``meta`` record."""
    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(store_path)
    try:
        return store.meta()[0]
    finally:
        store.close()


def init_store(store_path: str, store_id: str) -> None:
    """``bdz state init --store-id`` of a SQLite store (a fixed id keeps a
    simulation's autonames, and so its run, reproducible)."""
    from buldoz_store.sqlite import SQLiteStore

    SQLiteStore.init(store_path, {"store_id": store_id}).close()


def expire_leases(store_path: str, stack: str) -> None:
    """Time passes after a crash (simulation): the dead run's leases are past
    their TTL. Done as the next holder would — an exclusive acquisition at a
    later store time takes them over (and marks their run interrupted) — then
    released at once."""
    import os
    import socket
    import time

    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(store_path, clock=lambda: time.time() + 86400.0)
    try:
        lease = store.acquire(stack, "", "exclusive", {"run_id": "", "host": socket.gethostname(),
                                                       "pid": os.getpid()}, 1.0)
        store.release(lease)
    finally:
        store.close()


def verify_store(store_path: str, stack: str) -> list[dict[str, Any]]:
    """``bdz state verify`` findings of ``stack`` (duplicate pids, moving rows without their entry, open
    entries of ended runs; 04 § Operations)."""
    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(store_path)
    try:
        return store.verify(stack)
    finally:
        store.close()


def hold_lease(store_path: str, stack: str, subtree: str = "", ttl: float = 120.0):
    """Take an exclusive lease as another run would (CL-04, exit 5); returns a
    callable releasing it."""
    import os
    import socket

    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(store_path, auto_init=True)
    lease = store.acquire(stack, subtree, "exclusive", {"run_id": "other-run", "host": socket.gethostname(),
                                                        "pid": os.getpid()}, ttl)

    def release() -> None:
        try:
            store.release(lease)
        finally:
            store.close()

    return release


# ---------------------------------------------------------------------------- permissions (18, PM-*)


def aggregate_permissions(requirements: list[dict[str, Any]], *, exclude_contingent: bool = False
                          ) -> list[dict[str, Any]]:
    """18 § Aggregation over neutral requirements (without the engine's
    collection: PM-12 hands them directly). A refusal (a write for a
    read-only phase) raises Rejected with the code as its message prefix."""
    from buldoz_engine.permissions import PermissionsError, aggregate

    try:
        return aggregate(requirements, exclude_contingent=exclude_contingent)
    except PermissionsError as exc:
        raise Rejected(f"{exc.code}: {exc}") from exc


def render_permissions(requirements: list[dict[str, Any]], *, backends: dict[str, Any], providers: dict[str, Any],
                       registries: dict[str, str], format: str, **options: Any) -> dict[str, dict[str, Any]]:
    """18 § render through each backend's provider (the pure
    ``RenderPermissionDocuments``): backend id → ``{documents, not_rendered,
    warnings}`` for the aggregated requirements of that backend (the
    engine's own, ``store``, are not rendered). ``backends``: id → ``{kind,
    config}`` (a plan artifact's). A refusal raises Rejected."""
    from buldoz_engine.permissions import PermissionsError, open_sources, render_documents

    by_backend: dict[str, list[dict[str, Any]]] = {}
    for req in requirements:
        if req["backend"] != "store":
            by_backend.setdefault(req["backend"], []).append(req)
    kinds = {str(backends[b]["kind"]) for b in by_backend}
    try:
        with open_sources(providers, registries, kinds) as sources:
            return {b: render_documents(sources[str(backends[b]["kind"])], b, backends[b].get("config") or {},
                                        reqs, format=format, **options)
                    for b, reqs in sorted(by_backend.items())}
    except PermissionsError as exc:
        raise Rejected(f"{exc.code}: {exc}") from exc


def check_permissions(requirements: list[dict[str, Any]], principal: str, *, backend: str,
                      backends: dict[str, Any], providers: dict[str, Any], registries: dict[str, str],
                      phase: str = "observe") -> dict[str, Any]:
    """18 § check through the backend's provider (``CheckPermissions``, with
    the credentials ``providers`` give it): ``{principal, results}``."""
    from buldoz_engine.permissions import check_requirements, open_sources

    kind = str(backends[backend]["kind"])
    with open_sources(providers, registries, {kind}) as sources:
        return check_requirements(sources[kind], backend, backends[backend].get("config") or {}, principal,
                                  requirements, phase=phase)


def plan_artifact(path: str) -> dict[str, Any]:
    """A plan file's artifact (its MAC and hash checked)."""
    from buldoz_engine.planfile import load_plan

    return load_plan(path)[0]
