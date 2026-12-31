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

Refresh and drift (step 11, docs/plan/step11-drift.md): ``refresh``
(``auto``/``full``/``none``) chooses which rows are read and which are served
from their cached observation (09 § Freshness); events from providers with a
change feed invalidate cached rows. ``strict`` turns strict findings into
``status="strict"`` (exit 3): no plan file, no lease, no mutation.
``refresh_only`` is ``bdz refresh``: observe everything and write the
observations back (observation-only writes, 03), then advance the event
cursors.

Credentials (step 12, docs/plan/step12-credentials.md): ``settings["credentials"]``
is 13's ``[credentials]`` table (``buldoz.toml`` parsing comes with the CLI,
step 18). ``PhaseAuth`` hands each (backend, phase) its credentials and checks
``WhoAmI`` before the first call of that phase: ``resolve`` for provider
inventories during synth, ``observe`` before observation and recover,
``secrets`` before the first secret read, ``apply`` before execution. A wrong
account or unobtainable credentials stop the run before any call of that
phase (``status="refused"``). A plan runs against a ``ReadOnlyStore``
(``state_read`` only) and never asks for ``apply`` credentials;
``no_secrets`` plans without the ``secrets`` phase (secret-fed paths are
unknowns with an update in their envelope, 08).

Values from other stacks (16, step 14b, docs/plan/step14b-remote.md):
``stack_read`` is answered from the store (``remote.StackReader``); the plan
pins the producer rows and export sets it used; handles of sensitive values
resolve through ``remote.RemoteSecrets``; the executor writes the export set
and the readers entries at the end of the apply (``remote.publish``) — also
for a plan without actions when they change.

