# 17 — Reconciler ("Argo CD mode")

**(proposal)** — whole doc. Not part of M1; built as milestone M6
([build order](../../plan/build-order.md#m6--reconciler-proposal)).

A long-running reconciler keeps each enrolled stack converged on its
source (a git revision plus live configuration), reacting to triggers
instead of waiting for someone to run `bdz apply`. It adds **no new
engine semantics**: one reconcile iteration is `recover → synth → plan →
policy → apply` with the pieces specified in 03–16. What is new is
around it: triggers, a queue, a policy layer that can hold actions or
whole plans, stored plans waiting for approval, an iteration that can
span several short-lived invocations, an outbox for cross-stack
fan-out, and a status record.

## Principles

1. **One iteration = one plan.** The reconciler never applies anything a
   plan did not show. A plan may need several invocations to finish
   (yield/continue), but it is still that plan, under the envelope rule
   ([08 § Envelope rule](08-plan.md#envelope-rule-the-answer-to-q1)).
2. **The store serializes, the queue only economizes.** Correctness comes
   from leases and fences ([04 § Leases and fencing](04-state-store.md#leases-and-fencing)),
   as for any `bdz apply`. The queue (one FIFO group per stack) avoids
   wasted invocations; losing its ordering never corrupts state.
3. **Triggers are hints.** A trigger only says "iterate this stack soon".
   What gets applied always comes from a fresh synth and a fresh
   observation (09). Change events never replace a read
   ([09 § Freshness](09-drift.md#freshness)).
4. **Same code as the CLI.** `bdz reconcile --once` runs exactly the
   iteration the Lambda runs; the managed runtime is packaging.
5. **Everything the reconciler decides is recorded** in the store
   (`runs`, `plans`, status), so `bdz reconcile status` and the audit
   trail work without the runtime's logs.

## Enrollment and configuration

A stack is reconciled once it is **enrolled** in the store
(`bdz reconcile enroll`), which records where its source is and a policy
floor that git cannot weaken. The rest of the policy lives with the
program, in the project's `buldoz.toml` ([13 § buldoz.toml](13-cli-config.md#buldoztoml)),
so it is reviewed like code and read **from the revision being
reconciled**.

```toml
# buldoz.toml of the project (read at the reconciled revision)
[reconcile]
sync = "auto"            # auto | manual (manual: every non-empty plan waits for approval)
prune = true             # deletes of resources removed from the program run automatically
self_heal = true         # drift is reverted automatically (09 default); false: reported, held
gate = "plan.actions.exists(a, a.kind == 'replace' || (a.kind == 'delete' && a.type.startsWith('aws:AWS::RDS::')))"
resync = "PT1H"          # periodic iteration (refresh auto)
full_resync = "PT24H"    # periodic iteration with refresh full
runner = "lambda"        # lambda | fargate | codebuild
deadline = "PT14M"       # invocation budget (lambda: from the context's remaining time)
approval_ttl = "PT24H"   # stored plans expire (08 `expires_at`)

[reconcile.failure_budget]
max_failures = 3         # consecutive failed iterations before Suspended
window = "PT1H"
backoff = "PT1M"         # doubles per failure, capped at resync

[reconcile.fighting]
max_reverts = 3          # same resource reverted this many times…
window = "PT1H"          # …within this window → its reverts are held
```

Enrollment record (store, `reconcile/<stack>/enrollment`, written only by
`bdz reconcile enroll|unenroll`, phase `reconcile_admin`):

```json
{
  "enrollment_version": 1,
  "stack": "app",
  "source": { "git": "https://github.com/acme/infra", "ref": "main", "path": "stacks/app",
              "credentials": "secret:aws-sm:/buldoz/github-app" },
  "lock": "repo",
  "watch": ["stacks/app/**", "lib/**"],
  "floor": { "gate": "plan.actions.exists(a, a.kind == 'delete' && a.type == 'aws:AWS::S3::Bucket')",
             "self_heal": null, "prune": null },
  "trust_domain": "platform",
  "enrolled_at": "2026-12-13T10:00:00Z",
  "enrolled_by": "arn:aws:sts::123456789012:assumed-role/platform-admin/alice"
}
```

- `source.ref` is a branch or tag; each iteration resolves it to a commit
  (`revision`) and reconciles that commit. Source fetches are cached by
  revision.
- `lock`: `repo` — the committed `buldoz.lock` in **strict mode**
  ([06 § Lock file](06-synth-rpc.md#lock-file)); a miss ends the
  iteration in `Error` naming the call's origin, nothing planned. `managed`
  — see [§ Configuration triggers](#configuration-triggers-ssm-appconfig).
- `watch`: path globs (relative to the repository root) whose change
  concerns this stack; a push touching none of them is ignored for it.
- `floor`: the effective gate is `floor.gate || gate`; a non-null
  `floor.self_heal`/`floor.prune` `false` overrides git's `true`. A
  commit can tighten the policy, never loosen the floor.
- `trust_domain`: stacks sharing committers and credentials; see
  [§ Isolation and credentials](#isolation-and-credentials).

**◆ Proposal (M6.1)** — enrollment details:

- `env` (optional): the `[env.<name>]` of `buldoz.toml` the stack is
  reconciled with (`bdz reconcile enroll -e prod …`); absent: top level.
  The program's configuration comes only from the revision and the
  enrollment: the worker's `BULDOZ_*` variables (stack, store, config
  values, environment) do not apply to a reconciled stack. `env:` secret
  refs are still read from the worker's environment (local runs).
- `enrolled_by` of a local `enroll` is `local:<user>@<host>` until the
  `reconcile_admin` phase gives a principal (M6.2).
- `watch` defaults to `<path>/**` (`**` for the repository root).
- Re-enrolling an enrolled stack replaces its record (compare-and-set on
  the version read); `unenroll` deletes the enrollment and the status
  record, never the stack's state.
- Until their milestone, enrollment refuses `lock: managed` (M6.5), and an
  iteration refuses `source.credentials` (secret refs, M6.6: a local
  reconciler uses the machine's git credentials).
- Source fetch: one bare mirror per repository URL in the worker's cache
  (`~/.cache/buldoz/reconcile`, `--cache-dir`), the ref fetched at each
  iteration, the tree of each revision exported once and only read after.

**◆ Proposal (M6.1)** — a policy M6.1 cannot enforce is refused, not
ignored: until holds and gates exist (M6.2), an iteration whose `[reconcile]`
(or floor) sets `sync = "manual"`, `prune = false`, `self_heal = false` or a
`gate` ends in `Error` ("needs holds and gates (M6.2)") and applies nothing.
Unknown keys of `[reconcile]` are an `Error` too.

## Triggers

Every trigger becomes a queue message for one stack:

```json
{ "trigger_version": 1, "store_id": "…", "stack": "app",
  "kind": "source", "revision": "4f1c…", "at": "2026-12-13T10:02:11Z",
  "keys": [], "pids": [] }
```

| `kind` | Emitted by | Carries | Effect on the iteration |
|---|---|---|---|
| `source` | git webhook (signature verified) for a push on `source.ref` touching `watch` | `revision` | reconcile that revision (or newer: always the ref's head at fetch time) |
| `config` | EventBridge rule on SSM Parameter Store / AppConfig changes, matched through the watch index | `keys` (parameter names, AppConfig profile ids) | `managed` lock: re-resolve the lock entries reading those keys; `repo` lock: recorded, no effect (the lock pins values) |
| `stack_changed` | outbox of a producer stack's run ([§ Fan-out](#fan-out-between-stacks)) | producer, targets | plain re-synth: `remote()` reads are live ([16](16-remote-values.md#b-reading-consumer-side)) |
| `drift_hint` | EventBridge rule on CloudTrail management events, mapped to stacks through the pid index | `pids` | those pids are stale for this iteration, exactly like an `events()` hit ([05 § events](05-backend.md#eventscursor--event-cursor), [09 § Freshness](09-drift.md#freshness)) |
| `resync` / `full_resync` | scheduler, per stack | — | iteration with `refresh=auto` / `refresh=full` (◆ M6.1: see below) |
| `approved` | `bdz approve` | `plan_hash` | apply that stored plan ([§ Approvals](#approvals)) |
| `resume` | scheduler, after a yield | `run_id` | continue that run ([§ Yield and continuation](#yield-and-continuation)) |
| `settled` | outbox of any iteration end | producer | wakes consumers waiting on it ([§ Ordering](#ordering-producer-before-consumer)) |
| `manual` | `bdz reconcile -s app` | — | iterate now |

**◆ Proposal (M6.1)** — one schedule per stack, named `resync/<stack>`,
re-armed by every iteration end (R8) at `now + resync` (`next_resync` in
the status): a stack that iterates often is not also resynced. No separate
`full_resync` schedule: an iteration refreshes `full` when its folded
trigger holds a `full_resync` or the status' `last_full_refresh` is older
than `full_resync` (or absent: the first iteration is a full one).
`approved` (M6.2) and `resume` (M6.3) triggers are accepted before their
milestone and recorded as `not_acted` in the run's `trigger` and the status;
`config` keys and `drift_hint` pids are recorded, acted on in M6.5.

### Queue and coalescing

- One SQS **FIFO** queue per store; `MessageGroupId = <store_id>/<stack>`
  (one stack's messages are delivered in order, to one consumer at a time;
  different stacks in parallel). `MessageDeduplicationId` =
  `sha256(JCS([stack, kind, revision, keys, pids, plan_hash, run_id]))`:
  identical triggers within SQS's 5-minute window collapse.
- A worker receives up to 10 messages of the group and handles them as
  **one iteration**: the union of `keys` and `pids`, the newest
  `revision`, `refresh=full` if any message is `full_resync`. `approved` and
  `resume` are handled first (they continue an existing plan); the others
  are folded into the next plan.
- Messages are deleted only when the iteration reaches a recorded outcome
  (finished, awaiting approval, yielded, suspended); a crash leaves them in
  the queue, redelivered after the visibility timeout (≥ invocation
  timeout + 60 s).
- The engine sees a **queue interface** (`send`, `receive_group`, `ack`,
  `extend_visibility`) and a **scheduler interface** (`at(time, message)`);
  SQS and EventBridge Scheduler implement them in AWS, an in-memory/SQLite
  implementation with a fake clock in the conformance suite.
- **◆ Proposal (M6.1)** — the interfaces, as built:
  - `send(message)` → message id, or none when deduplicated (the window
    counts from the first send, whether or not that message was deleted
    since, as SQS does); `receive_group(max ≤ 10, visibility_timeout)` →
    the messages of **one** group in order, never a group that has a
    message in flight; `ack(receipts)` ignores a receipt superseded by a
    redelivery; `extend_visibility(receipts, seconds)` (0: visible at once).
  - `at(time, message, name?)`: a **named** entry replaces the pending
    entry of that name (EventBridge Scheduler's named schedules).
    `fire_due` sends what is due (what EventBridge does by itself).
  - Local implementation: one SQLite database (`sqlite:<path>`, shared by
    several workers, or in memory) holding both, with an injectable clock.
  - A `busy` iteration makes its messages visible again after
    `PT30S × 2^(deliveries − 1)`, at most `PT15M`.

### Configuration triggers (SSM, AppConfig)

Lookups are pinned in the lock file and never expire on their own
([06 § Lock file](06-synth-rpc.md#lock-file)). For a reconciled stack
that should follow a live parameter, the enrollment sets `lock: managed`:

- The reconciler keeps the stack's lock document in the store
  (`reconcile/<stack>/lock`, a generation chain like any S3 object,
  [04 § S3 layout](04-state-store.md#s3-layout)), seeded from the
  committed `buldoz.lock` at enrollment and whenever the committed file
  changes (the committed entries win).
- A `config` trigger re-resolves exactly the entries whose `args` name a
  changed key (`bdz lock refresh` semantics, phase `resolve`), writes the
  new lock generation, then synthesizes. Misses are resolved and written
  (resolve mode), never left to fail.
- Each run records the `lock_hash` it used ([03 § runs](03-state.md#runs--authoritative-audit)),
  and `bdz reconcile history` shows the lock diff between runs, so a
  value change stays visible even though no commit carries it.
- The **watch index** (`reconcile/watch-index`, cache) maps keys and
  pids to stacks; each iteration rewrites its stack's entries from the
  lock entries it consumed and the rows it holds. Losing it loses
  triggers, never correctness: `resync` still converges.

### Drift hints from CloudTrail

- An EventBridge rule forwards management events of the services the
  enrolled stacks use to the dispatcher, which maps resource identifiers
  to pids, then pids to stacks (watch index), and enqueues `drift_hint`.
- Events made by the stack's own apply principal (`runs.actor`) within
  a run's `[started_at, finished_at + 60 s]` are dropped: the reconciler
  does not trigger itself.
- A hint makes the listed pids stale for this iteration (non-bulk types
  are read even within `max_age`); bulk types are observed on every plan
  anyway ([09 § Freshness](09-drift.md#freshness)). Hints never carry
  content into the plan.

## The reconcile iteration

State machine for one stack. `Kn` are crash points (07 fault hooks, RC-04).

```
          ┌───────────── trigger(s) received (group batch) ─────────────┐
          ▼                                                             │
 K1  [R1 admit]  suspended? → record triggers, ack, stop                │
          │      waiting on producers? → park (§ Ordering), ack, stop   │
          ▼                                                             │
 K2  [R2 lease]  whole-stack exclusive lease (lock timeout PT30S)       │
          │      busy → leave messages (visibility backoff), stop ──────┘
          ▼
 K3  [R3 recover] 03 § Recover on the stack
          │
          ▼      unfinished run of this stack (yielded / interrupted)?
          ├──yes──► [R7 continue] apply the rest of its plan ───────────┐
          │                                                             │
 K4  [R4 synth]  fetch revision, lock (repo strict | managed), synth    │
          │      error → status Error, ack, stop                        │
          ▼                                                             │
 K5  [R5 plan]   plan (refresh per trigger, drift_hint pids stale)      │
          │      policy: holds (self_heal, prune, fighting), gate       │
          │      empty after holds → [R8]                               │
          │      gate → store plan awaiting approval, ack, stop         │
          ▼                                                             │
 K6  [R6 apply]  08 apply of the in-memory plan, minus holds,           │
          │      deadline-aware                                         │
          ├──deadline──► [R7′ yield] run → yielded, schedule resume,    │
          │                          release lease, ack, stop           │
          ▼                                                             │
 K7  [R8 finish] outbox (stack_changed, settled), status, ◄─────────────┘
 K8              run finished/failed, release lease, ack
```

| Point | Crash there leaves | What happens next |
|---|---|---|
| K1 (after admit, before lease) | nothing written | message redelivered, iteration restarts |
| K2 (lease acquired, before recover) | a lease that expires | redelivery; takeover after TTL, recover runs (04) |
| K3 (inside recover) | recover's own state | recover is idempotent (03); next iteration recovers again |
| K4 (synth; managed lock generation written) | possibly a new lock generation | harmless: the next synth reads it; the run never started |
| K5 (plan stored, before `plans` index updated) | an unreferenced artifact object | GC'd by `bdz reconcile gc` / bucket lifecycle; redelivery re-plans (new `plan_hash`) and supersedes |
| K6 (inside apply) | a `running` run with journal entries (any write-protocol crash point of 03) | redelivery → R2 takeover marks the run `interrupted` and R3 recovers its entries; R7 continues **the same plan** |
| K7 (after the last journal `done`, before the outbox) | finished work, no events | the continuation (or recover of the interrupted run) writes the outbox conservatively ([§ Outbox](#outbox)) |
| K8 (outbox written, run not marked finished) | events delivered, run `running` | as K6; continuation finds nothing left to do, marks it finished; duplicate events are harmless (they are hints) |

Rule that makes this simple: **before planning anything new, an
iteration continues every unfinished run of its stack** (`yielded`, or
`interrupted` with a `plan_hash`). If the continuation is stale (a foreign
change since the plan), it ends `stale` and the same iteration plans
afresh.

**◆ Proposal (M6.1)** — how the iteration maps onto the engine:

- R2's lease is held **from R2 to R8**. R3–R6 are `bdz apply`'s code
  (recover, synth, plan, apply) with the program taken from the source at
  the revision; their own exclusive acquisitions in the stack are served by
  the iteration's lease (renewed first, released only at R8), so no other
  run of the stack slips in between the plan and its apply. The lease's
  holder `run_id` is the iteration's run.
- Every iteration past R2 leaves **one run of kind `reconcile`**: the
  executor's run when the plan has actions; otherwise one the iteration
  writes at R8 (`finished` for an empty plan, `failed` with
  `summary.error` for an `Error`), whose plan hash is in
  `summary.plan_hash`, not in `runs.plan_hash` (nothing was applied). R3's
  recover keeps its own run (kind `recover`).
- `busy` (lock timeout) and "not enrolled" leave no run and no status
  change; a dry run (`--dry-run`) takes no lease and writes nothing.
- An `Error` (source fetch, configuration, synth, a refused run) and a
  failed apply both count in `failures`; an `Error` sets `sync: Error`, a
  failed apply `OutOfSync` (backoff and suspension: M6.5).
- Crash points `K1`, `K2`, `K7` (run record written, before the status)
  and `K8` (status written, before the lease release) exist from M6.1;
  the others come with continuation (M6.3).

## Policy

Evaluated in R5, on the plan the planner produced. Policy never changes
what the planner computes; it decides which actions run now.

### Holds

A **held** action is not executed in this iteration; its dependents are
`blocked` (same propagation as a failed action, [08 § Apply](08-plan.md#apply) step 8).
"Plan or less" ([08 § Principles](08-plan.md#principles)) makes this
legal. New apply input: `holds: [action id]`, recorded per action as
outcome `held` in the run.

| Policy | Held actions |
|---|---|
| `self_heal = false` | every action whose reason is drift ([09 § What is drift](09-drift.md#what-is-drift)): `revert`, `create` (deleted outside), exclusive-collection `delete` (drift), marker reverts; also the drift part of a change+drift `update` is **not** separable — that update is held too and reported |
| `prune = false` | `delete` of resources removed from the program (`reason: removed`); never the `replace.delete` of a replace, nor drift deletes (those follow `self_heal`) |
| fighting | `revert` actions of a resource reverted ≥ `max_reverts` times within `window` (counted from `runs.summary`): something else writes it; status suggests `ignore_changes` ([09 § Escape hatch](09-drift.md#escape-hatch)) |

The status lists every held action with its reason; the stack is
`OutOfSync` while any exist.

### Gate

- `gate` (and `floor.gate`) is a CEL expression, evaluated by the same
  evaluator as `cel` values and policies (handoff decision), on:
  `plan` (`actions`: `{id, kind, address, type, reason, drift, envelope,
  certain, paths}`, `summary`, `exports`, `unknowns`), `stack`,
  `revision`, `trigger` (the folded trigger), `holds`.
- `true` → the **whole plan** is stored and waits for approval; nothing
  is applied in this iteration. `false` → R6.
- An evaluation error is `true` (fail closed), with the error in the
  status.
- `sync = "manual"` ≡ gate `true` for any non-empty plan.

### Approvals

Stored plans live in the new `plans` table ([§ State additions](#state-additions)).

```
bdz approve <plan-hash> [-s stack] [--comment text]
bdz reject  <plan-hash> [-s stack] [--comment text]
```

1. `bdz approve` (phase `approve`, [§ Isolation and credentials](#isolation-and-credentials))
   reads the `plans` row: refused unless `status = awaiting_approval` and
   `expires_at` is in the future (`superseded`, `stale`, `expired`,
   `applied`, `rejected` → exit 4 with the reason). It writes `approved`,
   the approver's principal and comment with CAS, then enqueues
   `{kind: approved, plan_hash}`.
2. The worker applies **that artifact** with
   [08 § Apply](08-plan.md#apply) in full (steps 1–8: `plan_hash` checked
   as `--expect-hash`, row, observation and secret checks), minus the
   holds recomputed from the policy at apply time.
3. Stale (step 4 abort, exit 4 semantics) → plan `stale`, and the same
   iteration plans afresh (which may be gated again). A plan applied
   becomes `applied` with its `run_id`; "already applied" (08 step 2)
   refuses a second application.
4. A newer plan for the stack (new revision, new trigger) marks every
   `awaiting_approval` plan of the stack `superseded` when it is stored
   or applied. Approving a superseded plan is refused.

Open question ◆1: a gate on individual actions (apply the ungated part
now, hold the rest for approval) — rejected for M6 because the approved
remainder would be planned against rows the first part changed (stale by
construction).

## Yield and continuation

Short-lived runtimes (Lambda: 15 min) cannot hold an iteration whose
plan contains long operations. The executor gets a **deadline**
(invocation budget minus margin, default 60 s):

- Past `deadline`, no new backend call starts; in-flight calls complete to
  `Done` or `Pending` (journal `pending` with `lro_token`,
  [03 § journal](03-state.md#journal--authoritative-append-mostly)).
- When every runnable action is waiting on a `Pending` whose
  `retry_after` exceeds the remaining budget, the executor yields early
  (no point polling inside a paid invocation).
- Yield: the run moves to `yielded` with `continuation: {plan_hash,
  resume_after, holds}`; the lease is released; the scheduler sends
  `{kind: resume, run_id}` at `resume_after` (min `retry_after` of the
  pending entries).
- **Continuation** (R7), in a new invocation: a new run
  (`kind: reconcile`, `continues: <run_id>`) takes the lease (new fence),
  R3 recover closes the predecessor's `pending` entries by polling
  (`update_journal(…, writer_run)`, [04 § Operations](04-state-store.md#operations)),
  then applies the same plan's remaining actions:
  - actions with a `done` journal entry in the chain are skipped;
  - the row check (08 step 4) exempts rows whose last writer is a run of
    the chain (their new `content_version` is expected), and checks all
    others as usual;
  - "already applied" (08 step 2) does not count runs of the chain that
    ended `yielded` or `interrupted`;
  - the observation check (08 step 5) runs again for the remaining
    actions.
- An approved plan stays approved across any number of continuations; a
  continuation never re-plans.
- The same continuation applies after a crash (K6–K8): an `interrupted`
  run with a `plan_hash` is continued exactly like a `yielded` one.

## Fan-out between stacks

### Outbox

At the end of every apply run that changed rows — reconciler or CLI
(`bdz apply`) — the engine writes, **before** marking the run finished,
one outbox record per affected consumer stack, found through `readers`
([03 § readers](03-state.md#readers--cache), [16 § Readers](16-remote-values.md#readers)):

```json
{ "outbox_version": 1, "store_id": "…", "kind": "stack_changed",
  "producer": { "stack": "net", "run_id": "01JF…", "plan_hash": "sha256:…" },
  "consumer": "app",
  "targets": [ { "target": "export:vpc_id", "change": "value" },
               { "target": "address:net/subnet:a", "change": "replaced" } ],
  "at": "2026-12-13T10:05:00Z" }
```

- `target` uses `readers` keys. `change`: for `export:` targets `value`
  (the export's value, evaluated from the rows before and after the run,
  differs), `redefined`, `removed`; for `address:` targets `updated`,
  `replaced`, `deleted`, `moved`. **No values and no value hashes** (a
  hash of a sensitive value is a guessing oracle, [15 § Threat model](15-secrets.md#threat-model)).
- An export whose value did not change emits nothing: fan-out follows
  value changes, not applies.
- Plus one `{kind: settled, producer, run_id, revision}` record per run
  end (changes or not), for waiting consumers.
- Records are create-only objects `outbox/<ulid>.json` (S3) / rows
  (SQLite), keyed `(run_id, consumer, kind)` so a rewrite is idempotent.
  The dispatcher (S3 event notification on `outbox/` in AWS) enqueues
  them, then deletes them.
- A run that ends without its outbox (crash K7) is caught by whoever
  closes it — the continuation or recover of the interrupted run — which
  writes `stack_changed` **conservatively**: every consumer reading any
  address or export touching a row with a `done` journal entry of the run,
  `change: updated`.

### Ordering: producer before consumer

A single push often changes a producer (`net`) and its consumer (`app`).
Reconciling `app` first would use `net`'s old values, then reconcile again
when `net`'s `stack_changed` arrives: correct, but wasteful and briefly
inconsistent.

- When admitting a `source` trigger (R1), the worker looks up the stacks
  `app` reads (`readers`, consumer = `app`) that also have this revision
  pending (enrolled, `watch` matched, status `desired_revision` ≠
  `applied_revision`, not suspended or awaiting approval). If any, `app` is
  **parked**: `waiting_on: [{stack: net, revision}]` in its status, messages
  acked.
- `net`'s `settled` record wakes it (the dispatcher enqueues a `manual`
  trigger for every stack parked on `net`).
- Parking is bounded by `wait_timeout` (default `PT30M`, scheduler): past
  it, `app` proceeds with a warning. Cycles in `readers` (each waits on
  the other) are detected at admission and not parked.
- Only `readers` is used: a consumer that never applied has no entries,
  so it is not ordered (it reads live values at its synth anyway).

## Status and health

`reconcile/<stack>/status` (cache: rebuildable from `runs`, `plans` and
observations; written at R1, R5 and R8):

```json
{ "status_version": 1, "stack": "app",
  "sync": "OutOfSync", "health": "Progressing",
  "desired_revision": "4f1c…", "applied_revision": "9a0b…",
  "lock_hash": "sha256:…",
  "last_iteration": { "run_id": "01JF…", "trigger": "source", "outcome": "awaiting_approval",
                      "started_at": "…", "finished_at": "…" },
  "awaiting": [ { "plan_hash": "sha256:…", "gate": "replace of app/db", "expires_at": "…" } ],
  "held": [ { "action": "app/queue#delete", "reason": "prune=false" } ],
  "fighting": [], "waiting_on": [],
  "failures": { "count": 0, "since": null, "next_attempt": null },
  "next_resync": "…" }
```

| `sync` | Meaning |
|---|---|
| `Synced` | last plan at `desired_revision` was empty, or fully applied with no holds |
| `OutOfSync` | held actions, a plan awaiting approval, or drift reported with `self_heal = false` |
| `Progressing` | a run is `running` or `yielded` |
| `Error` | synth, lock or plan failed; the message and origin are in `last_iteration` |
| `Suspended` | failure budget exhausted, or `bdz reconcile suspend` |

**◆ Proposal (M6.1)** — the record exists once a stack has iterated
(`bdz reconcile status` shows an enrolled stack without one as "no
iteration yet"); `health` is `Unknown` until M6.5; `last_iteration.outcome`
is `running` (written at R5 when the plan has actions), `finished`,
`failed` or `error`, with `message` and `origin` when there is one, and
`not_acted` (above); `last_full_refresh` (time of the last iteration that
refreshed `full`) is added.

**Health** is computed from observations, per resource, through new
registry metadata ([02 § Type entry](02-registry.md#type-entry), added to
`registry-entry.schema.json` in M6):

```yaml
health:
  progressing: "o.DBInstanceStatus in ['creating', 'modifying', 'backing-up', 'upgrading']"
  degraded:    "o.DBInstanceStatus in ['failed', 'storage-full', 'incompatible-parameters']"
  message:     "o.DBInstanceStatus"
```

- `o` is the resource's observed properties (raw, not normalized), CEL.
- Resource health: `Missing` (owned row, object absent), `Degraded`,
  `Progressing`, else `Healthy`; a type without `health` is `Healthy` when
  present. `Unknown` when the observation is older than `max_age` and no
  read was possible (incomplete observation, 05 `Partial`).
- Stack health = the worst resource health (`Missing` > `Degraded` >
  `Progressing` > `Unknown` > `Healthy`). Health never triggers
  applies; it is reported.

### Failure budget

- A failed iteration (`Error`, run `failed`, or exit-6 outcomes with
  `failed`/`exceeded` actions) increments `failures.count`; a successful
  one resets it.
- Retries back off: `backoff × 2^(count−1)`, capped at `resync`, via the
  scheduler (`next_attempt`).
- At `max_failures` within `window` → `Suspended`: triggers are recorded
  in the status but not acted on, until `bdz reconcile resume -s app`.
  `approved` triggers are still refused while suspended (exit 1, reason).

## Runtime

- **Lambda (default).** One container image per engine version: engine,
  Python, the synth runtime. Provider binaries are installed at first use
  into `/tmp` with the existing installer (hash pinned by the lock file,
  [13 § Providers](13-cli-config.md#providers)) and reused by warm
  invocations; source archives are cached by revision. The deadline comes
  from the invocation's remaining time. Reserved concurrency caps the
  number of stacks reconciled at once; the FIFO group keeps one per stack.
- **Fargate / CodeBuild.** Same image, entrypoint
  `bdz reconcile --once --trigger-from-queue`; chosen per stack
  (`runner`) for stacks whose iterations are routinely long or need more
  than Lambda's memory/disk. Yield still applies (CodeBuild's limit is
  hours, not unbounded).
- **Dispatcher.** A small function: webhook endpoint (verifies the
  signature, maps repo/ref/paths to enrolled stacks via `watch`),
  EventBridge targets (config and CloudTrail events → watch index), outbox
  drain, scheduler targets. It never touches the cloud resources of a
  stack.
- **Dogfooding.** The reconciler's own infrastructure (queue, functions,
  rules, roles) is a Buldoz stack applied with the CLI; it is not
  reconciled by itself.

## Isolation and credentials

The reconciler runs the stack's program (synth) with credentials able to
change that stack. The sandbox is a determinism guard, not a security
boundary ([06 § Sandbox](06-synth-rpc.md#sandbox)): a program can read
anything its process can.

- **Per-stack phase roles** come from the stack's own `[credentials]`
  ([10 § Configuration](10-credentials.md#configuration)); the runtime's
  execution role holds no cloud permission of its own beyond the queue,
  the store and `sts:AssumeRole` on the roles of its trust domain.
- **One execution role per trust domain** (stacks whose committers are
  the same people): a program from one domain can never obtain another
  domain's roles, because the process running it never had them. M6 ships
  one function per trust domain (same image).
- Synth runs before any `apply`/`secrets` credentials of the iteration are
  obtained, with the environment scrubbed (06); only `resolve` and
  `state_read` are live during synth.
- New phases in 10's table: `approve` (write approvals to `plans`; held by
  approvers, not by the runtime) and `reconcile_admin` (enroll, unenroll,
  floor, suspend/resume). The runtime role cannot approve its own plans.
- Source credentials (GitHub App key) and the webhook secret are secret
  refs ([15](15-secrets.md)), resolved in the `secrets` phase of the
  dispatcher, never written to state, logs or messages.

Open question ◆2: whether a stack enrolled for reconciliation should
refuse manual `bdz apply` (break-glass only, with a flag), or allow it
and let the next iteration converge back to the source (M6 default:
allow; the status shows `manual apply at run R` and the outbox still
fires).

## State additions

All other tables of [03 § Tables](03-state.md#tables) are unchanged.

| Where | Change |
|---|---|
| `runs.kind` | + `reconcile` |
| `runs.status` | + `yielded` (between `running` and `finished`; continued by a later run) |
| `runs` new columns | `trigger` (folded trigger: kinds, `revision`, `keys`, `pids`), `source_revision`, `continues` (predecessor `run_id`), `continuation` (`{plan_hash, resume_after, holds}` while `yielded`) |
| `runs.summary` | + per action `held` outcome with reason; `reverts` per address (fighting detection) |
| `plans` (new, authoritative) | key `(stack, plan_hash)`: `artifact` (create-only object `plans/<stack>/<plan_hash>.bdz-plan`, the 08 artifact bytes), `status` (`awaiting_approval` · `approved` · `applied` · `superseded` · `stale` · `expired` · `rejected`), `gate` (expression result and message), `trigger`, `revision`, `created_at`, `expires_at`, `approved_by`, `approved_at`, `comment`, `run_id` |
| `outbox` (new, authoritative until delivered) | records of [§ Outbox](#outbox), keyed `(run_id, consumer, kind)` |
| `reconcile/<stack>/enrollment` (new, authoritative) | [§ Enrollment](#enrollment-and-configuration) |
| `reconcile/<stack>/lock` (new, authoritative for `lock: managed`) | lock document generations |
| `reconcile/<stack>/status`, `reconcile/watch-index` (new, cache) | [§ Status](#status-and-health), [§ Configuration triggers](#configuration-triggers-ssm-appconfig) |
| `runs.ir_hash`, `runs.lock_hash` | ◆ (M6.1) written by apply runs made from a synth (`bdz apply` without a plan file, the reconciler), as [03 § runs](03-state.md#runs--authoritative-audit) always listed them |
| journal | no new `op`; a yield leaves `pending` entries with their `lro_token` |
| leases | unchanged; the reconciler takes whole-stack exclusive leases like `bdz apply` |

**◆ Proposal (M6.1)** — `reconcile/…` records are **store documents**, a
small addition to [04 § Operations](04-state-store.md#operations):
`get_doc`, `put_doc` (compare-and-set like `meta`, unfenced), `delete_doc`,
`list_docs(prefix)`; SQLite table `docs`, S3 chains `docs/<key>/<gen>.json`
(a deletion is a `null` generation). Documents are not sealed in `full`
mode (the enrollment holds a URL and secret refs, the status revisions and
messages). `runs.trigger` is `{kinds, revision, keys, pids, refresh,
messages, not_acted?}`: the folded trigger, `refresh` being the one used.
`plans` and `outbox` (M6.2, M6.4) are not built yet; `plans/<stack>/…` would
collide with the S3 plan-hash index `plans/<plan_hash>/<run_id>`
([04 § S3 layout](04-state-store.md#s3-layout)): to settle in M6.2.

Stored plans hold no secrets beyond what a plan file already holds
(HMACs, `enc` fields under the plan nonce, [08 § Artifact](08-plan.md#artifact),
[15 § Everything else that persists](15-secrets.md#everything-else-that-persists)).

## CLI additions

| Command | Does |
|---|---|
| `bdz reconcile [-s stack] [--once] [--trigger json] [--deadline d] [--dry-run]` | Run one iteration locally (`--dry-run`: up to R5, prints holds and gate, writes nothing). |
| `bdz reconcile status [-s stack] [--json]` | Status records. |
| `bdz reconcile history [-s stack]` | Iterations: trigger, revision, `lock_hash` diff, outcome, holds. |
| `bdz reconcile enroll -s stack --source … [--lock repo\|managed] [--watch g…] [--floor-gate cel] [--trust-domain d]` / `unenroll` | Enrollment record (`reconcile_admin`). |
| `bdz reconcile suspend\|resume -s stack` | Manual suspension; `resume` also clears the failure budget. |
| `bdz reconcile gc` | Remove unreferenced plan artifacts and delivered outbox records. |
| `bdz approve <plan-hash>` / `bdz reject <plan-hash>` | [§ Approvals](#approvals). |
| `bdz apply` | unchanged; additionally writes outbox records (any stack with readers). |

**◆ Proposal (M6.1)** — what exists after M6.1: `bdz reconcile -s stack
--once [--trigger json] [--dry-run] [--queue sqlite:path]` (the queue's
scheduler re-arms `resync`), `bdz reconcile --once --trigger-from-queue
--queue sqlite:path` (fires what the scheduler has due, takes one group
batch: the Fargate/CodeBuild entrypoint's shape), `--lock-timeout` (default
`PT30S`), `--cache-dir`, `bdz reconcile status|enroll|unenroll`. `--once`
is required (a long-running reconciler is the managed runtime, M6.6);
`--deadline` comes with yield (M6.3), `history` with a runs listing in the
store, the rest with their milestone. Exit codes: `0` finished (or dry
run, or an empty queue), `1` `Error` or not enrolled, `4` stale, `5` busy,
`6` some actions failed.

New exit code (added to [13 § Exit codes](13-cli-config.md#exit-codes-all-commands)):
`7` = the iteration ended with a plan **awaiting approval** or with
**held** actions (policy). A suspended stack is exit `1` with the reason;
a stale approval is exit `4`; a busy lease is exit `5`.

## What this does not do

- No new diff, drift or apply semantics: `self_heal` and `prune` only
  hold actions the planner already computed.
- No polling of git: webhooks plus `resync` (which also covers missed
  webhooks).
- No multi-store fan-out: `stack_changed` follows `readers`, which only
  exist within a store (16). Across stores, the producer publishes in the
  cloud (16 § C) and the consumer's lookup is a `config` trigger.
- No UI in M6: status and history are CLI/JSON; a UI reads the same
  records.
