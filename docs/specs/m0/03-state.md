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
codec**, returned **per backend instance** by `whoami` (the codec can depend
on the account or profile; `describe` only carries a provider-wide default,
[05](05-backend.md#describe--description)). Settled in step 8. The engine
only ever compares **encoded** values, so it never needs to decode.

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
  Tombstones keep their pid (a `moved` tombstone and its destination row
  share one). Single exception: a `moving` row and the row its `move` field
  names, during a move ([14](14-stack-moves.md#move-protocol)).
- Uniqueness is **kept by the protocols, detected by the store**: a create
  happens only after `identify` found nothing, a move goes through `moving`,
  and adopting with `takeover` a resource owned by **another stack of the
  same store** is a move ([14](14-stack-moves.md)), never a second row. The
  store does not index pids across stacks; `verify` scans and reports
  duplicates as `Corrupt` ([04](04-state-store.md#operations)), and every
  apply runs `verify` on the pids it is about to create or adopt.
- A row may have no pid yet (`creating` with a provider-assigned identity).

## Tables

Each table is marked **authoritative** (cannot be rebuilt from the cloud) or
**cache** (rebuildable). Columns are logical; [04](04-state-store.md) maps them.

### `meta` — authoritative, one row per store

| Column | Meaning |
|---|---|
| `store_id` | Random 128-bit ID, base32 lowercase (26 chars, fits every codec verbatim). The managed-by marker. |
| `state_version` | Highest schema version written to this store. |
| `layout_version` | ◆ **(12-23)** The backend's own storage layout, apart from `state_version` (which follows the row schema only). S3 only: absent or 1 = shard chains of snapshots, 2 = snapshots and deltas ([04 § Delta generations](04-state-store.md#delta-generations)). SQLite has none. Never copied by `bdz state copy` (the target keeps its own). |
| `created_at` | |
| `hmac_keys` | List of `{key_id, location, status: active|retired}`. Location is an SSM parameter or a KMS-encrypted blob reference — **never the key**. |
| `dev_hmac_key` | **◆ Proposal** (security review, 2026-12-17) `{key_id, key}`: the HMAC key of a store **without store keys** (no KEK, [15 § Prototype decisions](15-secrets.md#prototype-decisions-step-14-proposals)), 32 random bytes made by `state init`, stored **in clear** — the one exception to "never the key", and why a KEK is required for real secrets. ◆ **(DX audit E2)** Removed when the store gets its first wrapped HMAC key ([15](15-secrets.md#prototype-decisions-step-14-proposals)): unused from then on, it would only keep the HMACs made under it testable by any reader of the store. |
| `encryption` | `{mode: fields|full, keys: [{key_id, stack, wrapped, kek, status}]}` — per-stack data keys, wrapped ([15](15-secrets.md#keys)). **◆** In `full` mode also `plaintext_stacks`: stacks still read in clear until rekeyed ([15](15-secrets.md#prototype-decisions-step-14-proposals)). |
| `settings` | Store-level settings (S3 shard count, tombstone retention). |
| `copy` | **(proposal)** `{status: in_progress, run_id, stacks, started_at}` while `bdz state copy` fills this store ([13](13-cli-config.md#commands)); every command refuses a store so flagged. Replaced by `copied: {run_id, stacks, at}` once the copy is verified. |
| `event_cursors` | **(proposal)** `{"<stack>/<backend id>": cursor}`: the change-feed cursor of each backend instance per stack ([09 § Freshness](09-drift.md#freshness)); a hint, written with a CAS retry loop by `bdz refresh` (and by the first apply). |

### `resources`

Cache, except what the cloud cannot give back: `state_only` rows, `private`
blobs, `applied_inputs` of write-only fields, encrypted generated secrets.

Primary key: `(stack, address)`. pid uniqueness: [§ Physical identity](#physical-identity).

| Column | Type | Meaning |
|---|---|---|
| `stack`, `address` | | |
| `type` | pinned type ref | |
| `backend` | backend id + its config hash | The hash covers only the `identity_config` fields of `describe` ([05](05-backend.md#describe--description)): an account/region change means a replace, a `default_tags` change does not. |
| `backend_config` | `{kind, config}`? | **◆ Proposal (DX audit E3)** The backend instance the row was last written through, as the IR (or plan file) declared it. Lets `bdz destroy` delete the stack's objects when the program no longer synthesizes ([13 § Commands](13-cli-config.md#commands)): the IR is the only other place that says which account/region a row lives in. Also how any plan reaches rows whose backend the program no longer declares (removed resources, a source left with `moved_out` only, [14](14-stack-moves.md#source-side-moved_out-recommended-for-splits)). Written by every apply and by rebuild; absent on rows of older engines (such a row refuses a destroy from the state, and a plan whose program no longer declares its backend). Not secret: the same values are in the IR and the plan file. |
| `pid` | string? | Physical identity. |
| `identifier` | object? | Primary identifier values. |
| `status` | enum | `creating` · `live` · `partial` · `tainted` · `deleting` · `moving` · `gone` |
| `applied_inputs` | Value map | Inputs last **successfully** sent, **as sent** (not normalized: normalization happens at diff time, [11](11-registry-format.md#normalization)), refs resolved. Secret and write-only values replaced by `{"$t":"hmac","k":key_id,"v":hex,"ref"?}`; generated secrets by `{"$t":"enc",…}` ([15](15-secrets.md#storage-classes)). |
| `applied_hash` | hash | Hash of `applied_inputs`. |
| `applied_unknown` | bool | True after a rebuild: `applied_inputs` and `applied_hash` are null, the next plan diffs desired vs observed only ([§ Rebuild](#rebuild)). |
| `applied_at`, `applied_run` | | Time and run of the last apply that wrote the row. **(proposal, EN-56)** `applied_at` also opens a consistency pair's window for the resources referencing this one in later runs ([05 § Executor details](05-backend.md#error-taxonomy)). |
| `registry` | hash | Root of the namespace's registry bundle the row was last written under by an apply. `bdz plan` prints a banner when the pinned registry differs ([11 § Pinning](11-registry-format.md#pinning-and-distribution)). **(proposal)** |
| `observed` | object? | Last observed properties **as received**, tags included — except sensitive attributes, persisted as `hmac`/`enc` per [15](15-secrets.md#storage-classes), at their full path (◆ review of 12-18, DX audit E1: a secret in a map or a list, [15 § Sensitivity](15-secrets.md#sensitivity)). |
| `observed_at` | timestamp? | Freshness. |
| `observed_via` | enum | `bulk` · `event` · `read` · `apply` (response of the write call) |
| `observed_etag` | string? | Provider version/etag if the API gives one; used as precondition on update. |
| `lifecycle` | Lifecycle | Copy at last apply (any action writing the row, a lifecycle-only `record` included: [08](08-plan.md#planner-rules)). Once the node leaves the IR, its `protect`, `retain_on_delete` and **(proposal)** `timeouts.delete` (the deadline of the delete call and its polling) come from here. |
| `deps` | address[] | Addresses this resource depended on at last apply (ref and `depends_on` edges). Used to order deletes after removal from IR. |
| `private` | bytes? | Opaque backend blob, returned to the backend unchanged. |
| `substeps` | map name → `{status, applied_hash, at}` | Composites only. `status`: `pending` · `done` · `failed`. |
| `owned_tags` | string[] | Tag keys Buldoz wrote. |
| `replace_on_hashes` | hash[]? | One `digest` per resolved `lifecycle.replace_on` entry at last apply, in order (a sensitive entry: the digest of its HMAC marker); the planner replaces when one differs, or when the list's length does, and names the entry ([08](08-plan.md#planner-rules)). **(decided 12-23, 19 PP4-3)** Replaces `replace_on_hash` (one digest of the whole list): a row that still has it compares as "some trigger changed" when the whole hash differs, once — the next apply writes `replace_on_hashes` and drops `replace_on_hash`. |
| `generation` | int | Starts at 0, incremented on every replace; seeds autonames so a replacement gets a new name ([12 § A5](12-frontend.md#a5-autonaming)). |
| `deposed` | object[] | Old objects of an unfinished replace: `{pid, identifier, private, applied?, since_run, status: live|deleting}` ([§ Replace](#replace)); **(PP2)** `applied`: the old object's `applied_inputs`, sent as the `prior` of its delete ([05 § apply](05-backend.md#applyrequest--done--pending--error)). |
| `replacing` | object? | During a replace: `{mode: cbd|dbr, generation, new_pid_expected?, run_id, seq}` ([§ Replace](#replace)). |
| `aliases` | string[] | Previous locations of this object, `<stack>//<address>` (audit). |
| `move` | object? | When `status = moving`: `{to_stack, to_address, run_id, seq}` ([14](14-stack-moves.md#move-protocol)). |
| `origin` | Origin | From the IR at last apply (for messages about resources no longer in the IR). |
| `tombstone` | object? | When `status = gone`: `{at, run, reason: deleted|released|vanished|moved, to?: {stack, address}}` (`to` for `moved`). |
| `row_version` | int | Incremented on every write; the precondition (`If-Match`). |
| `content_version` | int | Incremented on every write **except** observation-only writes (refresh, re-observation). Plans pin this, not `row_version`, so a refresh does not make approved plans stale ([08](08-plan.md#preconditions)); observation changes are caught by the observation check instead. |
| `row_schema` | int | Schema version of this row (lazy migration). |
| `provider_fingerprint` | hash? | **(PP2, [19 § State](19-project-providers.md#state))** Rows of a project provider's types only: the fingerprint of the code that last applied the row (provenance, printed by `bdz state show`; never used to run older code). |
| `provider_schema` | int? | **(PP2)** Rows of a project provider's types only: the type's declared `schema_version` (registry entry `schema_version`) when the row was last written. Older than the entry's → the run upgrades the row through the provider's `UpgradeResourceState` before diffing and the apply writes it (an observation-only write, [19 § State](19-project-providers.md#state)); newer → the run is refused ("provider code older than its state"). Absent: 1. |
| `taint_reason` | string? | **(PP2)** Why a `tainted` row is tainted when it is not the default reason: `action interrupted` — a create or update of a type that cannot be read was interrupted ([§ Recover](#recover), [19 § Not observable resources](19-project-providers.md#not-observable-resources)). The next plan's replace names it and deletes first. Cleared by the next write of the row. |

Those three columns are new keys of the row's data, written only for
project providers' types: no row schema bump (`row_schema` stays 2). An
engine that predates them cannot plan those types at all (no project
provider support), so it never meets such a row in a way that matters.

Status meanings:

- `creating`: create intent journaled, outcome not yet confirmed.
- `live`: last apply finished.
- `partial`: composite with an unfinished step; next apply resumes.
- `tainted`: create finished in the cloud but post-create steps failed in a
  way that requires replace (non-composite types, or an explicit taint);
  **(PP2)** or a create or update of a not-observable type was interrupted
  (`taint_reason: action interrupted`, [§ Recover](#recover)).
- `deleting`: delete intent journaled.
- `moving`: a move to another address or stack is in progress; only the
  move's run or `recover` may touch the row ([14](14-stack-moves.md)).
- `gone`: tombstone. Kept for `settings.tombstone_retention` (default 30 days)
  so a stale plan cannot resurrect it and `rebuild` can tell "deleted" from
  "never seen". Exception: a `moved` tombstone is kept while its chain of
  moves ends in a non-`gone` row (A→B→C: kept while C lives; [14](14-stack-moves.md#source-program-still-declaring-the-node)),
  since it is what stops the source program from recreating the object.
  Purged at the end of a successful apply, on the rows its leases cover
  **(proposal, step 15)**.

### `journal` — authoritative, append-mostly

Key: `(run_id, seq)`; `seq` is dense per run starting at 1.

| Column | Meaning |
|---|---|
| `run_id`, `seq` | |
| `stack`, `address` | |
| `op` | `create` · `update` · `delete` · `step` · `tag` · `untag` · `adopt` · `release` · `move` · `sink` |
| `step` | Sub-step name when `op = step` (also set on `create` of a composite = `create`). |
| `intent` | `{inputs_hash, inputs, call_digest, client_token?, pid_expected?, generation?, identifier?, prior_row_version, replace?: {mode, old_pid, generation}}` — `inputs`: the values sent, in `applied_inputs` form (secrets as HMAC), so recover can write the row of a found object and compare an update's outcome; `identifier`: the object a delete targets; for `sink`: `{uri, pid, generation}`; for `move`: `{from: {stack, address, row_version}, to: {stack, address}, pid, markers_before, markers_after}` (entry lives in the destination run, [14](14-stack-moves.md#move-protocol)). |
| `status` | `intent` → `pending` → `done` / `failed` / `abandoned` |
| `lro_token` | Set on `pending`. |
| `outcome` | `{identifier?, error?: {class, path, raw, correlation_id}}` |
| `started_at`, `updated_at` | |
| `attempt` | Retry counter for the same intent. |
| `resends` | **◆** (proposal, review of 12-18 follow-up) `[{client_token, after: {class, code}, at}]`: each time a lost long-running operation was sent again ([05 § poll](05-backend.md#polllro_token-deadline--done--pending--error)), journaled before the call, with the lost `lro_token` cleared. |
| `fence` | Lease fencing token in force when written ([04](04-state-store.md#leases-and-fencing)). |

- `client_token` is deterministic: `hash(run_id, address, op, step, attempt=0)`
  truncated to the API's limit. Reused on retries of the same intent, so APIs
  that accept one (EC2 `ClientToken`, Cloud Control) deduplicate. **◆** The
  n-th re-send of a lost operation uses `n` instead of 0 (`resends`).
- `call_digest` is the hash of the request sent (secrets HMACed), enough to
  verify a replay would send the same thing.
- Journal entries are never deleted while their run is not `finished`.
  Finished runs' entries are compacted after retention (default 90 days).

### `locks` — authoritative while held, disposable after expiry

One **lease record** per stack ([04 § Leases and fencing](04-state-store.md#leases-and-fencing)):
a stack-wide `fence_counter` that only grows, and the current leases.

| Lease field | Meaning |
|---|---|
| `subtree` | Address prefix (`""` = whole stack). |
| `holder` | `{run_id, host, pid, user}` |
| `mode` | `exclusive` · `shared` (store capability; no M0 command uses it) |
| `granted_at`, `ttl_s` | Store time of the grant or last renewal; renewed every TTL/3. |
| `fence` | Value of `fence_counter` at acquisition; comparable across subtrees of the stack. |

Overlap rule: two leases conflict iff their subtrees are prefix-related
(segment-wise, `net` covers `net/vpc` but not `network`) and at least one is
exclusive.

Which command takes what ([13](13-cli-config.md#commands)): `plan`, `show`,
`output`, `state list/show/history/readers`, `whoami` take **no lease** and
write nothing; `apply`, `refresh`, `recover`, `rebuild`, `state release`,
`state forget`, `state rekey`, `state migrate` take exclusive leases on what
they write (the whole stack unless `--target`).

### `runs` — authoritative (audit)

| Column | Meaning |
|---|---|
| `run_id` | ULID |
| `stack`, `subtrees` | |
| `kind` | `apply` · `refresh` · `recover` · `rebuild` · `release` · `forget` · `rekey` · `migrate` (commands that write; `plan` writes nothing, so it has no run record) |
| `status` | `running` · `finished` · `failed` · `interrupted` (set by `recover`) |
| `plan_hash` | For applies: the plan artifact applied ([08](08-plan.md)). |
| `ir_hash`, `lock_hash`, `registries` | Inputs, for reproducibility. |
| `actor` | User / CI identity, engine version, host, and the principal used per (backend, phase) from `whoami`. |
| `started_at`, `finished_at` | |
| `summary` | Counts per action, drift found, errors; for applies, the post-apply `perpetual_diff_suspects` ([11 § Finding missing normalizers](11-registry-format.md#finding-missing-normalizers-feeds-m4)). |

**(proposal, M6)** The reconciler adds run kind `reconcile`, status
`yielded`, columns `trigger`, `source_revision`, `continues`,
`continuation`, and the `plans` and `outbox` tables
([17 § State additions](17-reconciler.md#state-additions)). ◆ Built in
M6.1: kind `reconcile`, `trigger`, `source_revision`; an apply run made
from a synth (`bdz apply` without a plan file, the reconciler) now records
`ir_hash` and `lock_hash` (listed above, not written before; a plan-file
apply does not have them yet).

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

### Inventory (not in the store)

The snapshot of **unowned** resources serving synth lookups of existing
resources ([06](06-synth-rpc.md)) is a **local cache** in
`~/.cache/buldoz/inventory/`, not a store table: `plan` writes nothing to
the store, and the snapshot is per machine anyway. Entries: `pid`, `type`,
`backend`, `properties`, `tags`, `observed_at`. Never used for planning owned
resources; can be dropped any time.

## Write protocol

Every cloud mutation follows exactly this order. The conformance suite
injects a crash at each numbered point.

```
1. journal.append(intent)                  status=intent
   resources.put(status=creating|deleting…, If-Match)   (only for create/delete; after the intent)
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

C1 is between 1 and 2 (intent recorded, nothing sent). **◆** (proposal,
review of 12-18 follow-up) A lost long-running operation sent again
([05 § poll](05-backend.md#polllro_token-deadline--done--pending--error))
repeats 2–3b under the same entry: `resends` journaled (the lost
`lro_token` cleared), C1, the call.

- **Order is the guarantee** (fixed in step 9): the intent is journaled
  *before* the transitional row, and the row is written *before* the entry is
  closed. A crash between intent and row leaves an entry without a row:
  nothing was sent. A closed entry never leaves a `creating` row tracking an
  object; the only `creating` row without an open entry is DBR's D3/D4 (no
  object), which recover removes. **◆** (proposal, review of 12-18) Once a
  create's `Done` is received, a failure before its row is written (a sink
  write refused, the row's data not computable) never closes the entry
  `failed`: the identifier is journaled in `outcome` and the entry stays
  open, so the next apply's recover records the object (`tainted` when no
  sink holds its generated secret).
- **Composites** run each step with the whole protocol (own entry `op: step`,
  C1/C4/C5) and write the row after each: `substeps[step] = done`, status
  `partial` until the last step; a failed step leaves `partial` with that
  step `failed`. A crash between steps resumes only the remaining ones.
- **Create-then-tag** types (no `tag_on_create`, [05](05-backend.md#applyrequest--done--pending--error)):
  a failed create call may have created the object before its tag call
  failed. Unless the error is `AlreadyExists`, the engine looks the object
  up (client token, natural key, derived identity) and, when found with no
  other owner's markers, keeps it in the row (`partial` with step `tags`
  `failed`, or `live` with the markers missing: the next plan reverts them).
  **◆** (simulation finding F5) The provider names the object in the error
  (`identifier`, [05](05-backend.md#applyrequest--done--pending--error)): it is
  kept without a lookup, and a retryable error has the next attempt tag it
  (an update) instead of creating again. Such a type with no client token,
  natural key or derived identity whose attempt may have made the object
  without naming it is not sent again: the entry stays open (outcome
  `possible_orphan`) for recover's orphan-suspect report (§ Recover).
  **◆** (simulation, plain mode, seed 40) An error naming the object counts
  for **every** type, `tag_on_create` ones included (a create that made its
  object, then failed: a plain provider's read-back after it): the row keeps
  the object the same way (a composite's `tags` step is not marked failed:
  the create carried the tags); an object named but not seen (a lagging
  read) leaves the entry open with its identifier for recover. Only the
  lookup without an identifier is for create-then-tag types.
- **Store consistency errors** (a conditional write fails despite the lease)
  and an expired lease ([04 § Time](04-state-store.md#time)) abort the run
  without closing its open entries: recover reconciles them from the cloud.
  **◆** (proposal, review of 12-18) The actions already running stop at
  their next cloud call (a poll, a composite step), their entries open too.

- An `If-Match` failure at step 4 means another writer touched the row
  despite the lease: abort the run (fencing should have prevented it; report
  as a store consistency error).
- On `failed`, the row keeps its previous `applied_*`; the error is in the
  journal and in `runs.summary`.
- `Pending` responses that carry an `identifier` are journaled with it
  (`update_journal(pending, lro_token, identifier)`), so recover can find the
  object by identifier even when the LRO token is useless.
- A sink write ([15 § Sinks](15-secrets.md#sinks)) is its own journal entry
  (`op: sink`, C1 after its intent) between steps 3 and 4. The written secret carries the pid and
  generation (SSM/Secrets Manager tags), so recover can tell a fresh value
  from an older one at the same path.

### Replace

A replace touches one row and two objects. The row keeps tracking the **old**
object until the new one is confirmed; `replacing` records the operation.

**Create-before-destroy** (`replacing.mode = cbd`):

```
R1. journal.append(create, replace={cbd, old_pid, generation+1});
    row.replacing = {cbd, generation+1, new_pid_expected?, run, seq}   (row stays live)
R2. backend.apply(create …)               ── C2/C3 as usual
R3. row: pid := new, generation += 1, applied_* := new,
         deposed += {old pid, …, status: live}, replacing := null
R4. journal.update(done)
    … dependents updated (◆ F16: a dependent replaced too, its old object deleted) …
R5. journal.append(delete, replace={cbd, old_pid}); deposed[old].status := deleting
R6. backend.apply(delete old)
R7. row: deposed -= old;  journal.update(done)
```

**Delete-before-replace** (`replacing.mode = dbr`):

```
D1. journal.append(delete, replace={dbr, old_pid, generation+1}); row.replacing = {dbr, …}
D2. backend.apply(delete old)
D3. row: pid := null, status := creating, generation += 1   (applied_* kept for the create)
D4. journal.update(done); then the normal create protocol (steps 1-5)
```

Recover rules specific to replace (on top of the table below):

- A `create` entry with `replace.old_pid`: the new object is the one carrying
  our markers at this address **whose pid is not `old_pid`** (or matching
  `new_pid_expected` / `client_token`). Found → finish R3. Not found →
  `abandoned`, `replacing := null`, the row still tracks the old object.
  Two candidates → `Ambiguous`: both are listed, nothing is changed, the
  stack is blocked until `bdz state` resolves it (never guessed).
- A `delete` entry with `replace` (R5 or D1): old object absent → finish (R7
  or D3); present → `abandoned`, `deposed[old].status := live` (R5) or
  `replacing := null` (D1).

## Recover

`bdz recover` (and every apply before starting, for the subtrees it locks)
processes journal entries not in a terminal status, oldest first:

| Entry state | Resolution |
|---|---|
| `intent`, op `create` | Find the resource: by `pid_expected` (derived identity), by journaled `identifier`, by ownership tags (`tags` strategy), by `client_token` (backend `identify`), by natural key. **◆** (proposal, review of 12-18) What is found must be proven ours: the journaled identifier, our markers, or — no markers to prove it (tagless, or a create-then-tag type), none of another owner — exactly what the entry sent; a namesake is not found. Found → treat as done, observe, write row — except when the type has a **generated secret** that cannot be read back and no sink holds it: then the row is `tainted` (replace needed). Not found → `abandoned`, row deleted (`delete_resource`) — **◆** (proposal, review of 12-18) except a recreate after a delete outside, whose `creating` row keeps the deleted object's pid and goes back to `live`, and a row with `deposed` objects, which becomes a tombstone keeping them for the next plan's deletes. Replace entries: [§ Replace](#replace). |
| `intent`, op `update`/`step` | Observe; if observed matches the intent's inputs on the covered paths → done; else `abandoned` (the next plan redoes it — steps are idempotent). **◆** (simulation finding F13) A secret or write-only value the intent changes cannot be observed: unless a poll of the journaled LRO token completed, the entry is `abandoned` (the next plan sends it again). |
| `intent`, op `delete` | Observe; absent → done (tombstone); present → `abandoned`, row back to `live` — **◆** to its status before the delete, journaled as `prior_status` in the intent (`tainted`, `partial` are kept; proposal, review of 12-18); a failed delete call does the same. |
| `pending` | `poll(lro_token)` and continue the normal protocol; if the token is rejected, fall back to the `intent` rules using the journaled `identifier`. **◆** (proposal, review of 12-18 follow-up) An empty `lro_token` (a re-send journaled, its answer not: `resends`) goes to the `intent` rules at once. |
| op `sink` | Read the sink's tags (`Extension.SecretMeta`, never the value): same pid and generation → done; older or absent → the value is lost: row `tainted`. |
| Transitional row, no open entry | `creating` (DBR after D3/D4: the old object deleted, the new one not created) → row removed, the next plan creates; `replacing` set → cleared; `deleting` or a `deposed` object `deleting` → observed: absent → gone, present → `live`. |
| op `move` (any non-terminal state), or a row found `moving` | Observe the object's markers; roll back or roll forward the two rows per [14 § Recover](14-stack-moves.md#recover). Takes the leases of both stacks (ordered). |
| **(PP2)** Any op on a **not-observable** type ([19](19-project-providers.md#not-observable-resources): no `read`, registry `observe.selectors: []`) | Nothing is read, nothing re-run. `create` / `update` (intent or pending) → `abandoned`, the row kept **`tainted`** with `taint_reason: action interrupted` (a create's transitional row takes the intent's inputs as `applied_inputs`: the cleanup's `prior`); the next plan shows a `replace` (reason `action interrupted`), delete first. `delete` → `abandoned`, the row (or deposed object) back to its prior status — unless the row shows the write after the delete call (its tombstone, DBR's D3 row, the deposed entry dropped): then done; the next plan deletes again (deletes MUST be idempotent). A `deleting` row without an open entry goes back to its prior status. |
| Non-idempotent create (**◆** or a tagless `client_token` one: the token is no recover clue) not found by any means — **◆** (simulation finding F5) the plan names such an open entry (outcome `possible_orphan`) a possible orphan | `abandoned` **plus an orphan-suspect report**: bulk-list the type in that account/region for objects without our markers created within the entry's time window (`observe` selector `unowned_since`, [05](05-backend.md#observerequests--stream-of-observation)), show them, never delete them automatically. |

Recover never calls `apply`: it only observes, polls, identifies, reads
sink tags and fixes state. It is a run of its own (`kind: recover`): it
closes the entries of the runs it recovers as that run (`update_journal(…,
writer_run)`, [04](04-state-store.md#operations)) and marks them
`interrupted`. It runs with the `observe`,
`state_write` **and** `secrets` phases ([10](10-credentials.md)): sink checks
and re-encryption when finishing a move need them.

Commands that meet a row in a non-terminal state (`creating`, `deleting`,
`moving`, `replacing` set) or an open journal entry:

- `plan` does not recover (it writes nothing): it plans those resources as
  blocked, lists them, and tells the user to run `bdz recover` (or apply,
  which recovers first). `--strict` fails.
- `apply` recovers the subtrees it locked before anything else; entries
  outside its leases block only the resources they concern.

## Rebuild

`bdz state rebuild [--stack S] [--dry-run]` reconstructs `resources` from the
cloud:

1. For each type in the stack's registries, bulk observe by
   the encoded stack marker (`tags` strategy), then walk `exclusive` collections of
   found parents, then resolve `natural_key` and `marker` types using the
   current IR (synth is required for those).
2. Recreate rows with `observed` filled and `applied_inputs` **unknown**:
   `applied_inputs = null`, `applied_hash = null`, `applied_unknown = true`
   (distinct from an empty map). The first plan after a rebuild therefore diffs
   desired vs observed only (two-way) and reports it.
3. Rows that exist in state but are not found: `state_only` types are kept;
   others are reported (`vanished`), not deleted, unless `--prune`.
4. `--dry-run` prints coverage per type: found, re-derived, not recoverable,
   conflicts (same address claimed by two cloud objects — never resolved
   automatically).

Details settled by the prototype (step 13, **(proposal)**,
[docs/plan/step13-rebuild.md](../../plan/step13-rebuild.md)):

- The store must carry the lost store's `store_id`: `bdz state init --store-id`
  ([04](04-state-store.md#operations)).
- An object's address comes from, in order: the IR address whose encoding
  equals its address marker; the type's `address_field` when it encodes to the
  marker; the marker itself when it is not a digest; else `?<digest>`. An
  `owned, address unknown` address is always `?h-<52 base32>`, a form the plan
  schema accepts so the plan can delete such rows.
- Children of an `exclusive` collection get the address of the IR node whose
  parent ref and natural key (normalized) match; without the IR, `?` + the
  digest of their pid; with the IR and no matching node, no row (the next plan
  reports the child as drift, [09](09-drift.md)).
- Natural-key lookups (IR only) accept an object carrying our markers for the
  address, or no markers at all for `natural_key` types; a `tags` type found
  without markers is not proven ours (reported, no row).
- **(proposal)** An object carrying our store and stack markers but no address
  marker (removed out of band; buldoz-aws nightly of 12-17: a VPC no sweep
  could delete) is ours and never silently dropped: a natural-key lookup (IR)
  that matches it places it at that address (the next plan restores the
  marker); otherwise it is rebuilt `owned, address unknown`, `?` + the digest
  of its pid.
- A pid already tracked by a live row of the stack keeps that row untouched
  (rebuild only fills what is missing); a `?<digest>` row is replaced when the
  object is now matched to an address.
- A row's `generation` is the one whose autoname equals the observed name, so
  autonames stay stable after a rebuild.
- Rows not found are confirmed by a read by identifier before being reported
  `vanished`; found that way, they are kept (their markers are missing: the
  next plan reverts them).
- ◆ **(proposal, correctness review 2026-12-18)** The rows are read and the
  cloud searched without a lease (a long search must not block applies);
  the writes, under the exclusive lease, are compare-and-sets on the row
  versions read before the search (absent: a create). A row an apply wrote
  in between is left as the apply wrote it and reported as a conflict
  (`reason: changed during rebuild`); a rerun decides again from it.

**◆ Proposal** — the owner sweep (step 1's bulk observe by marker) at the
scale of a cloud provider (~1,700 types for AWS; finding of the buldoz-aws
nightly: ~584 sequential listings, ~3 minutes, throttled):

- **Narrowed by the provider's tag index.** A backend with
  `capabilities.owned_types` ([05 § owned_types](05-backend.md#owned_typesstore_id-stack--types-complete_for))
  is asked once per backend instance which types hold objects with both
  markers; only those, and the types its answer is not complete for, are
  listed by owner. Without the capability, or when the call fails, every
  list-capable type is listed: same rows, more calls. A `Throttled` answer
  is retried. Setting `owner_index = false` skips the index.
- **Concurrent, within the executor's limits.** The listings run in
  parallel under the backend kind's in-flight cap (`max_inflight` from
  `describe`, lowered by the `max_inflight` setting) and the AIMD rate of the
  type's `observe` op family ([05 § Error taxonomy](05-backend.md#error-taxonomy)
  executor details); a `Throttled` listing lowers the rate and is listed
  again, up to `max_attempts` (default 8), then reported `partial` as before.
- **Same report.** Results are taken in (backend, type) order, so the rows,
  coverage, conflicts and `partial` entries are those of a sequential sweep.
  The report's `search` says how the sweep ran: per backend `owner_index`
  (`used`, `unsupported`, `disabled`, `failed` + `error`), `eligible` and
  `listed` types; `requests`, `throttled`, `retries`, `peak_inflight` per
  backend kind.
- Narrowing to the types the program or the prior state mention was
  rejected: rebuild exists to find what those no longer name (a resource
  removed from the program, a lost store).

What rebuild cannot restore and says so: `private` blobs, write-only applied
values (HMACs), `state_only` rows, tombstones (except `moved` ones, re-derived
from other stacks' rows, [14](14-stack-moves.md#rebuild)), and **(proposal)**
`exports`: never restored, even with the program (they are written by a
reviewed apply, [16](16-remote-values.md#b-exports-producer-side)); the
report lists the program's export changes and the next apply writes them.
Moving a stack's state between stores without the cloud: `bdz state copy`
([13](13-cli-config.md#commands)).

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
| D=· A≠· | | | removed from config | reset to registry default if declared; **◆** a top-level property covered by a composite step that declares a `reset` call → update: the step runs without it and the provider calls the reset ([02 § Composites](02-registry.md#composites); proposal, buldoz-aws#25 finding, 12-19); **◆** a key of a map the program still sends (an owned tag, a nested key) → update without it, which removes it (proposal, review of 12-18); else stop managing (drop from `A`) |
| path in `ignore_changes` | | | ignored | none (create still sends it) |
| `create_only` path in "update" | | | | replace |
| write-only path | compared as `HMAC(D)` vs `A` | | | update if different; never drift |
| sensitive path, at any depth | compared as `HMAC(D)` vs `A`; `O` never read (`A` stands in for it) | | | update if different; never drift. ◆ (review of 12-18, DX audit E1): a path below a top-level property is sensitive when `D` or `A` holds an `hmac`/`enc` marker there or the registry marks it; before, only top-level properties were, and an echoed secret in a map was a drift on every plan |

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
  required. In `mode: full` it upgrades rows decrypted and writes them
  sealed, like any engine write ([15](15-secrets.md#whole-state-encryption-mode-full)).
- The row schema an engine writes and the highest `state_version` its
  stores open are one number.
- ◆ **Row schema 2** (review of 12-18, DX audit E1): `observed` holds no
  plaintext where `applied_inputs` holds an HMAC, at any depth. The upgrade
  from 1 replaces each such value by the HMAC `applied_inputs` holds at that
  path (15 *echoed*; the upgrade has no key to hash it), and a list the
  provider returned in another order than it was sent by the list as sent
  (the next read refreshes it). Lazy: a row is read upgraded at once
  (`state show`, plans) and written upgraded with its next write; `bdz state
  migrate` rewrites every row now. An engine of row schema 1 refuses a store
  a version-2 engine wrote (it would cache those values in clear again).
  Rows rebuilt without their program, and registry marks below the top
  level, are not covered by the upgrade: the row's next write from a read
  (`bdz refresh`, an apply of it) rewrites them.
- ◆ **Layout versions are separate** (decided 12-23): a change of a
  backend's storage layout that leaves rows as they are never raises
  `state_version`, so a store of another backend stays readable by the
  previous engine. It raises that backend's `meta.layout_version` instead,
  which the backend's `open` checks: a layout newer than the code knows is
  refused (`VersionTooNew`, "layout_version N > supported M; upgrade
  Buldoz"). Upgrades are lazy and forward-only too. First one: S3 delta
  generations, layout 2 ([04](04-state-store.md#delta-generations)).
