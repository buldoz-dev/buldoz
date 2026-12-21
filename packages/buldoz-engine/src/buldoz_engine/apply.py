"""Apply a plan file (docs/plan/step10-planfile.md; 08 § Apply).

``apply_plan(path, store=…, providers=…, secrets=…)`` needs neither the
program, nor the lock file, nor a registry bundle: everything comes from the
artifact. In 08's order:

1. verify the file (``load_plan``: canonical bytes, schema, hash), the store
   and the stack; once the store's HMAC key is known, its ``.auth`` sidecar
   (``check_plan_auth``) unless ``--expect-hash`` vouches for it;
2. refuse a plan a run already applied (exit 4);
3. check each provider binary against the plan's pin **before starting it**
   — the backends' kinds, and those whose functions the plan left for apply
   (20 § Unknowns, FN4: a kind used only by late-bound calls is started for
   them); start each with the plan's embedded entries of its namespace as its
   bundle (``BULDOZ_<KIND>_REGISTRY``) and check the registry entry hash it
   reports for each of them (05 § describe) and for each of its embedded
   functions (20 § Hash check); a built-in function version this engine
   does not implement refuses the plan before anything starts; ``whoami``;
   recover the stack;
4. under the executor's leases, the **row check**: every row of the planned
   subtrees, every foreign row and export set the plan read, must still have
   the planned version → otherwise abort before any cloud call (exit 4);
4b. the **permissions pre-check** (18, M7.3): ``permissions.check`` ``warn``
   or ``enforce``, the artifact's ``permissions`` against this run's
   principals → ``enforce`` refuses a denied requirement (exit 1, the run
   does not count as applied);
5. the **observation check**: re-observe the acted resources (bulk, per
   type); an action whose observation hash changed is ``stale``;
6. the **secrets check**: an action using a secret whose HMAC changed is
   ``stale`` (the value is never printed);
7. execute, with the envelope rule (``Executor``).
"""

from __future__ import annotations

import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from buldoz_core.registry import write_bundle
from buldoz_store.api import NotFound, Store, covers

from .backend import (
    BackendClient,
    IdentityMismatch,
    ReadRetry,
    RegistryMismatch,
    binary_hash,
    check_function_entries,
    check_registry_entries,
)
from .credentials import CredentialError, PhaseAuth, SecretValues, secret_refs
from .crypto import EncryptionError, Redactor, SealedStore, harden_process
from .execute import Executor, StalePlan, new_run_id
from .function_entries import BUILTIN_NS
from .functions import Functions
from .knowledge import hmac_value
from .migrate import MigratingStore
from .observe import observation_hash, observe, observe_children
from .permissions import gate as permissions_gate
from .planfile import EmbeddedRegistry, PlanFileError, check_plan_auth, load_plan
from .progress import progress_of
from .recover import recover
from .remote import RemoteSecrets, exports_changed_since_plan
from .run import _DEFAULT_HMAC, RunResult, _clients, _run_hmac_key, run_keys
from .state_copy import PartialCopy, refuse_partial

__all__ = ["apply_plan"]


def _hmac_key(settings: Mapping[str, Any]) -> tuple[str, bytes]:
    key = settings.get("hmac_key", _DEFAULT_HMAC[1])
    return settings.get("hmac_key_id", _DEFAULT_HMAC[0]), key.encode() if isinstance(key, str) else key


def _check_pins(artifact: Mapping[str, Any], providers: Mapping[str, Any], kinds: set[str]) -> None:
    """08 § Artifact ``inputs.providers``: a different binary is refused before it starts."""
    pins = (artifact.get("inputs") or {}).get("providers") or {}
    for kind in sorted(kinds):
        spec = providers.get(kind)
        if spec is None:
            raise PlanFileError("planfile.provider_missing", f"no provider given for backend kind {kind!r}")
        if kind not in pins:
            raise PlanFileError("planfile.provider_changed", f"the plan pins no binary for backend kind {kind!r}")
        if isinstance(spec, BackendClient):
            actual = spec.binary_hash
        elif isinstance(spec, Mapping) and spec.get("pin"):
            actual = str(spec["pin"])  # an installed provider: its lock hash (13 § Providers)
        else:
            command = spec["command"] if isinstance(spec, Mapping) else list(spec)
            actual = binary_hash(command, spec.get("binary") if isinstance(spec, Mapping) else None)
        if actual != pins[kind] and isinstance(spec, Mapping) and spec.get("project"):
            # 19 § Fingerprint and lock: the plan applies only with the code it was made with
            raise PlanFileError("planfile.provider_changed",
                                f"project provider {kind!r} ({spec['project']}): its code changed since the plan "
                                f"was made (fingerprint now {actual}, the plan's {pins[kind]}); no worker was "
                                "started — restore the code the plan was made with, or make a new plan")
        if actual != pins[kind]:
            raise PlanFileError("planfile.provider_changed",
                                f"provider binary for {kind!r} is {actual}, the plan was made with {pins[kind]}")


