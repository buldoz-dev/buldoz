"""One reconcile iteration of one stack (17 § The reconcile iteration),
M6.1: R1–R8 without policy, yield or fan-out.

    R1 admit     the stack is enrolled (else: recorded outcome, nothing run)
    R2 lease     whole-stack exclusive lease (lock timeout PT30S) → busy: stop, messages left
    R3 recover   03 § Recover        ┐
    R4 synth     fetch the revision, │ ``run()``: the same code as ``bdz apply``,
                 lock file strict    │ the program read from the source at the
    R5 plan                          │ revision, under the iteration's lease
    R6 apply                         ┘
    R8 finish    run record, status, next resync, release

The iteration holds its lease from R2 to R8; the engine's own acquisitions
inside (recover, executor) are served from it (``_HeldLease``): no other
run of the stack can slip in between the plan and its apply.

Every iteration past R2 leaves one run of kind ``reconcile`` (the
executor's run when the plan had actions, else one written here) and a
status record. Crash points ``K1``, ``K2``, ``K7``, ``K8`` are honoured
(07 § Fault hooks); the others come with continuation (M6.3)."""

from __future__ import annotations

import dataclasses
import os
import socket
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from buldoz_store.api import Lease, Locked, NotFound

from ..faults import faults
from .clock import iso, parse_iso, system_clock
from .queue import Queue, Received, Scheduler
from .records import (
    EnrollmentError,
    ReconcileConfig,
    load_config,
    read_enrollment,
    read_status,
    update_status,
)
from .source import SourceError, fetch
from .triggers import Folded, fold

__all__ = ["Options", "Outcome", "iterate", "process_batch"]

EXIT_OK, EXIT_ERROR, EXIT_STALE, EXIT_LOCKED, EXIT_PARTIAL = 0, 1, 4, 5, 6
BUSY_BACKOFF = 30.0  # seconds, doubled per delivery of the same messages, at most 15 minutes


@dataclass
class Options:
    lock_timeout: float = 30.0  # R2 (17: PT30S)
    lease_ttl: float = 60.0
    cache_dir: Path | None = None  # source cache (default ~/.cache/buldoz/reconcile)
    dry_run: bool = False  # up to R5, writes nothing (RC-21)
    clock: Callable[[], float] = system_clock  # status times, schedules
    scheduler: Scheduler | None = None  # re-armed `resync` per stack
    store_url: str | None = None  # the store's URL (the project's configuration is not consulted for it)
    secrets: Mapping[str, Any] | None = None  # env: refs (default: this process's environment)
    settings: dict[str, Any] = field(default_factory=dict)  # extra engine settings (tests)


@dataclass
class Outcome:
    outcome: str  # finished | failed | error | busy | not_enrolled | dry_run
    stack: str
    trigger: Folded
    run_id: str | None = None
    revision: str | None = None
    message: str = ""
    origin: Any = None
    plan: dict[str, Any] | None = None
    plan_hash: str | None = None
    result: Any = None  # the engine's RunResult
    status: dict[str, Any] | None = None  # the status record written
    holds: list[dict[str, Any]] = field(default_factory=list)  # M6.2
    gate: dict[str, Any] | None = None  # M6.2
    exit_code: int = EXIT_OK
    config: ReconcileConfig | None = None  # [reconcile] at the revision
    refresh: str | None = None  # auto | full

    @property
    def ack(self) -> bool:
        """Messages are deleted once the iteration reached a recorded outcome."""
        return self.outcome not in ("busy", "dry_run")

    def to_event(self) -> dict[str, Any]:
        out: dict[str, Any] = {"outcome": self.outcome, "stack": self.stack, "run_id": self.run_id,
                               "revision": self.revision, "trigger": self.trigger.to_record(),
                               "plan_hash": self.plan_hash, "message": self.message, "exit_code": self.exit_code}
        if self.origin is not None:
            out["origin"] = self.origin
        if self.plan is not None:
            out["actions"] = [{k: a[k] for k in ("id", "kind", "address", "type", "reason") if k in a}
                              for a in self.plan.get("actions") or []]
        if self.outcome == "dry_run":
            out["holds"], out["gate"] = self.holds, self.gate
        if self.result is not None and self.result.execution is not None:
            out["outcomes"] = self.result.outcomes
        return out


