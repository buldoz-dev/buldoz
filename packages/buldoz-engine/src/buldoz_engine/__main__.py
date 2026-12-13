"""The engine as its own process (docs/plan/step9-recover.md, step10-planfile.md):

    python -m buldoz_engine run     --job <job.json>
    python -m buldoz_engine recover --job <job.json>
    python -m buldoz_engine plan    --job <job.json>     writes the plan file
    python -m buldoz_engine apply   --job <job.json> --plan <file> [--expect-hash sha256:…]

A test-and-internal entry point: crash tests ``SIGKILL`` it (no ``finally``,
no flush), and the engine kills itself at the crash points of
``BULDOZ_FAULT`` (``BULDOZ_TEST_FAULTS=1``, 07 § Fault hooks). The
user-facing ``bdz`` CLI (step 18) calls the same functions.

The job file carries what ``run()`` takes::

    {"program": "...", "stack": "...", "store": "sqlite:<path>" | "<path>" | "s3://bucket/prefix?endpoint=…",
     "providers": {kind: {"command": [...], "env": {...}, "binary"?: path}}, "registries": {ns: dir},
     "config"?, "secrets"?, "answers"?, "settings"?, "backends"?, "project"?, "plan_only"?, "strict"?,
     "plan_dir"?}

``apply`` reads only ``store``, ``providers``, ``secrets`` and ``settings``
from it: the plan file is the rest.

The result is one JSON object on stdout:
``{status, run_id, plan_hash, plan_path, actions, outcomes, summary, recovery, message}``.
Exit status (13 § Exit codes): 0 finished/planned, 1 error or refused,
3 recover blocked, 4 stale plan or already applied, 6 some actions not done.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from buldoz_store.api import Store

from .apply import apply_plan
from .planfile import PlanFileError
from .run import RunResult, run


def open_store(url: str) -> Store:
    if url.startswith("s3://"):
        from buldoz_store.s3 import S3Store

        return S3Store.open(url, auto_init=True)
    from buldoz_store.sqlite import SQLiteStore

    return SQLiteStore.open(Path(url.removeprefix("sqlite:")), auto_init=True)


def _exit(result: RunResult) -> int:
    if result.status in ("finished", "planned"):
        return 0
    if result.status in ("stale", "already_applied"):
        return 4
    if result.status == "blocked":
        return 3
    execution = result.execution
    if result.status == "failed" and execution is not None and not execution.aborted:
        return 6
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m buldoz_engine")
    parser.add_argument("command", choices=("run", "recover", "plan", "apply"))
    parser.add_argument("--job", required=True, help="job file (JSON)")
    parser.add_argument("--plan", help="plan file (apply)")
    parser.add_argument("--expect-hash", help="refuse a plan whose hash differs (apply)")
    args = parser.parse_args(argv)
    job: dict[str, Any] = json.loads(Path(args.job).read_text("utf-8"))
    store = open_store(job["store"])
    try:
        if args.command == "apply":
            if not args.plan:
                parser.error("apply needs --plan")
            try:
                result = apply_plan(args.plan, store=store, providers=job["providers"], secrets=job.get("secrets"),
                                    settings=job.get("settings"), expect_hash=args.expect_hash)
            except PlanFileError as exc:
                sys.stdout.write(json.dumps({"status": "refused", "code": exc.code, "message": exc.message}) + "\n")
                return 1
        else:
            result = run(
                job["program"], stack=job["stack"], store=store, providers=job["providers"],
                registries=job["registries"], project=job.get("project", "default"), config=job.get("config"),
                secrets=job.get("secrets"), settings=job.get("settings"), answers=job.get("answers"),
                backends=job.get("backends"), plan_only=args.command == "plan" or bool(job.get("plan_only")),
                strict=bool(job.get("strict")), recover_only=args.command == "recover",
                plan_dir=job.get("plan_dir", ".") if args.command == "plan" else None,
            )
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
    sys.stdout.write(json.dumps(out, sort_keys=True, default=str) + "\n")
    return _exit(result)


if __name__ == "__main__":
    raise SystemExit(main())
