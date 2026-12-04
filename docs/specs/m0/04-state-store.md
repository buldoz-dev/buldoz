# 04 — State store interface

One interface, three implementations: **SQLite** (local, default), **S3 with
conditional writes** (teams), Postgres (optional, later). The engine never
knows which one it talks to. The conformance suite runs every test against
every implementation.

## Guarantees every store MUST give

1. **Per-row linearizable compare-and-set** on `resources`, `journal`,
   `locks`, `runs`: a write with `expected_version` succeeds iff the stored
   version equals it; a create with `expected_version = absent` succeeds iff
   the row does not exist.
2. **Durability before return**: a write that returned success survives a
   process crash.
3. **Read-your-writes** within one store handle.
4. **Fencing**: every mutating call carries the caller's `fence` for the
   subtree; the store rejects it if a newer fence exists for an overlapping
   lease (`LeaseLost`).
5. **No cross-row transactions** are assumed. The write protocol
   ([03](03-state.md#write-protocol)) is designed so single-row CAS suffices.

## Operations

| Operation | Semantics | Errors |
|---|---|---|
| `open(url)` → handle | Connect; create `meta` if absent (with new `store_id`). | `Unavailable`, `VersionTooNew` |
| `meta()` | Read `meta`. | |
| `list_resources(scope, subtree?, include_gone?)` | Consistent snapshot of rows under a prefix. For S3: as of the shard versions read. | |
| `get_resource(scope, address)` → row + version | | `NotFound` |
| `put_resource(row, expected_version, fence)` | CAS write. | `Conflict`, `LeaseLost` |
| `find_by_pid(pid)` → row? | Across all scopes. | |
| `append_journal(entry, fence)` | Create-only on `(run_id, seq)`. | `Conflict` (seq reused), `LeaseLost` |
| `update_journal(run_id, seq, patch, expected_version, fence)` | Status transitions only forward (`intent → pending → done/failed/abandoned`). | `Conflict`, `IllegalTransition` |
| `open_journal(scope, subtree)` | Entries not in a terminal status, oldest run first. | |
| `acquire(scope, subtree, mode, ttl, holder)` → lease | Fails fast with the conflicting holder, or waits up to a deadline. | `Locked(holder)` |
| `renew(lease)` / `release(lease)` | | `LeaseLost` |
| `begin_run(run)` / `end_run(run_id, status, summary)` | | |
| `inventory_put/query` | Cache, best effort, no CAS needed. | |

Errors are a closed set: `NotFound`, `Conflict`, `LeaseLost`, `Locked`,
`IllegalTransition`, `Unavailable` (retryable), `VersionTooNew`, `Corrupt`.

## Leases

- TTL default 60 s, renewed every TTL/3 by a background task. A holder that
  cannot renew before expiry MUST stop issuing cloud calls (it cannot know
  whether someone else took over).
- `fence` = monotonic counter per `(scope, subtree)` stored with the lease,
  incremented on each acquisition. The store rejects writes whose fence is
  lower than the current fence of any overlapping exclusive lease. This is
  what makes a paused-then-resumed process (GC pause, laptop sleep) harmless.
- Expired leases are taken over by the next `acquire`; the taker runs
  `recover` on that subtree before anything else.

## SQLite layout

- One database file, WAL mode, `synchronous=FULL`.
- One table per logical table; JSON columns stored as JSON text (JCS);
  `row_version` column; CAS = `UPDATE … WHERE row_version = ?` and checking
  the changed-row count.
- Leases in a table too (single-host: TTL still applies, `holder.pid` checked
  for liveness to break stale local locks faster).
- File path default: `.buldoz/state.db` next to the program; MUST be
  git-ignored by `bdz init`.

## S3 layout

**(proposal)** Requires a bucket with versioning on (history) and S3
conditional writes (`If-None-Match: *` for create, `If-Match: <etag>` for
update). No DynamoDB.

```
s3://<bucket>/<prefix>/
  meta.json
  scopes/<scope>/
    rows/<shard>.json            resources rows, sharded
    journal/<run_id>/<seq>.json  one object per entry (seq zero-padded to 10)
    locks/<subtree-b32>.json     one object per lease
    runs/<run_id>.json
    inventory/<type-b32>.json
```

- **Sharding.** `shard = sha256(address)[0] mod S`, `S` fixed at scope
  creation (`meta.settings.shards`, default 16). Rationale: one object per row
  makes `list_resources` cost one GET per resource (exactly the Terraform
  slowness we are avoiding); one object per scope makes every concurrent
  write contend. With shards, a full read is `S` parallel GETs and writers
  rarely collide.
- **Group commit.** Within one process, writes to the same shard are batched
  (short window, e.g. 20 ms) into one conditional PUT. On `412 Precondition
  Failed`: re-read the shard, re-apply the batch's per-row CAS checks, retry.
  A row-level CAS failure inside the batch fails only that write.
- `row_version` lives in the row; the shard's ETag is the transport-level
  precondition. Both are checked.
- **Journal** objects are created with `If-None-Match: *`; updates use
  `If-Match`. Listing `journal/` for open entries uses a per-run `runs/`
  status first, so finished runs are never listed.
- **Locks**: create with `If-None-Match: *`; renew/release with `If-Match`;
  takeover of an expired lease is an `If-Match` overwrite of the expired
  object with `fence + 1`. Overlap checks list `locks/` (small).
- **Fencing on S3**: the shard and journal writes include the writer's fence;
  before each group commit the writer checks its lease object's ETag is
  unchanged (a cheap HEAD, cached for TTL/3). Note the residual window: S3 has
  no multi-object atomicity, so fencing is checked, not enforced by the store.
  The TTL/renew rule above keeps that window shorter than one renew interval.
- History: S3 versioning gives every previous shard version; `bdz state
  history <address>` reads it.
- Encryption: SSE-KMS recommended; the store never needs `kms:Decrypt` for the
  HMAC key (that key is separate, see [03](03-state.md#secrets-and-hmac)).

## Postgres (later)

Same tables, CAS via `row_version`, leases via rows with `expires_at` and a
fence sequence. Listed so the interface stays implementable without
transactions spanning tables.
