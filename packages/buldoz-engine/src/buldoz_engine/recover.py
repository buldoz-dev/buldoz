"""Recover (03 § Recover, 14 § Recover; docs/plan/step9-recover.md).

``recover(store=…, stack=…, …)`` takes exclusive leases on the subtrees,
then resolves every open journal entry under them, oldest first, and every
row left in a transitional state without an open entry:

- create: find the object (LRO token, ``pid_expected``, journaled
  identifier, ownership markers, ``client_token``, natural key — the
  backend's ``identify`` in recover mode). Found → the row is written from an
  observation (``live``; ``partial`` for a composite with steps left;
  ``tainted`` when a generated secret was lost: no sink holds this pid and
  generation). Not found → ``abandoned``, the transitional row is undone, and
  for non-idempotent creates the orphan suspects (``unowned_since``) are
  reported, never deleted. A replace's create excludes the old pid;
  ``Ambiguous`` → nothing is changed and the stack stays blocked.
- update / step: observed matches the journaled inputs on the paths the call
  covers → done (row updated); otherwise ``abandoned`` (the next plan redoes
  it; steps are idempotent).
- delete: absent → done (tombstone, deposed entry dropped, DBR row undone);
  present → ``abandoned``, the row (or deposed object) back to ``live``.
- sink: the secret's tags carry this pid and generation → done; otherwise
  the value is lost → the row is ``tainted``.
- move (within the stack or between stacks of the store): the object's
  markers decide roll back / roll forward. A ``moving`` source row is
  recovered from either stack (the destination's open entry, or the row's
  ``move.run_id``/``seq``); both stacks' leases are taken first, in order.

Recover **never calls apply** (EN-27): it observes, polls, identifies and
fixes state. Runs whose entries it closed are marked ``interrupted``.

Not observable types (19 § Not observable resources: a project type
without ``read``) cannot be verified, so they are never read here:

- an interrupted create or update → the entry ``abandoned``, the row kept
  ``tainted`` with ``taint_reason: "action interrupted"`` (a create's row
  takes the intent's inputs as applied: the delete half of the next plan's
  replace gets them as its ``prior``); the next plan shows the replace,
  delete first;
- an interrupted delete → ``abandoned``, the row (or deposed object) back to
  its status before the delete: the next plan deletes again (deletes are
  idempotent) — unless the row itself proves the delete finished (its
  tombstone, or the transitional row written after it);
- a ``deleting`` row without an open entry → back to its prior status.
"""

from __future__ import annotations

import base64
import datetime as _dt
import os
import socket
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from buldoz_core import digest
from buldoz_core.registry import Bundle
from buldoz_store.api import JOURNAL_TERMINAL, Lease, NotFound, Row, Store, covers

from .backend import BackendClient, Done, Pending, ProviderError
from .crypto import enc_fields, reencrypt
from .execute import _iso, create_inputs, new_run_id, observe_lag
from .execute import generated_secrets as _generated_secrets
from .knowledge import mask_echoes
from .markers import marker_tags
from .moves import acquire_ordered, moved_dest_row, rewrite_tag_list
from .observe import not_observable, not_observable_observation
from .sensitive import carry_enc, registry_sensitive, scrub
from .suspects import perpetual_diff_suspects

__all__ = ["RecoverBlocked", "RecoverReport", "recover"]


class RecoverBlocked(RuntimeError):
    """Recover found something it must not guess (``Ambiguous``): the stack stays blocked."""


@dataclass
class RecoverReport:
    run_id: str
    status: str = "finished"  # finished | blocked
    entries: list[dict[str, Any]] = field(default_factory=list)  # {run_id, seq, address, op, resolution, detail}
    rows: list[dict[str, Any]] = field(default_factory=list)  # transitional rows fixed without an entry
    orphan_suspects: list[dict[str, Any]] = field(default_factory=list)
    ambiguous: list[dict[str, Any]] = field(default_factory=list)
    interrupted_runs: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"run_id": self.run_id, "status": self.status, "entries": self.entries, "rows": self.rows,
                "orphan_suspects": self.orphan_suspects, "ambiguous": self.ambiguous,
                "interrupted_runs": self.interrupted_runs}


def recover(
    *,
    store: Store,
    stack: str,
    clients: Mapping[str, BackendClient],
    backends: Mapping[str, Mapping[str, Any]],
    registries: Mapping[str, Bundle],
    store_id: str,
    codecs: Mapping[str, Mapping[str, Any]] | None = None,
    hmac_key: tuple[str, bytes] = ("plan", b"buldoz-plan-hmac"),
    subtrees: Sequence[str] = ("",),
    settings: Mapping[str, Any] | None = None,
) -> RecoverReport:
    return _Recover(store=store, stack=stack, clients=clients, backends=backends, registries=registries,
                    store_id=store_id, codecs=codecs or {}, hmac_key=hmac_key, settings=dict(settings or {})
                    ).run(list(subtrees))


