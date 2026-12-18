# M6 — Reconciler

Milestone M6 of the [build order](build-order.md#m6--reconciler-proposal):
[17-reconciler.md](../specs/m0/17-reconciler.md), tests RC-* of
[07 § RC](../specs/m0/07-conformance.md#rc-reconciler-rc---milestone-m6).
This file records what each step delivered and what the next ones need.

## M6.1 — queue, scheduler, enrollment, one iteration (done 2026-12-18)

Closes RC-01, RC-02, RC-21 (and ST-22, new). Fake provider, SQLite store,
a local git repository, the queue in SQLite or in memory with a fake clock.
No AWS.

```
$ bdz reconcile enroll -s app --source ../infra --path stacks/app
Enrolled app: /home/me/infra main stacks/app (lock repo)
$ bdz reconcile -s app --once --trigger '{"kind": "source", "revision": "c6f9d711…"}'
  done      create thing
Reconciled app at c6f9d711dc35 (run 01MA50K4ZKB94VSHDNAWC9N90K): finished
$ bdz reconcile -s app --once --dry-run          # up to the plan, writes nothing
  ~ update          thing  (fake:Tagged)
Dry run of app at dca93f52eb1a: holds none, gate no policy before M6.2. Nothing written.
$ bdz reconcile --once --trigger-from-queue --queue sqlite:.buldoz/queue.db
$ bdz reconcile status
  app   Synced   Unknown   desired dca93f52eb1a applied dca93f52eb1a last finished (manual, …)
```

### What was built

New package `buldoz_engine/reconcile/` (nothing else imports it but the
CLI's parser, which loads only its argparse part):

| Module | Does |
|---|---|
| `clock` | system clock, `FakeClock` (advanced by hand), ISO times |
| `triggers` | trigger messages (`make_trigger`: defaults, checks), `dedup_id` (17's JCS hash), `group_id`, `fold` (union of keys/pids, newest revision, `full` if any `full_resync`; `approved`/`resume` recorded as `not_acted`) |
| `queue` | `Queue` (`send`, `receive_group`, `ack`, `extend_visibility`) and `Scheduler` (`at(time, message, name?)`, `fire_due`) protocols; `SQLiteQueue`/`SQLiteScheduler` on one SQLite database, a file (several workers) or `:memory:`; SQS FIFO semantics: one group per stack, a group with a batch in flight is not delivered, 5-minute deduplication, redelivery after the visibility timeout |
| `records` | enrollment (`make_enrollment`, read/write/delete) and status (`update_status`, CAS loop) as store documents; `[reconcile]` of `buldoz.toml` (`ReconcileConfig`) |
| `source` | git: a bare mirror per URL in the cache, `fetch` of the ref at each iteration, `git archive` of each revision once (file lock between workers) |
| `iteration` | `iterate` (R1–R8), `process_batch` (a worker's group batch: ack, or backoff when busy), `_HeldLease` |
| `commands` | `bdz reconcile [--once …]`, `status`, `enroll`, `unenroll` |

Shared files, small edits:

- Store (`buldoz_store`): documents — `get_doc`, `put_doc`, `delete_doc`,
  `list_docs` on SQLite (table `docs`, created by the first write) and S3
  (chains `docs/<key>/`, `null` generation = deleted), store-rpc,
  `PROTOCOL.md`, `ReadOnlyStore` (writes denied). ST-22 on both (S3:
  VersityGW).
- `run.py`: `settings["_run_id"]` names the executor's run;
  `settings["_run_fields"]` (with `ir_hash`, `lock_hash` of the synth,
  now on every apply run made from a synth, as 03 lists them) merged into the run record by
  the executor (`execute.py`, one line); `RunResult.synth` is always the
  run's last synth (it was only set for `bdz synth`).
- `config.py`: `[reconcile]` is a known section (read by the reconciler).
- `cli.py`: registers the `reconcile` commands.

### The iteration (17 § The reconcile iteration, M6.1 form)

1. **R1** reads the enrollment (absent: `not_enrolled`, exit 1, nothing
   written). Suspension and parking come with M6.5 / M6.4.
2. **R2** takes the whole-stack exclusive lease (`acquire_ordered`, lock
   timeout PT30S; `Locked` → `busy`, exit 5, messages left with a backoff)
   and keeps it until R8 (renewal thread). `_HeldLease` serves the engine's
   own acquisitions in that stack from it (renewed first, release is a
   no-op), so recover and the executor run under the iteration's fence.
3. **R3–R6** = `run()`, the code of `bdz apply`, on the program fetched
   at the ref's head: `load_project` on the checkout (`-s` = the enrolled
   stack, `locked` for `lock: repo`, the worker's `BULDOZ_*` variables
   ignored, the enrollment's `env`), refresh `full` on the first iteration,
   a `full_resync` trigger or a last full refresh older than
   `full_resync`. `_confirm` is the R5→R6 seam: the status goes
   `Progressing` before the first mutation. A policy M6.1 cannot enforce
   (`sync = "manual"`, `prune`/`self_heal = false`, a gate, a floor) ends
   the iteration in `Error` before synth: fail closed.
4. **R8** writes the iteration's run when the executor did not (empty
   plan, `Error`), the status (`Synced`/`OutOfSync`/`Error`, revisions,
   `lock_hash`, `failures`, `last_full_refresh`, `next_resync`), re-arms
   the stack's named `resync` schedule, releases the lease.

Dry run: R1, then fetch and `run(plan_only=True)`: no lease, no run, no
status (RC-21 checks the SQLite file byte for byte and the fake's call log).

### Decisions (◆ Proposals written into the specs)

All in [17](../specs/m0/17-reconciler.md) unless noted; contract changes
are marked **contract**.

1. **contract** Store documents (04 § Operations, store-rpc, ST-22): the
   reconciler's records need a keyed CAS object the store did not have.
2. **contract** `runs`: apply runs made from a synth now record `ir_hash`
   and `lock_hash` (03 listed them; nothing wrote them; plan-file applies
   still do not); reconcile runs carry
   `kind: reconcile`, `trigger` (`{kinds, revision, keys, pids, refresh,
   messages, not_acted?}`), `source_revision`.
3. One run of kind `reconcile` per iteration past R2; for an empty plan or
   an `Error`, the iteration writes it, plan hash in `summary.plan_hash`
   (not `runs.plan_hash`: nothing applied). R3's recover keeps its own run.
4. The R2 lease is held to R8 and serves the engine's acquisitions.
5. Scheduler `at(time, message, name?)`: a named entry replaces; one
   `resync/<stack>` schedule re-armed at each R8; no separate
   `full_resync` schedule (last full refresh in the status decides).
6. Queue details: dedup window counts from the first send even if the
   message was deleted (SQS); a superseded receipt acks nothing; busy
   backoff `PT30S × 2^(n−1)`, max PT15M.
7. Enrollment: optional `env`; `enrolled_by = local:<user>@<host>` until
   the `reconcile_admin` phase; default `watch = <path>/**`; re-enroll
   replaces; `unenroll` deletes enrollment and status. `lock: managed`
   refused until M6.5, `source.credentials` until M6.6.
8. Fail closed on policy M6.1 cannot enforce (above), and on unknown
   `[reconcile]` keys.
9. Status: absent until the first iteration; `health: Unknown` until M6.5;
   `last_iteration.outcome` ∈ `running|finished|failed|error`;
   `last_full_refresh`; a failed apply is `OutOfSync`, counted in
   `failures` like an `Error`.
10. CLI: `--once` required; `--trigger-from-queue --queue sqlite:path`
    (fires the due schedules, takes one group batch); `--queue` with
    `--trigger` re-arms `resync` there; `--lock-timeout` (PT30S),
    `--cache-dir`. Exit 0 also for a dry run and an empty queue.
11. Crash points K1, K2, K7, K8 wired now (`pause:K2=<s>` drives RC-02).
12. Documents are not sealed in `full` mode (URL, secret refs, revisions,
    messages; no values).

### Tests

- `conformance/reconcile/test_reconcile.py` (`bdz reconcile` processes;
  the suite feeds the SQLite queue and fires the scheduler through their
  interface, with a fake clock where time must pass): RC-01 (coalescing,
  one reconcile run at r5, dedup window, scheduler `resync` → empty-plan
  iteration), RC-02 (three workers on three queues, one paused at `K2`
  holding app's lease: the second `busy` (exit 5, message in flight,
  backing off), the third on `web` finishes meanwhile; one run per stack),
  RC-21 (dry run: store bytes and dump unchanged, no mutating call, then
  the real iteration applies), errors (broken program, `prune = false`,
  not enrolled), enroll/status/unenroll through the CLI.
- `conformance/store/test_store.py::test_st22_documents_compare_and_set`
  (SQLite and S3).
- `packages/buldoz-engine/tests/test_reconcile_queue.py`: queue/scheduler
  semantics on both implementations, folding, enrollment and
  `[reconcile]` checks.

### Not done in M6.1 (by design)

Policy (holds, gates, stored plans, approvals), yield and continuation,
outbox and parking, health, failure budget and suspension, `lock: managed`
and `config`/`drift_hint` effects, `history`/`suspend`/`resume`/`gc`
commands, AWS runtime.

## What M6.2+ need

- **M6.2 (policy).** Holds need a planner/executor input (`holds: [id]`,
  outcome `held`, dependents `blocked`): an executor change in shared code.
  The gate evaluates `buldoz_engine.cel` over the plan; `plans` table:
  store documents fit (`plans/<stack>/<plan_hash>` as a document holding
  the row, the artifact as a create-only object or a document) — settle
  the S3 name clash with the existing `plans/<plan_hash>/<run_id>` index
  (use `docs/reconcile/<stack>/plans/<hash>`). `bdz approve` must apply
  "that artifact": `apply.apply_plan` takes a plan file path today; it
  needs to accept the stored bytes and the iteration's `_HeldLease`. Remove
  the fail-closed refusal of `ReconcileConfig.unenforced` once enforced.
  Phases `approve` / `reconcile_admin` in `credentials.py`; `enrolled_by`
  from the `reconcile_admin` principal.
- **M6.3 (yield/continuation).** A deadline in the executor (no new call
  past it, yield when every runnable action waits on a `Pending` beyond
  the budget); run status `yielded` and `continuation`; R7 needs `run()`
  (or `apply_plan`) to apply the remaining actions of a stored plan with
  the chain-aware row check and "already applied" exceptions; K3–K6 need
  hook points inside `run()` (recover, synth, plan stored, apply). The
  `resume` trigger is folded already (`not_acted` today).
- **M6.4 (fan-out).** Outbox records (documents keyed `(run_id, consumer,
  kind)` or a table) written by the executor before ending a run that
  changed rows (both `bdz apply` and the reconciler): a hook in
  `remote.publish` or right after it; export value comparison needs the
  export values before/after (`remote.output_values`). Parking at R1 uses
  `list_readers` and the status' `desired_revision`.
- **M6.5.** Registry `health` metadata and the status aggregation (the
  observations are in `RunResult.observations`); failure budget (counts
  exist; add backoff via the scheduler and `Suspended`); fighting from
  `runs.summary` (needs a runs listing per stack: add a store operation or
  a per-stack index document, also needed by `bdz reconcile history`);
  `lock: managed` (a lock document generation chain: documents with CAS);
  drift hints → `observe(invalidated=…)`.
- **M6.6.** SQS/EventBridge implementations of `Queue`/`Scheduler` (same
  protocols), the dispatcher (webhook → `watch` globs are already in the
  enrollment), source credentials via secret refs, the container image
  entrypoint `bdz reconcile --once --trigger-from-queue`.