def _uses_secret(value: Any, ref: str) -> bool:
    if isinstance(value, list):
        return any(_uses_secret(v, ref) for v in value)
    if isinstance(value, Mapping):
        if value.get("$t") == "hmac":
            return value.get("ref") == ref or ref in (value.get("refs") or [])
        return any(_uses_secret(v, ref) for v in value.values())
    return False


def _embedded_bundle(registry: EmbeddedRegistry, out: Path) -> str:
    """One namespace's entries embedded in the plan, written as a bundle
    directory (11 § Build output) for its provider (``BULDOZ_<KIND>_REGISTRY``,
    05 § describe): it builds its calls from the entries the plan was made
    with, a project layer included, without the bundle on disk."""
    write_bundle(out, ns=registry.ns, version="plan", entries=[registry.entry(t) for t in registry.types()])
    return str(out)


def _late_bound_functions(registries: Mapping[str, EmbeddedRegistry]) -> dict[str, str]:
    """``{ref: entry hash}`` of the function entries a plan embeds (20 §
    Unknowns): the calls it left for apply. A built-in version this engine
    does not implement (a plan from a newer engine) refuses the plan, naming
    the function and both versions (20 § The built-in provider)."""
    from .builtin_functions import CATALOG

    out: dict[str, str] = {}
    for registry in registries.values():
        for ref in registry.functions():
            if ref.split("::", 1)[0] == BUILTIN_NS and ref not in CATALOG:
                name = ref.split("@", 1)[0]
                mine = sorted(r for r in CATALOG if r.split("@", 1)[0] == name)
                raise PlanFileError("planfile.registry", f"the plan calls {ref} at apply; this engine does not "
                                    f"implement it (it implements {', '.join(mine) or 'no version of it'})")
            out[ref] = registry.index[ref]
    return out


def _apply_plan(path: str | Path, **kwargs: Any) -> RunResult:
    """Apply the plan file at ``path`` — see ``_apply_plan_in``; the bundles
    written for the providers live as long as the apply."""
    with tempfile.TemporaryDirectory(prefix="bdz-plan-registry-") as bundle_root:
        return _apply_plan_in(path, bundle_root=Path(bundle_root), **kwargs)


