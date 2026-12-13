"""One engine run end to end (step 8a): synth → observe → plan → execute.

``run(program, stack=…, store=…, providers=…, registries=…)`` is what
``bdz apply`` / ``bdz plan`` will call (CLI is a later step). It keeps the
phases of 10 apart: ``whoami`` per (backend, phase) before any other call
(identity check, ownership codec of the backend instance), observe with the
observe phase, the executor with the apply phase.

Apply recovers the stack first (03 § Recover, step 9): open journal entries
and transitional rows left by a crashed run are resolved before planning
(synth runs again when recover changed rows, so autonames and ``known``
answers see the recovered state); ``recover_only`` stops there (``bdz
recover``). ``plan_only`` never recovers: it writes nothing and plans the
resources concerned as blocked.

``plan_dir`` (with ``plan_only``) writes the plan file (step 10,
``planfile``); ``apply_plan`` applies one without the program.

Not here yet: refresh modes and freshness (step 11), exports (16) and
cross-stack moves (15).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from buldoz_core.registry import Bundle
from buldoz_store.api import Store

from .backend import BackendClient
from .execute import ExecutionResult, Executor, new_run_id
from .knowledge import Knowledge, KnowledgeResolver
from .lock import LockFile
from .observe import observe, observe_children
from .plan import plan as make_plan
from .plan import plan_hash
from .planfile import write_plan
from .recover import RecoverReport, recover
from .resolve import resolve
from .resolver import StaticResolver
from .synth import run_synth

__all__ = ["RunResult", "run"]

_DEFAULT_HMAC = ("plan", b"buldoz-plan-hmac")


@dataclass
class RunResult:
    status: str  # planned | finished | failed | stale | refused
    plan: dict[str, Any]
    plan_hash: str
    ir: dict[str, Any]
    observations: dict[str, Any] = field(default_factory=dict)
    execution: ExecutionResult | None = None
    run_id: str | None = None
    recovery: RecoverReport | None = None
    plan_path: str | None = None  # the plan file written (plan_dir) or applied
    message: str = ""  # refused / stale: why

    @property
    def actions(self) -> list[dict[str, Any]]:
        return self.plan.get("actions", [])

    @property
    def outcomes(self) -> dict[str, dict[str, Any]]:
        if self.execution is None:
            return {}
        return {k: v.to_dict() for k, v in self.execution.outcomes.items()}


class _SynthKnowledge(Knowledge):
    """``known`` answers during synth: from state rows only (the IR is being
    built). Registry entries are looked up as nodes are announced."""

    def __init__(self, bundles: Mapping[str, Bundle], **kwargs: Any):
        super().__init__(nodes={}, entries={}, ctx={}, observations=None, **kwargs)
        self._bundles = bundles

    def known(self, params: Mapping[str, Any]) -> dict[str, Any]:
        node = params.get("node") or {}
        address = params.get("address") or node.get("address")
        if node and address not in self.entries:
            ns = str(node.get("type", "")).split(":", 1)[0]
            try:
                self.entries[address] = self._bundles[ns].entry(node["type"])
            except Exception:  # noqa: BLE001 - unknown type: the planner reports it later
                return {"unknown": f"{node.get('type')} is not in the registries"}
        return super().known(params)


def _entry_file(program: str | Path) -> Path:
    path = Path(program)
    if path.is_dir():
        for name in ("__main__.py", "main.py"):
            if (path / name).is_file():
                return path / name
        raise FileNotFoundError(f"{path}: no __main__.py or main.py")
    return path


def _clients(providers: Mapping[str, Any]) -> tuple[dict[str, BackendClient], list[BackendClient]]:
    """``providers``: kind -> BackendClient (started, owned by the caller) |
    command list | {"command": [...], "env": {...}} (launched and closed here)."""
    clients: dict[str, BackendClient] = {}
    started: list[BackendClient] = []
    try:
        for kind, spec in providers.items():
            if isinstance(spec, BackendClient):
                clients[kind] = spec
                continue
            command = spec["command"] if isinstance(spec, Mapping) else list(spec)
            env = spec.get("env") if isinstance(spec, Mapping) else None
            binary = spec.get("binary") if isinstance(spec, Mapping) else None
            client = BackendClient(kind, command, env=env, binary=binary).start()
            started.append(client)
            clients[kind] = client
    except BaseException:
        for client in started:
            client.close()
        raise
    return clients, started


def run(
    program: str | Path,
    *,
    stack: str,
    store: Store,
    providers: Mapping[str, Any],
    registries: Mapping[str, str | Path],
    project: str = "default",
    config: Mapping[str, Any] | None = None,
    secrets: Mapping[str, Any] | None = None,
    settings: Mapping[str, Any] | None = None,
    answers: Mapping[str, Any] | None = None,
    backends: Mapping[str, Mapping[str, Any]] | None = None,
    mode: str = "resolve",
    plan_only: bool = False,
    strict: bool = False,
    lock_path: str | Path | None = None,
    synth_timeout: float = 120.0,
    recover_only: bool = False,
    plan_dir: str | Path | None = None,
) -> RunResult:
    """Run ``program`` (a file, or a directory with ``main.py``/``__main__.py``)
    against ``stack``. ``registries``: ns -> bundle directory. ``backends``:
    extra backend instances ``{id: {kind, config}}`` for rows whose backend
    is no longer in the program. ``answers``: StaticResolver answers for
    lookups (data sources through providers come with step 13)."""
    settings = dict(settings or {})
    entry = _entry_file(program)
    bundles = {ns: Bundle.open(str(path)) for ns, path in registries.items()}
    meta, _ = store.meta()
    store_id = meta["store_id"]
    key = settings.get("hmac_key", _DEFAULT_HMAC[1])
    hmac_key = (settings.get("hmac_key_id", _DEFAULT_HMAC[0]), key.encode() if isinstance(key, str) else key)
    settings.setdefault("hmac_key", hmac_key[1])
    settings.setdefault("hmac_key_id", hmac_key[0])

    hello = {
        "stack": stack, "project": project, "backends": {}, "config": dict(config or {}),
        "registries": {ns: {"root": json.loads((Path(p) / "manifest.json").read_text())["root"], "path": str(p)}
                       for ns, p in registries.items()},
    }

    def do_synth() -> tuple[list[Any], dict[str, Any], dict[str, Any]]:
        """synth (06): `known` answered from the current rows."""
        rows = store.list_resources(stack, include_gone=True)
        row_data = {r.address: r.data for r in rows}
        knowledge = _SynthKnowledge(bundles, rows=row_data, store_id=store_id, stack=stack, secrets=secrets,
                                    hmac_key=hmac_key)
        resolver = KnowledgeResolver(StaticResolver(answers=dict(answers or {})), knowledge)
        lock = LockFile.load(str(lock_path or entry.parent / "buldoz.lock"))
        synth = run_synth(entry, hello=hello, resolver=resolver, lock=lock, mode=mode, timeout=synth_timeout)
        return rows, row_data, synth.ir

    rows, row_data, ir = do_synth()

    clients, started = _clients(providers)
    try:
        all_backends = {**dict(backends or {}), **ir.get("backends", {})}
        used = {n["backend"] for n in ir.get("resources", [])}
        used |= {d["backend"] for d in row_data.values()
                 if d.get("status") in ("live", "partial", "tainted") and isinstance(d.get("backend"), str)}
        missing = sorted(b for b in used if b not in all_backends)
        if missing:
            raise ValueError(f"state rows use backends that are not configured: {', '.join(missing)} "
                             "(pass them in `backends=`)")
        # ---- whoami per (backend, phase) first (10): identity check + ownership codec
        codecs = {}
        for backend_id in sorted(used):
            spec = all_backends[backend_id]
            if spec["kind"] not in clients:
                raise ValueError(f"no provider for backend kind {spec['kind']!r} ({backend_id})")
            who = clients[spec["kind"]].whoami(backend_id, spec.get("config", {}), phase="observe")
            codecs[backend_id] = who["ownership_codec"]
        settings["ownership_codecs"] = {**codecs, **settings.get("ownership_codecs", {})}

        # ---- recover (03 § Recover): before planning, never for a plan
        recovery = None
        if not plan_only:
            recovery = recover(store=store, stack=stack, clients=clients, backends=all_backends,
                               registries=bundles, store_id=store_id, codecs=settings["ownership_codecs"],
                               hmac_key=hmac_key, settings=settings)
            if recover_only:
                return RunResult(recovery.status, {"actions": [], "summary": {}}, "", ir, {}, None,
                                 recovery.run_id, recovery)
            if recovery.status != "finished":
                raise RuntimeError(f"recover is blocked (ambiguous objects: "
                                   f"{', '.join(a['address'] for a in recovery.ambiguous)}); resolve with `bdz state`")
            if recovery.entries or recovery.rows:
                rows, row_data, ir = do_synth()

        # ---- observe → plan
        resolved, _ = resolve(ir, bundles)
        nodes = {n["address"]: n for n in resolved.get("resources", [])}
        observations = observe(
            nodes=nodes, rows=row_data, backends=all_backends, clients=clients, registries=bundles,
            codecs=settings["ownership_codecs"], store_id=store_id, stack=stack, hmac_key=hmac_key,
        )
        children = observe_children(rows=row_data, backends=all_backends, clients=clients, registries=bundles,
                                    hmac_key=hmac_key)
        artifact = make_plan(
            ir, rows=[r.to_wire() for r in rows], registries=bundles, store_id=store_id, stack=stack,
            observations=observations, open_entries=store.open_journal(stack), children=children,
            settings=settings,
            secrets=secrets, strict=strict,
            providers={kind: c.binary_hash for kind, c in clients.items()}, backends=all_backends,
        )
        digest_ = plan_hash(artifact)
        if plan_only:
            path = str(write_plan(artifact, plan_dir)) if plan_dir is not None else None
            return RunResult("planned", artifact, digest_, ir, observations, plan_path=path)
        if not artifact["actions"]:
            return RunResult("finished", artifact, digest_, ir, observations, recovery=recovery)

        for backend_id in sorted(used):
            spec = all_backends[backend_id]
            clients[spec["kind"]].whoami(backend_id, spec.get("config", {}), phase="apply")
        run_id = new_run_id()
        executor = Executor(
            store=store, clients=clients, backends=all_backends, ir=resolved, registries=bundles,
            store_id=store_id, stack=stack, secrets=secrets, settings=settings, run_id=run_id,
            lease_ttl=float(settings.get("lease_ttl", 60.0)), observations=observations, children=children,
        )
        hook = settings.get("_before_execute")
        if hook is not None:
            # Test-only seam (EN-33): something changes in the cloud after the
            # observation the plan used and before the executor's calls.
            hook(artifact)
        result = executor.execute(artifact, plan_hash=digest_)
        return RunResult(result.status, artifact, digest_, ir, observations, result, run_id, recovery)
    finally:
        for client in started:
            client.close()