Not here yet: cross-stack moves (15).
"""

from __future__ import annotations

import copy
import datetime as _dt
import json
import os
import socket
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from buldoz_core.registry import Bundle
from buldoz_store.api import Conflict, ReadOnlyStore, Store, covers

from . import perf
from .adopt_file import apply_adoption_file, load_adoption_file
from .backend import (
    BackendClient,
    IdentityMismatch,
    ReadRetry,
    RegistryMismatch,
    check_function_entries,
    check_registry_entries,
    describe_errors,
)
from .credentials import PROVIDER_PHASES, CredentialError, PhaseAuth, ProviderResolver, SecretValues
from .crypto import (
    LEGACY_HMAC,
    EncryptionError,
    Keys,
    PassphraseKek,
    ProviderKek,
    Redactor,
    SealedStore,
    dev_hmac_key,
    enc_fields,
    harden_process,
    reencrypt,
)
from .environment import passphrase, registry_env
from .execute import ExecutionResult, Executor, new_run_id
from .function_entries import BUILTIN_NS
from .functions import FunctionResolver, Functions, builtin_hello, provider_function_refs
from .knowledge import Knowledge, KnowledgeResolver
from .lock import LockFile
from .migrate import MigratingStore
from .observe import DEFAULT_MAX_AGE, observe, observe_children, parse_duration
from .permissions import check as permissions_check
from .permissions import (
    check_requirement_phase,
    configured_principal,
    field_wanted,
    permissions_preflight,
    plan_field,
    plan_objects,
    source_of,
)
from .permissions import findings as permission_findings
from .permissions import requirement_line as permission_line
from .permissions import settings_of as permissions_settings
from .plan import PlanError, plan_hash
from .plan import plan as make_plan
from .planfile import write_plan
from .progress import progress_of
from .provider_plan import ProviderPlans
from .recover import RecoverReport, recover
from .registry_pins import RegistryNotPinned, pin_registries
from .remote import RemoteSecretError, RemoteSecrets, StackReader, needs_bookkeeping
from .resolve import pin_type, resolve
from .resolver import StaticResolver
from .sensitive import carry_enc
from .state_copy import PartialCopy, refuse_partial
from .synth import run_synth

__all__ = ["RunResult", "run"]

_DEFAULT_HMAC = LEGACY_HMAC  # the HMAC key of keyless stores made before meta.dev_hmac_key


@dataclass
class RunResult:
    status: str  # planned | finished | failed | stale | refused | strict | refreshed
    plan: dict[str, Any]
    plan_hash: str
    ir: dict[str, Any]
    observations: dict[str, Any] = field(default_factory=dict)
    execution: ExecutionResult | None = None
    run_id: str | None = None
    recovery: RecoverReport | None = None
    plan_path: str | None = None  # the plan file written (plan_dir) or applied
    message: str = ""  # refused / stale: why
    redactor: Any = None  # 15 § Redaction: every sensitive plaintext of the run (Redactor)
    synth: Any = None  # the SynthResult of the run's (last) synth: `bdz synth`, `bdz lock …`
    # 18 § plan --check-permissions / pre-apply check (M7.3): permissions.check's result, never in the artifact
    permissions_check: dict[str, Any] | None = None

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


def _clients(providers: Mapping[str, Any], registries: Mapping[str, str | Path] | None = None,
             ) -> tuple[dict[str, BackendClient], list[BackendClient]]:
    """``providers``: kind -> BackendClient (started, owned by the caller) |
    command list | {"command": [...], "env": {...}, "binary": path, "plain_overlay": path, "schema_key": str,
    "pin": str} (launched and closed here; ``plain_overlay``: the plain-provider
    overlay, step 17, else ``BULDOZ_PLAIN_OVERLAYS``; ``schema_key``: names the
    binary for the plain-provider schema cache, an installed provider's zip
    hash; ``pin``: what the plan pins for it instead of the binary's hash,
    an installed provider's lock hash, 13 § Providers).
    ``registries`` (ns -> bundle directory): a provider launched here gets
    the bundle of its kind's namespace in ``BULDOZ_<KIND>_REGISTRY`` unless
    its ``env`` names one (``environment.registry_env``, 05 § describe)."""
    clients: dict[str, BackendClient] = {}
    started: list[BackendClient] = []
    try:
        for kind, spec in providers.items():
            if isinstance(spec, BackendClient):
                clients[kind] = spec
                continue
            command = spec["command"] if isinstance(spec, Mapping) else list(spec)
            env = spec.get("env") if isinstance(spec, Mapping) else None
            if registries and kind in registries:
                env = registry_env(kind, registries[kind], env)
            binary = spec.get("binary") if isinstance(spec, Mapping) else None
            overlay = spec.get("plain_overlay") if isinstance(spec, Mapping) else None
            schema_key = spec.get("schema_key") if isinstance(spec, Mapping) else None
            pin = spec.get("pin") if isinstance(spec, Mapping) else None
            project = bool(spec.get("project")) if isinstance(spec, Mapping) else False  # 19: a worker
            client = BackendClient(kind, command, env=env, binary=binary, plain_overlay=overlay,
                                   schema_key=schema_key, pin=pin, project=project).start()
            started.append(client)
            clients[kind] = client
    except BaseException:
        for client in started:
            client.close()
        raise
    return clients, started


class _Starting(Mapping[str, BackendClient]):
    """The run's providers, launched on a background thread so that their
    start (process launch, handshake, ``Describe``: ~0.2 s) overlaps synth,
    which needs a provider only at its first inventory or credential call.
    Any access waits for the start and raises its error, as ``_clients``
    would have. ``on_ready(clients)`` runs on that thread once they are up.

    Without ``start()`` (``bdz synth``), the providers are started by the
    first access only: a program that reads nothing through a provider
    launches none, and a provider that cannot start costs nothing (#40: a
    plain provider without its overlay spent 30 s in a failing TLS handshake
    behind a synth that never used it)."""

    def __init__(self, providers: Mapping[str, Any], registries: Mapping[str, str | Path] | None = None):
        self._providers = providers
        self._registries = registries
        self._clients: dict[str, BackendClient] = {}
        self._started: list[BackendClient] = []
        self._error: BaseException | None = None
        self._done = threading.Event()
        self._thread: threading.Thread | None = None
        self._kick = threading.Lock()
        self.on_ready: Callable[[Mapping[str, BackendClient]], None] | None = None

    def start(self) -> _Starting:
        with self._kick:
            if self._thread is None:
                self._thread = threading.Thread(target=self._start, name="buldoz-providers", daemon=True)
                self._thread.start()
        return self

    @property
    def started(self) -> bool:
        return self._thread is not None

    def _start(self) -> None:
        try:
            with perf.phase("provider.start"):
                self._clients, self._started = _clients(self._providers, self._registries)
            if self.on_ready is not None:
                self.on_ready(self._clients)
        except BaseException as exc:  # noqa: BLE001 - raised to whoever needs the providers
            self._error = exc
        finally:
            self._done.set()

    def wait(self) -> dict[str, BackendClient]:
        self.start()  # a no-op once started
        if not self._done.is_set():
            with perf.phase("provider.wait"):
                self._done.wait()
        if self._error is not None:
            raise self._error
        return self._clients

    def __getitem__(self, kind: str) -> BackendClient:
        return self.wait()[kind]

    def __iter__(self) -> Iterator[str]:
        return iter(self.wait())

    def __len__(self) -> int:
        return len(self.wait())

    def close(self) -> None:
        """Stop the providers this run launched (after their start finished)."""
        if not self.started:
            return
        self._done.wait()
        with perf.phase("provider.stop"):
            for client in self._started:
                client.close()
        self._started = []


def _run(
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
    refresh: str = "auto",
    refresh_only: bool = False,
    no_secrets: bool = False,
    targets: list[str] | None = None,
    destroy: bool = False,
    synth_only: bool = False,
    whoami_only: bool = False,
    from_state: bool = False,
) -> RunResult:
    """Run ``program`` (a file, or a directory with ``main.py``/``__main__.py``)
    against ``stack``. ``registries``: ns -> bundle directory. ``backends``:
    extra backend instances ``{id: {kind, config}}`` for rows whose backend
    is no longer in the program. ``answers``: StaticResolver answers for
    lookups (data sources through providers come with step 13). ``no_secrets``
    (plans only): no ``secrets`` phase, secret refs stay unresolved.

    CLI modes (13, step 18): ``targets`` (``--target``: address prefixes; the
    plan acts only under them, apply leases only them, ``refresh`` observes
    only them); ``destroy`` (``--destroy``: planned as if the program declared
    nothing); ``synth_only`` (``bdz synth``, ``bdz lock …``: stop after synth,
    status ``synthesized``); ``whoami_only`` (``bdz whoami``: the principal of
    every (backend, phase), status ``whoami``). ``settings["_confirm"]``
    (``bdz apply`` without a plan file): called with the artifact before any
    apply credential or mutation; False → status ``declined``.

    ``from_state`` (with ``destroy``; ``bdz destroy`` when the program no
    longer synthesizes, ◆ DX audit E3): the program is not run; the IR is
    the stack's rows' backend instances (``backend_config``, recorded by
    the applies that wrote them) and nothing else. A live row without one
    (written by an older engine) refuses the run."""
    targets = [t for t in (targets or []) if t] or None
    if from_state and not destroy:
        raise ValueError("from_state is for destroy: the program declares the rest")
    settings = dict(settings or {})
    if refresh not in ("auto", "full", "none"):
        raise ValueError(f"refresh mode {refresh!r}: auto, full or none")
    if no_secrets and not plan_only:
        raise ValueError("no_secrets is for plans: an apply resolves the secrets it sends")
    if plan_only:
        store = ReadOnlyStore(store)  # 10: a plan holds state_read only
    if strict and refresh == "none":
        # 09 § --strict: drift cannot be asserted from the cache.
        return RunResult("refused", {"actions": [], "summary": {}}, "", {},
                         message="--strict with --refresh=none: drift cannot be asserted from the cache")
    # from_state: the program is not run (it may be broken, or gone)
    entry = Path(program) if from_state else _entry_file(program)
    with perf.phase("registry.open"):
        bundles = {ns: Bundle.open(str(path)) for ns, path in registries.items()}
    harden_process(dumpable=False)  # 15 § Process hygiene: RLIMIT_CORE=0, inherited by providers
    meta, _ = store.meta()
    try:
        refuse_partial(meta)  # an unfinished `bdz state copy` target (fix-engine-followups)
    except PartialCopy as exc:
        return RunResult("refused", {"actions": [], "summary": {}}, "", {}, message=str(exc))
    store_id = meta["store_id"]
    redactor = settings.setdefault("_redactor", Redactor())

    # A project provider's namespace is marked for the front-end: a type used
    # with no declared provider then emits {"kind": ns, "config": {}} (19).
    project_ns = {kind for kind, spec in providers.items()
                  if isinstance(spec, Mapping) and spec.get("project")}
    hello = {
        "stack": stack, "project": project, "backends": {}, "config": dict(config or {}),
        "registries": {ns: {"root": json.loads((Path(p) / "manifest.json").read_text())["root"], "path": str(p),
                            **(project_mark(providers[ns]) if ns in project_ns else {})}
                       for ns, p in registries.items()},
    }
    # 20 § The built-in provider (FN5): the engine's own `buldoz` functions
    # bundle, for `buldoz.fn.*` stubs; a program calling one pins its root
    hello["registries"][BUILTIN_NS] = builtin_hello()
    known_stacks = store.list_stacks()
    # 14 § Declaring a move (proposal): a stack rename — previous names that
    # exist in this store; the front-end aliases every node to each of them.
    previous = [s for s in settings.get("previous_stacks") or [] if s != stack and s in known_stacks]
    if previous:
        hello["previous_stacks"] = previous

    # Providers start while synth runs (inventories are read through them,
    # resolve phase), after it under --locked: `clients` waits for them on first use.
    starting = _Starting(providers, registries)  # each provider gets the bundle the engine uses
    clients: Mapping[str, BackendClient] = starting
    all_backends: dict[str, Any] = dict(backends or {})
    # 15 § Keys: the backend serving a kms: KEK must be known before the
    # program runs (rows are read, and decrypted in `full` mode, first).
    all_backends.update((settings.get("encryption") or {}).get("backends") or {})
    # STS sessions are named buldoz-<id> (10): the reconciler's run id, else a fresh one
    auth = PhaseAuth(settings.get("credentials"), clients, all_backends,
                     run_id=settings.get("_run_id") or new_run_id(), on_secret=redactor.add)

    read_retry = ReadRetry.from_settings(settings)  # 05 § observe ◆: the executor's retry settings
    progress = progress_of(settings)  # the CLI's status line (13 § Status line), else a no-op

    def ready(started_clients: Mapping[str, BackendClient]) -> None:
        for kind, client in started_clients.items():
            client.refresher = lambda backend_id, phase, kind=kind: auth.refresh(kind, backend_id, phase)
            client.freshener = auth.fresh
            client.read_retry = read_retry
            client.progress = progress

    starting.on_ready = ready
    # `bdz synth` starts a provider only if the program needs one (#40). Under
    # --locked (strict mode) the providers start only once synth has passed the
    # lock check (20 § Synth-time results, decided 12-23): a pull request that
    # misses the lock spawns nothing; a normal run overlaps their start with synth.
    if not synth_only and mode != "strict":
        starting.start()
    settings.setdefault("refresh_credentials", auth.refresh)
    settings.setdefault("fresh_credentials", auth.fresh)
    settings["principals"] = auth.principals
    secret_values = None if no_secrets else SecretValues(secrets, auth=auth, on_value=redactor.add)

    # ---- keys (15, step 14): store keys when a KEK is configured or keys exist
    try:  # the providers are starting: whatever fails here stops them
        with perf.phase("keys"):
            keys = run_keys(store, store_id, settings, auth, create=not plan_only, secrets=not no_secrets)
        hmac_key = _run_hmac_key(settings, keys, no_secrets, plan_only=plan_only, store=store)
    except EncryptionError as exc:
        starting.close()
        return RunResult("refused", {"actions": [], "summary": {}}, "", {}, message=str(exc))
    except BaseException:
        starting.close()
        raise
    if keys is not None and keys.mode == "full":
        store = SealedStore(store, keys, store_id)  # 15 § mode: full
    store = MigratingStore(store)  # 03 § Migrations: rows upgraded on read, stamped on write
    settings["_keys"] = keys
    settings["hmac_key"] = None if hmac_key is None else hmac_key[1]
    settings["hmac_key_id"] = "" if hmac_key is None else hmac_key[0]
    hmac_key = hmac_key or ("none", b"")
    # 16 (step 14b): other stacks' sensitive values (handles) for plan and apply
    remote = RemoteSecrets(store=store, bundles=bundles, store_id=store_id, consumer=stack, keys=keys,
                           secrets=None if secret_values is None else secret_values.__getitem__)
    if secret_values is not None:
        secret_values.remote = remote
    synth_readers: list[StackReader] = []
    last_synth: list[Any] = settings.get("_last_synth", [])  # shared with run(): RunResult.synth

    def do_synth() -> tuple[list[Any], dict[str, Any], dict[str, Any]]:
        """synth (06): `known` answered from the current rows, `stack_read`
        from the store (16)."""
        with perf.phase("synth.rows"):
            rows = store.list_resources(stack, include_gone=True)
            row_data = {r.address: r.data for r in rows}
        # 20 (FN5): function calls met during synth — results the program
        # inspects (`fn:` lookups), `known` answers, other stacks' exports —
        # built-ins in the engine, provider functions through the run's
        # providers (started on first use), hash-checked before their first call
        functions = Functions(bundles, providers=starting.get)
        functions.verify = lambda refs: check_function_entries(
            starting, {ref: functions.entry_hash(ref) for ref in refs})
        knowledge = _SynthKnowledge(bundles, rows=row_data, store_id=store_id, stack=stack, secrets=secret_values,
                                    hmac_key=None if settings["hmac_key"] is None else hmac_key,
                                    functions=functions)
        base = FunctionResolver(ProviderResolver(StaticResolver(answers=dict(answers or {})), clients=clients,
                                                 auth=auth), functions)
        resolver = StackReader(KnowledgeResolver(base, knowledge), store=store, stack=stack, bundles=bundles,
                               remote=None if secret_values is None else remote, functions=functions)
        synth_readers[:] = [resolver]
        if from_state:
            return rows, row_data, _state_ir(stack, rows, bundles, entry)
        progress.phase("synthesizing")
        lock = LockFile.load(str(lock_path or entry.parent / "buldoz.lock"))
        pin_registries(lock, bundles, mode)  # 11 § Pinning: strict refuses an unpinned bundle
        with perf.phase("synth"):
            synth = run_synth(entry, hello=hello, resolver=resolver, lock=lock, mode=mode, timeout=synth_timeout)
        last_synth[:] = [synth]
        on_synth = settings.get("_on_synth")
        if on_synth is not None:  # the CLI shows what the program logged and printed (◆ DX audit E10)
            on_synth(synth)
        ir = synth.ir
        adopt_path = settings.get("adopt_file")
        if adopt_path and not destroy and Path(adopt_path).is_file():
            # 01 § Adopt (tf-import): the project's adoption file adds adopts to the IR
            ir = copy.deepcopy(ir)
            settings["_adopt_warnings"] = apply_adoption_file(
                ir, load_adoption_file(adopt_path), path=_shown_path(adopt_path), stack=stack, rows=row_data)
        if destroy:  # 13 § --destroy: as if the program declared nothing (protect still applies)
            ir = {k: v for k, v in ir.items() if k not in ("stack_reads", "known_reads")}
            ir["resources"] = []
            if "outputs" in ir:
                ir["outputs"] = {}
        return rows, row_data, ir

    def refused(message: str, ir: dict[str, Any] | None = None) -> RunResult:
        return RunResult("refused", {"actions": [], "summary": {}}, "", ir or {}, message=message)

    try:
        try:
            rows, row_data, ir = do_synth()
        except (RegistryNotPinned, _NoBackend) as exc:
            return refused(str(exc))
        if synth_only:
            return RunResult("synthesized", {"actions": [], "summary": {}}, "", ir, synth=last_synth[0])
        progress.phase("starting providers")
        clients = starting.wait()  # a plain dict from here on (the hot paths index it)
        all_backends.update(ir.get("backends", {}))
        if whoami_only:
            return _whoami(auth, sorted(ir.get("backends", {})), ir)
        foreign_rows = _alias_sources(store, ir, stack, known_stacks)
        used = {n["backend"] for n in ir.get("resources", [])}
        used |= {r["data"]["backend"] for rows_ in foreign_rows.values() for r in rows_
                 if r["data"].get("status") not in (None, "gone") and isinstance(r["data"].get("backend"), str)
                 and r["data"]["backend"] in all_backends}
        used |= {d["backend"] for d in row_data.values()
                 if d.get("status") in ("live", "partial", "tainted") and isinstance(d.get("backend"), str)}
        missing = {b for b in used if b not in all_backends}
        if missing:
            # 14 § Source side (clarification): a program that no longer declares
            # a backend (its resources removed, or only `moved_out` left) reaches
            # the rows through the instance they recorded, as `--from-state` does.
            # (`missing` holds own rows' backends only: a foreign row counts once configured)
            try:
                all_backends.update(_recorded_backends(rows, missing, hint=(
                    "declare the backend in the program again: an apply with it records the instance")))
            except _NoBackend as exc:
                raise ValueError(f"state rows use backends that are not configured: {', '.join(sorted(missing))} "
                                 f"({exc})") from None
        # 05 § describe: the providers implement the registry entries this run
        # plans with (the same package and bundle), before any call for them
        try:
            check_registry_entries(clients, _used_entries(ir, row_data, foreign_rows, bundles))
            # 20 § Hash check: the provider functions this run evaluates, before any call
            check_function_entries(clients, _used_functions(ir, bundles))
        except RegistryMismatch as exc:
            return refused(str(exc), ir)
        # ---- observe credentials + whoami first (10): identity check + ownership codec
        codecs = {}
        progress.phase("checking credentials")
        try:
            for backend_id in sorted(used):
                with perf.phase("whoami"):
                    codecs[backend_id] = auth.ensure(backend_id, "observe")["ownership_codec"]
        except (IdentityMismatch, CredentialError) as exc:
            return refused(str(exc), ir)
        settings["ownership_codecs"] = {**codecs, **settings.get("ownership_codecs", {})}

        if refresh_only:
            return _refresh(store=store, stack=stack, rows=row_data, backends=all_backends, used=used,
                            clients=clients, registries=bundles, codecs=settings["ownership_codecs"],
                            store_id=store_id, hmac_key=hmac_key, settings=settings, ir=ir, targets=targets)

        # ---- recover (03 § Recover): before planning, never for a plan
        recovery = None
        if not plan_only:
            progress.phase("recovering")
            with perf.phase("recover"):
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
                foreign_rows = _alias_sources(store, ir, stack, known_stacks)

        # ---- 19 § State: rows of project types recorded with an older
        # schema_version are upgraded by their worker before anything diffs them
        if any(getattr(c, "project", False) for c in clients.values()):
            try:
                rows, row_data = _upgrade_project_rows(rows, row_data, bundles, clients, all_backends, settings)
            except _UpgradeRefused as exc:
                return refused(str(exc), ir)

        # ---- events (05 § events) → observe → plan
        with perf.phase("resolve"):
            resolved, _ = resolve(ir, bundles)
        nodes = {n["address"]: n for n in resolved.get("resources", [])}
        invalidated: dict[str, _dt.datetime] = {}
        stale_backends: set[str] = set()
        if refresh == "auto":
            progress.phase("reading change feeds")
            with perf.phase("events"):
                cursors = _pull_events(store, stack, sorted(used), all_backends, clients, invalidated,
                                       stale_backends, initialise=not plan_only)
                if cursors:
                    _save_cursors(store, stack, cursors)
        report: dict[str, Any] = {}
        # tf-aws step 5: plain providers plan their types' creates and updates
        # too; step 6: their reads start from the rows' last provider states
        provider_plans = ProviderPlans(clients, all_backends, keys=keys, store_id=store_id, stack=stack,
                                       redactor=redactor) if any(c.plain for c in clients.values()) else None
        with perf.phase("observe"):
            observations = observe(
                nodes=nodes, rows=row_data, backends=all_backends, clients=clients, registries=bundles,
                codecs=settings["ownership_codecs"], store_id=store_id, stack=stack, hmac_key=hmac_key,
                refresh=refresh, max_age=_max_age(settings), invalidated=invalidated, stale_backends=stale_backends,
                report=report, progress=progress,
                priors=provider_plans.read_prior if provider_plans is not None else None,
                **_settle_backoff(settings),
            )
        if strict and report["partial"]:
            incomplete = "; ".join(sorted({_incomplete_read(p) for p in report["partial"]}))
            return RunResult("refused", {"actions": [], "summary": {}}, "", ir, observations,
                             message=f"--strict: incomplete observation ({incomplete}): drift cannot be asserted")
        progress.phase("reading collections")
        with perf.phase("observe.children"):
            children = observe_children(rows=row_data, backends=all_backends, clients=clients, registries=bundles,
                                        hmac_key=hmac_key, refresh=refresh)
        settings["_plain"] = {}  # hmac v → plaintext the planner hashed (15): executor, plan-file seal
        # 20 § Evaluation: provider functions through the run's providers (the
        # caller's Functions when it hands one: its memo and counters)
        functions = settings.get("_functions") or Functions(bundles)
        functions.providers = clients.get
        settings["_functions"] = functions
        reader = synth_readers[0]
        synth_reads = {s: [r.to_wire() for r in used.values()] for s, used in reader.rows_used.items()}
        progress.phase("planning")
        try:
            with perf.phase("plan"):
                artifact = make_plan(
                    ir, rows=[r.to_wire() for r in rows], registries=bundles, store_id=store_id, stack=stack,
                    observations=observations, open_entries=store.open_journal(stack), children=children,
                    settings=settings,
                    foreign_rows=_merge_foreign(foreign_rows, synth_reads), read_rows=synth_reads,
                    foreign_exports={s: v for s, v in reader.exports_versions.items() if v is not None},
                    exports_current=store.get_exports(stack)[0], readers=store.list_readers(stack),
                    secrets=secret_values, strict=strict, refresh=refresh,
                    providers={kind: c.binary_hash for kind, c in clients.items()}, backends=all_backends,
                    known_stacks=known_stacks, subtrees=targets,
                    # synth's emit validated this IR (06); --destroy's empty one is checked again (cheap)
                    ir_validated=not destroy, destroy=destroy, provider_plans=provider_plans,
                )
        except RemoteSecretError as exc:  # 16: another stack's secret this run may not read
            return RunResult("refused", {"actions": [], "summary": {}}, "", ir, observations, message=str(exc))
        except PlanError as exc:
            if exc.artifact is None or {d.code for d in exc.diagnostics} != {"plan.strict_findings"}:
                raise
            findings = exc.artifact["summary"]["strict_findings"]
            return RunResult("strict", exc.artifact, plan_hash(exc.artifact), ir, observations,
                             message=f"--strict: {len(findings)} strict finding(s): "
                                     + "; ".join(f"{f['kind']}: {f['message']}" for f in findings))
        artifact["summary"]["warnings"].extend(reader.warnings)  # moved rows followed (16)
        artifact["summary"]["warnings"].extend(settings.pop("_plan_warnings", []))  # state upgrades (19)
        artifact["summary"]["warnings"].extend(settings.pop("_adopt_warnings", []))  # a spent adoption file
        for item in report["partial"]:
            artifact["summary"]["warnings"].append({
                "message": f"incomplete observation of {item['type']} on {item['backend']} ({item['selector']}"
                           f"{_errors_of(item)}): no absence concluded, cached observations used"})
        if field_wanted(settings):  # 18 § In the plan artifact (M7.3): opt-in, covered by plan_hash
            with perf.phase("permissions"):
                field_ = _plan_permissions(artifact, clients, rows, foreign_rows, settings, keys, meta)
            if field_ is not None:
                artifact["permissions"] = field_
        if plan_only and plan_dir is not None and keys is not None and not no_secrets:
            _seal_literals(artifact, settings["_plain"], keys, store_id, stack)
        with perf.phase("plan.hash"):
            digest_ = plan_hash(artifact)
        checked = None
        if plan_only and settings.get("_check_permissions"):  # 18 § bdz plan --check-permissions
            with perf.phase("permissions.check"):
                checked = _plan_check(artifact, clients, auth, settings)
            denied = permission_findings(checked)
            if denied and strict:  # a strict finding: no plan file, as the others (09); never in a written artifact
                artifact["summary"]["strict_findings"].extend(
                    {"kind": "permission_denied", "backend": d["backend"], "phase": d["phase"],
                     "message": f"{d['principal'] or '(no principal)'} lacks {permission_line(d['requirement'])}"}
                    for d in denied)
                return RunResult("strict", artifact, digest_, ir, observations, permissions_check=checked,
                                 message=f"--strict: {len(denied)} permission(s) denied to the apply identities")
        if plan_only:
            with perf.phase("plan.write"):
                path = (str(write_plan(artifact, plan_dir, mac_key=None if settings["hmac_key"] is None else hmac_key))
                        if plan_dir is not None else None)
            return RunResult("planned", artifact, digest_, ir, observations, plan_path=path, permissions_check=checked)
        perf.count("actions", len(artifact["actions"]))
        if not artifact["actions"] and not needs_bookkeeping(artifact, store) and not settings.get("_upgrades"):
            return RunResult("finished", artifact, digest_, ir, observations, recovery=recovery)
        confirm = settings.get("_confirm")
        if confirm is not None and not confirm(artifact):
            return RunResult("declined", artifact, digest_, ir, observations, recovery=recovery,
                             message="apply declined: nothing changed")

        progress.phase("checking credentials")
        try:
            for backend_id in sorted(used):  # 10: apply credentials only now, checked before any mutation
                auth.ensure(backend_id, "apply")
        except (IdentityMismatch, CredentialError) as exc:
            return RunResult("refused", artifact, digest_, ir, observations, message=str(exc))
        run_id = settings.get("_run_id") or new_run_id()  # the reconciler's iteration names its run (17)
        # 03 § runs: the synth's inputs (none for a destroy from state: no program ran)
        synth_inputs = ({"ir_hash": last_synth[0].ir_hash, "lock_hash": last_synth[0].lock_hash}
                        if last_synth else {})
        settings["_run_fields"] = {**synth_inputs, **(settings.get("_run_fields") or {})}
        executor = Executor(
            store=store, clients=clients, backends=all_backends, ir=resolved, registries=bundles,
            store_id=store_id, stack=stack, secrets=secret_values, settings=settings, run_id=run_id,
            lease_ttl=float(settings.get("lease_ttl", 60.0)), observations=observations, children=children,
        )
        hook = settings.get("_before_execute")
        if hook is not None:
            # Test-only seam (EN-33): something changes in the cloud after the
            # observation the plan used and before the executor's calls.
            hook(artifact)
        with perf.phase("apply"):  # 08 step 4b (M7.3): the permissions pre-check, under the leases
            result = executor.execute(artifact, plan_hash=digest_, preflight=permissions_preflight(
                artifact, clients=clients, auth=auth, settings=settings))
        return RunResult(result.status, artifact, digest_, ir, observations, result, run_id, recovery,
                         message=result.refusal, permissions_check=result.permissions_check)
    finally:
        starting.close()



class _UpgradeRefused(Exception):
    """19 § State: a row newer than its provider code, or an upgrade the
    worker refused: the run is refused before any plan."""


def project_mark(spec: Mapping[str, Any]) -> dict[str, Any]:
    """A project provider's hello mark (19 § Types and the registry): its
    namespace emits the default backend ``{kind, config: {}}``. An SDK
    built-in also names itself (``"builtin": "command"``: the front-end's
    ``buldoz.command.Command`` finds its namespace by it) and its ``code``
    dirs (absolute: a callable command must lie under one, 19 §
    bdz.Command, PP4)."""
    mark: dict[str, Any] = {"project": True}
    project = str(spec.get("project") or "")
    if project.startswith("buldoz:"):
        mark["builtin"] = project.split(":", 1)[1]
        mark["code"] = [str(c) for c in spec.get("code") or []]
    return mark


def _upgrade_project_rows(rows: list[Any], row_data: dict[str, Any], bundles: Mapping[str, Bundle],
                          clients: Mapping[str, BackendClient], backends: Mapping[str, Any],
                          settings: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
    """19 § State (``project_providers.upgrade_rows``): the run plans with the
    upgraded rows; an apply writes them first (``settings["_upgrades"]``, the
    executor), a plan only shows them (a warning per row)."""
    import dataclasses

    from .backend import ProviderError
    from .project_providers import StateNewerThanCode, upgrade_rows

    try:
        upgraded = upgrade_rows(row_data, bundles, clients, backends)
    except StateNewerThanCode as exc:
        raise _UpgradeRefused(str(exc)) from None
    except ProviderError as exc:
        raise _UpgradeRefused(f"state upgrade refused by the provider: {exc}") from None
    if not upgraded:
        settings.pop("_upgrades", None)
        return rows, row_data
    settings["_upgrades"] = {r.address: {"data": upgraded[r.address], "row_version": r.row_version}
                             for r in rows if r.address in upgraded}
    notes = settings.setdefault("_plan_warnings", [])
    for address, data in sorted(upgraded.items()):
        before = row_data[address].get("provider_schema") or 1
        notes.append({"message": f"{address} ({data['type']}): state upgraded by its provider from schema_version "
                                 f"{before} to {data['provider_schema']} (19 § State); the apply writes it"})
    rows = [dataclasses.replace(r, data=upgraded[r.address]) if r.address in upgraded else r for r in rows]
    return rows, {**row_data, **upgraded}


def _plan_permissions(artifact: Mapping[str, Any], clients: Mapping[str, BackendClient], rows: list[Any],
                      foreign_rows: Mapping[str, list[Mapping[str, Any]]], settings: Mapping[str, Any],
                      keys: Keys | None, meta: Mapping[str, Any]) -> dict[str, Any] | None:
    """The artifact's ``permissions`` (18, M7.3): plan mode over the run's
    providers, the objects acted on narrowed by this run's rows, the
    instances' codecs, the store keys and the store's own requirements."""
    stack = str(artifact.get("stack"))
    by_stack: dict[str, list[Mapping[str, Any]]] = {s: list(r) for s, r in foreign_rows.items()}
    by_stack[stack] = [{"address": r.address, "data": r.data} for r in rows]
    objects, by_pid = plan_objects(by_stack)
    return plan_field(artifact, clients=clients, rows=objects, by_pid=by_pid,
                      codecs=settings.get("ownership_codecs"), meta=keys._meta()[0] if keys is not None else meta,
                      store_url=str(settings.get("_store_url") or ""),
                      check_with=check_requirement_phase(settings))


def _plan_check(artifact: Mapping[str, Any], clients: Mapping[str, BackendClient], auth: PhaseAuth,
                settings: Mapping[str, Any]) -> dict[str, Any]:
    """18 § plan --check-permissions: the artifact's observe, secrets and apply
    requirements against the principals that will run the apply
    (``permissions.principals``, an ``assume_role`` source's role, else the
    phase's ``WhoAmI`` when its credentials are here), checked with the
    ``check_with`` credentials."""
    conf = permissions_settings(settings)
    field_ = artifact.get("permissions") or {}
    backends = artifact.get("backends") or {}
    sources = {kind: source_of(kind, c) for kind, c in clients.items()}

    def principal_of(backend: str, phase: str) -> str | None:
        named = configured_principal(settings, backend, phase)
        if named:
            return named
        try:
            return auth.ensure(backend, phase).get("principal") or None
        except Exception:  # noqa: BLE001 - those credentials are not this job's: unknown
            return None

    for backend in sorted(backends):
        try:
            auth.ensure(backend, conf["check_with"])
        except Exception:  # noqa: BLE001 - the check then answers unknown
            pass
    return permissions_check(field_.get("requirements") or [], sources=sources, backends=backends,
                             principal_of=principal_of, check_with=conf["check_with"])


class _NoBackend(Exception):
    """``from_state``: a row does not say which backend instance it lives in."""


_STATE_ROWS = ("live", "partial", "tainted", "creating", "deleting", "moving")


def _recorded_backends(rows: list[Any], wanted: set[str] | None, *, hint: str) -> dict[str, dict[str, Any]]:
    """The backend instances the stack's rows were written through
    (``backend_config``, 03), for the ids in ``wanted`` (every id when None).
    A row without one (an older engine) or two rows of one id recording
    different configurations raise ``_NoBackend``; ``hint`` says what to do."""
    backends: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for row in rows:
        data = row.data
        backend_id = data.get("backend")
        if data.get("status") not in _STATE_ROWS or not isinstance(backend_id, str):
            continue
        if wanted is not None and backend_id not in wanted:
            continue
        record = data.get("backend_config")
        if not isinstance(record, Mapping) or not isinstance(record.get("kind"), str):
            missing.append(row.address)
        elif backends.setdefault(backend_id, dict(record)) != dict(record):
            raise _NoBackend(f"rows of backend {backend_id} record different configurations "
                             f"({row.address}): {hint}")
    if missing:
        raise _NoBackend(f"{', '.join(sorted(missing)[:5])}{' …' if len(missing) > 5 else ''}: written by an "
                         f"engine that did not record the row's backend instance; {hint}")
    return backends


def _state_ir(stack: str, rows: list[Any], bundles: Mapping[str, Bundle], entry: Path) -> dict[str, Any]:
    """The IR of a program declaring nothing, with the backend instances the
    stack's rows were written through (``bdz destroy`` from the state, ◆ DX
    audit E3). The ``program`` block says where it came from."""
    from buldoz_core import digest

    backends = _recorded_backends(rows, None, hint=(
        "fix the program and destroy with it (or apply it once, which records them)"))
    return {
        "ir_version": "0.1", "stack": stack,
        "program": {"entry": entry.name, "sources_hash": digest({}), "buldoz": "(state)", "python": "(state)"},
        "lock_hash": digest({}), "registries": {ns: b.root for ns, b in sorted(bundles.items())},
        "backends": backends, "resources": [], "outputs": {},
    }


def _whoami(auth: PhaseAuth, backend_ids: list[str], ir: dict[str, Any]) -> RunResult:
    """``bdz whoami`` (10, 13): every (backend, phase) handed its credentials
    and checked with ``WhoAmI``; a failure is reported per pair, not raised."""
    rows: list[dict[str, Any]] = []
    for backend_id in backend_ids:
        for phase in PROVIDER_PHASES:
            item: dict[str, Any] = {"backend": backend_id, "phase": phase}
            try:
                who = auth.ensure(backend_id, phase)
                item.update(ok=True, principal=who.get("principal", ""), identity=who.get("identity", {}))
            except (IdentityMismatch, CredentialError) as exc:
                item.update(ok=False, error=str(exc))
            rows.append(item)
    status = "whoami" if all(r["ok"] for r in rows) else "refused"
    failed = [f"{r['backend']} {r['phase']}: {r['error']}" for r in rows if not r["ok"]]
    return RunResult(status, {"actions": [], "summary": {"whoami": rows}}, "", ir, message="; ".join(failed))


def _merge_foreign(*sources: Mapping[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """Rows of other stacks the planner needs: alias sources (14) and rows the
    synth read through ``StackReference`` (16), one row per address."""
    merged: dict[str, dict[str, dict[str, Any]]] = {}
    for source in sources:
        for other, rows_ in source.items():
            for row in rows_:
                merged.setdefault(other, {}).setdefault(row["address"], row)
    return {other: list(by_address.values()) for other, by_address in merged.items()}


def _used_entries(ir: Mapping[str, Any], rows: Mapping[str, Mapping[str, Any]],
                  foreign_rows: Mapping[str, list[dict[str, Any]]], bundles: Mapping[str, Bundle]) -> dict[str, str]:
    """Type → entry hash of the registry entries this run uses: the types of
    the program's resources and of the rows it may act on (this stack's, the
    move sources'), as ``resolve`` pins them. A type no bundle knows is left
    to the planner's diagnostics."""
    refs = {str(n.get("type", "")) for n in ir.get("resources", [])}
    refs |= {str(d.get("type", "")) for d in rows.values() if d.get("status") != "gone"}
    refs |= {str(r["data"].get("type", "")) for rows_ in foreign_rows.values() for r in rows_
             if r["data"].get("status") != "gone"}
    out: dict[str, str] = {}
    for ref in refs:
        bundle = bundles.get(ref.split(":", 1)[0])
        if bundle is None:
            continue
        pinned, _ = pin_type(ref, bundle)
        if pinned is not None:
            out[pinned] = bundle.index[pinned]
    return out


def _used_functions(ir: Mapping[str, Any], bundles: Mapping[str, Bundle]) -> dict[str, str]:
    """``{ref: entry hash}`` of the provider functions the IR calls (20 §
    Hash check): the run's bundle of each namespace names the entry."""
    out = {}
    for ref in provider_function_refs(ir):
        bundle = bundles.get(ref.split("::", 1)[0])
        if bundle is not None and ref in bundle.index:
            out[ref] = bundle.index[ref]
    return out


def _alias_sources(store: Store, ir: Mapping[str, Any], stack: str,
                   known_stacks: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Rows of the other stacks the IR's aliases name (14): the planner finds
    move sources there and checks the refusals (children of exclusive
    parents need the whole stack's rows)."""
    stacks = sorted({a["stack"] for n in ir.get("resources", []) for a in n.get("aliases", [])
                     if a.get("stack") and a["stack"] != stack and a["stack"] in known_stacks})
    return {s: [r.to_wire() for r in store.list_resources(s, include_gone=True)] for s in stacks}


def _shown_path(path: str | Path) -> str:
    """``path`` relative to the working directory when under it (messages)."""
    try:
        return str(Path(path).resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        return str(path)


def run(program: str | Path, **kwargs: Any) -> RunResult:
    """Run ``program`` against a stack — see ``_run`` for the parameters.
    The result's message is redacted and carries the run's redactor (15 §
    Redaction: printers apply it to everything they output)."""
    settings = dict(kwargs.pop("settings", None) or {})
    redactor = settings.setdefault("_redactor", Redactor())
    synth = settings["_last_synth"] = []
    result = _run(program, settings=settings, **kwargs)
    if result.synth is None and synth:
        result.synth = synth[-1]
    result.message = redactor(result.message)
    result.redactor = redactor
    return result


# --------------------------------------------------------------------------- freshness (09)


def _errors_of(item: Mapping[str, Any]) -> str:
    """``": Throttled ThrottlingException after 8 attempts"``: why a read stayed
    incomplete (05 § observe ◆: retryable classes were read again first)."""
    errors = item.get("errors") or []
    if not errors:
        return ""
    attempts = max(int(e.get("attempts") or 1) for e in errors)
    return f": {describe_errors(errors)}" + (f" after {attempts} attempts" if attempts > 1 else "")


def _incomplete_read(item: Mapping[str, Any]) -> str:
    """One incomplete read, named for ``--strict``'s refusal."""
    return f"{item['backend']} {item['type']} {item['selector']}{_errors_of(item)}"


def _settle_backoff(settings: Mapping[str, Any]) -> dict[str, float]:
    """The executor's settle pauses (``retry_base``, ``consistency_cap``), for
    the reads of a lagging row at observe (EN-57)."""
    return {"retry_base": float(settings.get("retry_base", 0.05)),
            "consistency_cap": float(settings.get("consistency_cap", 5.0))}


def _max_age(settings: Mapping[str, Any]):
    """``settings["refresh"]``: ``{max_age, types: {type: {max_age}}}`` (13 ``[refresh]``)."""
    conf = settings.get("refresh") or {}
    default = parse_duration(conf["max_age"]) if "max_age" in conf else DEFAULT_MAX_AGE
    per_type = {t: parse_duration(v["max_age"]) for t, v in (conf.get("types") or {}).items() if "max_age" in v}
    return lambda type_name: per_type.get(type_name, default)


def _cursor_key(stack: str, backend_id: str) -> str:
    return f"{stack}/{backend_id}"


def _pull_events(store: Store, stack: str, backend_ids: list[str], backends: Mapping[str, Mapping[str, Any]],
                 clients: Mapping[str, BackendClient], invalidated: dict[str, _dt.datetime],
                 stale_backends: set[str], *, initialise: bool, advance: bool = False) -> dict[str, str]:
    """Read the change feed of every backend instance since its stored cursor
    (05 § events). Fills ``invalidated`` (pid → latest event time) and
    ``stale_backends`` (history lost). Returns the cursors to store: a new one
    where none was stored (``initialise``), every new one with ``advance``
    (``bdz refresh``, which has just rewritten every row it observed)."""
    meta, _ = store.meta()
    stored = meta.get("event_cursors") or {}
    out: dict[str, str] = {}
    for backend_id in backend_ids:
        spec = backends[backend_id]
        client = clients[spec["kind"]]
        key = _cursor_key(stack, backend_id)
        cursor = stored.get(key, "")
        feed = client.events(backend_id, spec.get("config", {}), cursor)
        if feed is None:
            continue
        if not cursor:
            # no history yet: every cached row is only as fresh as max_age says
            if initialise or advance:
                out[key] = feed["cursor"]
            continue
        if feed["expired"]:
            stale_backends.add(backend_id)
        for event in feed["events"]:
            at = event["at"]
            if event["pid"] not in invalidated or invalidated[event["pid"]] < at:
                invalidated[event["pid"]] = at
        if advance:
            out[key] = feed["cursor"]
    return out


def _save_cursors(store: Store, stack: str, cursors: Mapping[str, str]) -> None:
    """``meta.event_cursors`` (docs/plan/step11-drift.md): a CAS retry loop; the
    cursor is a freshness hint, so losing a race to another stack only costs reads."""
    for _ in range(10):
        meta, version = store.meta()
        merged = {**(meta.get("event_cursors") or {}), **cursors}
        if merged == meta.get("event_cursors"):
            return
        try:
            store.put_meta({**meta, "event_cursors": merged}, version)
            return
        except Conflict:
            continue


def _refresh(*, store: Store, stack: str, rows: Mapping[str, Mapping[str, Any]],
             backends: Mapping[str, Mapping[str, Any]], used: set[str], clients: Mapping[str, BackendClient],
             registries: Mapping[str, Bundle], codecs: Mapping[str, Any], store_id: str,
             hmac_key: tuple[str, bytes], settings: Mapping[str, Any], ir: dict[str, Any],
             targets: list[str] | None = None) -> RunResult:
    """``bdz refresh`` (13): observe every live row and write the observation
    back (observation-only writes: ``content_version`` unchanged, so approved
    plans stay valid, 08), under an exclusive lease, then advance the event
    cursors. No cloud mutation; an absent object is left to the next plan.
    ``targets`` (``--target``, 13): only the rows under them, under leases on
    those subtrees; the event cursors are then left alone (they cover the
    whole backend)."""
    keys = settings.get("_keys")
    run_id = new_run_id()
    holder = {"run_id": run_id, "host": socket.gethostname(), "pid": os.getpid()}
    subtrees = sorted(set(targets or [""]))
    leases: list[Any] = []
    for subtree in subtrees:
        try:
            leases.append(store.acquire(stack, subtree, "exclusive", holder, float(settings.get("lease_ttl", 60.0))))
        except BaseException:
            for held in leases:
                store.release(held)
            raise

    def fence(address: str) -> int:
        return max(lease.fence for lease in leases if covers(lease.subtree, address))

    try:
        store.begin_run({"run_id": run_id, "stack": stack, "kind": "refresh", "status": "running",
                         "subtrees": subtrees, "started_at": _now_iso(),
                         "actor": {"host": holder["host"], "pid": holder["pid"],
                                   "engine": "buldoz-engine (python)"}})
        # cursors first: an event after this pull is newer than the rows written below
        cursors = {} if targets else _pull_events(store, stack, sorted(used), backends, clients, {}, set(),
                                                  initialise=True, advance=True)
        live = {a: d for a, d in rows.items() if d.get("status") == "live"
                and any(covers(s, a) for s in subtrees)}
        # plain providers read from the rows' last provider states (05 § observe)
        priors = ProviderPlans(clients, backends, keys=keys, store_id=store_id, stack=stack,
                               redactor=settings.get("_redactor")).read_prior \
            if any(getattr(c, "plain", False) for c in clients.values()) else None
        with perf.phase("observe"):
            observations = observe(nodes={}, rows=live, backends=backends, clients=clients, registries=registries,
                                   codecs=codecs, store_id=store_id, stack=stack, hmac_key=hmac_key, refresh="full",
                                   progress=progress_of(settings), priors=priors, **_settle_backoff(settings))
        progress_of(settings).phase("writing observations")
        written = 0
        for address in sorted(live):
            obs = observations.get(address)
            if obs is None or obs.get("absent") or obs.get("cached") or obs.get("not_observable"):
                continue  # 19 § Not observable resources: refresh skips them
            row = store.get_resource(stack, address)
            if row.data.get("status") != "live" or row.data.get("pid") != obs.get("pid"):
                # the rows were read before the lease: a replace (or delete)
                # committed meanwhile — this observation is of another object
                continue
            # generated secrets: the row is their only copy (at any depth)
            observed = carry_enc(obs["properties"], row.data.get("observed"))
            data = {**row.data, "observed": observed, "observed_at": obs["at"],
                    "observed_via": obs.get("via", "read")}
            if obs.get("etag"):
                data["observed_etag"] = obs["etag"]
            if keys is not None and enc_fields(data):  # 15 § Keys: retired keys re-encrypted on write
                data = reencrypt(keys, data, store_id=store_id, src=(stack, address), dst=(stack, address),
                                 only_retired=True)
            store.put_resource(stack, address, data, row.row_version, fence(address), observation_only=True)
            written += 1
        if cursors:
            _save_cursors(store, stack, cursors)
        summary = {"refreshed": written, "absent": sorted(a for a, o in observations.items() if o.get("absent"))}
        skipped = sorted(a for a, o in observations.items() if o.get("not_observable"))
        if skipped:
            summary["not_observable"] = skipped
        store.end_run(run_id, "finished", summary)
    except BaseException:
        try:
            store.end_run(run_id, "failed", {})
        except Exception:  # noqa: BLE001 - the run record may not exist yet
            pass
        raise
    finally:
        for lease in leases:
            try:
                store.release(lease)
            except Exception:  # noqa: BLE001 - expired: nothing to release
                pass
    return RunResult("refreshed", {"actions": [], "summary": summary}, "", ir, observations, run_id=run_id)


def _now_iso() -> str:
    return _dt.datetime.now(_dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# --------------------------------------------------------------------------- keys (15, step 14)


def run_keys(store: Any, store_id: str, settings: Mapping[str, Any], auth: Any, *, create: bool,
             secrets: bool) -> Keys | None:
    """The store keys of a run: None when no KEK is configured and the store
    has no keys (the legacy development mode: a fixed HMAC key, generated
    secrets kept only through sinks — 15 is not in force)."""
    enc = dict(settings.get("encryption") or {})
    keys = Keys(store, store_id, keks={
        "passphrase": PassphraseKek(enc.get("passphrase") or passphrase()),
        "kms": ProviderKek(auth),
    }, kek=enc.get("kek"), mode=enc.get("mode"), create=create, secrets=secrets,
        allowed_keks=enc.get("allowed_keks") or ())
    return keys if keys.configured else None


def _run_hmac_key(settings: Mapping[str, Any], keys: Keys | None, no_secrets: bool, *,
                  plan_only: bool = False, store: Any = None,
                  create_dev: bool | None = None) -> tuple[str, bytes] | None:
    """An explicit ``settings["hmac_key"]`` (tests) wins; then the store's
    active HMAC key (created by the first apply); None for ``--no-secrets``
    with store keys (15 § Plan without secrets). A store without store keys
    uses its own random ``meta.dev_hmac_key`` (created here for an older
    store when ``create_dev``, default: not ``plan_only``); only an older
    store that has none yet (a plan, an applied plan file) falls back to
    the public legacy key."""
    if "hmac_key" in settings and settings["hmac_key"] is not None:
        key = settings["hmac_key"]
        return settings.get("hmac_key_id", _DEFAULT_HMAC[0]), key.encode() if isinstance(key, str) else key
    if keys is None:
        if store is None:
            return _DEFAULT_HMAC
        create = (not plan_only) if create_dev is None else create_dev
        return dev_hmac_key(store, create=create) or _DEFAULT_HMAC
    if no_secrets:
        return None
    found = keys.hmac_key()
    if found is None and plan_only:
        # a plan writes nothing (10): before the first apply creates the keys,
        # rows (if any) were written in the legacy mode — compare with its key
        return _DEFAULT_HMAC
    if found is None:
        raise EncryptionError("keys_missing", "the store has no HMAC key yet: run `bdz state keys init` (or an apply)")
    return found


def _seal_literals(artifact: dict[str, Any], plain: Mapping[str, Any], keys: Keys, store_id: str,
                   stack: str) -> None:
    """Plan files (08, 15): every sensitive literal (or value derived from
    secrets) an action sends travels encrypted under the stack's data key in
    ``sealed``, keyed by its HMAC — the plaintexts the planner hashed."""
    from .planfile import _sensitive_literals

    sealed: dict[str, Any] = {}
    for action in artifact.get("actions", []):
        for path in _sensitive_literals(action.get("after")):
            value: Any = action["after"]
            for step in path:
                value = value[step]
            h = value.get("v") if value.get("$t") == "hmac" else None
            if h and h in plain and h not in sealed:
                sealed[h] = keys.encrypt(stack, [store_id, stack, "plan", artifact["nonce"], h], plain[h])
    if sealed:
        artifact["sealed"] = dict(sorted(sealed.items()))