def _apply_plan_in(
    path: str | Path,
    *,
    store: Store,
    providers: Mapping[str, Any],
    bundle_root: Path,
    secrets: Mapping[str, Any] | None = None,
    settings: Mapping[str, Any] | None = None,
    expect_hash: str | None = None,
) -> RunResult:
    """Apply the plan file at ``path``. Raises ``PlanFileError`` when the file
    is refused (nothing started, nothing called). Returns a ``RunResult``
    whose status is ``finished``, ``failed`` (some action not done: exit 6),
    ``stale`` (aborted before any call: exit 4) or ``already_applied`` (exit 4).
    ``bundle_root``: where the plan's entries are written for the providers."""
    settings = dict(settings or {})
    artifact, plan_hash = load_plan(path, expect_hash=expect_hash)
    meta, _ = store.meta()
    try:
        refuse_partial(meta)  # an unfinished `bdz state copy` target (fix-engine-followups)
    except PartialCopy as exc:
        return RunResult("refused", artifact, plan_hash, {}, plan_path=str(path), message=str(exc))
    store_id = meta["store_id"]
    if artifact["store_id"] != store_id:
        raise PlanFileError("planfile.other_store",
                            f"the plan is for store {artifact['store_id']}, this store is {store_id}")
    stack = artifact["stack"]
    previous = store.find_run(plan_hash)
    # a run stopped before its first action (stale, refused by the permissions pre-check, or never got its
    # leases) did not apply it
    if previous is not None and (previous.get("summary") or {}).get("aborted") not in (
            "stale plan", "permissions", "not started"):
        return RunResult("already_applied", artifact, plan_hash, {}, run_id=previous.get("run_id"),
                         plan_path=str(path),
                         message=f"plan {plan_hash} already applied by run {previous.get('run_id')}")
    registries = EmbeddedRegistry.from_plan(artifact)
    late_bound = _late_bound_functions(registries)
    backends: dict[str, Mapping[str, Any]] = dict(artifact["backends"])
    kinds = {spec["kind"] for spec in backends.values()}
    # 20 § Unknowns: the provider of a function left for apply is started for it, its binary checked
    kinds |= {ref.split("::", 1)[0] for ref in late_bound} - {BUILTIN_NS}
    _check_pins(artifact, providers, kinds)
    for backend_id, spec in ((settings.get("encryption") or {}).get("backends") or {}).items():
        backends.setdefault(backend_id, spec)
        kinds.add(spec["kind"])
    harden_process(dumpable=False)
    redactor = settings.setdefault("_redactor", Redactor())

    # each provider gets the entries the plan embeds for its namespace (05 § describe)
    bundles = {ns: _embedded_bundle(reg, bundle_root / ns) for ns, reg in registries.items() if reg.types()}
    clients, started = _clients({k: v for k, v in providers.items() if k in kinds}, bundles)
    try:  # 05 § describe: the providers implement the entries embedded in the plan
        check_registry_entries(clients, {t: reg.index[t] for reg in registries.values() for t in reg.types()})
        # 20 § Hash check: and the functions the plan left for apply, before any call
        check_function_entries(clients, {r: h for r, h in late_bound.items() if r.split("::", 1)[0] != BUILTIN_NS})
    except RegistryMismatch as exc:
        for client in started:
            client.close()
        return RunResult("refused", artifact, plan_hash, {}, plan_path=str(path), message=str(exc))
    # 10: credentials per phase, from this job's configuration — never from the
    # plan, so a deploy job applies with other identities than the PR job (CR-07).
    auth = PhaseAuth(settings.get("credentials"), clients, backends, on_secret=redactor.add)
    for kind, client in clients.items():
        client.refresher = lambda backend_id, phase, kind=kind: auth.refresh(kind, backend_id, phase)
        client.freshener = auth.fresh
        client.read_retry = ReadRetry.from_settings(settings)  # 05 § observe ◆
        client.progress = progress_of(settings)
    settings.setdefault("refresh_credentials", auth.refresh)
    settings.setdefault("fresh_credentials", auth.fresh)
    settings["principals"] = auth.principals
    secret_values = SecretValues(secrets, auth=auth, on_value=redactor.add)
    # 15 (step 14): the store keys — HMAC key, data keys for sealed literals
    # and encrypted fields — with this job's secrets credentials.
    try:
        keys = run_keys(store, store_id, settings, auth, create=True, secrets=True)
        # the key the plan was made with: never created here (a plan made on an
        # older keyless store used the legacy key)
        hmac_key = _run_hmac_key(settings, keys, False, store=store, create_dev=False)
    except EncryptionError as exc:
        for client in started:
            client.close()
        return RunResult("refused", artifact, plan_hash, {}, plan_path=str(path), message=str(exc))
    except BaseException:  # the providers started above stop with it
        for client in started:
            client.close()
        raise
    assert hmac_key is not None
    try:  # 08 § Apply step 1 ◆: a plan the store's key vouches for, or a reviewed hash
        check_plan_auth(path, plan_hash, store_id, hmac_key, expect_hash=expect_hash)
    except PlanFileError:
        for client in started:
            client.close()
        raise
    if keys is not None and keys.mode == "full":
        store = SealedStore(store, keys, store_id)
    store = MigratingStore(store)
    settings["_keys"] = keys
    settings["hmac_key"], settings["hmac_key_id"] = hmac_key[1], hmac_key[0]
    # 16 (step 14b): handles of other stacks' sensitive values
    secret_values.remote = RemoteSecrets(store=store, bundles=registries, store_id=store_id, consumer=stack,
                                         keys=keys, secrets=secret_values.__getitem__)

    def refused(message: str) -> RunResult:
        return RunResult("refused", artifact, plan_hash, {}, plan_path=str(path), message=message)

    try:
        codecs = {}
        try:
            for backend_id in sorted(backends):
                codecs[backend_id] = auth.ensure(backend_id, "observe")["ownership_codec"]
        except (IdentityMismatch, CredentialError) as exc:
            return refused(str(exc))
        settings["ownership_codecs"] = {**codecs, **settings.get("ownership_codecs", {})}
        recovery = recover(store=store, stack=stack, clients=clients, backends=backends, registries=registries,
                           store_id=store_id, codecs=settings["ownership_codecs"], hmac_key=hmac_key,
                           subtrees=artifact.get("subtrees") or [""], settings=settings)
        if recovery.status != "finished":
            raise RuntimeError(f"recover is blocked (ambiguous objects: "
                               f"{', '.join(a['address'] for a in recovery.ambiguous)}); resolve with `bdz state`")
        try:
            # the secrets this plan sends, read now (secrets phase) so that the
            # run record names every principal; then the apply credentials
            for ref in sorted(secret_refs(artifact.get("nodes")) | secret_refs(artifact.get("actions"))):
                _ = ref in secret_values
            for backend_id in sorted(backends):
                auth.ensure(backend_id, "apply")
        except (IdentityMismatch, CredentialError) as exc:
            return refused(str(exc))

        observed: dict[str, Any] = {}

        def preflight(executor: Executor, plan: Mapping[str, Any]) -> dict[str, str]:
            _check_rows(executor, plan, store)
            # 4b (M7.3): the permissions pre-check, cheapest failures first, before any mutation
            permissions_gate(executor, plan, clients=clients, auth=auth, settings=settings)
            stops = _check_observations(executor, plan, clients=clients, backends=backends,
                                        registries=registries, store_id=store_id, hmac_key=hmac_key, out=observed)
            for action_id, reason in _check_secrets(plan, secret_values, hmac_key).items():
                stops.setdefault(action_id, reason)
            return stops

        if any(getattr(c, "project", False) for c in clients.values()):
            # 19 § State: the plan diffed the upgraded rows; the executor writes them first
            from .run import _upgrade_project_rows, _UpgradeRefused

            rows_now = store.list_resources(stack, include_gone=True)
            try:
                _upgrade_project_rows(rows_now, {r.address: r.data for r in rows_now}, registries, clients,
                                      backends, settings)
            except _UpgradeRefused as exc:
                return refused(str(exc))
            settings.pop("_plan_warnings", None)

        # 20 § Unknowns (FN4): late-bound calls with the plan's embedded entries,
        # through this apply's providers (a caller's Functions: its counters)
        functions = settings.get("_functions") or Functions()
        functions.registries = dict(registries)
        functions.providers = clients.get
        settings["_functions"] = functions
        run_id = new_run_id()
        executor = Executor(
            store=store, clients=clients, backends=backends, ir=None, registries=registries, store_id=store_id,
            stack=stack, secrets=secret_values, settings=settings, run_id=run_id,
            lease_ttl=float(settings.get("lease_ttl", 60.0)),
        )
        result = executor.execute(artifact, plan_hash=plan_hash, preflight=preflight)
        message = result.refusal
        if result.status == "stale":
            message = f"stale plan: {len(result.stale)} precondition(s) changed since plan"
        return RunResult(result.status, artifact, plan_hash, {}, observed, result, run_id, recovery,
                         plan_path=str(path), message=message, permissions_check=result.permissions_check)
    finally:
        for client in started:
            client.close()


