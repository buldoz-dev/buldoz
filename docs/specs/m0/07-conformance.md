# 07 — Conformance suite

The list of behaviours every implementation must exhibit. Each test has an
ID that stays stable (tests may be added, never renumbered). The Python
prototype and the Rust engine run the same suite; store tests run against
every store; engine tests run against the fake backend. Real providers have
their own suites in their repositories (AWS on Floci: `buldoz-dev/buldoz-aws`,
which runs against a pinned engine commit and nightly against `main`); the
engine repository never depends on a provider.

Format: **ID — given / when / then**, kept to one line where possible.

## Fake backend

In-memory, deterministic, with a control API the tests use. It is a provider
process speaking the [wire protocol](05-backend.md#wire-protocol) —
tfplugin6 **and** the `buldoz.v1` extension — for the types in
[02 § M0 type set](02-registry.md#m0-type-set). Both engines (Python, Rust)
test against the same fake binary.

**The fake follows real providers.** When a real provider shows a behaviour the
engine must handle and the fake cannot produce (an error path, a consistency
or retry pattern, an odd response shape), the fake grows a control or a type
that reproduces it, with an engine test here; the provider's suite keeps the
real-world case. Engine regressions are then caught in this repository, before
any provider's nightly run. The provider-side finding names the engine test
it led to.

Control API (test-only, not part of the backend contract):

| Control | Effect |
|---|---|
| `mutate(pid, patch)` / `delete(pid)` / `create(type, props, tags)` | Out-of-band change (drift, other writer, foreign resources). |
| `fail(op, type?, address?, error, times=n, created?)` | Inject an error class from the taxonomy. ◆ `created` (create only): the object is made, then rolled back and the error returned, as 05 § apply asks of a provider whose new object failed (AWS: a Lambda function reaching `State: Failed`; EN-48). |
| `crash_at(point)` | Backend-side crash points only (C2: call received and performed, before answering; C3: `Pending` returned): the fake performs the call, then tells the harness to `SIGKILL` the engine before the response is read. Engine- and store-side points use [fault hooks](#fault-hooks). |
| `lose_response(op)` | Perform the call, then fail with `Transient` (C2). |
| `lag(type, reads=n, results?)` | Eventual consistency: the next *n* reads after a write return the old state / NotFound. `results`: the write's own result too, as a provider reading back from a stale replica (SQS attributes, KMS key state, M4 night of 12-16; EN-45). |
| `missing(type, property, step?, results=1, reads=0)` | ◆ Proposal: a replica that has not got `property`: the next *n* update results of `type` (of composite step `step`) lack it, then the next `reads` reads of that object (S3 lifecycle rules read none by the cors step's read-back, buldoz-aws nightly of 12-24; EN-58). |
| `propagation(type, property, seconds, error=Invalid)` | ◆ Proposal: a create of `type` whose `property` names an object (an identifier value or its `Arn`) created less than `seconds` ago fails with `error`, however often sent — an IAM role a Lambda function cannot assume yet (real AWS 12-19; EN-56). `seconds: null` clears. |
| `list_lag(type, lists=n, lookups=true)` | ◆ Proposal: a created or retagged object is missing from the next *n* searches (`list` by anything but identifiers, `find_by_token`) while reads see it — a tag index behind the object store (SQS `ListQueues`, M4 night of 12-16; EN-44, CF-02). `lookups=false`: a lookup by natural key sees it at once (SQS `GetQueueUrl`, night of 12-17; RB-15). |
| `respell(type, property, how)` | Reads return an equivalent value spelled the provider's way (case, CIDR, order, JSON spacing; RG-07), or (◆ proposal) `omit:<key>=<value>`: every nested `key` holding `value` left out (AWS Budgets' `ThresholdType: PERCENTAGE`; RG-10). |
| `throttle(family, rate)` | Return `Throttled` above a rate. |
| `lro(type, polls=n, ops?)` | Make operations Pending for *n* polls; ◆ `ops`: which of create/update/delete answer Pending (default: the registry's `lro`). |
| `lose_operation(op?, type?, error, outcome, anonymous?, times=n)` | ◆ Proposal: the next *n* long-running operations are lost — every poll of their token answers `error` (a provider restarted; Cloud Control's `FAILED` with a retryable `ErrorCode`). `outcome`: `completes` (the cloud finished it) or `fails` (it left nothing); `anonymous`: its `Pending` names no identifier (EN-51). |
| `owned_types(on, incomplete?)` | ◆ Proposal: serve the tag index of [05 § owned_types](05-backend.md#owned_typesstore_id-stack--types-complete_for) (`capabilities.owned_types`), leaving `incomplete` types out of its coverage. |
| `latency(op, seconds, times?)` / `inflight(reset?)` | Every call of `op` takes `seconds` (outside the cloud lock), only the next `times` calls when given; the most calls of each op in flight at once — what the cloud saw of the engine's concurrency. |
| `list_pages(pages, type?)` / `observe_progress(on)` | Listings (`by_owner`, `children_of`, `unowned_since`, `inventory`) answer in `pages` pages, all but the last empty (with `latency`: a long listing that keeps progressing); the provider declares `capabilities.observe_progress` (on by default; off: an older provider). [05 § observe](05-backend.md#observerequests--stream-of-observation), silence timeout; RB-17. |
| `profile(aws\|azure\|gcp)` | Tag/label rules and ownership codec of that provider (charset, length, key names, case), set per backend instance. |
| `extension(on\|off)` | `off`: the extension service answers `UNIMPLEMENTED`, the fake behaves as a plain Terraform provider (blocking apply, diagnostics-only errors, `ListResource` per a per-type switch). |
| `calls()` | Recorded call log (op, step, client_token, args digest, **principal and phase** of the credentials used, the `list` selector kind, `error` for refused calls), for assertions. |
| `kms_restrict(principal, stacks)` | KEK operations (`WrapKey`/`UnwrapKey`) by `principal` are refused (`Forbidden`) unless the encryption context's `stack` is in `stacks` (`null` clears); SC-10 (step 14). |
| `deny_credentials(principal)` / `expire_credentials(session, after=n)` | Refuse a principal (`Forbidden`); expire a credential session after *n* more calls (`Transient`/`ExpiredToken`, [10 § Expiry](10-credentials.md#expiry-during-long-runs)). Calls with another account's credentials than the instance's are refused (step 12). |

### Fault hooks

Crash points that happen inside the engine (C1, C4, C5, X1–X6, R1–R7, D1–D4,
between composite steps) or in the store cannot be triggered by the fake.
Every engine therefore honours, **only in test builds** (Python:
`BULDOZ_TEST_FAULTS=1`; Rust: the `fault-injection` cargo feature), the
environment variable:

```
BULDOZ_FAULT=<point>[@<n>][,<point>[@<n>]…]
  point = C1…C5 | X1…X6 | R1…R7 | D1…D4 | step:<name>      → SIGKILL self when reached (n-th time)
        | Y1                                                → `bdz state copy`: after a row written to the target (proposal)
        | K1…K8                                             → reconcile iteration points (17, M6)
        | store:renew_fail | store:pause=<seconds>         → lease renewals fail / the next store write is delayed
        | store:412@<n>                                     → the n-th conditional write fails as if concurrent
        | pause:<point>=<seconds>                           → sleep at a crash point instead of dying (MV-06) (proposal)
```

The engine kills itself with `SIGKILL` (no `finally`, no flush), exactly like
a real crash. Production builds ignore the variable.

Where each point fires (the Python engine: `buldoz_engine/faults.py`):
`C1` after the intent and the transitional row, before the call; `C4` after
the provider answered, before the row write; `C5` after the row write, before
the entry is closed — for every journaled mutation (create, update, each
composite step, delete, a sink's intent for `C1`); `Rk`/`Dk`/`Xk` right after
step k of [03 § Replace](03-state.md#replace) / [14 § Move protocol](14-stack-moves.md#move-protocol),
with `R3`, `R7`, `D3` between their row write and the journal close and
`R4`, `D4`, `X6` after it; `step:<name>` once step `<name>` is complete (row
written, entry closed). `@n` counts hits of that point in the run. `K1`…`K8`: after
each transition of the reconcile iteration ([17 § The reconcile iteration](17-reconciler.md#the-reconcile-iteration)).

The crash tests run the engine as its own process (`python -m
buldoz_engine run|recover --job <job.json>`, `conformance/adapter.py`
`engine_process`), give each crashed run a short lease TTL so recover takes
it over quickly, and synchronize only on process exit or the fake's
held-response events.

### Plain-provider mode

The whole suite also runs with `extension(off)`. Tests then pass unchanged,
except those listed in [WP](#wp-wire-protocol) as degraded, whose
expected outcome in that mode is stated there. This exercises the tfplugin6
fallback from M1, long before a real Terraform provider is plugged in.
Switch: `BULDOZ_TEST_EXTENSION=off` (the fake daemon starts with its
extension off and the engine finds the fake's plain-provider overlay);
extension-only tests are skipped with their reason from
`conformance/plain_skips.py` (step 17).

## A. IR (`IR-`)

| ID | Test |
|---|---|
| IR-01 | Every example in `01-ir.md` validates against `ir.schema.json`; an unknown major version is refused; a newer minor has its unknown fields dropped before validation; an integer outside ±(2^53−1) is refused. Cases: `conformance/fixtures/ir/cases.json` (JSON Patch on base documents, expected diagnostic codes). |
| IR-02 | Duplicate address → graph error naming both origins. |
| IR-03 | Ref to a missing address → error with the property path. |
| IR-04 | Cycle through refs, through `depends_on`, through a CEL `env` → error listing the cycle. |
| IR-05 | A string containing the token sentinel anywhere (nested, in a map key, in an interp part) → mangled-token error. |
| IR-06 | Address grammar: 256 chars accepted, 257 rejected; `[`, space, leading `_`, empty key rejected; uppercase, `.` and digits accepted ([12 § A2](12-frontend.md#a2-addresses)); a stack containing `/` rejected. No backend codec limit is applied at this layer. |
| IR-07 | Literal map containing `$t` must be wrapped in `lit`; unwrapped → shape error. |
| IR-08 | Semantic hash ignores `program`, `diagnostics`, `origin`, key order; changes with any property. |
| IR-09 | Alias equal to a live address, or the same (stack, address) claimed by two nodes → error. AliasRef with `stack` accepted; `stack` equal to the IR's stack ≡ omitted. |
| IR-10 | Backend kind ≠ type namespace → error. |
| IR-11 | Unversioned type ref is pinned at resolve; plan output shows the pinned form. |
| IR-12 | `moved_out` entry also declared as a node, or with `to_stack` = own stack → error. |

## B. Synth (`SY-`)

| ID | Test |
|---|---|
| SY-01 | Same sources + lock + hello + same answers to `stack_read`/`known` → byte-identical IR across 10 runs and two machines (CI). |
| SY-02 | Network access from user code → blocked with a message naming `lookup`. |
| SY-03 | Subprocess, `os.system`, fork → blocked. |
| SY-04 | File write outside the run temp dir → blocked; inside → allowed. |
| SY-05 | Lookup miss in strict mode → `LockMiss`, synth fails with the call's origin, lock file unchanged. |
| SY-06 | Lookup miss in resolve mode → entry written, second run is a hit with no backend call. |
| SY-07 | Secret lookup returns a handle; the value never appears in IR, lock file, logs, or state. |
| SY-08 | User data source runs in a worker (its own network call succeeds) and its result is locked; editing its module invalidates the entry. |
| SY-09 | Program exits 0 without `emit` → error; exceeding wall-clock limit → killed, error. |
| SY-10 | `lock_hash` covers only consumed entries (adding an unrelated entry does not change it). |

## B′. Front-end (`FE-`) — [12](12-frontend.md)

| ID | Test |
|---|---|
| FE-01 | The program in 12 § B1 synthesizes to the expected IR (golden file), including the autoname and the traced `apply`. |
| FE-02 | f-string, `str()`, `.format`, `%`, `Output.concat`, `Output.format`, `Output.json_dumps` with an `Output` → `interp`; a string that is exactly one token → bare `ref`. ◆ `Output.json_dumps` over an unknown value: the part is a `cel` JSON-encoding it at apply (env `v` the ref), between text parts (EN-49). |
| FE-03 | `.upper()`, slicing, `encode('ascii','ignore')` on a tokenized string → mangled-token error with property path and origin. |
| FE-04 | Token in a map key, a name, a key, a component name → error at the call. |
| FE-05 | `bool`/`==`/`int`/`len`/iteration on an unknown `Output` → `UnknownAtSynth` with origin; on a known one → works. |
| FE-06 | Unknown kwarg → error with suggestion, including a Pulumi-classic name (`bucket` → `bucket_name`); missing required → error; literal enum violation → error; tokenized string skips length checks. |
| FE-07 | Origin points at the user's line through two levels of helper functions and a component (`stack` filled). |
| FE-08 | Same program with resources declared in a different order → identical IR. |
| FE-09 | Setting a `buldoz:` tag → error; provider `default_tags` merged, resource tags win, final tags explicit in IR. |
| FE-10 | Two providers of one kind, no default provider config, and a resource without `provider=` → error; with `aws:region` + `aws:account` config → default provider used. |
| FE-11 | Importing one service module loads only that service's registry entries. |
| FE-12 | `testing.synth` returns the IR without an engine; lock-file miss fails; `known={…}` drives `apply`. |
| FE-13 | `apply` on a value known at plan (existing row, derived ARN, autoname) runs the function for real → literal in the IR + a `known_reads` entry. |
| FE-14 | `apply` on an unknown value (new resource's provider-assigned ID) building a JSON policy → `interp`; inspecting it (`split`) → error naming `cel()` and the two-apply way out. |
| FE-15 | Plan where a `known_reads` value is changed by the same plan (attribute updated, resource replaced) → plan error naming the `apply` origin. |
| FE-16 | Autoname: omitted name → `autoname` in IR; resolved at plan to `prefix-<7 chars>` within the type's charset and length (prefix truncated, never the suffix); same store/stack/address → same name; replace → new generation, new name, create-before-destroy succeeds; alias move keeps the applied name. |
| FE-17 | `ResourceOptions` → IR mapping, one assertion per row of 12 § A6, including `delete_before_replace`, `replace_on_changes`, `custom_timeouts` (Go durations → ISO 8601), `import_`, `additional_secret_outputs`. |
| FE-18 | Unsupported Pulumi features (`transformations`, `deleted_with`, `version=`, provider credential arguments) → error with the hint of 12 § B9; a `pulumi.dynamic`-style dynamic provider (`from buldoz import dynamic`, a `dynamic.ResourceProvider` subclass) → `fe.unsupported` naming **project providers** ([19](19-project-providers.md)) and `buldoz.command.Command` as the Buldoz way (PP4). |
| FE-19 | `ComponentResource` with `parent=self` → child addresses prefixed by the component name; `register_outputs` accepted; `group()` sugar gives the same addresses. ◆ **(12-28)** A component's `key` gives the segment `name:key` (`component-key`); a component in `depends_on` stands for every resource under it, nested and later ones included, and one the dependent is declared in is `fe.invalid_option` (`component-depends-on`, `err-depends-on-own-component`); `provider_for(ns)` / `default_provider(ns)` give the provider children get (`component-provider`). |
| FE-20 | `Config().require/get/require_secret`, `get_stack()`, `get_project()`, `StackReference().get_output()` (known `Output`, `.apply` runs immediately) and `.get_output_details().value` (literal). |
| FE-21 | Default replacement order: create-before-destroy for provider-assigned/autonamed identity, delete-before-replace for a literal natural-key name; `create_before_destroy=True` with a literal natural key → planner error. |
| FE-22 | ◆ **Language-neutral cases** ([12 § A8](12-frontend.md#a8-language-neutral-cases)): every case of `conformance/fixtures/frontend-cases` is well formed (keys, codes of 12 § A7 or 06), its expected IR validates (01) with the roots of the bundles it lists (the fake's; the engine's built-in `buldoz` for a case calling built-ins; `cmd`, the `buldoz:command` built-in's bundle under `_registries/cmd`, marked `"builtin": "command"` in hello, for the `command-*` cases), and its JSON is written sorted with a 2-space indent. Each front-end runs its program for every case and gets the expected IR (semantically: no `program`, `diagnostics`, origins — nodes' and function calls') or the expected error code, with the origin in the entry for user errors, and byte-identical IRs across `repeat` runs; a case it cannot express is a listed skip with the reason. Here (`conformance/frontend/test_cases.py`): the pinned buldoz-python's programs through this engine's real synth host. buldoz-python runs them in process (`conformance/test_frontend_cases.py`), buldoz-javascript in the Deno sandbox (`tests/cases_test.ts`). The FE-02 … FE-20 rows above are covered by these cases where the behaviour is the same in every language; each front-end keeps its language-specific tests (Python's `%`/`.format`, JavaScript's Proxy lifting…). |
| FE-23 | ◆ Deno runtime (06 § Process model, Deno; `conformance/frontend/test_deno.py`): with a stand-in `deno`, the engine's command line carries the sandbox flags (no network, processes, FFI, system; reads of root, temp dir, bundles and the input pipe; writes of the temp dir and the output pipe; the synth variables only), `--preload @buldoz-dev/buldoz/synth` and the entry last; the environment holds no secret or `PYTHON*` variable; the channel is two pipes; an error record's `code` reaches the logs; a missing `deno` is `RuntimeNotFound`; a path with a comma is refused; `[project] runtime = "deno"` defaults the entry to `main.ts` and refuses a `.py` entry. With a real Deno and a buldoz-javascript checkout, its programs for the cases of FE-22 pass through the real host (skipped otherwise). |
| FE-24 | ◆ **(12-19)** Compound properties (12 § A9), language-neutral cases `compound-*` and `err-compound-*`: `set_<prop>` gives the IR of the same constructor argument; `add_<item>` appends after the constructor's items in call order, also from a function and a component given the resource; the naming overlay's names (`set_public_access_block`, `add_lifecycle_rule`) and the derived ones (`add_cors_rule`, `add_label`); a required list with an `add_` method is checked when synth ends; a handle's values are refs into the parent's property path, usable in another resource; `set_` twice or after the constructor argument → `fe.already_set`; a handle where a resource is expected → `fe.not_a_resource`; a `set_`/`add_` after an `apply` read the path → `fe.changed_after_read`. |

## C. State store (`ST-`) — run against SQLite and S3 (S3 via MinIO or Floci S3)

| ID | Test |
|---|---|
| ST-01 | `init` creates `meta` with a fresh `store_id`; `open` keeps it; `open` on an empty store fails (`NotFound`) unless the test-only `auto_init` is set; `init` on an initialized store → `Conflict`. |
| ST-02 | `put_resource` with stale `expected_version` → `Conflict`; row unchanged. |
| ST-03 | Create-only semantics: two concurrent creates of the same row → exactly one succeeds. |
| ST-04 | Concurrent writers on distinct rows (S3: of the same shard) → all succeed after generation retries, no lost update. |
| ST-05 | `find_by_pid` returns every row with the pid across stacks; two live rows with one pid (written directly through the harness) → `verify` reports `Corrupt`; a `moving` row and its move destination → not reported. |
| ST-06 | Journal: `(run_id, seq)` reuse → `Conflict`; backward status transition → `IllegalTransition`; append or update on an `interrupted` run → `LeaseLost`, unless `update_journal` names a live `writer_run` (recover closing the entries of the run it interrupted). |
| ST-07 | `open_journal` returns only non-terminal entries, oldest run first. |
| ST-08 | Lease overlap: `net` vs `net/vpc` conflict; `net` vs `network` don't; two shared leases coexist; shared vs exclusive conflict. |
| ST-09 | Lease expiry judged with store time: a new holder takes over with the next `fence_counter` value, raises the fence floors; the old holder's next row write → `LeaseLost`, even with a client clock skewed ±10 min. |
| ST-10 | Paused holder (`store:pause`, resume after takeover) cannot write a row (fence floor, even holding a pre-takeover ETag) nor append a journal entry (run marked `interrupted`). |
| ST-11 | Durability: kill the process right after a successful `put_resource`; reopen; row present. |
| ST-12 | A store whose `meta.state_version` is newer than the implementation supports → `open` fails `VersionTooNew`. ◆ **(12-23)** S3: so does a `meta.layout_version` newer than the implementation's S3 layout ([04 § Delta generations](04-state-store.md#delta-generations)); a new S3 store starts at layout 2. Row-level lazy upgrade (`row_schema` older → upgraded on read, rewritten only on next write) is MG-01, step 14. |
| ST-13 | S3 history: the last `history_generations` shard generations stay readable, and every generation from the snapshot the newest folds onto ([04 § Delta generations](04-state-store.md#delta-generations)); older ones are deleted; a reader racing a deletion re-lists and succeeds, and never sees a version going back. |
| ST-14 | Tombstones are listed only with `include_gone`, and purged after retention. |
| ST-15 | 50 concurrent `acquire` of overlapping subtrees (`""`, `net`, `net/vpc`) on S3 → never two overlapping exclusive leases granted; `fence_counter` strictly increasing; releasing never resets it. |
| ST-16 | Fences compare across subtrees: a write at address `a` with fence `f` is rejected iff a newer exclusive acquisition covers `a`. A stale `""` holder (fence 3) whose stack later saw `net/vpc` acquired (fence 4) can still write `other/x` but gets `LeaseLost` under `net/vpc`. |
| ST-17 | Every operation of [04](04-state-store.md#operations) is reachable through `bdz internal store-rpc`; ST-01…ST-18, ST-22 and ST-23 use nothing else (ST-19…ST-21 drive `bdz state copy`). |
| ST-18 | **(proposal)** A create with `versions: [rv, cv]` keeps them (the next write gives `rv+1`, `cv+1`); `versions` on an update, or `cv > rv` → `BadRequest`. An export set created with `version: n` reads back at `n`, the next write is `n+1`; `version` with `expected_version` set → `BadRequest`. |
| ST-19 | **(proposal)** `bdz state copy --to` SQLite → SQLite (target not initialised), SQLite → S3 (target initialised with the same `--store-id`), S3 → SQLite, `--all` and one stack: every row (tombstones included) with its `row_version`/`content_version`, the export set with its version, the readers entries, the store id and the keys arrive unchanged; the source is unchanged; the copy plans no change, decrypts a generated secret, and applies a plan file made against the source. |
| ST-20 | **(proposal)** Refusals, nothing written to the target: target with another store id; target holding rows (same id); `--to` = the source; unknown stack; a live lease on a copied stack (exit 5); an open journal entry (message: `bdz recover -s <stack>` first). |
| ST-21 | **(proposal)** Crash point `Y1` (after the 2nd copied row): the target holds 2 rows and `meta.copy.status = in_progress`; `plan`, `state list`, the engine API and a new copy refuse it; the source is unchanged and applies once the dead copy's lease expires; after deleting the target a new copy succeeds. |
| ST-22 | **◆ Proposal (M6.1)** Documents: a create on an existing key and a write with an old version → `Conflict`; `list_docs` is segment-wise (`reconcile/app` does not list `reconcile/application/…`); a deleted document is `NotFound`, absent from listings, and can be created again; an invalid key → `BadRequest`; documents are not stacks. |
| ST-23 | ◆ **(12-22)** S3 delta generations ([04 § Delta generations](04-state-store.md#delta-generations)), store initialised with `shards: 1, snapshot_every: 2`: 4 processes create, update and delete rows of the one shard concurrently (so writes race compactions); every process and a fresh one list and get exactly what was written, versions included, and a deleted row is `NotFound`. SQLite ignores the layout settings and gives the same answers. Fold, compaction (K and B), GC never deleting what the newest folds onto, a crash after the K-th delta and before a compaction, both orders of a delta racing a snapshot, and an old-layout shard (no `layout_version`) read then raised to layout 2 by its first delta (`state_version` untouched), a newer layout refused at `open` and before a delta, are store unit tests (`packages/buldoz-store/tests/test_s3_delta.py`): they need fault injection store-rpc does not offer. |

## D. Engine with the fake backend (`EN-`)

### Plan & diff

| ID | Test |
|---|---|
| EN-01 | Empty state + IR of each fake type → plan creates all, in dependency order. Apply → state rows `live`, ownership tags present, second plan empty. |
| EN-02 | Each row of the three-way table in [03](03-state.md#three-way-diff) has one test (in sync, config change, drift, converged outside, change + drift, owned by others, removed from config (with a default, with a composite step's `reset` on `fake:Composite`.Encryption, without either), ignore_changes, create-only → replace, write-only on `fake:Secretive`). |
| EN-03 | Derived identity: plan shows the concrete pid/ARN of a `fake:Named` and of a ref to it. |
| EN-04 | `replace_on` value change → replace; `create_before_destroy` respected; CBD on a non-coexisting natural key → planner error. |
| EN-05 | `protect` blocks delete and replace at plan time. |
| EN-06 | Resource removed from IR → deleted after its dependents, using `deps` from state (IR no longer has the edges). |
| EN-07 | `retain_on_delete` → release: ownership tags removed, tombstone `released`, object still in the fake. |
| EN-08 | Tags: user tags not in `owned_tags` (added out of band) survive every apply. |

### Ownership & collections

| ID | Test |
|---|---|
| EN-10 | Exclusive collection: an extra `fake:Rule` added out of band under an owned `fake:Parent` → planned `delete` (reason drift) by default; `--strict` fails. |
| EN-11 | Additive collection: extra `fake:Member` → never touched. |
| EN-12 | Object with our stack but another `store_id` → treated as foreign; create of same natural key → `AlreadyExists` → fail with adopt hint. |
| EN-13 | `adopt` with `if_missing: fail` / `create`; adopt of an object owned by another stack without `takeover` → error; with → journaled takeover. |
| EN-14 | Alias move within a stack: row moved through the move protocol of [14](14-stack-moves.md), address marker updated, no delete/create calls. |
| EN-15 | Codec: with the fake on profile `aws`/`azure`/`gcp`, the same IR (nested addresses with `:` keys, one address > 63 chars) applies, plans empty on re-run, and markers are verbatim on `aws`/`azure`, digests on `gcp`. |
| EN-16 | Codec: an address that fits verbatim on one profile and not on another never produces two encodings on the same backend (`encode` is deterministic per backend). |
| EN-43 | **(proposal)** Ownership tags in the `map` format (`fake:Tagged` rebuilt with `Tags` as `{k: v}`): tags on create, empty plan, foreign tag kept, removed marker restored, user tag changed through the separate tag API, `rebuild` from the markers, destroy. |

### Write protocol & crashes

| ID | Test |
|---|---|
| EN-20 | For each crash point C1–C5 × op {create, update, delete} × identity {tag on create: `fake:Tagged`, natural key: `fake:Named`, client token: `fake:Opaque`, no idempotency: `fake:TaggedLate`}: crash, run `recover`, then plan → **no duplicate object, no lost object, plan converges to empty after one apply**. Not meaningful, with the test that covers them: C3 on types that answer `Done` (EN-24/25 on `fake:Slow`); C2 on the create of `fake:TaggedLate` (no idempotency, no markers yet: EN-21). |
| EN-21 | C2 on `fake:TaggedLate` (create done, tag call not): recover abandons the entry and reports the untagged object as an orphan suspect; never deletes it. |
| EN-22 | Composite: crash between steps 2 and 3 → row `partial`; next apply runs only steps 3.. (call log shows no repeat of 1–2). |
| EN-23 | Composite: step 2 fails `Invalid` → row `partial`, step 2 `failed`, dependents of the resource blocked, independent resources applied. Also when the failing call is the tag call a create-then-tag provider makes inside `create`: the object is kept in the row (`partial`, step `tags` `failed`), never leaked. |
| EN-24 | LRO: crash at C3 (token not journaled) on `fake:Slow` with `Pending.identifier` set → recover finds it by identifier; without identifier → by ownership tags. |
| EN-25 | LRO resumed after restart from the journaled `lro_token`, no second create call. |
| EN-26 | Lease lost mid-apply (renew failure injected) → no further backend calls after the expiry instant. |
| EN-27 | Recover never calls `apply` (call log). |
| EN-28 | Replace × crash at each of R1–R7 (CBD) and D1–D4 (DBR) × {provider-assigned, autonamed} → `recover` → the row tracks exactly one live object, deposed list correct, no object leaked or deleted twice; two candidate new objects → `Ambiguous`, nothing changed. |
| EN-29 | Generated secret without sink, crash at C4 → recover marks the row `tainted`; with a sink holding the new generation → `live`; sink holding an older generation → `tainted`. |
| EN-35 | `plan` meeting a `creating`/`moving` row or an open journal entry → those resources blocked and listed, nothing written; `--strict` fails. |
| EN-36 | `protect` added with no other change → a state-only `record` (reason `lifecycle change`, diff class `lifecycle`), no cloud call, row `lifecycle.protect` true; the resource then removed from the program → `plan.protected`, not a delete. Removing `protect` is recorded the same way. **(proposal)** |
| EN-37 | `retain_on_delete` added with no other change → `record`; then removed from the program → `release`, no delete call. **(proposal)** |
| EN-38 | A `depends_on` edge added with no other change → `record` updating the row's `deps`; both resources then removed → the dependency's delete runs after the dependent's. A lifecycle `record` is never a `--strict` finding; it applies from a plan file (PL). **(proposal)** |
| EN-39 | `lifecycle.timeouts.delete` changed with no other change → lifecycle `record` (diff path `["lifecycle","timeouts","delete"]`); the resource then removed from the program → its delete (a `fake:Slow` LRO that never ends) fails at that deadline, taken from the row (the plan has no node for it). **(proposal)** |

### Errors & executor

| ID | Test |
|---|---|
| EN-30 | One test per error class, asserting the reaction in the [taxonomy table](05-backend.md#error-taxonomy), including retry count, same `client_token` on retries, and blocked-dependents behaviour. |
| EN-31 | `Throttled` at a fixed rate → executor converges to that rate (AIMD), run completes, no call exceeds `max_inflight`. |
| EN-32 | `lag` (eventual consistency): create then dependent's create referencing it gets `NotFound`/`Invalid` once → retried as transient only for registry-declared consistency-sensitive pairs. Retries for the pair's whole `for` window (backoff capped by `consistency_cap`, 5 s), not `max_attempts`. |
| EN-56 | **(proposal, real AWS 12-19)** A consistency pair across runs: `fake:Parent` created by a run, then (next run, at once) `fake:Rule` referencing it refused while the parent is under 4 s old (`propagation`) → retried until made, one object, next plan empty (the parent's row's `applied_at` opens the window, [05 § Executor details](05-backend.md#error-taxonomy)). Counter-cases (window shortened by a project layer): a parent written longer ago than the window (1 s) → one create call, failed; a `propagation` outlasting the window (6 s) → retried, then failed with the provider's error once the window ends. |
| EN-33 | `PreconditionFailed`: out-of-band change injected **after** apply's observation check and before the call → resource stopped with "changed during apply", rest of the run continues (a change before the check is PL-04). |
| EN-34 | `NotFound` on update (deleted outside) → resource reported, not recreated in the same run. |
| EN-44 | **(proposal)** Lists lagging behind creates (`list_lag`), on a type declaring `observe.lag` ([02 § observe](02-registry.md)): a lost create response on a type found by searches only (`fake:Named`) → the executor asks `identify(recover)` again until the object shows (no second create, `identified_existing` 1, plan empty); C3 on a create found by tags and token only (`fake:Slow`) → recover asks again until found (`done`, one object). Counter-cases without the declaration: the executor fails the create as `AlreadyExists` (its own object read as foreign), recover abandons the entry. |
| EN-45 | **(proposal)** A write read back stale (`lag(results=true)`), on a type declaring `observe.lag`: no perpetual-diff suspect, the row's observation is the fresh value (re-read within the window), next plan empty. Counter-case without the declaration: the suspect is reported, the next plan (reading the caught-up cloud) is still empty. ◆ A normalizer gap on the declaring type (`respell`: the value changed, spelled another way) is reported at once: no lag wait (review of 12-17). |
| EN-46 | **(proposal)** An `Apply` slower than the ordinary call timeout (`latency`): with the default deadline it is waited for (no error, no identify); with `timeouts.create` shorter than the call, the RPC deadline passes first → outcome unknown → `identify(recover)` finds the object the provider created, the row tracks it, no open entry, plan empty ([05 § apply](05-backend.md#applyrequest--done--pending--error), Deadline). |
| EN-47 | **(proposal)** Lost create answer (`lose_response`) on a tagless `natural_key` type (`fake:Rule`): the retry identifies the object equal to what was sent → ours (`identified_existing` 1, plan empty). Counter-case: the same object made out of band before the first attempt → `AlreadyExists` with the adopt hint ([05 § Executor details](05-backend.md#error-taxonomy)). |
| EN-48 | **(proposal)** A create that fails after making the object (`fail(created=true)`, `Invalid`) on a consistency pair (`fake:Rule` right after its parent): the provider rolled the object back, the retry creates it again → one object, the row tracks it, plan empty. Never the failed object adopted. `fail(created=true)` with `OperationInProgress` (the provider stopped waiting, the object kept) and `max_attempts` 1 → the executor looks for the object and records it, one create call ([05 § apply](05-backend.md#applyrequest--done--pending--error), Definite errors). |
| EN-49 | **(proposal)** `Output.json_dumps({"arn": src.arn, "n": 1})` with `src` created in the same run: the plan keeps the `cel` part over the unknown ARN ([08 § Unknowns](08-plan.md#unknowns)), the executor evaluates it at apply → the fake cloud holds valid JSON with the ARN, the row the same text, next plan empty; through a plan file too (`plan_cel`, valid against plan.schema.json). |
| EN-50 | **(proposal)** `f"enabled={enabled}"` with a boolean known only at apply (a `cel` over an ARN made in the run): the cloud and the row hold `enabled=true`, the text the plan writes once the value is known ([01](01-ir.md) `interp`), next plan empty. |
| EN-51 | **(proposal, review of 12-18 follow-up)** A lost long-running operation (`lose_operation`, its token answering `Transient` once the poll's retries are spent; [05 § poll](05-backend.md#polllro_token-deadline--done--pending--error)): a create without identifier that left nothing is sent again with a new client token, journaled in `resends` before the call (one object); one that went on is found by its markers and not sent again (one object, one create call); one whose `Pending` named the object is read, never sent again — absent, the entry stays open and recover concludes; a tagless client-token type without identifier is not sent again; re-sends stop at `max_attempts`; a lost update and a lost delete are sent again. Crash: C1 before the re-send → recover abandons without polling the lost token; C2 on the re-sent operation's poll → recover resumes its token, no third create. |
| EN-52 | **(proposal, simulation finding F5)** `fake:TaggedLate` (create then tag, no client token, natural key or derived identity): its tag call failing after the create (`fail(tag)`) → the provider's error names the object (`identifier`), kept: a definite class → row `live` without markers, written by the next apply; a retryable one → tagged by the next attempt in the same run; one create call, one object. A create that made the object then answered `Transient` (`fail(create, created=true)`) → not sent again, entry open (`possible_orphan`, named in the plan's `blocked`), the next apply's recover reports the object as an orphan suspect (never deletes it), then creates. |
| EN-53 | **(proposal, simulation finding F8)** A foreign tag added out of band on a `fake:Composite`, then the program's tags changed: the `tags` step (put-style) keeps the foreign tag, removes the owned key the program dropped, writes the new one (`Prior.owned_tags`). |
| EN-54 | **(proposal, 2026-12-18)** The engine hands each provider its bundle ([05 § describe](05-backend.md#describe--description)): a project layer on fake:Tagged, no provider setting → `apply` finishes, next plan empty; a plan file of it applies with the entries it embeds (no bundle on disk). A provider reporting another `registry_entry_hash` than the engine's entry for a type the run uses (the fake set explicitly to the unlayered bundle, which wins): `plan` and `apply` refused ("provider fake serves registry entry … for fake:Tagged, the plan uses …"), no cloud call, no row; a type of the stack's rows only (its delete planned) counts; a type the run does not use may differ; the plan file's apply and a rebuild (every type of its bundles): refused, no call. |

### Observation

| ID | Test |
|---|---|
| EN-40 | Refresh of N resources of one type = one bulk `observe` (call count independent of N). |
| EN-41 | Fresh rows (within threshold) are not observed; stale ones are; `events` invalidation forces a read. |
| EN-42 | `Partial` observation (one page fails) → no resource is concluded absent from that selector. |
| EN-55 | **(proposal, real AWS 12-18)** A read answered `Transient` once (or an owner listing `Throttled` once) is read again ([05 § observe](05-backend.md#observerequests--stream-of-observation) ◆): the plan is complete and `--strict` plans. `Throttled` past `max_attempts` → incomplete, `--strict` refuses naming the read (`fake:Single by_ids: Throttled ThrottlingException after 3 attempts`), the plan's warning says the same. A `by_ids` read of N objects with one failing → N + 1 reads: only the failed item and those the provider left unanswered are read again. ◆ (real AWS 12-28) A read left `Throttled` without `retry_after` pauses on the throttle scale (0.25 s · 2^attempt, capped at 4 s), any other on the executor's (0.05 s, 2 s); `retry_after` wins (unit side: `test_observe_retry.py`). |
| EN-57 | **(proposal, real AWS 12-19)** The lag of a type (`observe.lag`) honoured by the next run's observe ([09 § Freshness](09-drift.md#freshness); `conformance/engine/test_lag.py`): an update read back current, then `lag(reads=n)` stale for the next run (old `Size`, `Labels` absent) → within `applied_at` + lag the run reads the object again by identifier until it agrees: no action, no update sent, exactly the reads the lag needs; same for a plan, for a create read `NotFound` (no second create) and for `bdz refresh` (the row keeps the agreeing read). Counter-cases: the same stale read once the window has closed, or without the declaration → `revert`, no read again; a change made out of band within the window → read again until the window closes, then `revert`; a read that agrees → no read again. |
| EN-58 | **(proposal, real AWS 12-24)** On a composite type whose reads lag (`observe.lag`), a step's read-back answers for the properties its step covers and those no step covers; a property another step covers keeps the read-back of that step (run earlier in the action) or the observation the action started from (`conformance/engine/test_lag.py`). `fake:Composite` updated in two steps (`encryption`, then `config`) whose `config` result lacks `Encryption` (`missing(step=config, reads=n)`): no perpetual-diff suspect, the row's observation holds the `Encryption` sent, and the next run, reading `Encryption` absent within the window, reads again until it agrees: no action. Counter-case without the declaration: the suspect is reported, the row's observation lacks `Encryption` and the next plan reverts it. |

### Plan artifact & apply ([08](08-plan.md))

| ID | Test |
|---|---|
| PL-01 | Plan → apply from the artifact in a fresh process with no program, lock file or overlays on disk → same result as in-process apply. |
| PL-02 | Tampered artifact (one byte) → hash mismatch, no call. `--expect-hash` mismatch → refused. |
| PL-03 | Any row changed between plan and apply (even one the plan would not touch) → abort before the first cloud call, listing the rows. |
| PL-04 | Out-of-band change to one resource between plan and apply → that action `stale`, dependents `blocked`, independent actions done. |
| PL-05 | Secret value changed between plan and apply → actions using it stopped; value never logged. |
| PL-06 | Same plan applied twice → second refused "already applied". |
| PL-07 | Replace of a dependency with provider-assigned ID → dependent with that ID in a create-only path is planned `replace` (`certain: true`), not "may replace". |
| PL-08 | `certain: false` unknown resolving to the same value → action narrowed to noop, reported. |
| PL-09 | Fake provider-computed attribute resolving to a value that requires replace, envelope = update → action `exceeded`, dependents blocked, run `failed` with "re-plan needed"; no replace call made. The planner raises such an envelope to `replace`, so the test narrows it in the artifact by hand (the guard must not trust the planner); with the honest `replace` envelope the action is `exceeded` too (08 § Envelope rule). |
| PL-10 | Possible replace (envelope) of a `protect`ed resource → plan error. |
| PL-11 | CBD replace: crash after `replace.create` → row has new pid + one `deposed`; next plan deletes the deposed object only. |
| PL-12 | No secret plaintext anywhere in the artifact (grep). |
| PL-13 | Apply with the registry bundle and overlays deleted from disk and cache → succeeds from the entries embedded in the plan; a tampered embedded entry → refused. |
| PL-14 | Provider binary replaced between plan and apply (different hash) → refused before any call. |
| PL-15 | `bdz refresh` between plan and apply → plan not stale (`content_version` unchanged); an observation that actually changed is caught by the observation check. (Until `bdz refresh`, step 11, the test writes the observation-only row itself.) |
| PL-16 | **(proposal, simulation finding F6)** A `fake:Parent` removed from the program with its `fake:Rule` child (`retain_on_delete`), or a `fake:Additive` with its `fake:Member` → `plan.retained_child` naming both; the child observed absent, or the parent retained too → planned (delete or release). |
| PL-17 | **(proposal, tf-aws step 2)** A plain Terraform provider installed from a registry (the fake, zipped and served offline, [WP-12](#wp-wire-protocol)): the plan pins this platform's archive hash from `buldoz.lock`, not a hash of the executable (a client given a pin never reads its binary); another release installed and pinned between plan and apply → the apply is refused before the provider starts, no cloud call; pinned back → the same plan applies. |

### Drift & freshness ([09](09-drift.md))

| ID | Test |
|---|---|
| DR-01 | Each "drift: yes" row of the 09 table → default plan contains the listed action; `--strict` → exit 3, drift listed, no artifact, no call. |
| DR-02 | Each "drift: no" row → no drift reported, `--strict` passes. |
| DR-03 | A tag added out of band (not in `owned_tags`) and a field never set by Buldoz changed out of band → untouched by revert, not reported. |
| DR-04 | Ownership marker removed out of band → object still found by pid, markers reverted. |
| DR-05 | `--refresh=auto`: bulk types observed every plan (call count per type, not per resource); non-bulk type read only past `max_age`; event invalidation forces a read. |
| DR-06 | `--refresh=none` → no observation call (`list`, `read`, `events`) during plan — the identity check (`whoami`) still runs **(proposal)**; with `--strict` → refused. |
| DR-07 | After `rebuild`, `unverified` differences are applied as updates and do not fail `--strict`. |

### Credentials ([10](10-credentials.md))

| ID | Test |
|---|---|
| CR-01 | Fake backend configured with a different credential set per phase; call log shows each call made under its phase's identity (resolve/observe/secrets/apply). |
| CR-02 | `whoami` reports another account than the backend config → run stops before the first call of that phase. |
| CR-03 | `bdz plan` with store write denied and apply credentials absent → succeeds; nothing written to the store. |
| CR-04 | `--no-secrets` plan: secret-fed paths unknown with envelope update; apply with same secret value → narrowed to no change; with a new value → update. |
| CR-05 | Credentials expire mid-apply (fake returns expired-token) → refreshed, retried once with the same `client_token`; refresh failure → clean stop, `recover` completes. |
| CR-06 | No credential material in state, journal, plan, lock file or logs (grep for the fake's secret key). |
| CR-07 | Changing credential config between plan and apply does not change `plan_hash`; apply proceeds. |

## D′. Registry (`RG-`) — [11](11-registry-format.md)

| ID | Test |
|---|---|
| RG-01 | Building the same layers twice → identical root hash; changing one property of one type changes only that entry hash and the root. |
| RG-02 | Overlay setting a field a lower layer sets, without `override` → build error; with a stale `base` → build error naming the field. |
| RG-03 | Engine startup with a 1,300-type bundle loads only `manifest` + `index` + the entries of the types in the IR (count file reads). |
| RG-04 | Bundle whose content does not match its root hash → refused on load. |
| RG-05 | Every normalizer passes its test vectors in the Python prototype and the Rust engine (same file). |
| RG-06 | Normalizer fix (new version bound) changes a plan's diff without any state migration (state stores raw values). |
| RG-07 | Post-apply check: fake returning a value equivalent but differently spelled, with no normalizer bound → perpetual-diff suspect reported; with the normalizer → nothing reported, next plan empty. |
| RG-08 | Registry pin change since last apply → plan banner. Strict mode with an unresolved registry version → refused. |
| RG-09 | **(proposal)** Generated layer from a whole `CloudformationSchema.zip`: non-provisionable schemas (no create or read handler, nested primary identifier) and generated-only types failing a rule are skipped with their reasons (`skip_invalid`), never failing the build; a curated type's diagnostic still fails it; reserved/keyword top-level names get `_`; two types bound to one Python class are both skipped. |
| RG-10 | **(proposal)** Nested defaults ([02 § properties](02-registry.md)): a default at a pointer below a top-level property (`/Encryption/Algorithm`, `*` for list elements) fills a key missing from an object that is there, on both sides of the diff and of the post-apply check. The fake leaving out that nested key (`respell omit:Algorithm=AES256`): without the default → a perpetual-diff suspect and a `revert` at every plan (the AWS Budget of the M4 night of 12-16); with it (project layer) → nothing reported, next plan empty. A composite between steps is not checked (its later steps set the rest). |
| RG-11 | **(proposal, tf-aws step 4)** Generated layer from the fake's tfplugin schema (served in-process): every type imported, none skipped, no notes; computed-only → `read_only`, optional+computed → `provider_computed`, `sensitive`, `write_only` as the fake declares them; an identity from the identity schema whose attributes are all required → `derived` + `natural_key` (`natural_key` ownership); with the fake's quirks an SDKv2 `id` becomes the identity, list and set blocks arrays of objects (`uniqueItems` for sets); each generated schema's implied cty type equals the provider's (`block_type`). Generated + a curated layer (tag ownership of the dynamic `Tags`, global location, natural keys, with overrides) → bundle → `plain_overlay` = the checked-in fake overlay for every type (keyed by tf type), plus `list_complete: false` for every listed type; curated per-type keys win; that overlay serves a create, an owner search, a read and a delete through the plain path. |
| RG-12 | **(proposal, tf-aws step 4)** A recorded provider schema, offline (`registry/upstream/tfplugin/hashicorp-random-3.6.3.json`, MPL-2.0): the type without `id` or identity schema (`random_bytes`) skipped with its reason; the bundle's root is pinned and identical across builds; `random_password`: `id` identity assigned by the provider, `state_only`, no bulk, `result`/`bcrypt_hash` sensitive and read-only, `required` = `length`, map and list attributes typed; the bundle carries the licence notice (`NOTICE.md`, manifest layer source, provenance per type); implied cty types equal the provider's; the overlay generated from the bundle is WP-01's hand-written one; the recording round-trips through its wire form and is refused without a licence; it carries the provider's `GetFunctions` answer (`{}`: random declares no function), so the bundle has no function entry (FN-10's layer half covers a provider with functions). |
| RG-13 | **(proposal, tf-aws step 4)** The recording equals the live provider's answers (`bdz-registry record` on the installed `hashicorp/random` 3.6.3, list order of `GetMetadata` aside), and the overlay generated from its bundle runs a `random_password` create and read through `BackendClient`. Needs network: `BULDOZ_TEST_REAL_PROVIDERS=1`. |
| RG-14 | ◆ **(12-19)** `methods` (11 § Front-end methods): derived for top-level objects (`set_`) and lists at depth 1–2 (`add_`, singular stems), none for read-only paths or the tag property; a layer's exception renames (naming overlay) or removes (`null`) one; colliding derived methods are left out; an exception at a path that cannot have a method (`unknown_method`) or giving a name twice (`method_collision`) fails the build. |
| RG-15 | **(proposal, [tf-convert](../../plan/tf-convert.md) step C1)** Terraform map ([11 § Terraform map](11-registry-format.md#terraform-map)): `build --tfmap <provider>=<dir>` compiles per-type files (`data/` for data sources) into `tfmap.json`, listed in the manifest's `files` with its hash and outside the root (two maps without renames, one root; a bundle without a map has no `tfmap.json`); the loader reads it hash-checked; the curated part wins per key and per attribute (`null` removes), `origin` follows; each schema rule refused against the fake's entries (unknown type, unknown path, `$self` attribute, import identifier, `autoname_prefix` without autoname, an attribute in two parts, a unit across dimensions, `tags` without a tag property, a `split` to a missing entry, a missing `parent`, a closed-vocabulary violation); property targets (method and `item` checked against the parent's `methods` and list), a native split, an extra node and a data source read by identifier build; renames generate `classic_aliases` (after hand ones, provenance `tfmap`, the root moves) and a contradicting hand alias or one attribute renamed to two properties fails (`alias_conflict`); `--skip-invalid` leaves generated-only entries out, a curated one still fails; a file that is not `{generated?, curated?}` or a provider that is not namespace/type fails. |
| RG-16 | **(proposal, tf-convert step C1)** The fake's plain twin: its recorded schema ([fake-plain/](fake-plain/README.md)) equals the twin's answers; the fake bundle's tfmap maps every recorded attribute of every twin type (attrs ∪ ignore) and refers to all of them, the identity data source to its backend facts; its `generated:` parts equal the identity draft the recording and the fake bundle give; rebuilding the fixture with `--tfmap` gives its root, its `tfmap.json` byte for byte and its manifest hash. |

## D″. Moves between stacks (`MV-`) — [14](14-stack-moves.md)

| ID | Test |
|---|---|
| MV-01 | Destination declares `{stack: A, address: x}` for a `fake:Tagged` live in A → plan shows `move`, apply makes exactly one mutating backend call (marker rewrite), no create/delete; dest row `live` with `A//x` in `aliases`; source tombstone `moved` with `to`. |
| MV-02 | Crash after each of X1–X5 × {`fake:Tagged`, `fake:Opaque` (no markers)} → `recover` → exactly one non-`gone` row for the pid across both stacks, markers consistent with it, no create/delete in the call log, `recover` made no `apply` call. |
| MV-03 | Crash after X2 with markers already rewritten out of band to `markers_after` → roll forward; left at `markers_before` → roll back; a half-written marker set → roll back, then the source's next plan reverts the markers as drift. |
| MV-04 | A `moving` row recovered from the source stack (`bdz recover -s A`) and, in another run, from the destination stack: same outcome. |
| MV-05 | Two concurrent applies, A→B moving x and B→A moving y, plus a source-stack apply holding a lease on A → no deadlock: every run finishes or exits 5 after `--lock-timeout`, none holds a lease while waiting. |
| MV-06 | Fencing: the destination run's source lease expires mid-move (renew failure) and a `recover -s A` takes it over → the paused run's later X5 write is rejected (`LeaseLost`); the recover completes the move. |
| MV-07 | Source program still declares x after the move → source plan fails naming the destination; never plans a create. Removing the node clears it. |
| MV-08 | `moved_out` in the source, source applied **first** → `await_move`, no delete; then destination apply moves; then source plan reports the move complete. |
| MV-09 | No `moved_out`, source applied first → plan shows `delete` (and `protect` blocks it): documents the hazard. |
| MV-10 | Refusals, each with its reason: source stack in another store; different account/region (config hash); different type name; source row `creating`/`partial`/`tainted`/with `deposed`; marker on a create-only field; row at the destination address **and** a live alias source. |
| MV-11 | Backend id differs but config hash equal (`aws.paris` → `aws.main`) → move allowed, row's backend id rewritten. |
| MV-12 | Exclusive parent moved without all its child rows claimed → plan error listing them; with the group sugar → parent and children moved in one plan. |
| MV-13 | Source row changed between destination plan and apply → `foreign_rows` mismatch → stale, no call. |
| MV-14 | Profile `gcp` (digest markers): MV-01 and MV-02 pass; journal stores encoded markers; recover compares encoded values. |
| MV-15 | Desired state differs from the source row → plan has `move` then `update` (after it); only the update's paths change. |
| MV-16 | (step 14b) After a move, the source program reads the moved resource with `remote("B").resource("x")` → literal attributes from B's row, recorded in `stack_reads`, A registered as reader of B. |
| MV-17 | `moved` tombstone older than retention is kept while its chain of moves ends in a live row (A→B→C: A's tombstone kept while C lives), purged once the chain ends in a deleted object. |
| MV-18 | `previous_stacks` stack rename: every resource moved, zero create/delete. |
| MV-19 | `fake:Rule` moved to another stack without its `fake:Parent` → plan error; with it → both moved. |
| MV-20 | Between X4 and X5, `find_by_pid` returns both rows and `verify` reports nothing (a `moving` row and its destination); any other duplicate pid still is reported (ST-05). |
| MV-21 | `state rebuild` of the source stack recreates its `moved` tombstones from the destination rows' `aliases`; the source program still declaring the node then fails as in MV-07. |
| MV-22 | **(proposal, simulation finding F11)** A same-stack alias whose source object was deleted outside (observed absent) → no `move`: `create` at the destination, `release` of the source (tombstone `vanished`), even when the source row is protected; the next plan empty. |
| MV-23 | **(clarification of 14 § Source side)** A source program left with `moved_out` only (no resource, no provider declared) → plan and apply use the rows' recorded `backend_config`: `await_move` for the moved row, `delete` for a removed one; after the destination's move, the source plan is empty with "move complete". A live row without `backend_config` → plan refused, naming the row. |

## CL. CLI and configuration

Spec: [13](13-cli-config.md).

| ID | Test |
|---|---|
| CL-01 | Precedence: a setting given as flag, environment variable, `[env.<name>]` and top level → the flag wins; remove it → the variable wins; and so on down to the default. |
| CL-02 | `-e prod` overlays tables key by key (leaf replaces, tables merge); `-c k=v` overrides `[config]`. |
| CL-03 | `--target net`: actions only under `net`; a dependency outside needing an update → `skipped: outside target`, dependent blocked; leases only on `net`; exports not written. |
| CL-04 | Exit codes: one scenario per code of [13](13-cli-config.md#exit-codes-all-commands). |
| CL-05 | `[providers]`: the same kind declared twice → error; a plain provider under a chosen kind coexists with the native `aws`. |
| CL-06 | `-c` / `BULDOZ_CONFIG_*` values stay text (`123456789012` is not a number; `get_int` converts; inline tables parse); a failed program's stderr is shown (text and `--json`); `state init --store-id` refuses an id that is not 26 characters of `a-z2-7`. |
| CL-07 | **(proposal)** Export-only changes are changes: `plan` lists them and counts them (`Plan: 0 resource changes, 1 export change.`), `--detailed-exitcode` → 2, `--json` `changes: {resources, exports}`; `apply` (in-process and from a plan file) writes them and reports `Exports written: …` (`--json`: `apply.exports`); under `--target` they are shown "not written" and not counted. `state rebuild` lists the exports it did not restore; the next apply writes them. |
| CL-08 | **(proposal, 2026-12-18)** `source = "buldoz/fake"`, the package found through the engine's `PYTHONPATH` (a checkout shipping another bundle than the install): the provider process imports that checkout, not the install ([13 § Provider environment](13-cli-config.md#provider-environment) 4); `apply` then `plan --detailed-exitcode` → 0. |
| CL-09 | **(proposal, 2026-12-19)** Status line ([13 § Status line](13-cli-config.md#status-line)): `bdz apply` with stderr on a terminal (a provider call slowed down) hides the cursor, draws `Bdz(` (blade amber) and the action counter on stderr, then erases it: the screen at the end shows the output of the same apply without a terminal, cursor shown; with stdout piped, stdout is that of a run without a terminal (no escape sequence); `NO_COLOR` draws it without colours, `BULDOZ_PROGRESS=ascii` in ASCII, `COLORTERM=truecolor` with the 24-bit amber. The frames themselves (sliding, load, wait mode, pile, signs, widths) are unit-tested on the frame function with a fake clock. |
| CL-10 | **(proposal, 2026-12-19)** No status line, not an escape sequence, with `--json`, `CI`, `BULDOZ_NO_PROGRESS=1`, `BULDOZ_PROGRESS=off`, `TERM=dumb`, or stderr not a terminal (a `plan` slow enough to show it otherwise). |
| CL-11 | **(proposal, 2026-12-19)** `bdz apply` on a terminal, sent `SIGTERM` (then `SIGHUP`) once the status line is drawn: the line is erased, the cursor shown (the last `?25h` after the last `?25l`), and the process ends killed by that signal ([13 § Status line](13-cli-config.md#status-line)). |

## SC. Secrets and encryption

Spec: [15](15-secrets.md).

| ID | Test |
|---|---|
| SC-01 | Sensitivity propagates through `ref`, `interp`, `cel`: a Lambda env var built from a secret is stored as HMAC in the Lambda row; plan shows `(sensitive)`. |
| SC-02 | Generated secret (fake type with a sensitive read-only attribute) → `enc` field in state; ciphertext moved to another row or path fails to decrypt (associated data). **(decided 12-23)** An output the program marks (`additional_secret_outputs`) that the provider does not → `enc` field too, in the apply's row and after a refresh (`conformance/sensitive/test_secrets.py`). |
| SC-03 | With the `secrets` phase, diff on an `enc` or `hmac` field never decrypts (compares HMACs). With `--no-secrets` (no HMAC key) every HMAC-compared path is planned as unknown with envelope `update` and narrowed at apply. |
| SC-04 | Sink: value written to the sink before the row; row holds HMAC + `ref`; crash between → sink present: fine; sink absent: row `tainted`. |
| SC-05 | Grep for every sensitive plaintext of a full run (including an error injected with the value echoed in its message) in: store files, journal, plan artifact, lock file, logs, `--json` events → no match. |
| SC-06 | Lookup or data source returning a sensitive value → refused unless it returns a `secret` ref. |
| SC-07 | `nonsensitive()` removes the mark; the plan lists the use with its origin. |
| SC-08 | `mode: full`: store objects contain no plaintext except stack, address, pid, status, row_version; `state list` without decrypt shows addresses only. |
| SC-09 | Data key rotation: old fields readable, re-encrypted on next write; `rekey` re-encrypts all; deleting a key still referenced → refused. |
| SC-10 | Per-stack keys: credentials with decrypt on stack A only → `state show --reveal` works for A, refused for B. |
| SC-11 | Moving a row with `enc` fields between stacks re-encrypts under the destination key; without `secrets` phase → refused. |
| SC-12 | Plain-provider mode: sensitive prior state stored `enc`, handed back verbatim (decrypted) to `PlanResourceChange` — at plan time (tf-aws step 5) and at apply — and found nowhere else (plan, store); with `--no-secrets` planned by envelope (a warning names the resources planned without the provider's plan) and re-planned at apply, no mutation for an unchanged secret. |
| SC-13 | S3 store on a bucket without default encryption → refused at `state init`. |

## RV. Values from other stacks

Spec: [16](16-remote-values.md).

| ID | Test |
|---|---|
| RV-01 | Producer `export("vpc_id", vpc.vpc_id)` → `exports` row holds the definition (a ref), never the value; consumer `StackReference("net").get_output()` gets the current value. |
| RV-02 | Producer re-applies with a new VPC ID → consumer's next synth reads the new value; IR hash changes; no lock-file change. |
| RV-03 | Producer applies between consumer plan and apply → consumer apply stale (exit 4), no call. |
| RV-04 | Missing stack / export / row / unobserved attribute → synth error naming the producer. |
| RV-05 | Producer resource moved (alias) → consumer read follows the tombstone with a warning. |
| RV-06 | Sensitive export → consumer gets a handle; resolved at consumer apply; given secret resolves via its original `ref`; generated secret needs decrypt on the producer key (refused without). |
| RV-07 | Readers: consumer apply registers its reads; producer plan deleting / replacing / moving a read row, or removing a read export → warning; `--strict` → exit 3. |
| RV-08 | Consumer stops reading → its readers entries are gone after its next apply; `readers --prune` drops entries of deleted stacks. |
| RV-09 | `export` evaluation uses `observed` for read-only attributes and `applied` otherwise; `cel`/`interp` exports evaluated by the engine. |
| RV-10 | C: producer publishes an `ssm.Parameter`; consumer in another store reads it with `ssm_parameter()` (lock-pinned) and a SecureString with `secret("ssm:…")`. (Against the fake, step 14b: a generated secret published through a sink, read with `secret_ref("ssm:…")`; the `ssm.Parameter` + lookup variant needs M2.) |

## RC. Reconciler (`RC-`) — milestone M6

Spec: [17](17-reconciler.md) (proposal). Fake-driven: the queue and
scheduler interfaces use their in-memory implementation with a fake clock;
the git source is a local repository; "invocations" are separate engine
processes with a `--deadline`. Crash points `K1`…`K8` are fault-hook names
([§ Fault hooks](#fault-hooks)).

| ID | Test |
|---|---|
| RC-01 | Coalescing: five `source` triggers (revisions r1…r5) for one stack delivered in one group batch → one iteration, one run, reconciling r5; two identical triggers within the dedup window → one message. (◆ M6.1: one run of kind `reconcile`, R3's recover keeping its own; also: the iteration re-arms the stack's one `resync` schedule, which fires on the fake clock and iterates with an empty plan.) |
| RC-02 | Per-stack serialization: two workers given triggers for the same stack at once (queue grouping bypassed) → one holds the lease and applies, the other ends `busy` and leaves its messages; runs never overlap; triggers for two different stacks run in parallel. (◆ M6.1: `bdz reconcile --once --trigger-from-queue` processes on three SQLite queues; the first pauses at `K2` holding the lease, `pause:K2=<s>`.) |
| RC-03 | Yield/continue: plan with a `fake:Slow` create (`lro(polls=n)`) and a small `--deadline` → run `yielded` with a `pending` journal entry, lease released, `resume` scheduled at `retry_after`; the next invocation continues **the same `plan_hash`** (no new plan, `continues` set), the object is created once, run chain ends `finished`. |
| RC-04 | Crash matrix: `SIGKILL` at each of K1…K8 → message redelivered → the next iteration recovers and continues → converged state, no duplicate object, outbox delivered at least once, next plan empty. |
| RC-05 | Gate holds a replace: gate `plan.actions.exists(a, a.kind == 'replace')`, a `create_only` change → plan stored `awaiting_approval`, no mutating call, status `OutOfSync` with the gate message, exit 7. |
| RC-06 | Approval applies exactly that hash: `bdz approve <h>` → the run's `plan_hash = h`, actions = the stored artifact's; plan `applied`; approving it again → refused (exit 4). Approval by the runtime's own identity (no `approve` phase) → refused. |
| RC-07 | Stale approval refused: plan stored; another apply changes a row it pinned; `bdz approve` → apply aborts before any call (exit 4 semantics), plan `stale`, a fresh plan is produced in the same iteration (gated again → `awaiting_approval`). Expired plan (`expires_at` past) → approve refused. |
| RC-08 | Superseded: new revision while a plan awaits → old plan `superseded`, approving it refused; the new plan awaits (or applies if ungated). |
| RC-09 | `self_heal = false`: out-of-band `mutate` → plan contains the `revert`, the iteration holds it (no call), status lists drift under `held`; `self_heal = true` → reverted. A change+drift `update` is held as a whole. |
| RC-10 | `prune = false`: resource removed from the program → its `delete` held, dependents' deletes blocked, status lists them; `prune = true` → deleted. A replace's `replace.delete` is never held by `prune`. |
| RC-11 | Failure budget: `fail(create, Fatal, times=∞)` → iteration failures back off (`next_attempt` doubles); after `max_failures` within `window` → `Suspended`, later triggers recorded but not acted on, `approved` refused; `bdz reconcile resume` clears and the next trigger iterates. |
| RC-12 | Fighting: a `mutate` re-applied after every revert → after `max_reverts` within `window`, that resource's reverts are held and status shows it under `fighting`; other drift still reverted. |
| RC-13 | Fan-out ordering: `app` reads `net`'s export; one push changes both → `app` parked `waiting_on net`, `net` applies (export value changes) → `stack_changed` + `settled` → `app` iterates with the new value; `app` is never applied with `net`'s old value after `net` changed. A `net` apply that changes only unread rows emits no `stack_changed` for `app`. `wait_timeout` elapsed → `app` proceeds with a warning; a `readers` cycle is not parked. |
| RC-14 | Outbox crash safety: crash at K7 in `net` → the continuation/recover writes `stack_changed` (conservative, `change: updated`) for `app`; rewriting the same record is idempotent. |
| RC-15 | CLI apply on a reconciled stack (`bdz apply`) → outbox records written; status shows the manual apply; the next iteration converges back to the source revision. |
| RC-16 | Drift hint: out-of-band change on a non-bulk type within `max_age` + `drift_hint` with its pid → the iteration reads it and reverts; events made by the stack's own apply principal during its run do not trigger an iteration. |
| RC-17 | Policy floor: a commit sets `gate = "false"` while the enrollment floor gates bucket deletes → a bucket delete still waits for approval; a commit setting `self_heal = true` cannot override `floor.self_heal = false`. |
| RC-18 | Lock: `lock: repo` + a lookup missing from `buldoz.lock` → status `Error` naming the call's origin, no plan; `lock: managed` + a `config` trigger for key K → only entries reading K re-resolved, new lock generation, run records the new `lock_hash`, `history` shows the diff. |
| RC-19 | Health: a fake type with `health` metadata; observed `status` progressing → stack `Progressing`; degraded → `Degraded`; object deleted outside with `self_heal = false` → `Missing`; health never causes an apply. |
| RC-20 | Gate evaluation error (CEL type error) → treated as `true`: plan stored awaiting approval, error in status. |
| RC-21 | `bdz reconcile --dry-run` → reports holds and gate result, writes nothing to the store (store unchanged byte for byte), makes no mutating call. |

## PM. Permissions (`PM-`) — milestone M7

Spec and full test text: [18 § Conformance](18-permissions.md#conformance-pm-)
(proposal). The fake's capability and its controls (`enforce_permissions`,
`permissions(on|off|render_off|check_off)`, `check_answer`) came with M7.2
(also: a cloud op `simulate` behind `CheckPermissions`, ◆ an `inject`
argument of `permissions` adding a requirement to every answer of one
phase); `permissions(off)` gives the registry's `api_calls` and, with the
extension off, the fake's overlay `permissions` section (generated from the
same `api_calls`, resources `fake:<account>:<Type>/<identity>`).
Tests: `conformance/permissions/` (provider level:
`test_provider_level.py`, skipped in plain mode; M7.3: `test_checks.py`,
its extension-only tests skipped in plain mode too). ◆ M7.3: the fake's
`simulate` treats a statement's marker guard (`request_tag_keys disjoint`)
as met by a requirement writing no such request tag.

| ID | Test (short; 18 has the text) | Status |
|---|---|---|
| PM-01 | Stack mode over every fake type: one set per (backend, phase), every registry operation in a `why`, no write in `observe`/`resolve`, schema-valid, byte-identical twice | ✅ M7.1 (both modes; ◆ the optional `delete:empty` is exempt: no node can opt in) |
| PM-02 | Plan mode: create `fake:Tagged`, update `fake:Composite` versioning only, delete `fake:Opaque` → exactly those operations, each `why` with its action id | ✅ M7.1 at registry and overlay level; ✅ M7.2 at provider level (the objects acted on narrowed from the store's rows, ownership conditions; ◆ plus `observe:by_owner`, the apply's re-observation) |
| PM-03 | Sufficiency under enforced rendered documents | ✅ M7.2 (every listed action kind in one plan; one principal per phase through file credentials; resolve and secrets get empty documents) |
| PM-04 | Tightness: every non-contingent requirement used | ✅ M7.2 (on PM-03's run: each call logs the action and resource it needed; contingent ones are `identify:recover` only) |
| PM-05 | Contingent `identify:recover` after a C2 crash | ✅ M7.3 (◆ on `fake:Named`: TaggedLate's recover lists by owner, a non-contingent need; the refused identification names `identify:recover`) |
| PM-06 | Ownership scoping (`scope_tags`) | ✅ M7.2 (cloud calls under the rendered stack-mode document; with `--no-scope-tags` the foreign objects are not refused) |
| PM-07 | Lists never tag-scoped; a write for `observe` → `permissions.phase_violation` | ✅ M7.2 (`plan --refresh full` under the scoped `observe` document with foreign objects present; the write comes from `permissions(inject=…)`; CF-02 refuses it too) |
| PM-08 | Pre-apply `enforce` aborts before any mutating call | ✅ M7.3 (with a plan file and planning in the same run; `[permissions] check` and `--permissions-check`; the run record's `aborted: permissions`; the same file applies once granted) |
| PM-09 | `warn` + runtime `Forbidden` enrichment | ✅ M7.3 (the error's `needed` list and message; the capability off: the cloud's message only) |
| PM-10 | `unknown` decisions | ✅ M7.3 |
| PM-11 | Fallbacks: `api_calls` (`any`, coverage `registry`); entry without `api_calls` → unknown, `none`, exit 0; plain mode → overlay `permissions`, else unknown; `check` → unknown | ✅ M7.1, the `check` clause with M7.3 (`permissions(check_off)` → `unknown for backend …`, `--fail-on-unknown` exit 3); since M7.2 with `permissions(off)`; plain mode is forced with `extension(off)` |
| PM-12 | Aggregation: dedup with two `why`s, subsumption by a pattern with a condition subset, never by a broader selector with more conditions, deterministic order | ✅ M7.1 (also: condition values in any order, no cross-phase/backend merge, `exclude_contingent`, the phase-violation refusal) |
| PM-13 | Plan artifact `permissions` under `plan_hash` | ✅ M7.3 (schema-valid, the same requirements as `show --plan`, absent without the capability) |
| PM-14 | `plan --check-permissions --strict` → exit 3 | ✅ M7.3 |
| PM-15 | Render splitting | ✅ M7.3 (through `bdz permissions policy --out` and `[permissions.render.fake] max_document_size`) |
| PM-16 | Narrowing: exact / pattern per identity kind and mode | ✅ M7.2 |
| PM-17 | Secrets and keys requirements | ✅ M7.3 (also `put_secret` for a sink) |
| PM-18 | `show` and `policy` need no credentials: no cloud call, no credential material in the output | ✅ M7.1 for `show` (stack and plan mode, text and JSON); ✅ M7.3 for `policy` (native, json, `--merge-phases`, with no credential file at all) |
| PM-19 | Move between stacks: source and destination tag conditions | ✅ M7.2 (◆ "the destination's document alone": each stack's own stack-mode document refuses the rewrite, the source's through the marker guard; the move plan's document, both stacks in one statement, applies it) |
| PM-20 | Engine requirements: S3 store `state_read`/`state_write` on its prefix, SQLite none | ✅ M7.1 (plan mode with `--store s3://…`: the requirements come from the URL, no store call) |

## PP. Project providers (`PP-`)

Spec and full test text: [19 § Conformance](19-project-providers.md#conformance-pp-).
The sample project provider lives in this suite
(`conformance/fixtures/project`; the engine repository never depends on a
provider repository); the contract kit (CF-02) runs against it unchanged.
**(PP2)** Its types: `hooks:Webhook` (observable, `tags` ownership, a
sensitive input), `hooks:Marker` (no `read`: not observable; idempotent
delete taking the row's `prior`), `hooks:ApiKey` (observable, `state_only`,
a generated sensitive output). Its "remote API" is a JSON file per type the
tests edit out of band, with a call log, one-shot error injection and a
die-after-the-work switch (the module docstring).

| ID | Status |
|---|---|
| PP-01 Declaration and bundle | ✅ PP1 (`conformance/project`) |
| PP-03 Fingerprint | ✅ PP1 (`conformance/project`) |
| PP-02 Contract | ✅ PP2 (`conformance/project/test_pp02_contract.py`): the contract kit against the sample worker, the checks needing a late tag, a derived identity or an LRO skipped (`Driver.roles`, the kit's `CheckSkipped`; `global_pids`: no `identity_config`); the plain tfplugin6 checks are not run — the worker serves tfplugin6 `UpgradeResourceState` only (PP-06), the engine never drives a project provider through the plain layer; a full run converges; injected errors keep their class; the worker killed at C2 on a create → started again, the object found by its markers, no duplicate |
| PP-06 State | ✅ PP2 (`test_pp06_state.py`) |
| PP-07 Not observable | ✅ PP2 (`test_pp07_pp08_observe.py`; recover of interrupted create (C1, C4), update and delete in `test_pp07_recover.py`, the PP-13 rules on the sample's `Marker`) |
| PP-08 Observable type | ✅ PP2 (`test_pp07_pp08_observe.py`) |
| PP-04 Stale code refused | ✅ PP3 (`test_pp04_stale.py`): `--locked` after a one-byte edit refused naming the provider, both fingerprints and the changed fields, no worker start marker, lock unchanged; resolve mode re-pins (code, fingerprint, registry root); a plan file applied after the edit refused (`planfile.provider_changed`) with no worker start, no call, lock untouched; restored, the same plan applies |
| PP-05 Import boundary | ✅ PP3 (`test_pp05_boundary.py`; host-level cases in buldoz-python `test_project_guard.py`): a project file imported from outside the boundary refused at load naming the importing file, the module and both ways out, with `grpc` (installed) and the sample's stdlib imports passing; `code = ["pp_shared"]` makes it importable, pinned in `code_dirs` and fingerprinted |
| PP-09 Secrets | ✅ PP3 (`test_pp09_secrets.py`): the call log (the sample marks calls carrying the `env:` secret by its hash) shows it only in apply-phase create/update; HMAC in the row, the generated output `enc` (passphrase store keys); the worker printing and logging the token comes out `<redacted>` in the `-v` log lines; no plaintext token, passphrase or generated secret in store, journal, plan files, lock, output; sink variant: `put_secret` through the fake, the worker sees only its create |
| PP-10 Allowances (Python) | ✅ PP3 (`test_pp10_allowances.py`): a probe provider's `subprocess`, socket and write outside its temp dir each refused by default (`Fatal`, the message naming `allow.run` / `allow.net` / `allow.write` and `[providers] probe`), nothing applied; the declared allowance accepted. The Deno half: PP-10 (Deno) |
| PP-11 Worker environment and identity | ✅ PP3 (`test_pp11_environment.py`): the worker's variable names (recorded at import) within the allowlist + declared `pass_env`/`env` + registry + handshake, no `AWS_*`, `BULDOZ_PASSPHRASE`, other tokens or undeclared names; a `[credentials.default]` static source never sent (the host would answer `UNIMPLEMENTED`); the run's actor is `project:hooks`; create calls in phase apply, reads in observe |
| PP-12 `bdz.Command` | ✅ PP4 (`test_pp12_pp14_command.py`; worker-level cases in buldoz-python `test_project_command.py`, wrapper in `test_command.py`): argv run once with `$HOME` unexpanded, second plan empty, lock pinning `buldoz:command` with `code_dirs` and the implied `allow.run` in the declaration, a byte in a `code` dir refused by `--locked`; string form through `sh -c` (`$((40+2))` → `42`), `dir`; a trigger change → replace naming it (`trigger 1 ("v2") changed`, one hash per trigger in the row; the planner's naming and the old single-hash row in `conformance/planner/test_planner.py`), delete then create; with `update=` only the update command runs; without, any change replaces (the row's delete command, then create); node removed → the row's delete command, its `environment` secret ref resolved again (12-23); a callable from `code` runs, one outside refused at synth (a function) and by the worker (`{"call": …}`: `ProviderImportOutsideBoundary`); `allow.run = false` and unknown built-ins refused. The wrappers' IR: the A8 cases `command-forms`, `command-update-triggers`, `command-secrets`, `err-command-*` (Python and TypeScript, 12-23) |
| PP-13 `bdz.Command` interrupted | ✅ PP4 (`test_pp12_pp14_command.py`): the command kills its worker mid-create → the apply fails, `bdz recover` re-runs nothing (run log), row `tainted` (`action interrupted`), the next plan `replace (action interrupted)`, the apply runs delete then create; a non-zero exit → `Fatal` quoting the stderr tail with the `environment` secret redacted, not retried; `custom_timeouts={"create": "2s"}` kills `sleep 120` and its process group |
| PP-14 `bdz.Command` outputs | ✅ PP4 (`test_pp12_pp14_command.py`): `stdout`/`stderr` in the row as `sha256:` digests, the text in no store byte, shown by `apply -v` and folded under its action in the default apply output (last 5 lines, 12-23; tagging and capture in `packages/buldoz-engine/tests/test_action_lines.py`); `additional_secret_outputs=["stdout"]` → not shown (`<redacted>`) and kept as an `enc` field; `c.stdout` refused at synth (`fe.not_referencable`, with the data-source / project-provider nudge); the `environment` secret is an HMAC in `applied_inputs`, reaches the command at apply, and is absent from the store, plans, lock and output |
| PP-10 (Deno) | ✅ PP5 (`test_pp10_deno.py`; host-level cases in buldoz-javascript `tests/provider_host_test.ts`, the engine's side in `test_project_deno.py`): the Deno worker is the provider process (`deno run <flags> @buldoz-dev/buldoz/provider-host`, go-plugin and the provider protocol served natively). With a stand-in `deno` (`BULDOZ_DENO`, a go-plugin server through the Python SDK's host; runs in CI) the worker's command line denies run, ffi and sys, allows only its own socket on the network, reads only its socket, temp dir, declaration and boundary, writes only its socket and temp dir, reads only the go-plugin variables and `TMPDIR`, carries no `BULDOZ_PASSPHRASE`, and gets a fresh worker directory per launch; `run`, `net` (hosts, `true`), `read`/`write` paths, `code` dirs and `env` names appear in the flags, and every variable `pass_env`/`env` passes is readable without `allow.env`; the lock pins `deno <version>`, `@buldoz-dev/buldoz <version>` and `deno.lock`; a missing `deno.json` mapping or `deno` refused with no worker; the flags carry `--lock=<root>/deno.lock --frozen` (12-23). With a real Deno and buldoz-javascript (`BULDOZ_JAVASCRIPT`; skipped otherwise), on the native host: the sample `notes` provider's lifecycle (create, empty `--locked` plan, update, drift reverted, destroy, sensitive output sealed); run, net, write, read and env each refused `Fatal` naming the `allow` key, then passing once declared; passed variables readable, the allowlist's only through `allow.env`, the go-plugin variables never; a project file outside the boundary refused at load until listed in `code`; error classes kept, a `project.Secret` sealed; a Deno program using the namespace without declaring a provider; the TypeScript and Python SDKs compile the same declaration to the same entries; the contract kit (CF-02) passes against the TypeScript twin of the hooks sample (`fixtures/project/deno/hooks`) with PP-02's checks and skips, its `Describe` equal to the Python host's; **(12-23)** a remote module (a crafted `DENO_DIR` cache entry, no network) refused without `deno.lock`, passing once pinned, refused again when its cached bytes are tampered with (`Integrity check failed`) |

## FN. Provider functions (`FN-`) — design

Spec and full test text: [20 § Conformance](20-provider-functions.md#conformance-fn-)
**(proposal, design)**. The fake declares a covering set of functions
([fake-functions/](fake-functions/README.md); its `control.functions`
makes one impure — the kit must fail on it — or changes a `Describe` entry
hash); the catalog's byte-exactness vectors live in
`conformance/fixtures/functions/vectors.json` and run on both engines and
every front-end.

| ID | Status |
|---|---|
| FN-01 Bundle half | ✅ FN1 (`conformance/registry/test_fn01_function_entries.py`); **(12-23)** buldoz-core validates the entries it reads too (buldoz-python `packages/buldoz-core/tests/test_registry_lazy.py`) |
| FN-10 Layer half (RG-12 extension: recordings carry `GetFunctions`, the generated layer builds the declared entries, v6 and v5) | ✅ FN1 (`conformance/plain/test_fn10_generated_functions.py`) |
| FN-02 Engine half (shape, resolve codes with origin and path, pinning, call sites out of the semantic hash) | ✅ FN2 (`conformance/functions/test_fn02_ir.py`; the `FN-02` cases of `conformance/fixtures/ir/cases.json`, run on buldoz-core) |
| FN-03 Built-ins (known arguments → concrete plan values over literals, rows, nested calls, `interp`, `cel`; one evaluation per distinct call; no process) | ✅ FN2 (`conformance/functions/test_fn03_plan.py`) |
| FN-05 Plan half, built-ins (`plan.function` naming ref, call site, address and path; no artifact) | ✅ FN2 (`conformance/functions/test_fn03_plan.py`) |
| FN-07 Catalog vectors, minus `templatefile@1` (Python engine) | ✅ FN2 (`conformance/functions/test_fn07_catalog.py` over `conformance/fixtures/functions/vectors.json`) |
| FN-03 Provider calls (a run's plan values from the fake's functions: memoized, over a ref, nested; one `CallFunctions` batch per wave of each dependency level, call and batch counts; the plan applies and the next plan is empty) | ✅ FN3 (`conformance/functions/test_fn03_provider.py` over `conformance/fixtures/engine/functions.py`, which writes the IR `fn` nodes itself: the engine half, independent of a front-end) |
| FN-05 Plan half, provider functions (a call the provider refuses → `plan.function` naming ref, call site, address, path and the provider's message; nothing applied) | ✅ FN3 (`conformance/functions/test_fn03_provider.py`) |
| FN-09 Purity kit (`check_functions`, `plain_check_functions`: declarations against the bundle, repeated and fresh-process calls byte-identical, refusals deterministic, no `ConfigureProvider`; `control.functions(impure=…)` and other declarations fail the kit naming the function) | ✅ FN3 (CF-02's `conformance/backend/test_contract_kit.py`, `conformance/backend/test_fn09_kit.py`; the SDK's `packages/buldoz-provider/tests/test_functions.py` in buldoz-python) |
| FN-10 Evaluation half (per-call `CallFunction` on a process never configured, over tfplugin6 and tfplugin5, the same values as the extension; the FN-03 run in the extension-off suite) | ✅ FN3 (`conformance/plain/test_fn10_call_function.py`; `test_fn03_provider.py` under `BULDOZ_TEST_EXTENSION=off`) |
| FN-11 Hash check (another entry hash for a used function → the run refused before any call, naming both hashes; an unused one may differ) | ✅ FN3 (`conformance/functions/test_fn03_provider.py`) |
| FN-04 Unknowns (an `fn` over an attribute created in the same plan stays `{"$t":"fn",…}` in the artifact, schema-valid, listed in `unknowns` with `certain: false`, its function entry embedded in `registry`; on a create-only path a possible replace, not a certain one; the executor evaluates it at apply, memoized — nested, inside an `interp` and a `cel` env —, the cloud and the row hold the computed value, the next plan is empty; in-process and through a plan file applied with the bundle deleted from disk; a tampered embedded entry refused) | ✅ FN4 (`conformance/functions/test_fn03_plan.py` for the artifact, built-ins; `conformance/functions/test_fn04_late.py` over the fake's functions, also under `BULDOZ_TEST_EXTENSION=off`; the executor's built-in path in `packages/buldoz-engine/tests/test_fn_evaluation.py`) |
| FN-05 Apply half (a late-bound call the provider refuses → its action `failed`, class `Invalid`, naming ref, call site, address and path; one call, nothing journaled for it; its dependent `blocked`, an independent branch `done`; a sensitive argument known at apply refused the same way) | ✅ FN4 (`conformance/functions/test_fn04_late.py`; `test_fn_evaluation.py`) |
| FN-01 Stub half (`ns.fn.*` and `buldoz.fn.*` from the bundles, no provider started: `bdz sdk stubs` writes `buldoz/fn.pyi` and `providers/<ns>/fn.pyi`, or `buldoz.d.ts` and a namespace `fn` member; the fake registry bundle carries the fake's functions) | ✅ FN5 (`conformance/cli/test_cli.py`; the golden `packages/buldoz-engine/tests/golden/fake.d.ts` and `buldoz.d.ts` in `test_ts_stubs.py`; buldoz-python's `packages/buldoz-frontend/tests/test_fn_calls.py`; buldoz-javascript's `tests/stubs_test.ts` type-checks calls against the vendored stubs) |
| FN-02 Front-end half (the call node with its pinned ref and call site, the namespace in `registries`; `fe.sensitive_function_arg`, arity `fe.invalid_value`, an inspected call over an unknown `fe.unknown_at_synth`) | ✅ FN5 (the A8 cases `fn-builtin`, `fn-provider`, `err-fn-sensitive-arg`, `err-fn-arity`, `err-fn-unknown-arg`, in `conformance/frontend/test_cases.py` and each front-end's runner) |
| FN-06 Synth inspection (`fn:` lookups: resolve writes entries with no backend, keyed `[kind, null, args, null]`, a second synth makes no call; a strict miss is `LockMiss` with the origin, nothing evaluated, no provider spawned — by `bdz plan --locked` either: providers start after synth under `--locked` (12-23); `bdz lock refresh --kind fn:…` re-resolves; built-ins locked too; malformed calls `InvalidArgs`; exports calling a provider function read by another stack) | ✅ FN5 (`conformance/functions/test_fn06_synth.py`, `conformance/cli/test_cli.py`, `conformance/remote/test_remote.py`; the A8 cases `fn-inspect`, `err-fn-lock-miss`) |
| FN-07 `templatefile@1` (its cases of the shared vectors, rendered by Terraform 1.17.3 and matched byte for byte, refusals included; where buldoz differs on purpose a case says so) | ✅ FN6 (`conformance/functions/test_fn07_catalog.py`) |
| FN-08 `templatefile@1` (the vectors cover directives, strip markers, escapes, HCL expressions and every catalog call by its Terraform name; an unknown interpolated whole → an `interp` in the plan, the text around it; an unknown under a directive, an operator or a call → the call late-bound, its entry embedded; both applied and the next plan empty; an unknown function name and other refusals → `plan.function` at plan; the front-ends read the file at synth: the IR holds its text, never its path) | ✅ FN6 (`conformance/functions/test_fn08_templatefile.py`; `packages/buldoz-engine/tests/test_templates.py`; the A8 cases `fn-templatefile`, `err-fn-template-file` and the IR grep of `conformance/frontend/test_cases.py`; buldoz-python's `packages/buldoz-frontend/tests/test_fn_calls.py`, buldoz-javascript's `tests/functions_test.ts`) |
| FN-07 front-ends' eager path, FN-12, FN-13 | **(proposal, design)** — FN7–FN8 ([20 § Build order](20-provider-functions.md#build-order)); no front-end evaluates the catalog itself yet: calls are engine-evaluated |

## E. Rebuild (`RB-`)

| ID | Test |
|---|---|
| RB-01 | Apply a stack using every fake type; delete the state store; `rebuild` with the program's IR available ([03 § Rebuild](03-state.md#rebuild) step 1) → rows for every type except `fake:Opaque`; without the IR, `fake:Single` and `fake:Member` (natural key only) are also missing; `--dry-run` coverage report matches. |
| RB-02 | After rebuild, plan shows no changes for unchanged config except write-only fields marked "unverified". |
| RB-03 | Two cloud objects claiming the same address → conflict reported, neither row created. |
| RB-04 | State row whose object vanished → reported `vanished`, kept unless `--prune`. |
| RB-05 | Rebuild ignores objects tagged with another `store_id` or stack. |
| RB-06 | Exclusive-collection children are found through their owned parent without tags. |
| RB-07 | Profile `gcp` (digest addresses): rebuild with the IR restores every address; rebuild without the IR (or for an object removed from the IR) creates `owned, address unknown` rows that `plan` lists and can delete. |
| RB-08 | `address_field` declared: rebuild without the IR restores the full address from it. |
| RB-09 | Rebuild under store keys ([15 § Prototype decisions](15-secrets.md#prototype-decisions-step-14-proposals), proposal, step 14): echoes of what the program sends as sensitive are stored as HMACs, provider-marked sensitive values as encrypted fields; the rebuilt store and the next plan contain no plaintext. |
| RB-10 | ◆ Proposal ([03 § Rebuild](03-state.md#rebuild) owner sweep): a fake registry with ~1,700 more list-capable tagged types (300 for the run with the IR), objects of the stack in a few, another stack's object in one; rebuild (without and with the IR) with the tag index (`owned_types`) → one index call, `by_owner` listings only for the types holding the stack's objects (not the other stack's), report identical to the sequential type-by-type sweep (`owner_index = false`, `max_inflight = 1`), which lists every type. |
| RB-11 | ◆ Proposal: index off, `latency` on listings: `max_inflight = 1` → one listing in flight; `max_inflight = 4` → more than one and never more than 4 at the cloud (`inflight`) and in the report (`peak_inflight`); no setting → bounded by the provider's `describe` cap; identical reports. |
| RB-12 | ◆ Proposal: a listing answered `Throttled` (with `retry_after`) is listed again: same report, no `partial`, `throttled`/`retries` counted; out of `max_attempts` → reported `partial` as before. |
| RB-13 | ◆ Proposal: provider without the capability → every type listed (`owner_index: unsupported`), identical report; types left out of the index's `complete_for` are still listed; an index error → every type listed (`failed` + the error); a `Throttled` index is asked again. |
| RB-14 | ◆ Proposal: objects whose address marker was removed out of band (store and stack markers kept): with the IR, a natural-key type is placed at its address by its key, a provider-assigned one becomes an `owned, address unknown` row the next plan deletes; without the IR both are `owned, address unknown` rows, and a program declaring nothing of them deletes them (the nightly sweep's case, buldoz-aws night of 12-17). |
| RB-15 | ◆ Proposal: owner listings lagging behind creates (`list_lag`) right before a rebuild with the IR: a natural-key object the listing missed is looked up by its key (`how: natural_key`, same pid) when the lookup does not lag (`lookups=false`, as SQS `GetQueueUrl` while `ListQueues` lags, buldoz-aws night of 12-17); when the lookup lags too it is missing from the report. |
| RB-16 | [05 § observe](05-backend.md#observerequests--stream-of-observation), a failed stream (decided, Antoine 12-26): a provider without `observe_progress`, call timeout lowered, one listing slower than it (`latency`, `times = 1`) → the sweep ends, that listing listed again (`retries` 1), report identical, no `partial`; with `max_attempts = 1` → that listing `partial`, `Transient` / `rpc:DEADLINE_EXCEEDED`, every other listing done. |
| RB-17 | [05 § observe](05-backend.md#observerequests--stream-of-observation), silence timeout (decided, Antoine 12-26): call and silence timeouts lowered (60 s by default), a provider with `observe_progress`: a listing of pages (`list_pages`, `latency`) longer than both, each page well inside them → listed at the first attempt, report identical; one call slower than the call timeout but inside the silence timeout → no retry; one page silent past the silence timeout → listed again (`retries` 1), with `max_attempts = 1` `partial`, `Transient` / `rpc:SILENCE`; the same long listing from a provider without the capability → `partial`, `rpc:DEADLINE_EXCEEDED`. |

## F. Secrets & migrations (`SE-`, `MG-`)

| ID | Test |
|---|---|
| SE-01 | Secret value never present in state, journal, plan, logs (grep the store and the run output). |
| WP-14 | **(tf-aws step 6)** Plain mode, a provider-planned no-change after a rebuild (the fake's `state_func:<Attr>` on a listed type, `plain/test_read_prior.py`): the rebuilt row (`applied_unknown`) whose observation keeps the provider's spelling plans one `record` (nothing sent); the record makes what is applied known (no `applied_unknown` left, as after a write), so the next plan is empty, `refresh` auto or full. |
| WP-15 | **(tf-aws step 6)** Plain mode, reads from the last provider state (the fake's `config_only:<Attr>`: `ReadResource` answers the attribute from the state it is sent, `ListResource` null; `plain/test_read_prior.py`): `BackendClient.observe` with the engine-only `prior_of` reads the attribute back, without it (identity alone) null, the cloud's tags win over a stale prior's, a prior the schema cannot encode is dropped; a program setting the attribute on a type read by identifier (`fake:Single`) and on a listed one (`fake:TaggedLate`) plans nothing on later runs, `refresh` auto (stale rows) or full — the listed object lacking the applied value read again by identifier (calls: `list`, `read`), the identifier-read one read once —, a value change goes out and settles, `bdz refresh` keeps the attribute in the row; a tag changed out of band is still a `revert`; a plan file's apply (fresh observation check, 08 § Apply step 5) does not stop the acted object as "changed since plan"; `refresh_prior` decrypts `enc` fields, sends HMACs null and decodes `private`. |
| SE-02 | Changing a secret's value → update planned (HMAC differs); same value → no change. |
| SE-03 | Key rotation: old HMACs still compare equal; rewritten under the new key on next apply; `hmac-audit` lists rows still on the old key. |
| SE-04 | All keys lost → write-only fields shown "unknown", next apply resends them. |
| MG-01 | A store written by version N is read and upgraded lazily by N+1; N refuses to write a store touched by N+1. |

## G. Contract fixtures

| ID | Test |
|---|---|
| CF-01 | Every ```` ```json ```` block in these docs parses as JSON (illustrative fragments with `…` elisions are ```` ```jsonc ````); and: the IR example validates against `ir.schema.json`; `examples/buldoz.lock.example.json` validates against `lock.schema.json` and every entry key equals `sha256(JCS([kind, backend, args, source_hash]))`; `examples/plan.example.json` validates against `plan.schema.json` (resolving the IR and registry-entry schemas) and every embedded `entry_hash` matches; every `examples/registry-entry.*.json` and every `fake-registry/types/*` entry validates against `registry-entry.schema.json`; `examples/tfmap.example.json` and the fake bundle's `tfmap.json` validate against `tfmap.schema.json`, `examples/tf-address-map.example.json` against `tf-address-map.schema.json`, `examples/adopt-file.example.json` against `adopt-file.schema.json`, and each schema refuses a set of broken variants of its example (unknown codec, two transforms, an attribute of two kinds, a description, a settle without `of`, a property target without `parent_by`; an entry of two kinds, empty nodes, a malformed Terraform or Buldoz address, an unknown part); the fake bundle's entry hashes and root hash recompute from JCS and every referenced normalizer has vectors; `proto/buldoz/v1/extension.proto` compiles. The registry build enforces the semantic rules listed in `registry-entry.schema.json`'s description, and those of `tfmap.schema.json` (RG-15). |
| CF-02 | Backend contract: a backend passes the "contract kit" (identify/observe/apply/poll/import shape checks, error class mapping for a set of canned provider errors). Run against fake now (both modes), AWS in M2, a real Terraform provider in M5. A driver whose provider's lists lag a create declares `lag_s`: the checks searching for an object just created (by owner tags, `ListResource`) ask again for that long; the fake with `list_lag` passes with it and fails without it. ◆ Proposal: the kit calls the provider as the engine does: a `Throttled` answer (a `THROTTLED` error or `Partial` page; in plain mode a throttling diagnostic) is asked again after its `retry_after`, else a growing pause, for up to a minute (SQS answered `RequestThrottled` to a recover by `pid_expected` and to `ListResource`, M4 night of 12-17); a plain `ApplyResourceChange` is never asked again (no client token), and the error-class checks see injected classes as they come — ◆ (real AWS 12-23) but a plain provider's: it retries a throttled call inside (05 § Errors in fallback, Retries inside), so `plain_check_fault_diagnostics` expects a create throttled once to succeed. The fake with `fail(… Throttled, times=2)` on reads and searches passes; answers taken as they come, it fails. ◆ Proposal: every check deletes what it created, pass or fail (a failed delete there is a `KitCleanupWarning`: the object keeps its markers, a sweep finds it), and each check's stacks are its own (fixed stacks such as `kit-import`, reused night after night on a real account, grew into conflicts no rebuild resolves, buldoz-aws night of 12-17); against the fake, no object is left after any check, nor after a plain lifecycle failing on a lagging list. (18, M7.2) `check_permissions`, for a provider advertising `Capabilities.permissions` (a provider without it passes): one answer per query over every operation of every sample type, each requirement well formed, of the query's phase, with advertised condition kinds and no `write`/`tagging`/`permission_management` label for `resolve`/`observe`; every render covers every requirement (a document or `not_rendered`) under distinct names; `Permissions` and `RenderPermissionDocuments` make no cloud call (when the driver counts them, `call_count`); a check answers each requirement once. The fake passes; with `permissions(inject=<a write for observe>)` it fails. CF-01 compiles the new messages with the rest of `extension.proto`. ◆ (tf-aws step 6, hashicorp/aws) The plain checks hold for any Terraform provider: identity schemas required for every resource type, or only for the driver's sample types when it says `identity_schemas = "samples"` (tfplugin 5.10 makes them optional: hashicorp/aws has 594 of 1,775); the configure refusal step from the driver's `invalid_provider_config()` (skipped without it: a provider whose attributes are all optional refuses nothing); the lifecycle's identity from the create's `new_identity`, the import compared after the `ReadResource` Terraform sends next, the list step from the driver's `list_config(type, tags)` (the object among those listed; skipped without it when the list schema has no `tags`); `PlainKit(…, protocol=5)` drives a tfplugin5 provider (`buldoz_provider.tfplugin5.V5Channel`). The fake's driver keeps every check (its `invalid_provider_config()`: every attribute null). |

## WP. Wire protocol

Spec: [05 § Wire protocol](05-backend.md#wire-protocol).

| ID | Test |
|---|---|
| WP-01 | Engine starts the fake through the go-plugin handshake; a real provider binary installed from registry.opentofu.org (`hashicorp/random` 3.6.3, protocol **5**, zip SHA-256 checked against the registry and `SHA256SUMS`) starts without AutoMTLS and answers `GetMetadata`/`GetSchema`; with AutoMTLS it fails at the TLS handshake (05 caveat). Needs network: `BULDOZ_TEST_REAL_PROVIDERS=1`. |
| WP-02 | `Extension.Describe` → `UNIMPLEMENTED` selects plain mode; every operation then uses its tfplugin6 fallback (call log shows only tfplugin6 RPCs; every daemon call has `surface: tfplugin`, no client token); a run of every fake type converges; no overlay → refused. |
| WP-03 | Plain mode, degraded by design: crash at C3 on `fake:Slow` → no LRO resume; `recover` finds the object by `ListResource` + owner markers. EN-24/25 are replaced by this test in plain mode. |
| WP-04 | Plain mode, degraded: composite crash between steps → next plan re-diffs and re-applies the whole resource (EN-22 expects step resume only with the extension). |
| WP-05 | Plain mode, degraded: type without `ListResource` (the fake's `BULDOZ_FAKE_PLAIN_UNLISTED`) → refresh uses one `ReadResource` per row; `rebuild` reports the type as "not discoverable" (`coverage.not_discoverable`; RB-01 coverage drops accordingly). |
| WP-06 | Plain mode: diagnostics classified through the pattern table (a `Throttled` one: a throttle whose `retry_after` outlasts the provider's retry budget, answered at once, WP-16); an unmatched diagnostic → `Fatal`; EN-31 (AIMD) not applicable, concurrency cap respected. |
| WP-16 | ◆ **(proposal, real AWS 12-23)** Plain mode, retries inside (05 § Errors in fallback): a create, an update and a delete each throttled twice are one `ApplyResourceChange` each, carrying three daemon calls of their op, and the engine sees no error (EN-30: the run counts no throttle); a create answering `Transient` is sent once by the provider (the executor's lost-create path decides, WP-09), an update answering `Transient` twice is sent again inside; a read throttled twice is one `ReadResource`. Unit side (buldoz-python `test_surface_behaviour.py`): pauses (`retry_after`, else jittered 0.25 s doubling to 4 s), the 60 s budget and the caller's gRPC deadline, the last error's diagnostic, `Transient` rules per call (a delete's `NotFound` after a lost answer), no retry over the extension. |
| WP-07 | Plain mode: `whoami` through the curated identity data source; without one → run refused at the identity check; one provider instance per (backend, phase), each configured with that phase's credentials. |
| WP-09 | Plain mode, degraded by design — tests that pass with different expectations: EN-20 (no client-token identity: that row of the matrix is skipped), EN-30 and CR-05 (retries carry no `client_token`; a lost create is found by its markers, no duplicate), EN-40 (refresh cost per resource for types without `ListResource`), EN-41 and DR-05 (no `events`; freshness by `max_age` only). The extension-off run (`BULDOZ_TEST_EXTENSION=off`) re-runs the engine suites; every skipped test and its reason is listed in `conformance/plain_skips.py`. |
| WP-08 | The fake's tfplugin6 surface alone, driven by OpenTofu with a tiny config, creates/updates/deletes a `fake:Tagged` (proves Buldoz providers also serve Terraform): pinned OpenTofu release (zip SHA-256 checked against the pin and `SHA256SUMS`), provider found through `dev_overrides`; create → no-op plan → in-place update → no-op → destroy, checked in `tofu show -json` and in the fake cloud. Needs network: `BULDOZ_TEST_REAL_PROVIDERS=1`. |
| WP-10 | Plain mode, what Terraform providers do (the fake's `BULDOZ_FAKE_PLAIN_QUIRKS`, from hashicorp/aws, [tf-aws](../../plan/tf-aws.md)): a resource read by `id` only answers "gone" to a natural identity without `id`, and is found once the overlay's `read_id` fills it (read, natural key, recover, import, update, delete); list configurations differ per type (keys a list schema lacks dropped, a type's `{}` honoured) and carry no tag filter; list objects without tags are found by owner when the type is `list_complete: false` (each listed object read); absent list/set blocks are sent as empty collections (a framework-like resource refuses null); `default_tags` / `ignore_tags` touching a marker key are refused, literal or from the backend config; a dead provider's error quotes its stderr tail; a run of every fake type with these behaviours converges and plans nothing. |
| WP-11 | Plain mode, lean start: the first start caches the provider's schema answers under the key naming the binary and keeps the process that answered as the first (backend, phase) instance; the next start launches nothing and sends no RPC (plain marker), builds cty types per type on first use, and a provider allowing it is never asked its schema again; a damaged entry is fetched again; a provider without `get_provider_schema_optional` gets `GetProviderSchema` before `ConfigureProvider` on every process; with `BULDOZ_TEST_REAL_PROVIDERS=1`, the same with `hashicorp/random` (WP-01). |
| WP-13 | **(tf-aws step 5)** Plain mode, the provider's plan at plan time (the fake's `force_new:<Attr>` / `state_func:<Attr>` quirks): `plan_resource` answers the apply's request (`requires_replace`, planned values in the provider's spelling) and reaches no cloud; a change of a ForceNew-only attribute (not create-only in the registry) plans a replace, not an update the apply refuses, its dependent's input unknown; a StateFunc value applied once then plans nothing (no perpetual revert, no normalizer suspect), a respelling the provider takes as no change is a `record` sending nothing, a real change goes out in the provider's spelling; an unchanged object asks the provider nothing, creates are asked a dependency level at a time; a plan made without the provider's plan meets `requires_replace` at apply → `exceeded`, nothing sent, journal entry closed, the next plan replaces. Planner side (stub oracle, `planner/test_provider_plan.py`): suppression of a DiffSuppressFunc-like path, drift the provider takes as none (no strict finding), a possible replace on an uncertain unknown, planned defaults known to dependents, a refusal → `plan.provider`, a deferred request → engine diff + warning. |
| WP-12 | **(proposal, tf-aws step 2)** Acquisition, offline: a registry answering in the provider registry protocol's format (discovery, download metadata, `SHA256SUMS` and its detached signature, as recorded from registry.opentofu.org), signed by a test key made at test time and trusted through `signing_keys`; strict mode refuses an unpinned provider; resolve mode installs and writes the lock's `providers` entry with every platform the signed `SHA256SUMS` lists (`openbsd_386` included), `protocols` and this platform's executable; strict mode then makes no registry call and hashes nothing; `bdz apply` runs the installed provider; `bdz lock verify` re-hashes it; `bdz cache prune` keeps what the lock pins and removes other copies and their cached schemas (refused without a lock); a modified executable is refused by a plan and by `lock verify`. Installer rules (buldoz-python `test_install.py`): signature by an untrusted key, altered `SHA256SUMS`, a `packages` hash or registry `shasum` disagreeing with the signed file, a lock pin differing on any platform → refused before download; a tamper keeping size and mtime caught by ctime; a restored cache hashed once then trusted by its stamp; the recorded hashicorp/aws 6.75.0 answer pins its 15 platforms. |
