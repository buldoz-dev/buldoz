# 08 — Plan artifact and apply semantics

Answers open question 1: what a plan contains, what "applying a plan" is
allowed to do, and what happens when an unknown resolves at apply time into
something bigger than what was planned.

**(proposal)** — whole doc.

## Principles

1. **A plan is a contract, not a suggestion.** Apply executes the approved
   plan or less, never more. "More" (an extra replace, a path not shown) stops
   the resource; it never silently re-plans.
2. **The plan is self-sufficient.** Apply never re-runs synth and never needs
   the program, the lock file or the registry overlays: everything it needs
   is in the artifact. (CI: plan in the PR job, apply the artifact on merge.)
3. **Staleness is detected by preconditions, not by time.** Every state row
   and every observation the plan relied on is pinned.
4. **Unknowns are rare and explicit.** Partial evaluation resolves derived
   identities and ARNs; what remains is listed, with the worst case it can
   lead to (its *envelope*).

## Artifact

One JSON document (JCS), optionally zstd-compressed. File name
`<stack>.<hash12>.bdz-plan`. Its identity is `plan_hash` = hash of the whole
document. Apply refuses a file that is not stored as its JCS bytes, whose
name's `hash12` does not match its content, or (with `--expect-hash`) whose
hash differs — all before starting anything.

**Sensitive literals** of the program (HMACs without a `ref`) and values
derived from secrets travel in the file encrypted, in a top-level `sealed`
map under the stack's data key ([15 § Prototype decisions](15-secrets.md#prototype-decisions-step-14-proposals),
proposal, step 14); applying such a file needs the store keys (`secrets`
phase). A `--no-secrets` plan cannot seal them and is refused as a file
(`planfile.sensitive_literal`); in-process it still plans.