def apply_plan(path: str | Path, **kwargs: Any) -> RunResult:
    """Apply a plan file — see ``_apply_plan``; the result is redacted and
    carries the run's redactor (15 § Redaction)."""
    settings = dict(kwargs.pop("settings", None) or {})
    redactor = settings.setdefault("_redactor", Redactor())
    result = _apply_plan(path, settings=settings, **kwargs)
    result.message = redactor(result.message)
    result.redactor = redactor
    return result


# --------------------------------------------------------------------------- checks


def _check_rows(executor: Executor, plan: Mapping[str, Any], store: Store) -> None:
    """08 § Apply step 4: rows of the planned subtrees (leased: the executor
    loaded them under its leases), foreign rows, foreign export sets, and the
    stack's own exports the plan changes (each still as the plan saw it)."""
    pre = plan["preconditions"]
    subtrees = plan.get("subtrees") or [""]
    # --target (13): the leased subtrees plus the dependency rows the plan read
    current = {a: r.content_version for a, r in executor._rows.items()
               if any(covers(s, a) for s in subtrees) or a in pre["rows"]}
    changed: list[dict[str, Any]] = []
    for address in sorted(set(pre["rows"]) | set(current)):
        planned, now = pre["rows"].get(address, "absent"), current.get(address, "absent")
        if planned != now:
            changed.append({"kind": "row", "address": address, "planned": planned, "now": now})
    for other, rows in sorted((pre.get("foreign_rows") or {}).items()):
        for address, planned in sorted(rows.items()):
            try:
                now: Any = store.get_resource(other, address).content_version
            except NotFound:
                now = "absent"
            if planned != now:
                changed.append({"kind": "foreign_row", "stack": other, "address": address,
                                "planned": planned, "now": now})
    if plan.get("exports") and list(subtrees) == [""]:  # this stack's own export changes (16)
        changed += exports_changed_since_plan(plan["exports"], store.get_exports(plan["stack"])[0])
    for other, planned in sorted((pre.get("foreign_exports") or {}).items()):
        _, now = store.get_exports(other)
        if planned != now:
            changed.append({"kind": "foreign_exports", "stack": other, "planned": planned, "now": now})
    if changed:
        raise StalePlan(changed)


