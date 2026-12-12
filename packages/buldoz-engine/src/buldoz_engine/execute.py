"""The executor (docs/plan/step8-executor.md, step 8a): run a plan artifact
against providers with the write protocol of 03, the journal and leases.

Per action (03 § Write protocol)::

    journal.append(intent)          status=intent, deterministic client_token
    row.put(status=creating|deleting|moving…)   only where the protocol says so
    backend.apply(…)                one call per composite step
    Pending → journal.update(pending, lro_token, identifier); poll until done
    row.put(applied_*, observed from the response, …)
    journal.update(done | failed)

The DAG of ``after_actions`` is executed with a thread pool, bounded per
backend by ``Describe.concurrency.max_inflight``. A failed action blocks its
dependents; independent branches continue. Late binding: ``unknown`` values
in an action's ``after`` are filled from the results of the actions before it.

Error reactions (step 8b, 05 § Error taxonomy) live in ``_call``/``_attempts``:
retries with the same ``client_token`` and the journal ``attempt`` counter,
AIMD rate limiting per op family (``ratelimit``), ``AlreadyExists`` →
identify, ``PreconditionFailed`` → re-observe and retry once if the plan's
intent still holds, ``DependencyViolation`` retried on delete, ``NotFound``
on delete is success and on update "deleted outside", registry consistency
pairs retried as transient, expired credentials refreshed once. Crash
injection and recover are step 9; plan-file preconditions and the envelope
rule are step 10.
"""

from __future__ import annotations

import base64
import copy
import dataclasses
import datetime as _dt
import hashlib
import os
import random
import socket
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any

from buldoz_core import digest
from buldoz_core.registry import Bundle
from buldoz_store.api import Lease, Row, Store, covers

from .backend import BackendClient, Done, Pending, ProviderError
from .knowledge import hmac_value
from .markers import marker_tags
from .ratelimit import FamilyLimiter, RateLimits

__all__ = ["ActionOutcome", "ExecutionError", "ExecutionResult", "Executor", "new_run_id"]

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_DEFAULT_TIMEOUT = 1800.0
_LIVE = ("live", "partial", "tainted")
# 05 § Error taxonomy: classes retried with backoff (same client_token).
_RETRIED = frozenset({"Transient", "Throttled", "OperationInProgress"})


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


@dataclass
class ActionOutcome:
    id: str
    address: str
    kind: str
    status: str = "pending"  # done | failed | blocked | skipped
    error: dict[str, Any] | None = None
    calls: int = 0

    def to_dict(self) -> dict[str, Any]:
        out = {"id": self.id, "address": self.address, "kind": self.kind, "status": self.status,
               "calls": self.calls}
        if self.error:
            out["error"] = self.error
        return out


