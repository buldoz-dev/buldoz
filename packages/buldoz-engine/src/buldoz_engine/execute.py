"""The executor (docs/plan/step8-executor.md, step 8a): run a plan artifact
against providers with the write protocol of 03, the journal and leases.

Per action (03 § Write protocol)::

    journal.append(intent)          status=intent, deterministic client_token
    row.put(status=creating|deleting|moving…)   only where the protocol says so
    backend.apply(…)                one call per composite step
    Pending → journal.update(pending, lro_token, identifier); poll until done
              (a lost operation is sent again: journal.update(resends) first)
    row.put(applied_*, observed from the response, …)
    journal.update(done | failed)

The DAG of ``after_actions`` is executed with a thread pool, bounded per
backend by ``Describe.concurrency.max_inflight``. A failed action blocks its
dependents; independent branches continue. Late binding: ``unknown`` values
in an action's ``after`` are filled from the results of the actions before it;
a ``cel`` or ``fn`` plan value over them is evaluated then (20 § Unknowns,
FN4: a function call through ``functions.Functions`` — built-ins in the
engine, provider functions through their provider — memoized, so each
distinct call runs once per run; a failing call fails its action, class
``Invalid``, never retried, before anything is journaled or sent).

Error reactions (step 8b, 05 § Error taxonomy) live in ``_call``/``_attempts``:
retries with the same ``client_token`` and the journal ``attempt`` counter,
AIMD rate limiting per op family (``ratelimit``), ``AlreadyExists`` →
identify, ``PreconditionFailed`` → re-observe and retry once if the plan's
intent still holds, ``DependencyViolation`` retried on delete, ``NotFound``
on delete is success and on update "deleted outside", registry consistency
pairs retried as transient, expired credentials refreshed once.

Step 9: crash points (``faults``) at every step of the write protocol, the
lease stop rule (04 § Time: no cloud call after ``deadline − margin``,
counted on ``CLOCK_BOOTTIME`` from before the acquire/renew), composite steps
written to the row one by one (``substeps``, status ``partial`` until the
last), sinks (15 § Sinks). Step 10 (08 § Apply): the plan's ``nodes`` and ``backends`` are all the
executor knows of the program (a plan file has no IR); ``preflight`` runs
under the leases before any call (row, observation and secret checks of a
plan file); the envelope rule re-diffs an action whose inputs had unknowns
once they are known: smaller → ``narrowed``, larger → ``exceeded``. Outcomes:
``done`` · ``narrowed`` · ``exceeded`` · ``stale`` · ``failed`` · ``blocked``.

Project providers (19, PP2): a row their apply writes records
``provider_fingerprint`` (the code that applied it, the kind's plan pin)
and ``provider_schema`` (the type's declared ``schema_version``); rows the
run upgraded (``settings["_upgrades"]``, 19 § State) are written in their
upgraded form under the leases before any action. A delete sends the row's
last state as ``prior`` (applied inputs, observed values): what to tear
down, after the node left the program. A type that cannot be read (19 §
Not observable resources) is never looked up nor read back, and a create or
update whose answer was lost is never sent again: its entry stays open and
recover leaves the row ``tainted`` (``action interrupted``).
"""

from __future__ import annotations

import base64
import copy
import dataclasses
import datetime as _dt
import hashlib
import os
import queue
import random
import socket
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from buldoz_core import digest
from buldoz_core.registry import Bundle
from buldoz_store.api import Lease, NotFound, Row, Store, StoreError, covers

from .backend import BackendClient, Done, Pending, ProviderError
from .cel import CelError, evaluate
from .credentials import CredentialError, CredentialsExpired
from .crypto import Keys, Redactor, enc_fields, is_enc, reencrypt
from .diff import diff_node
from .faults import FaultyStore, faults
from .functions import FunctionFailed, Functions, has_calls
from .knowledge import FunctionCallError, contains_unknown, hmac_value, interp_text
from .markers import marker_tags
from .moves import acquire_ordered, moved_dest_row, purge_tombstones, rewrite_tag_list, source_wants
from .observe import not_observable
from .progress import progress_of
from .ratelimit import FamilyLimiter, RateLimits
from .sensitive import (
    MISSING,
    carry_enc,
    expand,
    get_at,
    is_marker,
    marker_paths,
    mask_echoes,
    registry_sensitive,
    set_at,
)
from .suspects import log_suspects, perpetual_diff_suspects

__all__ = ["ActionOutcome", "ExecutionError", "ExecutionResult", "Executor", "LeaseExpired", "PermissionsRefused",
           "RunAborted", "StalePlan", "boottime", "new_run_id"]

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_DEFAULT_TIMEOUT = 1800.0
_LIVE = ("live", "partial", "tainted")
_NOT_DONE = ("failed", "blocked", "stale", "exceeded")
# 05 § Error taxonomy: classes retried with backoff (same client_token).
_RETRIED = frozenset({"Transient", "Throttled", "OperationInProgress"})
# Executor threads at most, whatever the providers declare (sum of max_inflight).
_MAX_WORKERS = 256
# 13 § Status line: what an action of each kind is doing
_VERBS = {"create": "creating", "update": "updating", "revert": "reverting", "resume": "resuming",
          "delete": "deleting", "release": "releasing", "record": "recording", "move": "moving",
          "await_move": "awaiting", "adopt": "adopting", "replace.create": "replacing", "replace.delete": "deleting"}
# Classes of a create attempt that may have created the object (its answer lost, or
# the provider gave up waiting for it to settle): a later match may be that object.
_MAYBE_DONE = frozenset({"Transient", "OperationInProgress"})
# Error code of a create whose lookup found several candidates (outcome unknown).
_AMBIGUOUS = "Ambiguous"


def new_run_id(now: float | None = None) -> str:
    """ULID: 48-bit milliseconds + 80 random bits, Crockford base32 (03 § runs)."""
    ms = int((now if now is not None else time.time()) * 1000)
    value = (ms << 80) | int.from_bytes(os.urandom(10), "big")
    return "".join(_CROCKFORD[(value >> (5 * i)) & 31] for i in reversed(range(26)))


def _iso(when: float | None = None) -> str:
    moment = _dt.datetime.fromtimestamp(when if when is not None else time.time(), _dt.UTC)
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


class ExecutionError(RuntimeError):
    """The executor cannot run an action (a bug or an inconsistent plan)."""


class LeaseExpired(ExecutionError):
    """04 § Time: the lease deadline (minus the margin) has passed; no further
    cloud call is issued by this run."""


class RunAborted(LeaseExpired):
    """Another action hit a store consistency error or lost the lease: the
    run stops, no further cloud call from any action (03 § Write protocol)."""


class StalePlan(Exception):
    """08 § Apply step 4: state the plan relied on changed since; the run
    stops before any cloud call. ``changed``: ``{kind, stack?, address|name,
    planned, now}`` per precondition that no longer holds."""

    def __init__(self, changed: list[dict[str, Any]]):
        super().__init__(f"stale plan: {len(changed)} precondition(s) changed since plan")
        self.changed = changed


class PermissionsRefused(Exception):
    """08 step 4b (18 § Pre-apply check, M7.3): ``permissions.check =
    "enforce"`` and the apply identities lack a permission the plan needs;
    the run stops before any cloud mutation and does not count as applied
    (``summary.aborted: permissions``). The message names what to fix."""


class Exceeded(Exception):
    """08 § Envelope rule: with its inputs known, the action would do more
    than the plan shows."""


def with_backend_config(data: dict[str, Any], backends: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """◆ (DX audit E3) A row records the backend instance it was written
    through, ``backend_config: {kind, config}`` as the IR declared it (03
    § resources): ``bdz destroy`` can then delete the stack's objects when
    the program no longer synthesizes (the IR is the only other place)."""
    backend_id = data.get("backend")
    spec = backends.get(backend_id) if isinstance(backend_id, str) else None
    if not isinstance(spec, Mapping) or not isinstance(spec.get("kind"), str):
        return data
    record = {"kind": spec["kind"], "config": dict(spec.get("config") or {})}
    return data if data.get("backend_config") == record else {**data, "backend_config": record}


def boottime() -> float:
    """A clock that keeps running during suspend (04 § Time)."""
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):  # not Linux: monotonic is the best available
        return time.monotonic()


@dataclass
class ActionOutcome:
    id: str
    address: str
    kind: str
    status: str = "pending"  # done | narrowed | exceeded | stale | failed | blocked
    error: dict[str, Any] | None = None
    calls: int = 0
    note: str = ""  # narrowed: what the action came down to
    seconds: float | None = None  # wall time of the action, when it ran (◆ DX audit E5)
    # a project worker's lines while it served the action's calls (19 § The
    # worker, PP4-2): folded under the action in the apply output, not in to_dict
    output: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        out = {"id": self.id, "address": self.address, "kind": self.kind, "status": self.status,
               "calls": self.calls}
        if self.error:
            out["error"] = self.error
        if self.note:
            out["note"] = self.note
        if self.seconds is not None:
            out["seconds"] = self.seconds
        return out


