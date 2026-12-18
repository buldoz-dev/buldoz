"""``bdz reconcile …`` (17 § CLI additions), M6.1:

    bdz reconcile -s app --once [--trigger JSON] [--dry-run] [--queue URL]
    bdz reconcile --once --trigger-from-queue --queue sqlite:PATH
    bdz reconcile status [-s app] [--json]
    bdz reconcile enroll -s app --source GIT [--ref main] [--path .] [--watch GLOB…] …
    bdz reconcile unenroll -s app

The store is ``--store`` or the project's (``buldoz.toml`` around ``-C``);
the reconciled program is read from the enrolled source, never from the
current directory. Imported by ``cli.build_parser``: argparse only at module
level."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
from typing import Any

__all__ = ["add_commands"]


def _store_url(args: argparse.Namespace) -> str:
    from ..config import _absolute_store, load_project

    if args.store:
        return _absolute_store(args.store, Path(args.directory or ".").resolve())
    overrides = dict(item.partition("=")[::2] for item in args.config or [])
    return load_project(args.directory, env=args.env, config=overrides, stack=args.stack).store_url


def _open(args: argparse.Namespace) -> tuple[Any, str]:
    from ..cli import open_store

    url = _store_url(args)
    return open_store(url), url


def _stack(args: argparse.Namespace) -> str:
    from ..cli import CliError

    if not args.stack:
        raise CliError("-s <stack>: the enrolled stack")
    return args.stack


def _duration(text: str | None, default: float) -> float:
    from ..cli import CliError
    from ..observe import parse_duration

    if not text:
        return default
    try:
        return parse_duration(text)
    except ValueError as exc:
        raise CliError(str(exc)) from None


def cmd_reconcile(args: argparse.Namespace, out: Any) -> int:
    import json

    from ..cli import CliError
    from .clock import iso, system_clock
    from .iteration import Options, iterate, process_batch
    from .queue import open_queue
    from .triggers import TriggerError, make_trigger

    if not args.once:
        raise CliError("bdz reconcile runs one iteration per call: pass --once (a long-running reconciler is the "
                       "managed runtime, M6.6)")
    if args.trigger_from_queue and (args.trigger or args.dry_run):
        raise CliError("--trigger-from-queue takes its triggers from the queue: no --trigger, no --dry-run")
    if args.trigger_from_queue and not args.queue:
        raise CliError("--trigger-from-queue needs --queue sqlite:<path>")
    store, url = _open(args)
    queue = scheduler = None
    try:
        if args.queue:
            try:
                queue, scheduler = open_queue(args.queue)
            except ValueError as exc:
                raise CliError(str(exc)) from None
        options = Options(lock_timeout=_duration(args.lock_timeout, 30.0), dry_run=args.dry_run,
                          cache_dir=Path(args.cache_dir) if args.cache_dir else None, scheduler=scheduler,
                          store_url=url)
        if args.trigger_from_queue:
            scheduler.fire_due(queue)
            batch = queue.receive_group()
            if not batch:
                out.event("reconcile", outcome="idle", message="the queue has no message to deliver")
                out.text("Nothing to reconcile: the queue has no message to deliver.")
                return 0
            outcome = process_batch(store, queue, batch, options)
        else:
            stack = _stack(args)
            store_id = store.meta()[0]["store_id"]
            try:
                raw = json.loads(args.trigger) if args.trigger else {"kind": "manual"}
                trigger = make_trigger(raw, store_id=store_id, stack=stack, at=iso(system_clock()))
            except (ValueError, TriggerError) as exc:
                raise CliError(f"--trigger: {exc}") from None
            if trigger["stack"] != stack:
                raise CliError(f"--trigger is for stack {trigger['stack']}, not {stack}")
            outcome = iterate(store, stack, [trigger], options)
    finally:
        store.close()
        if queue is not None:
            queue.close()
    _report(out, outcome)
    return outcome.exit_code


def _report(out: Any, outcome: Any) -> None:
    from ..render import render_outcomes, render_plan

    out.event("reconcile", **outcome.to_event())
    revision = (outcome.revision or "")[:12] or "?"
    if outcome.outcome == "dry_run":
        out.text(render_plan(outcome.plan or {"actions": []}, plan_hash=outcome.plan_hash))
        out.text(f"Dry run of {outcome.stack} at {revision}: holds none, gate {outcome.gate['message']}. "
                 "Nothing written.")
        return
    if outcome.outcome == "busy":
        out.error(f"{outcome.stack}: {outcome.message} (messages left in the queue)")
        return
    if outcome.outcome in ("error", "not_enrolled"):
        out.error(f"{outcome.stack}: {outcome.message}")
        return
    result = outcome.result
    if result is not None and result.execution is not None:
        out.text(render_outcomes(result.outcomes, result.status, list(result.execution.exports)))
    elif outcome.outcome == "finished":
        out.text("No changes.")
    line = f"Reconciled {outcome.stack} at {revision} (run {outcome.run_id}): {outcome.outcome}"
    out.text(line)
    if outcome.message and outcome.exit_code:
        out.error(outcome.message)


def cmd_status(args: argparse.Namespace, out: Any) -> int:
    from .records import read_status

    store, _ = _open(args)
    try:
        if args.stack:
            stacks = [args.stack]
        else:
            stacks = sorted({key.split("/")[1] for key in store.list_docs("reconcile")
                             if key.endswith("/enrollment")})
        records = [{"stack": stack, "enrolled": store_has(store, stack), "status": read_status(store, stack)}
                   for stack in stacks]
    finally:
        store.close()
    out.event("reconcile_status", stacks=records)
    if not records:
        out.text("No stack is enrolled.")
    for item in records:
        status = item["status"]
        if not item["enrolled"]:
            out.text(f"  {item['stack']:<24} not enrolled")
        elif status is None:
            out.text(f"  {item['stack']:<24} enrolled, no iteration yet")
        else:
            last = status.get("last_iteration") or {}
            out.text(f"  {item['stack']:<24} {status.get('sync') or '-':<11} {status.get('health') or '-':<9} "
                     f"desired {(status.get('desired_revision') or '-')[:12]:<12} "
                     f"applied {(status.get('applied_revision') or '-')[:12]:<12} "
                     f"last {last.get('outcome', '-')} ({last.get('trigger', '-')}, {last.get('finished_at') or '-'})")
            if last.get("message"):
                out.text(f"  {'':<24} {last['message']}")
    return 0


def store_has(store: Any, stack: str) -> bool:
    from .records import read_enrollment

    return read_enrollment(store, stack) is not None


def cmd_enroll(args: argparse.Namespace, out: Any) -> int:
    import getpass
    import os
    import socket

    from ..cli import CliError
    from .clock import iso, system_clock
    from .records import EnrollmentError, make_enrollment, write_enrollment

    stack = _stack(args)
    source = args.source
    if "://" not in source and not source.startswith("git@") and Path(source).exists():
        source = str(Path(source).resolve())  # a local repository: the reconciler may run from anywhere
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 - no user name (container): the uid
        user = str(os.getuid())
    try:
        record = make_enrollment(
            stack=stack, git=source, ref=args.ref, path=args.path, credentials=args.source_credentials,
            lock=args.lock, watch=args.watch, floor_gate=args.floor_gate, trust_domain=args.trust_domain,
            enrolled_at=iso(system_clock()), enrolled_by=f"local:{user}@{socket.gethostname()}")
    except EnrollmentError as exc:
        raise CliError(str(exc)) from None
    if args.env:
        record["env"] = args.env
    store, _ = _open(args)
    try:
        previous, version = write_enrollment(store, record)
    finally:
        store.close()
    out.event("enrolled", enrollment=record, previous=previous, version=version)
    out.text(f"{'Re-enrolled' if previous else 'Enrolled'} {stack}: {record['source']['git']} "
             f"{record['source']['ref']} {record['source']['path']} (lock {record['lock']})")
    return 0


def cmd_unenroll(args: argparse.Namespace, out: Any) -> int:
    from ..cli import CliError
    from .records import delete_records

    stack = _stack(args)
    store, _ = _open(args)
    try:
        found = delete_records(store, stack)
    finally:
        store.close()
    if not found:
        raise CliError(f"stack {stack} is not enrolled")
    out.event("unenrolled", stack=stack)
    out.text(f"Unenrolled {stack}: its resources and state are untouched, no iteration will run")
    return 0


def add_commands(commands: Any, add: Callable[..., argparse.ArgumentParser]) -> None:
    """``bdz reconcile`` and its subcommands, on ``build_parser``'s helpers."""
    p = add("reconcile", cmd_reconcile, "reconciler: one iteration (--once), status, enrollment")
    p.add_argument("--once", action="store_true", help="run one iteration and exit")
    p.add_argument("--trigger", metavar="JSON", help='the trigger (default {"kind": "manual"})')
    p.add_argument("--trigger-from-queue", action="store_true", help="take one group of messages from --queue")
    p.add_argument("--queue", metavar="URL", help="sqlite:<path>: the local queue and scheduler")
    p.add_argument("--dry-run", action="store_true", help="up to the plan; writes nothing")
    p.add_argument("--lock-timeout", metavar="DURATION", help="lease wait before `busy` (default PT30S)")
    p.add_argument("--cache-dir", metavar="DIR", help="source cache (default ~/.cache/buldoz/reconcile)")
    sub = p.add_subparsers(dest="reconcile_command", metavar="COMMAND")
    q = add("status", cmd_status, "status records of the enrolled stacks", sub)
    q = add("enroll", cmd_enroll, "enroll a stack (its source and policy floor)", sub)
    q.add_argument("--source", required=True, metavar="GIT", help="repository URL or local path")
    q.add_argument("--ref", default="main", help="branch or tag (default main)")
    q.add_argument("--path", default=".", help="directory of buldoz.toml in the repository")
    q.add_argument("--source-credentials", metavar="REF", help="secret ref of the source credentials")
    q.add_argument("--lock", choices=("repo", "managed"), default="repo")
    q.add_argument("--watch", action="append", metavar="GLOB", help="paths whose change concerns the stack")
    q.add_argument("--floor-gate", metavar="CEL", help="gate git cannot weaken")
    q.add_argument("--trust-domain", default="default")
    add("unenroll", cmd_unenroll, "remove a stack's enrollment and status", sub)
