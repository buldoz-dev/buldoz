# Fix: engine follow-ups (export-only changes, `state copy`, delete timeouts)

Three gaps found while bootstrapping a stack (buldoz-aws) and while fixing
lifecycle-only changes ([fix-lifecycle-only](fix-lifecycle-only.md)).
Every new choice is a **(proposal)** in the specs.

## 1. Export-only changes were invisible

### Bug

After `bdz state rebuild` into a new store (rebuild writes no exports),
`bdz plan` printed `export state_bucket: added` then **"No changes."**, exited
0 under `--detailed-exitcode`, and `bdz apply --yes` printed "No changes.
Nothing to apply." while it did write the export (the executor ran for the
bookkeeping, `remote.needs_bookkeeping`). The summary line and the exit code
only looked at `summary.counts` / `actions`; the apply report only at the
action outcomes. (The plan renderer also joined the readers of an export as
strings, though they are `{stack, run}` objects: an export change read by
another stack crashed `bdz plan`'s text output: fixed too.)

### Fix

- `render.export_changes(plan)`: the export changes an apply of the plan
  writes — all of `plan.exports` for a whole-stack plan, none under
  `--target` (exports need the whole-stack lease; the plan already warns).
- Summary line: `Plan: 1 create, 1 export change.`, or `Plan: 0 resource
  changes, 1 export change.`; "No changes." only when both are empty. Under
  `--target` the export lines say `(not written: --target)`.
- `plan --detailed-exitcode` → 2 when resources **or** exports change; the
  `plan` JSON event carries `changes: {resources, exports}` (next to
  `exports`), also for `bdz show <plan>`.
- `ExecutionResult.exports` (`[{name, change}]`, filled by `remote.publish`
  once the set is written; also in the run's `summary.exports`). `bdz apply`
  prints `Exports written: label (added).` before `Apply finished.`; the
  `apply` event carries `exports`. Same from a plan file.
- `summary.counts` stays per action kind (plan schema unchanged).

### `state rebuild` and exports — decision: not restored

Rebuild has the program (natural keys), so restoring exports would be cheap.
It doesn't, by design (16, 03): rebuild records what the **cloud** shows and
writes no desired value (rows are `applied_unknown`); the export set is the
stack's public interface, written by an apply from a plan that showed it
(and reader warnings), its version pinned by consumers. The program at hand
may differ from the last applied one, and restoring from it would publish
definitions no plan showed. Instead `RebuildReport.exports` lists the
program's export changes against the stored set (`bdz state rebuild`
prints "Exports not restored by rebuild: …"), and the fixed plan/apply above
make the follow-up apply obvious.

### Tests

CL-07 (`conformance/cli/test_cli.py`): export added/changed/removed alone,
in-process and from a plan file, text and `--json`; `--target`; rebuild into
a new store then plan (exit 2) and apply.

## 2. `bdz state copy --to <url> [--all]`

Moving a stack's state between stores took `state init --store-id <same>`,
`state rebuild` (lossy: `applied_unknown`, no private blobs, no write-only
HMACs, no tombstones) and an apply for the exports. `state migrate` only
upgrades row schemas in place.

### What travels

`buldoz_engine.state_copy.copy_state(source, to, stacks=None)`: for each
copied stack, every row (tombstones included) **with its `row_version` and
`content_version`**, the export set **with its version**, the `readers`
entries where the stack is the producer; and `meta` — store id, HMAC keys,
wrapped data keys, settings (except the target's own layout:
`shards`, `history_generations`, ◆ `snapshot_every`, `snapshot_bytes`, and
`meta.layout_version`), event cursors. Encrypted fields travel as
they are: their associated data (store id, stack, address, path) is
unchanged, and so are the keys. Not copied: runs and journal (history;
open entries are refused anyway), leases (per store).

Versions are kept so a plan file made against the source is judged by the
copy exactly as by the source (08 § Preconditions): restarting every row at
version 1 could let a stale plan's pinned `content_version` match by
accident. That needs a store contract addition **(proposal, 04)**:
`put_resource(…, versions=[rv, cv])` and `put_exports(…, version=n)`,
**creates only** (`expected_version` null; else `BadRequest` / ValueError);
store-rpc passes them through (PROTOCOL.md). On S3 the export set's
generation `n` is created directly.

### Rules (proposal, 13)

- Target: **empty** — not initialised (the copy initialises it with the
  source's store id), or initialised with the same store id
  (`state init --store-id`) and holding no stack. Another store id, or any
  data, is refused before anything is written.
- Source: under an **exclusive lease on each copied stack** (sorted
  acquisition, renewed every TTL/3, released at the end): a live lease →
  `Locked` (exit 5). Open journal entries or transitional rows (`creating`,
  `deleting`, `moving`, `replacing`, a `deleting` deposed object) → refused,
  "run `bdz recover -s <stack>` first". The source is otherwise never written,
  never deleted.
- Verification: every copied stack read back from the target; counts (rows,
  tombstones, exports, readers) and the `digest` of the full content
  (rows with versions, export set and version, readers) must equal the
  source's snapshot.
- Crash safety — the simplest safe rule: the target's meta carries
  `copy: {status: in_progress, run_id, stacks, started_at}` from the copy's
  first write until verification passes, then `copied: {run_id, stacks,
  at}`. Every command refuses a flagged store (`cli.open_store`, `run`,
  `apply_plan`, `rebuild`: a partial store would plan creates for what is
  missing), and a new copy refuses it (it holds rows). Recovery: delete the
  target (SQLite file, S3 prefix) and copy again — the source is intact. No
  `--force-partial`/resume: resuming would need deletes in the target and
  re-checks of a source that may have moved on, for little gain.
- `--to` relative SQLite paths are relative to the project root (like
  `--store`); `--to` equal to the source is refused.

Crash point `Y1` (07 § Fault hooks): after each row written to the target.

### Tests

- ST-18 (`conformance/store/test_store.py`, store-rpc, SQLite + S3):
  `versions` / `version` on creates, refused on updates.
- ST-19, ST-20 (`conformance/cli/test_state_copy.py`): SQLite → SQLite,
  SQLite → S3 (pre-initialised target, same id), S3 → SQLite, `--all` and one
  stack, with a tombstone, an encrypted generated secret (passphrase KEK),
  an HMAC, exports and a readers entry; the copy plans no change, reveals the
  same secret, applies a plan file made on the source. Refusals.
- ST-21 (`conformance/crash/test_state_copy_crash.py`): SIGKILL at `Y1@2`.

## 3. `lifecycle.timeouts.delete` ignored on delete

### Bug

`Executor._deadline` read `lifecycle.timeouts[op]` from the plan's `nodes`
only. A resource removed from the program has no node, so its delete (and
the polling of a long-running delete) used the 30-minute default whatever
its `timeouts.delete` said. A delete of a node still in the IR (a
`replace.delete`, a deposed object) already used the node's.

### Fix

- `_deadline`: the node's lifecycle when the plan has the node, else the
  state row's `lifecycle` (written at every apply of the row, 03).
- `timeouts.delete` joins the lifecycle-only fields of
  [fix-lifecycle-only](fix-lifecycle-only.md): changing it alone plans a
  `record` (diff path `["lifecycle", "timeouts", "delete"]`), so the row's
  copy follows the program before the resource is removed. The other
  timeouts stay node-only (used while the node is in the IR).
- Not changed: registry `timeouts` defaults are still not consulted by the
  executor (only the node's / row's lifecycle, else 30 minutes).

### Tests

EN-39 (`conformance/engine/test_lifecycle_only.py`, fixture
`fixtures/engine/delete_timeout.py`): timeout set alone → `record`; the
`fake:Slow` then removed with an LRO that never ends → the delete fails at
the 2 s deadline (checked to hang to the 90 s guard without the fix).

## 4. Intermittent test failures (observed 2026-12-23, open)

Seen while testing buldoz#56 (S3 delta generations), which touches neither;
recorded, not retried away:

- **CL-11 `[SIGHUP]`**
  (`conformance/cli/test_status_line.py::test_cl11_a_signal_erases_the_line_and_shows_the_cursor[SIGHUP]`).
  Failed in all four local full runs (`-n 8`, twice with the extension on,
  twice off, laptop load 2–8): `assert code == -signum` got `(0, …)`. The signal was sent
  after the status line was drawn (`sent` is true), yet `bdz apply` went on
  and ended with "Apply finished." and status 0, the create's 3 s latency
  notwithstanding: SIGHUP was lost or ignored, not late. Passed 4 times in 4
  alone. To find: where the apply ignores or swallows SIGHUP under load
  (handler not yet installed or replaced, signal delivered to another
  process of the group).
- **Perf guard, destroy scaling**
  (`conformance/perf/test_perf_guard.py::test_engine_phases_scale_linearly[destroy-apply]`,
  SQLite store). Failed once in CI (`perf` job, `ubuntu-latest`, run
  51266350509): `destroy/apply: 0.115 s -> 2.297 s (x19.9)`, limit 18; the
  rerun passed. The ratio rests on a 0.115 s phase at N=100, where runner
  jitter weighs most: compare totals over repeats, or raise the floor
  under `small` (now 0.005 s), rather than the limit.

## Spec changes

03 (`lifecycle` column, `meta.copy`, rebuild and exports), 04
(`versions`/`version` on creates), 07 (CL-07, EN-39, ST-18…21, `Y1`), 08
(lifecycle-only fields, summary line, run summary `exports`), 13 (`state
copy`, exit code 2, export counts in output and events, rebuild), 16
(export changes are changes; rebuild does not restore exports). Plan docs:
step13-rebuild, step14b-remote, step18-cli, fix-lifecycle-only.