class _HeldLease:
    """The store as the engine sees it during an iteration: an exclusive
    acquisition in the iteration's stack is served by the iteration's lease
    (renewed first, so the engine's lease deadline is a true one), its release
    is a no-op, its renewal renews the iteration's lease. Writes carry the
    iteration's fence, which the store checks as usual. Anything else (another
    stack's addresses for a move) goes to the store."""

    def __init__(self, store: Any, lease: Lease):
        self._store = store
        self._lease = lease
        self._lock = threading.Lock()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    @property
    def lease(self) -> Lease:
        return self._lease

    def _ours(self, lease: Lease) -> bool:
        return lease.stack == self._lease.stack and lease.fence == self._lease.fence

    def renew_own(self) -> Lease:
        with self._lock:
            self._lease = self._store.renew(self._lease)
            return self._lease

    def acquire(self, stack: str, subtree: str, mode: str, holder: dict[str, Any], ttl_s: float = 60.0) -> Lease:
        if stack != self._lease.stack:
            return self._store.acquire(stack, subtree, mode, holder, ttl_s)
        own = self.renew_own()
        return dataclasses.replace(own, subtree=subtree, mode="exclusive", holder=dict(holder))

    def renew(self, lease: Lease) -> Lease:
        if not self._ours(lease):
            return self._store.renew(lease)
        own = self.renew_own()
        return dataclasses.replace(lease, granted_at=own.granted_at)

    def release(self, lease: Lease) -> None:
        if not self._ours(lease):
            self._store.release(lease)


class _Renewer:
    def __init__(self, held: _HeldLease, ttl: float):
        self._held, self._ttl = held, ttl
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="buldoz-reconcile-lease", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(self._ttl / 3):
            try:
                self._held.renew_own()
            except Exception:  # noqa: BLE001 - lost: the fences stop our writes
                return

    def stop(self) -> None:
        self._stop.set()


def _holder(run_id: str) -> dict[str, Any]:
    return {"run_id": run_id, "host": socket.gethostname(), "pid": os.getpid()}


def _apply_exit(result: Any) -> int:
    if result.status in ("finished", "refreshed", "planned"):
        return EXIT_OK
    if result.status in ("stale", "already_applied"):
        return EXIT_STALE
    if result.status == "failed" and result.execution is not None and not result.execution.aborted:
        return EXIT_PARTIAL
    return EXIT_ERROR


def iterate(store: Any, stack: str, triggers: list[Mapping[str, Any]], options: Options | None = None) -> Outcome:
    """One iteration of ``stack`` for the (already folded or not) triggers."""
    from ..execute import new_run_id

    options = options or Options()
    folded = fold(triggers)
    if folded.stack != stack:
        raise ValueError(f"triggers for {folded.stack}, iteration of {stack}")
    out = Outcome("error", stack, folded, exit_code=EXIT_ERROR)  # until an outcome is reached

    # ---- R1 admit
    try:
        found = read_enrollment(store, stack)
    except EnrollmentError as exc:
        out.message, out.exit_code = str(exc), EXIT_ERROR
        return out
    if found is None:
        out.outcome, out.exit_code = "not_enrolled", EXIT_ERROR
        out.message = f"stack {stack} is not enrolled (bdz reconcile enroll -s {stack} --source …)"
        return out
    enrollment = found[0]
    faults.hit("K1")

    if options.dry_run:
        return _run_engine(store, enrollment, folded, options, out, run_id=None)

    # ---- R2 lease
    from ..moves import acquire_ordered

    run_id = new_run_id()
    try:
        leases, _ = acquire_ordered(store, [(stack, "")], _holder(run_id), ttl=options.lease_ttl,
                                    lock_timeout=options.lock_timeout)
    except Locked as exc:
        out.outcome, out.exit_code = "busy", EXIT_LOCKED
        out.message = f"lease held by another run: {exc}"
        return out
    held = _HeldLease(store, leases[0])
    renewer = _Renewer(held, options.lease_ttl)
    out.run_id = run_id
    started = options.clock()
    try:
        faults.hit("K2")
        _run_engine(held, enrollment, folded, options, out, run_id=run_id)
        _finish(held, enrollment, options, out, started)
        faults.hit("K8")
    finally:
        renewer.stop()
        try:
            store.release(held.lease)
        except Exception:  # noqa: BLE001 - expired or taken over: nothing to release
            pass
    return out


