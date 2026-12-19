"""The engine as its own process (docs/plan/step9-recover.md, step10-planfile.md):

    python -m buldoz_engine run     --job <job.json>
    python -m buldoz_engine recover --job <job.json>
    python -m buldoz_engine plan    --job <job.json>     writes the plan file
    python -m buldoz_engine apply   --job <job.json> --plan <file> [--expect-hash sha256:…]
    python -m buldoz_engine refresh --job <job.json>     observe and write the cache rows (step 11)
    python -m buldoz_engine rebuild --job <job.json>     rebuild rows from the cloud (step 13; job:
                                                           ``program`` optional, ``dry_run``, ``prune``)

A test-and-internal entry point: crash tests ``SIGKILL`` it (no ``finally``,
no flush), and the engine kills itself at the crash points of
``BULDOZ_FAULT`` (``BULDOZ_TEST_FAULTS=1``, 07 § Fault hooks). The
user-facing ``bdz`` CLI (step 18) calls the same functions.

The job file carries what ``run()`` takes::

    {"program": "...", "stack": "...", "store": "sqlite:<path>" | "<path>" | "s3://bucket/prefix?endpoint=…",
     "providers": {kind: {"command": [...], "env": {...}, "binary"?: path, "pin"?: hash}}, "registries": {ns: dir},
     "config"?, "secrets"?, "answers"?, "settings"?, "backends"?, "project"?, "plan_only"?, "strict"?,
     "plan_dir"?, "refresh"?: "auto"|"full"|"none", "detailed_exitcode"?, "no_secrets"?, "lock_path"?}

``settings.credentials`` is the ``[credentials]`` table of 13 (10: one
identity per (backend, phase); step 12).

``apply`` reads only ``store``, ``providers``, ``secrets`` and ``settings``
from it: the plan file is the rest.

The result is one JSON object on stdout:
``{status, run_id, plan_hash, plan_path, actions, outcomes, summary, recovery, message}``.
Exit status (13 § Exit codes): 0 finished / planned / nothing to do, 1 error,
refused or recover blocked, 2 changes planned (``detailed_exitcode``), 3 strict
findings under ``strict``, 4 stale plan or already applied, 5 lease held by
another run, 6 some actions not done.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from buldoz_store.api import Locked, Store

from .apply import apply_plan
from .crypto import harden_process
from .planfile import PlanFileError
from .rebuild import rebuild
from .run import RunResult, run


def open_store(url: str) -> Store:
    if url.startswith("s3://"):
        from buldoz_store.s3 import S3Store

        return S3Store.open(url, auto_init=True)
    from buldoz_store.sqlite import SQLiteStore

    return SQLiteStore.open(Path(url.removeprefix("sqlite:")), auto_init=True)


def _exit(result: RunResult, detailed: bool = False) -> int:
    if result.status == "planned":
        return 2 if detailed and result.actions else 0
    if result.status in ("finished", "refreshed"):
        return 0
    if result.status in ("stale", "already_applied"):
        return 4
    if result.status == "strict":
        return 3
    execution = result.execution
    if result.status == "failed" and execution is not None and not execution.aborted:
        return 6
    return 1


def _dispatch(args: argparse.Namespace, job: dict[str, Any], store: Store) -> RunResult:
    if args.command == "apply":
        return apply_plan(args.plan, store=store, providers=job["providers"], secrets=job.get("secrets"),
                          settings=job.get("settings"), expect_hash=args.expect_hash)
    return run(
        job["program"], stack=job["stack"], store=store, providers=job["providers"],
        registries=job["registries"], project=job.get("project", "default"), config=job.get("config"),
        secrets=job.get("secrets"), settings=job.get("settings"), answers=job.get("answers"),
        backends=job.get("backends"), plan_only=args.command == "plan" or bool(job.get("plan_only")),
        strict=bool(job.get("strict")), recover_only=args.command == "recover",
        plan_dir=job.get("plan_dir", ".") if args.command == "plan" else None,
        refresh=job.get("refresh", "auto"), refresh_only=args.command == "refresh",
        no_secrets=bool(job.get("no_secrets")), lock_path=job.get("lock_path"),
        targets=job.get("targets"),
    )


def _rebuild(job: dict[str, Any], store: Store) -> int:
    """``bdz state rebuild`` (03 § Rebuild): exit 0 rebuilt or dry run
    (conflicts and vanished rows are reported, not errors), 1 refused, 5 locked."""
    try:
        report = rebuild(
            job.get("program"), stack=job["stack"], store=store, providers=job["providers"],
            registries=job["registries"], backends=job.get("backends"), project=job.get("project", "default"),
            config=job.get("config"), secrets=job.get("secrets"), settings=job.get("settings"),
            answers=job.get("answers"), dry_run=bool(job.get("dry_run")), prune=bool(job.get("prune")),
        )
    except Locked as exc:
        sys.stdout.write(json.dumps({"status": "locked", "message": str(exc)}) + "\n")
        return 5
    finally:
        store.close()
    sys.stdout.write(json.dumps(report.to_dict(), sort_keys=True, default=str) + "\n")
    return 1 if report.status == "refused" else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m buldoz_engine")
    parser.add_argument("command", choices=("run", "recover", "plan", "apply", "refresh", "rebuild"))
    parser.add_argument("--job", required=True, help="job file (JSON)")
    parser.add_argument("--plan", help="plan file (apply)")
    parser.add_argument("--expect-hash", help="refuse a plan whose hash differs (apply)")
    args = parser.parse_args(argv)
    harden_process()  # 15 § Process hygiene: no core dump, not dumpable (the engine holds plaintexts)
    job: dict[str, Any] = json.loads(Path(args.job).read_text("utf-8"))
    if args.command == "apply" and not args.plan:
        parser.error("apply needs --plan")
    store = open_store(job["store"])
    if args.command == "rebuild":
        return _rebuild(job, store)
    try:
        result = _dispatch(args, job, store)
    except Locked as exc:
        sys.stdout.write(json.dumps({"status": "locked", "message": str(exc)}) + "\n")
        return 5
    except PlanFileError as exc:
        sys.stdout.write(json.dumps({"status": "refused", "code": exc.code, "message": exc.message}) + "\n")
        return 1
    finally:
        store.close()
    execution = result.execution
    out = {
        "status": result.status, "run_id": result.run_id, "plan_hash": result.plan_hash,
        "plan_path": result.plan_path, "actions": result.actions, "outcomes": result.outcomes,
        "summary": result.plan.get("summary", {}), "message": result.message,
        "execution": execution.summary if execution is not None else None,
        "recovery": result.recovery.to_dict() if result.recovery is not None else None,
    }
    if result.redactor is not None:
        out = result.redactor(out)  # 15 § Redaction: --json events never carry a sensitive value
    sys.stdout.write(json.dumps(out, sort_keys=True, default=str) + "\n")
    return _exit(result, detailed=bool(job.get("detailed_exitcode")))


if __name__ == "__main__":
    raise SystemExit(main())
