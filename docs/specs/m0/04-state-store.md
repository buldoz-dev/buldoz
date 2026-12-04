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
| `init(url, options)` | Create `meta` (new `store_id`, keys, settings). Only `bdz state init` calls it. | `Conflict` (exists) |
| `open(url)` → handle | Connect to an initialized store. An empty store is an error (except with the test-only option `auto_init`). | `NotFound`, `Unavailable`, `VersionTooNew` |
| `meta()` / `put_meta(meta, expected_version)` | Read / CAS-write `meta` (keys, settings). | `Conflict` |
| `list_stacks()` | Stacks present in the store. | |
| `list_resources(stack, subtree?, include_gone?)` | Consistent snapshot of rows under a prefix (S3: as of the shard versions read). | |
| `get_resource(stack, address)` → row + version | | `NotFound` |
| `put_resource(row, expected_version, fence)` | CAS write. | `Conflict`, `LeaseLost` |
| `delete_resource(stack, address, expected_version, fence)` | Removes a row (recover's "row back to absent", `state forget`, tombstone purge). | `Conflict`, `LeaseLost` |
| `find_by_pid(pid)` → rows | All rows with that pid, all stacks (several only during a move, or in a corrupt store). | |
| `verify(stack?)` → findings | Full scan: duplicate live pids, rows `moving` without an open move entry, orphan journal entries. The only operation that reports `Corrupt`. | |
| `append_journal(entry, fence)` | Create-only on `(run_id, seq)`. | `Conflict`, `LeaseLost` |
| `get_journal(run_id, seq)` | | `NotFound` |
| `update_journal(run_id, seq, patch, expected_version, fence)` | Status transitions only forward (`intent → pending → done/failed/abandoned`). | `Conflict`, `IllegalTransition`, `LeaseLost` |
| `open_journal(stack, subtree)` | Entries not in a terminal status, oldest run first. | |
| `acquire(stack, subtree, mode, holder)` → lease | Atomic check-and-insert in the stack's lease record ([§ Leases](#leases-and-fencing)). | `Locked(holder)` |
| `renew(lease)` / `release(lease)` | | `LeaseLost` |
| `begin_run(run)` / `end_run(run_id, status, summary)` / `find_run(plan_hash)` | | |
| `put_exports(stack, exports, fence)` / `get_exports(stack)` | Replace the stack's whole export set (one object, CAS). | `Conflict`, `LeaseLost` |
| `put_readers(producer_stack, consumer_stack, entries)` / `list_readers(producer_stack)` | Replace one consumer's entries for one producer (one object per pair; no lease needed: only that consumer writes it). | `Conflict` |

Errors are a closed set: `NotFound`, `Conflict`, `LeaseLost`, `Locked`,
`IllegalTransition`, `Unavailable` (retryable), `VersionTooNew`, `Corrupt`.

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

- `acquire` reads the record, drops expired leases, checks overlap
  (segment-wise prefix, [03](03-state.md#locks--authoritative-while-held-disposable-after-expiry))
  against the rest, appends the new lease with `fence = ++fence_counter`, and
  writes the record back with compare-and-set. Two concurrent acquisitions
  of overlapping subtrees cannot both succeed: one CAS loses and retries.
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
  and `update_journal` read the run object and fail with `LeaseLost` on an
  `interrupted` run. A stale writer can at most append to a run that recover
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

- One database file, WAL mode, `synchronous=FULL`.
- One table per logical table; JSON columns stored as JSON text (JCS);
  `row_version` column; CAS = `UPDATE … WHERE row_version = ?` and checking
  the changed-row count. Fence floors and the lease record are tables
  updated in the same transaction as the writes they guard.
- File path default: `.buldoz/state.db` next to the program; MUST be
  git-ignored by `bdz init`.

## S3 layout

**(proposal)** Requires a bucket with versioning on (history), default
encryption ([15](15-secrets.md#whole-state-encryption-mode-full)) and S3
conditional writes (`If-None-Match: *` for create, `If-Match: <etag>` for
update). No DynamoDB.

```
s3://<bucket>/<prefix>/
  meta.json
  stacks/<stack>/                  (a stack is a single name, never contains "/")
    leases.json                    the lease record
    rows/<shard>.json              resources rows + fence floors, sharded
    journal/<run_id>/<seq>.json    one object per entry (seq zero-padded to 10)
    runs/<run_id>.json
    exports.json                   export definitions (16)
    readers/<consumer-stack>.json  what that consumer read here (16)
```

- **Sharding.** `shard = sha256(address)[0] mod S`, `S` fixed at stack
  creation (`meta.settings.shards`, default 16). One object per row would
  make `list_resources` cost one GET per resource (the Terraform slowness we
  avoid); one object per stack would make every concurrent write contend.
- **Group commit.** Within one process, writes to the same shard are batched
  (short window, e.g. 20 ms) into one conditional PUT. On `412 Precondition
  Failed`: re-read the shard, re-apply the batch's per-row CAS and fence
  checks, retry. A row-level failure inside the batch fails only that write.
- `row_version` lives in the row; the shard's ETag is the transport-level
  precondition. Both are checked.
- **Journal** objects are created with `If-None-Match: *`; updates use
  `If-Match`. Listing `journal/` for open entries reads `runs/` first, so
  finished runs are never listed.
- History: S3 versioning gives every previous shard version; `bdz state
  history <address>` reads it.

## Postgres (later)

Same tables, CAS via `row_version`, the lease record and fence floors as
rows updated in the same transaction as guarded writes. Listed so the
interface stays implementable without depending on multi-table
transactions.