def _run_engine(store: Any, enrollment: Mapping[str, Any], folded: Folded, options: Options, out: Outcome, *,
                run_id: str | None) -> Outcome:
    """R3–R6: fetch the revision, load its project, ``run()`` it. Fills ``out``."""
    from ..cli import env_secrets
    from ..config import ConfigError, load_project
    from ..run import run
    from ..synth import SynthError

    stack = enrollment["stack"]
    try:
        checkout = fetch(enrollment["source"], options.cache_dir)
    except SourceError as exc:
        out.message = f"source: {exc}"
        return out
    out.revision = checkout.revision
    try:
        project = load_project(checkout.program, env=enrollment.get("env"), stack=stack,
                               store=options.store_url or "sqlite:/dev/null", locked=enrollment["lock"] == "repo",
                               environ={}, search=False)
        config = load_config(project)
    except (ConfigError, EnrollmentError) as exc:
        out.message = f"configuration at {checkout.revision[:12]}: {exc}"
        return out
    out.config = config
    unenforced = config.unenforced(enrollment.get("floor"))
    if unenforced:
        out.message = (f"policy {', '.join(unenforced)} needs holds and gates (M6.2): nothing is applied "
                       "until then")
        return out

    status = read_status(store, stack) or {}
    last_full = parse_iso(status.get("last_full_refresh"))
    full = folded.refresh == "full" or last_full is None or options.clock() - last_full >= config.full_resync
    refresh = "full" if full else "auto"
    out.refresh = folded.refresh = refresh  # the run records the refresh it used

    settings: dict[str, Any] = {**project.settings(), "lock_timeout": options.lock_timeout,
                                "lease_ttl": options.lease_ttl, **options.settings}
    if run_id is not None:
        settings["_run_id"] = run_id
        settings["_run_fields"] = {"kind": "reconcile", "trigger": folded.to_record(),
                                   "source_revision": checkout.revision}

        def planned(artifact: Mapping[str, Any]) -> bool:  # R5 → R6: the status says a run is in progress
            def progressing(record: dict[str, Any]) -> dict[str, Any]:
                return {**record, "sync": "Progressing", "desired_revision": checkout.revision,
                        "last_iteration": {"run_id": run_id, "trigger": folded.label, "outcome": "running",
                                           "started_at": iso(options.clock()), "finished_at": None}}
            update_status(store, stack, progressing)
            return True

        settings["_confirm"] = planned
    secrets = env_secrets() if options.secrets is None else dict(options.secrets)
    try:
        result = run(project.entry, store=store, stack=stack, providers=project.providers(),
                     registries=project.registries, project=project.name, config=project.config, secrets=secrets,
                     settings=settings, answers={"secrets": sorted(set(secrets) | set(project.secret_refs()))},
                     mode=project.mode, lock_path=project.lock_path, synth_timeout=project.synth_timeout,
                     refresh=refresh, plan_only=options.dry_run)
    except SynthError as exc:
        out.message = f"synth at {checkout.revision[:12]}: {exc}"
        if isinstance(exc.data, Mapping) and exc.data.get("origin") is not None:
            out.origin = exc.data["origin"]  # where in the program (a lock miss: the call's origin)
        return out
    except ConfigError as exc:
        out.message = f"configuration at {checkout.revision[:12]}: {exc}"
        return out
    except Exception as exc:  # noqa: BLE001 - any engine error ends the iteration in Error, recorded
        out.message = f"{exc.__class__.__name__}: {exc}"
        return out
    out.result = result
    out.plan, out.plan_hash = result.plan, result.plan_hash or None
    if result.status in ("refused", "strict", "declined"):
        out.message = result.message or result.status
        return out
    if options.dry_run:
        out.outcome, out.exit_code = "dry_run", EXIT_OK
        out.gate = {"result": None, "message": "no policy before M6.2"}
        return out
    out.outcome = "finished" if result.status == "finished" else "failed"
    out.exit_code = _apply_exit(result)
    if result.status != "finished":
        out.message = result.message or f"apply {result.status}"
    return out


