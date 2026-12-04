# 03 — State

State is a **journal plus a cache**. The cloud is the source of truth for what
exists and who owns it (ownership tags); the journal is the source of truth for
what Buldoz was doing when it stopped; everything else is a cache that
`state rebuild` can reconstruct, except what the registry marks `state_only`.

Storage-specific layouts (SQLite, S3) are in [04](04-state-store.md). This doc
is store-agnostic.

## Ownership markers

Three logical facts are written on every owned resource whose strategy is
`tags` (and on `natural_key` types that support tags):

| Fact | Value |
|---|---|
| managed-by | **store ID** (proposal): random ID created with the store, in `meta`. |
| stack | the stack |
| address | the address |

- A resource is **ours** iff all three match. Same stack but other store ID =
  someone else's installation; treated as foreign (adopt needs `takeover`).
- The marker keys are always in `owned_tags`. User tags written by Buldoz
  are added to `owned_tags` too; tags not in `owned_tags` are never removed.
- Provider limits (count, length) are checked by `validate`: the markers count
  against the user's budget (AWS 50, Azure 50, GCP 64 labels).

### Ownership codec (per backend)

How the three facts become key/value pairs is the backend's **ownership
codec**, declared in `describe` ([05](05-backend.md#describe--description)).
The engine only ever compares **encoded** values, so it never needs to decode.

A codec declares: the three key names, the value charset and maximum length,
case sensitivity, and an `encode(value)` rule:

```
encode(v) = v                         if v fits the charset and length
          = "h-" + base32lower(sha256(v))[:52]   otherwise   (54 chars)
```

Verbatim when possible keeps the console readable; the digest is a fallback,
never a second format to parse. Because `encode` is deterministic and the
digest is long, matching "is this object at address X?" is always
`encode(X) == marker`.

| Backend | Keys | Values | Address in practice |
|---|---|---|---|
| `aws` (tags) | `buldoz:managed-by`, `buldoz:stack`, `buldoz:address` | ≤ 256, letters, digits, spaces, `_.:/=+-@` | verbatim |
| `azure` (tags) | same keys (`:` allowed in names; `<>%&\?/` are not) | ≤ 256 | verbatim |
| `gcp` (labels) | `buldoz-managed-by`, `buldoz-stack`, `buldoz-address` | ≤ 63, `[a-z0-9_-]`, lowercase | digest (always contains `/` or `:` once nested) |
| `fake` | configurable profile `aws` / `azure` / `gcp` | | used by the suite to exercise each |

Where the address is digest-encoded:

- **Rebuild with the IR** (normal case) re-derives the address by encoding
  every IR address and matching.
- **Rebuild without the IR**, or a resource no longer in the IR: the row is
  created as `owned, address unknown` (address = `?<digest>`), listed and
  deletable, never silently dropped.
- A type MAY declare an `address_field` (a free-text field such as GCP
  `description`) where the backend also writes the full address; rebuild then
  reads it. This is optional and only for readability, not for ownership.

The store ID is already in base32 lowercase and the stack is usually short,
so both normally fit verbatim everywhere; the same `encode` rule applies to
them.

## Physical identity

`pid = <kind>/<backend-defined identity>`. The backend defines the identity
format of its kind; the engine treats a pid as an opaque, comparable string.

| Kind | pid | Example |
|---|---|---|
| `aws` | `aws/<partition>/<account>/<region\|->/<type>/<primary identifier>` | `aws/aws/123456789012/eu-west-3/AWS::SQS::Queue/https%3A…` |
| `azure` | `azure/<lowercased ARM resource ID>` | `azure//subscriptions/…/resourcegroups/rg/providers/microsoft.storage/storageaccounts/st1` |
| `gcp` | `gcp/<full resource name>` | `gcp///compute.googleapis.com/projects/p/zones/z/instances/i` |

- AWS composite primary identifiers join values with `|` in the registry's
  order; `|` and `/` inside values are percent-encoded **in the pid only**.
- The backend normalizes case where the provider is case-insensitive (ARM
  IDs), so two spellings of one object give one pid.
- A pid is unique across all **non-`gone`** rows of a store (all stacks).
  Two such rows claiming the same pid is a state corruption error surfaced by
  every command until fixed. Tombstones keep their pid (a `moved` tombstone
  and its destination row share one). Single exception: a `moving` row and
  the row its `move` field names, during a move ([14](14-stack-moves.md#move-protocol)).
- A row may have no pid yet (`creating` with a provider-assigned identity).

## Tables

Each table is marked **authoritative** (cannot be rebuilt from the cloud) or
**cache** (rebuildable). Columns are logical; [04](04-state-store.md) maps them.

### `meta` — authoritative, one row per store

| Column | Meaning |
|---|---|
| `store_id` | Random 128-bit ID, base32 lowercase (26 chars, fits every codec verbatim). The managed-by marker. |
| `state_version` | Highest schema version written to this store. |
| `created_at` | |
| `hmac_keys` | List of `{key_id, location, status: active|retired}`. Location is an SSM parameter or a KMS-encrypted blob reference — **never the key**. |
| `encryption` | `{mode: fields|full, keys: [{key_id, stack, wrapped, kek, status}]}` — per-stack data keys, wrapped ([15](15-secrets.md#keys)). |
| `settings` | Store-level settings (S3 shard count, tombstone retention). |

### `resources`

Cache, except what the cloud cannot give back: `state_only` rows, `private`
blobs, `applied_inputs` of write-only fields, encrypted generated secrets.

Primary key: `(stack, address)`. Unique: `pid` when not null.

| Column | Type | Meaning |
|---|---|---|
| `stack`, `address` | | |
| `type` | pinned type ref | |
| `backend` | backend id + its config hash | Detects a backend config change (account/region move = replace). |
| `pid` | string? | Physical identity. |
| `identifier` | object? | Primary identifier values. |
| `status` | enum | `creating` · `live` · `partial` · `tainted` · `deleting` · `moving` · `gone` |
| `applied_inputs` | Value map | Inputs last **successfully** sent, **as sent** (not normalized: normalization happens at diff time, [11](11-registry-format.md#normalization)), refs resolved. Secret and write-only values replaced by `{"$t":"hmac","k":key_id,"v":hex,"ref"?}`; generated secrets by `{"$t":"enc",…}` ([15](15-secrets.md#storage-classes)). |
| `applied_hash` | hash | Hash of `applied_inputs`. |
| `applied_at`, `applied_run` | | |
| `observed` | object? | Last observed properties **as received**, tags included — except sensitive attributes, persisted as `hmac`/`enc` per [15](15-secrets.md#storage-classes). |
| `observed_at` | timestamp? | Freshness. |
| `observed_via` | enum | `bulk` · `event` · `read` · `apply` (response of the write call) |
| `observed_etag` | string? | Provider version/etag if the API gives one; used as precondition on update. |
| `lifecycle` | Lifecycle | Copy at last apply. |
| `deps` | address[] | Addresses this resource depended on at last apply (ref and `depends_on` edges). Used to order deletes after removal from IR. |
| `private` | bytes? | Opaque backend blob, returned to the backend unchanged. |
| `substeps` | map name → `{status, applied_hash, at}` | Composites only. `status`: `pending` · `done` · `failed`. |
| `owned_tags` | string[] | Tag keys Buldoz wrote. |
| `generation` | int | Starts at 0, incremented on every replace; seeds autonames so a replacement gets a new name ([12 § A5](12-frontend.md#a5-autonaming)). |
| `deposed` | object[] | Old objects of an unfinished replace: `{pid, identifier, private, since_run}` ([08](08-plan.md#replace-and-deposed-objects)). |
| `aliases` | string[] | Previous locations of this object, `<stack>//<address>` (audit). |
| `move` | object? | When `status = moving`: `{to_stack, to_address, run_id, seq}` ([14](14-stack-moves.md#move-protocol)). |
| `origin` | Origin | From the IR at last apply (for messages about resources no longer in the IR). |
| `tombstone` | object? | When `status = gone`: `{at, run, reason: deleted|released|vanished|moved, to?: {stack, address}}` (`to` for `moved`). |
| `row_version` | int | Incremented on every write; the precondition (`If-Match`). |
| `row_schema` | int | Schema version of this row (lazy migration). |

Status meanings:

- `creating`: create intent journaled, outcome not yet confirmed.
- `live`: last apply finished.
- `partial`: composite with an unfinished step; next apply resumes.
- `tainted`: create finished in the cloud but post-create steps failed in a
  way that requires replace (non-composite types, or an explicit taint).
- `deleting`: delete intent journaled.
- `moving`: a move to another address or stack is in progress; only the
  move's run or `recover` may touch the row ([14](14-stack-moves.md)).
- `gone`: tombstone. Kept for `settings.tombstone_retention` (default 30 days)
  so a stale plan cannot resurrect it and `rebuild` can tell "deleted" from
  "never seen". Exception: a `moved` tombstone is kept as long as its
  destination row exists (it is what stops the source program from
  recreating the object).

### `journal` — authoritative, append-mostly

Key: `(run_id, seq)`; `seq` is dense per run starting at 1.

| Column | Meaning |
|---|---|
| `run_id`, `seq` | |
| `stack`, `address` | |
| `op` | `create` · `update` · `delete` · `step` · `tag` · `untag` · `adopt` · `release` · `move` |
| `step` | Sub-step name when `op = step` (also set on `create` of a composite = `create`). |
| `intent` | `{inputs_hash, call_digest, client_token?, pid_expected?, prior_row_version}`; for `move`: `{from: {stack, address, row_version}, to: {stack, address}, pid, markers_before, markers_after}` (entry lives in the destination run, [14](14-stack-moves.md#move-protocol)). |
| `status` | `intent` → `pending` → `done` / `failed` / `abandoned` |
| `lro_token` | Set on `pending`. |
| `outcome` | `{identifier?, error?: {class, path, raw, correlation_id}}` |
| `started_at`, `updated_at` | |
| `attempt` | Retry counter for the same intent. |
| `fence` | Lease fencing token in force when written ([04](04-state-store.md#leases)). |

- `client_token` is deterministic: `hash(run_id, address, op, step, attempt=0)`
  truncated to the API's limit. Reused on retries of the same intent, so APIs
  that accept one (EC2 `ClientToken`, Cloud Control) deduplicate.
- `call_digest` is the hash of the request sent (secrets HMACed), enough to
  verify a replay would send the same thing.
- Journal entries are never deleted while their run is not `finished`.
  Finished runs' entries are compacted after retention (default 90 days).

### `locks` — authoritative while held, disposable after expiry

| Column | Meaning |
|---|---|
| `stack`, `subtree` | Address prefix (`""` = whole stack). |
| `holder` | `{run_id, host, pid, user}` |
| `mode` | `exclusive` (refresh, apply, recover, rebuild) · `shared` (reserved). `plan` takes **no lease** and writes nothing: its row preconditions cover concurrency ([10](10-credentials.md#phases)). |
| `acquired_at`, `expires_at` | Lease; holder renews before half-life. |
| `fence` | Monotonic integer per `(stack, subtree)`, incremented on every acquisition. |

Overlap rule: two leases conflict iff their subtrees are prefix-related
(segment-wise, `net` covers `net/vpc` but not `network`) and at least one is
exclusive.

### `runs` — authoritative (audit)

| Column | Meaning |
|---|---|
| `run_id` | ULID |
| `stack`, `subtrees` | |
| `kind` | `plan` · `apply` · `refresh` · `recover` · `rebuild` · `import` · `release` |
| `status` | `running` · `finished` · `failed` · `interrupted` (set by `recover`) |
| `plan_hash` | For applies: the plan artifact applied (format open, Q1). |
| `ir_hash`, `lock_hash`, `registries` | Inputs, for reproducibility. |
| `actor` | User / CI identity, engine version, host, and the principal used per (backend, phase) from `whoami`. |
| `started_at`, `finished_at` | |
| `summary` | Counts per action, drift found, errors. |

### `exports` — authoritative

Key: `(stack, name)`. Written at apply from the IR's `outputs`
([16](16-remote-values.md#b-exports-producer-side)).

| Column | Meaning |
|---|---|
| `definition` | The output's IR `Value`, refs **unresolved**. Never a resolved value. |
| `sensitive` | Propagated sensitivity ([15](15-secrets.md#sensitivity)). |
| `origin`, `run` | Where it was declared, last apply that wrote it. |

### `readers` — cache

Key: `(producer_stack, target, consumer_stack)`; `target` = `export:<name>`
or `address:<address>`. Written by each consumer apply (replacing its own
entries), read by the producer's plan ([16](16-remote-values.md#readers)).
Columns: `consumer_run`, `at`. Pointers only, no values. Losing it only
loses warnings.

### `inventory` — cache, optional

Snapshot of **unowned** resources observed in bulk, serving synth lookups of
existing resources ([06](06-synth-rpc.md)). Columns: `pid`, `type`, `backend`,
`properties`, `tags`, `observed_at`. Never used for planning owned resources.
Can be dropped any time.

## Write protocol

Every cloud mutation follows exactly this order. The conformance suite
injects a crash at each numbered point.

```
1. journal.append(intent)                  status=intent
   resources.put(status=creating|deleting…, If-Match)   (only for create/delete)
2. backend.apply(…)                        ── crash point C2: call sent, no answer
3a. Done  → go to 4
3b. Pending(lro) → journal.update(pending, lro_token)
              ── crash point C3: token returned, not recorded
              poll until Done/Error (timeouts from lifecycle)
4. resources.put(applied_*, observed from response, substeps, If-Match)
              ── crash point C4: cloud changed, row not
5. journal.update(done | failed)
              ── crash point C5: row written, journal not closed
```

C1 is between 1 and 2 (intent recorded, nothing sent).

- An `If-Match` failure at step 4 means another writer touched the row
  despite the lease: abort the run (fencing should have prevented it; report
  as a store consistency error).
- On `failed`, the row keeps its previous `applied_*`; the error is in the
  journal and in `runs.summary`.

## Recover

`bdz recover` (and every apply before starting, for the subtrees it locks)
processes journal entries not in a terminal status, oldest first:

| Entry state | Resolution |
|---|---|
| `intent`, op `create` | Find the resource: by `pid_expected` (derived identity), by ownership tags (`tags` strategy), by `client_token` (backend `identify`), by natural key. Found → treat as done, observe, write row. Not found → `abandoned`, row back to absent. |
| `intent`, op `update`/`step` | Observe; if observed matches the intent's inputs on the covered paths → done; else `abandoned` (the next plan redoes it — steps are idempotent). |
| `intent`, op `delete` | Observe; absent → done (tombstone); present → `abandoned`, row back to `live`. |
| `pending` | `poll(lro_token)` and continue the normal protocol. |
| op `move` (any non-terminal state), or a row found `moving` | Observe the object's markers; roll back or roll forward the two rows per [14 § Recover](14-stack-moves.md#recover). Takes the leases of both stacks (ordered). |
| Non-idempotent create not found by any means | `abandoned` **plus an orphan-suspect report**: bulk-list the type in that account/region for untagged objects created within the entry's time window, show them, never delete them automatically. |

Recover never calls `apply`: it only observes, polls, and fixes state. It
marks the interrupted run `interrupted`.

## Rebuild

`bdz state rebuild [--stack S] [--dry-run]` reconstructs `resources` from the
cloud:

1. For each type in the stack's registries, bulk observe by
   the encoded stack marker (`tags` strategy), then walk `exclusive` collections of
   found parents, then resolve `natural_key` and `marker` types using the
   current IR (synth is required for those).
2. Recreate rows with `observed` filled and `applied_inputs` **unknown**
   (a marker value, not empty). The first plan after a rebuild therefore diffs
   desired vs observed only (two-way) and reports it.
3. Rows that exist in state but are not found: `state_only` types are kept;
   others are reported (`vanished`), not deleted, unless `--prune`.
4. `--dry-run` prints coverage per type: found, re-derived, not recoverable,
   conflicts (same address claimed by two cloud objects — never resolved
   automatically).

What rebuild cannot restore and says so: `private` blobs, write-only applied
values (HMACs), `state_only` rows, tombstones (except `moved` ones, re-derived
from other stacks' rows, [14](14-stack-moves.md#rebuild)).

## Three-way diff

Per leaf path, after normalization of all three sides. `D` desired, `A`
applied, `O` observed; `·` = absent.

| D vs A | A vs O | D vs O | Classification | Action |
|---|---|---|---|---|
| = | = | | in sync | none |
| ≠ | = | | config change | update |
| = | ≠ | | **drift** | revert (default), fail with `--strict` ([09](09-drift.md)) |
| ≠ | ≠ | = | converged outside | record `A := D`, no call |
| ≠ | ≠ | ≠ | change + drift | update, report the drift |
| D=· A=· | | O≠· | owned by others | ignore |
| D=· A≠· | | | removed from config | reset to registry default if declared, else stop managing (drop from `A`) |
| path in `ignore_changes` | | | ignored | none (create still sends it) |
| `create_only` path in "update" | | | | replace |
| write-only path | compared as `HMAC(D)` vs `A` | | | update if different; never drift |

After a rebuild, `A` is unknown: rows are `D` vs `O` only, differences shown as
"unverified" changes.

## Secrets and HMAC

- Secret and write-only values are stored as `HMAC-SHA256(key, JCS(value))`
  with the `key_id`.
- The active key is fetched from SSM (SecureString) or decrypted via KMS at
  the start of a run, held in memory only.
- Rotation: add a key as `active`, old one becomes `retired` but stays
  readable. An `applied` HMAC under a retired key is recomputed with that key
  for comparison, and rewritten with the active key the next time the
  resource is applied. A key is deleted only when no row references it
  (`bdz state hmac-audit`).
- Losing every key: all write-only fields become "unknown" (like after a
  rebuild); the next apply resends them.
- The HMAC carries the secret's `ref` when there is one (`ssm:/…`), so other
  stacks can resolve it ([16](16-remote-values.md#sensitive-values)).
- Generated secrets, encryption keys, sinks, whole-state encryption,
  redaction: [15](15-secrets.md).

## Migrations

- `meta.state_version` is the highest version any writer used; `row_schema`
  per row.
- Readers upgrade rows **on read** (lazy forward migration) and write them back
  in the new version only when they write the row anyway.
- A reader that meets a `row_schema` or `state_version` newer than it knows
  refuses to write and tells the user to upgrade. No downgrades.
- `bdz state migrate` exists for eager migration (rewrite every row), never
  required.