class _Recover:
    def __init__(self, *, store: Store, stack: str, clients: Mapping[str, BackendClient],
                 backends: Mapping[str, Mapping[str, Any]], registries: Mapping[str, Bundle], store_id: str,
                 codecs: Mapping[str, Mapping[str, Any]], hmac_key: tuple[str, bytes], settings: dict[str, Any]):
        self.store = store
        self.stack = stack
        self.clients = clients
        self.backends = backends
        self.registries = registries
        self.store_id = store_id
        self.codecs = codecs
        self.hmac_key = hmac_key
        self.keys = settings.get("_keys")  # 15: re-encrypting a moved row's encrypted fields
        self.lease_ttl = float(settings.get("lease_ttl", 60.0))
        self.lock_timeout = float(settings.get("lock_timeout", 300.0))
        self.poll_timeout = float(settings.get("recover_poll_timeout", 300.0))
        # 14 § Recover: marker reads repeated until two agree, within the
        # type's consistency window (registry `consistency`, default 30 s).
        self.read_pause = float(settings.get("recover_read_pause", 0.05))
        self.orphan_slack = float(settings.get("orphan_window_slack", 5.0))
        self.run_id = new_run_id()
        self.report = RecoverReport(self.run_id)
        self.leases: list[Lease] = []
        self._rows: dict[str, Row] = {}
        self._foreign: dict[tuple[str, str], Row] = {}  # rows of other stacks a move touches (14)
        self._moves_done: set[tuple[str, int]] = set()

    # ------------------------------------------------------------------ driver

    def run(self, subtrees: list[str]) -> RecoverReport:
        self.store.begin_run({
            "run_id": self.run_id, "stack": self.stack, "kind": "recover", "status": "running",
            "plan_hash": "", "subtrees": sorted(set(subtrees)), "started_at": _iso(),
            "actor": {"host": socket.gethostname(), "pid": os.getpid(), "engine": "buldoz-engine (python)"},
        })
        status = "failed"
        try:
            self._acquire_all(sorted(set(subtrees)))
            for row in self.store.list_resources(self.stack, include_gone=True):
                self._rows[row.address] = row
            seen: set[tuple[str, int]] = set()
            entries = []
            for subtree in sorted(set(subtrees)):
                for entry in self.store.open_journal(self.stack, subtree):
                    key = (entry["run_id"], entry["seq"])
                    if key not in seen:
                        seen.add(key)
                        entries.append(entry)
            entries.sort(key=lambda e: (e["run_id"], e["seq"]))
            runs: set[str] = set()
            for entry in entries:
                if entry["run_id"] == self.run_id:
                    continue
                runs.add(entry["run_id"])
                current, _ = self.store.get_journal(entry["run_id"], entry["seq"])
                if current.get("status") in JOURNAL_TERMINAL:
                    continue  # closed along with an earlier entry (a create's sinks)
                self._entry(current)
            touched = {e["address"] for e in entries}
            for address, row in sorted(self._rows.items()):
                if address in touched or not any(covers(s, address) for s in subtrees):
                    continue
                self._orphan_row(row)
            for run_id in sorted(runs):
                try:
                    run = self.store.get_run(run_id)
                except NotFound:
                    continue
                if run.get("status") in ("running", "interrupted"):
                    if run.get("status") == "running":
                        self.store.end_run(run_id, "interrupted", {"recovered_by": self.run_id})
                    self.report.interrupted_runs.append(run_id)
            status = "blocked" if self.report.ambiguous else "finished"
            self.report.status = status
            return self.report
        finally:
            for lease in self.leases:
                try:
                    self.store.release(lease)
                except Exception:  # noqa: BLE001 - expired: nothing to release
                    pass
            try:
                self.store.end_run(self.run_id, status, {"report": self.report.to_dict()})
            except Exception:  # noqa: BLE001 - audit only
                pass

    def _acquire_all(self, subtrees: list[str]) -> None:
        """Exclusive leases on the subtrees plus the other-stack addresses the
        unfinished moves under them need (14 § Locking): acquired as one sorted
        set, released and retried on conflict (a crashed run's lease is taken
        over once expired, 04 § Leases). A move discovered once the leases are
        held whose lease is missing → release all, re-acquire the full set."""
        holder = {"run_id": self.run_id, "host": socket.gethostname(), "pid": os.getpid()}
        deadline = time.monotonic() + self.lock_timeout
        foreign: set[tuple[str, str]] = set(self._move_wants(subtrees))
        while True:
            wants = [(self.stack, s) for s in subtrees] + sorted(foreign)
            self.leases, _ = acquire_ordered(self.store, wants, holder, ttl=self.lease_ttl,
                                             lock_timeout=max(deadline - time.monotonic(), 0.0))
            late = set(self._move_wants(subtrees)) - foreign
            if not late:
                return
            for lease in self.leases:
                try:
                    self.store.release(lease)
                except Exception:  # noqa: BLE001 - expired: nothing to release
                    pass
            self.leases = []
            foreign |= late

    def _move_wants(self, subtrees: list[str]) -> list[tuple[str, str]]:
        """(stack, address) of the other stacks that unfinished moves under
        ``subtrees`` write: move sources of open entries here, destinations
        of rows of this stack marked ``moving``."""
        out = []
        for subtree in subtrees:
            for entry in self.store.open_journal(self.stack, subtree):
                src = (entry.get("intent") or {}).get("from") or {}
                if entry.get("op") == "move" and src.get("stack") not in (None, self.stack):
                    out.append((src["stack"], src["address"]))
        for row in self.store.list_resources(self.stack):
            move = row.data.get("move") or {}
            if row.data.get("status") == "moving" and any(covers(s, row.address) for s in subtrees) \
                    and move.get("to_stack") not in (None, self.stack):
                out.append((move["to_stack"], move["to_address"]))
        return out

    # ------------------------------------------------------------------ helpers

    def _fence(self, address: str, stack: str | None = None) -> int:
        stack = stack or self.stack
        matching = [lease for lease in self.leases if lease.stack == stack and covers(lease.subtree, address)]
        if not matching:
            raise RecoverBlocked(f"no lease of this recover covers {stack}/{address}")
        return max(matching, key=lambda lease: len(lease.subtree)).fence

    def _row_at(self, stack: str, address: str) -> Row | None:
        if stack == self.stack:
            return self._rows.get(address)
        if (stack, address) not in self._foreign:
            try:
                self._foreign[(stack, address)] = self.store.get_resource(stack, address)
            except NotFound:
                return None
        return self._foreign[(stack, address)]

    def _put_at(self, stack: str, address: str, data: dict[str, Any]) -> None:
        if stack == self.stack:
            self._put(address, data)
            return
        current = self._row_at(stack, address)
        self._foreign[(stack, address)] = self.store.put_resource(
            stack, address, data, current.row_version if current else None, self._fence(address, stack))

    def _put(self, address: str, data: dict[str, Any]) -> None:
        current = self._rows.get(address)
        self._rows[address] = self.store.put_resource(
            self.stack, address, data, current.row_version if current else None, self._fence(address))

    def _drop(self, address: str) -> None:
        current = self._rows.pop(address, None)
        if current is not None:
            self.store.delete_resource(self.stack, address, current.row_version, self._fence(address))

    def _close(self, entry: Mapping[str, Any], resolution: str, detail: str = "", **patch: Any) -> None:
        _, version = self.store.get_journal(entry["run_id"], entry["seq"])
        self.store.update_journal(entry["run_id"], entry["seq"],
                                  {"status": resolution, "updated_at": _iso(), "recovered_by": self.run_id,
                                   **patch}, version, self._fence(entry["address"], entry.get("stack")),
                                  writer_run=self.run_id)
        self.report.entries.append({"run_id": entry["run_id"], "seq": entry["seq"], "address": entry["address"],
                                    "op": entry["op"], "step": entry.get("step", ""), "resolution": resolution,
                                    "detail": detail})

    def _type_entry(self, type_name: str) -> Mapping[str, Any]:
        return self.registries[type_name.split(":", 1)[0]].entry(type_name)

    def _not_observable(self, type_name: str | None) -> bool:
        if not type_name:
            return False
        try:
            return not_observable(self._type_entry(type_name))
        except Exception:  # noqa: BLE001 - an unknown namespace: read as usual
            return False

    def _taint_interrupted(self, entry: Mapping[str, Any], row: Row) -> None:
        """19 § Not observable resources: an interrupted create or update
        cannot be verified nor safely sent again — the row is kept
        ``tainted`` (``action interrupted``), the next plan replaces it
        (delete first). Nothing is re-run here."""
        data = {k: v for k, v in row.data.items() if k not in ("replacing", "tombstone")}
        intent = entry.get("intent") or {}
        if entry["op"] == "create" and row.data.get("status") == "creating":
            # what the delete half of the replace needs to tear it down (its prior)
            inputs = dict(intent.get("inputs") or {})
            data.update({"applied_inputs": inputs, "applied_hash": digest(inputs)})
            data.setdefault("origin", {"file": "<state>", "line": 1})
        data.update({"status": "tainted", "taint_reason": "action interrupted"})
        self._put(entry["address"], data)
        self._close(entry, "abandoned", f"{entry['op']} interrupted on a type that cannot be read (19): row "
                                        "tainted, the next plan replaces it")

    def _client(self, backend_id: str) -> tuple[BackendClient, Mapping[str, Any], str]:
        spec = self.backends.get(backend_id)
        if spec is None:
            raise RecoverBlocked(f"backend {backend_id} is not configured (needed to recover its resources)")
        return self.clients[spec["kind"]], spec.get("config", {}), backend_id

    def _markers(self, backend_id: str, address: str) -> dict[str, str]:
        return marker_tags(self.codecs.get(backend_id), self.store_id, self.stack, address)

    def _observe(self, type_name: str, backend_id: str, identifier: Any) -> dict[str, Any] | None:
        if identifier is None:
            return None
        client, config, _ = self._client(backend_id)
        [slot] = client.observe(backend_id, config, [{"type": type_name, "by_ids": [identifier]}])
        return slot["observations"][0] if slot["observations"] else None

    def _stored(self, obs: Mapping[str, Any], previous: Mapping[str, Any] | None = None,
                applied: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Observed properties to persist; generated secrets (``enc``) of
        ``previous`` are carried over: they are never read back (03, 15).
        Sensitive values are hidden at their full path (◆ DX audit E1)."""
        marks = list(obs.get("sensitive_paths") or [])
        try:
            marks += registry_sensitive(self._type_entry(obs["type"])) if obs.get("type") else []
        except Exception:  # noqa: BLE001 - unknown namespace: the provider's marks only
            pass
        props = scrub(obs.get("properties") or {}, marks, self.hmac_key)
        return mask_echoes(carry_enc(props, previous), applied, self.hmac_key)

    def _poll(self, entry: Mapping[str, Any], type_name: str, backend_id: str) -> Done | None:
        """``pending`` entry: poll the journaled LRO token until it finishes.
        None when the token is rejected (fall back to the intent rules)."""
        token = entry.get("lro_token")
        if not token:
            return None
        client, config, _ = self._client(backend_id)
        deadline = time.monotonic() + self.poll_timeout
        while True:
            try:
                result = client.poll(backend_id, config, type_name=type_name, lro_token=token)
            except ProviderError:
                return None
            if isinstance(result, Done):
                return result
            assert isinstance(result, Pending)
            if time.monotonic() > deadline:
                return None
            time.sleep(min(max(result.retry_after, 0.02), 1.0))

    # ------------------------------------------------------------------ entries

    def _entry(self, entry: Mapping[str, Any]) -> None:
        op = entry["op"]
        if op == "create":
            self._create(entry)
        elif op in ("update", "step"):
            self._update(entry)
        elif op == "delete":
            self._delete(entry)
        elif op == "sink":
            self._sink_alone(entry)
        elif op == "move":
            self._move(entry)
        elif op == "release":
            self._release(entry)
        else:  # adopt, tag/untag: re-planned from the cloud's state
            self._close(entry, "abandoned", f"{op}: the next plan redoes it")

    def _create(self, entry: Mapping[str, Any]) -> None:
        address = entry["address"]
        intent = entry.get("intent") or {}
        replace = intent.get("replace") or {}
        row = self._rows.get(address)
        if row is None or (row.data.get("status") != "creating" and not row.data.get("replacing")):
            # The transitional row is written before the call: without it nothing was sent.
            self._close(entry, "abandoned", "no transitional row: nothing was sent")
            return
        type_name, backend_id = row.data["type"], row.data["backend"]
        if self._not_observable(type_name):
            self._taint_interrupted(entry, row)
            return
        type_entry = self._type_entry(type_name)
        markers = self._markers(backend_id, address) if (type_entry.get("ownership") or {}).get("tag_property") \
            else {}
        identifier = None
        done = self._poll(entry, type_name, backend_id) if entry.get("status") == "pending" else None
        if done is not None:
            identifier = done.identifier
        else:
            client, config, _ = self._client(backend_id)
            hint = (entry.get("outcome") or {}).get("identifier")
            # the objects that still exist next to the new one (a CBD's old one,
            # deposed ones) carry the same markers: never what this create made.
            # Not a DBR's old pid nor a recreate's: deleted, a derived identity
            # gives the new object that same pid.
            old = replace.get("old_pid") if replace.get("mode", "cbd") == "cbd" else None
            exclude = sorted({p for p in [old, *(d.get("pid") for d in row.data.get("deposed") or [])] if p})
            # A type whose lists lag (registry observe.lag) may not show what the
            # create made yet: nothing found is asked again until that long after
            # the entry started (EN-44), never "abandoned" too early.
            lag = observe_lag(type_entry)
            give_up = _epoch(entry.get("started_at")) + lag if lag else 0.0
            pause = self.read_pause
            while True:
                try:
                    found = client.identify(backend_id, config, type_name=type_name, mode="recover",
                                            desired=intent.get("inputs") or {},
                                            client_token=intent.get("client_token", ""), ownership_tags=markers,
                                            pid_expected=intent.get("pid_expected", ""), identifier_hint=hint,
                                            exclude_pids=exclude)
                except ProviderError as exc:
                    if exc.error_class == "Forbidden":
                        raise _recover_forbidden(exc, address, type_name) from None
                    raise
                if "found" in found or "ambiguous" in found or time.time() >= give_up:
                    break
                time.sleep(max(0.0, min(pause, give_up - time.time())))
                pause = min(pause * 2, 5.0)
            if "ambiguous" in found:
                self.report.ambiguous.append({"address": address, "run_id": entry["run_id"], "seq": entry["seq"],
                                              "candidates": found["ambiguous"]})
                return  # never guessed: the entry stays open, the stack blocked
            if "found" in found:
                identifier = found["found"]["identifier"]
        obs = self._observe(type_name, backend_id, identifier) if identifier is not None else None
        if obs is not None and done is None and not self._proven_ours(entry, type_name, backend_id, type_entry, obs, markers):
            obs = None  # a namesake (natural key): another owner's, never adopted as ours
        if obs is None:
            self._create_not_found(entry, row, type_entry, type_name, backend_id)
            return
        self._create_found(entry, row, type_entry, obs)

    def _proven_ours(self, entry: Mapping[str, Any], type_name: str, backend_id: str,
                     type_entry: Mapping[str, Any], obs: Mapping[str, Any], markers: Mapping[str, str]) -> bool:
        """03 § Recover: identify may find an object by its natural key alone
        (a namesake made by someone else, a create that met AlreadyExists).
        Ours: the identifier the entry journaled (the provider's answer), our
        markers, or — no markers to prove it (a tagless type, a create-then-tag
        type whose tag call never ran), none of another owner — exactly what
        the entry sent."""
        hint = (entry.get("outcome") or {}).get("identifier")
        if hint is not None and digest(hint) == digest(obs.get("identifier")):
            return True
        ownership = type_entry.get("ownership") or {}
        if ownership.get("tag_property"):
            tags = _tags_of(type_entry, obs)
            if markers and all(tags.get(k) == v for k, v in markers.items()):
                return True
            if ownership.get("tag_on_create") or any(k in tags for k in markers):
                return False  # the create would have carried them, or another owner's
        config = (self.backends.get(backend_id) or {}).get("config") or {}
        ctx = {k: config.get(k, "") for k in ("partition", "account", "region")}
        tag_prop = (ownership.get("tag_property") or [None])[0]
        sent = {k: v for k, v in ((entry.get("intent") or {}).get("inputs") or {}).items() if k != tag_prop}
        # ◆ (simulation finding F4) a composite's create call carries its create step's properties only
        sent = create_inputs(type_entry, sent)
        return not perpetual_diff_suspects(address=entry["address"], type_name=type_name,
                                           entry=type_entry, sent=sent, returned=obs.get("properties") or {},
                                           ctx=ctx, quiet=True)

    def _create_not_found(self, entry: Mapping[str, Any], row: Row, type_entry: Mapping[str, Any],
                          type_name: str, backend_id: str) -> None:
        address = entry["address"]
        if row.data.get("status") == "creating":
            self._undo_creating(row)
        else:  # CBD: the row still tracks the old object
            self._put(address, {k: v for k, v in row.data.items() if k != "replacing"})
        ownership = type_entry.get("ownership") or {}
        idempotency = ownership.get("idempotency") or "none"
        # a client token is no recover clue: a tagless client-token type is as blind as a non-idempotent one
        if idempotency == "none" or (idempotency == "client_token" and not ownership.get("tag_property")):
            self._orphans(entry, type_name, backend_id)
        self._close(entry, "abandoned", "object not found")
        for sink in self._sinks_of(entry):
            if sink["status"] not in JOURNAL_TERMINAL:
                self._close(sink, "abandoned", "create abandoned")

    def _undo_creating(self, row: Row) -> str:
        """A ``creating`` row whose object was not made. A recreate (the row
        keeps the pid of the object deleted outside) goes back to ``live``: the
        next plan sees it deleted outside again. A row with deposed objects
        still to delete becomes a tombstone that keeps them (the next plan
        deletes them). Otherwise the row is removed. Returns the new status."""
        data = {k: v for k, v in row.data.items() if k != "replacing"}
        if data.get("pid"):
            self._put(row.address, {**data, "status": "live"})
            return "live"
        if data.get("deposed"):
            self._put(row.address, {**data, "status": "gone",
                                    "tombstone": {"at": _iso(), "run": self.run_id, "reason": "deleted"}})
            return "gone"
        self._drop(row.address)
        return "absent"

    def _orphans(self, entry: Mapping[str, Any], type_name: str, backend_id: str) -> None:
        """03 § Recover: unowned objects of the type created in the entry's
        window are reported, never deleted."""
        client, config, _ = self._client(backend_id)
        if not ((client.description or {}).get("capabilities") or {}).get("unowned_since"):
            return
        since = _epoch(entry.get("started_at")) - self.orphan_slack
        try:
            [slot] = client.observe(backend_id, config, [{"type": type_name, "unowned_since": {"since": since}}])
        except ProviderError:
            return
        if slot["observations"]:
            self.report.orphan_suspects.append({
                "address": entry["address"], "type": type_name, "backend": backend_id,
                "run_id": entry["run_id"], "seq": entry["seq"],
                "candidates": [{"pid": o["pid"], "identifier": o["identifier"]} for o in slot["observations"]],
            })

    def _sinks_of(self, entry: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Sink entries written by the same run for the same address after the create."""
        out, seq = [], entry["seq"] + 1
        while True:
            try:
                other, _ = self.store.get_journal(entry["run_id"], seq)
            except NotFound:
                return out
            if other.get("address") == entry["address"]:
                if other.get("op") == "sink":
                    out.append(other)
                elif other.get("op") == "create":
                    return out
            seq += 1

    def _sink_fresh(self, sink: Mapping[str, Any], backend_id: str, pid: str, generation: int) -> bool:
        from .execute import _sink_target

        intent = sink.get("intent") or {}
        target_backend, uri = _sink_target(intent.get("uri", ""), backend_id)
        client, config, _ = self._client(target_backend)
        meta = client.secret_meta(target_backend, config, uri=uri)
        return bool(meta) and meta["pid"] == pid and int(meta["generation"]) == int(generation)

    def _create_found(self, entry: Mapping[str, Any], row: Row, type_entry: Mapping[str, Any],
                      obs: Mapping[str, Any]) -> None:
        address = entry["address"]
        intent = entry.get("intent") or {}
        generation = int(intent.get("generation", row.data.get("generation", 0)))
        inputs = dict(intent.get("inputs") or {})
        base = dict(row.data)
        data = {k: v for k, v in base.items() if k not in ("replacing", "tombstone")}
        if base.get("replacing"):  # CBD: finish R3, the old object becomes deposed
            old = {"pid": base.get("pid"), "identifier": base.get("identifier"), "since_run": entry["run_id"],
                   "status": "live"}
            if base.get("private"):
                old["private"] = base["private"]
            if base.get("applied_inputs"):  # the prior of its delete (19 § Authoring)
                old["applied"] = base["applied_inputs"]
            data["deposed"] = [*(base.get("deposed") or []), old]
        stored = self._stored(obs, None, inputs)
        status = "live"
        # 15 § Sinks: a generated secret cannot be read back; without a fresh sink it is lost.
        generated = _generated_secrets(type_entry)
        if generated:
            fresh = 0
            for sink in self._sinks_of(entry):
                ok = self._sink_fresh(sink, base["backend"], obs["pid"], generation)
                fresh += ok
                if sink["status"] not in JOURNAL_TERMINAL:
                    self._close(sink, "done" if ok else "abandoned",
                                "sink holds this generation" if ok else "sink missing or older")
            if fresh < len(generated):  # each generated secret needs a sink holding this pid + generation
                status = "tainted"
            for name in generated:
                stored.pop(name, None)
        substeps = None
        client, _, _ = self._client(base["backend"])
        if type_entry.get("composite") and \
                ((client.description or {}).get("capabilities") or {}).get("steps", True) is not False:
            steps = [s["name"] for s in type_entry["composite"].get("steps", [])
                     if s.get("op") != "create" and s["name"] != "tags"
                     and any(inputs.get(c[0] if isinstance(c, list) else str(c).strip("/").split("/")[0]) is not None
                             for c in s.get("covers", []))]
            substeps = {"create": {"status": "done", "at": _iso()},
                        **{name: {"status": "pending", "at": _iso()} for name in steps}}
            if steps and status == "live":
                status = "partial"
        owned = _owned_tags(type_entry, inputs, data.get("owned_tags"))  # the keys the create applied
        data.update({
            "pid": obs["pid"], "identifier": obs["identifier"], "status": status,
            "applied_inputs": inputs, "applied_hash": digest(inputs), "applied_at": _iso(),
            "applied_run": entry["run_id"], "observed": stored, "observed_at": _iso(), "observed_via": "read",
            "generation": generation, "owned_tags": owned,
            "row_schema": 1,
        })
        data.setdefault("origin", {"file": "<state>", "line": 1})
        if obs.get("etag"):
            data["observed_etag"] = obs["etag"]
        if substeps is not None:
            data["substeps"] = substeps
        if obs.get("private"):
            data["private"] = base64.b64encode(obs["private"]).decode() if isinstance(obs["private"], bytes) \
                else obs["private"]
        self._put(address, data)
        self._close(entry, "done", f"found {obs['pid']}" + (" (tainted: generated secret lost)"
                                                             if status == "tainted" else ""),
                    outcome={"identifier": obs["identifier"]})

    def _update(self, entry: Mapping[str, Any]) -> None:
        address = entry["address"]
        intent = entry.get("intent") or {}
        row = self._rows.get(address)
        if row is None or row.data.get("status") == "gone":
            self._close(entry, "abandoned", "no row")
            return
        type_name, backend_id = row.data["type"], row.data["backend"]
        if self._not_observable(type_name):
            self._taint_interrupted(entry, row)
            return
        polled = self._poll(entry, type_name, backend_id) if entry.get("status") == "pending" else None
        obs = self._observe(type_name, backend_id, row.data.get("identifier"))
        if obs is None:
            self._close(entry, "abandoned", "object absent: the next plan sees it deleted outside")
            return
        type_entry = self._type_entry(type_name)
        inputs = dict(intent.get("inputs") or {})
        step = entry.get("step") or ""
        if "inputs" not in intent:
            self._close(entry, "abandoned", "no journaled inputs")
            return
        covered = _covered(type_entry, step, inputs) if step else set(inputs)
        if not _matches(type_entry, inputs, obs.get("properties") or {}, covered):
            self._close(entry, "abandoned", "observed does not match the intent: the next plan redoes it")
            return
        if polled is None and _unseen_changes(type_entry, inputs, row.data.get("applied_inputs") or {}, covered):
            # A secret or write-only value this update changes cannot be read
            # back: nothing proves it was sent (a crash before the call looks
            # the same). The next plan sends it again (updates are idempotent).
            self._close(entry, "abandoned", "a write-only value it changes cannot be observed: the next plan "
                                            "sends it again")
            return
        data = dict(row.data)
        data.update({"observed": self._stored(obs, row.data.get("observed"), row.data.get("applied_inputs")),
                     "observed_at": _iso(),
                     "observed_via": "read"})
        if obs.get("etag"):
            data["observed_etag"] = obs["etag"]
        if step:
            data["substeps"] = {**(data.get("substeps") or {}), step: {"status": "done", "at": _iso()}}
            if all(v.get("status") == "done" for v in data["substeps"].values()):
                data["status"] = "live"
                data.update({"applied_inputs": inputs, "applied_hash": digest(inputs), "applied_at": _iso(),
                             "applied_run": entry["run_id"],
                             "owned_tags": _owned_tags(type_entry, inputs, data.get("owned_tags"))})
        else:
            data.update({"applied_inputs": inputs, "applied_hash": digest(inputs), "applied_at": _iso(),
                         "applied_run": entry["run_id"],
                         "owned_tags": _owned_tags(type_entry, inputs, data.get("owned_tags"))})
        self._put(address, data)
        self._close(entry, "done", "observed matches the intent")

    def _delete(self, entry: Mapping[str, Any]) -> None:
        address = entry["address"]
        intent = entry.get("intent") or {}
        replace = intent.get("replace") or {}
        row = self._rows.get(address)
        old_pid = intent.get("pid_expected")
        type_name = row.data["type"] if row else intent.get("type")
        backend_id = row.data["backend"] if row else intent.get("backend")
        if not type_name or not backend_id:
            self._close(entry, "abandoned", "no row: the next plan sees what remains")
            return
        if entry.get("status") == "pending":
            self._poll(entry, type_name, backend_id)
        identifier = intent.get("identifier")
        if identifier is None and row is not None:
            identifier = row.data.get("identifier")
        deposed = intent.get("deposed") or replace.get("mode") == "cbd"
        if self._not_observable(type_name):
            # 19: the object cannot be read; only the row can prove the delete finished
            present = _delete_unproven(row, replace, deposed, old_pid)
        else:
            obs = self._observe(type_name, backend_id, identifier)
            present = obs is not None and (not old_pid or obs.get("pid") == old_pid)
        if row is None:
            self._close(entry, "abandoned" if present else "done", "drift child")
            return
        data = dict(row.data)
        if deposed:
            if present:
                data["deposed"] = [{**d, "status": "live"} if d.get("pid") == old_pid else d
                                   for d in data.get("deposed") or []]
            else:
                data["deposed"] = [d for d in data.get("deposed") or [] if d.get("pid") != old_pid]
            self._put(address, data)
        elif replace.get("mode") == "dbr":
            if present:  # D1: the old object is still there
                self._put(address, {k: v for k, v in data.items() if k != "replacing"})
            elif data.get("pid") == old_pid or data.get("status") == "creating":
                # D2/D3: old object gone, the new one not created yet: no object, no row.
                self._drop(address)
        elif present:  # back to its status before the delete (tainted, partial kept)
            data["status"] = intent.get("prior_status") or _status_before_delete(data)
            self._put(address, data)
        elif data.get("status") != "gone":
            data["status"] = "gone"
            data["tombstone"] = {"at": _iso(), "run": entry["run_id"], "reason": "deleted"}
            data.pop("replacing", None)
            self._put(address, data)
        self._close(entry, "abandoned" if present else "done",
                    "object still present" if present else "object absent")

    def _sink_alone(self, entry: Mapping[str, Any]) -> None:
        """A sink entry whose create entry is already closed."""
        address = entry["address"]
        intent = entry.get("intent") or {}
        row = self._rows.get(address)
        if row is None or row.data.get("pid") != intent.get("pid"):
            self._close(entry, "abandoned", "no row for this object")
            return
        if self._sink_fresh(entry, row.data["backend"], intent.get("pid", ""), int(intent.get("generation", 0))):
            self._close(entry, "done", "sink holds this generation")
            return
        self._put(address, {**row.data, "status": "tainted"})
        self._close(entry, "abandoned", "sink missing or older: generated secret lost (tainted)")

    def _release(self, entry: Mapping[str, Any]) -> None:
        self._close(entry, "abandoned", "release: the next plan redoes it")

    def _move(self, entry: Mapping[str, Any]) -> None:
        """14 § Recover, from either stack: the cloud decides (markers)."""
        key = (entry["run_id"], entry["seq"])
        if key in self._moves_done:
            return
        self._moves_done.add(key)
        intent = entry.get("intent") or {}
        src, dest = intent["from"], intent["to"]
        src_stack, dest_stack = src.get("stack") or self.stack, dest.get("stack") or self.stack
        source = self._row_at(src_stack, src["address"])
        target = self._row_at(dest_stack, dest["address"])
        if source is None:
            self._close(entry, "abandoned", "no source row")
            return
        if source.data.get("status") == "gone":  # X5 done
            self._close(entry, "done", "source already tombstoned")
            return
        moving = source.data.get("status") == "moving" and (source.data.get("move") or {}).get("run_id") == \
            entry["run_id"]
        if target is not None and target.data.get("status") in ("live", "partial", "tainted") and moving \
                and target.data.get("pid") == source.data.get("pid"):  # X4 done
            self._tombstone_moved(src_stack, source, dest)
            self._close(entry, "done", "destination row present: source tombstoned")
            return
        if not moving:  # X1: nothing changed
            self._close(entry, "abandoned", "source not marked moving")
            return
        type_entry = self._type_entry(source.data["type"])
        has_markers = bool((type_entry.get("ownership") or {}).get("tag_property"))
        before, after = intent.get("markers_before") or {}, intent.get("markers_after") or {}
        # same physical backend instance on both sides (14 § Preconditions): either id serves
        backend = source.data["backend"] if source.data["backend"] in self.backends else dest.get("backend")
        if entry.get("status") == "pending":
            self._poll(entry, source.data["type"], backend)  # X3 journaled pending: finish it
        if not_observable(type_entry):  # 19: a row-only move (no markers): the object is not read
            obs = not_observable_observation(source.data) or {}
        else:
            obs = self._settled(source.data["type"], backend, source.data.get("identifier"), type_entry,
                                has_markers)
        if obs is None:
            self._unmove(src_stack, source)
            self._close(entry, "abandoned", "object absent: rolled back")
            return
        tags = _tags_of(type_entry, obs)
        if not has_markers or all(tags.get(k) == v for k, v in after.items()):
            tag_prop = ((type_entry.get("ownership") or {}).get("tag_property") or [None])[0]
            applied = rewrite_tag_list(source.data.get("applied_inputs") or {}, tag_prop, before, after)
            dest_data = moved_dest_row(source.data, src=(src_stack, src["address"]), node=None,
                                       backend_id=dest.get("backend"), applied=applied,
                                       observed=self._stored(obs, source.data.get("observed"), applied))
            dest_data.update({"observed_at": _iso(), "observed_via": "read"})
            if src_stack != dest_stack:
                dest_data["deps"] = []  # rows list same-stack deps only; the next update rewrites them
            if enc_fields(dest_data):  # 15 § Keys: the associated data names stack and address
                if self.keys is None:
                    raise RecoverBlocked(f"finishing the move of {src_stack}/{src['address']} needs the store keys "
                                         "(secrets phase): its row holds encrypted fields")
                dest_data = reencrypt(self.keys, dest_data, store_id=self.store_id,
                                      src=(src_stack, src["address"]), dst=(dest_stack, dest["address"]))
            self._put_at(dest_stack, dest["address"], dest_data)  # X4
            self._tombstone_moved(src_stack, self._row_at(src_stack, src["address"]), dest)  # X5
            self._close(entry, "done", "markers rewritten: rolled forward")
            return
        self._unmove(src_stack, source)  # markers_before, or a partial rewrite: the next plan reverts it as drift
        self._close(entry, "abandoned", "markers not rewritten: rolled back")

    def _settled(self, type_name: str, backend_id: str, identifier: Any, type_entry: Mapping[str, Any],
                 has_markers: bool) -> dict[str, Any] | None:
        """Read the object until two consecutive reads agree on presence and
        markers, within the type's consistency window (14 § Recover)."""
        window = float((type_entry.get("consistency") or {}).get("window_s", 30.0)) \
            if isinstance(type_entry.get("consistency"), Mapping) else 30.0
        deadline = time.monotonic() + window
        last = self._observe(type_name, backend_id, identifier)
        while True:
            time.sleep(self.read_pause)
            now = self._observe(type_name, backend_id, identifier)
            same = (last is None) == (now is None) and (
                now is None or not has_markers or _tags_of(type_entry, now) == _tags_of(type_entry, last))
            if same or time.monotonic() > deadline:
                return now
            last = now

    def _unmove(self, stack: str, source: Row) -> None:
        self._put_at(stack, source.address, {**{k: v for k, v in source.data.items() if k != "move"},
                                             "status": "live"})

    def _tombstone_moved(self, stack: str, source: Row, dest: Mapping[str, Any]) -> None:
        data = {k: v for k, v in source.data.items() if k not in ("move", "replacing")}
        data["status"] = "gone"
        data["tombstone"] = {"at": _iso(), "run": self.run_id, "reason": "moved",
                             "to": {"stack": dest["stack"], "address": dest["address"]}}
        self._put_at(stack, source.address, data)

    def _moving_row(self, row: Row) -> None:
        """A ``moving`` row of this stack met without an open entry here: its
        entry is in the destination run's journal (14: recover from either stack)."""
        move = row.data.get("move") or {}
        try:
            entry, _ = self.store.get_journal(move.get("run_id", ""), int(move.get("seq", 0)))
        except (NotFound, ValueError):
            entry = None
        if entry is not None and entry.get("status") not in JOURNAL_TERMINAL:
            self._move(entry)
            self.report.rows.append({"address": row.address, "was": "moving",
                                     "now": (self._rows.get(row.address) or row).data.get("status")})
            return
        # entry closed or lost: the destination row decides
        dest = self._row_at(move.get("to_stack") or self.stack, move.get("to_address") or "")
        if dest is not None and dest.data.get("status") != "gone" and dest.data.get("pid") == row.data.get("pid"):
            self._tombstone_moved(self.stack, row, {"stack": move.get("to_stack") or self.stack,
                                                    "address": move.get("to_address")})
            now = "gone"
        else:
            self._unmove(self.stack, row)
            now = "live"
        self.report.rows.append({"address": row.address, "was": "moving", "now": now})

    # ------------------------------------------------------------------ rows without an entry

    def _orphan_row(self, row: Row) -> None:
        """A transitional row whose entry is closed (e.g. a crash at D4: the old
        object deleted, the new one not created yet)."""
        data = row.data
        status = data.get("status")
        if status == "moving":
            self._moving_row(row)
        elif status == "creating":
            now = self._undo_creating(row)
            self.report.rows.append({"address": row.address, "was": "creating", "now": now})
        elif data.get("replacing"):
            self._put(row.address, {k: v for k, v in data.items() if k != "replacing"})
            self.report.rows.append({"address": row.address, "was": "replacing", "now": status})
        elif status == "deleting" and self._not_observable(data.get("type")):
            # 19: nothing proves the object gone: back to its status, the next plan deletes again
            self._put(row.address, {**data, "status": _status_before_delete(data)})
            self.report.rows.append({"address": row.address, "was": "deleting",
                                     "now": self._rows[row.address].data["status"]})
        elif status == "deleting":
            obs = self._observe(data["type"], data["backend"], data.get("identifier"))
            if obs is None:
                self._put(row.address, {**data, "status": "gone",
                                        "tombstone": {"at": _iso(), "run": self.run_id, "reason": "deleted"}})
            else:
                self._put(row.address, {**data, "status": _status_before_delete(data)})
            self.report.rows.append({"address": row.address, "was": "deleting",
                                     "now": "gone" if obs is None else self._rows[row.address].data["status"]})
        elif any(d.get("status") == "deleting" for d in data.get("deposed") or []):
            deposed = []
            unreadable = self._not_observable(data.get("type"))
            for d in data.get("deposed") or []:
                if d.get("status") == "deleting":
                    if not unreadable and self._observe(data["type"], data["backend"], d.get("identifier")) is None:
                        continue
                    d = {**d, "status": "live"}
                deposed.append(d)
            self._put(row.address, {**data, "deposed": deposed})
            self.report.rows.append({"address": row.address, "was": "deposed deleting", "now": "fixed"})


# --------------------------------------------------------------------------- helpers


def _recover_forbidden(exc: ProviderError, address: str, type_name: str) -> ProviderError:
    """18 § Contingent requirements (M7.3, PM-05): a refused identification
    names what needed it — ``identify:recover``, a contingent requirement a
    document made without them (``--exclude-contingent``, ``include_contingent
    = false``) lacks."""
    return ProviderError(exc.error_class, f"{exc.message} (needed by identify:recover of {address} ({type_name}): "
                         "a contingent permission — only a crash or a lost response needs it; documents made "
                         "with --exclude-contingent or include_contingent = false lack it)", code=exc.code,
                         http_status=exc.http_status, correlation_id=exc.correlation_id)


def _epoch(iso: str | None) -> float:
    if not iso:
        return 0.0
    return _dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _delete_unproven(row: Row | None, replace: Mapping[str, Any], deposed: bool, old_pid: str | None) -> bool:
    """19 § Not observable resources: an interrupted delete of an object that
    cannot be read counts as not done — the next plan deletes again — unless
    the row shows the write that follows the delete call: the deposed object
    dropped (R6), the DBR transitional row (D3: ``creating``, no pid), the
    tombstone (C4)."""
    if row is None:
        return True
    data = row.data
    if deposed:
        return any(d.get("pid") == old_pid for d in data.get("deposed") or [])
    if replace.get("mode") == "dbr":
        return not (data.get("status") == "creating" and not data.get("pid"))
    return data.get("status") != "gone"


def _status_before_delete(data: Mapping[str, Any]) -> str:
    """A ``deleting`` row whose object is still there, its journaled
    ``prior_status`` unknown: ``partial`` while a composite step is unfinished."""
    if any(s.get("status") != "done" for s in (data.get("substeps") or {}).values()):
        return "partial"
    return "live"


def _top(path: Any) -> str:
    return path[0] if isinstance(path, list) else str(path).strip("/").split("/")[0]


def _owned_tags(type_entry: Mapping[str, Any], inputs: Mapping[str, Any], before: Any) -> list[str]:
    """03 § owned_tags of a row whose ``inputs`` are now applied: the keys of
    their tag property (as the executor writes them); ``before`` when they
    send no tags."""
    tag_prop = ((type_entry.get("ownership") or {}).get("tag_property") or [None])[0]
    tags = inputs.get(tag_prop) if tag_prop else None
    if isinstance(tags, list):
        return sorted({t["Key"] for t in tags if isinstance(t, Mapping) and "Key" in t})
    if isinstance(tags, Mapping):
        return sorted(tags)
    return sorted(before or [])


def _covered(type_entry: Mapping[str, Any], step: str, inputs: Mapping[str, Any]) -> set[str]:
    for s in (type_entry.get("composite") or {}).get("steps", []):
        if s["name"] == step:
            return {_top(c) for c in s.get("covers", [])}
    return set(inputs)


def _tags_of(type_entry: Mapping[str, Any], obs: Mapping[str, Any]) -> dict[str, str]:
    tags = dict(obs.get("tags") or {})
    if tags:
        return tags
    tag_prop = ((type_entry.get("ownership") or {}).get("tag_property") or [None])[0]
    raw = (obs.get("properties") or {}).get(tag_prop) if tag_prop else None
    if isinstance(raw, list):
        return {t["Key"]: t["Value"] for t in raw}
    return dict(raw or {})


def _unseen_changes(type_entry: Mapping[str, Any], inputs: Mapping[str, Any], applied: Mapping[str, Any],
                    covered: set[str]) -> bool:
    """Does the intent change, on ``covered``, a value `_matches` cannot
    compare (secret HMAC, write-only) from what was last applied?
    Generated secrets (`enc`) are not re-sent by an update and are skipped."""
    write_only = {_top(p) for p in type_entry.get("write_only") or []}
    for name in covered:
        if name not in inputs:
            continue
        want = inputs[name]
        kind = want.get("$t") if isinstance(want, Mapping) else None
        if kind == "enc":  # a generated secret, carried over (not re-sent by an update)
            continue
        if (name in write_only or kind == "hmac") and digest(want) != digest(applied.get(name)):
            return True
    return False


def _matches(type_entry: Mapping[str, Any], inputs: Mapping[str, Any], observed: Mapping[str, Any],
             covered: set[str]) -> bool:
    """Do the observed properties carry the journaled inputs on ``covered``?
    Secret (HMAC) and write-only values cannot be compared and are skipped;
    tag lists compare as sets. A mismatch only means "redo it"."""
    write_only = {_top(p) for p in type_entry.get("write_only") or []}
    for name in covered:
        if name not in inputs or name in write_only:
            continue
        want = inputs[name]
        if isinstance(want, Mapping) and want.get("$t") in ("hmac", "enc"):
            continue
        have = observed.get(name)
        if want is None and have is None:
            continue
        if want is None or have is None:
            return False
        if isinstance(want, list) and isinstance(have, list):
            if sorted(map(digest, want)) != sorted(map(digest, have)):
                return False
        elif digest(want) != digest(have):
            return False
    return True