@dataclass
class ExecutionResult:
    run_id: str
    # finished | failed (some action not done/narrowed) | stale (aborted before any call) | refused
    # (the permissions pre-check, before any call, 08 step 4b)
    status: str
    outcomes: dict[str, ActionOutcome] = field(default_factory=dict)
    # stale: the preconditions that no longer hold (08 § Apply step 4)
    stale: list[dict[str, Any]] = field(default_factory=list)
    aborted: bool = False  # lease lost or store consistency error: the run stopped early
    # retries, throttles, credential refreshes, peak in-flight calls per kind,
    # final rate of each op family (05 § Error taxonomy, EN-30/31)
    stats: dict[str, Any] = field(default_factory=dict)
    # post-apply perpetual-diff suspects (11 § Finding missing normalizers, RG-07)
    suspects: list[dict[str, Any]] = field(default_factory=list)
    # exports / readers bookkeeping that could not be written (16, step 14b)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    # export changes written to the stack's export set, ``{name, change}`` (16)
    exports: list[dict[str, Any]] = field(default_factory=list)
    # 08 step 4b (M7.3): the permissions pre-check's result, and its refusal (status ``refused``)
    permissions_check: dict[str, Any] | None = None
    refusal: str = ""

    @property
    def summary(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for outcome in self.outcomes.values():
            counts[outcome.status] = counts.get(outcome.status, 0) + 1
        out = {"counts": counts, "stats": self.stats,
               "failed": [o.to_dict() for o in self.outcomes.values() if o.status == "failed"]}
        for status in ("narrowed", "exceeded", "stale"):
            found = [o.to_dict() for o in self.outcomes.values() if o.status == status]
            if found:
                out[status] = found
        if any(o.status == "exceeded" for o in self.outcomes.values()):
            out["message"] = "re-plan needed: some actions would do more than the plan shows"
        if self.stale:
            out["aborted"] = "stale plan"
            out["changed"] = self.stale
        if self.status == "refused":
            out["aborted"] = "permissions"
            out["message"] = self.refusal
        if self.permissions_check is not None:
            from .permissions import check_summary

            out["permissions_check"] = check_summary(self.permissions_check)
        if self.suspects:
            out["perpetual_diff_suspects"] = self.suspects
        if self.warnings:
            out["warnings"] = self.warnings
        if self.exports:
            out["exports"] = self.exports
        return out


class Executor:
    def __init__(
        self,
        *,
        store: Store,
        clients: Mapping[str, BackendClient],
        backends: Mapping[str, Mapping[str, Any]],
        ir: Mapping[str, Any] | None,
        registries: Mapping[str, Bundle],
        store_id: str,
        stack: str,
        secrets: Mapping[str, Any] | None = None,
        settings: Mapping[str, Any] | None = None,
        run_id: str | None = None,
        lease_ttl: float = 60.0,
        observations: Mapping[str, Mapping[str, Any]] | None = None,
        children: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
    ):
        # One store object for every executor thread. Stores that declare
        # ``thread_safe`` (SQLite: a connection per thread; S3: stateless
        # conditional PUTs) are called concurrently; others one call at a time.
        # The fault hooks count writes in order: serialized too.
        if getattr(store, "thread_safe", False) and not faults.store_faults:
            self.store = store
        else:
            self.store = _Serialized(FaultyStore(store, faults) if faults.store_faults else store)
        self.faults = faults
        self.clients = clients
        self.backends = backends
        # Apply-time facts of the acted nodes: the plan's ``nodes`` (08), set by execute().
        self.nodes: dict[str, Mapping[str, Any]] = {}
        self.registries = registries
        self.store_id = store_id
        self.stack = stack
        # A Mapping, possibly lazy (credentials.SecretValues: read through the
        # provider under the secrets phase on first use, step 12).
        self.secrets: Mapping[str, Any] = secrets if secrets is not None else {}
        settings = dict(settings or {})
        key = settings.get("hmac_key", b"buldoz-plan-hmac")
        if key is None:
            raise ExecutionError("an apply needs the HMAC key (secrets phase)")
        self.hmac_key = (settings.get("hmac_key_id", "plan"), key.encode() if isinstance(key, str) else key)
        # 15 (step 14): store keys (encrypted fields; None without a KEK: the
        # legacy development mode, generated secrets kept only through sinks)
        # and the run's redactor (every sensitive plaintext seen).
        self.keys: Keys | None = settings.get("_keys")
        self.redactor: Redactor = settings.get("_redactor") or Redactor()
        self.codecs: Mapping[str, Mapping[str, Any]] = settings.get("ownership_codecs") or {}
        self.run_id = run_id or new_run_id()
        self.run_fields: dict[str, Any] = dict(settings.get("_run_fields") or {})
        self.lease_ttl = lease_ttl
        # 14 § Locking: retry the ordered acquisition until this many seconds.
        self.lock_timeout = float(settings.get("lock_timeout", 300.0))
        # 04 § Time: stop cloud calls at deadline − margin (margin ≤ TTL/4 so short test TTLs work).
        self.lease_margin = min(float(settings.get("lease_margin", 10.0)), lease_ttl / 4)
        self._lease_deadline = float("inf")
        # What the plan was computed from: updates send its etag (05 § apply,
        # PreconditionFailed if the object changed since) and its properties.
        self.observations = dict(observations or {})
        # Children observed under owned parents (09): a drift child has no
        # row, its delete action names it by pid only.
        self.children: dict[str, dict[str, Any]] = {
            item["pid"]: item for collections in (children or {}).values()
            for found in collections.values() for item in found.get("items", [])}
        # Error reactions (05): attempts per call, backoff, in-flight caps,
        # credential refresh hook (10 § Expiry), test hook before execution.
        # 19 § State: rows upgraded by their project provider before planning
        self.upgrades: Mapping[str, Mapping[str, Any]] = settings.get("_upgrades") or {}
        self.max_attempts = int(settings.get("max_attempts", 8))
        self.retry_base = float(settings.get("retry_base", 0.05))
        self.retry_cap = float(settings.get("retry_cap", 2.0))
        # EN-32 pairs retry for their whole window, with longer pauses: IAM takes
        # 10-60 s before a new role can be assumed (real AWS, 12-15).
        self.consistency_cap = float(settings.get("consistency_cap", 5.0))
        self.max_inflight: Mapping[str, int] = settings.get("max_inflight") or {}
        self.refresh_credentials: Callable[..., None] | None = settings.get("refresh_credentials")
        # 10 § Expiry during long runs: (backend, phase) → credentials refreshed if they expire soon
        self.fresh_credentials: Callable[[str, str], None] | None = settings.get("fresh_credentials")
        # ◆ DX audit E5: called (on the scheduling thread) with each outcome as its action ends
        self.on_outcome: Callable[[ActionOutcome], None] | None = settings.get("_on_outcome")
        # 13 § Status line: actions started/finished, waits (a no-op without the CLI's line)
        self.progress = progress_of(settings)
        # 10 § Identity check: principals per phase, recorded in runs.actor.
        self.principals: Callable[[], Mapping[str, Any]] | None = settings.get("principals")
        # 08 step 4b (M7.3): set by the preflight; the plan's requirements per action (Forbidden enrichment)
        self.permissions_check: dict[str, Any] | None = None
        self.permissions_blocking: list[dict[str, Any]] = []  # what the refusal names (08 step 4b)
        self.permissions_notes: list[str] = []  # a check asked for with nothing to check
        self._needs: dict[str, list[Mapping[str, Any]]] = {}
        self.limits = RateLimits()
        self._inflight: dict[str, _Inflight] = {}
        self._created_at: dict[str, float] = {}  # address -> monotonic time of its create in this run
        self._stats = {"retries": 0, "throttled": 0, "credential_refreshes": 0, "precondition_retries": 0,
                       "identified_existing": 0, "lag_waits": 0, "resends": 0}
        self._suspects: list[dict[str, Any]] = []  # post-apply perpetual-diff suspects (step 16)
        self._rows: dict[str, Row] = {}
        self._foreign: dict[tuple[str, str], Row] = {}  # move sources in other stacks (14)
        self._purged: list[str] = []
        self._results: dict[str, dict[str, Any]] = {}  # address -> {"props", "sensitive"}
        self._lock = threading.Lock()
        self._seq = 0
        # seq -> version of this run's journal entries as this run last wrote
        # them: an update needs no get_journal first (absent: read it).
        self._journal_versions: dict[int, int] = {}
        self._leases: list[Lease] = []
        self._stop_renew = threading.Event()
        self._abort = threading.Event()  # set on LeaseExpired / store consistency error
        self._local = threading.local()  # open journal entries of the action this thread runs
        # HMAC value -> plaintext, for sensitive literals of the program (the
        # plan replaced them by HMACs, 15) and sensitive results of this run.
        self._plain: dict[str, Any] = {}
        # plaintexts the planner of this run hashed (secrets, sensitive literals, derived values)
        for value in (settings.get("_plain") or {}).values():
            self._remember_plain(value)
        # 20 § Unknowns (FN4): late-bound function calls — the run's evaluator
        # (the planner's in-process: its memo; a plan file's: its embedded
        # entries), one call at a time (memoized: each distinct call once)
        self.functions: Functions = settings.get("_functions") or Functions(registries, providers=clients.get)
        self._fn_lock = threading.Lock()
        self._ir_nodes: dict[str, Mapping[str, Any]] = {}
        for node in (ir or {}).get("resources", []):
            self._ir_nodes[node["address"]] = node
            sensitive = self._sensitive_props(node.get("type", ""))
            props = node.get("properties") or {}
            for prop, value in props.items():
                plain = _literal(value)
                if plain is not _NOT_LITERAL:
                    self._remember_plain(plain, redact=prop in sensitive)
            # ◆ DX audit E1: a literal marked sensitive below the top level
            # (program marks, registry marks) is indexed and redacted at its path
            nested = [*(node.get("sensitive_paths") or []), *self._sensitive_nested(node.get("type", ""))]
            for path in {p for pattern in nested if pattern for p in expand(tuple(pattern), props)}:
                plain = _literal(get_at(props, path))
                if plain is not _NOT_LITERAL and plain is not MISSING:
                    self._remember_plain(plain)

    # ------------------------------------------------------------------ entry point

    def execute(self, plan: Mapping[str, Any], *, plan_hash: str | None = None,
                preflight: Callable[[Executor, Mapping[str, Any]], Mapping[str, str]] | None = None
                ) -> ExecutionResult:
        """``preflight(executor, plan)``, if given, runs under the leases with
        the rows loaded and before any cloud mutation (08 § Apply steps 4–6): it
        raises ``StalePlan`` to abort the run, or returns ``{action id: reason}``
        for actions to stop as ``stale``."""
        self.nodes = {a: dict(n) for a, n in (plan.get("nodes") or {}).items()}
        self._needs = _needs_by_action(plan)
        self._unseal(plan)
        self.store.begin_run({
            "run_id": self.run_id, "stack": self.stack, "kind": "apply", "status": "running",
            "plan_hash": plan_hash or digest(plan), "subtrees": list(plan.get("subtrees") or [""]),
            "started_at": _iso(),
            "actor": self._actor(),
            # 03 § runs: the run's inputs; the reconciler's kind and columns (17 § State additions)
            **self.run_fields,
        })
        result = ExecutionResult(self.run_id, "finished")
        started = False  # past the leases and the stale check: the plan's actions may run
        try:
            self._acquire(plan.get("subtrees") or [""], source_wants(plan.get("actions") or [], self.stack))
            for row in self.store.list_resources(self.stack, include_gone=True):
                self._rows[row.address] = row
                if row.data.get("status") in _LIVE:
                    self._results[row.address] = {"props": dict(row.data.get("observed") or {}),
                                                  "sensitive": set()}
            for kind, client in self.clients.items():
                concurrency = (client.description or {}).get("concurrency") or {}
                limit = int(concurrency.get("max_inflight") or 8)
                if kind in self.max_inflight:
                    limit = min(limit, int(self.max_inflight[kind]))
                self._inflight[kind] = _Inflight(max(1, limit))
                self.limits.add_backend(kind, concurrency)
            stops: Mapping[str, str] = {}
            if preflight is not None:
                try:
                    stops = preflight(self, plan)
                except StalePlan as exc:
                    result.status = "stale"
                    result.stale = list(exc.changed)
                    return result
                except PermissionsRefused as exc:
                    result.status = "refused"
                    result.refusal = str(exc)
                    return result
                finally:
                    self._permission_warnings(result)
            started = True
            self._write_upgrades()
            self._run_dag(plan, result, stops)
            if any(o.status not in ("done", "narrowed") for o in result.outcomes.values()):
                result.status = "failed"
            elif not self._abort.is_set():
                self._purged = self._purge_tombstones()
            from .remote import publish

            publish(self, plan, result)  # 16 (step 14b): exports + readers entries, under the leases
        except BaseException:
            result.status = "failed"
            raise
        finally:
            self._release()
            result.aborted = self._abort.is_set()
            with self._lock:
                result.stats = {**self._stats, "purged_tombstones": list(self._purged),
                                "peak_inflight": {k: v.peak for k, v in self._inflight.items()},
                                "rates": self.limits.stats()}
                result.suspects = sorted(self._suspects, key=lambda s: (s["address"], s["path"]))
            # runs.status has no `stale` nor `refused`: an aborted run is `failed`, its summary says why
            result.permissions_check = self.permissions_check
            summary = dict(result.summary)
            if not started:  # Locked, or a failure before the first action: not applied (08 § Apply 2)
                summary.setdefault("aborted", "not started")
            if self.principals is not None:
                summary["principals"] = dict(self.principals())  # incl. phases first used during the run
            self.store.end_run(self.run_id, "failed" if result.status in ("stale", "refused") else result.status,
                               self.redactor(summary))
        return result

    def _write_upgrades(self) -> None:
        """19 § State: the rows this run upgraded through their provider's
        ``UpgradeResourceState`` (``settings["_upgrades"]``: address →
        ``{data, row_version}``) are written in their upgraded form, under the
        leases and before any action, when the row is still the one upgraded.
        An observation-only write: the state means the same, in the shape the
        provider code now declares (approved plans stay valid)."""
        for address, upgrade in sorted(self.upgrades.items()):
            row = self._row(address)
            if row is None or row.row_version != upgrade["row_version"]:
                continue  # written since: its next upgrade comes with the next run
            row = self._put(address, dict(upgrade["data"]), observation_only=True)
            with self._lock:
                self._stats["upgraded_rows"] = self._stats.get("upgraded_rows", 0) + 1
                if row.data.get("status") in _LIVE:  # what late binding reads of it: the upgraded values
                    self._results[address] = {"props": dict(row.data.get("observed") or {}), "sensitive": set()}

    def _permission_warnings(self, result: ExecutionResult) -> None:
        """08 step 4b ``warn`` (and what never blocks: contingent denials,
        unknowns): one run warning per requirement the check did not allow."""
        for note in self.permissions_notes:
            result.warnings.append({"kind": "permissions", "message": note})
        if self.permissions_check is None:
            return
        from .permissions import warnings_of

        for line in warnings_of(self.permissions_check, self.permissions_blocking):
            result.warnings.append({"kind": "permissions", "message": line})

    def _forbidden(self, action: Mapping[str, Any], error: dict[str, Any]) -> dict[str, Any]:
        """18 § Runtime Forbidden enrichment (M7.3): a ``Forbidden`` on an
        action the plan has requirements for names them — what was needed,
        on what, and why — besides the cloud's message. No extra call."""
        needs = self._needs.get(str(action.get("id")))
        if not needs:
            return error
        from .permissions import requirement_line

        def operations(req: Mapping[str, Any]) -> list[str]:
            return sorted({str(w["operation"]) for w in req.get("why") or [] if w.get("action_id") == action.get("id")})

        listed = [f"{requirement_line(r)} — {action.get('address')} {', '.join(operations(r))}" for r in needs]
        shown = "; ".join(listed[:4]) + (f"; +{len(listed) - 4} more" if len(listed) > 4 else "")
        return {**error, "message": f"{error.get('message', '')} (needed: {shown})",
                "needed": [{**{k: r[k] for k in ("backend", "phase", "action", "resource", "conditions")},
                            "operations": operations(r)} for r in needs]}

    def _actor(self) -> dict[str, Any]:
        actor: dict[str, Any] = {"host": socket.gethostname(), "pid": os.getpid(),
                                 "engine": "buldoz-engine (python)"}
        if self.principals is not None:
            actor["principals"] = dict(self.principals())
        return actor

    # ------------------------------------------------------------------ leases

    def _acquire(self, subtrees: list[str], foreign: list[tuple[str, str]] | None = None) -> None:
        """Own subtrees plus each foreign move source address, in one sorted
        set (14 § Locking: ordered, released on conflict, retried until the
        lock timeout)."""
        holder = {"run_id": self.run_id, "host": socket.gethostname(), "pid": os.getpid()}
        wants = [(self.stack, subtree) for subtree in subtrees] + list(foreign or [])
        # 04 § Time: the deadline counts from before the successful attempt was sent
        leases, started = acquire_ordered(self.store, wants, holder, ttl=self.lease_ttl,
                                          lock_timeout=self.lock_timeout, clock=boottime, sleep=self._lease_pause)
        with self._lock:
            self._leases.extend(leases)
        self._lease_deadline = started + self.lease_ttl
        threading.Thread(target=self._renew_loop, name="buldoz-lease-renew", daemon=True).start()

    def _lease_pause(self, seconds: float) -> None:
        """A lease held by another run: wait (shown on the status line), then try again."""
        with self.progress.waiting("lease", "lease held by another run, retrying", seconds=seconds):
            time.sleep(seconds)

    def _renew_loop(self) -> None:
        while not self._stop_renew.wait(self.lease_ttl / 3):
            with self._lock:
                leases = list(self._leases)
            sent = boottime()
            renewed, lost = [], False
            for lease in leases:
                try:
                    renewed.append(self.store.renew(lease))
                except Exception:  # noqa: BLE001 - not renewed: the deadline stays, calls stop at it
                    renewed.append(lease)
                    lost = True
            with self._lock:
                self._leases = renewed
                if not lost:
                    self._lease_deadline = sent + self.lease_ttl

    def _check_lease(self) -> None:
        """Called before every cloud call (04 § Time, EN-26). A run aborted by
        another action (store consistency error, lease lost) makes none either:
        the actions already running stop at their next call (polls, steps)."""
        if self._abort.is_set():
            raise RunAborted(f"run {self.run_id}: aborted by another action (lease or store consistency error), "
                             "no further cloud call (run `bdz recover`)")
        if self._leases and boottime() >= self._lease_deadline - self.lease_margin:
            raise LeaseExpired(f"run {self.run_id}: lease not renewed in time, no further cloud call "
                               "(run `bdz recover`)")

    def _release(self) -> None:
        self._stop_renew.set()
        for lease in self._leases:
            try:
                self.store.release(lease)
            except Exception:  # noqa: BLE001 - expired or taken over: nothing to release
                pass
        self._leases = []

    def _purge_tombstones(self) -> list[str]:
        """03 § resources (proposal: done at the end of a successful apply, on
        the rows its leases cover): tombstones past the store's retention are
        deleted, ``moved`` ones only once their chain of moves ends in a
        deleted object (14 § After the move)."""
        try:
            meta, _ = self.store.meta()
            days = float((meta.get("settings") or {}).get("tombstone_retention_days", 30))

            def fence(address: str) -> int | None:
                try:
                    return self._fence(address)
                except ExecutionError:
                    return None

            return purge_tombstones(self.store, self.stack, fence=fence, retention_days=days)
        except StoreError:
            return []  # a row changed meanwhile: the next apply purges it

    def _fence(self, address: str, stack: str | None = None) -> int:
        stack = stack or self.stack
        with self._lock:
            matching = [lease for lease in self._leases if lease.stack == stack and covers(lease.subtree, address)]
        if not matching:
            raise ExecutionError(f"no lease of this run covers {stack}/{address}")
        return max(matching, key=lambda lease: len(lease.subtree)).fence

    # ------------------------------------------------------------------ DAG

    def _run_dag(self, plan: Mapping[str, Any], result: ExecutionResult,
                 stops: Mapping[str, str] | None = None) -> None:
        actions = {a["id"]: a for a in plan.get("actions", [])}
        for action_id, action in actions.items():
            result.outcomes[action_id] = ActionOutcome(action_id, action["address"], action["kind"])
            if action_id in (stops or {}):
                result.outcomes[action_id].status = "stale"
                result.outcomes[action_id].error = {"message": stops[action_id]}
        # Ready-queue scheduler (Kahn), O(actions + edges): each action counts
        # its dependencies not finished yet; a finished (or blocked) action
        # decrements its dependents' counters and looks at them again. An
        # action is blocked as soon as one dependency is failed/blocked/stale/
        # exceeded, started once all are finished, in plan order among those
        # that became ready together.
        order = {action_id: i for i, action_id in enumerate(actions)}
        deps_of = {action_id: list(dict.fromkeys(action.get("after_actions", [])))
                   for action_id, action in actions.items()}
        dependents: dict[str, list[str]] = {}
        for action_id, deps in deps_of.items():
            for dep in deps:
                dependents.setdefault(dep, []).append(action_id)
        waiting = {action_id: len(deps) for action_id, deps in deps_of.items()}
        done: set[str] = set()
        submitted: set[str] = set()
        running: dict[Future, str] = {}
        # finished futures, in completion order: O(1) per action (concurrent.futures.wait
        # installs a waiter on every running future at each call)
        completed: queue.SimpleQueue[Future] = queue.SimpleQueue()
        workers = self._workers()
        aborted_swept = False
        self.progress.phase("applying", total=len(actions))

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="buldoz-exec") as pool:

            def settle(first: list[str]) -> None:
                """Look at ``first`` (in order), and at the dependents of every
                action that finishes being looked at (blocked), until nothing changes."""
                todo = list(reversed(first))
                while todo:
                    action_id = todo.pop()
                    outcome = result.outcomes[action_id]
                    if outcome.status != "pending" or action_id in submitted:
                        continue
                    if self._abort.is_set():
                        outcome.status = "blocked"
                        outcome.error = {"message": "run aborted (lease or store consistency error)"}
                    else:
                        deps = deps_of[action_id]
                        bad = [d for d in deps if result.outcomes[d].status in _NOT_DONE]
                        if bad:
                            outcome.status = "blocked"
                            outcome.error = {"message": f"a dependency is {result.outcomes[bad[0]].status} "
                                                        f"({bad[0]} {result.outcomes[bad[0]].address})"}
                        elif waiting[action_id] == 0:
                            submitted.add(action_id)
                            future = pool.submit(self._timed_action, actions[action_id], outcome)
                            running[future] = action_id
                            future.add_done_callback(completed.put)
                            continue
                        else:
                            continue
                    todo.extend(reversed(finish(action_id)))

            def finish(action_id: str) -> list[str]:
                """``action_id`` is finished or blocked: its dependents, in plan order."""
                done.add(action_id)
                self.progress.end(action_id, failed=result.outcomes[action_id].status == "failed")
                if self.on_outcome is not None:
                    try:
                        self.on_outcome(result.outcomes[action_id])
                    except Exception:  # noqa: BLE001 - a display hook never stops the run
                        pass
                nexts = dependents.get(action_id, [])
                for dependent in nexts:
                    waiting[dependent] -= 1
                return sorted(nexts, key=order.__getitem__)

            settle(list(actions))
            while running:
                finished = [completed.get()]
                while True:
                    try:
                        finished.append(completed.get_nowait())
                    except queue.Empty:
                        break
                ready: list[str] = []
                for future in finished:
                    action_id = running.pop(future)
                    future.result()  # _run_action never raises for provider errors
                    ready += finish(action_id)
                if self._abort.is_set() and not aborted_swept:
                    aborted_swept = True  # every action not started yet is blocked
                    ready = list(actions)
                settle(sorted(set(ready), key=order.__getitem__))
        for outcome in result.outcomes.values():
            if outcome.status == "pending":
                outcome.status = "blocked"
                outcome.error = {"message": "dependency cycle or unreachable action"}

    def _workers(self) -> int:
        """One thread per call the backends may have in flight: the sum of the
        per-kind caps (``Describe.concurrency.max_inflight``, lowered by the
        ``max_inflight`` setting, 05), which ``_Inflight`` enforces per kind.
        Bounded by ``_MAX_WORKERS`` (threads, not a contract)."""
        limits = [inflight.limit for inflight in self._inflight.values()]
        if not limits:  # _run_dag without execute(): the declared caps
            limits = [int(((c.description or {}).get("concurrency") or {}).get("max_inflight") or 8)
                      for c in self.clients.values()]
        return max(1, min(_MAX_WORKERS, sum(limits)))

    def _timed_action(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        self.progress.begin(outcome.id, outcome.address, _VERBS.get(outcome.kind, outcome.kind))
        started = time.monotonic()
        try:
            self._run_action(action, outcome)
        finally:
            outcome.seconds = round(time.monotonic() - started, 3)

    def _run_action(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        handler: Callable[[Mapping[str, Any], ActionOutcome], None] = getattr(
            self, "_do_" + action["kind"].replace(".", "_"))
        self._local.open = []
        self._local.settle = []
        try:
            handler(action, outcome)
            # rows written, entries closed: read back what may have been stale
            # (EN-45) before dependents see the action done
            self._settle_pending(read=True)
            if outcome.status == "pending":
                outcome.status = "done"
        except Exceeded as exc:
            # 08 § Envelope rule: nothing was sent for this action.
            outcome.status = "exceeded"
            outcome.error = {"message": f"{exc} — re-plan needed"}
        except ProviderError as exc:
            outcome.status = "failed"
            outcome.error = exc.to_dict()
            if exc.error_class == "Forbidden":
                outcome.error = self._forbidden(action, outcome.error)
        except (LeaseExpired, StoreError, CredentialError) as exc:
            # Lease gone, a conditional write failed despite the lease (03 §
            # Write protocol: a store consistency error), or the apply
            # credentials cannot be renewed (10 § Expiry): abort the run.
            # Entries stay open for recover, which reconciles from the cloud.
            self._abort.set()
            outcome.status = "failed"
            if isinstance(exc, RunAborted):
                code = "RunAborted"
            elif isinstance(exc, LeaseExpired):
                code = "LeaseExpired"
            elif isinstance(exc, CredentialError):
                code = "CredentialsExpired"
            else:
                code = f"Store{exc.code}"
            outcome.error = {"class": "Fatal", "code": code, "message": f"{exc} (run aborted; run `bdz recover`)"}
            return
        except Exception as exc:  # noqa: BLE001 - recorded on the action, the run goes on
            outcome.status = "failed"
            outcome.error = {"class": "Fatal", "message": f"{type(exc).__name__}: {exc}"}
        if self._local.settle:
            self._settle_pending(read=False)  # the action failed after a write: report, do not read
        if outcome.error:
            outcome.error = self.redactor(outcome.error)  # 15 § Redaction: errors may echo a value
        if outcome.status == "failed":
            for address, seq in list(self._local.open):
                try:
                    self._journal_update(address, seq, {"status": "failed", "error": outcome.error})
                except Exception:  # noqa: BLE001 - lease lost: recover will see the open entry
                    pass

    # ------------------------------------------------------------------ helpers

    def _backend(self, backend_id: str) -> tuple[BackendClient, Mapping[str, Any]]:
        spec = self.backends.get(backend_id)
        if spec is None:
            raise ExecutionError(f"unknown backend {backend_id!r}")
        return self.clients[spec["kind"]], spec.get("config", {})

    def _entry(self, type_name: str) -> Mapping[str, Any]:
        return self.registries[type_name.split(":", 1)[0]].entry(type_name)

    def _stepwise(self, action: Mapping[str, Any], entry: Mapping[str, Any]) -> bool:
        """Composite steps are separate calls only with the extension; a plain
        provider applies the whole resource in one call (05 § Operation mapping)."""
        if not entry.get("composite"):
            return False
        client, _ = self._backend(action["backend"])
        return ((client.description or {}).get("capabilities") or {}).get("steps", True) is not False

    def _row(self, address: str) -> Row | None:
        with self._lock:
            return self._rows.get(address)

    def _observation_stale(self, address: str) -> None:
        """◆ (simulation finding F15) A failed update may have changed the object
        (an attempt whose answer was lost) or met a change (`PreconditionFailed`):
        the row's cached observation no longer says what the object is. A type
        observed from that cache (no bulk owner list, 09 § Freshness) would plan
        from it — the same stale etag, "changed during apply" — until `max_age`:
        its `observed_at` is cleared so the next plan reads the object."""
        row = self._row(address)
        if row is None or not row.data.get("observed_at"):
            return
        try:
            self._put(address, {**row.data, "observed_at": None}, observation_only=True)
        except Exception:  # noqa: BLE001, S110 - a hint only: the action's own error is what to report
            pass

    def _put(self, address: str, data: dict[str, Any], *, observation_only: bool = False) -> Row:
        current = self._row(address)
        data = with_backend_config(data, self.backends)
        expected = current.row_version if current is not None else None
        if current is not None and isinstance(data.get("observed"), dict):
            # 03 § resources: generated secrets are never read back — the row is
            # their only copy (enc), carried over every rewrite of `observed`
            # (at any depth)
            data = {**data, "observed": carry_enc(data["observed"], current.data.get("observed"))}
        if self.keys is not None and enc_fields(data):
            # 15 § Keys: fields under a retired key are re-encrypted when the row is written.
            data = reencrypt(self.keys, data, store_id=self.store_id, src=(self.stack, address),
                             dst=(self.stack, address), only_retired=True)
        row = self.store.put_resource(self.stack, address, data, expected, self._fence(address),
                                      observation_only=observation_only)
        with self._lock:
            self._rows[address] = row
        return row

    def _row_at(self, stack: str, address: str) -> Row | None:
        """A row of this stack, or of another stack of the store (move sources, 14)."""
        if stack == self.stack:
            return self._row(address)
        with self._lock:
            cached = self._foreign.get((stack, address))
        if cached is None:
            try:
                cached = self.store.get_resource(stack, address)
            except NotFound:
                return None
            with self._lock:
                self._foreign[(stack, address)] = cached
        return cached

    def _put_at(self, stack: str, address: str, data: dict[str, Any]) -> Row:
        """Conditional write of a row of ``stack`` with the fence of the lease
        covering it (14 § Locking: the source fence for source-row writes)."""
        if stack == self.stack:
            return self._put(address, data)
        current = self._row_at(stack, address)
        expected = current.row_version if current is not None else None
        if self.keys is not None and enc_fields(data):
            data = reencrypt(self.keys, data, store_id=self.store_id, src=(stack, address), dst=(stack, address),
                             only_retired=True)
        row = self.store.put_resource(stack, address, data, expected, self._fence(address, stack))
        with self._lock:
            self._foreign[(stack, address)] = row
        return row

    def _journal(self, address: str, op: str, step: str = "", intent: Mapping[str, Any] | None = None) -> int:
        with self._lock:
            self._seq += 1
            seq = self._seq
        entry = {"run_id": self.run_id, "seq": seq, "stack": self.stack, "address": address, "op": op,
                 "status": "intent", "intent": self.redactor(dict(intent or {})), "started_at": _iso(), "attempt": 0}
        if step:
            entry["step"] = step
        version = self.store.append_journal(entry, self._fence(address))
        with self._lock:
            self._journal_versions[seq] = version
        self._local.open.append((address, seq))
        return seq

    def _journal_update(self, address: str, seq: int, patch: dict[str, Any]) -> None:
        with self._lock:
            version = self._journal_versions.pop(seq, None)
        if version is None:  # never written by this run, or the last write's outcome is unknown
            _, version = self.store.get_journal(self.run_id, seq)
        version = self.store.update_journal(self.run_id, seq, self.redactor({**patch, "updated_at": _iso()}),
                                            version, self._fence(address))
        with self._lock:
            self._journal_versions[seq] = version
        if patch.get("status") in ("done", "failed", "abandoned") and (address, seq) in self._local.open:
            self._local.open.remove((address, seq))

    def _leave_open(self, address: str, seq: int, outcome: Mapping[str, Any] | None = None) -> None:
        """The entry stays open for recover whatever the action's outcome (the
        object may exist): ``outcome`` (the identifier known) is journaled first."""
        if outcome:
            try:
                self._journal_update(address, seq, {"outcome": dict(outcome)})
            except Exception:  # noqa: BLE001 - recover still finds it by markers / identify
                pass
        if (address, seq) in self._local.open:
            self._local.open.remove((address, seq))

    def _client_token(self, address: str, op: str, step: str = "", send: int = 0) -> str:
        """03 § journal: deterministic per (run, address, op, step), reused on
        retries; ``send`` > 0: the n-th re-send of a lost operation (05 § poll)."""
        return hashlib.sha256(f"{self.run_id}|{address}|{op}|{step}|{send}".encode()).hexdigest()[:32]

    def _markers(self, backend_id: str, address: str) -> dict[str, str]:
        return marker_tags(self.codecs.get(backend_id), self.store_id, self.stack, address)

    # ------------------------------------------------------------------ late binding

    def _fill(self, value: Any, address: str, *, for_send: bool, path: tuple = ()) -> Any:
        """Fill ``unknown`` from earlier results; for the call, replace HMACs by
        the plaintext they stand for (secret refs, sensitive literals of the IR)."""
        if isinstance(value, list):
            return [self._fill(v, address, for_send=for_send, path=path + (i,)) for i, v in enumerate(value)]
        if not isinstance(value, Mapping):
            return value
        tag = value.get("$t")
        if tag == "unknown" and value.get("secret"):
            # a secret the plan did not resolve (--no-secrets, 10): resolved now
            # with the secrets phase; stored as its HMAC like any given secret
            ref = value["secret"]
            if ref not in self.secrets:
                raise ExecutionError(f"secret {ref} is not resolved for this apply")
            self.redactor.add(self.secrets[ref])
            return self.secrets[ref] if for_send else hmac_value(*self.hmac_key, self.secrets[ref], ref)
        if tag == "unknown" and value.get("literal"):
            # a sensitive literal a --no-secrets plan could not hash (15): the program's value
            src = value["from"]
            node = self._ir_nodes.get(src["address"])
            plain = _NOT_LITERAL
            if node is not None:
                plain = _literal((node.get("properties") or {}).get(src["path"][0], _NOT_LITERAL))
                for step in src["path"][1:]:  # a mark inside a property (sensitive_paths)
                    try:
                        plain = plain[step] if plain is not _NOT_LITERAL else plain
                    except (KeyError, IndexError, TypeError):
                        plain = _NOT_LITERAL
            if plain is _NOT_LITERAL:
                raise ExecutionError(f"{address} {list(path)}: the sensitive literal is not available (a plan "
                                     "made without secrets is applied with its program)")
            self._remember_plain(plain)
            return plain if for_send else hmac_value(*self.hmac_key, plain)
        if tag == "unknown":
            src = value["from"]
            with self._lock:
                source = self._results.get(src["address"])
            if source is None:
                raise ExecutionError(f"late binding: {src['address']} has no result yet")
            current: Any = source["props"]
            for step in src["path"]:
                if not isinstance(current, (Mapping, list)):
                    raise ExecutionError(f"late binding: {src['address']} {src['path']} is not available")
                try:
                    current = current[step]
                except (KeyError, IndexError):
                    raise ExecutionError(f"late binding: {src['address']} {src['path']} is not available") from None
            if is_enc(current):  # a generated secret kept by the source row (15)
                if not for_send:
                    return {"$t": "hmac", "k": current["hk"], "v": current["h"]}
                return self._decrypt_field(src["address"], ["observed", *src["path"]], current)
            if not for_send and src["path"] and src["path"][0] in source["sensitive"]:
                return hmac_value(*self.hmac_key, current)
            return current
        if tag == "cel":
            # 08 § Unknowns (proposal): a cel over values the plan did not know
            # (``Output.json_dumps`` over an ARN made in this run), evaluated
            # now with its env filled, as the planner evaluates a known one
            env = {k: self._fill(v, address, for_send=True, path=path) for k, v in (value.get("env") or {}).items()}
            try:
                result = evaluate(value["src"], env)
            except CelError as exc:
                raise ExecutionError(f"{address} {list(path)}: cel: {exc}") from None
            if for_send:
                return result
            stored = self._fill(value.get("env") or {}, address, for_send=False, path=path)
            hmacs = _hmacs(stored)
            if not hmacs:
                return result
            # 15 § Sensitivity: a cel over a sensitive binding is sensitive — its
            # HMAC, with the refs it came from (as the planner does)
            if isinstance(result, str):
                self.redactor.add(result)
            out = hmac_value(*self.hmac_key, result)
            refs = sorted({r for h in hmacs for r in ([h["ref"]] if h.get("ref") else []) + list(h.get("refs") or [])})
            if refs:
                out["refs"] = refs
            return out
        if tag == "fn":
            return self._late_call(value, address, path)
        if tag == "lit":  # data, whatever its keys: never filled
            return value
        if tag == "interp":
            parts = [self._fill(p, address, for_send=for_send, path=path) for p in value["parts"]]
            if all(not (isinstance(p, Mapping) and "$t" in p) for p in parts):  # a map value is text too
                return interp_text(parts)  # the planner's text (str() wrote True, None…)
            if not for_send and any(isinstance(p, Mapping) and p.get("$t") == "hmac" for p in parts):
                # 15 § Sensitivity: a string built from secrets is sensitive — the HMAC
                # of the whole value, with the refs it came from (as the planner does)
                sent = self._fill(value, address, for_send=True, path=path)
                if isinstance(sent, str):
                    self.redactor.add(sent)
                    out = hmac_value(*self.hmac_key, sent)
                    refs = sorted({r for p in parts if isinstance(p, Mapping) and p.get("$t") == "hmac"
                                   for r in ([p["ref"]] if p.get("ref") else []) + list(p.get("refs") or [])})
                    if refs:
                        out["refs"] = refs
                    return out
            return {"$t": "interp", "parts": parts}
        if tag == "hmac":
            if not for_send:
                return {k: v for k, v in value.items() if k != "from"}
            if value.get("ref"):
                if value["ref"] not in self.secrets:
                    raise ExecutionError(f"secret {value['ref']} is not resolved for this apply")
                self.redactor.add(self.secrets[value["ref"]])
                return self.secrets[value["ref"]]
            if value.get("from"):  # plan schema hmac.from: another row's encrypted field
                src = value["from"]
                row = self._row(src["address"])
                held: Any = (row.data if row is not None else {})
                for step in src["path"]:
                    held = held.get(step) if isinstance(held, Mapping) else None
                if is_enc(held):
                    return self._decrypt_field(src["address"], src["path"], held)
                with self._lock:
                    source = self._results.get(src["address"])
                current = (source or {}).get("props", {}).get(src["path"][-1]) if source else None
                if current is not None and not isinstance(current, Mapping):
                    return current  # created in this run: the plaintext result
                raise ExecutionError(f"{address} {list(path)}: {src['address']} {src['path']} is not available")
            with self._lock:
                if value["v"] in self._plain:
                    return self._plain[value["v"]]
            raise ExecutionError(f"{address} {list(path)}: no plaintext for this sensitive value")
        return {k: self._fill(v, address, for_send=for_send, path=path + (k,)) for k, v in value.items()}

    def _late_call(self, value: Mapping[str, Any], address: str, path: tuple) -> Any:
        """20 § Unknowns (FN4): an ``fn`` plan value, evaluated now that its
        arguments are known, as the planner evaluates a known one — the same
        result for sending and storing (a function result is never
        sensitive). A sensitive argument (a value filled from a sensitive
        attribute or a generated secret) or a failing call fails the action:
        ``ProviderError`` of class ``Invalid`` naming the fn ref, the call
        site, the address and the path (20 § Errors), never retried."""
        ref, origin = value["fn"], value.get("origin")

        def failed(message: str) -> ProviderError:
            return ProviderError("Invalid", str(FunctionCallError(ref, address, path, origin, message)),
                                 code="function")

        args = [self._fill(a, address, for_send=False, path=path) for a in value.get("args") or []]
        for i, arg in enumerate(args):
            if _hmacs(arg):
                raise failed(f"argument {i + 1} is sensitive: a function result would be a plan-visible "
                             "derivative of a secret (20 § Sensitivity)")
        with self._fn_lock:
            try:
                result = self.functions.call(ref, [_unlit(a) for a in args])
            except FunctionFailed as exc:
                raise failed(str(exc)) from None
        # a result holding "$t" keys (jsondecode of such a text) is data, as in the plan
        return {"$t": "lit", "v": result} if _has_tag(result) else result

    def _remember_plain(self, value: Any, *, redact: bool = True) -> None:
        """Index a sensitive plaintext by its HMAC (the plan carries HMACs only)
        and, with ``redact``, add it to the run's redactor (15 § Redaction)."""
        if value is None:
            return
        if redact:
            self.redactor.add(value)
        with self._lock:
            self._plain[hmac_value(*self.hmac_key, value)["v"]] = value

    def _sensitive_props(self, type_name: str) -> set[str]:
        try:
            entry = self._entry(type_name)
        except Exception:  # noqa: BLE001 - unknown namespace: nothing is known sensitive
            return set()
        out = {k[1:] for k, m in (entry.get("properties") or {}).items() if m.get("sensitive")}
        return out | {p[0] for p in entry.get("write_only") or []}

    def _sensitive_nested(self, type_name: str) -> list[tuple[Any, ...]]:
        """The registry's ``sensitive`` paths below the top level (``*`` allowed)."""
        try:
            entry = self._entry(type_name)
        except Exception:  # noqa: BLE001 - unknown namespace: nothing is known sensitive
            return []
        return [p for p in registry_sensitive(entry) if len(p) > 1]

    def _unseal(self, plan: Mapping[str, Any]) -> None:
        """Plan files (08, 15): the sensitive literals the actions send travel
        encrypted in ``sealed``; decrypting them needs the stack's data key."""
        sealed = plan.get("sealed") or {}
        if not sealed:
            return
        if self.keys is None:
            raise ExecutionError("the plan carries sealed sensitive literals: an apply needs the store keys "
                                 "(settings encryption.kek, secrets phase)")
        for hexv, item in sealed.items():
            self._remember_plain(self.keys.decrypt(self.stack, [self.store_id, self.stack, "plan", plan["nonce"],
                                                               hexv], item))

    def _decrypt_field(self, address: str, path: list[Any], item: Mapping[str, Any]) -> Any:
        """The plaintext of an encrypted field of ``address``'s row (``path``
        starts with the column), for a call that sends it (15)."""
        if self.keys is None:
            raise ExecutionError(f"{address} {path}: an encrypted field needs the store keys (secrets phase)")
        value = self.keys.decrypt(self.stack, [self.store_id, self.stack, address, list(path)], item)
        self.redactor.add(value)
        return value

    def read_prior(self, address: str, row: Mapping[str, Any]) -> dict[str, Any] | None:
        """A plain provider's read of ``address``'s object starts from its
        row's last provider state (05 § observe, ``provider_plan.refresh_prior``:
        the plan's rule, so a plan file's observations compare)."""
        from .crypto import EncryptionError
        from .provider_plan import refresh_prior

        def decrypt(path: Sequence[Any], item: Mapping[str, Any]) -> Any:
            if self.keys is None:
                return None
            try:
                return self._decrypt_field(address, list(path), item)
            except EncryptionError:
                return None

        return refresh_prior(row, decrypt)

    def _plain_prior(self, address: str, prior: Mapping[str, Any]) -> dict[str, Any]:
        """SC-12 (tf-aws step 5): a plain provider plans an update from the
        prior state as it stored it — its sensitive values in plaintext — and
        its ``private`` blob. Stored markers resolved: an ``enc`` field
        decrypted, an HMAC of the row's stored secret (a read gives its HMAC)
        by that secret, an HMAC whose plaintext the run holds by it. What is
        left (no store keys, a plaintext nobody holds) the backend sends null."""
        out = dict(prior)
        row = self._row(address)
        stored = (row.data.get("observed") if row is not None else None) or {}
        observed = copy.deepcopy(carry_enc(dict(prior.get("observed") or {}), stored))
        for path in sorted(marker_paths(observed), key=len):
            item = get_at(observed, path)
            if not path or not is_marker(item):
                continue
            kept = get_at(stored, path)
            if is_marker(item, ("enc",)) and self.keys is not None:
                value = self._decrypt_field(address, ["observed", *path], item)
            elif is_marker(kept, ("enc",)) and kept.get("h") == item.get("v") and self.keys is not None:
                value = self._decrypt_field(address, ["observed", *path], kept)
            elif item.get("v") in self._plain:
                value = self._plain[item["v"]]
            else:
                continue
            set_at(observed, path, value)
        out["observed"] = observed
        if row is not None and row.data.get("private") and not out.get("private"):
            out["private"] = base64.b64decode(row.data["private"])
        return out

    def _project_delete_prior(self, address: str, prior: Mapping[str, Any]) -> dict[str, Any]:
        """19 § Secrets (PP4 open question 1, decided 12-23): a project
        provider's delete gets the row's secrets back. Each HMAC marker of
        ``prior.applied`` that keeps its ``ref`` is resolved now — fetched at
        delete time, in memory only, redacted, never stored — and one whose
        plaintext this run holds (a sensitive literal the program still
        declares) is given it. What cannot be re-resolved (a value derived
        from secrets, ``refs``; a literal the program no longer declares)
        stays its marker. A ref that cannot be resolved fails the delete
        before any call, naming the ref (the row is kept)."""
        applied = copy.deepcopy(dict(prior.get("applied") or {}))
        for path in marker_paths(applied, ("hmac",)):
            item = get_at(applied, path)
            if not path or not isinstance(item, Mapping):
                continue
            ref = item.get("ref")
            if isinstance(ref, str) and ref:
                try:
                    value = self.secrets[ref]
                except KeyError:
                    raise ProviderError(
                        "Fatal", f"{address}: secret {ref} (applied input {'.'.join(map(str, path))}) cannot be "
                        "resolved for its delete; a project provider's delete gets its secrets back at delete "
                        "time (19 § Secrets)", code="SecretUnavailable") from None
                self.redactor.add(value)
            else:
                with self._lock:
                    if item.get("v") not in self._plain:
                        continue
                    value = self._plain[item["v"]]
            set_at(applied, path, value)
        return {**prior, "applied": applied}

    def _prepare(self, action: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """(what is sent, what is stored as applied_inputs)."""
        after = action.get("after") or {}
        address = action["address"]
        replace_on = (self.nodes.get(address) or {}).get("replace_on")
        if has_calls(replace_on):  # 20 § Unknowns: its calls fail the action before any call, not after
            self._fill(replace_on, address, for_send=False, path=("lifecycle", "replace_on"))
        send = {k: self._fill(v, address, for_send=True, path=(k,)) for k, v in after.items()}
        applied = {k: self._fill(v, address, for_send=False, path=(k,)) for k, v in after.items()}
        return send, applied

    def _deadline(self, address: str, op: str) -> float:
        """``lifecycle.timeouts[op]`` of the node (the plan's ``nodes``), else —
        a resource removed from the program has no node — of its state row,
        which keeps the lifecycle of its last apply (03; fix-engine-followups);
        else the registry's default for the type (02 ``timeouts``)."""
        node = self.nodes.get(address)
        row = self._rows.get(address)
        if node is not None:
            lifecycle = node.get("lifecycle") or {}
        else:
            lifecycle = (row.data.get("lifecycle") if row is not None else None) or {}
        timeouts = lifecycle.get("timeouts") or {}
        iso = timeouts.get(op)
        type_name = (node or {}).get("type") or (row.data.get("type") if row is not None else None)
        if not iso and type_name:
            try:
                iso = (self._entry(type_name).get("timeouts") or {}).get(op)
            except (KeyError, LookupError):
                iso = None
        seconds = _DEFAULT_TIMEOUT
        if iso:
            seconds = _iso_duration(iso)
        return time.monotonic() + seconds

    @staticmethod
    def _wall(deadline: float) -> _dt.datetime:
        """A monotonic deadline as the wall-clock instant sent to the provider (05 § apply)."""
        return _dt.datetime.now(_dt.UTC) + _dt.timedelta(seconds=deadline - time.monotonic())

    # ------------------------------------------------------------------ provider calls

    def _call(self, action: Mapping[str, Any], outcome: ActionOutcome, seq: int, *, op: str,
              desired: Mapping[str, Any] | None = None, identifier: Any = None, step: str = "",
              prior: Mapping[str, Any] | None = None, ownership: bool = True) -> Done:
        """One provider mutation with the 05 reactions; returns once it is Done."""
        address = action["address"]
        backend_id = action["backend"]
        client, config = self._backend(backend_id)
        type_name = action["type"]
        token = self._client_token(address, op, step)
        deadline = self._deadline(address, op)
        prior = dict(prior or {})
        if getattr(client, "plain", False) and op == "update":
            prior = self._plain_prior(address, prior)  # SC-12 (a delete needs no prior secret)
        elif getattr(client, "plain", False) and op == "delete":
            prior = {}  # the plain layer reads the object it deletes
        elif getattr(client, "project", False) and op == "delete":
            prior = self._project_delete_prior(address, prior)  # 19 § Secrets (decided 12-23)
        markers = self._markers(backend_id, address) if ownership else None
        precondition_retried = False
        lost = [False]  # an attempt of this entry may have created the object (its answer was lost)
        tokens = [token]  # the client token of each send (a lost operation is sent again: 05 § poll)
        made: list[Any] = [None]  # the identifier a create's Pending gave
        resends: list[dict[str, Any]] = []  # journaled (03 § journal `resends`)
        own = self._entry(type_name).get("ownership") or {}
        # ◆ (simulation finding F14) a create-then-tag type's create call tags
        # after creating (05 § apply): an attempt failed retryably (a throttled
        # tag call) may have left the object, unmarked, for the retry to meet.
        # (A definite error is not retried: `_created_before_failure` keeps it.)
        tag_after = op == "create" and bool(own.get("tag_property")) and not own.get("tag_on_create")
        # ◆ (simulation finding F5) the object a create made before its tag call
        # failed, named by the error (05 § apply): never created again; the
        # next attempt tags it (an update sending the tags only).
        tagging: list[Any] = [None]
        retag_step = "tags" if tag_after and self._stepwise(action, self._entry(type_name)) and any(
            s.get("name") == "tags" for s in (self._entry(type_name).get("composite") or {}).get("steps", [])) else ""
        tag_prop = (own.get("tag_property") or [None])[0]
        # what the last attempt left: whether it may have made the object
        maybe_made = [False]

        # A plain provider writes the whole resource (no steps, 05 § Operation
        # mapping): the retag sends every desired value (the steps the failed
        # create did not run with it) over the object as it is now.
        whole = ((client.description or {}).get("capabilities") or {}).get("steps", True) is False

        def send() -> Done | Pending:
            # the deadline goes with the call: the provider stops waiting at it,
            # and the RPC lasts until then (backend.mutation_timeout)
            if tagging[0] is not None:
                return client.apply(backend_id, config, op="update", type_name=type_name,
                                    desired=dict(desired or {}) if whole else
                                    {k: v for k, v in (desired or {}).items() if k == tag_prop},
                                    identifier=tagging[0], step=retag_step, prior={}, ownership_tags=markers,
                                    client_token=self._client_token(address, "update", retag_step),
                                    deadline=self._wall(deadline))
            try:
                result = client.apply(backend_id, config, op=op, type_name=type_name, desired=desired,
                                      identifier=identifier, step=step, prior=prior, ownership_tags=markers,
                                      client_token=tokens[-1], deadline=self._wall(deadline))
                outcome.output.extend(getattr(result, "output", None) or [])
                return result
            except ProviderError as exc:
                outcome.output.extend(getattr(exc, "output", None) or [])
                if op == "create" and exc.identifier is not None:
                    tagging[0] = exc.identifier  # made, its tag call failed: tagged by the next attempt
                    raise
                maybe_made[0] = exc.outcome_unknown or (exc.error_class in _MAYBE_DONE
                                                        and not exc.refresh_credentials)
                if maybe_made[0] or (tag_after and exc.error_class in _RETRIED):
                    lost[0] = True  # (expired credentials: refused, nothing done)
                raise

        existing = None
        honoured = ((client.description or {}).get("capabilities") or {}).get("client_token", True) is not False
        if op == "create" and (self._idempotency(type_name) != "client_token" or not honoured):
            # A retried create is not deduplicated by the provider (no client
            # token, or a plain provider that drops it): look for the object of
            # the first attempt before sending it again (03 § Recover).
            # A create-then-tag type's object found unmarked is not taken as it
            # is (its tag call never ran or failed): the create is sent again —
            # a provider whose create of an existing identical natural-key object
            # answers it (SQS CreateQueue) then tags it, in this run; one that
            # answers AlreadyExists has it taken below (F14).
            def existing() -> Done | None:
                if tagging[0] is not None:
                    return None  # the object is known: it is tagged, not looked for
                if maybe_made[0] and self._unfindable(type_name):
                    # ◆ (simulation finding F5) the attempt may have made the
                    # object and nothing could find it (no client token, natural
                    # key or derived identity; its tags never written): a retry
                    # would make a second one. Not sent again: the entry stays
                    # open, recover reports the possible orphans.
                    raise ProviderError("Transient", f"{address}: the create may have made an object that nothing "
                                        "can find (no client token, natural key or derived identity, its tags not "
                                        "written): not sent again", code="PossibleOrphan", outcome_unknown=True)
                return self._existing_create(action, desired, tokens[-1], lost=lost[0] and not tag_after)

        try:
            while True:  # one pass per send of the operation (a lost one is sent again)
                while True:
                    try:
                        result = self._attempts(action, outcome, seq, op, deadline, send, step=step,
                                                before_retry=existing)
                        break
                    except ProviderError as exc:
                        cls = exc.error_class
                        if cls == "PreconditionFailed" and op == "update" and identifier is not None:
                            if precondition_retried:
                                raise
                            fresh = self._reobserve(action, identifier)
                            if fresh is None:
                                raise ProviderError("NotFound", f"{address}: deleted outside during apply",
                                                    code=exc.code) from None
                            read_only = {str(p[0]) for p in self._entry(type_name).get("read_only") or []}
                            if not _intent_holds(desired, prior.get("observed"), fresh.get("properties") or {},
                                                 self.hmac_key, read_only):
                                raise ProviderError(
                                    "PreconditionFailed",
                                    f"{address}: changed during apply (the object changed after the plan observed it; "
                                    "plan again)", code=exc.code) from None
                            with self._lock:
                                self._stats["precondition_retries"] += 1
                            precondition_retried = True
                            prior = {**prior, "observed": fresh.get("properties") or {}, "etag": fresh.get("etag", "")}
                            continue
                        if cls == "AlreadyExists" and op == "create":
                            found = self._existing_create(action, desired, tokens[-1], lost=lost[0])
                            if found is not None:
                                result = found
                                break
                            raise ProviderError(
                                "AlreadyExists",
                                f"{address}: an object with this identity already exists and is not owned by this "
                                "stack; adopt it with ResourceOptions(import_=...) or rename the resource",
                                code=exc.code) from None
                        if cls == "NotFound" and op == "update":
                            raise ProviderError(
                                "NotFound", f"{address}: deleted outside (it is not recreated in this run; plan again)",
                                code=exc.code) from None
                        if cls == "Forbidden":
                            raise ProviderError(
                                "Forbidden",
                                f"{exc.message} (credentials of phase apply for backend {backend_id})",
                                code=exc.code) from None
                        raise
                dead: ProviderError | None = None
                retag = False
                # 13 § Status line: the whole operation (its polls and the pauses between them)
                with self.progress.waiting((action["id"], "operation"), "operation running", label=address):
                    while isinstance(result, Pending):
                        # the provider accepted the call: from now on, a failure (a poll that
                        # fails, the deadline) does not say whether the operation completes
                        lost[0] = True
                        if result.identifier is not None:
                            made[0] = result.identifier
                        self._journal_update(address, seq, {"status": "pending", "lro_token": result.lro_token,
                                                            "outcome": {"identifier": made[0]}})
                        if time.monotonic() > deadline:
                            # still running in the cloud: whether it ends well is not known
                            raise ProviderError("Fatal", f"{address}: operation did not finish before its deadline",
                                                code="DeadlineExceeded", outcome_unknown=True)
                        time.sleep(min(max(result.retry_after, 0.02), 2.0))
                        token_ = result.lro_token
                        try:
                            result = self._attempts(
                                action, outcome, seq, "poll", deadline,
                                lambda token_=token_: client.poll(backend_id, config, type_name=type_name,
                                                                  lro_token=token_, deadline=self._wall(deadline)))
                        except ProviderError as exc:
                            if op == "create" and exc.identifier is not None:
                                # ◆ (F5) the create finished, its tag call failed: the
                                # object is tagged by the next attempt (a definite error: kept)
                                tagging[0] = exc.identifier
                                if exc.error_class not in _RETRIED or time.monotonic() >= deadline:
                                    raise
                                retag = True
                                break
                            # 05 § poll ◆: a token still answering a retryable error once
                            # its retries are spent names an operation the provider lost
                            # (restarted) or one that failed retryably (Cloud Control's
                            # FAILED with ErrorCode Throttling…): polling it again cannot
                            # end. The operation is sent again, within the deadline.
                            if exc.error_class not in _RETRIED or getattr(exc, "deadline_reached", False) \
                                    or time.monotonic() >= deadline:
                                raise
                            dead = exc
                            break
                if retag:
                    continue
                if dead is None:
                    break
                if len(tokens) > self.max_attempts:
                    raise ProviderError(dead.error_class, f"{dead.message} (gave up after sending the operation "
                                        f"{len(tokens)} times)", code=dead.code, retry_after=dead.retry_after)
                if op == "create":
                    found = self._lost_create(action, desired, tokens[-1], made[0], dead)
                    if found is not None:
                        result = found
                        break
                elif op == "update" and prior.get("etag"):
                    # the lost update may have been applied: the re-send's
                    # precondition is the object as it is now, not as planned
                    fresh = self._reobserve(action, identifier)
                    if fresh is None:
                        raise ProviderError("NotFound", f"{address}: deleted outside during apply", code=dead.code)
                    prior = {**prior, "etag": fresh.get("etag", "")}
                tokens.append(self._client_token(address, op, step, len(tokens)))
                resends.append({"client_token": tokens[-1], "after": {"class": dead.error_class, "code": dead.code},
                                "at": _iso()})
                # 03 § Write protocol: the re-send is journaled before it is made (its
                # client token; the lost LRO token cleared: recover never polls it)
                self._journal_update(address, seq, {"lro_token": "", "resends": list(resends)})
                with self._lock:
                    self._stats["resends"] += 1
                self.faults.hit("C1")
        except ProviderError as exc:
            if op == "create" and tagging[0] is not None:
                if exc.identifier is None:
                    exc.identifier = tagging[0]  # its re-tag failed too: the object stays known
                raise
            if op == "create" and lost[0] and not exc.outcome_unknown:
                # 05 § apply: an attempt of this entry may have created the object
                # (its answer lost, or the operation accepted and then not followed
                # to its end): the create's outcome is unknown, whatever came after
                exc.outcome_unknown = True
            raise
        return result

    def _attempts(self, action: Mapping[str, Any], outcome: ActionOutcome, seq: int, op: str, deadline: float,
                  fn: Callable[[], Any], *, step: str = "",
                  before_retry: Callable[[], Done | None] | None = None) -> Any:
        """Call ``fn`` under the in-flight cap and the op family's rate; retry the
        classes 05 retries (same client_token, journal ``attempt``), within the
        action deadline and ``max_attempts``; raise anything else."""
        address = action["address"]
        kind = self.backends[action["backend"]]["kind"]
        limiter: FamilyLimiter | None = self.limits.family(kind, action["type"], op, step)
        inflight = self._inflight.get(kind)
        attempt = 0
        refreshed = False
        while True:
            if self.fresh_credentials is not None:  # before expiry, not after a failed call (10 § Expiry)
                self.fresh_credentials(action["backend"], "apply")
            if limiter is not None:
                limiter.acquire()
            with inflight if inflight is not None else _nullcontext():
                self._check_lease()
                outcome.calls += 1
                try:
                    result = fn()
                except ProviderError as exc:
                    error = exc
                else:
                    if limiter is not None:
                        limiter.on_success()
                    return result
            cls = error.error_class
            consistency = False
            if error.outcome_unknown and op in ("create", "update") and self._not_observable(action["type"]):
                # 19 § Not observable resources: neither verifiable nor safely sent again
                raise error
            if error.refresh_credentials:
                # 10 § Expiry: refresh the phase's credentials, retry once with
                # the same client_token. A refresh that fails, or credentials
                # still expired after it, stop the run cleanly: the journal
                # entry stays open for `recover`.
                if refreshed:
                    raise CredentialsExpired(action["backend"], "apply",
                                             f"still expired after a refresh ({error.code or cls})")
                refreshed = True
                if self.refresh_credentials is not None:
                    self.refresh_credentials(kind, action["backend"], "apply")
                with self._lock:
                    self._stats["credential_refreshes"] += 1
                continue
            elif cls == "Throttled":
                if limiter is not None:
                    limiter.on_throttle(error.retry_after)
                with self._lock:
                    self._stats["throttled"] += 1
            elif not (cls in _RETRIED or (cls == "DependencyViolation" and op == "delete")):
                if not self._consistency_retry(action, cls):
                    raise error
                consistency = True
            attempt += 1
            # A consistency pair (EN-32) is bounded by its window, which
            # _consistency_retry checks on every failure, not by max_attempts.
            if attempt >= self.max_attempts and not consistency:
                raise ProviderError(cls, f"{error.message} (gave up after {attempt} attempts)", code=error.code,
                                    retry_after=error.retry_after, outcome_unknown=error.outcome_unknown) from None
            cap = self.consistency_cap if consistency else self.retry_cap
            pause = error.retry_after if error.retry_after else random.uniform(
                0, min(cap, self.retry_base * (2 ** attempt)))
            if cls == "Throttled" and limiter is not None:
                pause = 0.0  # the limiter holds the family back for retry_after
            if time.monotonic() + pause > deadline:
                stop = ProviderError(cls, f"{error.message} (deadline reached after {attempt} attempts)",
                                     code=error.code, outcome_unknown=error.outcome_unknown)
                stop.deadline_reached = True  # nothing more is sent for this action (a lost LRO: 05 § poll)
                raise stop from None
            with self._lock:
                self._stats["retries"] += 1
            try:
                self._journal_update(address, seq, {"attempt": attempt})
            except Exception:  # noqa: BLE001 - poll of a closed entry: the counter is informative
                pass
            if pause > 0:
                with self.progress.waiting((action["id"], "retry"),
                                           "throttled, retrying" if cls == "Throttled" else f"{cls}, retrying",
                                           label=address, seconds=pause, warning=True):
                    time.sleep(pause)
            if before_retry is not None and cls != "Throttled":
                found = before_retry()
                if found is not None:
                    return found

    # ------------------------------------------------------------------ reactions

    def _not_observable(self, type_name: str) -> bool:
        try:
            return not_observable(self._entry(type_name))
        except (KeyError, LookupError):
            return False

    def _idempotency(self, type_name: str) -> str:
        return str((self._entry(type_name).get("ownership") or {}).get("idempotency") or "none")

    def _unfindable(self, type_name: str) -> bool:
        """◆ (simulation finding F5) A create-then-tag type (no ``tag_on_create``)
        with nothing else to find the object a create made before its tags
        were written: no client token, no natural key, no derived identity
        (05 § apply). Its lost create is never sent again."""
        entry = self._entry(type_name)
        ownership = entry.get("ownership") or {}
        identity = entry.get("identity") or {}
        return (bool(ownership.get("tag_property")) and not ownership.get("tag_on_create")
                and self._idempotency(type_name) == "none" and identity.get("assigned") != "derived"
                and not identity.get("natural_key"))

    def _consistency_retry(self, action: Mapping[str, Any], error_class: str) -> bool:
        """EN-32: a property of the action declares a consistency pair with the
        type it references, that resource was written within the pair's
        window, and the error class is one the pair retries."""
        refs = (self.nodes.get(action["address"]) or {}).get("refs") or {}
        meta_by_path = self._entry(action["type"]).get("properties") or {}
        for pointer, meta in meta_by_path.items():
            pair = (meta or {}).get("consistency")
            if not pair or error_class not in pair.get("retry", []):
                continue
            name = pointer.strip("/").split("/")[0]
            for target in refs.get(name, []):
                age = self._written_age(target, pair.get("after"))
                if age is not None and age <= _iso_duration(pair.get("for", "PT1M")):
                    return True
        return False

    def _written_age(self, address: str, type_name: str | None) -> float | None:
        """Seconds since the resource at ``address``, of type ``type_name``, was
        created by this run (monotonic) or last written by an apply, this run's
        or an earlier one's (its live row's ``applied_at``; second precision,
        the writer's clock). EN-56: real AWS (12-19) refused a Lambda replaced
        37 s after the previous run created its role. None: neither known, or
        another type."""
        row = self._row(address)
        data = row.data if row is not None else {}
        known = (self.nodes.get(address) or {}).get("type") or data.get("type")
        if known != type_name:
            return None
        ages = []
        created = self._created_at.get(address)
        if created is not None:
            ages.append(time.monotonic() - created)
        if data.get("status") in _LIVE and data.get("applied_at"):
            try:
                written = _dt.datetime.fromisoformat(str(data["applied_at"]).replace("Z", "+00:00"))
            except ValueError:
                written = None  # an unreadable timestamp gives no retry, as no timestamp
            if written is not None:
                ages.append(max(0.0, time.time() - written.timestamp()))
        return min(ages) if ages else None

    def _lag(self, type_name: str) -> float:
        return observe_lag(self._entry(type_name))

    def _lag_pause(self, attempt: int) -> float:
        return min(self.consistency_cap, self.retry_base * (2 ** attempt))

    def _existing_create(self, action: Mapping[str, Any], desired: Mapping[str, Any] | None,
                         token: str, *, lost: bool = False) -> Done | None:
        """After AlreadyExists or a lost create response: identify the object; if it
        carries this stack's ownership markers it is ours (the first attempt
        created it) and the create is done; otherwise None.

        A tagless type found by its natural key has no markers to prove it
        (05 § Executor details): it is ours only when ``lost`` — an attempt of
        this same journal entry may have created it, its answer lost — and it
        is exactly what that attempt sent (a lost AddPermission answer, then
        AlreadyExists on the retry).

        A type whose lists lag (registry ``observe.lag``) may not show the
        object the first attempt created yet: nothing found is asked again
        until that long has passed, before the create is sent again (a
        duplicate otherwise: M4 night of 12-16, EN-44). An object found but not
        ours ends the search at once.

        The objects the address already tracks are excluded (a create-before-
        destroy's old object carries the same markers). Several candidates
        raise an ``Ambiguous`` error with an unknown outcome: the create is not
        sent again and its entry stays open for recover."""
        if self._not_observable(action["type"]):
            return None  # 19: nothing can find nor read it
        backend_id = action["backend"]
        client, config = self._backend(backend_id)
        markers = self._markers(backend_id, action["address"])
        # the objects this address already tracks (a replace's old object, deposed
        # ones) carry the same markers: never the result of this create (03 § Replace)
        exclude = self._tracked_pids(action)
        give_up = time.monotonic() + self._lag(action["type"])
        attempt = 0
        while True:
            self._check_lease()
            try:
                found = client.identify(backend_id, config, type_name=action["type"], mode="recover",
                                        desired=desired, client_token=token, ownership_tags=markers,
                                        exclude_pids=exclude)
            except ProviderError:
                return None
            if "ambiguous" in found:
                # several candidates: never guessed, and never sent again (one of
                # them may be what an attempt of this entry made)
                raise ProviderError(
                    "Fatal", f"{action['address']}: {len(found['ambiguous'])} objects match this create "
                    f"({', '.join(c['pid'] for c in found['ambiguous'])}); resolve with `bdz state`",
                    code=_AMBIGUOUS, outcome_unknown=True)
            obs = self._observe_one(action, found["found"]["identifier"]) if "found" in found else None
            if obs is not None and obs.get("pid") in exclude:
                obs = None  # a provider that ignores exclude_pids (plain): still not this create's
            if obs is not None:
                if not (self._owned(action["type"], obs, markers)
                        or (lost and self._lost_tagless(action, obs, desired))):
                    return None
                with self._lock:
                    self._stats["identified_existing"] += 1
                return Done(obs["pid"], obs["identifier"], obs.get("properties") or {},
                            obs.get("sensitive_paths") or [], b"", obs.get("etag", ""))
            if time.monotonic() >= give_up:
                return None
            attempt += 1
            with self._lock:
                self._stats["lag_waits"] += 1
            with self.progress.waiting((action["id"], "settle"), "settling", label=action["address"]):
                time.sleep(max(0.0, min(self._lag_pause(attempt), give_up - time.monotonic())))

    def _lost_create(self, action: Mapping[str, Any], desired: Mapping[str, Any] | None, token: str,
                     identifier: Any, lost: ProviderError) -> Done | None:
        """05 § poll ◆: the create's operation is lost (its token answers a
        retryable error). What it made, if anything, is looked for before the
        create is sent again with a new client token — never a duplicate:

        - an identifier is known (its Pending gave one): the create is not sent
          again; the object is read by it — found, it is the result; absent,
          the outcome is unknown (the entry stays open for recover);
        - none is known: only a type whose objects prove they are this
          address's (ownership markers on create) or that the cloud refuses
          twice (a natural key) is sent again, after a lookup like a lost
          create answer's (markers, client token, natural key; ``observe.lag``
          waited for) found nothing. Otherwise the outcome is unknown.

        Returns the object found, or None: send the create again."""
        address = action["address"]
        if identifier is not None:
            obs = self._observe_one(action, identifier)
            if obs is None:
                raise ProviderError(lost.error_class, f"{lost.message}; {address}: its operation is lost and the "
                                    "object it named is not found", code=lost.code, outcome_unknown=True)
            with self._lock:
                self._stats["identified_existing"] += 1
            return Done(obs["pid"], obs["identifier"], obs.get("properties") or {},
                        obs.get("sensitive_paths") or [], b"", obs.get("etag", ""))
        ownership = self._entry(action["type"]).get("ownership") or {}
        provable = bool(ownership.get("tag_property") and ownership.get("tag_on_create"))
        if not provable and self._idempotency(action["type"]) != "natural_key":
            raise ProviderError(lost.error_class, f"{lost.message}; {address}: its operation is lost, and nothing "
                                "would tell a second object from the one it may have made: not sent again",
                                code=lost.code, outcome_unknown=True)
        # a create-then-tag type's unmarked object: sent again, as before a retry (_call)
        tag_after = bool(ownership.get("tag_property")) and not provable
        return self._existing_create(action, desired, token, lost=not tag_after)

    def _tracked_pids(self, action: Mapping[str, Any]) -> list[str]:
        """The objects the row at ``action``'s address tracks that still exist
        next to the one being created (a create-before-destroy's old object,
        deposed ones): a create of that address never made them. Not the pid
        of an object already deleted (DBR, a recreate after a delete outside):
        a derived identity gives the new object that same pid."""
        replace = action.get("replace") or {}
        pids = {replace.get("old_pid")} if replace.get("mode") == "cbd" else set()
        row = self._row(action["address"])
        if row is not None:
            if row.data.get("status") in _LIVE:  # a CBD's transitional row: the old object
                pids.add(row.data.get("pid"))
            pids |= {d.get("pid") for d in row.data.get("deposed") or []}
        return sorted(p for p in pids if p)

    def _lost_tagless(self, action: Mapping[str, Any], obs: Mapping[str, Any],
                      desired: Mapping[str, Any] | None) -> bool:
        """A ``natural_key`` object with no markers to prove it equal to what
        this create sent: a tagless type, or ◆ (simulation finding F4, as
        recover's rule, 03 § Recover) a create-then-tag one whose tag call
        never ran — no marker key at all (another owner's would be there) —
        compared on what its create call carries (a composite: the create
        step's properties)."""
        entry = self._entry(action["type"])
        ownership = entry.get("ownership") or {}
        if ownership.get("idempotency") != "natural_key" or desired is None:
            return False
        tag_prop = (ownership.get("tag_property") or [None])[0]
        if tag_prop:
            if ownership.get("tag_on_create"):
                return False  # the create would have carried the markers
            tags = obs.get("tags") or _tag_map((obs.get("properties") or {}).get(tag_prop)) or {}
            if any(key in tags for key in self._markers(action["backend"], action["address"])):
                return False
        sent = create_inputs(entry, {k: v for k, v in desired.items() if k != tag_prop})
        config = (self.backends.get(action["backend"]) or {}).get("config", {})
        ctx = {k: config.get(k, "") for k in ("partition", "account", "region")}
        return not perpetual_diff_suspects(address=action["address"], type_name=action["type"], entry=entry,
                                           sent=sent, returned=obs.get("properties") or {}, ctx=ctx, quiet=True)

    def _owned(self, type_name: str, obs: Mapping[str, Any], markers: Mapping[str, str]) -> bool:
        entry = self._entry(type_name)
        if not (entry.get("ownership") or {}).get("tag_property"):
            return False  # no markers to prove it: never assume ownership
        tags = dict(obs.get("tags") or {})
        if not tags:
            tag_prop = (entry["ownership"]["tag_property"] or [None])[0]
            raw = (obs.get("properties") or {}).get(tag_prop)
            tags = {t["Key"]: t["Value"] for t in raw} if isinstance(raw, list) else dict(raw or {})
        return all(tags.get(k) == v for k, v in markers.items())

    def _observe_one(self, action: Mapping[str, Any], identifier: Any) -> dict[str, Any] | None:
        backend_id = action["backend"]
        client, config = self._backend(backend_id)
        self._check_lease()
        # 05 § observe ◆: a retried read pauses no later than the lease allows (04 § Time)
        deadline = (time.monotonic() + self._lease_deadline - self.lease_margin - boottime()
                    if self._leases else None)
        request: dict[str, Any] = {"type": action["type"], "by_ids": [identifier]}
        row = self._row(action["address"])
        if getattr(client, "plain", False) and row is not None and row.data.get("identifier") == identifier:
            # the row's own object (a settle read, a re-read): from its last provider state
            request["prior_of"] = lambda _identifier, data=dict(row.data): self.read_prior(action["address"], data)
        [slot] = client.observe(backend_id, config, [request], deadline=deadline)
        return slot["observations"][0] if slot["observations"] else None

    def _reobserve(self, action: Mapping[str, Any], identifier: Any) -> dict[str, Any] | None:
        return self._observe_one(action, identifier)

    def _observed(self, done: Done, previous: Mapping[str, Any] | None, *, address: str | None = None,
                  applied: Mapping[str, Any] | None = None, stack: str | None = None,
                  type_name: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        """(plaintext properties for late binding, properties to persist).

        15 § Storage classes: a sensitive value the engine sent (in
        ``applied``: given, echoed) is stored as the HMAC of the input; one it
        did not send is generated — an encrypted field of ``address``'s row
        (associated data: store, stack, address, ``["observed", name]``), or
        its HMAC when no store keys exist (legacy mode: the value is then kept
        only by a sink)."""
        props = dict(done.properties) if done.properties is not None else dict(previous or {})
        # ◆ DX audit E1: every path at its full depth — the provider's marks,
        # the registry's, and every HMAC the engine sent (map keys, list
        # indexes), not only top-level properties
        patterns = [tuple(p) for p in done.sensitive_paths if p]
        if type_name:
            patterns += self._sensitive_nested(type_name)
        if address is not None:
            # 15 § Sensitivity, PP4 open question 4 (decided 12-23): the program's
            # marks too, for every provider — an output named by the node's
            # sensitive_paths is sealed (generated: an `enc` field) even when the
            # provider does not mark it; one it marks as well is sealed once
            patterns += [tuple(p) for p in (self.nodes.get(address) or {}).get("sensitive_paths") or [] if p]
        paths = {p for pattern in patterns for p in expand(pattern, props)}
        paths |= {p for p in marker_paths(applied or {}, ("hmac",)) if get_at(props, p) is not None}
        stored: dict[str, Any] = copy.deepcopy(props) if paths else dict(props)
        for path in sorted(paths, key=len):
            value = get_at(stored, path)  # MISSING below a path already hidden
            if value is MISSING or value is None or is_marker(value):
                continue
            self._remember_plain(value)
            sent = get_at(applied or {}, path)
            if (sent is not MISSING and sent is not None) or self.keys is None or address is None:
                # echoed (15): the HMAC of what came back, with the ref it was sent with
                ref = sent.get("ref") if is_marker(sent, ("hmac",)) else None
                set_at(stored, path, hmac_value(*self.hmac_key, value, ref))
            else:  # generated: an encrypted field of the row, bound to its path
                row_stack = stack or self.stack
                set_at(stored, path, self.keys.encrypt(row_stack, [self.store_id, row_stack, address,
                                                                   ["observed", *path]], value))
        # a sent secret the provider moved inside a list (a set) is masked too
        return props, mask_echoes(stored, applied, self.hmac_key)

    def _set_result(self, address: str, props: Mapping[str, Any], sensitive: set[str]) -> None:
        # the program's marks (15 § Sensitivity): a value late-bound from them
        # is stored by its dependents as an HMAC, as one the provider marks
        sensitive = set(sensitive) | {p[0] for p in (self.nodes.get(address) or {}).get("sensitive_paths") or []
                                      if p}
        with self._lock:
            self._results[address] = {"props": dict(props), "sensitive": set(sensitive)}

    def _row_data(self, action: Mapping[str, Any], *, done: Done, applied: Mapping[str, Any],
                  stored_observed: Mapping[str, Any], base: Mapping[str, Any] | None,
                  generation: int, substeps: Mapping[str, Any] | None = None,
                  before: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """The row after a write. ``before``: the observation before the write
        (default: ``base``'s), for the post-apply check."""
        address = action["address"]
        before = {"observed": dict(before if before is not None else (base or {}).get("observed") or {}),
                  "applied": dict((base or {}).get("applied_inputs") or {})}
        node = self.nodes.get(address, {})
        entry = self._entry(action["type"])
        tag_prop = ((entry.get("ownership") or {}).get("tag_property") or [None])[0]
        # 03 § owned_tags: the keys this write applied (a key removed from the
        # program was removed from the object by it); unchanged without tags sent
        owned = set((base or {}).get("owned_tags") or [])
        if tag_prop and isinstance(applied.get(tag_prop), (list, dict)):
            tags = applied[tag_prop]
            owned = {t["Key"] for t in tags} if isinstance(tags, list) else set(tags)
        data = dict(base or {})
        data.update({
            "type": action["type"],
            "backend": action["backend"],
            "pid": done.pid or data.get("pid"),
            "identifier": done.identifier if done.identifier is not None else data.get("identifier"),
            "status": "live",
            "applied_inputs": dict(applied),
            "applied_hash": digest(dict(applied)),
            "applied_at": _iso(),
            "applied_run": self.run_id,
            "observed": dict(stored_observed),
            "observed_at": _iso(),
            "observed_via": "apply",
            # the node's copy, even when empty (08 § Artifact nodes omits an empty lifecycle)
            "lifecycle": copy.deepcopy(node.get("lifecycle") or {}) if node else data.get("lifecycle", {}),
            "deps": list(node["deps"]) if node else data.get("deps", []),
            "origin": dict(action.get("origin") or data.get("origin") or {"file": "<state>", "line": 1}),
            "owned_tags": sorted(owned),
            "generation": generation,
            "row_schema": 1,
        })
        if done.etag:
            data["observed_etag"] = done.etag
        if done.private:
            data["private"] = base64.b64encode(done.private).decode()
        replace_on = node.get("replace_on")
        if replace_on:
            # one digest per entry (03 `replace_on_hashes`): the next plan names the
            # trigger that changed (19 PP4-3); the whole-list hash of older rows goes
            data["replace_on_hashes"] = [digest(self._fill(v, address, for_send=False, path=("lifecycle",
                                                                                          "replace_on", i)))
                                         for i, v in enumerate(replace_on)]
        else:
            data.pop("replace_on_hashes", None)
        data.pop("replace_on_hash", None)
        if substeps is not None:
            data["substeps"] = dict(substeps)
        for transient in ("replacing", "move", "tombstone", "applied_unknown", "taint_reason"):
            data.pop(transient, None)
        self._provider_columns(action["backend"], entry, data)
        self._post_apply(action, entry, done, applied, data, before)
        return data

    def _provider_columns(self, backend_id: str, entry: Mapping[str, Any], data: dict[str, Any]) -> None:
        """19 § State: a project provider's row records the fingerprint of the
        code that applied it and the type's declared ``schema_version``."""
        client = self.clients.get((self.backends.get(backend_id) or {}).get("kind", ""))
        if getattr(client, "project", False):
            data["provider_fingerprint"] = client.binary_hash
            data["provider_schema"] = int(entry.get("schema_version") or 1)

    def _post_apply(self, action: Mapping[str, Any], entry: Mapping[str, Any], done: Done,
                    applied: Mapping[str, Any], data: dict[str, Any], before: Mapping[str, Any]) -> None:
        """After a successful write (step 16): record the registry revision the
        row was applied under (``registry``, the plan banner of 11 § Pinning),
        and compare sent vs returned (perpetual-diff suspects, 11 § Finding
        missing normalizers) when the provider returned the object.

        On a type whose reads lag (registry ``observe.lag``), a difference
        that looks like a stale replica — the property this write changed
        read back with its value before the write — is read again, but only
        once the row is written (``_settle_pending``): never between the call
        and the row. Any other difference (a normalizer gap) is reported at
        once, without waiting."""
        bundle = self.registries.get(action["type"].split(":", 1)[0])
        if bundle is not None:
            data["registry"] = bundle.root
        if done.properties is None:
            return
        if any(s.get("status") != "done" for s in (data.get("substeps") or {}).values()):
            return  # a composite between steps: the later steps set the rest, checked after the last one
        config = (self.backends.get(action["backend"]) or {}).get("config", {})
        ctx = {k: config.get(k, "") for k in ("partition", "account", "region")}
        found = perpetual_diff_suspects(address=action["address"], type_name=action["type"], entry=entry,
                                        sent=applied, returned=done.properties, ctx=ctx, quiet=True)
        if found and done.planned is not None:
            # a plain provider planned what it returned (a StateFunc, a default):
            # its own spelling, which its next plan takes as no change (tf-aws step 5)
            found = [s for s in found if len(s["path"]) != 1 or s["path"][0] not in done.planned
                     or digest(done.planned[s["path"][0]]) != digest(s["returned"])]
        settle = getattr(self._local, "settle", None)  # set by _run_action
        if found and settle is not None and self._lag(action["type"]) and \
                any(_maybe_stale(s, applied, before) for s in found):
            settle.append((action, entry, done, applied, ctx, found))
            return
        self._report_suspects(found)

    def _report_suspects(self, found: list[dict[str, Any]]) -> None:
        if found:
            log_suspects(found)
            with self._lock:
                self._suspects.extend(found)

    def _settle_pending(self, *, read: bool) -> None:
        """The read-backs ``_post_apply`` deferred, after the action's rows were
        written: read again (``read``) or report what the write returned."""
        pending, self._local.settle = list(getattr(self._local, "settle", [])), []
        for action, entry, done, applied, ctx, found in pending:
            if read:
                try:
                    again = self._settle_read_back(action, entry, done, applied, ctx)
                except (ProviderError, LeaseExpired):
                    again = None  # the read failed, or no call is allowed now: what the write returned stands
                if again is not None:
                    found = again
            self._report_suspects(found)

    def _settle_read_back(self, action: Mapping[str, Any], entry: Mapping[str, Any], done: Done,
                          applied: Mapping[str, Any], ctx: Mapping[str, Any]) -> list[dict[str, Any]] | None:
        """The read-back of a write differs from what was sent the way a stale
        replica would, on a type whose reads lag (registry ``observe.lag``;
        EN-45, M4 night of 12-16). Called once the row is written: read again
        until the object agrees or the lag has passed. A read that agrees
        becomes the row's observation (an observation-only write) and the
        value dependents see; a read that still differs leaves the row as the
        write left it. Returns the suspects still there (None: never read)."""
        address = action["address"]
        give_up = time.monotonic() + self._lag(action["type"])
        attempt, found = 0, None
        while time.monotonic() < give_up:
            attempt += 1
            with self._lock:
                self._stats["lag_waits"] += 1
            with self.progress.waiting((action["id"], "settle"), "settling", label=address):
                time.sleep(max(0.0, min(self._lag_pause(attempt), give_up - time.monotonic())))
            obs = self._observe_one(action, done.identifier)
            if obs is None:
                continue
            found = perpetual_diff_suspects(address=address, type_name=action["type"], entry=entry, sent=applied,
                                            returned=obs.get("properties") or {}, ctx=ctx, quiet=True)
            if found:
                continue
            fresh = Done(obs["pid"], obs["identifier"], obs.get("properties") or {},
                         obs.get("sensitive_paths") or [], b"", obs.get("etag", ""))
            props, stored = self._observed(fresh, None, address=address, applied=applied, type_name=action["type"])
            row = self._row(address)
            if row is not None and row.data.get("pid") == obs["pid"]:
                data = dict(row.data)
                # secrets keep their stored form (sinks, HMACs of what was sent): only plain values move
                data["observed"] = {**{k: v for k, v in stored.items() if not _secret_form(v)},
                                    **{k: v for k, v in (data.get("observed") or {}).items() if _secret_form(v)}}
                data["observed_at"] = _iso()
                if obs.get("etag"):
                    data["observed_etag"] = obs["etag"]
                self._put(address, data, observation_only=True)
            with self._lock:
                result = self._results.get(address)
                if result is not None:
                    result["props"].update({k: v for k, v in props.items() if k not in result["sensitive"]})
            return []
        return found

    def _composite_steps(self, entry: Mapping[str, Any], send: Mapping[str, Any]) -> list[str]:
        """Steps after `create`, in registry order, whose covered properties are set."""
        steps = []
        covers = _step_covers(entry)
        for step in (entry.get("composite") or {}).get("steps", []):
            if step.get("op") == "create" or step["name"] == "tags":
                continue  # tags: the provider tags within the create (05 § apply)
            if any(send.get(c) is not None for c in covers[step["name"]]):
                steps.append(step["name"])
        return steps

    def _pid_expected(self, action: Mapping[str, Any], send: Mapping[str, Any]) -> str:
        """Derived identity, known before the call (05 § identify, plan mode):
        journaled so recover can read the object directly. Not asked for an
        ``assigned: provider`` identity (02 § Identity: known only after
        create), where plan mode can only answer ``unknown_until_create``."""
        if ((self._entry(action["type"]).get("identity") or {}).get("assigned")) == "provider":
            return ""
        client, config = self._backend(action["backend"])
        try:
            found = client.identify(action["backend"], config, type_name=action["type"], mode="plan", desired=send)
        except ProviderError:
            return ""
        return str((found.get("found") or {}).get("pid") or "")

    def _write_sinks(self, action: Mapping[str, Any], outcome: ActionOutcome, done: Done,
                     props: Mapping[str, Any], generation: int) -> dict[str, str]:
        """15 § Sinks: each generated attribute with a sink is written to its
        secret store (pid + generation as tags) before the row write, as its
        own journal entry (`op: sink`). Returns attribute -> sink URI."""
        address = action["address"]
        written: dict[str, str] = {}
        for attr, uri in sorted(((self.nodes.get(address) or {}).get("sinks") or {}).items()):
            name = attr.split(".")[0]
            if props.get(name) is None:
                continue
            backend_id, target = _sink_target(uri, action["backend"])
            client, config = self._backend(backend_id)
            seq = self._journal(address, "sink", "", {"uri": uri, "pid": done.pid, "generation": generation})
            self.faults.hit("C1")
            self._check_lease()
            outcome.calls += 1
            client.put_secret(backend_id, config, uri=target, value=str(props[name]), pid=done.pid,
                              generation=generation, ownership_tags=self._markers(action["backend"], address))
            self._journal_update(address, seq, {"status": "done"})
            written[name] = uri
        return written

    def _create(self, action: Mapping[str, Any], outcome: ActionOutcome, *, base: Mapping[str, Any] | None,
                generation: int, transitional: Callable[[int, dict[str, Any]], None],
                undo: Callable[[], None], finalize: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
                points: tuple[str, str, str] = ("C1", "C4", "C5")) -> Done:
        """Create an object, then its composite steps (03 § Write protocol):

        journal intent → ``transitional`` row → call → sinks → row (``partial``
        while composite steps remain) → journal done → each step.

        ``undo`` runs when the create call itself fails (nothing was created).
        ``points``: the crash points of the intent/call/row positions (C1/C4/C5,
        or R1/R2/R3 for a create-before-destroy replace)."""
        address = action["address"]
        entry = self._entry(action["type"])
        send, applied = self._prepare(action)
        token = self._client_token(address, "create")
        intent: dict[str, Any] = {"inputs_hash": digest(applied), "inputs": applied, "client_token": token,
                                  "generation": generation}
        pid_expected = self._pid_expected(action, send)
        if pid_expected:
            intent["pid_expected"] = pid_expected
        if action.get("replace"):
            intent["replace"] = dict(action["replace"])
        stepwise = self._stepwise(action, entry)
        steps = self._composite_steps(entry, send) if stepwise else []
        seq = self._journal(address, "create", "create" if stepwise else "", intent)
        transitional(seq, {"pid_expected": pid_expected} if pid_expected else {})
        self.faults.hit(points[0])
        try:
            done = self._call(action, outcome, seq, op="create", desired=send)
        except ProviderError as exc:
            # The last call's answer was lost (its RPC deadline, the provider
            # gone, an LRO past the action's deadline), or the provider gave up
            # waiting for the new object to settle (OperationInProgress, 05 §
            # apply): the object may exist, or still be in the making. Look for
            # it once; a definite error left nothing (05 § apply).
            maybe = exc.outcome_unknown or exc.error_class in _MAYBE_DONE
            found = None
            if maybe and exc.code != _AMBIGUOUS and exc.identifier is None:
                try:
                    found = self._existing_create(action, send, token, lost=True)
                except ProviderError as ambiguous:
                    exc = ambiguous
            if found is None:
                # 05 § apply: a create may fail *after* the object was created (a
                # create-then-tag type's tag call; any type whose error names the
                # object it made). Then the row keeps the object.
                kept = exc.code != _AMBIGUOUS and self._created_before_failure(
                    action, outcome, seq, exc, send=send, applied=applied, base=base, generation=generation,
                    finalize=finalize)
                if not kept and (exc.outcome_unknown or (
                        exc.error_class in _RETRIED and self._idempotency(action["type"]) == "none")):
                    # An attempt's answer was lost, the provider gave up waiting
                    # (OperationInProgress), or an accepted operation was not
                    # followed to its end (a poll failed, the deadline) — whatever
                    # the idempotency: a client token is no recover clue — or every
                    # attempt failed retryably on a type with nothing to prove no
                    # attempt created the object; identify found nothing: the
                    # object may exist. The entry stays open with the transitional
                    # row: recover looks again and reports orphan suspects (03 §
                    # Recover).
                    # ◆ (simulation finding F5) a type nothing can find the object of
                    # (`_unfindable`): recover and the plan report a possible orphan.
                    unfindable = self._unfindable(action["type"])
                    self._leave_open(address, seq, {"possible_orphan": True} if unfindable else None)
                    raise ProviderError(exc.error_class, f"{exc.message}; the object may exist: its journal "
                                        "entry stays open for `bdz recover`" + (
                                            ", which lists the possible orphans for a person to check"
                                            if unfindable else ""), code=exc.code,
                                        outcome_unknown=exc.outcome_unknown) from None
                if not kept:
                    undo()
                raise
            done = found
        try:
            props, stored = self._observed(done, None, address=address, applied=applied, type_name=action["type"])
            for name, uri in self._write_sinks(action, outcome, done, props, generation).items():
                stored[name] = hmac_value(*self.hmac_key, props[name], ref=uri)
            sensitive = {p[0] for p in done.sensitive_paths if p}
            self._set_result(address, props, sensitive)
            with self._lock:
                self._created_at[address] = time.monotonic()
            self.faults.hit(points[1])
            substeps = None
            if stepwise:
                substeps = {"create": {"status": "done", "at": _iso()},
                            **{name: {"status": "pending", "at": _iso()} for name in steps}}
            data = self._row_data(action, done=done, applied=applied, stored_observed=stored, base=base,
                                  generation=generation, substeps=substeps)
            if steps:
                data["status"] = "partial"
            if any(props.get(name) is None for name in generated_secrets(entry)):
                # ◆ (simulation finding F9) the answer lacks a generated secret (a
                # retry the provider deduplicated by client token, an object found
                # after a lost answer): it cannot be read back, no sink got it — lost,
                # as recover judges it (03 § Recover): `tainted`, the next plan replaces.
                data["status"] = "tainted"
            if finalize is not None:
                data = finalize(data)
        except (LeaseExpired, StoreError, CredentialError):
            raise  # the run aborts: its open entries stay for recover
        except Exception as exc:
            # 03 § Write protocol: the object exists (Done), so the entry is never
            # closed `failed` over the transitional row — the next apply's recover
            # finds the object (journaled identifier), writes its row and checks
            # its sinks (a generated secret no sink holds: `tainted`).
            self._leave_open(address, seq, {"identifier": done.identifier})
            raise _after_create(exc, address) from exc
        self._put(address, data)
        self.faults.hit(points[2])
        self._journal_update(address, seq, {"status": "done", "outcome": {"identifier": done.identifier}})
        if steps:
            done = self._run_steps(action, outcome, steps, send=send, applied=applied, done=done)
        return done

    def _created_before_failure(self, action: Mapping[str, Any], outcome: ActionOutcome, seq: int,
                                exc: ProviderError, *, send: Mapping[str, Any], applied: Mapping[str, Any],
                                base: Mapping[str, Any] | None, generation: int,
                                finalize: Callable[[dict[str, Any]], dict[str, Any]] | None) -> bool:
        """The create call failed: find the object the call may have created. ◆
        (simulation finding F5) The provider names it in the error
        (``identifier``): it is this create's, whatever the type's tagging —
        a create-then-tag type's tag call failed after the create, or a create
        made its object and then failed (a plain provider's read-back after
        the create, answering an error with the new state: simulation, plain
        mode, seed 40, a ``tag_on_create`` type). Otherwise, only for a type
        exposed to the create-then-tag gap (no ``tag_on_create``), look it up
        (client token, natural key, derived identity: markers cannot help, the
        tag call is what failed); found and carrying no other owner's markers
        → it is ours. The row records it with the tags maybe not applied
        (composite: ``partial``, step ``tags`` failed, the next apply resumes
        it; otherwise ``live`` and the next plan reverts missing markers as
        drift). ``AlreadyExists`` means the object predates the call: never
        claimed. Returns whether the object is kept (an object named but not
        seen: the entry stays open with its identifier)."""
        entry = self._entry(action["type"])
        ownership = entry.get("ownership") or {}
        if exc.error_class == "AlreadyExists":
            return False
        if exc.identifier is None and (ownership.get("tag_on_create") or not ownership.get("tag_property")):
            return False  # unnamed, and no tag call after the create could have failed (05 § apply)
        backend_id = action["backend"]
        if exc.identifier is not None:
            try:
                obs = self._observe_one(action, exc.identifier)
            except ProviderError:
                obs = None
            if obs is None:
                # named, not seen (a lagging read, deleted since): recover reads
                # it again by the journaled identifier
                self._leave_open(action["address"], seq, {"identifier": exc.identifier})
                return True
        else:
            client, config = self._backend(backend_id)
            token = self._client_token(action["address"], "create")
            try:
                self._check_lease()
                exclude = self._tracked_pids(action)
                found = client.identify(backend_id, config, type_name=action["type"], mode="recover",
                                        desired=send, client_token=token,
                                        pid_expected=self._pid_expected(action, send), exclude_pids=exclude)
            except ProviderError:
                return False
            if "found" not in found:
                return False
            obs = self._observe_one(action, found["found"]["identifier"])
            if obs is None or obs.get("pid") in exclude:
                return False
            tags = _tag_map((obs.get("properties") or {}).get(ownership["tag_property"][0])) or {}
            markers = self._markers(backend_id, action["address"])
            if any(k in tags and tags[k] != v for k, v in markers.items()):
                return False  # someone else's object
        done = Done(obs["pid"], obs["identifier"], obs.get("properties") or {}, obs.get("sensitive_paths") or [],
                    b"", obs.get("etag", ""))
        _, stored = self._observed(done, None, address=action["address"], applied=applied,
                                   type_name=action["type"])
        substeps = None
        if self._stepwise(action, entry):
            steps = self._composite_steps(entry, send)
            # a create-then-tag type: its tag call is what failed (a tag-on-create
            # type's create carried the tags: only the other steps are left)
            tag_after = bool(ownership.get("tag_property")) and not ownership.get("tag_on_create")
            substeps = {"create": {"status": "done", "at": _iso()},
                        **({"tags": {"status": "failed", "at": _iso()}} if tag_after else {}),
                        **{name: {"status": "pending", "at": _iso()} for name in steps}}
        # the call failed after the create (the tags may be missing on purpose:
        # the call that writes them failed): no sent-vs-returned comparison,
        # which would report them as a normalizer gap
        data = self._row_data(action, done=dataclasses.replace(done, properties=None), applied=applied,
                              stored_observed=stored, base=base, generation=generation, substeps=substeps)
        if substeps is not None:
            data["status"] = "partial"
        if finalize is not None:
            data = finalize(data)
        self._put(action["address"], data)
        self._journal_update(action["address"], seq, {"status": "done", "outcome": {
            "identifier": done.identifier, "error": exc.to_dict()}})
        return True

    def _run_steps(self, action: Mapping[str, Any], outcome: ActionOutcome, steps: list[str], *,
                   send: Mapping[str, Any], applied: Mapping[str, Any], done: Done | None) -> Done | None:
        """Composite steps one by one, each with the full protocol; the row records
        each finished step (``substeps``) and stays ``partial`` until the last.
        A failed step leaves the row ``partial`` with that step ``failed`` (EN-23).

        On a type whose reads lag (registry ``observe.lag``), a step's read-back
        answers for the properties its step covers (the provider waited for
        them) and those no step covers; a property another step covers keeps
        what the action knew of it: that step's read-back when it ran before in
        this action, else the observation the action started from (EN-58). The
        read-back of a later step may come from a replica that has not got it
        (S3 lifecycle rules read none in the cors step's read-back, buldoz-aws
        nightly of 12-24): stored, it made the next run's stale reads of it look
        settled (EN-57) and plan a revert."""
        address = action["address"]
        row = self._row(address)
        observed_now, etag = self._now(row)
        props = dict(observed_now)
        stored = dict(observed_now)
        covers = _step_covers(self._entry(action["type"])) if self._lag(action["type"]) else {}
        # 03 § owned_tags: the tag keys written before (a put-style tags step
        # removes those the program dropped and keeps the others, 05 § apply ◆ F8)
        prior = {"applied": row.data.get("applied_inputs") or {}, "observed": observed_now, "etag": etag,
                 "owned_tags": self._owned_before(row)}
        for i, step in enumerate(steps):
            row = self._row(address)
            seq = self._journal(address, "step", step, {"inputs_hash": digest(applied), "inputs": applied,
                                                        "prior_row_version": row.row_version})
            self.faults.hit("C1")
            try:
                done = self._call(action, outcome, seq, op="update", desired=send,
                                  identifier=row.data.get("identifier"), step=step, prior=prior)
            except ProviderError:
                failed = dict(row.data)
                failed["substeps"] = {**(failed.get("substeps") or {}), step: {"status": "failed", "at": _iso()}}
                failed["status"] = "partial"
                self._put(address, failed)
                raise
            known = (props, stored)
            props, stored = self._observed(done, props, address=address, applied=applied,
                                           type_name=action["type"])
            if covers:
                others = set().union(*(c for name, c in covers.items() if name != step)) - covers.get(step, set())
                for prop in others:
                    for was, now in zip(known, (props, stored), strict=True):
                        if prop in was:
                            now[prop] = was[prop]
                        else:
                            now.pop(prop, None)
                if done.properties is not None:  # the post-apply check and dependents see the same values
                    done = dataclasses.replace(done, properties=dict(props))
            prior = {**prior, "observed": stored, "etag": done.etag or prior["etag"]}
            self.faults.hit("C4")
            data = dict(self._row(address).data)
            data["substeps"] = {**(data.get("substeps") or {}),
                                **{s: {"status": "pending", "at": _iso()} for s in steps[i + 1:]},
                                step: {"status": "done", "at": _iso()}}
            finished = all(v.get("status") == "done" for v in data["substeps"].values())
            data.update({"observed": dict(stored), "observed_at": _iso(), "observed_via": "apply",
                         "status": "live" if finished else "partial"})
            if done.etag:
                data["observed_etag"] = done.etag
            if finished:  # the last step: the inputs are now applied (lifecycle, deps… with them)
                data = self._row_data(action, done=done, applied=applied, stored_observed=stored, base=data,
                                      generation=int(data.get("generation", 0)), substeps=data["substeps"],
                                      before=observed_now)
            self._put(address, data)
            self.faults.hit("C5")
            self._journal_update(address, seq, {"status": "done"})
            self.faults.hit(f"step:{step}")
        self._set_result(address, props, {p[0] for p in done.sensitive_paths if p} if done else set())
        return done

    # ------------------------------------------------------------------ action kinds

    def _do_create(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        address = action["address"]
        existing = self._row(address)
        recreate = action.get("reason") == "deleted outside"
        if existing is not None and existing.data.get("status") in _LIVE and not recreate:
            raise ExecutionError(f"create of {address}, which already has a live row")
        # 09: an object deleted outside is recreated over its row (same
        # generation: same autoname; the plan's observation said absent, and
        # apply from a file re-observes before calling, 08 step 5).
        generation = int(existing.data.get("generation", 0)) if existing is not None and recreate else 0

        # What the row knows of the address, not of the object: kept by the
        # transitional row and the new one (deposed objects still to delete,
        # aliases); a recreate keeps the deleted object's pid until the new
        # one is confirmed (recover then puts the row back as it was).
        kept = {k: existing.data[k] for k in ("aliases", "deposed") if existing is not None and existing.data.get(k)}
        if recreate:
            kept.update({k: existing.data[k] for k in ("pid", "identifier") if existing.data.get(k)})

        def transitional(seq: int, extra: dict[str, Any]) -> None:
            self._put(address, {"type": action["type"], "backend": action["backend"], "status": "creating",
                                "origin": dict(action.get("origin") or {}), "generation": generation, **kept})

        def undo() -> None:
            row = self._row(address)
            if row is None or row.data.get("status") != "creating":
                return
            if existing is not None and existing.data.get("status") != "creating":
                self._put(address, dict(existing.data))  # nothing was made: the row as before
                return
            self.store.delete_resource(self.stack, address, row.row_version, self._fence(address))
            with self._lock:
                self._rows.pop(address, None)

        self._create(action, outcome, base={k: v for k, v in kept.items() if k in ("aliases", "deposed")} or None,
                     generation=generation, transitional=transitional, undo=undo)

    def _update(self, action: Mapping[str, Any], outcome: ActionOutcome, op_name: str) -> None:
        address = action["address"]
        row = self._row(address)
        if row is None:
            raise ExecutionError(f"{op_name} of {address}, which has no row")
        entry = self._entry(action["type"])
        send, applied = self._prepare(action)
        if not self._within_envelope(action, row, applied, outcome, send=send):
            return
        if self._stepwise(action, entry):
            steps = list(action.get("steps") or [])
            if steps:
                self._run_steps(action, outcome, steps, send=send, applied=applied, done=None)
                return
            # nothing to run: state only
            data = self._row_data(action, done=Done(row.data.get("pid", ""), row.data.get("identifier"), None),
                                  applied=applied, stored_observed=row.data.get("observed") or {}, base=row.data,
                                  generation=int(row.data.get("generation", 0)),
                                  substeps=row.data.get("substeps") or {})
            self._put(address, data)
            return
        observed_now, etag_now = self._now(row)
        prior = {"applied": row.data.get("applied_inputs") or {}, "observed": observed_now, "etag": etag_now,
                 "owned_tags": self._owned_before(row)}
        seq = self._journal(address, "update", "", {"inputs_hash": digest(applied), "inputs": applied,
                                                    "prior_row_version": row.row_version})
        self.faults.hit("C1")
        try:
            done = self._call(action, outcome, seq, op="update", desired=send,
                              identifier=row.data.get("identifier"), prior=prior)
        except ProviderError as exc:
            if exc.code == "RequiresReplace":
                # a plain provider's apply-time plan wants a new object, the plan
                # shows an in-place change: nothing sent (08 § Envelope rule)
                self._journal_update(address, seq, {"status": "abandoned", "error": self.redactor(exc.to_dict())})
                raise Exceeded(f"{address}: {exc.message}") from None
            if exc.outcome_unknown and not_observable(entry):
                # 19 § Not observable resources: the update may have run, nothing
                # can tell: the entry stays open, recover taints the row
                self._leave_open(address, seq)
                raise ProviderError(exc.error_class, f"{exc.message}; {address} cannot be read: its journal entry "
                                    "stays open, recover marks it tainted (action interrupted) and the next plan "
                                    "replaces it", code=exc.code, outcome_unknown=True) from None
            self._observation_stale(address)
            raise
        props, stored = self._observed(done, observed_now, address=address, applied=applied,
                                       type_name=action["type"])
        self.faults.hit("C4")
        self._set_result(address, props, {p[0] for p in done.sensitive_paths if p})
        data = self._row_data(action, done=done, applied=applied, stored_observed=stored, base=row.data,
                              generation=int(row.data.get("generation", 0)))
        self._put(address, data)
        self.faults.hit("C5")
        self._journal_update(address, seq, {"status": "done"})

    def _within_envelope(self, action: Mapping[str, Any], row: Row, applied: Mapping[str, Any],
                         outcome: ActionOutcome, *, send: Mapping[str, Any] | None = None) -> bool:
        """08 § Envelope rule, for an action whose inputs had unknowns: re-diff
        the resource with the concrete values. Larger than planned (a replace,
        or a path the plan does not show) → ``Exceeded``, nothing sent. Smaller
        → ``narrowed``; False when nothing is left to do (no call)."""
        address = action["address"]
        node = self.nodes.get(address) or {}
        if not contains_unknown(action.get("after")) and not contains_unknown(node.get("replace_on")):
            return True
        config = (self.backends.get(action["backend"]) or {}).get("config") or {}
        result = diff_node(
            address=address, desired=applied, applied=row.data.get("applied_inputs") or {},
            observed=self._now(row)[0], entry=self._entry(action["type"]), lifecycle=node.get("lifecycle") or {},
            ctx={k: config.get(k, "") for k in ("partition", "account", "region")},
            knowledge=_Keyed(self.hmac_key), applied_unknown=bool(row.data.get("applied_unknown")),
        )
        if node.get("replace_on"):
            filled = [self._fill(v, address, for_send=False, path=("lifecycle", "replace_on", i))
                      for i, v in enumerate(node["replace_on"])]
            hashes = row.data.get("replace_on_hashes")
            if isinstance(hashes, list):
                changed = [i + 1 for i, v in enumerate(filled) if i >= len(hashes) or hashes[i] != digest(v)]
                changed += list(range(len(filled) + 1, len(hashes) + 1))
                result.replace_reasons += [f"trigger {i} changed" for i in changed]
            elif row.data.get("replace_on_hash") not in (None, digest(filled)):
                result.replace_reasons.append("some trigger changed")
        client, _ = self._backend(action["backend"])
        if getattr(client, "plain", False) and not result.replace and result.entries and send is not None:
            # the plan dropped the paths the provider leaves as they are (tf-aws
            # step 5): so does the re-diff; a replace it requires is one
            result = self._provider_rediff(action, row, result, send, config)
        if result.replace:
            why = "; ".join(result.replace_reasons)
            if action.get("envelope") == "replace":
                raise Exceeded(f"{address} needs a replace ({why}): the plan showed it as possible, "
                               "a new plan carries it out")
            raise Exceeded(f"{address} needs a replace ({why}), the plan allows an in-place change only")
        planned = [list(d["path"]) for d in action.get("diff") or []]
        concrete = [list(e["path"]) for e in result.entries] + [list(p) for p in result.record + result.stop_managing]
        extra = [p for p in concrete if not any(p[:len(q)] == q or q[:len(p)] == p for q in planned)]
        if extra:
            raise Exceeded(f"{address} would change {', '.join('/'.join(map(str, p)) for p in extra)}, "
                           "which the plan does not show")
        if not concrete:
            outcome.status = "narrowed"
            outcome.note = "noop: the unknown values resolved to what is applied"
            return False
        if len(concrete) < len(planned):
            outcome.status = "narrowed"
            outcome.note = "fewer paths: " + ", ".join("/".join(map(str, p)) for p in concrete)
        return True

    def _provider_rediff(self, action: Mapping[str, Any], row: Row, result: Any, send: Mapping[str, Any],
                         config: Mapping[str, Any]) -> Any:
        """The envelope re-diff of a plain-provider object with its provider's
        plan of the concrete values (the planner's ``_provider_diff``)."""
        from .provider_plan import ProviderPlans, Request, filter_diff

        address = action["address"]
        client, _ = self._backend(action["backend"])
        entry = self._entry(action["type"])
        prior = self._plain_prior(address, {"applied": row.data.get("applied_inputs") or {},
                                            "observed": self._now(row)[0]})
        change = client.plan_resource(action["backend"], config, type_name=action["type"], desired=dict(send),
                                      identifier=row.data.get("identifier"), prior=prior)
        req = Request(address=address, type=action["type"], backend=action["backend"], desired=dict(send),
                      entry=entry, existing=True, identifier=row.data.get("identifier"), applied=prior["applied"],
                      observed=self._now(row)[0], stored=row.data.get("observed") or {})
        answer = ProviderPlans._answer(req, change, set())
        if answer.requires_replace:
            result.replace_reasons += [f"the provider requires a new object for {'/'.join(map(str, p))}"
                                       for p in answer.requires_replace]
            return result
        kept, dropped = filter_diff(result.entries, answer, entry)
        if dropped:
            gone = {tuple(e["path"]) for e in dropped}
            result.entries = kept
            result.record = [p for p in result.record if tuple(p) not in gone]
        return result

    def _do_update(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        self._update(action, outcome, "update")

    def _do_revert(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        self._update(action, outcome, "revert")

    def _do_resume(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        self._update(action, outcome, "resume")

    def _do_record(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        """Converged outside / stop managing: state only, no call (08)."""
        address = action["address"]
        row = self._row(address)
        if row is None:
            raise ExecutionError(f"record of {address}, which has no row")
        _, applied = self._prepare(action)
        seq = self._journal(address, "update", "", {"inputs_hash": digest(applied), "record": True})
        data = dict(row.data)
        data.update({"applied_inputs": applied, "applied_hash": digest(applied), "applied_at": _iso(),
                     "applied_run": self.run_id, "status": "live"})
        # what is applied is known from now on, as after a write (_row_data): a
        # rebuilt row's ``applied_unknown`` would keep the next plans two-way and
        # plan the same provider-planned no-change again (WP-14)
        data.pop("applied_unknown", None)
        node = self.nodes.get(address)
        if node is not None:  # lifecycle-only changes are recorded here (fix-lifecycle-only)
            data["lifecycle"] = copy.deepcopy(node.get("lifecycle") or {})
            data["deps"] = list(node.get("deps") or [])
        self._put(address, data)
        self._journal_update(address, seq, {"status": "done"})

    def _tombstone(self, address: str, reason: str, extra: Mapping[str, Any] | None = None, *,
                   stack: str | None = None) -> None:
        stack = stack or self.stack
        row = self._row_at(stack, address)
        data = dict(row.data)
        data["status"] = "gone"
        data["tombstone"] = {"at": _iso(), "run": self.run_id, "reason": reason, **dict(extra or {})}
        for transient in ("replacing", "move"):
            data.pop(transient, None)
        self._put_at(stack, address, data)

    def _delete_object(self, action: Mapping[str, Any], outcome: ActionOutcome, seq: int, identifier: Any,
                       state: Mapping[str, Any] | None = None) -> None:
        """``state``: the row (or deposed object) whose object is deleted — its
        last applied inputs, observed values and private blob go as ``prior``
        (19 § Authoring: what to tear down, once the node left the program)."""
        try:
            self._call(action, outcome, seq, op="delete", identifier=identifier, ownership=False,
                       prior=_delete_prior(state) if state is not None else None)
        except ProviderError as exc:
            if exc.error_class != "NotFound":
                raise  # NotFound on delete is success (05)

    def _do_delete(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        address = action["address"]
        row = self._row(address)
        if row is None and action.get("pid") in self.children:
            # Undeclared child of an exclusive collection (09): no row to
            # tombstone, the journal entry is the record.
            child = self.children[action["pid"]]
            seq = self._journal(address, "delete", "", {"pid_expected": action["pid"], "drift_child": True,
                                                         "identifier": child["identifier"], "type": action["type"],
                                                         "backend": action["backend"]})
            self._delete_object(action, outcome, seq, child["identifier"])
            self._journal_update(address, seq, {"status": "done"})
            return
        if row is None:
            raise ExecutionError(f"delete of {address}, which has no row")
        if action.get("reason") == "deposed":
            deposed = [d for d in row.data.get("deposed") or [] if d.get("pid") == action.get("pid")]
            if not deposed:
                return  # already gone
            seq = self._journal(address, "delete", "", {"pid_expected": action.get("pid"), "deposed": True,
                                                         "identifier": deposed[0].get("identifier")})
            self._set_deposed(address, action.get("pid"), "deleting")
            self.faults.hit("C1")
            try:
                self._delete_object(action, outcome, seq, deposed[0].get("identifier"), deposed[0])
            except ProviderError:
                self._set_deposed(address, action.get("pid"), "live")
                raise
            self.faults.hit("C4")
            self._set_deposed(address, action.get("pid"), None)
            self.faults.hit("C5")
            self._journal_update(address, seq, {"status": "done"})
            return
        prior_status = row.data.get("status") or "live"
        seq = self._journal(address, "delete", "", {"pid_expected": row.data.get("pid"),
                                                     "identifier": row.data.get("identifier"),
                                                     "prior_row_version": row.row_version,
                                                     "prior_status": prior_status})
        self._put(address, {**row.data, "status": "deleting"})
        self.faults.hit("C1")
        try:
            self._delete_object(action, outcome, seq, row.data.get("identifier"), row.data)
        except ProviderError:
            # the object stays: so does what the row knew of it (tainted, partial)
            self._put(address, {**self._row(address).data, "status": prior_status})
            raise
        self.faults.hit("C4")
        self._tombstone(address, "deleted")
        self.faults.hit("C5")
        self._journal_update(address, seq, {"status": "done"})
        with self._lock:
            self._results.pop(address, None)

    def _set_deposed(self, address: str, pid: str | None, status: str | None) -> None:
        """Set the status of one deposed object, or drop it (``status=None``)."""
        data = dict(self._row(address).data)
        deposed = data.get("deposed") or []
        data["deposed"] = ([{**d, "status": status} if d.get("pid") == pid else d for d in deposed]
                           if status else [d for d in deposed if d.get("pid") != pid])
        self._put(address, data)

    def _tags_only_update(self, action: Mapping[str, Any], outcome: ActionOutcome, seq: int, row: Row,
                          tags: dict[str, str], *, foreign: bool = False) -> Done:
        """Change only the tags of an object (release, move): the current state is
        sent back as desired so nothing else changes (write-only properties are
        left out of `prior.applied`, so they are not reset)."""
        entry = self._entry(row.data["type"])
        tag_prop = ((entry.get("ownership") or {}).get("tag_property") or [None])[0]
        observed_now, etag_now = self._now(row, foreign=foreign)
        # a property holding a stored secret form at any depth is not sent
        # back (◆ DX audit E1): the provider would receive the marker
        observed = {k: v for k, v in observed_now.items() if not marker_paths(v)}
        fmt = (entry.get("ownership") or {}).get("tag_format")
        observed[tag_prop] = ([{"Key": k, "Value": v} for k, v in sorted(tags.items())]
                              if fmt == "list_kv" else dict(tags))
        prior_applied = {k: v for k, v in observed.items() if k != tag_prop}
        prior_applied[tag_prop] = (row.data.get("applied_inputs") or {}).get(tag_prop)
        step = "tags" if self._stepwise({"backend": row.data["backend"]}, entry) else ""
        return self._call({**action, "type": row.data["type"], "backend": row.data["backend"]}, outcome, seq,
                          op="update", desired=observed, identifier=row.data.get("identifier"), step=step,
                          prior={"applied": prior_applied, "observed": observed_now, "etag": etag_now,
                                 "owned_tags": self._owned_before(row)},
                          ownership=False)

    def _owned_before(self, row: Row) -> list[str]:
        """``Prior.owned_tags`` (05 § apply ◆ Tags, simulation finding F8): the
        tag keys written before — the row's ``owned_tags`` and the keys of the
        tags it applied (written by us too, whatever path last wrote the row)."""
        tag_prop = ((self._entry(row.data["type"]).get("ownership") or {}).get("tag_property") or [None])[0]
        applied = _tag_map((row.data.get("applied_inputs") or {}).get(tag_prop)) if tag_prop else None
        return sorted(set(row.data.get("owned_tags") or []) | set(applied or {}))

    def _now(self, row: Row, *, foreign: bool = False) -> tuple[dict[str, Any], str]:
        """(observed properties, etag) the plan saw for this row's object (a
        row of another stack: its cached observation — the plan's are keyed
        by this stack's addresses)."""
        obs = None if foreign else self.observations.get(row.address)
        if obs is not None and not obs.get("absent") and obs.get("pid") in (None, row.data.get("pid")):
            return dict(obs.get("properties") or {}), obs.get("etag", "")
        return dict(row.data.get("observed") or {}), row.data.get("observed_etag", "")

    def _current_tags(self, row: Row, *, foreign: bool = False) -> dict[str, str]:
        entry = self._entry(row.data["type"])
        tag_prop = ((entry.get("ownership") or {}).get("tag_property") or [None])[0]
        raw = self._now(row, foreign=foreign)[0].get(tag_prop) or (row.data.get("applied_inputs") or {}).get(tag_prop)
        if isinstance(raw, list):
            return {t["Key"]: t["Value"] for t in raw}
        return dict(raw or {})

    def _do_release(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        """retain_on_delete: remove the ownership markers, tombstone `released` (03)."""
        address = action["address"]
        row = self._row(address)
        seq = self._journal(address, "release", "", {"pid_expected": row.data.get("pid")})
        entry = self._entry(row.data["type"])
        reason = "released"
        if (entry.get("ownership") or {}).get("tag_property"):
            markers = set(self._markers(row.data["backend"], address))
            tags = {k: v for k, v in self._current_tags(row).items() if k not in markers}
            try:
                self._tags_only_update(action, outcome, seq, row, tags)
            except ProviderError as exc:
                if exc.error_class != "NotFound":
                    raise
                # Deleted outside: no object left to carry markers, nothing to
                # release (like a delete's NotFound, 05); the row goes.
                reason = "vanished"
        self._tombstone(address, reason)
        self._journal_update(address, seq, {"status": "done"})

    def _do_replace_create(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        """03 § Replace: CBD R1–R4 (the row tracks the old object until R3), or
        the create half of DBR (the normal create protocol after D4)."""
        address = action["address"]
        replace = action["replace"]
        row = self._row(address)
        if replace["mode"] == "cbd":
            base = dict(row.data)

            def transitional(seq: int, extra: dict[str, Any]) -> None:  # R1 (row stays live)
                replacing = {"mode": "cbd", "generation": replace["generation"], "run_id": self.run_id, "seq": seq}
                if extra.get("pid_expected"):
                    replacing["new_pid_expected"] = extra["pid_expected"]
                self._put(address, {**base, "replacing": replacing})

            def undo() -> None:
                current = self._row(address)
                self._put(address, {k: v for k, v in current.data.items() if k != "replacing"})

            def finalize(data: dict[str, Any]) -> dict[str, Any]:  # R3
                old = {"pid": base.get("pid"), "identifier": base.get("identifier"), "since_run": self.run_id,
                       "status": "live"}
                if base.get("private"):
                    old["private"] = base["private"]
                if base.get("applied_inputs"):  # the prior of its delete (19 § Authoring)
                    old["applied"] = base["applied_inputs"]
                data["deposed"] = [*(base.get("deposed") or []), old]
                return data

            self._create(action, outcome, base=base, generation=replace["generation"], transitional=transitional,
                         undo=undo, finalize=finalize, points=("R1", "R2", "R3"))
            self.faults.hit("R4")
        else:  # dbr: the old object is already deleted (replace.delete ran first, D1–D4)
            def transitional(seq: int, extra: dict[str, Any]) -> None:
                current = self._row(address)
                if current is None or current.data.get("status") != "creating":
                    self._put(address, {**(current.data if current else {}), "type": action["type"],
                                        "backend": action["backend"], "status": "creating", "pid": None,
                                        "generation": replace["generation"]})

            def undo() -> None:
                current = self._row(address)
                if current is not None and current.data.get("status") == "creating":
                    self.store.delete_resource(self.stack, address, current.row_version, self._fence(address))
                    with self._lock:
                        self._rows.pop(address, None)

            self._create(action, outcome, base=row.data if row else None, generation=replace["generation"],
                         transitional=transitional, undo=undo)

    def _do_replace_delete(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        address = action["address"]
        replace = action["replace"]
        row = self._row(address)
        if replace["mode"] == "cbd":  # R5–R7: the old object is in `deposed`
            old = [d for d in row.data.get("deposed") or [] if d.get("pid") == replace["old_pid"]]
            if not old:
                return
            seq = self._journal(address, "delete", "", {"pid_expected": replace["old_pid"],
                                                         "identifier": old[0].get("identifier"),
                                                         "replace": dict(replace)})
            self._set_deposed(address, replace["old_pid"], "deleting")
            self.faults.hit("R5")
            try:
                self._delete_object(action, outcome, seq, old[0].get("identifier"), old[0])
            except ProviderError:
                self._set_deposed(address, replace["old_pid"], "live")
                raise
            self.faults.hit("R6")
            self._set_deposed(address, replace["old_pid"], None)
            self.faults.hit("R7")
            self._journal_update(address, seq, {"status": "done"})
        else:  # D1–D4
            seq = self._journal(address, "delete", "", {"pid_expected": replace["old_pid"],
                                                         "identifier": row.data.get("identifier"),
                                                         "replace": dict(replace)})
            self._put(address, {**row.data, "replacing": {"mode": "dbr", "generation": replace["generation"],
                                                           "run_id": self.run_id, "seq": seq}})
            self.faults.hit("D1")
            try:
                self._delete_object(action, outcome, seq, row.data.get("identifier"), row.data)
            except ProviderError:
                current = self._row(address)
                self._put(address, {k: v for k, v in current.data.items() if k != "replacing"})
                raise
            self.faults.hit("D2")
            data = {k: v for k, v in self._row(address).data.items() if k != "replacing"}
            data.update({"pid": None, "identifier": None, "status": "creating",
                         "generation": replace["generation"]})
            self._put(address, data)
            self.faults.hit("D3")
            self._journal_update(address, seq, {"status": "done"})
            self.faults.hit("D4")

    def _do_move(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        """Move within the stack or from another stack of the store (14 § Move
        protocol X1–X6, journaled in this — the destination — run)."""
        src = action["from"]
        src_stack, src_addr = src.get("stack") or self.stack, src["address"]
        foreign = src_stack != self.stack
        dest = action["address"]
        source = self._row_at(src_stack, src_addr)
        if source is None or source.data.get("status") not in _LIVE:
            tomb = (source.data.get("tombstone") or {}) if source is not None else {}
            if tomb.get("reason") == "moved":
                to = tomb.get("to") or {}
                raise ExecutionError(f"move source {src_stack}/{src_addr} was moved to {to.get('stack')}/"
                                     f"{to.get('address')} by run {tomb.get('run')}")
            status = source.data.get("status") if source is not None else "absent"
            raise ExecutionError(f"move source {src_stack}/{src_addr} is not live ({status})")
        # The planner refused a move between backend configurations: the
        # destination's backend instance is the same physical one (its id may
        # differ, MV-11), so its codec and client serve both sides.
        dest_backend = action.get("backend") or source.data["backend"]
        codec = self.codecs.get(dest_backend) or self.codecs.get(source.data["backend"])
        before = marker_tags(codec, self.store_id, src_stack, src_addr)
        after_markers = marker_tags(codec, self.store_id, self.stack, dest)
        existing = self._row(dest)
        if existing is not None and existing.data.get("status") != "gone":
            raise ExecutionError(f"move destination {dest} already has a {existing.data.get('status')} row")
        seq = self._journal(dest, "move", "", {
            "from": {"stack": src_stack, "address": src_addr, "row_version": source.row_version},
            "to": {"stack": self.stack, "address": dest, "backend": dest_backend}, "pid": source.data.get("pid"),
            "markers_before": before, "markers_after": after_markers,
        })  # X1
        self.faults.hit("X1")
        self._put_at(src_stack, src_addr, {**source.data, "status": "moving",
                                           "move": {"to_stack": self.stack, "to_address": dest,
                                                    "run_id": self.run_id, "seq": seq}})  # X2
        self.faults.hit("X2")
        source = self._row_at(src_stack, src_addr)
        entry = self._entry(source.data["type"])
        applied = dict(source.data.get("applied_inputs") or {})
        tag_prop = ((entry.get("ownership") or {}).get("tag_property") or [None])[0]
        if tag_prop:  # X3: rewrite the markers (tags only)
            tags = {**{k: v for k, v in self._current_tags(source, foreign=foreign).items() if k not in before},
                    **after_markers}
            via = dataclasses.replace(source, data={**source.data, "backend": dest_backend})
            try:
                done = self._tags_only_update({**action, "address": dest}, outcome, seq, via, tags, foreign=foreign)
            except ProviderError:
                # ◆ (simulation finding F7) the markers may be half rewritten: the entry
                # stays open, and recover decides from the object's markers (14 §
                # Recover, X2) — closed `failed`, it left the source row `moving`
                # without its entry (`verify`: corrupt) for recover to roll back blindly.
                self._leave_open(dest, seq)
                raise
            props, stored = self._observed(done, source.data.get("observed"), address=src_addr, applied=applied,
                                           stack=src_stack, type_name=source.data["type"])
            applied = rewrite_tag_list(applied, tag_prop, before, after_markers)
            self.faults.hit("X3")
        else:
            stored = dict(source.data.get("observed") or {})
            props = stored
        for name, value in (source.data.get("observed") or {}).items():  # generated secrets (enc)
            if is_enc(value) and name not in stored:
                stored = {**stored, name: value}
        dest_data = moved_dest_row(source.data, src=(src_stack, src_addr),
                                   node=self.nodes.get(dest) or self._ir_nodes.get(dest),
                                   backend_id=dest_backend, applied=applied, observed=stored)
        dest_data["origin"] = dict(action.get("origin") or dest_data.get("origin") or {"file": "<state>", "line": 1})
        if enc_fields(dest_data):
            # 15 § Keys: the associated data names stack and address — re-encrypted for the destination
            if self.keys is None:
                raise ExecutionError(f"moving {src_stack}/{src_addr} needs the store keys (secrets phase): its row "
                                     "holds encrypted fields")
            dest_data = reencrypt(self.keys, dest_data, store_id=self.store_id, src=(src_stack, src_addr),
                                  dst=(self.stack, dest))
        self._put(dest, dest_data)  # X4: create-only, or If-Match over a `gone` tombstone
        self.faults.hit("X4")
        self._set_result(dest, props, set())
        self._tombstone(src_addr, "moved", {"to": {"stack": self.stack, "address": dest}}, stack=src_stack)  # X5
        self.faults.hit("X5")
        self._journal_update(dest, seq, {"status": "done"})  # X6
        self.faults.hit("X6")

    def _do_await_move(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        return None  # 14: no call, never a delete

    def _do_adopt(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        """01 § Adopt: import the object, then one update sends the desired
        state with this stack's markers (overwriting a previous owner's: the
        planner allowed it only with ``takeover``). ``applied_inputs`` is what
        that update sent, as for a create: properties the program leaves out
        are not managed."""
        address = action["address"]
        node = self.nodes.get(address) or {}
        client, config = self._backend(action["backend"])
        identifier = (node.get("adopt") or {}).get("identifier")
        intent: dict[str, Any] = {"identifier": identifier}
        previous = self._previous_owner(action)
        if previous:
            intent["takeover"] = {"previous_owner": previous}
        seq = self._journal(address, "adopt", "", intent)
        self._check_lease()
        outcome.calls += 1
        imported = client.import_(action["backend"], config, type_name=action["type"], identifier=identifier)
        send, applied = self._prepare(action)
        done = self._call(action, outcome, seq, op="update", desired=send, identifier=imported["identifier"],
                          prior={"applied": {}, "observed": imported["properties"], "etag": imported.get("etag", "")})
        props, stored = self._observed(done, imported["properties"], address=address, applied=applied,
                                       type_name=action["type"])
        self._set_result(address, props, {p[0] for p in done.sensitive_paths if p})
        if not done.pid:
            done.pid = imported["pid"]
        data = self._row_data(action, done=done, applied=applied, stored_observed=stored, base=None, generation=0)
        self._put(address, data)
        self._journal_update(address, seq, {"status": "done"})

    def _previous_owner(self, action: Mapping[str, Any]) -> dict[str, str] | None:
        """The other owner's markers the adopted object carried when observed
        (decoded keys → encoded values), None when unowned or already ours."""
        obs = self.observations.get(action["address"]) or {}
        entry = self._entry(action["type"])
        own = entry.get("ownership") or {}
        tag_prop = (own.get("tag_property") or [None])[0]
        if not tag_prop:
            return None
        tags = dict(obs.get("tags") or {}) or (_tag_map((obs.get("properties") or {}).get(tag_prop)) or {})
        ours = self._markers(action["backend"], action["address"])
        found = {k: tags[k] for k in ours if k in tags}
        if not found or found == ours:
            return None
        return found


def _delete_prior(state: Mapping[str, Any]) -> dict[str, Any]:
    """``prior`` of a delete from a row or a deposed object (``applied`` and
    ``private`` of a deposed one: what R3 kept of the old object)."""
    private = state.get("private")
    out: dict[str, Any] = {"applied": dict(state.get("applied_inputs") or state.get("applied") or {}),
                           "observed": dict(state.get("observed") or {})}
    if private:
        try:
            out["private"] = base64.b64decode(private) if isinstance(private, str) else bytes(private)
        except (ValueError, TypeError):
            pass
    return out


def _after_create(exc: Exception, address: str) -> ProviderError:
    """The error of a create that failed after the object was made (a sink
    write, the row's data): reported on the action, the entry left open."""
    what = exc.message if isinstance(exc, ProviderError) else f"{type(exc).__name__}: {exc}"
    return ProviderError(exc.error_class if isinstance(exc, ProviderError) else "Fatal",
                         f"{address}: created, then {what}; its journal entry stays open for `bdz recover`",
                         code=exc.code if isinstance(exc, ProviderError) else "")


def _needs_by_action(plan: Mapping[str, Any]) -> dict[str, list[Mapping[str, Any]]]:
    """Action id → the plan's ``apply``-phase requirements naming it (the
    artifact's ``permissions``, 18 M7.3; none without the field)."""
    out: dict[str, list[Mapping[str, Any]]] = {}
    for req in (plan.get("permissions") or {}).get("requirements") or []:
        if req.get("phase") != "apply":
            continue
        for action_id in dict.fromkeys(str(w["action_id"]) for w in req.get("why") or [] if w.get("action_id")):
            out.setdefault(action_id, []).append(req)
    return out


def _sink_target(uri: str, default_backend: str) -> tuple[str, str]:
    """``ssm:[backend@]/path`` (01 § store-ref) -> (backend id, URI without the backend)."""
    scheme, _, rest = uri.partition(":")
    backend, at, path = rest.partition("@")
    if not at:
        return default_backend, uri
    return backend, f"{scheme}:{path}"


class _Keyed:
    """What ``diff_node`` needs of the planner's knowledge once every value is
    concrete: the HMAC key (sensitive values compare as HMACs)."""

    def __init__(self, hmac_key: tuple[str, bytes]):
        self.hmac_key = hmac_key

    def certain(self, address: str, path: tuple) -> bool:  # no unknown is left at apply
        return True


def generated_secrets(entry: Mapping[str, Any]) -> set[str]:
    """Read-only and sensitive: returned only by create (15 § Storage classes)."""
    props = entry.get("properties") or {}
    read_only = {p[0] if isinstance(p, list) else str(p).strip("/").split("/")[0]
                 for p in entry.get("read_only") or []}
    return {name for name in read_only if (props.get("/" + name) or {}).get("sensitive")}


def create_inputs(entry: Mapping[str, Any], inputs: Mapping[str, Any]) -> dict[str, Any]:
    """What a create call carries of ``inputs``: a composite's create step
    covers only some properties (the later steps set the others)."""
    steps = (entry.get("composite") or {}).get("steps") or []
    create = next((step for step in steps if step.get("op") == "create"), None)
    if create is None:
        return dict(inputs)
    covered = {c[0] if isinstance(c, list) else str(c).strip("/").split("/")[0] for c in create.get("covers", [])}
    return {k: v for k, v in inputs.items() if k in covered}


def _tag_map(value: Any) -> dict[str, Any] | None:
    if isinstance(value, list) and all(isinstance(t, Mapping) and "Key" in t for t in value):
        return {t["Key"]: t.get("Value") for t in value}
    return dict(value) if isinstance(value, Mapping) else None


def _intent_holds(desired: Mapping[str, Any] | None, planned: Mapping[str, Any] | None,
                  fresh: Mapping[str, Any], hmac_key: tuple[str, bytes] | None = None,
                  read_only: set[str] | frozenset[str] = frozenset()) -> bool:
    """05 § PreconditionFailed: the plan's intent still holds if nothing the
    action sends changed since the plan's observation. Maps (tags) are compared
    on the keys the action sends only, so a foreign tag added meanwhile does
    not stop the action. A value the plan observed as an HMAC (sensitive, 15)
    is compared as the HMAC of the re-read one (``fresh`` is plaintext); an
    encrypted one as its HMAC field. Without an HMAC key it cannot be judged:
    the intent does not hold.

    ◆ (simulation finding F3) A value the re-read object already has (what
    the action sends) holds too: the change is this action's own earlier
    attempt, its answer lost (``Transient`` after the write, a provider whose
    update then failed on its tag call) — sent again, it changes nothing.
    ``read_only`` attributes are never sent (a tags-only update carries the
    observed state, provider-computed values included, which that earlier
    attempt changed): not compared."""
    planned = planned or {}
    for key, want in (desired or {}).items():
        if key in read_only:
            continue
        before, now = planned.get(key), fresh.get(key)
        if now == want:
            continue
        if not is_marker(before) and marker_paths(before):
            # sensitive values below the top level (◆ DX audit E1): each
            # compared as the HMAC of the re-read one, the rest as it is
            if not _same_through_hmac(before, now, hmac_key):
                return False
            continue
        if isinstance(before, Mapping) and before.get("$t") in ("hmac", "enc"):
            held = before.get("v") if before["$t"] == "hmac" else before.get("h")
            if now is None or hmac_key is None or hmac_key[0] == "none" or \
                    hmac_value(*hmac_key, now)["v"] != held:
                return False
            continue
        want_map = _tag_map(want)
        if want_map is not None and (_tag_map(before) is not None or _tag_map(now) is not None):
            before_map, now_map = _tag_map(before) or {}, _tag_map(now) or {}
            if any(before_map.get(k) != now_map.get(k) and now_map.get(k) != v for k, v in want_map.items()):
                return False
        elif before != now:
            return False
    return True


def _same_through_hmac(before: Any, now: Any, hmac_key: tuple[str, bytes] | None) -> bool:
    """``now`` (plaintext, re-read) equals ``before`` (the plan's observation,
    with ``hmac``/``enc`` markers at its sensitive paths)."""
    if is_marker(before):
        held = before.get("v") if before["$t"] == "hmac" else before.get("h")
        return now is not None and hmac_key is not None and hmac_key[0] != "none" and \
            hmac_value(*hmac_key, now)["v"] == held
    if isinstance(before, Mapping):
        return isinstance(now, Mapping) and set(before) == set(now) and \
            all(_same_through_hmac(v, now[k], hmac_key) for k, v in before.items())
    if isinstance(before, list):
        return isinstance(now, list) and len(before) == len(now) and \
            all(_same_through_hmac(b, n, hmac_key) for b, n in zip(before, now, strict=True))
    return before == now


_NOT_LITERAL = object()


def _literal(value: Any) -> Any:
    """The plain JSON value of an IR value made only of literals, else _NOT_LITERAL."""
    if isinstance(value, list):
        items = [_literal(v) for v in value]
        return _NOT_LITERAL if any(i is _NOT_LITERAL for i in items) else items
    if isinstance(value, Mapping):
        if value.get("$t") == "lit":
            return value["v"]
        if "$t" in value:
            return _NOT_LITERAL
        items = {k: _literal(v) for k, v in value.items()}
        return _NOT_LITERAL if any(i is _NOT_LITERAL for i in items.values()) else items
    return value


def _unlit(value: Any) -> Any:
    """A filled value with its ``lit`` escapes unwrapped: the plain data a function receives."""
    if isinstance(value, Mapping):
        if value.get("$t") == "lit":
            return value.get("v")
        return {k: _unlit(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_unlit(v) for v in value]
    return value


def _has_tag(value: Any) -> bool:
    if isinstance(value, Mapping):
        return "$t" in value or any(_has_tag(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_tag(v) for v in value)
    return False


def _hmacs(value: Any) -> list[Mapping[str, Any]]:
    """The HMACs (``$t: hmac``) anywhere in a stored value."""
    if isinstance(value, Mapping):
        if value.get("$t") == "hmac":
            return [value]
        return [h for v in value.values() for h in _hmacs(v)]
    if isinstance(value, list):
        return [h for v in value for h in _hmacs(v)]
    return []


def _maybe_stale(suspect: Mapping[str, Any], applied: Mapping[str, Any], before: Mapping[str, Any]) -> bool:
    """A post-apply difference a stale replica would show (EN-45): the write
    changed the property (sent ≠ what the row had applied) and it read back
    with its value before the write (absent, on a create). A property the
    write did not change, or one read back changed but spelled another
    way, is a normalizer gap: no reason to wait."""
    path = suspect["path"]
    prop = path[0]
    old_applied = before["applied"].get(prop)
    old_observed = before["observed"].get(prop)
    if len(path) > 1:  # a tag of the tag property
        old_applied = (_tag_map(old_applied) or {}).get(path[1])
        old_observed = (_tag_map(old_observed) or {}).get(path[1])
        sent = (_tag_map(applied.get(prop)) or {}).get(path[1])
    else:
        sent = applied.get(prop)
    return sent != old_applied and suspect["returned"] == old_observed


def _step_covers(entry: Mapping[str, Any]) -> dict[str, set[str]]:
    """Composite step name → the top-level properties it covers (registry ``composite.steps``)."""
    return {step["name"]: {c[0] if isinstance(c, list) else str(c).strip("/").split("/")[0]
                           for c in step.get("covers", [])}
            for step in (entry.get("composite") or {}).get("steps", [])}


def observe_lag(entry: Mapping[str, Any]) -> float:
    """Registry ``observe.lag`` of a type in seconds (0: its reads and lists are current)."""
    lag = (entry.get("observe") or {}).get("lag")
    return _iso_duration(lag) if lag else 0.0


def _secret_form(value: Any) -> bool:
    return isinstance(value, Mapping) and value.get("$t") in ("hmac", "enc")


def _iso_duration(text: str) -> float:
    import re

    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", text)
    if not m:
        return _DEFAULT_TIMEOUT
    d, h, mi, s = (int(x) if x else 0 for x in m.groups())
    return float(((d * 24 + h) * 60 + mi) * 60 + s)


class _Serialized:
    """Store calls one at a time: the executor's threads share one store
    object, and the Store contract does not promise thread safety."""

    def __init__(self, store: Store):
        self._store = store
        self._lock = threading.RLock()

    def __getattr__(self, name: str) -> Any:
        method = getattr(self._store, name)
        if not callable(method):
            return method

        def call(*args: Any, **kwargs: Any) -> Any:
            with self._lock:
                return method(*args, **kwargs)

        return call


class _Inflight:
    """In-flight cap per backend kind (Describe.concurrency.max_inflight, or a
    lower engine setting), with the peak seen (EN-31)."""

    def __init__(self, limit: int):
        self.limit = limit
        self._sem = threading.Semaphore(limit)
        self._lock = threading.Lock()
        self.current = 0
        self.peak = 0

    def __enter__(self) -> None:
        self._sem.acquire()
        with self._lock:
            self.current += 1
            self.peak = max(self.peak, self.current)

    def __exit__(self, *exc: Any) -> None:
        with self._lock:
            self.current -= 1
        self._sem.release()


class _nullcontext:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: Any) -> None:
        return None