@dataclass
class ExecutionResult:
    run_id: str
    status: str  # finished | failed
    outcomes: dict[str, ActionOutcome] = field(default_factory=dict)
    # retries, throttles, credential refreshes, peak in-flight calls per kind,
    # final rate of each op family (05 § Error taxonomy, EN-30/31)
    stats: dict[str, Any] = field(default_factory=dict)

    @property
    def summary(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for outcome in self.outcomes.values():
            counts[outcome.status] = counts.get(outcome.status, 0) + 1
        return {"counts": counts, "failed": [o.to_dict() for o in self.outcomes.values() if o.status == "failed"],
                "stats": self.stats}


class Executor:
    def __init__(
        self,
        *,
        store: Store,
        clients: Mapping[str, BackendClient],
        backends: Mapping[str, Mapping[str, Any]],
        ir: Mapping[str, Any],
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
        self.store = _Serialized(store)
        self.clients = clients
        self.backends = backends
        self.nodes = {n["address"]: n for n in ir.get("resources", [])}
        self.registries = registries
        self.store_id = store_id
        self.stack = stack
        self.secrets = dict(secrets or {})
        settings = dict(settings or {})
        key = settings.get("hmac_key", b"buldoz-plan-hmac")
        self.hmac_key = (settings.get("hmac_key_id", "plan"), key.encode() if isinstance(key, str) else key)
        self.codecs: Mapping[str, Mapping[str, Any]] = settings.get("ownership_codecs") or {}
        self.run_id = run_id or new_run_id()
        self.lease_ttl = lease_ttl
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
        self.max_attempts = int(settings.get("max_attempts", 8))
        self.retry_base = float(settings.get("retry_base", 0.05))
        self.retry_cap = float(settings.get("retry_cap", 2.0))
        self.max_inflight: Mapping[str, int] = settings.get("max_inflight") or {}
        self.refresh_credentials: Callable[..., None] | None = settings.get("refresh_credentials")
        self.limits = RateLimits()
        self._inflight: dict[str, _Inflight] = {}
        self._created_at: dict[str, float] = {}  # address -> monotonic time of its create in this run
        self._stats = {"retries": 0, "throttled": 0, "credential_refreshes": 0, "precondition_retries": 0,
                       "identified_existing": 0}
        self._rows: dict[str, Row] = {}
        self._results: dict[str, dict[str, Any]] = {}  # address -> {"props", "sensitive"}
        self._lock = threading.Lock()
        self._seq = 0
        self._leases: list[Lease] = []
        self._stop_renew = threading.Event()
        self._local = threading.local()  # open journal entries of the action this thread runs
        # HMAC value -> plaintext, for sensitive literals of the program (the
        # plan replaced them by HMACs, 15) and sensitive results of this run.
        self._plain: dict[str, Any] = {}
        for node in self.nodes.values():
            for value in (node.get("properties") or {}).values():
                plain = _literal(value)
                if plain is not _NOT_LITERAL:
                    self._remember_plain(plain)

    # ------------------------------------------------------------------ entry point

    def execute(self, plan: Mapping[str, Any], *, plan_hash: str | None = None) -> ExecutionResult:
        self.store.begin_run({
            "run_id": self.run_id, "stack": self.stack, "kind": "apply", "status": "running",
            "plan_hash": plan_hash or digest(plan), "subtrees": list(plan.get("subtrees") or [""]),
            "started_at": _iso(),
            "actor": {"host": socket.gethostname(), "pid": os.getpid(), "engine": "buldoz-engine (python)"},
        })
        result = ExecutionResult(self.run_id, "finished")
        try:
            self._acquire(plan.get("subtrees") or [""])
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
            self._run_dag(plan, result)
            if any(o.status in ("failed", "blocked") for o in result.outcomes.values()):
                result.status = "failed"
        except BaseException:
            result.status = "failed"
            raise
        finally:
            self._release()
            with self._lock:
                result.stats = {**self._stats,
                                "peak_inflight": {k: v.peak for k, v in self._inflight.items()},
                                "rates": self.limits.stats()}
            self.store.end_run(self.run_id, result.status, result.summary)
        return result

    # ------------------------------------------------------------------ leases

    def _acquire(self, subtrees: list[str]) -> None:
        holder = {"run_id": self.run_id, "host": socket.gethostname(), "pid": os.getpid()}
        for subtree in sorted(set(subtrees)):
            self._leases.append(self.store.acquire(self.stack, subtree, "exclusive", holder, self.lease_ttl))
        threading.Thread(target=self._renew_loop, name="buldoz-lease-renew", daemon=True).start()

    def _renew_loop(self) -> None:
        while not self._stop_renew.wait(self.lease_ttl / 3):
            with self._lock:
                leases = list(self._leases)
            renewed = []
            for lease in leases:
                try:
                    renewed.append(self.store.renew(lease))
                except Exception:  # noqa: BLE001 - lost lease: writes will fail with LeaseLost
                    renewed.append(lease)
            with self._lock:
                self._leases = renewed

    def _release(self) -> None:
        self._stop_renew.set()
        for lease in self._leases:
            try:
                self.store.release(lease)
            except Exception:  # noqa: BLE001 - expired or taken over: nothing to release
                pass
        self._leases = []

    def _fence(self, address: str) -> int:
        with self._lock:
            matching = [lease for lease in self._leases if covers(lease.subtree, address)]
        if not matching:
            raise ExecutionError(f"no lease of this run covers {address}")
        return max(matching, key=lambda lease: len(lease.subtree)).fence

    # ------------------------------------------------------------------ DAG

    def _run_dag(self, plan: Mapping[str, Any], result: ExecutionResult) -> None:
        actions = {a["id"]: a for a in plan.get("actions", [])}
        for action_id, action in actions.items():
            result.outcomes[action_id] = ActionOutcome(action_id, action["address"], action["kind"])
        done: set[str] = set()
        running: dict[Future, str] = {}
        workers = max(1, min(16, sum(int(((c.description or {}).get("concurrency") or {}).get("max_inflight") or 8)
                                     for c in self.clients.values()) or 1))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="buldoz-exec") as pool:
            while True:
                for action_id, action in actions.items():
                    outcome = result.outcomes[action_id]
                    if outcome.status != "pending" or action_id in running.values():
                        continue
                    deps = action.get("after_actions", [])
                    if any(result.outcomes[d].status in ("failed", "blocked") for d in deps):
                        outcome.status = "blocked"
                        outcome.error = {"message": "a dependency failed"}
                        done.add(action_id)
                        continue
                    if all(d in done for d in deps):
                        running[pool.submit(self._run_action, action, outcome)] = action_id
                if not running:
                    break
                finished, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in finished:
                    action_id = running.pop(future)
                    future.result()  # _run_action never raises for provider errors
                    done.add(action_id)
        for outcome in result.outcomes.values():
            if outcome.status == "pending":
                outcome.status = "blocked"
                outcome.error = {"message": "dependency cycle or unreachable action"}

    def _run_action(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        handler: Callable[[Mapping[str, Any], ActionOutcome], None] = getattr(
            self, "_do_" + action["kind"].replace(".", "_"))
        self._local.open = []
        try:
            handler(action, outcome)
            outcome.status = "done"
        except ProviderError as exc:
            outcome.status = "failed"
            outcome.error = exc.to_dict()
        except Exception as exc:  # noqa: BLE001 - recorded on the action, the run goes on
            outcome.status = "failed"
            outcome.error = {"class": "Fatal", "message": f"{type(exc).__name__}: {exc}"}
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

    def _row(self, address: str) -> Row | None:
        with self._lock:
            return self._rows.get(address)

    def _put(self, address: str, data: dict[str, Any], *, observation_only: bool = False) -> Row:
        current = self._row(address)
        expected = current.row_version if current is not None else None
        row = self.store.put_resource(self.stack, address, data, expected, self._fence(address),
                                      observation_only=observation_only)
        with self._lock:
            self._rows[address] = row
        return row

    def _journal(self, address: str, op: str, step: str = "", intent: Mapping[str, Any] | None = None) -> int:
        with self._lock:
            self._seq += 1
            seq = self._seq
        entry = {"run_id": self.run_id, "seq": seq, "stack": self.stack, "address": address, "op": op,
                 "status": "intent", "intent": dict(intent or {}), "started_at": _iso(), "attempt": 0}
        if step:
            entry["step"] = step
        self.store.append_journal(entry, self._fence(address))
        self._local.open.append((address, seq))
        return seq

    def _journal_update(self, address: str, seq: int, patch: dict[str, Any]) -> None:
        _, version = self.store.get_journal(self.run_id, seq)
        self.store.update_journal(self.run_id, seq, {**patch, "updated_at": _iso()}, version, self._fence(address))
        if patch.get("status") in ("done", "failed", "abandoned") and (address, seq) in self._local.open:
            self._local.open.remove((address, seq))

    def _client_token(self, address: str, op: str, step: str = "") -> str:
        """03 § journal: deterministic per (run, address, op, step), reused on retries."""
        return hashlib.sha256(f"{self.run_id}|{address}|{op}|{step}|0".encode()).hexdigest()[:32]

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
            if not for_send and src["path"] and src["path"][0] in source["sensitive"]:
                return hmac_value(*self.hmac_key, current)
            return current
        if tag == "interp":
            parts = [self._fill(p, address, for_send=for_send, path=path) for p in value["parts"]]
            if all(isinstance(p, str) or not isinstance(p, Mapping) for p in parts):
                return "".join(p if isinstance(p, str) else str(p) for p in parts)
            return {"$t": "interp", "parts": parts}
        if tag == "hmac":
            if not for_send:
                return dict(value)
            if value.get("ref"):
                if value["ref"] not in self.secrets:
                    raise ExecutionError(f"secret {value['ref']} is not resolved for this apply")
                return self.secrets[value["ref"]]
            with self._lock:
                if value["v"] in self._plain:
                    return self._plain[value["v"]]
            raise ExecutionError(f"{address} {list(path)}: no plaintext for this sensitive value")
        return {k: self._fill(v, address, for_send=for_send, path=path + (k,)) for k, v in value.items()}

    def _remember_plain(self, value: Any) -> None:
        """Index a sensitive plaintext by its HMAC (the plan carries HMACs only)."""
        if value is None:
            return
        with self._lock:
            self._plain[hmac_value(*self.hmac_key, value)["v"]] = value

    def _prepare(self, action: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """(what is sent, what is stored as applied_inputs)."""
        after = action.get("after") or {}
        address = action["address"]
        send = {k: self._fill(v, address, for_send=True, path=(k,)) for k, v in after.items()}
        applied = {k: self._fill(v, address, for_send=False, path=(k,)) for k, v in after.items()}
        return send, applied

    def _deadline(self, address: str, op: str) -> float:
        timeouts = (self.nodes.get(address, {}).get("lifecycle") or {}).get("timeouts") or {}
        iso = timeouts.get(op)
        seconds = _DEFAULT_TIMEOUT
        if iso:
            seconds = _iso_duration(iso)
        return time.monotonic() + seconds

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
        markers = self._markers(backend_id, address) if ownership else None
        precondition_retried = False

        def send() -> Done | Pending:
            return client.apply(backend_id, config, op=op, type_name=type_name, desired=desired,
                                identifier=identifier, step=step, prior=prior, ownership_tags=markers,
                                client_token=token)

        existing = None
        if op == "create" and self._idempotency(type_name) != "client_token":
            # A retried create is not deduplicated by the provider: look for the
            # object of the first attempt before sending it again (03 § Recover).
            def existing() -> Done | None:
                return self._existing_create(action, desired, token)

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
                    if not _intent_holds(desired, prior.get("observed"), fresh.get("properties") or {}):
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
                    found = self._existing_create(action, desired, token)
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
        while isinstance(result, Pending):
            self._journal_update(address, seq, {"status": "pending", "lro_token": result.lro_token,
                                                "outcome": {"identifier": result.identifier}})
            if time.monotonic() > deadline:
                raise ProviderError("Fatal", f"{address}: operation did not finish before its deadline",
                                    code="DeadlineExceeded")
            time.sleep(min(max(result.retry_after, 0.02), 2.0))
            token_ = result.lro_token
            result = self._attempts(
                action, outcome, seq, "poll", deadline,
                lambda token_=token_: client.poll(backend_id, config, type_name=type_name, lro_token=token_))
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
            if limiter is not None:
                limiter.acquire()
            with inflight if inflight is not None else _nullcontext():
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
            if error.refresh_credentials and not refreshed:
                # 10 § Expiry: refresh the phase's credentials, retry once.
                refreshed = True
                if self.refresh_credentials is not None:
                    self.refresh_credentials(kind, action["backend"], "apply")
                with self._lock:
                    self._stats["credential_refreshes"] += 1
            elif cls == "Throttled":
                if limiter is not None:
                    limiter.on_throttle(error.retry_after)
                with self._lock:
                    self._stats["throttled"] += 1
            elif not (cls in _RETRIED or (cls == "DependencyViolation" and op == "delete")
                      or self._consistency_retry(action, cls)):
                raise error
            attempt += 1
            if attempt >= self.max_attempts:
                raise ProviderError(cls, f"{error.message} (gave up after {attempt} attempts)", code=error.code,
                                    retry_after=error.retry_after) from None
            pause = error.retry_after if error.retry_after else random.uniform(
                0, min(self.retry_cap, self.retry_base * (2 ** attempt)))
            if cls == "Throttled" and limiter is not None:
                pause = 0.0  # the limiter holds the family back for retry_after
            if time.monotonic() + pause > deadline:
                raise ProviderError(cls, f"{error.message} (deadline reached after {attempt} attempts)",
                                    code=error.code) from None
            with self._lock:
                self._stats["retries"] += 1
            try:
                self._journal_update(address, seq, {"attempt": attempt})
            except Exception:  # noqa: BLE001 - poll of a closed entry: the counter is informative
                pass
            time.sleep(pause)
            if before_retry is not None and cls != "Throttled":
                found = before_retry()
                if found is not None:
                    return found

    # ------------------------------------------------------------------ reactions

    def _idempotency(self, type_name: str) -> str:
        return str((self._entry(type_name).get("ownership") or {}).get("idempotency") or "none")

    def _consistency_retry(self, action: Mapping[str, Any], error_class: str) -> bool:
        """EN-32: a property of the action declares a consistency pair with the
        type it references, that resource was created in this run within the
        pair's window, and the error class is one the pair retries."""
        node = self.nodes.get(action["address"]) or {}
        props = node.get("properties") or {}
        meta_by_path = self._entry(action["type"]).get("properties") or {}
        now = time.monotonic()
        for pointer, meta in meta_by_path.items():
            pair = (meta or {}).get("consistency")
            if not pair or error_class not in pair.get("retry", []):
                continue
            name = pointer.strip("/").split("/")[0]
            for target in _refs(props.get(name)):
                created = self._created_at.get(target)
                target_type = (self.nodes.get(target) or {}).get("type")
                if created is not None and target_type == pair.get("after") \
                        and now - created <= _iso_duration(pair.get("for", "PT1M")):
                    return True
        return False

    def _existing_create(self, action: Mapping[str, Any], desired: Mapping[str, Any] | None,
                         token: str) -> Done | None:
        """After AlreadyExists or a lost create response: identify the object; if it
        carries this stack's ownership markers it is ours (the first attempt
        created it) and the create is done; otherwise None."""
        backend_id = action["backend"]
        client, config = self._backend(backend_id)
        markers = self._markers(backend_id, action["address"])
        try:
            found = client.identify(backend_id, config, type_name=action["type"], mode="recover",
                                    desired=desired, client_token=token, ownership_tags=markers)
        except ProviderError:
            return None
        if "found" not in found:
            return None
        obs = self._observe_one(action, found["found"]["identifier"])
        if obs is None or not self._owned(action["type"], obs, markers):
            return None
        with self._lock:
            self._stats["identified_existing"] += 1
        return Done(obs["pid"], obs["identifier"], obs.get("properties") or {},
                    obs.get("sensitive_paths") or [], b"", obs.get("etag", ""))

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
        [slot] = client.observe(backend_id, config, [{"type": action["type"], "by_ids": [identifier]}])
        return slot["observations"][0] if slot["observations"] else None

    def _reobserve(self, action: Mapping[str, Any], identifier: Any) -> dict[str, Any] | None:
        return self._observe_one(action, identifier)

    def _observed(self, done: Done, previous: Mapping[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any]]:
        """(plaintext properties for late binding, properties to persist with sensitive ones HMACed)."""
        props = dict(done.properties) if done.properties is not None else dict(previous or {})
        sensitive = {p[0] for p in done.sensitive_paths if p}
        for key in sensitive:
            self._remember_plain(props.get(key))
        stored = {k: hmac_value(*self.hmac_key, v) if k in sensitive and v is not None else v
                  for k, v in props.items()}
        return props, stored

    def _set_result(self, address: str, props: Mapping[str, Any], sensitive: set[str]) -> None:
        with self._lock:
            self._results[address] = {"props": dict(props), "sensitive": set(sensitive)}

    def _row_data(self, action: Mapping[str, Any], *, done: Done, applied: Mapping[str, Any],
                  stored_observed: Mapping[str, Any], base: Mapping[str, Any] | None,
                  generation: int, substeps: Mapping[str, Any] | None = None) -> dict[str, Any]:
        address = action["address"]
        node = self.nodes.get(address, {})
        entry = self._entry(action["type"])
        tag_prop = ((entry.get("ownership") or {}).get("tag_property") or [None])[0]
        owned = set()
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
            "lifecycle": copy.deepcopy(node.get("lifecycle", data.get("lifecycle", {}))),
            "deps": sorted(_deps(node)) if node else data.get("deps", []),
            "origin": dict(node.get("origin") or data.get("origin") or {"file": "<state>", "line": 1}),
            "owned_tags": sorted(owned | set(data.get("owned_tags") or [])),
            "generation": generation,
            "row_schema": 1,
        })
        if done.etag:
            data["observed_etag"] = done.etag
        if done.private:
            data["private"] = base64.b64encode(done.private).decode()
        replace_on = (node.get("lifecycle") or {}).get("replace_on")
        if replace_on:
            data["replace_on_hash"] = digest(self._fill(replace_on, address, for_send=False))
        if substeps is not None:
            data["substeps"] = dict(substeps)
        for transient in ("replacing", "move", "tombstone", "applied_unknown"):
            data.pop(transient, None)
        return data

    def _composite_steps(self, entry: Mapping[str, Any], send: Mapping[str, Any]) -> list[str]:
        """Steps after `create`, in registry order, whose covered properties are set."""
        steps = []
        for step in (entry.get("composite") or {}).get("steps", []):
            if step.get("op") == "create" or step["name"] == "tags":
                continue  # tags: the provider tags within the create (05 § apply)
            covered = {c[0] if isinstance(c, list) else str(c).strip("/").split("/")[0]
                       for c in step.get("covers", [])}
            if any(send.get(c) is not None for c in covered):
                steps.append(step["name"])
        return steps

    def _create(self, action: Mapping[str, Any], outcome: ActionOutcome, *, base: Mapping[str, Any] | None,
                generation: int) -> tuple[Done, dict[str, Any]]:
        """Create an object (and its composite steps); returns (done, row data)."""
        address = action["address"]
        entry = self._entry(action["type"])
        send, applied = self._prepare(action)
        seq = self._journal(address, "create", "create" if entry.get("composite") else "", {
            "inputs_hash": digest(applied), "client_token": self._client_token(address, "create"),
            **({"replace": dict(action["replace"])} if action.get("replace") else {}),
        })
        done = self._call(action, outcome, seq, op="create", desired=send)
        props, stored = self._observed(done, None)
        substeps = None
        if entry.get("composite"):
            substeps = {"create": {"status": "done", "at": _iso()}}
            etag = done.etag
            for step in self._composite_steps(entry, send):
                step_seq = self._journal(address, "step", step, {"inputs_hash": digest(applied)})
                step_done = self._call(action, outcome, step_seq, op="update", desired=send,
                                       identifier=done.identifier, step=step,
                                       prior={"applied": applied, "observed": stored, "etag": etag})
                props, stored = self._observed(step_done, props)
                etag = step_done.etag or etag
                substeps[step] = {"status": "done", "at": _iso()}
                self._journal_update(address, step_seq, {"status": "done"})
            done = dataclasses.replace(done, etag=etag)
        sensitive = {p[0] for p in done.sensitive_paths if p}
        self._set_result(address, props, sensitive)
        with self._lock:
            self._created_at[address] = time.monotonic()
        data = self._row_data(action, done=done, applied=applied, stored_observed=stored, base=base,
                              generation=generation, substeps=substeps)
        self._journal_update(address, seq, {"status": "done", "outcome": {"identifier": done.identifier}})
        return done, data

    # ------------------------------------------------------------------ action kinds

    def _do_create(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        address = action["address"]
        existing = self._row(address)
        if existing is not None and existing.data.get("status") in _LIVE:
            raise ExecutionError(f"create of {address}, which already has a live row")
        self._put(address, {"type": action["type"], "backend": action["backend"], "status": "creating",
                            "origin": dict(action.get("origin") or {}), "generation": 0,
                            **({"aliases": existing.data.get("aliases", [])} if existing else {})})
        try:
            _, data = self._create(action, outcome, base=None, generation=0)
        except ProviderError:
            row = self._row(address)
            if row is not None and row.data.get("status") == "creating":
                self.store.delete_resource(self.stack, address, row.row_version, self._fence(address))
                with self._lock:
                    self._rows.pop(address, None)
            raise
        self._put(address, data)

    def _update(self, action: Mapping[str, Any], outcome: ActionOutcome, op_name: str) -> None:
        address = action["address"]
        row = self._row(address)
        if row is None:
            raise ExecutionError(f"{op_name} of {address}, which has no row")
        entry = self._entry(action["type"])
        send, applied = self._prepare(action)
        observed_now, etag_now = self._now(row)
        prior = {"applied": row.data.get("applied_inputs") or {}, "observed": observed_now, "etag": etag_now}
        steps = list(action.get("steps") or []) if entry.get("composite") else [""]
        props = dict(observed_now)
        stored = dict(props)
        done: Done | None = None
        substeps = dict(row.data.get("substeps") or {}) if entry.get("composite") else None
        for step in steps:
            seq = self._journal(address, "step" if step else "update", step,
                                {"inputs_hash": digest(applied), "prior_row_version": row.row_version})
            done = self._call(action, outcome, seq, op="update", desired=send, identifier=row.data.get("identifier"),
                              step=step, prior=prior)
            props, stored = self._observed(done, props)
            prior = {**prior, "observed": stored, "etag": done.etag or prior["etag"]}
            if substeps is not None and step:
                substeps[step] = {"status": "done", "at": _iso()}
            self._journal_update(address, seq, {"status": "done"})
        if done is None:  # composite with nothing to run: state only
            done = Done(row.data.get("pid", ""), row.data.get("identifier"), None)
        self._set_result(address, props, {p[0] for p in done.sensitive_paths if p})
        data = self._row_data(action, done=done, applied=applied, stored_observed=stored, base=row.data,
                              generation=int(row.data.get("generation", 0)), substeps=substeps)
        self._put(address, data)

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
        self._put(address, data)
        self._journal_update(address, seq, {"status": "done"})

    def _tombstone(self, address: str, reason: str, extra: Mapping[str, Any] | None = None) -> None:
        row = self._row(address)
        data = dict(row.data)
        data["status"] = "gone"
        data["tombstone"] = {"at": _iso(), "run": self.run_id, "reason": reason, **dict(extra or {})}
        for transient in ("replacing", "move"):
            data.pop(transient, None)
        self._put(address, data)

    def _delete_object(self, action: Mapping[str, Any], outcome: ActionOutcome, seq: int, identifier: Any) -> None:
        try:
            self._call(action, outcome, seq, op="delete", identifier=identifier, ownership=False)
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
            seq = self._journal(address, "delete", "", {"pid_expected": action["pid"], "drift_child": True})
            self._delete_object(action, outcome, seq, child["identifier"])
            self._journal_update(address, seq, {"status": "done"})
            return
        if row is None:
            raise ExecutionError(f"delete of {address}, which has no row")
        if action.get("reason") == "deposed":
            deposed = [d for d in row.data.get("deposed") or [] if d.get("pid") == action.get("pid")]
            if not deposed:
                return  # already gone
            seq = self._journal(address, "delete", "", {"pid_expected": action.get("pid"), "deposed": True})
            self._delete_object(action, outcome, seq, deposed[0].get("identifier"))
            data = dict(self._row(address).data)
            data["deposed"] = [d for d in data.get("deposed") or [] if d.get("pid") != action.get("pid")]
            self._put(address, data)
            self._journal_update(address, seq, {"status": "done"})
            return
        seq = self._journal(address, "delete", "", {"pid_expected": row.data.get("pid"),
                                                     "prior_row_version": row.row_version})
        self._put(address, {**row.data, "status": "deleting"})
        try:
            self._delete_object(action, outcome, seq, row.data.get("identifier"))
        except ProviderError:
            self._put(address, {**self._row(address).data, "status": "live"})
            raise
        self._tombstone(address, "deleted")
        self._journal_update(address, seq, {"status": "done"})
        with self._lock:
            self._results.pop(address, None)

    def _tags_only_update(self, action: Mapping[str, Any], outcome: ActionOutcome, seq: int, row: Row,
                          tags: dict[str, str]) -> Done:
        """Change only the tags of an object (release, move): the current state is
        sent back as desired so nothing else changes (write-only properties are
        left out of `prior.applied`, so they are not reset)."""
        entry = self._entry(row.data["type"])
        tag_prop = ((entry.get("ownership") or {}).get("tag_property") or [None])[0]
        observed_now, etag_now = self._now(row)
        observed = {k: v for k, v in observed_now.items()
                    if not (isinstance(v, Mapping) and v.get("$t") in ("hmac", "enc"))}
        fmt = (entry.get("ownership") or {}).get("tag_format")
        observed[tag_prop] = ([{"Key": k, "Value": v} for k, v in sorted(tags.items())]
                              if fmt == "list_kv" else dict(tags))
        prior_applied = {k: v for k, v in observed.items() if k != tag_prop}
        prior_applied[tag_prop] = (row.data.get("applied_inputs") or {}).get(tag_prop)
        step = "tags" if entry.get("composite") else ""
        return self._call({**action, "type": row.data["type"], "backend": row.data["backend"]}, outcome, seq,
                          op="update", desired=observed, identifier=row.data.get("identifier"), step=step,
                          prior={"applied": prior_applied, "observed": observed_now, "etag": etag_now},
                          ownership=False)

    def _now(self, row: Row) -> tuple[dict[str, Any], str]:
        """(observed properties, etag) the plan saw for this row's object."""
        obs = self.observations.get(row.address)
        if obs is not None and not obs.get("absent") and obs.get("pid") in (None, row.data.get("pid")):
            return dict(obs.get("properties") or {}), obs.get("etag", "")
        return dict(row.data.get("observed") or {}), row.data.get("observed_etag", "")

    def _current_tags(self, row: Row) -> dict[str, str]:
        entry = self._entry(row.data["type"])
        tag_prop = ((entry.get("ownership") or {}).get("tag_property") or [None])[0]
        raw = self._now(row)[0].get(tag_prop) or (row.data.get("applied_inputs") or {}).get(tag_prop)
        if isinstance(raw, list):
            return {t["Key"]: t["Value"] for t in raw}
        return dict(raw or {})

    def _do_release(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        """retain_on_delete: remove the ownership markers, tombstone `released` (03)."""
        address = action["address"]
        row = self._row(address)
        seq = self._journal(address, "release", "", {"pid_expected": row.data.get("pid")})
        entry = self._entry(row.data["type"])
        if (entry.get("ownership") or {}).get("tag_property"):
            markers = set(self._markers(row.data["backend"], address))
            tags = {k: v for k, v in self._current_tags(row).items() if k not in markers}
            self._tags_only_update(action, outcome, seq, row, tags)
        self._tombstone(address, "released")
        self._journal_update(address, seq, {"status": "done"})

    def _do_replace_create(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        address = action["address"]
        replace = action["replace"]
        row = self._row(address)
        if replace["mode"] == "cbd":
            base = dict(row.data)
            self._put(address, {**base, "replacing": {"mode": "cbd", "generation": replace["generation"],
                                                       "run_id": self.run_id}})
            done, data = self._create(action, outcome, base=self._row(address).data, generation=replace["generation"])
            old = {"pid": base.get("pid"), "identifier": base.get("identifier"), "since_run": self.run_id,
                   "status": "live"}
            if base.get("private"):
                old["private"] = base["private"]
            data["deposed"] = [*(base.get("deposed") or []), old]
            self._put(address, data)
        else:  # dbr: the old object is already deleted (replace.delete ran first)
            _, data = self._create(action, outcome, base=row.data if row else None,
                                   generation=replace["generation"])
            self._put(address, data)

    def _do_replace_delete(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        address = action["address"]
        replace = action["replace"]
        row = self._row(address)
        if replace["mode"] == "cbd":
            old = [d for d in row.data.get("deposed") or [] if d.get("pid") == replace["old_pid"]]
            if not old:
                return
            seq = self._journal(address, "delete", "", {"pid_expected": replace["old_pid"],
                                                         "replace": dict(replace)})
            data = dict(row.data)
            data["deposed"] = [{**d, "status": "deleting"} if d.get("pid") == replace["old_pid"] else d
                               for d in data.get("deposed") or []]
            self._put(address, data)
            self._delete_object(action, outcome, seq, old[0].get("identifier"))
            data = dict(self._row(address).data)
            data["deposed"] = [d for d in data.get("deposed") or [] if d.get("pid") != replace["old_pid"]]
            self._put(address, data)
            self._journal_update(address, seq, {"status": "done"})
        else:
            seq = self._journal(address, "delete", "", {"pid_expected": replace["old_pid"],
                                                         "replace": dict(replace)})
            self._put(address, {**row.data, "replacing": {"mode": "dbr", "generation": replace["generation"],
                                                           "run_id": self.run_id, "seq": seq}})
            self._delete_object(action, outcome, seq, row.data.get("identifier"))
            data = dict(self._row(address).data)
            data.update({"pid": None, "status": "creating", "generation": replace["generation"]})
            self._put(address, data)
            self._journal_update(address, seq, {"status": "done"})

    def _do_move(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        """Move within the stack (14 § Move protocol X1–X6)."""
        src = action["from"]
        if src["stack"] != self.stack:
            raise ExecutionError("moves between stacks are not implemented yet (step 15)")
        dest = action["address"]
        source = self._row(src["address"])
        if source is None or source.data.get("status") not in _LIVE:
            raise ExecutionError(f"move source {src['address']} is not live")
        backend_id = source.data["backend"]
        before = self._markers(backend_id, src["address"])
        after_markers = self._markers(backend_id, dest)
        seq = self._journal(dest, "move", "", {
            "from": {"stack": self.stack, "address": src["address"], "row_version": source.row_version},
            "to": {"stack": self.stack, "address": dest}, "pid": source.data.get("pid"),
            "markers_before": before, "markers_after": after_markers,
        })  # X1
        self._put(src["address"], {**source.data, "status": "moving",
                                   "move": {"to_stack": self.stack, "to_address": dest,
                                            "run_id": self.run_id, "seq": seq}})  # X2
        source = self._row(src["address"])
        entry = self._entry(source.data["type"])
        applied = dict(source.data.get("applied_inputs") or {})
        tag_prop = ((entry.get("ownership") or {}).get("tag_property") or [None])[0]
        if tag_prop:  # X3: rewrite the markers
            tags = {**{k: v for k, v in self._current_tags(source).items() if k not in before}, **after_markers}
            done = self._tags_only_update({**action, "address": dest}, outcome, seq, source, tags)
            props, stored = self._observed(done, source.data.get("observed"))
            applied_tags = applied.get(tag_prop)
            if isinstance(applied_tags, list):
                kept = [t for t in applied_tags if t["Key"] not in before]
                applied[tag_prop] = kept + [{"Key": k, "Value": v} for k, v in sorted(after_markers.items())]
        else:
            stored = dict(source.data.get("observed") or {})
            props = stored
        dest_data = {**source.data, "status": "live", "applied_inputs": applied, "applied_hash": digest(applied),
                     "observed": stored,
                     "aliases": [*(source.data.get("aliases") or []), f"{self.stack}//{src['address']}"]}
        dest_data.pop("move", None)
        existing = self._row(dest)
        if existing is not None and existing.data.get("status") != "gone":
            raise ExecutionError(f"move destination {dest} already has a live row")
        self._put(dest, dest_data)  # X4
        self._set_result(dest, props, set())
        self._tombstone(src["address"], "moved", {"to": {"stack": self.stack, "address": dest}})  # X5
        self._journal_update(dest, seq, {"status": "done"})  # X6

    def _do_await_move(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        return None  # 14: no call, never a delete

    def _do_adopt(self, action: Mapping[str, Any], outcome: ActionOutcome) -> None:
        """01 § Adopt: import the object, then one update sends the desired
        state with this stack's markers (overwriting a previous owner's: the
        planner allowed it only with ``takeover``). ``applied_inputs`` is what
        that update sent, as for a create: properties the program leaves out
        are not managed."""
        address = action["address"]
        node = self.nodes[address]
        client, config = self._backend(action["backend"])
        identifier = (node.get("adopt") or {}).get("identifier")
        intent: dict[str, Any] = {"identifier": identifier}
        previous = self._previous_owner(action)
        if previous:
            intent["takeover"] = {"previous_owner": previous}
        seq = self._journal(address, "adopt", "", intent)
        outcome.calls += 1
        imported = client.import_(action["backend"], config, type_name=action["type"], identifier=identifier)
        send, applied = self._prepare(action)
        done = self._call(action, outcome, seq, op="update", desired=send, identifier=imported["identifier"],
                          prior={"applied": {}, "observed": imported["properties"], "etag": imported.get("etag", "")})
        props, stored = self._observed(done, imported["properties"])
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


def _deps(node: Mapping[str, Any]) -> set[str]:
    out: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, Mapping):
            if value.get("$t") == "ref":
                out.add(value["address"])
            elif value.get("$t") != "lit":
                for sub in value.values():
                    walk(sub)
        elif isinstance(value, list):
            for sub in value:
                walk(sub)

    walk(node.get("properties", {}))
    walk((node.get("lifecycle") or {}).get("replace_on", []))
    out |= set((node.get("lifecycle") or {}).get("depends_on", []))
    out.discard(node.get("address"))
    return out


def _refs(value: Any) -> set[str]:
    """Addresses referenced by an IR value."""
    out: set[str] = set()
    if isinstance(value, Mapping):
        if value.get("$t") == "ref":
            out.add(value["address"])
        elif value.get("$t") != "lit":
            for sub in value.values():
                out |= _refs(sub)
    elif isinstance(value, list):
        for sub in value:
            out |= _refs(sub)
    return out


def _tag_map(value: Any) -> dict[str, Any] | None:
    if isinstance(value, list) and all(isinstance(t, Mapping) and "Key" in t for t in value):
        return {t["Key"]: t.get("Value") for t in value}
    return dict(value) if isinstance(value, Mapping) else None


def _intent_holds(desired: Mapping[str, Any] | None, planned: Mapping[str, Any] | None,
                  fresh: Mapping[str, Any]) -> bool:
    """05 § PreconditionFailed: the plan's intent still holds if nothing the
    action sends changed since the plan's observation. Maps (tags) are compared
    on the keys the action sends only, so a foreign tag added meanwhile does
    not stop the action."""
    planned = planned or {}
    for key, want in (desired or {}).items():
        before, now = planned.get(key), fresh.get(key)
        want_map = _tag_map(want)
        if want_map is not None and (_tag_map(before) is not None or _tag_map(now) is not None):
            before_map, now_map = _tag_map(before) or {}, _tag_map(now) or {}
            if any(before_map.get(k) != now_map.get(k) for k in want_map):
                return False
        elif before != now:
            return False
    return True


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

