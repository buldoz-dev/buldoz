# 04 — State store interface

One interface, three implementations: **SQLite** (local, default), **S3 with
conditional writes** (teams), Postgres (optional, later). The engine never
knows which one it talks to. The conformance suite runs every test against
every implementation.

## Guarantees every store MUST give

1. **Per-object linearizable compare-and-set** on everything it stores: a
   write with `expected_version` succeeds iff the stored version equals it;
   a create with `expected_version = absent` succeeds iff the object does not
   exist.
2. **Durability before return**: a write that returned success survives a
   process crash.
3. **Read-your-writes** within one store handle.
4. **Enforced fencing** on every write to a stack's rows: a write carrying a
   fence older than a newer overlapping acquisition fails with `LeaseLost`,
   enforced by the store's own compare-and-set, not by a check the writer
   does first ([§ Leases and fencing](#leases-and-fencing)).
5. **No cross-object transactions** are assumed. The write protocol
   ([03](03-state.md#write-protocol)) is designed so single-object CAS
   suffices.

## Operations

| Operation | Semantics | Errors |
|---|---|---|
| `init(url, options)` | Create `meta` (new `store_id`, keys, settings). Only `bdz state init` calls it. **(proposal)** `options.store_id` reuses an existing id, 26 characters of `a-z2-7` (`bdz state init --store-id`, which refuses any other form): an empty store for `state rebuild` after the old one is lost, since ownership markers carry the id ([03 § Rebuild](03-state.md#rebuild)). | `Conflict` (exists) |
| `open(url)` → handle | Connect to an initialized store. An empty store is an error (except with the option `auto_init`, which creates it; another process creating it at the same time is not an error: the store it made is opened). | `NotFound`, `Unavailable`, `VersionTooNew` |
| `meta()` / `put_meta(meta, expected_version)` | Read / CAS-write `meta` (keys, settings). | `Conflict` |
| `list_stacks()` | Stacks present in the store. | |
| `list_resources(stack, subtree?, include_gone?)` | Consistent snapshot of rows under a prefix (S3: as of the shard versions read). | |
| `get_resource(stack, address)` → row + version | | `NotFound` |
| `put_resource(row, expected_version, fence, versions?)` | CAS write. **(proposal)** `versions = [row_version, content_version]`, creates only: the created row takes them instead of `[1, 1]` (`bdz state copy` keeps the versions plans pin). | `Conflict`, `LeaseLost` |
| `delete_resource(stack, address, expected_version, fence)` | Removes a row (recover's "row back to absent", `state forget`, tombstone purge). | `Conflict`, `LeaseLost` |
| `find_by_pid(pid)` → rows | All rows with that pid, all stacks (several only during a move, or in a corrupt store). | |
| `verify(stack?)` → findings | Full scan: duplicate live pids, rows `moving` without an open move entry, orphan journal entries (open entries of a run that ended `finished`; a `failed` run leaves entries open on purpose for recover — an aborted run, a create whose outcome is unknown, [03](03-state.md#write-protocol); ◆ simulation finding F1, 12-18). The only operation that reports `Corrupt`. | |
| `append_journal(entry, fence)` | Create-only on `(run_id, seq)`. | `Conflict`, `LeaseLost` |
| `get_journal(run_id, seq)` | | `NotFound` |
| `update_journal(run_id, seq, patch, expected_version, fence, writer_run?)` | Status transitions only forward (`intent → pending → done/failed/abandoned`). Fenced through `writer_run` (default: the entry's own run): recover closes the entries of an interrupted run as its own run. | `Conflict`, `IllegalTransition`, `LeaseLost` |
| `open_journal(stack, subtree)` | Entries not in a terminal status, oldest run first. | |
| `acquire(stack, subtree, mode, holder)` → lease | Atomic check-and-insert in the stack's lease record ([§ Leases](#leases-and-fencing)). | `Locked(holder)` |
| `renew(lease)` / `release(lease)` | | `LeaseLost` |
| `begin_run(run)` / `end_run(run_id, status, summary)` / `find_run(plan_hash)` | | |
| `put_exports(stack, exports, fence, version?)` / `get_exports(stack)` | Replace the stack's whole export set (one object, CAS). **(proposal)** `version`, creates only: the created set's version instead of 1 (`bdz state copy`; on S3 the copy creates generation `version` directly). | `Conflict`, `LeaseLost` |
| `put_readers(producer_stack, consumer_stack, entries)` / `list_readers(producer_stack)` | Replace one consumer's entries for one producer (one object per pair; no lease needed: only that consumer writes it). | `Conflict` |
| `get_doc(key)` / `put_doc(key, doc, expected_version)` / `delete_doc(key, expected_version)` / `list_docs(prefix)` | **◆ Proposal (M6.1)** Small JSON documents by key — the reconciler's records ([17 § State additions](17-reconciler.md#state-additions)): keys are `/`-separated segments of `[A-Za-z0-9._:-]` (`reconcile/app/status`), compare-and-set like `meta`, **unfenced** (not stack rows), `list_docs` segment-wise. A deleted document is absent (`NotFound`) and can be created again. Reading documents never writes (RC-21). | `NotFound`, `Conflict` |

Errors are a closed set: `NotFound`, `Conflict`, `LeaseLost`, `Locked`,
`IllegalTransition`, `Unavailable` (retryable), `VersionTooNew`, `Corrupt`,
`Denied` (the credentials in use may not do this, e.g. a write with
`state_read` credentials only, [10](10-credentials.md#phases); **(proposal)**, step 12).

### Store harness

So that the conformance suite can drive any implementation from outside
(the Rust engine's stores included), every engine ships `bdz internal
store-rpc --store <url>`: the operations above as length-prefixed JSON over
stdin/stdout, specified in
[packages/buldoz-store/src/buldoz_store/PROTOCOL.md](../../../packages/buldoz-store/src/buldoz_store/PROTOCOL.md)
(Python: `python -m buldoz_store.rpc` until the CLI exists). The ST-*
tests use only this. Journal appends require the run to exist
(`begin_run` first).

## Leases and fencing

### Lease record

All leases of a stack live in **one lease record** per stack:

```json
{ "stack": "demo", "fence_counter": 41,
  "leases": [ { "subtree": "net", "mode": "exclusive", "fence": 41,
                "holder": { "run_id": "…", "host": "…", "pid": 123 },
                "granted_at": "<store time>", "ttl_s": 60 } ] }
```

- `acquire` reads the record, takes over (drops, and marks their runs
  `interrupted`) the expired leases that overlap its subtree, checks overlap
  (segment-wise prefix, [03](03-state.md#locks--authoritative-while-held-disposable-after-expiry))
  against the live ones, appends the new lease with `fence = ++fence_counter`, and
  writes the record back with compare-and-set. Two concurrent acquisitions
  of overlapping subtrees cannot both succeed: one CAS loses and retries.
  ◆ **(proposal, correctness review 2026-12-18)** Expired leases that do
  not overlap stay in the record (their holder may still renew them) until
  an overlapping acquisition takes them over: dropped without interrupting
  their run, a later acquisition of their subtree would find nothing to take
  over, and the stale run would keep appending to the journal.
- The record is never deleted; `fence_counter` only grows. Fences are
  therefore comparable across all subtrees of a stack.
- `renew` and `release` are CAS updates of the record.

### Fences in the data

- Each S3 row shard carries a **fence floor** per subtree:
  `fence_floor: {"net": 41}`. SQLite keeps the floors in a `fence_floors`
  table, read and written in the same transaction as the rows they guard.
- **Every exclusive acquisition** raises the floor of its subtree to its own
  fence (on S3: in every shard holding rows under it) before the holder
  writes anything; a takeover then runs `recover` on the subtree. Shared
  leases raise no floor: their holders do not write.
- A row write carrying fence `f` for address `a` is rejected (`LeaseLost`)
  if any floor whose subtree covers `a` is greater than `f`. Because the
  floor lives in the same object as the row, the check is part of the same
  conditional PUT: a stale writer either reads the raised floor, or its PUT
  fails on the ETag the taker changed.
- Journal entries are fenced through the run: on takeover, the taker marks
  the previous run `interrupted` (CAS on `runs/<run_id>`); `append_journal`
  and `update_journal` read the run object of the **writer** and fail with
  `LeaseLost` on an `interrupted` run (`update_journal` names the writer's
  run in `writer_run` when it is not the entry's: recover closing the
  entries of the run it interrupted). A stale writer can at most append to a run that recover
  then treats as interrupted.

### Time

- Expiry is judged with **store time**: `granted_at` is the store's
  timestamp of the write (S3 `Last-Modified`, SQLite `now()` in the
  transaction), and a taker compares it with the store time of its own read
  (S3 `Date`). No comparison between two hosts' clocks.
- A holder counts its own deadline conservatively from **before** it sent
  the acquire or renew, with a clock that keeps running during suspend
  (Linux `CLOCK_BOOTTIME`, macOS `mach_continuous_time`), and stops issuing
  cloud calls at `deadline − margin` (default margin 10 s).
- TTL default 60 s, renewed every TTL/3.
- Residual risk, stated plainly: a cloud call already in flight when the
  holder pauses past its deadline can land after a takeover. The store
  writes that follow are rejected (fences in the data), and the taker's
  recover reconciles from the cloud. That is why recover observes rather
  than trusting the journal.

## SQLite layout

- One database file, WAL mode, `synchronous=FULL`, ◆ `secure_delete=ON`
  (review of 12-18: replaced row contents are zeroed, [15](15-secrets.md#everything-else-that-persists)).
- One table per logical table; JSON columns stored as JSON text (JCS);
  `row_version` column; CAS = `UPDATE … WHERE row_version = ?` and checking
  the changed-row count. Fence floors and the lease record are tables
  updated in the same transaction as the writes they guard.
- File path default: `.buldoz/state.db` next to the program; MUST be
  git-ignored by `bdz init`.
- ◆ (M6.1) Documents: table `docs (key, version, data)`, created by the
  first `put_doc`/`delete_doc` (a store made before documents is not
  written by reading them).
- Errors stay in the closed set: a busy timeout, a full disk or an I/O
  error is `Unavailable` (the run aborts, its entries stay open for
  recover), any other SQLite error `Corrupt`.
- ◆ **(proposal, perf)** Group commit: the writes one process makes through
  one store handle (the executor's threads share it) may share a `BEGIN
  IMMEDIATE` transaction, each write in its own savepoint (a failed check
  undoes only that write), committed once. A write call returns only after
  the transaction holding it is committed, so every guarantee above holds
  per call (same checks in the same order, durable on return, crash = the
  write happened or not); a batch costs one fsync instead of one per write.
  Such a handle is safe to share between threads; a store that is not says
  so and the engine serializes its calls.
- **◆ Proposal** (security review, 2026-12-17): the database file is
  created owner-only (`0600`) whatever the umask, and `.buldoz/` `0700`;
  SQLite gives the `-wal` and `-shm` files the database file's mode. An
  existing file keeps its mode. Plan files (`.buldoz/plans/`) are written
  the same way ([08](08-plan.md#artifact)).

## S3 layout

**Decided (2026-12-04): create-only generations.** The store relies on one
S3 primitive only, `PUT` with `If-None-Match: *` (create if absent), never on
`If-Match` overwrites. Measured on moto, RustFS and VersityGW 1.11: all three
make `If-None-Match` atomic under contention, none makes `If-Match` atomic
(two winners in 30–60 % of races with 60–100 concurrent writers). Real AWS S3
documents both as atomic, but only the create-only design can be verified
locally and in CI, and it works on every S3-compatible store that supports
`If-None-Match`. Requires: default encryption
([15](15-secrets.md#whole-state-encryption-mode-full)); bucket versioning
not needed. No DynamoDB.

```
s3://<bucket>/<prefix>/
  meta/<gen>.json                          store meta
  runs/<run_id>/<ver>.json                 runs (get_run takes no stack)
  journal/<run_id>/<seq>/<ver>.json        one entry, one object per version
  plans/<plan_hash>/<run_id>               plan_hash → run index (empty, create-only)
  stacks/<stack>/                          (a stack is a single name, never contains "/")
    leases/<gen>.json                      the lease record
    shards/<shard>/<gen>.json              resource rows + fence floors: a snapshot or a delta
    run-index/<run_id>                     runs with entries in this stack (empty, create-only)
    exports/<gen>.json                     export definitions (16)
    readers/<consumer>/<ver>.json          what that consumer read here (16)
  docs/<key>/<gen>.json                    ◆ (M6.1) documents: a chain per key, a deletion is a `null` generation
```

`<gen>`, `<seq>` and `<ver>` are zero-padded to 12 digits, so key order is
numeric order.

- **Compare-and-set.** An object is a chain of immutable generations. To
  write, read the latest generation `n`, check the logical preconditions
  (row versions, fences) on its content, and create `n + 1` with
  `If-None-Match: *`. A `412` means another writer created `n + 1` first:
  re-read and retry (the logical checks then decide between retrying and
  `Conflict`/`LeaseLost`). Exactly one writer wins each generation.
- **Reading** the latest generation is a `LIST` of the object's prefix
  (strongly consistent on S3) followed by a `GET` of the highest key (a
  shard: and of what it folds onto, [below](#delta-generations)). Old
  generations are deleted best effort, keeping the last
  `settings.history_generations` (default 16); a reader whose `GET` races
  that deletion re-lists. The retained generations are the history
  (`bdz state history <address>`).
- ◆ **(proposal, correctness review 2026-12-18) Writes that land behind,
  and retried PUTs.** Deleting generation `n + 1` frees its key: a writer
  that listed `n`, then stalled while others created `n + 1 … n + 17` and
  GC deleted `n + 1`, would see its `PUT n + 1` succeed behind the newest
  generation, its write lost though reported done. And a PUT whose first
  attempt committed but whose response was lost gets, on the SDK's retry,
  the `412` of its own write. Within the create-only layout:
  - Each generation carries user metadata `bdz-w` (a random token of the
    create that wrote it) and `bdz-p` (the token of the generation it was
    written on). A `412` whose key holds our `bdz-w` is our own write.
  - GC deletes a generation only once it is `history_generations` behind
    **and** the next generation is at least 10 s old (`Last-Modified`
    against the store time of the GC's last response), oldest first,
    stopping at the first one kept or not deleted.
  - A writer measures, on a clock that keeps running during suspend, from
    before its LIST to the end of its PUT. Below 10 s − 3 s (whole-second
    store times, skew between front ends) its slot cannot have been taken
    and collected meanwhile: no check, no extra request. Slower, it LISTs
    its generation and the next: none (newest, done); `n + 2` whose
    `bdz-p` is its token (built on it, done) or not (behind); `n + 2`
    gone, which had it been built on ours needs 10 s after ours was
    written (its `Last-Modified`, against the LIST's `Date`): behind if
    less, else `Unavailable` (outcome unknown). A write that landed
    behind is never the newest (GC never deletes the newest, so nobody
    reads it); the writer deletes it and treats it as a lost race (`412`):
    retry, or `Conflict` for the single-attempt writes (`put_meta`,
    `update_journal`, `put_exports`). `init` (meta generation 1, which a
    concurrent `init` also creates) is always checked.
  - Cost: GC keeps the generations of the last 10 s on top of the last
    16. Rejected: re-listing after every write (one more request each);
    overwriting old generations with tombstones (keys never freed, but
    the LIST of a chain grows without bound).
- **Sharding.** `shard = sha256(address)[0] mod S`, `S` fixed at stack
  creation (`meta.settings.shards`, default 16). One object per row would
  make `list_resources` cost one GET per resource (the Terraform slowness we
  avoid); one object per stack would make every concurrent write contend.
- **Fence floors** live in every shard generation (`floors: {subtree: fence}`),
  so a row write checks them in the same generation it creates. An
  exclusive `acquire` writes the lease record, then raises its subtree's
  floor in **all** `S` shards (a stale writer could otherwise create a new
  row under the subtree in a shard with no floor) before returning.
- **Store time** is the `Date` header of the store's own responses (second
  resolution), never the caller's clock.
- **Journal**: `append_journal` creates the run's `run-index/` marker in
  the entry's stack (if this process has not yet), then `<seq>/000000000001.json`;
  `update_journal` creates the next version. Journal writes are fenced
  through the run (an `interrupted` run refuses appends, 04 § Fences in the
  data). `open_journal` lists the stack's `run-index/` and only reads the
  journals of runs that are not `finished` (a `failed` run's are read: an
  apply that aborts leaves its entries open for recover).
- **Group commit** (batching several row writes to one shard into one
  generation) is an optimisation for later; M0 retries each write
  independently, with jittered backoff.
- Exports are fenced by reading every shard's highest floor before creating
  the next export generation; unlike row writes this check is not in the
  same object, which is acceptable because only a whole-stack lease holder
  writes exports.

#### Delta generations

◆ **Decided (2026-12-22; S3 `layout_version` 2, 12-23)**, option 1 of the
[perf plan](../../plan/perf.md#s3-store-the-quadratic-shard-rewrite-delta-generations-implemented):
a row write no longer rewrites its whole shard (N/S rows, so a first apply
cost O(N²/S) bytes). Still within create-only generations:

- **Two kinds of shard generation.** A **snapshot** is the whole document,
  `{"floors": {subtree: fence}, "rows": {address: row}}` (exactly the layout
  1 document). A **delta** is
  `{"delta": {"base": b, "floors": {…}, "rows": {address: row | null}}}`:
  the rows this write changes (`null`: deleted), the whole floor map in
  force after it (the floors it checked, plus a raise), and `b`, the
  generation of the latest snapshot, which every delta after that snapshot
  names. A row is `{"data", "row_version", "content_version"}` in both. A
  delta has neither `rows` nor `floors` at the top, so code that predates
  deltas fails on one instead of taking it for the whole shard.
- **Writing** `n + 1` is unchanged (read `n`, check, create `n + 1` with
  `If-None-Match: *`), and so is fencing: the delta is created only after
  the writer folded `n`, and carries the floors it checked, so the fence
  check stays atomic with the row write. The first generation of a shard is
  a snapshot; a writer writes a snapshot instead of a delta (its own change
  included: compaction is the write itself, one PUT) once the deltas after
  the latest snapshot number `settings.snapshot_every` (K, default 8) or
  their bodies plus its own would pass `settings.snapshot_bytes` (B,
  default 256 KiB). `snapshot_every: 0` writes snapshots only. Nothing
  sits between a delta and a compaction for a crash to split: a writer that
  dies leaves at most K deltas, and the next writer compacts.
- **Compaction at `release`** (◆ decided 12-23): a writer that releases its lease also
  creates, on each shard of that stack it left deltas in, a snapshot of the
  newest state with no row change (skipped where the newest is already a
  snapshot), so the next reader — a plan, usually — needs one GET a shard.
  Best effort (a failure is ignored: the next writer compacts anyway); it
  changes no row, so it carries no fence and is harmless whoever does it.
- **Reading** lists the chain and GETs the newest generation; a delta's
  base snapshot and the deltas between are then fetched (in parallel) and
  folded in order: each delta's rows replace or remove rows, the floors are
  the newest generation's. Every folded generation must be built on the one
  before it (its `bdz-p` is the previous `bdz-w`) and every delta must name
  the same base; otherwise one of them was collected and re-created behind
  meanwhile, and the reader lists again. A process keeps the folded state of
  each shard it read or wrote (generations are immutable): later reads list
  only the keys after it (`StartAfter`; none if nothing was written since,
  as GC never deletes the newest generation), and fetch only newer deltas.
  The rows a reader returns are copies, never the kept state.
- **Cost.** A write is one short LIST and one PUT of O(row) bytes, plus a
  snapshot of O(shard) bytes every K + 1 writes (assembled from the rows'
  canonical bytes, nothing re-encoded); a cold read is O(shard + K rows),
  at most K + 1 GETs a shard.
- **GC** also never deletes the snapshot the newest generation folds onto,
  nor anything after it: a writer collects only below the base of what it
  wrote (bases only grow along a chain, so every later generation folds onto
  that snapshot or a newer one). A shard chain is collected once per
  snapshot, from a full LIST, its old generations deleted in one
  `DeleteObjects` call (a key that fails to delete stays: a hole below the
  snapshot reads nothing). The 10-second rule above is unchanged.
- **Layout version** (◆ decided 12-23, [03](03-state.md#migrations)):
  delta generations are S3 layout 2, `meta.layout_version`; `state_version`
  (the row schema) does not change. `open` refuses a `layout_version` newer
  than the code's (`VersionTooNew`: "S3 store layout_version N > supported
  M; upgrade Buldoz"), and so does a writer about to raise it (below). A
  new store is created at layout 2.
- **Migration** (lazy): an old shard (layout 1, `layout_version` absent) is
  a chain of snapshots and reads as it is; nothing is rewritten. Before the
  first delta it writes, a writer raises `meta.layout_version` to 2
  (compare-and-set), so an engine that knows only layout 1 refuses the
  store at `open`. An engine that predates `layout_version` does not check
  it: it fails on the first delta it meets (no `rows` nor `floors` at the
  top) rather than misreading it, and before that point it wrote nothing
  (a write reads the newest generation first). `layout_version`,
  `snapshot_every` and `snapshot_bytes` are the target's own: `bdz state
  copy` keeps them.

## Postgres (later)

Same tables, CAS via `row_version`, the lease record and fence floors as
rows updated in the same transaction as guarded writes. Listed so the
interface stays implementable without depending on multi-table
transactions.
