"""``buldoz`` / ``bdz``: the command line (13, step 18, docs/plan/step18-cli.md).

Every command resolves the project (``config.load_project``: ``buldoz.toml``,
``[env.<name>]``, variables, flags), opens the store and calls the engine's
Python API (``run``, ``apply_plan``, ``rebuild``, ``state_cmd``, ``remote``).
Human output by default; ``--json`` prints JSON-lines events on stdout, the
last one ``{"event": "exit", "code": N}``. Everything printed goes through
the run's ``Redactor`` (15 § Redaction).

Exit codes (13): 0 success / nothing to do · 1 error · 2 changes planned
(``plan --detailed-exitcode``) · 3 strict findings · 4 stale plan or plan
already applied · 5 lease held by another run · 6 apply finished with some
actions failed, stale, exceeded or blocked.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import perf

if TYPE_CHECKING:
    from buldoz_store.api import Store

    from .config import Project

# Start time matters (`bdz --help`, `bdz --version` < 50 ms): the engine, the
# store, gRPC, cryptography… are imported by the commands that use them, never
# at module level.

__all__ = ["main"]

EXIT_OK, EXIT_ERROR, EXIT_CHANGES, EXIT_STRICT, EXIT_STALE, EXIT_LOCKED, EXIT_PARTIAL = range(7)


class CliError(Exception):
    def __init__(self, message: str, code: int = EXIT_ERROR):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- output


class Output:
    """Human text or JSON-lines events, both redacted."""

    def __init__(self, as_json: bool, verbose: int = 0):
        self.json = as_json
        self.verbose = verbose
        self.synth_shown = False  # the program's output, once per command (◆ DX audit E10)
        self.streamed: set[str] = set()  # action ids whose outcome was printed as it ended (◆ DX audit E5)
        from .crypto import Redactor

        self.redactor: Callable[[str], str] = Redactor()
        self.status: Any = None  # the status line (13 § Status line), once an engine run starts

    def paused(self) -> Any:
        """``with out.paused():`` around a prompt: no status line meanwhile."""
        if self.status is None:
            import contextlib

            return contextlib.nullcontext()
        return self.status.paused()

    def progress(self) -> Any:
        """The engine's progress sink (``settings["_progress"]``): the status
        line's state when the line shows (13 § Status line), else a no-op."""
        from .progress import OFF, Progress, StatusLine, line_settings

        if self.status is not None:
            return self.status.progress
        mode = line_settings(os.environ, tty=getattr(sys.stderr, "isatty", bool)(), as_json=self.json)
        if mode is None:
            return OFF
        self.status = StatusLine(Progress(), **mode, redact=lambda text: self.redactor(text)).start()
        return self.status.progress

    def close(self) -> None:
        """Erase the status line and show the cursor again."""
        status, self.status = self.status, None
        if status is not None:
            status.stop()

    def use(self, redactor: Any) -> None:
        if redactor is not None:
            self.redactor = redactor

    def text(self, message: str) -> None:
        if not self.json and message:
            print(self.redactor(message), flush=True)

    def event(self, kind: str, **data: Any) -> None:
        if self.json:
            line = json.dumps({"event": kind, **data}, ensure_ascii=False, sort_keys=True, default=str)
            print(self.redactor(line), flush=True)

    def error(self, message: str) -> None:
        if self.json:
            self.event("error", message=message)
        else:
            print(f"error: {self.redactor(message)}", file=sys.stderr, flush=True)

    def warn(self, message: str) -> None:
        if self.json:
            self.event("warning", message=message)
        else:
            print(f"warning: {self.redactor(message)}", file=sys.stderr, flush=True)

    def program(self, lines: list[str]) -> None:
        """What the program said (``synth:`` lines), on stderr: stdout stays
        the command's own output (the IR of ``bdz synth``, a plan)."""
        if not self.json:
            for line in lines:
                print(self.redactor(line), file=sys.stderr, flush=True)