| Field | Meaning |
|---|---|
| `plan_version` | `1` |
| `nonce` | Random 128-bit value, base32. Used as associated data by `enc` fields in the plan ([15](15-secrets.md#everything-else-that-persists)); `plan_hash` cannot be, since it covers those fields. |
| `store_id`, `stack`, `subtrees` | Where it applies. Apply refuses any other store. |
| `inputs` | `ir_hash` (semantic), `lock_hash`, `registries`, `providers` (binary hash per backend kind, from the lock file, [13](13-cli-config.md#providers): for a plain Terraform provider installed from a registry, **◆ proposal** (tf-aws step 2), this platform's archive hash in `buldoz.lock` — the installer checked the cached executable against it, so neither plan nor apply hashes the executable; for a provider given as a command, the hash of its binary), engine version, `strict`, `refresh` mode, `no_secrets` (planned with `--no-secrets`: empty secret preconditions are intended). Apply refuses to start a provider binary whose hash differs. |
| `registry` | The registry entries this plan uses (types of its actions and of the rows it read, their normalizers), each with its entry hash; apply checks each entry against its hash (and the entry schema), only namespaces pinned in `inputs.registries`, and never needs the bundle or overlays on disk ([11](11-registry-format.md#build-output-bundle)). **(FN4)** Also, keyed by function ref, the function entries of the `fn` values left for apply (§ Unknowns), checked against their hash, function-entry.schema.json and its semantic rules ([20 § Unknowns](20-provider-functions.md#unknowns)). |
| `backends` | The backend instances of the actions and state rows, `{id: {kind, config}}` as in the IR: apply has no program to read them from. |
| `nodes` | Per acted IR node, what the executor needs **without property values**: `type`, `lifecycle` (without `replace_on`), `replace_on` resolved to plan values (each entry's hash is the row's `replace_on_hashes` at its index), `deps`, `refs` (addresses referenced per property, for registry consistency pairs), `sinks`, `adopt`, **(decided 12-23)** `sensitive_paths` (the node's program marks, sealed by the executor in what it records, [15 § Sensitivity](15-secrets.md#sensitivity)). |
| `created_at`, `expires_at?` | `expires_at` optional (org policy); staleness does not depend on it. |
| `preconditions` | See below. |
| `actions` | The DAG. |
| `unknowns` | Every unknown value, where it comes from, what it can cause. |
| `exports` | Export changes ([16](16-remote-values.md)): `{name, change: added|removed|changed, before?, after?, sensitive, readers: [{stack, run}], origin?}`; definitions only, never values. |
| `permissions?` | **(proposal, M7.3)** What applying this plan needs, `{requirements, coverage}` ([18 § In the plan artifact](18-permissions.md#in-the-plan-artifact)): present when the run asks for it (`[permissions]` `check` on or `record = true`, `--permissions-check`, `plan --check-permissions`; a plain plan computes nothing) and a provider of the plan serves the permissions capability; covered by `plan_hash`; never a check result, never a secret (refs and key ids only, no values). |
| `summary` | `counts` per action kind, `strict_findings` (`drift` · `reader_break` · `blocked` · ◆ `adopt_differs` under `--strict` (proposal, #40: an adopted object that differs from the program; never in a written artifact), [09](09-drift.md#--strict); `permission_denied` under `--check-permissions`, M7.3), `warnings`, `nonsensitive` uses with origin ([15](15-secrets.md#sensitivity)), `blocked` resources ([03](03-state.md#recover)). |

Full shape: [plan.schema.json](plan.schema.json); example:
[examples/plan.example.json](examples/plan.example.json).

Secrets are never in the artifact: secret and write-only values appear as
HMACs (same form as `applied_inputs`), so the plan shows "changes" without
showing the value — ◆ at any depth, in `after` and in each diff entry's
`before`/`after`/`observed` (review of 12-18, DX audit E1: a secret echoed
inside a map was written in clear as the drift's `observed`). Plain Terraform providers' sensitive prior/planned
attributes appear as `enc` fields ([15](15-secrets.md#everything-else-that-persists)).

### Preconditions

```jsonc
"preconditions": {
  "rows":   { "network/vpc": 12, "network/subnet:a": 7, "network/nat": "absent" },
  "foreign_rows": { "legacy": { "network/vpc": 12 } },
  "foreign_exports": { "core": 3 },
  "observed": { "network/vpc": { "hash": "sha256:…", "etag": null, "at": "…", "via": "bulk" } },
  "secrets": { "ssm:/demo/db-password": { "$t": "hmac", "k": "k1", "v": "…" } }
}
```

- `rows`: `content_version` ([03](03-state.md#resources)) of **every** row in
  the planned subtrees (or `absent`), not only the changed ones: a noop
  decision depends on a row as much as an update does. `content_version`
  ignores observation-only writes, so a `bdz refresh` between plan and apply
  does not make the plan stale; changed observations are caught by the
  observation check (apply step 5).
- `foreign_rows`: rows of other stacks the plan read — sources of moves
  between stacks ([14](14-stack-moves.md#plan)) and every row behind the IR's
  `stack_reads` ([16](16-remote-values.md)). Same staleness rule.
- `foreign_exports`: version of each other stack's export set read through
  exports ([16](16-remote-values.md)); a separate map so it cannot collide with
  a row address.
- `observed`: hash of the normalized observation each **action** was diffed
  against, with `at` and `via`. **(PP2)** None for an action of a type that
  cannot be read (`not_observable`): it was diffed against its row.
- `secrets`: HMAC of each secret value resolved at plan time, keyed by
  secret ref.

### Actions

```jsonc
{
  "id": "a7",
  "address": "network/subnet:a",
  "type": "aws:AWS::EC2::Subnet",
  "backend": "aws.paris",
  "kind": "update",
  "steps": ["tags"],
  "diff": [
    { "path": ["CidrBlock"], "class": "config", "before": "10.0.1.0/24", "after": "10.0.2.0/24" }
  ],
  "after": { "…": "…" },
  "envelope": "update",
  "after_actions": ["a3"],
  "reason": "config change",
  "origin": { "file": "network.py", "line": 18 }
}
```

| Kind | Meaning |
|---|---|
| `create` | New object. |
| `update` | In-place change, limited to the paths in `diff` (composites: to `steps`). |
| `replace` | Expanded at plan time into two actions `replace.create` and `replace.delete`, ordered by `create_before_destroy`; dependents' updates sit between them. Both carry `replace: {mode, generation, old_pid}`; `replace.delete` also carries the `pid` it deletes. |
| `delete` | Remove object (ordering from state `deps`). A delete of a deposed object carries its `pid` (the address alone does not identify it). |
| `release` | `retain_on_delete`: remove markers, tombstone. **◆** (simulation finding F12) The object deleted outside (`NotFound`): nothing to release, tombstone `vanished`. **◆** (F11) Also the source row of an alias whose object is observed absent, whatever its lifecycle ([14](14-stack-moves.md#source-deleted-outside)). |
| `move` | Alias: `from: {stack, address}` → this address. Rewrites the ownership markers and moves the row, within a stack or between stacks; never a create or delete ([14](14-stack-moves.md)). Follow-up changes are separate actions after it. **◆** (simulation finding F11) Not planned when the source's object is observed absent: a `create` here and a `release` of the source ([14](14-stack-moves.md#source-deleted-outside)). |
| `await_move` | Source side of a move between stacks (`moved_out`, row still live): no call, never a delete. |
| `adopt` | Import + write markers: one `update` sending the desired properties ([01 § Adopt](01-ir.md#adopt)). ◆ **(proposal, #40)** Its `diff` is what that update changes on the object found: the planner's read diffed two-way against `after` (class `config`, `before` = the value read, absent when the object has none), ownership markers (and an `address_field` the program leaves out) left out; empty when the object already matches. `bdz plan` prints it as an update's diff, or `the object matches the program` when empty. A plain provider's type is planned by the provider too (§ Planner rules): what it plans as it is drops out. A create-only path that differs is a warning (the update cannot change it). |
| `resume` | Composite in `partial`: run the listed unfinished steps. **◆** Also when the other paths only need a `record` (proposal, review of 12-18): a record would mark the steps applied; the last step writes every input. |
| `record` | State-only: "converged outside", write `A := D` without any call. Also a **lifecycle-only change** (reason `lifecycle change`): the fields the row keeps for deletion differ from the node's, and the row takes the node's `lifecycle` and `deps` (planner rules). |
| `revert` | Drift reverted (the default; `--strict` fails instead, [09](09-drift.md)). |

`envelope` exists only on `update`, `revert` and `record`; for the other kinds
the kind itself is the action. ◆ **(proposal, #40)** An `adopt`'s `diff` is
for review and `--strict` only: the apply sends `after` (01 § Adopt).

**(PP2)** `not_observable: true` marks every action of a type that cannot be
read ([19 § Not observable resources](19-project-providers.md#not-observable-resources):
registry `observe.selectors: []`): the engine planned it from the state row
alone (`O := A`) and trusts the row; `bdz plan` shows `[not observable]`
after its line. Drift diff entries also carry `observed`
(applied → observed → sent, [09](09-drift.md#display)).

`diff[].class` ∈ `config`, `drift`, `unverified` (after rebuild), `reset`
(removed from config), `lifecycle` (a row-only lifecycle change, paths
`["lifecycle", <field>]` or `["deps"]`; **(proposal)**). `before`/`after`
may be HMACs or unknowns.

`after_actions` are the edges of the execution DAG (action IDs). The executor
runs actions whose predecessors are done, under the backend's concurrency
limits.

## Planner rules

Implementation: `buldoz_engine.plan` (a pure function of IR, rows,
observations and registries), `.diff`, `.knowledge`. Clarifications the
implementation settled:

- **Diff granularity**: leaf paths. Maps are walked (tags compared per key,
  so foreign tags are left alone); lists are leaves (after their
  normalizers). Defaults stand in for absent top-level values on all three
  sides.
- **Removed from config without a default** → a `record` action (stop
  managing: the next applied state no longer holds the path); with a
  default → `update` with class `reset`. ◆ A top-level property covered by
  a composite step that declares a `reset` call
  ([02 § Composites](02-registry.md#composites)) is reset too:
  `update` with class `reset` (no `after`), the step in `steps`, run without
  the property so the provider calls the reset (`DeleteBucketLifecycle`).
  Only a path in `A` (applied by Buldoz) is reset: one set outside and
  never applied stays owned by others, and one gone from `O` as well is a
  `record` (converged outside). A step without a reset keeps stop managing:
  it has no call that removes the value (proposal, buldoz-aws#25 finding,
  12-19).
- **Drift on a create-only path** → replace (reverting needs a new object).
- ◆ **Replace order follows dependencies** (proposal, simulation finding F2,
  12-18): a resource replaced in a plan where a resource it depends on is
  replaced delete-before-replace is replaced delete-before-replace too. Its
  dependency deletes its old object after this one's (dependents first) and
  makes the new one before this one's, so a create-before-destroy here would
  wait for its own delete: a cycle in which every action is blocked, plan
  after plan. An explicit `create_before_destroy` there is
  `plan.replace_order`.
- ◆ **A retained child keeps its parent** (simulation finding F6): a
  parent removed from the program is deleted (a replaced one: its old
  object); a child of one of its collections ([02](02-registry.md),
  `exclusive` or `additive`) removed with it and `retain_on_delete` is
  released, and stays under the parent, whose delete then meets
  `DependencyViolation` at every apply (or, a delete that takes the
  children along, does not retain it after all). The plan is refused,
  `plan.retained_child`, naming both: keep the parent, or drop
  `retain_on_delete` from the child (one apply with it off, then remove
  it). A released child observed absent holds nothing; a retained parent is
  released too (no delete).
- **Lifecycle-only changes** **(proposal)**: when no property differs but the
  row's `lifecycle.protect`, `lifecycle.retain_on_delete`,
  `lifecycle.timeouts.delete` or `deps` (03: kept to plan and run the
  deletion once the node leaves the IR) differ from the node's, the planner
  emits a `record` (reason `lifecycle change`, diff entries of class
  `lifecycle`, path `["lifecycle", <field>]`, `["lifecycle", "timeouts",
  "delete"]` or `["deps"]`, envelope `record`). The executor writes the
  node's `lifecycle` and `deps` (from the artifact's `nodes`) without any
  call, journaled like every `record`. Every other action writing the row
  also refreshes both, an empty lifecycle included. The other lifecycle
  fields only matter while the node is in the IR, where its own copy is
  used, so changing them alone plans nothing. A lifecycle `record` is a
  planned change (`--detailed-exitcode` 2, [13](13-cli-config.md)), never a
  drift or `--strict` finding.
- **Not observable types (PP2, [19](19-project-providers.md#not-observable-resources))**:
  never read — observe serves each live row `O := A` (its applied inputs
  over the values its last apply returned), so the diff is desired vs
  applied, two-way, with no drift and no `--strict` finding; adopting one
  is `plan.not_observable`; its actions carry `not_observable`.
- **Replacement triggers (decided 12-23, 19 PP4-3)**: each resolved
  `lifecycle.replace_on` entry is compared with the row's
  `replace_on_hashes` entry at its index (03); every entry that differs,
  was added or was removed is a replace reason naming it —
  `trigger <n> (<label>) changed`, `trigger <n> (<label>) added`,
  `trigger <n> removed`, `<n>` 1-based, `<label>` the entry's ref
  (`<address>.<path>`), `secret <ref>`, `sensitive` (an HMAC or `enc`
  marker), or its value as JSON shortened to 40 characters (plan output:
  `replace: trigger 2 (db.endpoint) changed`). A row written before
  per-entry hashes (one `replace_on_hash`) gives the single reason `some
  trigger changed (the row keeps one hash for all of them; written per
  trigger from this apply)` when the whole list's hash differs; the apply
  writes `replace_on_hashes` (any action writing the row) and drops the old
  column. An unknown entry raises the envelope as before.
- **Tainted rows**: `replace` with reason `tainted`; **(PP2)** a row with
  `taint_reason` (03: `action interrupted`) is replaced with that reason,
  delete first whatever `create_before_destroy` says — the delete is the
  interrupted action's cleanup.
- **State upgrades (PP2, [19 § State](19-project-providers.md#state))**:
  before observe, a row of a project provider's type whose
  `provider_schema` is older than the entry's `schema_version` is upgraded
  through the worker's `UpgradeResourceState` (once per run), and the
  planner diffs the upgraded row; the plan says so in a warning per row
  and an apply writes the upgraded rows under its leases before any action
  (an observation-only write: `content_version` unchanged, approved plans
  stay valid; a plan file's apply upgrades the same way). A row newer than
  the code refuses the run.
- **`after`** holds plan values only: refs resolved or `unknown`, autonames
  resolved, secrets and literal values of sensitive/write-only properties
  as HMACs. Ownership markers are part of the desired tags.
- **`observed` precondition hash** = `digest({properties, absent})` of the
  observation the action was diffed against. ◆ (review of 12-18) Without the
  properties the row's cached observation holds encrypted (generated
  secrets, kept from the create's response): a read returns them hashed or
  not at all, so a plan served from the cache would otherwise never match
  the apply's read. Plan and apply leave them out alike.
- **Plain providers** **(step 5 of [tf-aws](../../plan/tf-aws.md#build-order))**:
  a plain provider's types are planned with its own `PlanResourceChange`
  too ([05 § plan_resource](05-backend.md#plan_resourcetype-prior_applied-prior_private-observed-desired--planned)).
  The planner stays a function of its inputs and these answers: pass 2
  runs a dependency level at a time; the creates and the updates its diff
  plans in a level are asked together, before the next level is diffed
  (dependents then see the planned values). Engine no-ops, records,
  lifecycle-only changes, registry replaces and moves are never asked.
  `requires_replace` → replace (a possible replace when the path's desired
  value is an uncertain unknown, or its prior value was sent null: no
  plaintext for an HMAC); paths the provider plans as they are drop out —
  the update becomes a `record` (reason `the provider plans no change`,
  A := D, no call) when the program changed them, nothing (no drift, no
  `--strict` finding) when they were drift only. Write-only paths and paths
  with an unknown desired value never drop out. A provider-replaced
  object's attributes stay unknown for its dependents (no plan of the new
  object). ◆ **(proposal, #40)** An adopt's update is asked too (the
  object read as the prior state, nothing applied, as the apply's import +
  update sends it) when the engine's diff of it — markers included — is not
  empty: paths the provider plans as they are drop out of the adopt's
  `diff`, its `requires_replace` is a warning, and its planned values are
  what dependents see of the adopted object. ◆ A request the plan cannot fill (`--no-secrets`, no store keys)
  is planned by the diff alone with a warning (`planned without the
  provider's own plan`), the apply deciding under the envelope rule.
- Planner errors (no artifact): `plan.invalid_ir`, `plan.registry`,
  `plan.unresolvable`, `plan.function` (FN2: a function call failed, [20 § Errors](20-provider-functions.md#errors)), `plan.provider` (a plain provider's `PlanResourceChange` answered an
  error, step 5 of tf-aws), `plan.protected`, `plan.retained_child` (◆ F6, § Planner rules), `plan.cbd_natural_key`, `plan.replace_order`,
  `plan.known_read_changed`, `plan.move_conflict`, `plan.moved_away`,
  `plan.adopt_missing`, `plan.not_observable` (PP2: adopting a type that
  cannot be read), `plan.adopt_file_mismatch` (**(decided 12-31, tf-import)**
  an adoption file entry the IR contradicts: [01 § Adopt](01-ir.md#adopt)), `plan.strict_findings` (the artifact is attached for
  display, never written).

## Unknowns

A plan value can be `{"$t":"unknown","from":{"address":A,"path":P}}`
(plan-only tag, never in IR or state). It appears only where partial
evaluation could not compute the value: provider-assigned identifiers of
objects created or replaced in this plan, and attributes the registry marks
as provider-computed — and secrets a `--no-secrets` plan did not resolve:
those carry the ref, `{"$t":"unknown","from":…,"secret":R}`, resolved at
apply with the `secrets` phase ([10](10-credentials.md#plan-without-secrets);
**(proposal, step 12)**).

◆ **(proposal, #40)** An object this plan **adopts** is an existing object:
the planner read it to check the adopt, and that read is authoritative.
Its attributes the program does not set are the read's values — its
read-only ones (an `AWS::Organizations::Account`'s provider-assigned
`AccountId`, an ARN), never its provider-computed ones (unknown, `certain:
false`: the apply always sends the adopt's update, markers at least) — and,
for a plain provider's type, the provider's plan of the adopt's update (a
planned value: known when it keeps it, unknown when it replans it), as for
an updated row. Before, every attribute of an adopted
object was unknown, and so every dependent value (a policy over its ARN,
an export of its id).

◆ **(proposal, review of 12-18)** A `cel` value ([01](01-ir.md)) over such
a value stays an expression: `{"$t":"cel","src":S,"env":{name: plan value}}`,
its env resolved as far as the plan can (an `unknown` among them), alone or
as an `interp` part. The executor evaluates `src` at apply once the
unknowns are filled (late binding), with the planner's CEL environment; a
sensitive binding makes the result its HMAC, as at plan
([15](15-secrets.md)). Replacing the expression by the unknown of its input
would send that input unchanged: `Output.json_dumps({"arn": a.arn})` over
an ARN made in this plan sent the ARN unquoted (invalid JSON, then a
perpetual diff). A `cel` whose env is known is evaluated by the planner, as
before. Its unknowns are listed in `unknowns` like any other.

A `fn` value ([01](01-ir.md#values)) follows the same rule: **(FN2)** a
call whose arguments are known is evaluated at plan, its arguments first
(bottom-up), memoized by argument hash — each distinct call once per plan —
and its result is the plan value, concrete in `after` like an autoname;
built-in `buldoz::` functions run in the engine, no process. A function
error is a plan error (`plan.function`, no artifact) naming the fn ref, the
call site, the address and the property path. **(FN4)** One over an
unknown stays `{"$t":"fn","fn":…,"args":[plan values],"origin"?}` in the
artifact (plan.schema.json `plan_fn`; also as an `interp` part, a `cel`
env binding, another call's argument), its unknowns listed with
`certain: false` — a function of a new value need not differ, so on a
create-only path it is a possible replace (`envelope: replace`), not a
certain one —, its function entry embedded in the plan's `registry`. The
executor evaluates it once its arguments are filled, before the action's
journal intent, memoized for the run; a failing call (or a sensitive
argument) fails the action, class `Invalid`, never retried, its dependents
blocked ([20 § Errors](20-provider-functions.md#errors)). **(FN3)** Provider functions are evaluated by the run's
process of their kind, batched per wave of each dependency level
(`CallFunctions`; one `CallFunction` per call on a plain provider).
[20 § Evaluation](20-provider-functions.md#evaluation-at-plan-time).

Each entry of `unknowns`:

```json
{ "value": { "address": "network/vpc", "path": ["VpcId"] },
  "flows_into": [
    { "action": "a9", "path": ["VpcId"], "effect": "replace", "certain": true }
  ] }
```

- `effect`: what the unknown can cause where it lands — `update` (ordinary
  path) or `replace` (create-only path, or a `replace_on` value).
- `certain`: the planner knows the value **will** differ (a new object always
  gets a new provider-assigned ID) → the action is planned as that effect
  outright. **(FN4)** Never for an unknown reached only through a function
  call's arguments (20 § Unknowns). `certain: false` (a provider-computed attribute that might keep
  its value) → the action's `envelope` is raised to the effect and the plan
  output says "may replace — depends on network/vpc.VpcId".

### Envelope rule (the answer to Q1)

Order: `noop < record < update(paths) < replace`.

At apply time, when an action's inputs become known, the engine re-diffs
that one resource with concrete values ("late binding"):

| Concrete result vs envelope | Behaviour |
|---|---|
| Smaller (noop, fewer paths) | Do the smaller thing. Report "narrowed" (a noop makes no call). |
| Equal | Proceed. |
| **Larger** (replace not in envelope, or a path not in `diff`) | **Stop this action**, mark it `exceeded`, block its dependents, continue independent branches. The run ends `failed` with "re-plan needed". |

A possible replace (`envelope: replace`) that does resolve to a replace is
also stopped as `exceeded` **(proposal)**: the action is an `update`, and a
replace needs the `replace.create`/`replace.delete` pair with its dependents
ordered between them, which only a plan can build. Approval made the
replace visible; the next plan carries it out. "Larger" is judged by
re-diffing the resource with the concrete values (same `diff_node` as the
planner) against the row; paths are compared by prefix with the plan's
`diff`. A `replace_on` value that was unknown is compared with the row's
`replace_on_hashes` entry at its index (a row with the old single
`replace_on_hash`: the whole list against it, "some trigger changed"). For a plain provider's type **(step 5 of tf-aws)** the
re-diff is completed by the provider's plan of the concrete values (its
`requires_replace` is a replace, the paths it plans as they are drop out,
as at plan time), and every update — unknowns or not — is planned by the
provider again just before it is sent: a `requires_replace` there (a plan
made without the provider's plan, or the provider changed since) sends
nothing and marks the action `exceeded`, its journal entry closed
(`abandoned`).

Consequences:

- A possible replace is always **visible at plan time**, so approval covers it.
- `protect` is checked against envelopes at plan time: a *possible* replace of
  a protected resource is a plan error, not an apply surprise.
- The planner errs towards wide envelopes only when it must (`certain: false`);
  registry `derive` coverage is what keeps envelopes tight.

## Apply

```
bdz apply <plan> [--expect-hash sha256:…]
```

1. Verify `plan_hash` (and `--expect-hash` if given — lets a PR comment pin
   the hash a reviewer approved). Verify `store_id`, `stack`, the embedded
   registry entries, and each provider binary against `inputs.providers`
   (before starting it). **(PP3)** A project provider's pin is its code
   fingerprint, recomputed from the checkout without starting its worker
   nor writing the lock; a mismatch is `planfile.provider_changed`
   ([19 § Fingerprint and lock](19-project-providers.md#fingerprint-and-lock)).
   **(FN4)** The providers checked and started are the backends' kinds and
   the namespaces of the provider functions whose entries the plan embeds
   (calls left for apply: a kind used only by them is started for them),
   followed by the function hash check ([20 § Hash check](20-provider-functions.md#hash-check));
   a built-in function version this engine does not implement refuses the
   file (`planfile.registry`) before anything starts.
   **◆ Proposal — authenticated plan files** (security review, 2026-12-17):
   the hash in the name proves nothing against someone who rewrites a plan
   and renames it after its new hash. `bdz plan` writes next to the file a
   `<file>.auth` sidecar (mode `0600`), `{plan_hash, key_id, mac}`, `mac` =
   HMAC-SHA256 under the run's HMAC key ([15](15-secrets.md#keys)) of
   `buldoz/plan-auth/v1 \0 store_id \0 plan_hash`. Plans live outside the
   store, and a plan job may not write to it ([10](10-credentials.md)), so
   the store key is the anchor, not a store record. At apply, once the
   store's HMAC key is known: a sidecar made with that key must match, else
   `planfile.auth_invalid` (even with `--expect-hash`); a missing sidecar,
   one made with another key, or no usable key → `planfile.unauthenticated`
   unless `--expect-hash` vouches for the content. No sidecar is written by
   a `--no-secrets` plan (no HMAC key) or by an older keyless store still
   on the public legacy key ([15](15-secrets.md#prototype-decisions-step-14-proposals)):
   apply those with `--expect-hash`. Copy the `.auth` file along with the
   plan (CI artifacts).
2. Refuse if a `runs` row already applied this `plan_hash` ("already applied",
   exit 4). A run that stopped at step 4 (`summary.aborted: stale plan`)
   does not count; re-applying it is stale again anyway. Nor does one
   refused at step 4b (`summary.aborted: permissions`, M7.3). ◆ **(proposal,
   correctness review 2026-12-18)** Nor does a run that stopped before its
   first action for another reason (`summary.aborted: not started`: its
   leases not acquired within the lock timeout, exit 5, or a store error
   before step 6): the run record exists from before step 3.
3. Acquire exclusive leases on `subtrees`, plus each move source address in
   its own stack, in `(stack, subtree)` order, releasing all on conflict
   ([14](14-stack-moves.md#locking)); run `recover` on them.
4. **Row check**: every `preconditions.rows` and `foreign_rows` entry must match. Any mismatch
   → abort before the first cloud call ("stale plan: N rows changed since
   plan", listing them). Cheap: one store read. ◆ **(proposal, correctness review
   2026-12-18)** So must the stack's own exports the plan changes: each
   still as the plan saw it (`before`; absent for `added`), else stale
   (`kind: export`): an older exports-only plan applied after a newer one
   would otherwise silently undo it. Publishing (end of the run) checks the
   same and writes nothing if it no longer holds (a warning).
4b. ◆ **(proposal, M7.3)** **Permissions check**
   ([18 § Pre-apply check](18-permissions.md#pre-apply-check)): with
   `permissions.check` = `warn` or `enforce` (default `off`: no call;
   `--permissions-check`
   for one run), the artifact's `permissions` requirements against this
   run's principals, through each provider serving `check`; no field or no
   such provider → nothing, no call. `enforce` and a non-contingent denial
   (or an `unknown` with `permissions.unknown = "fail"`) → abort before any
   mutating call (`apply.permissions_denied`, exit 1,
   `summary.aborted: permissions`; like step 4's, the run does not count as
   applied); otherwise warnings. `bdz apply` without a file runs this step
   alone on the field its plan step computed.
5. **Observation check**: bulk re-observe the resources touched by actions
   (bulk, so cost is per type, not per resource). An action whose observation
   hash differs is stopped (`changed since plan`), its dependents blocked; the
   rest proceeds. **(PP2)** Actions marked `not_observable` are skipped:
   nothing can be read, the plan pinned no observation for them. Where the provider has etags, the call-time precondition
   covers the gap between this check and the call.
6. **Secrets check**: resolve secrets, compare HMACs; a mismatch stops the
   actions using that secret (`secret changed since plan`).
7. Execute the DAG with late binding and the envelope rule. Rows the run
   reads but does not lease (`foreign_rows`, `--target` dependencies) are
   re-read right before late binding uses them; a changed `content_version`
   stops the action as `stale` (the step-4 check alone would leave a window).
8. Record the run with `plan_hash`, per-action outcome (`done`, `narrowed`,
   `exceeded`, `stale`, `failed`, `blocked`) and **(proposal)** the export
   changes written (`summary.exports: [{name, change}]`).

`bdz apply` without a plan file = plan, show, confirm, apply in one process,
same artifact in memory. Steps 4–6 are skipped there **(proposal)**: the
rows and observations are those just read under the same process, and the
call-time etag precondition (05) covers the gap; the envelope rule applies
the same way.

Implementation: `buldoz_engine.planfile` (write, load, `EmbeddedRegistry`),
`buldoz_engine.apply.apply_plan`, `python -m buldoz_engine plan|apply`.

## Replace and deposed objects

Replace keeps two physical objects for one address for a while (always with
CBD, briefly without). The row-level protocol, journal entries and recover
rules are in [03 § Replace](03-state.md#replace); in the plan:

- `replace.create` (CBD): the new object is created with the normal markers
  (and, for autonamed types, the next generation's name); the row's pid
  becomes the new one and the old one moves to `deposed` in the same row
  write.
- `replace.delete` deletes the deposed object and removes it from the list.
- A crash in between leaves a `deposed` entry; the next plan contains a
  `delete` action for it (kind `delete`, `reason: deposed`). **◆**
  (proposal, review of 12-18) Like `replace.delete`, it runs after the
  ready action of every dependent of the address (and after the delete of
  a removed row naming it in its `deps`): until they are updated, they may
  still reference the old object. **◆** (simulation findings F16, F17) It, and
  `replace.delete`, also run after the dependents' own old-object deletes
  (a dependent replaced too still references this old object until then),
  and the deletes of one address run one at a time (each rewrites the row).
- Both objects carry the same address marker. With state, that is
  unambiguous; after a state loss, `rebuild` reports it as a conflict
  (RB-03) and never picks one.

## Plan display

`bdz show <plan>` renders deterministically from the artifact: grouped by
action kind, drift separate from config changes, unknowns with their
envelope, `origin` file:line for every action. **(proposal)** The summary
line counts the `exports` changes with the actions (`Plan: 0 resource
changes, 1 export change.`): a plan changing only exports is a planned
change ([13](13-cli-config.md#exit-codes-all-commands)), and its apply runs
the executor for them (whole-stack plans only, [16](16-remote-values.md)).
`summary.counts` stays per action kind. The renderer is not part of
the contract; the artifact is.