def _check_observations(executor: Executor, plan: Mapping[str, Any], *, clients, backends, registries,
                        store_id: str, hmac_key: tuple[str, bytes], out: dict[str, Any]) -> dict[str, str]:
    """08 § Apply step 5: one bulk observation of the acted resources; an
    action whose observation hash differs from the plan's is stopped. The
    fresh observations replace the plan's for the calls (etags, priors)."""
    actions = plan.get("actions", [])
    nodes_ctx = plan.get("nodes") or {}
    nodes: dict[str, dict[str, Any]] = {}
    for action in actions:
        node = {"backend": action["backend"], "type": action["type"]}
        if (nodes_ctx.get(action["address"]) or {}).get("adopt"):
            node["adopt"] = nodes_ctx[action["address"]]["adopt"]
        nodes.setdefault(action["address"], node)
    rows = {a: r.data for a, r in executor._rows.items()}
    codecs = executor.codecs
    observations = observe(nodes=nodes, rows=rows, backends=backends, clients=clients, registries=registries,
                           codecs=codecs, store_id=store_id, stack=plan["stack"], hmac_key=hmac_key,
                           progress=executor.progress, priors=executor.read_prior,
                           retry_base=executor.retry_base, consistency_cap=executor.consistency_cap)
    executor.observations = dict(observations)
    out.update(observations)
    children = observe_children(rows=rows, backends=backends, clients=clients, registries=registries,
                                hmac_key=hmac_key)
    executor.children = {item["pid"]: item for collections in children.values()
                         for found in collections.values() for item in found.get("items", [])}
    stops: dict[str, str] = {}
    planned = plan["preconditions"].get("observed") or {}
    for action in actions:
        before = planned.get(action["address"])
        if before is None:
            continue
        obs = observations.get(action["address"])
        now = observation_hash(obs, rows.get(action["address"], {}).get("observed")) if obs is not None else None
        if now != before["hash"]:
            stops[action["id"]] = f"{action['address']} changed since plan (observed {before['at']})"
    return stops


def _check_secrets(plan: Mapping[str, Any], secrets: Mapping[str, Any] | None,
                   hmac_key: tuple[str, bytes]) -> dict[str, str]:
    """08 § Apply step 6: the HMAC of each secret resolved now against the
    plan's; the actions sending a changed secret are stopped. Messages name
    the ref, never the value."""
    stops: dict[str, str] = {}
    for ref, planned in sorted((plan["preconditions"].get("secrets") or {}).items()):
        if secrets is None or ref not in secrets:
            reason = f"secret {ref} cannot be resolved for this apply"
        elif hmac_value(*hmac_key, secrets[ref], ref)["v"] != planned.get("v") or hmac_key[0] != planned.get("k"):
            reason = f"secret {ref} changed since plan"
        else:
            continue
        for action in plan.get("actions", []):
            if _uses_secret(action.get("after"), ref):
                stops.setdefault(action["id"], reason)
    return stops
