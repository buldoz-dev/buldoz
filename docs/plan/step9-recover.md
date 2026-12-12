# Step 9 — crash injection and recover (plan)

Build-order step 9 ([build-order.md](build-order.md)): prove the write
protocol's crash safety with **real** process deaths. Specs:
[03 § Write protocol / Replace / Recover](../specs/m0/03-state.md),
[04 § Leases and fencing](../specs/m0/04-state-store.md),
[07 § Fault hooks](../specs/m0/07-conformance.md) and EN-20…29, EN-35, PL-11,
[14 § Recover](../specs/m0/14-stack-moves.md) (move entries, same stack),
[15 § Sinks](../specs/m0/15-secrets.md).

## Engine as a killable process

Crash tests must `SIGKILL` the engine (no `finally`, no flush), so the
engine runs as its own process: `python -m buldoz_engine run --job
<job.json>` (and `recover`), the job file carrying what `run()` takes today
(program, stack, store URL, providers, registries, config, answers). It is a
test-and-internal entry point; the user-facing `bdz` CLI is step 18 and will
call the same functions.

## Crash points

- **Engine-side** (`BULDOZ_FAULT`, honoured only with
  `BULDOZ_TEST_FAULTS=1`): `C1`, `C4`, `C5`, `R1…R7`, `D1…D4`, `X1…X6`,
  `step:<name>`, each optionally `@n`; the engine `os.kill(os.getpid(),
  SIGKILL)` when it reaches the point. `store:renew_fail`, `store:pause=<s>`,
  `store:412@n` for lease and store faults.
- **Backend-side** (`C2`, `C3`): the fake daemon's `crash_at` hold; the
  harness `SIGKILL`s the engine on the event, then `abandon`s the held call.

## Recover

`buldoz_engine.recover.recover(stack, store, backends, …)`: for every open
journal entry under the leased subtrees (and every `moving` row), the 03 §
Recover table — `intent` create (find by `pid_expected`, journaled
`identifier`, owner markers, `client_token`, natural key; generated secret
without sink → `tainted`), update/step, delete, `pending` (poll the LRO
token, fall back to identify), replace entries (exclude the old pid,
`Ambiguous` → stop), sink entries (pid + generation tags), move entries
(markers decide roll back / forward). Recover **never calls apply**; it
marks the interrupted run `interrupted`; orphan suspects come from the
`unowned_since` selector and are reported, never deleted. `run()` recovers
the subtrees it leased before planning; `plan` lists blocked resources
instead (EN-35, already in 7c).

## Tests (conformance/crash)

EN-20 (C1–C5 × create/update/delete × identity kinds: tag-on-create
`fake:Tagged`, natural key `fake:Named`, client token `fake:Opaque`, none
`fake:TaggedLate`) → after recover + one apply: no duplicate, no lost
object, next plan empty; EN-21 (orphan suspect, never deleted); EN-22/23
(composite crash between steps / failed step); EN-24/25 (LRO crash at C3,
resume from journaled token); EN-26 (renew failure → no cloud call after the
deadline); EN-27 (recover never applies: call log); EN-28 (replace R1–R7 ×
D1–D4); EN-29 (generated secret / sink generations); PL-11 (CBD crash after
replace.create → next plan deletes the deposed object only).

## Status (2026-12-12): done

Code: `buldoz_engine/faults.py` (crash points, store faults),
`recover.py`, `__main__.py` (`run|recover --job`), the executor's write
order and lease stop rule (`execute.py`), `run()` recovering before planning
(`recover_only` = `bdz recover`). Tests: `conformance/crash/` (EN-20 matrix,
EN-21…29, PL-11, X1–X6, store faults); ST-06 gained the `writer_run` case.
EN-35 (plan lists blocked resources) was already covered in 7c.

### Protocol bugs the crash tests found (all fixed)

1. **Row before intent.** `create` wrote the `creating` row before the
   journal intent (CBD: `replacing` before the intent). 03 says intent
   first; now it is.
