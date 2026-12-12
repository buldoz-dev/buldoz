"""The engine as its own process (docs/plan/step9-recover.md):

    python -m buldoz_engine run     --job <job.json>
    python -m buldoz_engine recover --job <job.json>

A test-and-internal entry point: crash tests ``SIGKILL`` it (no ``finally``,
no flush), and the engine kills itself at the crash points of
``BULDOZ_FAULT`` (``BULDOZ_TEST_FAULTS=1``, 07 § Fault hooks). The
user-facing ``bdz`` CLI (step 18) calls the same functions.

The job file carries what ``run()`` takes::

    {"program": "...", "stack": "...", "store": "sqlite:<path>" | "<path>" | "s3://bucket/prefix?endpoint=…",
     "providers": {kind: {"command": [...], "env": {...}}}, "registries": {ns: dir},
     "config"?, "secrets"?, "answers"?, "settings"?, "backends"?, "project"?, "plan_only"?, "strict"?}

The result is one JSON object on stdout:
``{status, run_id, plan_hash, actions, outcomes, summary, recovery}``.
Exit status: 0 finished/planned, 1 failed, 3 recover blocked.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from buldoz_store.api import Store

from .run import run


def open_store(url: str) -> Store:
    if url.startswith("s3://"):
        from buldoz_store.s3 import S3Store

        return S3Store.open(url, auto_init=True)
    from buldoz_store.sqlite import SQLiteStore

    return SQLiteStore.open(Path(url.removeprefix("sqlite:")), auto_init=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m buldoz_engine")
    parser.add_argument("command", choices=("run", "recover"))
    parser.add_argument("--job", required=True, help="job file (JSON)")
    args = parser.parse_args(argv)
    job: dict[str, Any] = json.loads(Path(args.job).read_text("utf-8"))
    store = open_store(job["store"])
    try:
        result = run(
            job["program"], stack=job["stack"], store=store, providers=job["providers"],
            registries=job["registries"], project=job.get("project", "default"), config=job.get("config"),
            secrets=job.get("secrets"), settings=job.get("settings"), answers=job.get("answers"),
            backends=job.get("backends"), plan_only=bool(job.get("plan_only")), strict=bool(job.get("strict")),
            recover_only=args.command == "recover",
        )
    finally:
        store.close()
    out = {
        "status": result.status, "run_id": result.run_id, "plan_hash": result.plan_hash,
        "actions": result.actions, "outcomes": result.outcomes, "summary": result.plan.get("summary", {}),
        "recovery": result.recovery.to_dict() if result.recovery is not None else None,
    }
    sys.stdout.write(json.dumps(out, sort_keys=True, default=str) + "\n")
    if result.status in ("finished", "planned"):
        return 0
    return 3 if result.status == "blocked" else 1


if __name__ == "__main__":
    raise SystemExit(main())