class _LogLines(logging.Handler):
    """``-v``: the engine's log lines (a read retried, 05 § observe ◆; a
    perpetual-diff suspect) on stderr, redacted; ``--json``: ``log`` events."""

    LOGGER = "buldoz.engine"

    def __init__(self, out: Output):
        super().__init__(logging.INFO)
        self.out = out
        self._level = logging.NOTSET

    @classmethod
    def attach(cls, out: Output) -> _LogLines:
        handler = cls(out)
        logger = logging.getLogger(cls.LOGGER)
        handler._level = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        return handler

    def detach(self) -> None:
        logger = logging.getLogger(self.LOGGER)
        logger.removeHandler(self)
        logger.setLevel(self._level)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a bad format string must not stop the run
            self.handleError(record)
            return
        level = record.levelname.lower()
        if self.out.json:
            self.out.event("log", level=level, logger=record.name, message=message)
        else:
            print(self.out.redactor(f"{level}: {message}"), file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- helpers


def _runtime_or_default(args: argparse.Namespace) -> str:
    """The project's ``runtime`` for display spelling (13 § Program spelling);
    ``python`` when the command runs outside a project (a plan file is
    self-contained)."""
    from .config import ConfigError

    try:
        return _project(args).runtime
    except (CliError, ConfigError):
        return "python"


def _project(args: argparse.Namespace) -> Project:
    from .config import ConfigError, load_project

    overrides: dict[str, str] = {}
    for item in args.config or []:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise ConfigError(f"-c {item!r}: expected key=value")
        overrides[key] = value
    return load_project(args.directory, env=args.env, config=overrides, stack=args.stack, store=args.store,
                        locked=True if args.locked else None)


def open_store(url: str, *, create: bool = True) -> Store:
    """``sqlite:<path>`` (created on first use: a local store **(proposal)**)
    or ``s3://bucket/prefix?…`` (needs ``bdz state init``). A store left
    partial by an unfinished ``bdz state copy`` is refused."""
    from buldoz_store.api import NotFound

    from .state_copy import PartialCopy, refuse_partial

    store: Store
    try:
        if url.startswith("s3://"):
            from buldoz_store.s3 import S3Store

            store = S3Store.open(url, auto_init=False)
        else:
            from buldoz_store.sqlite import SQLiteStore

            path = Path(url.removeprefix("sqlite:"))
            if create:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            store = SQLiteStore.open(path, auto_init=create)
    except NotFound as exc:
        raise CliError(str(exc)) from None
    try:
        refuse_partial(store.meta()[0], url)
    except PartialCopy as exc:
        store.close()
        raise CliError(str(exc)) from None
    return perf.wrap_store(store)


def env_secrets(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """``env:NAME`` secret refs (01) of local runs, from this process's
    environment. Only the values a run uses are read (and redacted)."""
    environ = os.environ if environ is None else environ
    return {f"env:{name}": value for name, value in environ.items()}


def _engine_args(project: Project, args: argparse.Namespace, out: Output, *, plan_file: bool = False
                 ) -> dict[str, Any]:
    """The engine call's arguments. The run's redactor is made here and used by
    ``out`` from now on: what is printed before the run returns (the plan
    shown for confirmation, an exception's message) is redacted too (15).
    ``plan_file``: for ``bdz apply <plan>`` (``Project.providers``: no
    project worker starts before the plan's pins are checked)."""
    from .crypto import Redactor

    secrets = env_secrets()
    settings = project.settings()
    settings["_redactor"] = Redactor()
    out.use(settings["_redactor"])
    settings["_on_synth"] = _synth_output_once(out)
    settings["_on_outcome"] = _stream_outcome(out)
    settings["_progress"] = out.progress()
    if getattr(args, "lock_timeout", None):
        from .observe import parse_duration

        settings["lock_timeout"] = parse_duration(args.lock_timeout)
    settings["_store_url"] = project.store_url  # the store's own requirements in the plan's permissions (18)
    if getattr(args, "permissions_check", None):  # `bdz apply --permissions-check` (18 § Pre-apply check)
        settings["_permissions_check"] = args.permissions_check
    return {
        "stack": project.stack, "providers": project.providers(plan_file=plan_file),
        "registries": project.registries,
        "project": project.name, "config": project.config, "secrets": secrets, "settings": settings,
        # synth's secret() checks a ref exists: env refs and the refs [config] declares
        "answers": {"secrets": sorted(set(secrets) | set(project.secret_refs()))},
        "mode": project.mode, "lock_path": project.lock_path, "synth_timeout": project.synth_timeout,
    }


def _ask_passphrase(out: Output, prompt: str, *, confirm: bool = False) -> str | None:
    """A passphrase typed on the terminal (◆ DX audit E2); None without one
    (``--json``, CI): the caller then says to set ``BULDOZ_PASSPHRASE``."""
    if out.json or not sys.stdin.isatty():
        return None
    import getpass

    with out.paused():
        first = getpass.getpass(prompt)
        if not first:
            raise CliError("empty passphrase: nothing done")
        if confirm and getpass.getpass("Same passphrase again: ") != first:
            raise CliError("the passphrases differ: nothing done")
    return first


def _passphrase(store: Store, args: argparse.Namespace, out: Output, settings: dict[str, Any]) -> None:
    """A store whose keys are wrapped by a passphrase KEK (15) needs the
    passphrase: ``BULDOZ_PASSPHRASE``, else typed on the terminal (asked
    once per command) into ``settings.encryption.passphrase``."""
    from .environment import passphrase

    typed = getattr(args, "_passphrase", None)
    if typed is None and passphrase() is None:
        meta, _ = store.meta()
        enc = meta.get("encryption") or {}
        keks = [enc.get("kek"), *(k.get("kek") for k in [*(enc.get("keys") or []), *(meta.get("hmac_keys") or [])])]
        if any(isinstance(k, str) and k.startswith("passphrase:") for k in keks):
            typed = _ask_passphrase(out, "Passphrase of the store keys (or set BULDOZ_PASSPHRASE): ")
            args._passphrase = typed
    if typed:
        settings["encryption"] = {**(settings.get("encryption") or {}), "passphrase": typed}


def _run(project: Project, args: argparse.Namespace, out: Output, store: Store, **kwargs: Any) -> Any:
    from .run import run

    engine = _engine_args(project, args, out)
    if not kwargs.get("no_secrets"):
        _passphrase(store, args, out, engine["settings"])
    engine["settings"].update(kwargs.pop("settings_extra", None) or {})
    # the export values known at plan, filled by the planner (◆ DX audit E4)
    values = engine["settings"].setdefault("_export_values", {})
    result = run(project.entry, store=store, **engine, **kwargs)
    result.export_values = values
    out.use(result.redactor)
    return result


def _stream_outcome(out: Output) -> Callable[[Any], None]:
    """``settings["_on_outcome"]`` (◆ DX audit E5): one line per action as it
    ends, in completion order, with its duration; the final report lists
    only the rest (blocked before starting, stale)."""
    def show(outcome: Any) -> None:
        output = list(getattr(outcome, "output", None) or [])
        if out.json:
            # 19 § The worker (PP4-2): a project worker's lines are `log` events —
            # live with -v (the engine's log lines), else here, naming the action
            if not out.verbose:
                for line in output:
                    out.event("log", level="info", logger="buldoz.engine.project", message=line,
                              action=outcome.id, address=outcome.address)
            return
        if outcome.status in ("pending", "stale"):
            return
        from .render import render_outcome

        out.streamed.add(outcome.id)
        # the folded tail of a project worker's lines; -v printed them all as they came
        out.text(render_outcome(outcome.to_dict(), output=None if out.verbose else output))

    return show


def _stack_outputs(project: Project, store: Store, args: argparse.Namespace, out: Output) -> dict[str, Any] | None:
    """The stack's export values after an apply, as ``bdz output`` prints
    them (sensitive ones masked, ◆ DX audit E5); None when they cannot be
    evaluated (the apply's own report stands)."""
    from buldoz_core.registry import Bundle

    from .remote import output_values

    try:
        meta, _ = store.meta()
        full = (meta.get("encryption") or {}).get("mode") == "full"
        bundles = {ns: Bundle.open(path) for ns, path in project.registries.items()}
        with _keys_session(project, store, args, secrets=full, out=out) as (keys, view):
            return output_values(view, project.stack, bundles=bundles, store_id=meta["store_id"], keys=keys,
                                 reveal=False, secrets=env_secrets())
    except Exception:  # noqa: BLE001 - e.g. an export over a value the cache does not hold
        return None


def _with_values(exports: list[Mapping[str, Any]], values: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The plan event's export changes, each with its ``value`` when known at plan (◆ DX audit E4)."""
    return [{**e, "value": values[e["name"]]} if e.get("name") in values else dict(e) for e in exports]


def _action_brief(action: Mapping[str, Any]) -> dict[str, Any]:
    return {k: action[k] for k in ("id", "kind", "address", "type", "reason", "not_observable") if k in action}


def _changes(plan: Mapping[str, Any]) -> dict[str, int]:
    """What a plan changes: resource actions and the export changes its apply
    writes (none under ``--target``). Either makes it a planned change (exit 2
    with ``--detailed-exitcode``, 13)."""
    from .render import export_changes

    return {"resources": len(plan.get("actions") or []), "exports": len(export_changes(plan))}


def _plan_event(out: Output, result: Any) -> None:
    values = getattr(result, "export_values", None) or {}
    out.event("plan", status=result.status, plan_hash=result.plan_hash, plan_path=result.plan_path,
              stack=result.plan.get("stack"), subtrees=result.plan.get("subtrees"),
              actions=[_action_brief(a) for a in result.actions], summary=result.plan.get("summary", {}),
              exports=_with_values(result.plan.get("exports", []), values), changes=_changes(result.plan))


def _show_plan(out: Output, result: Any, runtime: str = "python") -> None:
    from .render import render_plan

    _plan_event(out, result)
    out.text(render_plan(result.plan, plan_hash=result.plan_hash, plan_path=result.plan_path, verbose=out.verbose,
                         runtime=runtime, export_values=getattr(result, "export_values", None)))


def _permissions_event(out: Output, check: Mapping[str, Any] | None) -> None:
    """``permissions.check`` (18 § CLI): before the plan's or apply's summary."""
    if check is not None:
        out.event("permissions.check", **check)


def _show_check(out: Output, check: Mapping[str, Any] | None) -> None:
    """``bdz plan --check-permissions``: the "Permissions" section."""
    if check is None:
        return
    from .permissions import check_text

    _permissions_event(out, check)
    out.text("\n" + check_text(check, verbose=out.verbose))


def _apply_exit(result: Any) -> int:
    status = result.status
    if status in ("finished", "refreshed", "planned"):
        return EXIT_OK
    if status in ("stale", "already_applied"):
        return EXIT_STALE
    if status == "strict":
        return EXIT_STRICT
    if status == "failed" and result.execution is not None and not result.execution.aborted:
        return EXIT_PARTIAL
    return EXIT_ERROR


def _report_apply(out: Output, result: Any, values: Mapping[str, Any] | None = None) -> int:
    """``values``: the stack's export values after the apply (◆ DX audit
    E5), printed as ``bdz output`` does; --json: ``apply.outputs``."""
    from .render import render_outcomes

    code = _apply_exit(result)
    warnings = list(result.execution.warnings) if result.execution is not None else []
    exports = list(result.execution.exports) if result.execution is not None else []
    _permissions_event(out, getattr(result, "permissions_check", None))
    out.event("apply", status=result.status, run_id=result.run_id, plan_hash=result.plan_hash,
              outcomes=result.outcomes, stale=result.execution.stale if result.execution is not None else [],
              warnings=warnings, exports=exports, message=result.message,
              **({"outputs": dict(values)} if values is not None else {}))
    if result.outcomes or exports:
        out.text(render_outcomes(result.outcomes, result.status, exports, shown=out.streamed.__contains__,
                                 values=values))
    elif result.status == "finished":
        out.text("No changes. Nothing to apply.")
    for warning in warnings:
        out.warn(warning.get("message", str(warning)))
    if result.execution is not None and result.execution.stale:
        out.text("Stale plan: " + "; ".join(f"{c.get('kind')} {c.get('address', c.get('stack', ''))}"
                                            for c in result.execution.stale))
    if result.message and code != EXIT_OK:
        out.error(result.message)
    return code


def _with_store(project: Project, create: bool = True) -> Store:
    return open_store(project.store_url, create=create)


# --------------------------------------------------------------------------- commands


INIT_TOML = """\
[project]
name = "{name}"
runtime = "python"
entry = "main.py"
stack = "{name}-{{stage}}"

[config]
stage = "dev"

[store]
url = "sqlite:.buldoz/state.db"

[registries]
# aws = "2026.12"

[providers]
# aws = {{ source = "buldoz/aws" }}
"""

INIT_MAIN = '''\
"""Buldoz program: declare resources here (12)."""
from buldoz import Config

config = Config()
'''


def cmd_init(args: argparse.Namespace, out: Output) -> int:
    from .config import CONFIG_FILE

    root = Path(args.directory or ".").resolve()
    root.mkdir(parents=True, exist_ok=True)
    toml = root / CONFIG_FILE
    if toml.exists():
        raise CliError(f"{toml} already exists")
    name = args.name or re.sub(r"[^a-z0-9-]", "-", root.name.lower()).strip("-") or "infra"
    toml.write_text(INIT_TOML.format(name=name), "utf-8")
    created = [CONFIG_FILE]
    main = root / "main.py"
    if not main.exists():
        main.write_text(INIT_MAIN, "utf-8")
        created.append("main.py")
    ignore = root / ".gitignore"
    lines = ignore.read_text("utf-8").splitlines() if ignore.exists() else []
    if ".buldoz/" not in lines:
        ignore.write_text("\n".join([*lines, ".buldoz/"]) + "\n", "utf-8")
        created.append(".gitignore")
    out.event("init", root=str(root), created=created)
    out.text(f"Initialized {name} in {root} ({', '.join(created)})")
    return EXIT_OK


def cmd_import_terraform(args: argparse.Namespace, out: Output) -> int:
    from .tfimport_cli import cmd_import_terraform as command

    return command(args, out)


def cmd_synth(args: argparse.Namespace, out: Output) -> int:
    project = _project(args)
    store = _with_store(project)
    try:
        result = _run(project, args, out, store, synth_only=True)
    finally:
        store.close()
    if result.status != "synthesized":
        raise CliError(result.message or f"synth {result.status}")
    text = json.dumps(result.ir, indent=2, sort_keys=True, ensure_ascii=False)
    if args.out:
        Path(args.out).write_text(text + "\n", "utf-8")
        out.text(f"IR written to {args.out}")
    elif not out.json:
        out.text(text)
    out.event("synth", ir_hash=result.synth.ir_hash, lock_hash=result.synth.lock_hash, out=args.out,
              ir=None if args.out else result.ir)
    return EXIT_OK


def _targets(args: argparse.Namespace) -> list[str] | None:
    return list(args.target) if getattr(args, "target", None) else None


def _first_use_keys(project: Project, store: Store, args: argparse.Namespace, out: Output) -> bool:
    """◆ DX audit E2: a plan file carries sensitive literals only sealed
    (``planfile.sensitive_literal``), which needs store keys. On a local
    store that holds nothing yet (made on first use by this very command),
    create them with a passphrase KEK — ``BULDOZ_PASSPHRASE``, else typed
    twice on the terminal — as ``bdz state init --kek passphrase`` would,
    and say so. True when created (the plan is made again: its HMACs must be
    under the new key). Never for a shared (S3) store, a store with rows,
    runs or exports, or without a passphrase: the caller then names the
    command to run."""
    from .environment import passphrase
    from .state_cmd import has_store_keys, init_passphrase_keys

    if not project.store_url.startswith("sqlite:") or has_store_keys(store.meta()[0]) or store.list_stacks():
        return False
    why = ("This plan sends sensitive values, which a plan file carries only encrypted: the store needs its "
           "keys.")
    typed = None
    if passphrase() is None:
        if out.json or not sys.stdin.isatty():
            return False
        out.text(why + " They are wrapped by a passphrase (a passphrase KEK).")
        typed = _ask_passphrase(out, "Passphrase for the new store keys: ", confirm=True)
        args._passphrase = typed
        why = ""
    init_passphrase_keys(store, settings=project.settings(), stacks=[project.stack], passphrase=typed)
    meta, _ = store.meta()
    out.event("state_keys_created", store_id=meta["store_id"], url=project.store_url, kek="passphrase")
    out.text(f"{why + ' ' if why else ''}Store keys created in {project.store_url} (passphrase KEK, as `bdz "
             "state init --kek passphrase`): every command on this store now needs the same passphrase "
             "(BULDOZ_PASSPHRASE).")
    return True


def _keys_needed(project: Project, exc: Exception) -> str:
    """The exact commands when the store keys could not be made on first use."""
    if project.store_url.startswith("s3://"):
        how = "`bdz state init --kek passphrase` (or a kms: KEK for a shared store, 15 § Keys)"
    else:
        how = "`BULDOZ_PASSPHRASE=<passphrase> bdz state init --kek passphrase`"
    return (f"the plan sends sensitive values ({getattr(exc, 'where', '') or '?'}): a plan file carries them only "
            f"encrypted with the store keys, and this store has none. Create them with {how}, then plan again "
            "(or `bdz apply` without a plan file, which carries nothing).")


def cmd_plan(args: argparse.Namespace, out: Output) -> int:
    from .planfile import PlanFileError
    from .state_cmd import has_store_keys

    project = _project(args)
    store = _with_store(project)
    try:
        def plan() -> Any:
            return _run(project, args, out, store, plan_only=True, strict=args.strict, refresh=args.refresh,
                        no_secrets=args.no_secrets, plan_dir=args.out or project.plans_dir,
                        targets=_targets(args), destroy=args.destroy,
                        settings_extra={"_check_permissions": True} if args.check_permissions else None)

        try:
            result = plan()
        except PlanFileError as exc:
            if exc.code != "planfile.sensitive_literal" or args.no_secrets:
                raise
            if not _first_use_keys(project, store, args, out):
                if has_store_keys(store.meta()[0]):
                    raise
                raise CliError(_keys_needed(project, exc)) from None
            result = plan()
    finally:
        store.close()
    if result.status == "refused":
        raise CliError(result.message)
    _show_plan(out, result, project.runtime)
    _show_check(out, result.permissions_check)
    if result.status == "strict":
        out.error(result.message)
        return EXIT_STRICT
    if result.permissions_check is not None:  # without --strict a denial is a warning (18 § plan --check-permissions)
        from .permissions import findings

        denied = findings(result.permissions_check)
        if denied:
            out.warn(f"{len(denied)} permission{'' if len(denied) == 1 else 's'} this plan needs "
                     f"{'is' if len(denied) == 1 else 'are'} denied to the apply identities (Permissions above)")
    return EXIT_CHANGES if args.detailed_exitcode and any(_changes(result.plan).values()) else EXIT_OK


def _confirming(out: Output, args: argparse.Namespace, state: dict[str, Any],
                runtime: str = "python") -> dict[str, Any]:
    """The run settings of ``bdz apply`` / ``bdz destroy`` without a plan file."""
    confirm = _confirm(out, args, state, runtime)
    return {"_confirm": confirm, "_export_values": state["values"]}


def _confirm(out: Output, args: argparse.Namespace, state: dict[str, Any],
             runtime: str = "python") -> Callable[[Mapping[str, Any]], bool]:
    """The confirmation of ``bdz apply`` without a plan file. Pass
    ``_export_values: state["values"]`` with it: the planner fills it."""
    from .plan import plan_hash
    from .render import render_plan

    values = state.setdefault("values", {})

    def confirm(artifact: Mapping[str, Any]) -> bool:
        digest_ = plan_hash(artifact)
        state["plan_hash"] = digest_
        out.event("plan", status="planned", plan_hash=digest_, stack=artifact.get("stack"),
                  subtrees=artifact.get("subtrees"), actions=[_action_brief(a) for a in artifact.get("actions", [])],
                  summary=artifact.get("summary", {}), exports=_with_values(artifact.get("exports", []), values),
                  changes=_changes(artifact))
        out.text(render_plan(artifact, plan_hash=digest_, verbose=out.verbose, runtime=runtime,
                             export_values=values))
        if args.expect_hash and args.expect_hash != digest_:
            state["stale"] = f"the plan is {digest_}, not the expected {args.expect_hash}: nothing applied"
            return False
        if args.yes:
            return True
        if out.json or not sys.stdin.isatty():
            state["declined"] = "no terminal to confirm: pass --yes (or apply a plan file)"
            return False
        with out.paused():
            answer = input("Apply these changes? Type 'yes' to confirm: ")
        if answer.strip() != "yes":
            state["declined"] = "apply declined: nothing changed"
            return False
        return True

    return confirm


def cmd_apply(args: argparse.Namespace, out: Output) -> int:
    project = _project(args)
    store = _with_store(project)
    try:
        if args.plan:
            from .apply import apply_plan

            if args.target or args.destroy or args.strict:
                raise CliError("--target, --destroy and --strict are fixed when the plan is made, not at apply")
            engine = _engine_args(project, args, out, plan_file=True)
            _passphrase(store, args, out, engine["settings"])
            result = apply_plan(args.plan, store=store, providers=engine["providers"], secrets=engine["secrets"],
                                settings=engine["settings"], expect_hash=args.expect_hash)
            out.use(result.redactor)
            return _report_apply(out, result, _applied_outputs(project, store, args, out, result))
        state: dict[str, Any] = {}
        result = _run(project, args, out, store, strict=args.strict, refresh=args.refresh, targets=_targets(args),
                      destroy=args.destroy, settings_extra=_confirming(out, args, state, project.runtime))
        values = _applied_outputs(project, store, args, out, result)
    finally:
        store.close()
    return _apply_result(out, result, state, values, project.runtime)


def _applied_outputs(project: Project, store: Store, args: argparse.Namespace, out: Output,
                     result: Any) -> dict[str, Any] | None:
    """The export values to end an apply's report with (◆ DX audit E5):
    when it ran (actions or export changes)."""
    if result.execution is None or not (result.outcomes or result.execution.exports):
        return None
    return _stack_outputs(project, store, args, out)


def _apply_result(out: Output, result: Any, state: Mapping[str, Any], values: Mapping[str, Any] | None,
                  runtime: str = "python") -> int:
    """``bdz apply`` / ``bdz destroy`` without a plan file: the run's result."""
    if result.status == "declined":
        if "stale" in state:
            out.error(state["stale"])
            return EXIT_STALE
        out.error(state.get("declined") or result.message)
        return EXIT_ERROR
    if result.status == "strict":
        _show_plan(out, result, runtime)
        out.error(result.message)
        return EXIT_STRICT
    if result.status == "refused":
        if result.execution is not None:  # the permissions pre-check (08 step 4b): the run is recorded
            return _report_apply(out, result, values)
        raise CliError(result.message)
    if result.status == "finished" and not result.actions and "plan_hash" not in state:
        _show_plan(out, result, runtime)
    return _report_apply(out, result, values)


def cmd_destroy(args: argparse.Namespace, out: Output) -> int:
    """``bdz destroy`` (◆ DX audit E3): ``apply --destroy`` under its own
    name. When the program does not synthesize, the stack is destroyed from
    its state (the backend instances its rows recorded), after a
    confirmation that names the synth error; ``--from-state`` skips the
    program, and is required for that with ``--yes``: a script must not
    fall back silently."""
    from .synth import SynthError

    project = _project(args)
    store = _with_store(project)
    try:
        state: dict[str, Any] = {}
        common = {"strict": False, "refresh": args.refresh, "targets": _targets(args), "destroy": True}
        synth_error = None
        if args.from_state:
            result = _run(project, args, out, store, from_state=True,
                          settings_extra=_confirming(out, args, state, project.runtime), **common)
        else:
            try:
                result = _run(project, args, out, store, settings_extra=_confirming(out, args, state, project.runtime),
                              **common)
            except SynthError as exc:
                synth_error = exc
        if synth_error is not None:
            report = program_report(synth_error)
            program_output(out, synth_error, skip=report)
            why = str(report["message"]).rstrip() if report is not None else str(synth_error)
            if args.yes or out.json or not sys.stdin.isatty():
                raise CliError(f"{why}\nThe program does not synthesize: nothing destroyed. `bdz destroy "
                               "--from-state` destroys the stack from its state (the resources and backend "
                               "instances its rows recorded).")
            out.warn(f"the program does not synthesize:\n{why}")
            out.text("Destroying from the stack's state instead (the resources and backend instances its rows "
                     "recorded). Review the plan below.")
            result = _run(project, args, out, store, from_state=True,
                          settings_extra=_confirming(out, args, state, project.runtime), **common)
        values = _applied_outputs(project, store, args, out, result)
    finally:
        store.close()
    return _apply_result(out, result, state, values, project.runtime)


def cmd_show(args: argparse.Namespace, out: Output) -> int:
    from .render import render_plan, render_row

    path = Path(args.what)
    if path.is_file():
        from .planfile import load_plan

        artifact, digest_ = load_plan(path)
        out.event("plan", plan_hash=digest_, plan_path=str(path), stack=artifact.get("stack"),
                  actions=[_action_brief(a) for a in artifact.get("actions", [])], summary=artifact.get("summary"),
                  exports=artifact.get("exports", []), changes=_changes(artifact))
        out.text(render_plan(artifact, plan_hash=digest_, plan_path=str(path), verbose=out.verbose,
                             runtime=_runtime_or_default(args)))
        return EXIT_OK
    return _state_show(args, out, args.what, reveal=False, render=render_row)


def cmd_refresh(args: argparse.Namespace, out: Output) -> int:
    project = _project(args)
    store = _with_store(project)
    try:
        result = _run(project, args, out, store, refresh_only=True, targets=_targets(args))
    finally:
        store.close()
    if result.status != "refreshed":
        raise CliError(result.message or f"refresh {result.status}")
    summary = result.plan.get("summary", {})
    out.event("refresh", run_id=result.run_id, **summary)
    out.text(f"Refreshed {summary.get('refreshed', 0)} row(s)"
             + (f"; absent in the cloud: {', '.join(summary['absent'])}" if summary.get("absent") else ""))
    return EXIT_OK


def cmd_recover(args: argparse.Namespace, out: Output) -> int:
    project = _project(args)
    store = _with_store(project)
    try:
        result = _run(project, args, out, store, recover_only=True)
    finally:
        store.close()
    report = result.recovery.to_dict() if result.recovery is not None else {}
    out.event("recover", status=result.status, run_id=result.run_id, report=report)
    if result.status == "refused":
        raise CliError(result.message)
    entries = len(report.get("entries") or [])
    rows = len(report.get("rows") or [])
    out.text(f"Recover {result.status}: {entries} journal entr{'y' if entries == 1 else 'ies'}, {rows} row(s)")
    for item in report.get("ambiguous") or []:
        out.warn(f"ambiguous: {item.get('address')}: {item.get('message', '')}")
    return EXIT_OK if result.status == "finished" else EXIT_ERROR


def cmd_whoami(args: argparse.Namespace, out: Output) -> int:
    project = _project(args)
    store = _with_store(project)
    try:
        result = _run(project, args, out, store, whoami_only=True)
    finally:
        store.close()
    rows = (result.plan.get("summary") or {}).get("whoami") or []
    out.event("whoami", status=result.status, principals=rows)
    for row in rows:
        detail = row.get("principal") if row["ok"] else f"FAILED: {row.get('error')}"
        out.text(f"  {row['backend']:<20} {row['phase']:<8} {detail}")
    if result.status not in ("whoami",):
        if result.message:
            out.error(result.message)
        return EXIT_ERROR
    return EXIT_OK


# ---- permissions (18, proposal: M7.1)


def _phases(args: argparse.Namespace) -> list[str] | None:
    return [p.strip() for item in args.phase or [] for p in item.split(",") if p.strip()] or None


def _registry_entries(project: Project, types: set[str]) -> dict[str, Any]:
    """type → its registry entry, None for a type no pinned bundle knows."""
    from buldoz_core.registry import Bundle

    from .resolve import pin_type

    bundles = {ns: Bundle.open(str(path)) for ns, path in project.registries.items()}
    out: dict[str, Any] = {}
    for type_ref in sorted(types):
        bundle = bundles.get(type_ref.split(":", 1)[0])
        pinned = pin_type(type_ref, bundle)[0] if bundle is not None else None
        out[type_ref] = bundle.entry(pinned) if bundle is not None and pinned is not None else None
    return out


def _stack_rows(project: Project, store: Store, args: argparse.Namespace, out: Output) -> dict[str, Any]:
    """address → row data of the stack, tombstones included (deposed objects);
    a ``full`` store's rows need its keys."""
    meta, _ = store.meta()
    if (meta.get("encryption") or {}).get("mode") == "full":
        with _keys_session(project, store, args, secrets=True, out=out) as (_, view):
            return {r.address: r.data for r in view.list_resources(project.stack, include_gone=True)}
    return {r.address: r.data for r in store.list_resources(project.stack, include_gone=True)}


def _existing_store(project: Project, out: Output) -> Store | None:
    """The project's store, or None when it does not exist yet (before ``bdz
    state init`` or a first ``bdz apply``): ``bdz permissions`` then knows no
    rows and makes no store (◆ M7.2: read-only, a local SQLite file
    included)."""
    try:
        return _with_store(project, create=False)
    except CliError as exc:
        out.warn(f"store {project.store_url} does not exist yet ({exc}): no rows, no store id "
                 "(conditions name the stack marker only)")
        return None


def _plan_objects(project: Project, artifact: Mapping[str, Any]
                  ) -> tuple[dict[tuple[str, str], Any], dict[str, Any], dict[str, Any] | None]:
    """Plan mode (◆ M7.2): the identifiers of the objects the plan acts on,
    from the store's rows ((stack, address) and pid → identifier) when the
    store exists and is the plan's; else none (patterns stay). M7.3: and the
    store's ``meta`` (its keys: ``unwrap_key`` requirements)."""
    from .permissions import plan_objects

    store = None
    try:
        store = open_store(project.store_url, create=False)
        meta, _ = store.meta()
        if meta.get("store_id") != artifact.get("store_id"):
            return {}, {}, None
        if (meta.get("encryption") or {}).get("mode") == "full":
            return {}, {}, meta
        stacks = {str(artifact.get("stack"))} | {str((a.get("from") or {}).get("stack"))
                                                  for a in artifact.get("actions") or [] if a.get("from")}
        by_stack = {stack: [{"address": r.address, "data": r.data}
                            for r in store.list_resources(stack, include_gone=True)]
                    for stack in sorted(s for s in stacks if s and s != "None")}
        return (*plan_objects(by_stack), meta)
    except Exception:  # noqa: BLE001 - no store, another store, unreadable: patterns, as without rows
        return {}, {}, None
    finally:
        if store is not None:
            store.close()


@contextlib.contextmanager
def _permission_requirements(args: argparse.Namespace, out: Output, project: Project, *,
                             phases: list[str] | None = None) -> Iterator[tuple[dict[str, Any], Any, Any]]:
    """The aggregated document of ``bdz permissions show / policy / check``
    (stack mode: synth or ``--ir``, rows, lock file, registry; plan mode:
    ``--plan``), with the kinds' sources (providers kept up for render and
    check while the block runs) and the backend instances (id → ``{kind,
    config}``). No credentials, no cloud call."""
    import tempfile

    from .lock import LockFile
    from .permissions import (
        PermissionsError,
        check_requirement_phase,
        document,
        open_sources,
        plan_requirements,
        settings_of,
        stack_requirements,
        store_requirements,
    )

    if args.plan and getattr(args, "ir", None):
        raise CliError("--ir is for stack mode; a plan file already holds what it applies")
    conf = settings_of(project.settings())
    check_with = check_requirement_phase(project.settings())
    scope_tags = conf["scope_tags"] if args.scope_tags is None else args.scope_tags
    exclude = True if args.exclude_contingent else not conf["include_contingent"]
    try:
        engine_reqs = store_requirements(project.store_url)
        if args.plan:
            from .planfile import load_plan

            artifact, plan_hash_ = load_plan(args.plan)
            backends = dict(artifact.get("backends") or {})
            kinds = {str(spec.get("kind")) for spec in backends.values()}
            rows_by_key, by_pid, meta = _plan_objects(project, artifact)
            with open_sources(project.providers(), project.registries, kinds, on_warning=out.warn) as sources:
                raw, coverage = plan_requirements(artifact, sources=sources, store=engine_reqs, rows=rows_by_key,
                                                  by_pid=by_pid, meta=meta, check_with=check_with)
                doc = document(mode="plan", stack=str(artifact.get("stack") or project.stack), requirements=raw,
                               coverage=coverage, phases=phases, backends=args.backend or None,
                               targets=_targets(args), exclude_contingent=exclude, plan_hash=plan_hash_,
                               scope_tags=scope_tags)
                yield doc, sources, backends
            return
        store = _existing_store(project, out)
        store_id = meta = None
        try:
            rows = _stack_rows(project, store, args, out) if store is not None else {}
            if store is not None:
                meta = store.meta()[0]
                store_id = meta.get("store_id")
            lock = LockFile.load(project.lock_path)
            if args.ir:  # ◆ M7.2: a synthesized IR file (`bdz synth --out`), no program run
                ir = json.loads(Path(args.ir).read_text("utf-8"))
                consumed = list(lock.entries.values())  # every entry: synth did not say which it read
            else:
                with contextlib.ExitStack() as scratch:
                    synth_store = store
                    if synth_store is None:  # synth reads no row of a store that does not exist
                        from buldoz_store.sqlite import SQLiteStore

                        tmp = scratch.enter_context(tempfile.TemporaryDirectory(prefix="bdz-perm-"))
                        synth_store = scratch.enter_context(contextlib.closing(
                            SQLiteStore.open(Path(tmp) / "scratch.db", auto_init=True)))
                    result = _run(project, args, out, synth_store, synth_only=True)
                if result.status != "synthesized":
                    raise CliError(result.message or f"synth {result.status}")
                ir = result.ir
                consumed = [lock.entries[k] for k in result.synth.consumed if k in lock.entries]
            out.progress().phase("starting providers")
        finally:
            if store is not None:
                store.close()
        types = {str(n["type"]) for n in ir.get("resources") or []}
        types |= {str(d["type"]) for d in rows.values() if isinstance(d.get("type"), str)}
        types |= {str(e["kind"]).removeprefix("inventory:") for e in consumed
                  if str(e.get("kind", "")).startswith("inventory:")}
        backends = {}
        kinds = {str(spec.get("kind")) for spec in (ir.get("backends") or {}).values()}
        for data in rows.values():  # rows of backends the program dropped
            record = data.get("backend_config")
            if isinstance(record, Mapping) and record.get("kind"):
                kinds.add(str(record["kind"]))
                if isinstance(data.get("backend"), str):
                    backends.setdefault(data["backend"], dict(record))
            elif isinstance(data.get("backend"), str) and data["backend"] not in (ir.get("backends") or {}):
                kinds.add(data["backend"].split(".", 1)[0])
        backends.update(ir.get("backends") or {})
        with open_sources(project.providers(), project.registries, kinds, on_warning=out.warn) as sources:
            raw, coverage = stack_requirements(stack=project.stack, ir=ir, rows=rows,
                                               entries=_registry_entries(project, types), sources=sources,
                                               store=engine_reqs, lock_entries=consumed, store_id=store_id,
                                               meta=meta, check_with=check_with)
            doc = document(mode="stack", stack=project.stack, requirements=raw, coverage=coverage, phases=phases,
                           backends=args.backend or None, targets=_targets(args), exclude_contingent=exclude,
                           scope_tags=scope_tags)
            yield doc, sources, backends
    except PermissionsError as exc:
        raise CliError(f"{exc.code}: {exc}") from None


def cmd_permissions_show(args: argparse.Namespace, out: Output) -> int:
    """``bdz permissions show`` (18 § CLI): the neutral requirement list of
    the stack (stack mode: synth or ``--ir``, rows, lock file, registry) or
    of applying a plan file (``--plan``), aggregated, with coverage per
    backend. No credentials, no cloud call: providers are started for
    ``Describe`` and the pure ``Permissions`` call; the store is read
    (``state_read``) when it exists."""
    from .permissions import render_text

    project = _project(args)
    with _permission_requirements(args, out, project, phases=_phases(args)) as (doc, _, _):
        pass
    out.event("permissions.requirements", **doc)
    if args.format == "json":
        out.text(json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        out.text(render_text(doc, verbose=out.verbose))
    return EXIT_OK


_RENDER_FIELDS = {"name_prefix": str, "max_document_size": int, "compact": bool}


def _render_options(project: Project, kind: str) -> tuple[dict[str, Any], dict[str, str], str | None]:
    """``[permissions.render.<kind>]``: the render request's fields
    (``name_prefix``, ``max_document_size``, ``compact``), ``format``, and
    the rest as provider options (strings, passed through)."""
    from .permissions import settings_of

    table = dict(settings_of(project.settings())["render"].get(kind) or {})
    fmt = table.pop("format", None)
    fields: dict[str, Any] = {}
    for key, cast in _RENDER_FIELDS.items():
        if key in table:
            try:
                fields[key] = cast(table.pop(key))
            except (TypeError, ValueError):
                raise CliError(f"[permissions.render.{kind}] {key}: expected {cast.__name__}") from None
    options = {str(k): json.dumps(v) if isinstance(v, (Mapping, list, bool)) else str(v) for k, v in table.items()}
    return fields, options, None if fmt is None else str(fmt)


def _merge_phases(reqs: list[dict[str, Any]], phases: list[str]) -> tuple[list[dict[str, Any]], str]:
    """``--merge-phases`` (one identity for several phases, 10 § Principles):
    the requirements re-aggregated as one phase's — the broadest of them
    (◆ M7.3: apply > secrets > observe > resolve), so read-only phases stay
    read-only when merged alone."""
    from .permissions import PHASES, aggregate

    order = {p: i for i, p in enumerate(PHASES)}
    provider_phases = [p for p in phases if p in ("resolve", "observe", "secrets", "apply")] or ["apply"]
    merged = max(provider_phases, key=order.__getitem__)
    return aggregate([{**r, "phase": merged if r["phase"] in provider_phases else r["phase"]} for r in reqs]), merged


def cmd_permissions_policy(args: argparse.Namespace, out: Output) -> int:
    """``bdz permissions policy`` (18 § CLI): provider-native documents per
    (backend, phase) through each provider's pure render (``--format
    native``), or the neutral list (``json``); a backend whose provider
    renders nothing gets the neutral list, said on stderr. ``--out DIR``:
    one file per document plus ``index.json``. No credentials, no cloud
    call."""
    from .permissions import STORE_BACKEND, render_documents, settings_of

    project = _project(args)
    conf = settings_of(project.settings())
    phases = _phases(args)
    documents: list[dict[str, Any]] = []
    not_rendered: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    with _permission_requirements(args, out, project, phases=phases) as (doc, sources, backends):
        reqs = list(doc["requirements"])
        merged_phase = None
        if args.merge_phases:
            reqs, merged_phase = _merge_phases(reqs, phases or sorted({r["phase"] for r in reqs}))
        index = {id(r): i for i, r in enumerate(reqs)}
        by_backend: dict[str, list[dict[str, Any]]] = {}
        for req in reqs:
            target = req["backend"]
            if target == STORE_BACKEND:  # the engine's own: through a provider of their kind (18 § Engine)
                target = next((b for b, spec in sorted(backends.items()) if spec.get("kind") == req["kind"]),
                              STORE_BACKEND)
            by_backend.setdefault(target, []).append(req)
        for backend, items in sorted(by_backend.items()):
            spec = backends.get(backend) or {"kind": items[0]["kind"], "config": {}}
            kind = str(spec.get("kind"))
            source = sources.get(kind)
            fields, options, fmt = _render_options(project, kind)
            formats = list(((source.capability if source else None) or {}).get("render_formats") or [])
            fmt = fmt or (formats[0] if formats else None)
            if args.format == "json" or source is None or source.client is None or fmt not in formats:
                if args.format != "json":
                    out.warn(f"backend {backend}: its provider renders no documents"
                             + (f" ({fmt!r})" if fmt else "") + "; the neutral list instead")
                for phase in sorted({r["phase"] for r in items}):
                    picked = [r for r in items if r["phase"] == phase]
                    content = json.dumps({"permissions_version": 1, "backend": backend, "phase": phase,
                                          "requirements": picked}, indent=2, sort_keys=True, ensure_ascii=False)
                    documents.append({"backend": backend, "phase": phase, "name": f"{backend}-{phase}",
                                      "media_type": "application/json", "format": "neutral", "content": content,
                                      "requirements": [index[id(r)] for r in picked]})
                continue
            rendered = render_documents(
                source, backend, spec.get("config") or {}, items, format=fmt,
                name_prefix=fields.get("name_prefix") or f"buldoz-{doc['stack']}",
                scope_tags=conf["scope_tags"] if args.scope_tags is None else args.scope_tags,
                guard_markers=conf["guard_markers"] and not args.no_guard_markers,
                compact=bool(args.compact or fields.get("compact")),
                max_document_size=int(fields.get("max_document_size") or 0), options=options)
            for item in rendered["documents"]:
                picked = [items[i] for i in item["requirement_indexes"]]
                documents.append({"backend": backend, "phase": merged_phase or picked[0]["phase"] if picked else "",
                                  "name": item["name"], "media_type": item["media_type"], "format": fmt,
                                  "content": item["content"], "requirements": [index[id(r)] for r in picked]})
            not_rendered += [{"backend": backend, "requirement": index[id(items[n["requirement_index"]])],
                              "reason": n["reason"]} for n in rendered["not_rendered"]]
            warnings += [{"backend": backend, "code": w["code"], "message": w["message"],
                          "requirements": [index[id(items[i])] for i in w["requirement_indexes"]]}
                         for w in rendered["warnings"]]
    counts: dict[tuple[str, str], int] = {}
    for item in documents:
        key = (item["backend"], item["phase"])
        counts[key] = counts.get(key, 0) + 1
        item["file"] = f"{item['backend']}.{item['phase']}.{counts[key]}.json"
    index_doc = {"permissions_version": 1, "mode": doc["mode"], "stack": doc["stack"],
                 **({"plan_hash": doc["plan_hash"]} if doc.get("plan_hash") else {}),
                 "requirements": reqs, "coverage": doc["coverage"],
                 "documents": [{k: v for k, v in d.items() if k != "content"} for d in documents],
                 "not_rendered": not_rendered, "warnings": warnings}
    out.event("permissions.requirements", **doc)
    out.event("permissions.documents", documents=documents, not_rendered=not_rendered, warnings=warnings)
    for item in not_rendered:
        out.warn(f"backend {item['backend']}: not rendered: {reqs[item['requirement']]['action']} — {item['reason']}")
    for item in warnings:
        out.warn(f"backend {item['backend']}: {item['code']}: {item['message']}")
    if args.out:
        root = Path(args.out)
        root.mkdir(parents=True, exist_ok=True)
        for item in documents:
            (root / item["file"]).write_text(item["content"].rstrip("\n") + "\n", "utf-8")
        (root / "index.json").write_text(json.dumps(index_doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                                         "utf-8")
        out.text(f"{len(documents)} document{'' if len(documents) == 1 else 's'} written to {root} (index.json)")
        return EXIT_OK
    for item in documents:
        out.text(f"# {item['file']}: {item['name']} ({item['media_type']}, {len(item['requirements'])} "
                 f"requirement{'' if len(item['requirements']) == 1 else 's'})")
        out.text(item["content"])
    return EXIT_OK


def _principal_flags(args: argparse.Namespace) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in args.principal or []:
        backend, sep, principal = item.partition("=")
        if not sep or not backend or not principal:
            raise CliError(f"--principal {item!r}: expected <backend>=<principal>")
        out[backend] = principal
    return out


def cmd_permissions_check(args: argparse.Namespace, out: Output) -> int:
    """``bdz permissions check`` (18 § CLI): the requirements (stack or plan
    mode; default phases observe, secrets, apply) against the principals
    that will run them — ``--principal``, ``permissions.principals``, an
    ``assume_role`` source's role, else the phase's ``WhoAmI`` — through each
    provider's check with the ``check_with`` credentials. Exit 0 nothing
    denied, 3 a denial (``--fail-on-unknown``: or an unknown), 1 error."""
    from .credentials import PhaseAuth
    from .permissions import CHECK_PHASES, check, check_text, configured_principal, findings, settings_of

    project = _project(args)
    settings = project.settings()
    conf = settings_of(settings)
    named = _principal_flags(args)
    phases = _phases(args) or list(CHECK_PHASES)
    with _permission_requirements(args, out, project, phases=phases) as (doc, sources, backends):
        clients = {kind: s.client for kind, s in sources.items() if s.checks}
        auth = PhaseAuth(settings.get("credentials"), clients, {b: s for b, s in backends.items()
                                                                 if str(s.get("kind")) in clients})
        for backend in sorted(auth.backends):
            try:
                auth.ensure(backend, conf["check_with"])
            except Exception as exc:  # noqa: BLE001 - the check answers unknown, said here
                out.warn(f"backend {backend}: credentials of phase {conf['check_with']} (check_with): {exc}")

        def principal_of(backend: str, phase: str) -> str | None:
            found = named.get(backend) or configured_principal(settings, backend, phase)
            if found:
                return found
            try:
                return auth.ensure(backend, phase).get("principal") or None
            except Exception:  # noqa: BLE001 - not this job's credentials: unknown
                return None

        result = check(doc["requirements"], sources=sources, backends=backends, principal_of=principal_of,
                       check_with=conf["check_with"], phases=phases)
    blocking = findings(result, fail_on_unknown=args.fail_on_unknown)
    out.event("permissions.check", **result)
    if args.format == "json":
        out.text(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        out.text(check_text(result, verbose=out.verbose))
    return EXIT_STRICT if blocking else EXIT_OK


# ---- state


def _keys_session(project: Project, store: Store, args: argparse.Namespace, secrets: bool = True,
                  out: Output | None = None):
    from .state_cmd import keys_session

    settings = project.settings()
    if secrets and out is not None:
        _passphrase(store, args, out, settings)
    return keys_session(store, settings=settings, providers=project.providers(), secrets=secrets)


def _state_show(args: argparse.Namespace, out: Output, address: str, *, reveal: bool, render: Callable) -> int:
    from buldoz_store.api import NotFound

    from .state_cmd import state_show

    project = _project(args)
    store = _with_store(project)
    try:
        # `full` mode: the row itself is sealed, opening it needs the keys even
        # when its encrypted fields are only shown as (sensitive)
        full = (store.meta()[0].get("encryption") or {}).get("mode") == "full"
        with _keys_session(project, store, args, secrets=reveal or full, out=out) as (keys, view):
            try:
                row = state_show(keys, view, project.stack, address, reveal=reveal)
            except NotFound:
                raise CliError(f"no row {address} in stack {project.stack}") from None
            if reveal:  # the plaintexts shown are this command's own output, not redacted
                out.event("row", **row)
                if not out.json:
                    print(render(row), flush=True)
                return EXIT_OK
            out.event("row", **row)
            out.text(render(row))
    finally:
        store.close()
    return EXIT_OK


def cmd_state_init(args: argparse.Namespace, out: Output) -> int:
    """``bdz state init``: create the store's ``meta``; with ``--kek
    passphrase``, its store keys too. ◆ DX audit E2: ``--kek`` on a store
    that exists without store keys (the first ``bdz plan`` made a local
    store on first use) adds them instead of refusing — the alternative was
    deleting the store."""
    from buldoz_store.api import Conflict

    from .crypto import EncryptionError
    from .state_cmd import has_store_keys, init_passphrase_keys

    project = _project(args)
    options: dict[str, Any] = {}
    if args.store_id:
        # the plan schema's store_id format: 26 lowercase base32 characters (the ids
        # `state init` generates); anything else would only fail later, at plan time
        if not re.fullmatch(r"[a-z2-7]{26}", args.store_id):
            raise CliError(f"--store-id {args.store_id!r}: a store id is 26 characters of a-z and 2-7, "
                           "as printed by `bdz state init`")
        options["store_id"] = args.store_id
    if args.hmac_key:
        raise CliError("--hmac-key: an external HMAC key location is not supported yet; the store creates its own "
                       "HMAC key (15)")
    if args.kek and args.kek != "passphrase":
        raise CliError("--kek: only `passphrase` (BULDOZ_PASSPHRASE) from the CLI so far; a kms: KEK needs "
                       "its backend instance (see docs/plan/step18-cli.md)")
    url = project.store_url
    existed = False
    try:
        if url.startswith("s3://"):
            from buldoz_store.s3 import S3Store

            if args.shards:
                options["settings"] = {"shards": args.shards}
            store: Any = S3Store.init(url, options)
        else:
            from buldoz_store.sqlite import SQLiteStore

            if args.shards:
                raise CliError("--shards applies to S3 stores only")
            path = Path(url.removeprefix("sqlite:"))
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            store = SQLiteStore.init(path, options)
    except Conflict as exc:
        if not args.kek or options:
            raise CliError(f"{exc}" + ("" if options else " (`--kek passphrase` adds store keys to a store that "
                                                          "has none)")) from None
        store = open_store(url, create=False)
        existed = True
    try:
        meta, _ = store.meta()
        if existed and has_store_keys(meta):
            raise CliError(f"store {url} is already initialized, with store keys (`bdz state keys list`)")
        if args.kek:
            typed = None
            from .environment import passphrase

            if passphrase() is None:
                typed = _ask_passphrase(out, "Passphrase for the new store keys: ", confirm=True)
                if typed is None:
                    raise CliError("--kek passphrase: set BULDOZ_PASSPHRASE (or run from a terminal to type it)")
            try:
                # a fresh salt per store: the KEK reference recorded in meta is passphrase:argon2id:<salt>;
                # the project's stack gets its data key now, so a plan can seal (a plan creates no key)
                init_passphrase_keys(store, settings=project.settings(), mode=args.encryption,
                                     stacks=[project.stack], passphrase=typed)
            except EncryptionError as exc:
                raise CliError(str(exc)) from None
        out.event("state_init", store_id=meta["store_id"], url=url, keys=bool(args.kek), existing=existed)
        if existed:
            out.text(f"Store keys added to {url} (store id {meta['store_id']}, passphrase KEK, mode "
                     f"{args.encryption})."
                     + (" Values compared through their HMAC (secrets, write-only and sensitive values) show as "
                        "changed once: the next apply sends them again, same values." if store.list_stacks() else ""))
        else:
            out.text(f"Store initialized: {url} (store id {meta['store_id']})")
    finally:
        store.close()
    return EXIT_OK


def cmd_state_list(args: argparse.Namespace, out: Output) -> int:
    from .state_cmd import state_list

    project = _project(args)
    store = _with_store(project)
    try:
        with _keys_session(project, store, args, secrets=False) as (_keys, view):
            rows = state_list(view, project.stack)
    finally:
        store.close()
    out.event("rows", stack=project.stack, rows=rows)
    for row in rows:
        out.text(f"  {row['address']:<40} {row.get('status') or '':<9} {row.get('type') or '(sealed)'}  "
                 f"{row.get('pid') or ''}")
    if not rows:
        out.text(f"Stack {project.stack} has no rows.")
    return EXIT_OK


def cmd_state_show(args: argparse.Namespace, out: Output) -> int:
    from .render import render_row

    return _state_show(args, out, args.address, reveal=args.reveal, render=render_row)


def cmd_state_keys(args: argparse.Namespace, out: Output) -> int:
    from .state_cmd import delete_key, keys_init, rotate_key

    project = _project(args)
    store = _with_store(project)
    try:
        with _keys_session(project, store, args, secrets=args.keys_command != "list", out=out) as (keys, _view):
            if args.keys_command == "list":
                meta, _ = store.meta()
                enc = meta.get("encryption") or {}
                listed = [{k: v for k, v in item.items() if k not in ("wrapped", "material")}
                          for item in [*(enc.get("keys") or []), *(meta.get("hmac_keys") or [])]]
                out.event("keys", mode=enc.get("mode"), keys=listed)
                out.text(f"mode: {enc.get('mode', 'fields')}")
                for item in listed:
                    out.text("  " + "  ".join(f"{k}={v}" for k, v in sorted(item.items())))
            elif args.keys_command == "init":
                keys_init(keys, mode=args.mode, stacks=[project.stack])
                out.event("keys_init", mode=args.mode)
                out.text(f"Keys initialized ({args.mode})")
            elif args.keys_command == "rotate":
                stack = None if args.hmac else project.stack  # -s/--stack picks the stack (13)
                key_id = rotate_key(keys, stack)
                out.event("key_rotated", key_id=key_id, stack=stack)
                out.text(f"New active key {key_id}" + (f" for stack {stack}" if stack else " (HMAC)"))
            else:
                delete_key(keys, args.key_id)
                out.event("key_deleted", key_id=args.key_id)
                out.text(f"Key {args.key_id} deleted")
    finally:
        store.close()
    return EXIT_OK


def cmd_state_rekey(args: argparse.Namespace, out: Output) -> int:
    from .state_cmd import rekey

    project = _project(args)
    store = _with_store(project)
    try:
        with _keys_session(project, store, args, out=out) as (keys, view):
            written = rekey(keys, view, project.stack)
    finally:
        store.close()
    out.event("rekey", stack=project.stack, rows=written)
    out.text(f"Re-encrypted {written} row(s) of {project.stack}")
    return EXIT_OK


def cmd_state_readers(args: argparse.Namespace, out: Output) -> int:
    from .remote import prune_readers, readers_of

    project = _project(args)
    store = _with_store(project)
    try:
        pruned = prune_readers(store, project.stack) if args.prune else []
        entries = readers_of(store, project.stack)
    finally:
        store.close()
    if args.target:
        want = args.target if args.target.startswith(("export:", "address:")) else f"address:{args.target}"
        entries = [e for e in entries if e.get("target") == want]
    out.event("readers", stack=project.stack, readers=entries, pruned=pruned)
    for consumer in pruned:
        out.text(f"  pruned {consumer} (stack no longer exists)")
    for entry in entries:
        out.text(f"  {entry['consumer']:<24} {entry.get('target')}  (run {entry.get('run', '?')}, {entry.get('at', '')})")
    if not entries:
        out.text(f"No stack reads {project.stack}" + (f" {args.target}" if args.target else ""))
    return EXIT_OK


def cmd_output(args: argparse.Namespace, out: Output) -> int:
    from buldoz_core.registry import Bundle

    from .remote import output_values

    project = _project(args)
    store = _with_store(project)
    try:
        bundles = {ns: Bundle.open(path) for ns, path in project.registries.items()}
        with _keys_session(project, store, args, secrets=args.reveal, out=out) as (keys, view):
            meta, _ = store.meta()
            try:
                values = output_values(view, project.stack, bundles=bundles, store_id=meta["store_id"], keys=keys,
                                       reveal=args.reveal, secrets=env_secrets(), name=args.name)
            except Exception as exc:  # noqa: BLE001 - ResolveFailed and friends: a clean error
                raise CliError(str(exc)) from None
    finally:
        store.close()
    out.event("outputs", stack=project.stack, outputs=values)
    if args.name is not None and not out.json:
        value = values[args.name]
        print(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False), flush=True)
    else:
        for name, value in values.items():
            out.text(f"  {name} = {value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}")
    return EXIT_OK


def cmd_state_rebuild(args: argparse.Namespace, out: Output) -> int:
    from .rebuild import rebuild

    project = _project(args)
    store = _with_store(project)
    engine = _engine_args(project, args, out)
    _passphrase(store, args, out, engine["settings"])
    program = None if args.no_program or not project.entry.is_file() else project.entry
    try:
        report = rebuild(program, stack=project.stack, store=store, providers=engine["providers"],
                         registries=project.registries, project=project.name, config=project.config,
                         secrets=engine["secrets"],
                         settings={**engine["settings"], **({"owner_index": False} if args.no_owner_index else {})},
                         answers=engine["answers"], mode=project.mode, lock_path=project.lock_path,
                         synth_timeout=project.synth_timeout, dry_run=args.dry_run, prune=args.prune)
    finally:
        store.close()
    data = report.to_dict()
    out.event("rebuild", **data)
    if report.status == "refused":
        raise CliError(report.message or "rebuild refused")
    out.text(f"Rebuild {report.status}: {len(report.rows)} row(s) {'would be ' if args.dry_run else ''}written, "
             f"{len(report.kept)} kept, {len(report.conflicts)} conflict(s), {len(report.vanished)} vanished")
    for item in report.conflicts:
        out.warn(f"conflict: {item.get('address')}: {item.get('message', '')}")
    for item in report.vanished:
        out.warn(f"vanished: {item.get('address')}")
    if report.exports:
        # 16: exports are written by an apply (planned, reviewed), never by rebuild
        out.text("Exports not restored by rebuild: " + ", ".join(f"{e['name']} ({e['change']})"
                                                                  for e in report.exports)
                 + ". The next `bdz apply` writes them (`bdz plan` lists them as export changes).")
    return EXIT_OK


def cmd_state_forget(args: argparse.Namespace, out: Output) -> int:
    import socket

    from buldoz_store.api import NotFound

    from .execute import new_run_id

    project = _project(args)
    typed = args.confirm
    if typed is None:
        if out.json or not sys.stdin.isatty():
            raise CliError("state forget needs the address typed: pass --confirm <address>")
        with out.paused():
            typed = input(f"Type the address to forget ({args.address}): ").strip()
    if typed != args.address:
        raise CliError("the typed address does not match: nothing forgotten")
    store = _with_store(project)
    try:
        try:
            row = store.get_resource(project.stack, args.address)
        except NotFound:
            raise CliError(f"no row {args.address} in stack {project.stack}") from None
        holder = {"run_id": new_run_id(), "host": socket.gethostname(), "pid": os.getpid()}
        lease = store.acquire(project.stack, args.address, "exclusive", holder, 60.0)
        try:
            store.delete_resource(project.stack, args.address, row.row_version, lease.fence)
        finally:
            store.release(lease)
    finally:
        store.close()
    out.event("forgotten", stack=project.stack, address=args.address, pid=row.data.get("pid"))
    out.text(f"Forgot {args.address} (object {row.data.get('pid')} left in the cloud with its markers: "
             "a rebuild would find it again)")
    return EXIT_OK


def cmd_state_migrate(args: argparse.Namespace, out: Output) -> int:
    import socket

    from .execute import new_run_id
    from .migrate import migrate_all

    project = _project(args)
    store = _with_store(project)
    try:
        holder = {"run_id": new_run_id(), "host": socket.gethostname(), "pid": os.getpid()}
        # the engine's view: in `full` mode rows are upgraded decrypted, written sealed
        full = (store.meta()[0].get("encryption") or {}).get("mode") == "full"
        with _keys_session(project, store, args, secrets=full, out=out) as (_keys, view):
            lease = store.acquire(project.stack, "", "exclusive", holder, 60.0)
            try:
                written = migrate_all(view, project.stack, lease.fence)
            finally:
                store.release(lease)
    finally:
        store.close()
    out.event("migrated", stack=project.stack, rows=written)
    out.text(f"Migrated {written} row(s) of {project.stack}")
    return EXIT_OK


def cmd_state_copy(args: argparse.Namespace, out: Output) -> int:
    """``bdz state copy --to <url> [--all]`` (13, proposal): the stack's rows,
    exports, readers and the store's meta into an empty store that keeps the
    same store id (state_copy)."""
    from .config import _absolute_store
    from .state_copy import CopyError, PartialCopy, copy_state

    project = _project(args)
    to = _absolute_store(args.to, project.root)  # a relative SQLite path: from the project root, like --store
    if to == project.store_url:
        raise CliError("--to is the source store")
    store = _with_store(project, create=False)
    try:
        report = copy_state(store, to, stacks=None if args.all else [project.stack])
    except (CopyError, PartialCopy) as exc:
        raise CliError(str(exc)) from None
    finally:
        store.close()
    out.event("state_copy", **report.to_dict())
    for stack, item in report.stacks.items():
        out.text(f"Copied stack {stack}: {item['rows']} row(s) ({item['tombstones']} tombstone(s)), "
                 f"{item['exports']} export(s)"
                 + (f" (version {item['exports_version']})" if item["exports_version"] is not None else "")
                 + f", {item['readers']} reader entr{'y' if item['readers'] == 1 else 'ies'}")
    out.text(f"Store {report.store_id} copied to {to}{' (initialised)' if report.initialized else ''}; "
             "verified by reading back (counts and content hashes). The source is unchanged: point the "
             "project's store at the copy when ready.")
    return EXIT_OK


def cmd_state_hmac_audit(args: argparse.Namespace, out: Output) -> int:
    """03 § HMAC key: which rows (and open journal entries) still reference a
    retired HMAC key; a key is deleted only when nothing references it."""
    from .crypto import key_references

    project = _project(args)
    store = _with_store(project, create=False)
    try:
        meta, _ = store.meta()
        report = []
        retired = [k for k in meta.get("hmac_keys") or [] if k.get("status") != "active"]
        full = (meta.get("encryption") or {}).get("mode") == "full"
        # full mode: the HMACs are inside the sealed payloads, read them decrypted
        with _keys_session(project, store, args, secrets=full and bool(retired), out=out) as (keys, view):
            for key in retired:
                users = key_references(store, key["key_id"], view=view if full and keys is not None else None)
                report.append({"key_id": key["key_id"], "status": key.get("status"), "references": users})
    finally:
        store.close()
    out.event("hmac_audit", keys=report)
    if not report:
        out.text("No retired HMAC key")
    for item in report:
        users = item["references"]
        out.text(f"{item['key_id']} ({item['status']}): " + (f"{len(users)} reference(s)" if users
                                                               else "unreferenced, can be deleted"))
        for user in users:
            out.text(f"  {user}")
    return EXIT_OK


def cmd_not_yet(what: str, spec: str) -> Callable[[argparse.Namespace, Output], int]:
    def command(args: argparse.Namespace, out: Output) -> int:
        raise CliError(f"`bdz {what}` is not implemented yet ({spec}; docs/plan/step18-cli.md § Not done)")
    return command


# ---- lock file, registries, stubs


def cmd_lock(args: argparse.Namespace, out: Output) -> int:
    from .lock import LockFile

    project = _project(args)
    if args.lock_command == "refresh":
        lock = LockFile.load(project.lock_path)
        dropped = [k for k, e in list(lock.entries.items()) if args.kind is None or e.get("kind") == args.kind]
        for key in dropped:
            del lock.entries[key]
        if dropped:
            lock.changed = True
            lock.save()
        project.locked = False  # re-resolve what was dropped
    elif args.lock_command == "verify":
        project.locked = True
    store = _with_store(project)
    try:
        result = _run(project, args, out, store, synth_only=True)
    finally:
        store.close()
    if result.status != "synthesized":
        raise CliError(result.message or f"synth {result.status}")
    lock = LockFile.load(project.lock_path)
    unused = lock.unused(result.synth.consumed)
    if args.lock_command == "prune":
        for key in unused:
            del lock.entries[key]
        if unused:
            lock.changed = True
            lock.save()
        out.event("lock_pruned", removed=unused)
        out.text(f"Removed {len(unused)} unused entr{'y' if len(unused) == 1 else 'ies'}")
        return EXIT_OK
    if args.lock_command == "refresh":
        out.event("lock_refreshed", dropped=dropped, consumed=result.synth.consumed)
        out.text(f"Re-resolved {len(dropped)} entr{'y' if len(dropped) == 1 else 'ies'}")
        return EXIT_OK
    providers = _verify_providers(lock, out)
    out.event("lock_verified", consumed=len(result.synth.consumed), unused=unused, providers=providers)
    out.text(f"Lock file complete: {len(result.synth.consumed)} entr{'y' if len(result.synth.consumed) == 1 else 'ies'}"
             f" used, {len(unused)} unused")
    return EXIT_OK


def _verify_providers(lock: Any, out: Output) -> dict[str, str]:
    """``bdz lock verify``: re-hash the cached executable of every plain
    Terraform provider the lock pins for this platform, against its install
    manifest and the lock's ``executables`` (a plan or apply only checks the
    manifest's stamp, 13 § Providers). kind → ``verified`` | ``not installed``."""
    from buldoz_provider.install import InstallError, current_platform, verify_installed

    key = "_".join(current_platform())
    checked: dict[str, str] = {}
    for kind, pin in sorted((lock.data.get("providers") or {}).items()):
        zip_hash = (pin.get("hashes") or {}).get(key)
        if str(pin.get("source", "")).startswith("buldoz/") or not zip_hash:
            continue
        try:
            path = verify_installed(zip_hash, (pin.get("executables") or {}).get(key))
        except InstallError as exc:
            raise CliError(f"[providers] {kind}: {exc}") from None
        checked[kind] = "verified" if path else "not installed"
        out.text(f"  {kind}: {pin.get('source')} {pin.get('version')} {checked[kind]}")
    return checked


# ---- caches


def cmd_cache_prune(args: argparse.Namespace, out: Output) -> int:
    """Remove the installed providers (and their cached schemas) no kept
    lock file pins, on any platform: the project's ``buldoz.lock`` and each
    ``--keep-lock``. Everything removed is downloaded and verified again
    when a lock asks for it (13 § Providers)."""
    from buldoz_provider.install import cache_root, prune

    from .config import ConfigError
    from .lock import LockError, LockFile
    from .plain import schema_cache_dir

    explicit = [Path(p) for p in args.keep_lock or []]
    missing = [str(p) for p in explicit if not p.is_file()]
    if missing:
        raise CliError(f"--keep-lock {', '.join(missing)}: no such file")
    locks = list(explicit)
    try:
        project_lock = _project(args).lock_path
    except ConfigError:
        if not explicit:
            raise
    else:
        if project_lock.is_file():
            locks.insert(0, project_lock)
    if not locks:  # nothing to keep: refuse rather than empty the cache
        raise CliError("no buldoz.lock in the project: nothing to keep (give --keep-lock <file>)")
    keep: set[str] = set()
    for path in locks:
        try:
            lock = LockFile.load(path)
        except LockError as exc:
            raise CliError(f"{path}: {exc}") from None
        for pin in (lock.data.get("providers") or {}).values():
            keep.update(str(h) for h in (pin.get("hashes") or {}).values())
    removed = prune(keep, dry_run=args.dry_run)
    schemas: list[str] = []
    try:
        for entry in sorted(schema_cache_dir().glob("*.plain")):
            if re.fullmatch(r"[0-9a-f]{64}", entry.stem) and f"sha256:{entry.stem}" not in keep:
                schemas.append(str(entry))
                if not args.dry_run:
                    entry.unlink(missing_ok=True)
    except OSError:
        pass
    total = sum(r["bytes"] for r in removed)
    out.event("cache_pruned", dry_run=bool(args.dry_run), providers=removed, schemas=schemas, bytes=total,
              kept=sorted(keep), root=str(cache_root()))
    verb = "Would remove" if args.dry_run else "Removed"
    for item in removed:
        out.text(f"  {item['path']} ({item['bytes'] / 1e6:.1f} MB)")
    out.text(f"{verb} {len(removed)} provider cop{'y' if len(removed) == 1 else 'ies'} "
             f"({total / 1e6:.1f} MB) and {len(schemas)} cached schema{'' if len(schemas) == 1 else 's'}; "
             f"kept what {len(locks)} lock file{'' if len(locks) == 1 else 's'} pin{'s' if len(locks) == 1 else ''}")
    return EXIT_OK


def cmd_registry_upgrade(args: argparse.Namespace, out: Output) -> int:
    from buldoz_core.registry import Bundle

    from .config import CONFIG_FILE
    from .lock import LockFile

    project = _project(args)
    if args.ns not in project.registries:
        raise CliError(f"[registries] has no {args.ns}")
    toml = project.root / CONFIG_FILE
    if args.version and args.version != project.registry_versions.get(args.ns):
        text = toml.read_text("utf-8")
        section = re.search(r"(?ms)^\[registries\]\s*$(.*?)(?=^\[|\Z)", text)
        line = re.compile(rf'(?m)^(\s*"?{re.escape(args.ns)}"?\s*=\s*)"[^"\n]*"')
        if section is None or not line.search(section.group(1)):
            raise CliError(f"cannot rewrite [registries] {args.ns} in {toml}: edit it to {args.version!r} by hand")
        body = line.sub(lambda m: f'{m.group(1)}"{args.version}"', section.group(1), count=1)
        new_text = text[:section.start(1)] + body + text[section.end(1):]
        toml.write_text(new_text, "utf-8")
        project = _project(args)
    bundle = Bundle.open(project.registries[args.ns])
    lock = LockFile.load(project.lock_path)
    before = lock.registry_pin(args.ns)
    lock.pin_registry(args.ns, bundle.version, bundle.root)
    lock.save()
    out.event("registry_pinned", ns=args.ns, version=bundle.version, root=bundle.root, previous=before)
    out.text(f"{args.ns}: pinned {bundle.version} ({bundle.root})"
             + (f", was {before['version']} ({before['root']})" if before else ""))
    return EXIT_OK


def cmd_sdk_stubs(args: argparse.Namespace, out: Output) -> int:
    """Python stubs are front-end codegen: the front-end package writes them
    (``python -m buldoz.stubs``, buldoz-python), run in the interpreter synth
    runs in, so they match the front-end programs run with. The Deno
    runtime's ``.d.ts`` stubs are rendered by the engine itself
    (``ts_stubs``): their output depends only on the bundles."""
    import subprocess

    from .function_entries import BUILTIN_NS
    from .functions import builtin_hello

    project = _project(args)
    target = Path(args.out) if args.out else project.root / "typings"
    # the built-in functions (`buldoz.fn.*`, spec 20 § 3) come from the
    # engine's own bundle, typed like any registry's; no provider involved
    registries = {**project.registries, BUILTIN_NS: builtin_hello()["path"]}
    if project.runtime == "deno":
        from .ts_stubs import write_ts_stubs

        written = [str(p) for p in write_ts_stubs(registries, target)]
        out.event("stubs", files=written)
        out.text(f"Wrote {len(written)} stub file(s) under {target}")
        return EXIT_OK
    argv = [sys.executable, "-m", "buldoz.stubs", "--out", str(target),
            *(f"{ns}={path}" for ns, path in sorted(registries.items()))]
    proc = subprocess.run(argv, capture_output=True, text=True)
    if proc.returncode != 0:
        lines = proc.stderr.strip().splitlines()
        raise CliError(f"sdk stubs: {lines[-1] if lines else f'exit {proc.returncode}'}")
    written = json.loads(proc.stdout.strip().splitlines()[-1])
    out.event("stubs", files=written)
    out.text(f"Wrote {len(written)} stub file(s) under {target}")
    return EXIT_OK


# --------------------------------------------------------------------------- parser


def _global_options(parser: argparse.ArgumentParser, *, sub: bool) -> None:
    """The global options, accepted before and after the command (13)."""
    default: Any = argparse.SUPPRESS if sub else None
    parser.add_argument("-C", dest="directory", metavar="DIR", default=default, help="program root")
    parser.add_argument("-e", "--env", dest="env", default=default, help="environment ([env.<name>])")
    parser.add_argument("-c", dest="config", action="append", metavar="KEY=VALUE", default=default,
                        help="config value (repeatable)")
    parser.add_argument("-s", "--stack", dest="stack", default=default)
    parser.add_argument("--store", dest="store", metavar="URL", default=default)
    parser.add_argument("--locked", dest="locked", action="store_true", default=default,
                        help="strict lock file (BULDOZ_LOCKED=1)")
    parser.add_argument("--json", dest="json", action="store_true", default=default, help="JSON-lines events")
    parser.add_argument("-v", dest="verbose", action="count", default=default)


class _Version(argparse.Action):
    """``--version``: the engine's version, on stdout."""

    def __init__(self, option_strings: list[str], dest: str = argparse.SUPPRESS, **kwargs: Any):
        super().__init__(option_strings, dest, nargs=0, default=argparse.SUPPRESS, **kwargs)

    def __call__(self, parser: argparse.ArgumentParser, namespace: Any, values: Any, option: Any = None) -> None:
        from .version import __version__

        print(f"{parser.prog} {__version__} (buldoz-engine, python)", flush=True)
        parser.exit()


class _UsageError(Exception):
    def __init__(self, parser: argparse.ArgumentParser, message: str):
        super().__init__(message)
        self.parser = parser


class _Parser(argparse.ArgumentParser):
    """A usage error is exit 1 like any error (13), not argparse's 2: 2 means
    "changes planned" under ``--detailed-exitcode``. ``main`` reports it."""

    def error(self, message: str) -> Any:  # type: ignore[override]
        raise _UsageError(self, message)


def build_parser(prog: str = "bdz") -> argparse.ArgumentParser:
    parser = _Parser(prog=prog, description="Buldoz: infrastructure as code")
    parser.add_argument("--version", action=_Version, help="print the engine version and exit")
    _global_options(parser, sub=False)
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.required = True

    def add(name: str, func: Callable, help_text: str, parent: Any = commands) -> argparse.ArgumentParser:
        p = parent.add_parser(name, help=help_text)
        _global_options(p, sub=True)
        p.set_defaults(func=func)
        return p

    def plan_options(p: argparse.ArgumentParser) -> None:
        p.add_argument("--strict", action="store_true", help="fail on drift and other strict findings (exit 3)")
        p.add_argument("--refresh", choices=("auto", "full", "none"), default="auto")
        p.add_argument("--target", action="append", metavar="PREFIX", help="address prefix (repeatable)")
        p.add_argument("--destroy", action="store_true", help="plan as if the program declared nothing")

    p = add("init", cmd_init, "create buldoz.toml and main.py")
    p.add_argument("--name")
    p = add("synth", cmd_synth, "run synth, print or write the IR")
    p.add_argument("--out", metavar="FILE")
    p = add("plan", cmd_plan, "synth + observe + plan (writes nothing to the store)")
    plan_options(p)
    p.add_argument("--out", metavar="DIR", help="directory of the plan file (default .buldoz/plans)")
    p.add_argument("--no-secrets", action="store_true", help="plan without the secrets phase")
    p.add_argument("--detailed-exitcode", action="store_true", help="exit 2 when the plan has actions")
    p.add_argument("--check-permissions", action="store_true",
                   help="check what the plan's apply needs against the apply identities (18)")
    p = add("apply", cmd_apply, "apply a plan file, or plan + confirm + apply")
    p.add_argument("plan", nargs="?", help="plan file")
    plan_options(p)
    p.add_argument("--expect-hash", metavar="HASH")
    p.add_argument("--permissions-check", choices=("off", "warn", "enforce"),
                   help="the permissions pre-check for this run (default: permissions.check, warn)")
    p.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    p.add_argument("--lock-timeout", metavar="DURATION", help="lease wait before exit 5 (default PT5M)")
    p = add("destroy", cmd_destroy, "delete every resource of the stack (apply --destroy)")
    p.add_argument("--refresh", choices=("auto", "full", "none"), default="auto")
    p.add_argument("--target", action="append", metavar="PREFIX", help="address prefix (repeatable)")
    p.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    p.add_argument("--from-state", action="store_true",
                   help="do not run the program: destroy what the stack's rows record")
    p.add_argument("--lock-timeout", metavar="DURATION", help="lease wait before exit 5 (default PT5M)")
    p.set_defaults(expect_hash=None)
    p = add("show", cmd_show, "render a plan file or a resource")
    p.add_argument("what", metavar="PLAN|ADDRESS")
    p = add("refresh", cmd_refresh, "observe and update the cached observations")
    p.add_argument("--target", action="append", metavar="PREFIX")
    add("recover", cmd_recover, "finish or roll back interrupted operations")
    add("whoami", cmd_whoami, "principal per (backend, phase)")
    p = add("output", cmd_output, "evaluate the stack's exports now")
    p.add_argument("name", nargs="?")
    p.add_argument("--reveal", action="store_true")

    importing = commands.add_parser("import", help="adopt what another tool manages (tf-import)")
    _global_options(importing, sub=True)
    ic = importing.add_subparsers(dest="import_command", metavar="SOURCE")
    ic.required = True
    p = add("terraform", cmd_import_terraform, "a Terraform state + tf-address-map.json → the stack's adoption "
                                               "file and account keys (read only; then bdz plan --strict)", ic)
    p.add_argument("--state", metavar="PATH|s3://BUCKET/KEY",
                   help="the state (default: the backend tf-address-map.json records; any other backend: "
                        "terraform state pull > state.json)")
    p.add_argument("--workspace", metavar="NAME", help="a Terraform workspace of the recorded backend")
    p.add_argument("--map", metavar="FILE", help="default tf-address-map.json next to buldoz.toml")
    p.add_argument("--registries", action="append", metavar="NS=PATH",
                   help="another bundle whose tfmap gives accounts (repeatable)")
    p.add_argument("--dry-run", action="store_true", help="write nothing: the report and the file it would write")
    p.add_argument("--report", metavar="FILE", help="also write the JSON report there")
    p.add_argument("--fail-on-secrets", action="store_true",
                   help="exit 3 when the state held secrets in plaintext")

    permissions = commands.add_parser("permissions", help="least-privilege permission requirements (18)")
    _global_options(permissions, sub=True)
    pc = permissions.add_subparsers(dest="permissions_command", metavar="COMMAND")
    pc.required = True
    def requirement_options(p: argparse.ArgumentParser) -> None:  # show, policy, check: the same document
        p.add_argument("--plan", metavar="FILE", help="plan mode: what applying this plan file needs")
        p.add_argument("--ir", metavar="FILE",
                       help="stack mode from a synthesized IR file (`bdz synth --out`) instead of running the program")
        p.add_argument("--phase", action="append", metavar="P[,P…]",
                       help="resolve, observe, secrets, apply, state_read, state_write (repeatable)")
        p.add_argument("--backend", action="append", metavar="ID", help="backend instance; `store` = the state store")
        p.add_argument("--target", action="append", metavar="PREFIX", help="address prefix (repeatable)")
        p.add_argument("--scope-tags", dest="scope_tags", action="store_true", default=None,
                       help="ownership conditions where the provider says the cloud enforces them (default)")
        p.add_argument("--no-scope-tags", dest="scope_tags", action="store_false")
        p.add_argument("--exclude-contingent", action="store_true",
                       help="drop what only a crash, a lost response or recover needs")

    p = add("show", cmd_permissions_show, "what the stack (or a plan file) needs, per backend and phase", pc)
    requirement_options(p)
    p.add_argument("--format", choices=("text", "json"), default="text",
                   help="json: the neutral document (permissions.schema.json)")
    p = add("policy", cmd_permissions_policy, "provider-native policy documents per backend and phase", pc)
    requirement_options(p)
    p.add_argument("--format", choices=("native", "json"), default="native",
                   help="native: through each provider's render (default); json: the neutral list")
    p.add_argument("--out", metavar="DIR", help="one file per document (<backend>.<phase>.<n>.json) + index.json")
    p.add_argument("--no-guard-markers", action="store_true",
                   help="no deny on the engine's ownership markers (where the provider adds one)")
    p.add_argument("--compact", action="store_true", help="action wildcards where they widen nothing")
    p.add_argument("--merge-phases", action="store_true", help="one document set for the phases asked")
    p = add("check", cmd_permissions_check, "check the requirements against the identities that will run them", pc)
    requirement_options(p)
    p.add_argument("--principal", action="append", metavar="B=ID", help="principal to check for backend B")
    p.add_argument("--format", choices=("text", "json"), default="text")
    p.add_argument("--fail-on-unknown", action="store_true", help="an unknown answer is a finding (exit 3)")

    state = commands.add_parser("state", help="inspect and maintain the state store")
    _global_options(state, sub=True)
    st = state.add_subparsers(dest="state_command", metavar="COMMAND")
    st.required = True
    p = add("init", cmd_state_init, "create the store's meta", st)
    p.add_argument("--store-id")
    p.add_argument("--shards", type=int)
    p.add_argument("--kek", metavar="passphrase")
    p.add_argument("--encryption", choices=("fields", "full"), default="fields")
    p.add_argument("--hmac-key", metavar="REF")
    add("list", cmd_state_list, "list the stack's rows", st)
    p = add("show", cmd_state_show, "show a row", st)
    p.add_argument("address")
    p.add_argument("--reveal", action="store_true", help="decrypt sensitive fields (secrets phase)")
    p = add("history", cmd_not_yet("state history", "03"), "history of a row", st)
    p.add_argument("address")
    keys = add("keys", cmd_state_keys, "data and HMAC keys", st)
    kc = keys.add_subparsers(dest="keys_command", metavar="COMMAND")
    kc.required = True
    p = kc.add_parser("list")
    _global_options(p, sub=True)
    p = kc.add_parser("init")
    _global_options(p, sub=True)
    p.add_argument("--mode", choices=("fields", "full"), default="fields")
    p = kc.add_parser("rotate")
    _global_options(p, sub=True)
    p.add_argument("--hmac", action="store_true")
    p = kc.add_parser("delete")
    _global_options(p, sub=True)
    p.add_argument("key_id")
    add("rekey", cmd_state_rekey, "re-encrypt fields under the active data key", st)
    p = add("readers", cmd_state_readers, "which stacks read this stack", st)
    p.add_argument("target", nargs="?", metavar="ADDRESS|export:NAME")
    p.add_argument("--prune", action="store_true")
    p = add("rebuild", cmd_state_rebuild, "rebuild rows from the cloud", st)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--prune", action="store_true")
    p.add_argument("--no-program", action="store_true", help="rebuild from markers only")
    p.add_argument("--no-owner-index", action="store_true",
                   help="list every type by owner, even when the provider serves a tag index (05 owned_types)")
    p = add("release", cmd_not_yet("state release", "03"), "remove markers, keep the object", st)
    p.add_argument("address")
    p = add("forget", cmd_state_forget, "drop a row without touching the cloud", st)
    p.add_argument("address")
    p.add_argument("--confirm", metavar="ADDRESS", help="the address, typed again")
    add("migrate", cmd_state_migrate, "eager row migration", st)
    p = add("copy", cmd_state_copy, "copy the stack's state into an empty store (same store id)", st)
    p.add_argument("--to", required=True, metavar="URL", help="target store: sqlite:<path> or s3://…")
    p.add_argument("--all", action="store_true", help="every stack of the store, not only the project's")
    add("hmac-audit", cmd_state_hmac_audit, "retired HMAC keys still referenced", st)

    lock = commands.add_parser("lock", help="lock file maintenance")
    _global_options(lock, sub=True)
    lc = lock.add_subparsers(dest="lock_command", metavar="COMMAND")
    lc.required = True
    p = add("refresh", cmd_lock, "re-resolve entries", lc)
    p.add_argument("--kind")
    add("prune", cmd_lock, "drop entries no synth uses", lc)
    add("verify", cmd_lock, "synth in strict mode: every lookup is locked; installed providers re-hashed", lc)

    cache = commands.add_parser("cache", help="local caches")
    _global_options(cache, sub=True)
    cc = cache.add_subparsers(dest="cache_command", metavar="COMMAND")
    cc.required = True
    p = add("prune", cmd_cache_prune, "remove installed providers no kept lock file pins", cc)
    p.add_argument("--dry-run", action="store_true", help="list what would be removed")
    p.add_argument("--keep-lock", action="append", metavar="FILE",
                   help="also keep what this lock file pins (repeatable)")

    registry = commands.add_parser("registry", help="registry pins")
    _global_options(registry, sub=True)
    rc = registry.add_subparsers(dest="registry_command", metavar="COMMAND")
    rc.required = True
    p = add("upgrade", cmd_registry_upgrade, "move a registry pin", rc)
    p.add_argument("ns")
    p.add_argument("version", nargs="?")

    sdk = commands.add_parser("sdk", help="editor support")
    _global_options(sdk, sub=True)
    sc = sdk.add_subparsers(dest="sdk_command", metavar="COMMAND")
    sc.required = True
    p = add("stubs", cmd_sdk_stubs, "generate editor stubs for the pinned registries "
                                    "(.pyi, or .d.ts for a deno project)", sc)
    p.add_argument("--out", metavar="DIR", help="default: typings/")

    from .reconcile.commands import add_commands as reconcile_commands  # 17 (M6): argparse only

    reconcile_commands(commands, add)

    for name, (_, help_text) in PLUGIN_COMMANDS.items():
        # Everything after the command is the package's to parse: no option
        # prefix here (prefix_chars), so `--env`, `--json` and `-h` reach it.
        p = commands.add_parser(name, help=help_text, add_help=False, prefix_chars="\0")
        p.add_argument("plugin_args", nargs=argparse.REMAINDER)
        p.set_defaults(plugin=name)

    return parser


# Commands another package serves, found through the ``buldoz.commands``
# entry point group when ``bdz <name>`` runs (never for ``--help``: 13 §
# budget): name → (distribution, help). The entry point is a callable
# ``(argv, prog) -> exit status`` given the arguments after the command;
# it prints its own output, ``--json`` events included.
PLUGIN_COMMANDS = {
    "convert": ("buldoz-convert", "convert a Terraform configuration into a program you own (tf-convert)"),
}


def run_plugin(name: str, argv: list[str], prog: str, as_json: bool) -> int:
    """``bdz <name> <argv…>`` through the package that serves it, or the
    install hint (exit 1) when that package is absent. A ``--json`` given
    before the command is passed on."""
    from importlib.metadata import entry_points

    found = list(entry_points(group="buldoz.commands", name=name))
    if not found:
        dist = PLUGIN_COMMANDS[name][0]
        out = Output(as_json)
        out.error(f"{prog} {name} is served by the {dist} package (github.com/buldoz-dev/{dist}): "
                  "install it in the engine's environment")
        out.event("exit", code=EXIT_ERROR)
        return EXIT_ERROR
    command = found[0].load()
    return int(command([*(["--json"] if as_json and "--json" not in argv else []), *argv], f"{prog} {name}"))


def main(argv: list[str] | None = None, prog: str | None = None) -> int:
    perf.mark("main")
    prog = prog or Path(sys.argv[0]).name or "bdz"
    parser = build_parser("bdz" if prog not in ("buldoz",) else prog)
    try:
        args = parser.parse_args(argv)
    except _UsageError as exc:
        out = Output("--json" in (sys.argv[1:] if argv is None else argv))
        if not out.json:
            exc.parser.print_usage(sys.stderr)
        out.error(f"{exc.parser.prog}: {exc}")
        out.event("exit", code=EXIT_ERROR)
        return EXIT_ERROR
    if getattr(args, "plugin", None):
        return run_plugin(args.plugin, args.plugin_args, parser.prog, bool(getattr(args, "json", False)))
    from buldoz_store.api import Locked

    from .config import ConfigError

    for name in ("directory", "env", "config", "stack", "store", "locked", "json", "verbose"):
        if not hasattr(args, name):
            setattr(args, name, None)
    out = Output(bool(args.json), args.verbose or 0)
    lines = _LogLines.attach(out) if out.verbose else None
    try:
        with perf.phase("cli.command"):
            code = args.func(args, out)
    except CliError as exc:
        out.error(str(exc))
        code = exc.code
    except ConfigError as exc:
        out.error(str(exc))
        code = EXIT_ERROR
    except Locked as exc:
        out.error(f"lease held by another run: {exc}")
        code = EXIT_LOCKED
    except KeyboardInterrupt:
        out.error("interrupted")
        code = 130
    except Exception as exc:  # noqa: BLE001 - every engine error is a clean exit 1 with its message
        # what the program said comes first (it happened first); a program
        # that raised is reported by its own text alone (◆ DX audit E9)
        report = program_report(exc)
        program_output(out, exc, skip=report)
        out.error(str(report["message"]).rstrip() if report is not None else f"{exc.__class__.__name__}: {exc}")
        if (args.verbose or 0) > 1:
            raise
        code = EXIT_ERROR
    finally:
        out.close()
        if lines is not None:
            lines.detach()
    out.event("exit", code=code)
    return code


PROGRAM_OUTPUT_LINES = 40


def synth_lines(logs: list[Mapping[str, Any]], stdout: str = "", stderr: str = "", *, verbose: int = 0,
                skip: Any = None) -> list[str]:
    """The program's log records (06 ``log``: ``buldoz.log.*``, warnings of
    the runtime) then its stdout and stderr (``print``), one ``synth:`` line
    each; ``debug`` records only under ``-v``. ``skip``: a record shown
    otherwise (the failure report of a program that raised)."""
    lines: list[str] = []
    for entry in logs:
        if entry is skip:
            continue
        level = str(entry.get("level") or "info")
        if level == "debug" and verbose < 1:
            continue
        prefix = "" if level == "info" else f"{level}: "
        for i, line in enumerate(str(entry.get("message", "")).rstrip().splitlines() or [""]):
            lines.append(f"synth: {prefix if i == 0 else ''}{line}")
    for stream in (stdout, stderr):
        lines += [f"synth: {line}" for line in (stream or "").rstrip().splitlines()]
    return lines


def _synth_output_once(out: Output) -> Callable[[Any], None]:
    """``settings["_on_synth"]`` (◆ DX audit E10): a synth that succeeded
    shows what the program logged and printed, as Pulumi's "Diagnostics" —
    once per command (an apply that recovers first synthesizes twice, a
    plan that made the store keys plans twice)."""
    def show(synth: Any) -> None:
        if out.synth_shown:
            return
        out.synth_shown = True
        logs = [e for e in synth.logs if e.get("level") != "debug" or out.verbose]
        if not (logs or synth.stdout.strip() or synth.stderr.strip()):
            return
        out.event("synth_output", logs=logs, stdout=synth.stdout, stderr=synth.stderr)
        out.program(synth_lines(synth.logs, synth.stdout, synth.stderr, verbose=out.verbose))

    return show


def program_report(exc: BaseException) -> Mapping[str, Any] | None:
    """◆ DX audit E9: the runtime's own report of a program that raised (06:
    an uncaught exception becomes an ``error`` log, then exit 1) — the last
    ``error`` record of a ``ProgramFailed`` synth. That report is the error,
    not "SynthError: ProgramFailed: the program exited with code 1"."""
    if getattr(exc, "code", None) != "ProgramFailed":
        return None
    from .synth import SynthError

    if not isinstance(exc, SynthError):
        return None
    errors = [e for e in exc.logs if e.get("level") == "error" and str(e.get("message", "")).strip()]
    return errors[-1] if errors else None


def program_output(out: Output, exc: BaseException, *, skip: Any = None) -> None:
    """A failed synth carries what the program said: its logs (an uncaught
    exception arrives as a structured ``log`` with its traceback, 06), its
    stdout and stderr. Show their end, redacted, as ``synth:`` lines (◆ DX
    audit E10: what it printed before failing helps too), or the user only
    sees "exited with code 1". ``skip``: the record shown as the error
    (E9). ``--json``: the ``program_output`` event, as before (error and
    warning records, then stderr)."""
    logs = getattr(exc, "logs", None) or []
    if out.json:
        parts = [str(e.get("message", "")) for e in logs if e.get("level") in ("error", "warning")]
        stderr = getattr(exc, "stderr", "") or ""
        if stderr.strip():
            parts.append(stderr)
        text = "\n".join(p.rstrip() for p in parts if p.strip())
        if text:
            out.event("program_output", stderr=out.redactor("\n".join(text.splitlines()[-PROGRAM_OUTPUT_LINES:])))
        return
    lines = synth_lines(logs, getattr(exc, "stdout", "") or "", getattr(exc, "stderr", "") or "",
                        verbose=out.verbose, skip=skip)
    if len(lines) > PROGRAM_OUTPUT_LINES:
        lines = [f"synth: ({len(lines) - PROGRAM_OUTPUT_LINES} earlier line(s) not shown)",
                 *lines[-PROGRAM_OUTPUT_LINES:]]
    out.program(lines)


def entry() -> None:  # console scripts `buldoz` and `bdz`
    sys.exit(main())


if __name__ == "__main__":
    entry()