2. **Entry closed before the row.** `create` closed its entry (`done`)
   before the caller wrote the row: a crash in between left a `creating` row
   and no open entry — an orphan nobody would look for. The row is now
   written first, then the entry closed (C4/C5 in that order).
3. **Composite steps not recorded one by one.** All steps ran, then one row
   write: a crash between steps redid everything, and a failed step deleted
   the row of an object that exists. Each step now writes `substeps` and the
   row stays `partial` until the last (EN-22/23).
4. **Create-then-tag failure leaked the object.** A create-then-tag type
   whose tag call fails inside `create` (05 § apply) made the engine undo
   the `creating` row although the object existed. The engine now looks the
   object up and keeps it (EN-23 second case).
5. **Recover could not close an interrupted run's entries.** The store
   fences `update_journal` through the entry's run, which a takeover marks
   `interrupted`. `update_journal` now takes `writer_run` (04).
6. **No way to read a sink's generation.** 03 § Recover reads the sink's
   tags; the extension had only `PutSecret`. Added `SecretMeta` (tags,
   never the value) to `extension.proto`, the fake and the client.
7. **Store conflicts closed entries as failed.** A conditional write failing
   despite the lease is a consistency error: the run now aborts and leaves
   its entries open for recover (closing them `failed` could orphan an
   object). Same for an expired lease.
8. **Renewal failures were ignored.** The renew loop swallowed errors and
   the executor kept calling the cloud. Now the deadline is counted on
   `CLOCK_BOOTTIME` from before the acquire/renew, and every cloud call
   checks it (`LeaseExpired`, EN-26).
9. **Named store-ref backends had to be `aws`.** A sink URI
   `ssm:<backend>@/path` may name any backend whose provider serves the
   scheme (`sink_schemes`), as the fake does (01, validator).

### Decisions taken while building

- **Recover is its own run** (`kind: recover`), takes exclusive leases on
  the subtrees, retrying while a crashed run's lease is still live
  (`lock_timeout`, default 300 s). `run()` recovers the whole stack before
  planning and synthesizes again when recover changed rows (autonames and
  `known` see the recovered state). A simplification: the lease is released
  between recover and the executor's acquire; step 10's plan preconditions
  catch a writer slipping in between.
- **Journal intents carry `inputs`** (applied form, secrets as HMAC):
  recover writes the row of a found object from them and decides an
  update/step by comparing them with the observation (`_matches`: tag lists
  as sets; secrets and write-only skipped; a mismatch only means "redo").
- **Lease margin** is `min(lease_margin (10 s), TTL / 4)` so short test TTLs
  work; crash tests use TTL 0.6 s.
- **The fake finds client-token objects by token** (`find_by_token`, like
  EC2's `client-token` filter): that is what makes `fake:Opaque` (state-only,
  no markers) recoverable after C2/C4.
- **Fake fail rules can target a composite step** (`step`).
- **A transitional row without an open entry** (DBR after D3/D4, or a
  `replacing` / `deleting` leftover) is fixed by recover from the cloud: a
  `creating` row is removed (no object exists), the rest observed.
- **Move consistency window** (14 § Recover: repeat the read until two reads
  agree) is not implemented: the fake has no read lag by default; noted for
  M2 with real eventual consistency.
- **Generated secrets without a sink** are still stored as HMAC (`enc`
  encryption is step 14); recover marks such rows `tainted` as specified.

### Not covered

- Cross-stack moves (step 15) — recover abandons such entries for now.
- The orphan-suspect window uses the entry's `started_at` (1 s resolution)
  minus `orphan_window_slack` (5 s).
- A create whose every attempt failed with a retryable error (8b) still
  undoes its `creating` row and closes the entry `failed`. If one of those
  attempts did create the object and identify cannot find it (no markers,
  no token, no natural key), it is not reported as an orphan suspect. Leaving
  the entry open for recover instead is a candidate for step 10. **Done in step 10** (idempotency `none`:
  the entry stays open; [step10-planfile.md](step10-planfile.md)).
