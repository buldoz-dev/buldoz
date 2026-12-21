"""Provider plans at plan time for plain Terraform providers (tf-aws step 5;
05 § ``plan_resource``, 08 § Planner rules, 15 § Plan without secrets).

A tfplugin schema does not say which attributes force a new object
(SDKv2 ``ForceNew``, framework ``RequiresReplace``), which defaults the
provider fills in, or which spellings it takes as equal (``StateFunc``,
``DiffSuppressFunc``, order-insensitive sets). Its ``PlanResourceChange``
does: the planner asks it for every create and every update of a plain type
its own three-way diff plans, and nothing else (no call when the engine
already knows there is no change):

- ``requires_replace`` on an update → the action is a replace;
- the paths the provider leaves as they are drop out of the engine's diff
  (an action with none left is a ``record``, or nothing);
- the planned values (unknowns included) are what dependents see of the
  object: a default the provider plans is known, a computed attribute it
  replans is unknown.

``ProviderPlans`` is the planner's oracle: the planner stays a function of
its inputs and these answers; the requests of one dependency level go out
together, in parallel (each backend kind at most its ``max_inflight``).

The requests carry what the apply will send: secrets and sensitive literals
in plaintext (from the plan's own hashing), and the prior state with its
sensitive values as the provider stored them (SC-12: ``enc`` fields
decrypted with the stack's data key, an HMAC by the plaintext the run holds
for it, else null). Nothing of that leaves this module: an ``Answer`` keeps
sensitive attributes as "same or not" only. A request that needs a value
the plan cannot have (``--no-secrets``: no data keys, no secret values) is
**deferred**: planned by the engine's diff alone, the apply plans it with
the provider under the envelope rule (08).
"""

from __future__ import annotations

import base64
import copy
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from buldoz_core import canonicalize
from buldoz_provider import cty

from . import perf
from .diff import tags_to_map
from .knowledge import first_unknown
from .sensitive import MISSING, carry_enc, get_at, is_marker, marker_paths, registry_sensitive, set_at

__all__ = ["Answer", "Deferred", "ProviderPlans", "Request", "filter_diff", "refresh_prior"]


class Deferred(Exception):
    """The request needs a value this plan does not have: planned by the
    engine alone, by the provider at apply."""


@dataclass
class Request:
    """One resource to plan. ``desired``: plan values (markers applied);
    ``existing`` False: a create; else the row's ``identifier``, ``applied`` inputs, the
    observation the planner diffed against (``observed``), the row's stored
    observation (``stored``: its ``enc`` fields) and ``private`` (base64)."""

    address: str
    type: str
    backend: str
    desired: dict[str, Any]
    entry: Mapping[str, Any]
    existing: bool = False
    identifier: Any = None
    applied: dict[str, Any] | None = None
    observed: dict[str, Any] | None = None
    stored: dict[str, Any] | None = None
    private: str | None = None


@dataclass
class Answer:
    """A provider's plan without plaintext: sensitive attributes are
    "unchanged or not" (``same``) and absent from ``planned``/``prior``."""

    requires_replace: list[list[Any]]
    planned: dict[str, Any]
    prior: dict[str, Any] | None
    same: dict[str, bool] = field(default_factory=dict)
    write_only: set[str] = field(default_factory=set)
    # top-level attributes whose prior value the engine could not give (sent null)
    unresolved: set[str] = field(default_factory=set)

    def unchanged(self, path: Sequence[Any], entry: Mapping[str, Any]) -> bool:
        """The provider plans the value at ``path`` (an engine diff path) as
        it is now. Write-only paths never (the provider cannot see them)."""
        if self.prior is None or not path:
            return False
        top = path[0]
        if top in self.write_only or top in self.unresolved:
            return False
        if top in self.same:
            return self.same[top]
        own = entry.get("ownership") or {}
        tag_prop = (own.get("tag_property") or [None])[0]
        planned, prior = self.planned, self.prior
        if top == tag_prop:  # the diff walks tags as a map (diff.py)
            fmt = own.get("tag_format")
            planned = {top: tags_to_map(planned.get(top), fmt)}
            prior = {top: tags_to_map(prior.get(top), fmt)}
        after, before = get_at(planned, tuple(path)), get_at(prior, tuple(path))
        if after is MISSING or before is MISSING or first_unknown(after) or first_unknown(before):
            return False
        return canonicalize(after) == canonicalize(before)

    def value(self, path: Sequence[Any]) -> Any:
        """What dependents see of the planned object at ``path``: the planned
        value, ``{"$t": "unknown"}`` when unknown, ``MISSING`` when the plan
        says nothing usable (a sensitive attribute, an absent path)."""
        if not path or path[0] in self.same or path[0] in self.write_only:
            return MISSING
        value = MISSING
        holder: Any = self.planned
        for step in path:
            if isinstance(holder, Mapping) and holder.get("$t") == "unknown":
                return {"$t": "unknown"}
            value = get_at(holder, (step,))
            if value is MISSING:
                return MISSING
            holder = value
        if value is None:
            return MISSING  # null: as the engine knows it (observed, or unknown on a create)
        return {"$t": "unknown"} if first_unknown(value) else value