def _finish(store: Any, enrollment: Mapping[str, Any], options: Options, out: Outcome, started: float) -> None:
    """R8: the iteration's run record (unless the executor wrote it), the
    status record, the next resync."""
    stack = out.stack
    now = options.clock()
    try:
        store.get_run(out.run_id)
        executed = True
    except NotFound:
        executed = False
    if not executed:
        from ..execute import _iso

        record: dict[str, Any] = {
            "run_id": out.run_id, "stack": stack, "kind": "reconcile", "status": "running",
            "subtrees": [""], "started_at": _iso(), "trigger": out.trigger.to_record(),
            "source_revision": out.revision,
            "actor": {"host": socket.gethostname(), "pid": os.getpid(), "engine": "buldoz-engine (python)"},
        }
        synth = getattr(out.result, "synth", None)
        if synth is not None:
            record.update(ir_hash=synth.ir_hash, lock_hash=synth.lock_hash)
        store.begin_run(record)
        summary: dict[str, Any] = {"counts": {}}
        if out.plan_hash:
            summary["plan_hash"] = out.plan_hash  # empty plan: nothing applied, so no runs.plan_hash
        if out.outcome == "error":
            summary["error"] = out.message
            if out.origin is not None:
                summary["origin"] = out.origin
        store.end_run(out.run_id, "finished" if out.outcome == "finished" else "failed", summary)
    faults.hit("K7")

    synth = getattr(out.result, "synth", None)
    resync = (out.config or ReconcileConfig({})).resync
    next_resync = now + resync

    def finished(record: dict[str, Any]) -> dict[str, Any]:
        failures = dict(record.get("failures") or {})
        last: dict[str, Any] = {"run_id": out.run_id, "trigger": out.trigger.label, "outcome": out.outcome,
                                "started_at": iso(started), "finished_at": iso(now)}
        if out.message:
            last["message"] = out.message
        if out.origin is not None:
            last["origin"] = out.origin
        if out.trigger.not_acted:
            last["not_acted"] = out.trigger.not_acted
        record = {**record, "last_iteration": last, "next_resync": iso(next_resync)}
        if out.revision is not None:
            record["desired_revision"] = out.revision
        if synth is not None:
            record["lock_hash"] = synth.lock_hash
        if out.outcome == "finished":
            record.update(sync="Synced", applied_revision=out.revision)
            failures = {"count": 0, "since": None, "next_attempt": None}
        else:
            record["sync"] = "Error" if out.outcome == "error" else "OutOfSync"
            failures = {"count": int(failures.get("count") or 0) + 1, "since": failures.get("since") or iso(now),
                        "next_attempt": None}  # backoff and suspension: M6.5
        record["failures"] = failures
        if out.refresh == "full" and out.outcome in ("finished", "failed"):
            record["last_full_refresh"] = iso(now)
        return record

    out.status = update_status(store, stack, finished)
    if options.scheduler is not None:
        meta, _ = store.meta()
        options.scheduler.at(next_resync, {"trigger_version": 1, "store_id": meta["store_id"], "stack": stack,
                                           "kind": "resync", "at": iso(next_resync), "keys": [], "pids": []},
                             name=f"resync/{stack}")


def process_batch(store: Any, queue: Queue, batch: list[Received], options: Options | None = None) -> Outcome:
    """A worker's handling of one group batch: one iteration; the messages
    are acked once it reached a recorded outcome, or left in the queue
    (visible again after a backoff) when the stack is busy. A crash leaves
    them in flight: redelivered after the visibility timeout."""
    options = options or Options()
    stack = batch[0].message["stack"]
    outcome = iterate(store, stack, [r.message for r in batch], options)
    receipts = [r.receipt for r in batch]
    if outcome.ack:
        queue.ack(receipts)
    elif outcome.outcome == "busy":
        deliveries = max(r.receive_count for r in batch)
        queue.extend_visibility(receipts, min(BUSY_BACKOFF * 2 ** (deliveries - 1), 900.0))
    return outcome