def _sensitive_tops(entry: Mapping[str, Any], *values: Any) -> set[str]:
    """Top-level attributes holding a sensitive value: registry marks (any
    depth) and every marker in ``values``."""
    out = {str(p[0]) for p in registry_sensitive(entry) if p}
    out |= {str(p[0]) for p in entry.get("write_only") or [] if p}
    for value in values:
        out |= {str(p[0]) for p in marker_paths(value or {}) if p}
    return out


def filter_diff(entries: list[dict[str, Any]], answer: Answer, entry: Mapping[str, Any]
                ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(kept, dropped): the diff entries the provider plans as changes, and
    those it leaves as they are. An entry whose desired value is unknown is
    always kept (known at apply only)."""
    kept, dropped = [], []
    for item in entries:
        if first_unknown(item.get("after")) or not answer.unchanged(item["path"], entry):
            kept.append(item)
        else:
            dropped.append(item)
    return kept, dropped


def refresh_prior(row: Mapping[str, Any], decrypt: Callable[[Sequence[Any], Mapping[str, Any]], Any] | None = None
                  ) -> dict[str, Any] | None:
    """05 § observe (tf-aws step 6): what a refresh of ``row``'s object sends
    a plain provider's ``ReadResource`` — its last provider state (the row's
    observation, as the last apply or read returned it) and ``private`` — or
    None without one. SC-12 for stored secrets: an ``enc`` field decrypted by
    ``decrypt(path, field)`` (None, or None returned: null); an HMAC null —
    the plaintext of a value the engine sent is not held before the plan
    hashes it, and a null prior is what the identity-only read sends. One
    rule at plan and at apply, so a plan file's observations compare
    (an ``enc`` path is outside the observation hash either way)."""
    stored = row.get("observed")
    if not stored:
        return None
    paths = marker_paths(stored)
    observed = copy.deepcopy(dict(stored)) if paths else dict(stored)
    for path in sorted(paths, key=len):
        item = get_at(observed, path)
        if not path or not is_marker(item):
            continue
        value = decrypt(("observed", *path), item) if decrypt is not None and is_marker(item, ("enc",)) else None
        set_at(observed, path, value)
    private = row.get("private")
    return {"observed": observed, "private": base64.b64decode(private) if private else b""}


class ProviderPlans:
    """The planner's oracle for plain providers' plans.

    ``clients``: backend kind → ``BackendClient``; ``backends``: id → ``{kind,
    config}``; ``keys``: the store keys (``Keys``, None: no secrets phase);
    ``redactor``: the run's (every plaintext handed to a provider is added)."""

    def __init__(self, clients: Mapping[str, Any], backends: Mapping[str, Mapping[str, Any]], *, keys: Any = None,
                 store_id: str = "", stack: str = "", redactor: Callable[[Any], Any] | None = None):
        self.clients = clients
        self.backends = backends
        self.keys = keys
        self.store_id = store_id
        self.stack = stack
        self.redactor = redactor
        self.calls = 0
        self.deferred: list[tuple[str, str]] = []  # (address, why)

    def _client(self, backend_id: str) -> tuple[Any, Mapping[str, Any]] | None:
        spec = self.backends.get(backend_id)
        if spec is None:
            return None
        client = self.clients.get(spec.get("kind", ""))
        if client is None or not getattr(client, "plain", False):
            return None
        return client, spec.get("config") or {}

    def serves(self, node: Mapping[str, Any]) -> bool:
        """``node``'s type is a plain provider's (its ``plan_resource`` plans it)."""
        found = self._client(node.get("backend", ""))
        return found is not None and node.get("type") in ((found[0].description or {}).get("types") or {})

    # ------------------------------------------------------------------ values

    def _remember(self, value: Any) -> None:
        add = getattr(self.redactor, "add", None)
        if add is not None and value is not None:
            add(value)

    def _decrypt(self, address: str, path: Sequence[Any], item: Mapping[str, Any]) -> Any:
        """An ``enc`` field of ``address``'s row at ``path`` (from the column)."""
        if self.keys is None or not getattr(self.keys, "secrets", True):
            raise Deferred("an encrypted prior value needs the store keys (secrets phase)")
        from .crypto import EncryptionError

        try:
            value = self.keys.decrypt(self.stack, [self.store_id, self.stack, address, list(path)], item)
        except EncryptionError as exc:
            raise Deferred(f"an encrypted prior value cannot be decrypted ({exc})") from None
        self._remember(value)
        return value

    def read_prior(self, address: str, row: Mapping[str, Any]) -> dict[str, Any] | None:
        """``refresh_prior`` of ``address``'s row at plan time (``observe``'s
        ``priors``): an ``enc`` field this plan cannot decrypt is sent null."""
        def decrypt(path: Sequence[Any], item: Mapping[str, Any]) -> Any:
            try:
                return self._decrypt(address, path, item)
            except Deferred:
                return None

        return refresh_prior(row, decrypt)

    def _sendable(self, value: Any, plain: Mapping[str, Any], rows: Mapping[str, Mapping[str, Any]]) -> Any:
        """A plan value as the apply will send it: HMACs by their plaintext,
        values known at apply only as ``cty.UNKNOWN``."""
        if isinstance(value, list):
            return [self._sendable(v, plain, rows) for v in value]
        if not isinstance(value, Mapping):
            return value
        tag = value.get("$t")
        if tag == "unknown":
            if value.get("secret") or value.get("literal"):
                raise Deferred("a secret this plan does not resolve (--no-secrets)")
            return cty.UNKNOWN
        if tag in ("cel", "interp", "fn"):  # over unknowns (a known one is evaluated by the planner)
            return cty.UNKNOWN
        if tag == "hmac":
            if value.get("v") in plain:
                self._remember(plain[value["v"]])
                return plain[value["v"]]
            src = value.get("from")
            if src:  # another row's generated secret (plan schema hmac.from)
                held = get_at((rows.get(src["address"]) or {}), tuple(src["path"]))
                if is_marker(held, ("enc",)):
                    return self._decrypt(src["address"], src["path"], held)
            raise Deferred("a sensitive value whose plaintext this plan does not hold")
        if tag == "enc":
            raise Deferred("an encrypted value outside its row")
        return {k: self._sendable(v, plain, rows) for k, v in value.items()}

    def _prior(self, req: Request, plain: Mapping[str, Any]) -> tuple[dict[str, Any], set[str]]:
        """SC-12: the prior state with its sensitive values as the provider
        stored them; (prior observed, top-level attributes sent null)."""
        stored = req.stored or {}
        # a copy (the planner's observation keeps its markers), with the
        # generated secrets a read does not return carried from the row
        observed = copy.deepcopy(carry_enc(dict(req.observed or {}), stored))
        unresolved: set[str] = set()
        for path in sorted(marker_paths(observed), key=len):
            item = get_at(observed, path)
            if not is_marker(item):
                continue
            kept = get_at(stored, path)
            if item.get("$t") == "enc":
                value = self._decrypt(req.address, ("observed", *path), item)
            elif is_marker(kept, ("enc",)) and kept.get("h") == item.get("v"):
                value = self._decrypt(req.address, ("observed", *path), kept)  # the stored secret, read back
            elif item.get("v") in plain:
                value = plain[item["v"]]
                self._remember(value)
            else:  # an HMAC the run holds no plaintext for: the provider sees it unset
                value = None
                unresolved.add(str(path[0]))
            if path:
                set_at(observed, path, value)
        return observed, unresolved

    # ------------------------------------------------------------------ plans

    def plan_many(self, requests: Sequence[Request], *, plain: Mapping[str, Any],
                  rows: Mapping[str, Mapping[str, Any]]) -> dict[str, Answer | Exception]:
        """Answers by address: an ``Answer``, ``Deferred``, or the
        ``ProviderError`` the provider answered. One dependency level's
        requests at a time, in parallel."""
        out: dict[str, Answer | Exception] = {}
        jobs: list[tuple[Request, Any, Mapping[str, Any], dict[str, Any], set[str]]] = []
        for req in requests:
            found = self._client(req.backend)
            if found is None:
                out[req.address] = Deferred(f"backend {req.backend} is not a plain provider")
                continue
            try:
                desired = {k: self._sendable(v, plain, rows) for k, v in req.desired.items()}
                prior: dict[str, Any] = {}
                unresolved: set[str] = set()
                if req.existing:
                    observed, unresolved = self._prior(req, plain)
                    prior = {"applied": dict(req.applied or {}), "observed": observed,
                             "private": base64.b64decode(req.private) if req.private else b""}
            except Deferred as exc:
                out[req.address] = exc
                self.deferred.append((req.address, str(exc)))
                continue
            jobs.append((req, found, desired, prior, unresolved))
        if not jobs:
            return out
        from .backend import ProviderError

        caps: dict[str, int] = {}
        for _, (client, _cfg), *_ in jobs:
            caps.setdefault(client.kind, max(1, int(((client.description or {}).get("concurrency") or {})
                                                    .get("max_inflight") or 8)))
        limits = {kind: threading.BoundedSemaphore(cap) for kind, cap in caps.items()}

        def one(job: tuple[Request, Any, Mapping[str, Any], dict[str, Any], set[str]]) -> Answer | Exception:
            req, (client, config), desired, prior, unresolved = job
            with limits[client.kind]:
                try:
                    change = client.plan_resource(req.backend, config, type_name=req.type, desired=desired,
                                                  identifier=req.identifier, prior=prior)
                except ProviderError as exc:
                    return exc
            return self._answer(req, change, unresolved)

        with perf.phase("plan.provider"):
            self.calls += len(jobs)
            perf.count("provider_plans", len(jobs))
            if len(jobs) == 1:
                results = [one(jobs[0])]
            else:
                with ThreadPoolExecutor(max_workers=min(len(jobs), sum(caps.values()))
                                        ) as pool:
                    results = list(pool.map(one, jobs))
        for (req, *_), result in zip(jobs, results, strict=True):
            out[req.address] = result
        return out

    @staticmethod
    def _answer(req: Request, change: Mapping[str, Any], unresolved: set[str]) -> Answer:
        """Keep plaintext out: a sensitive attribute is compared here, then
        dropped from the planned and prior values."""
        planned = dict(change.get("planned") or {})
        prior = dict(change["prior"]) if change.get("prior") is not None else None
        hidden = _sensitive_tops(req.entry, req.desired, req.observed, req.stored, req.applied)
        hidden |= set(change.get("sensitive") or ())
        write_only = set(change.get("write_only") or ()) | {str(p[0]) for p in req.entry.get("write_only") or []}
        same = {}
        for name in hidden - write_only:
            after, before = planned.get(name), (prior or {}).get(name)
            same[name] = prior is not None and not first_unknown(after) and canonicalize(after) == canonicalize(before)
        for name in hidden | write_only:
            planned.pop(name, None)
            if prior is not None:
                prior.pop(name, None)
        return Answer(requires_replace=[list(p) for p in change.get("requires_replace") or []], planned=planned,
                      prior=prior, same=same, write_only=write_only, unresolved=set(unresolved))
