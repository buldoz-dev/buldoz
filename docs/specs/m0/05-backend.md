# 05 — Backend contract

A backend turns engine requests into provider calls for one `kind` (`aws`,
`fake`, later `azure`, `gcp`, and any Terraform provider). It has **no hidden
state**: every piece of information it needs across calls comes back through
the arguments, the only exception being the opaque `private` blob the engine
stores for it.

This doc defines the **semantics** (the operations below). On the wire, every
backend is a provider process speaking the Terraform plugin protocol
(tfplugin6), and Buldoz's own providers add an extension service; there is
**one** client in the engine and no separate "Terraform adapter" backend
([§ Wire protocol](#wire-protocol)). A **project provider** — written in the
project's own code — is served through the same contract and wire protocol
by an SDK host process ([19](19-project-providers.md), design).

## Operations

Every request carries `phase` (`resolve`, `observe`, `secrets`, `apply`) and
the backend uses that phase's credentials ([10](10-credentials.md)).

| Op | Req | Purpose |
|---|---|---|
| `describe` | ✓ | Capabilities and limits. |
| `whoami` | ✓ | Identity behind a phase's credentials; checked against backend config ([10](10-credentials.md#identity-check-whoami)). |
| `update_credentials` | ✓ out-of-process | Receive short-lived credentials for a phase ([10](10-credentials.md#backend-contract-impact)). |
| `identify` | ✓ | Compute or find a resource's identity. |
| `validate` | ✓ | Provider-level checks on desired properties. |
| `observe` | ✓ | Batch reads. |
| `plan_resource` | | Provider-side planning (needed for Terraform providers). |
| `apply` | ✓ | One mutation: create, update, delete, or one composite step. |
| `poll` | ✓ if any type has LROs | Advance a pending operation. |
| `import` | ✓ | Read a resource by identifier for adoption. |
| `events` | | Change feed for freshness. |
| `owned_types` | | ◆ Proposal: the types holding objects with our ownership markers, from a provider-wide tag index, in one call ([§ owned_types](#owned_typesstore_id-stack--types-complete_for)). |
| `lookup` | | Data sources for synth lookups ([06](06-synth-rpc.md)). |
| `call_function` | with declared functions | Pure declared functions, evaluated by the engine at plan time, batched ([20](20-provider-functions.md), FN3), and at apply for calls over values known only then (late binding, FN4: one request per call); no phase, no credentials; `describe` names each function's entry hash (`functions`, [20 § Hash check](20-provider-functions.md#hash-check)). |
| `put_secret` | | Write a generated secret to a sink ([15 § Sinks](15-secrets.md#sinks)). |
| `secret_meta` | with `put_secret` | The pid and generation tags of the secret at a sink URI, never its value (recover of a `sink` entry, [03 § Recover](03-state.md#recover)). |

### `describe() → Description`

```yaml
kind: aws
contract: 1                       # backend contract major
config_schema: {…}                # validates IR backends[*].config
identity_config: [partition, account, region]   # config fields that are part of pids; only these form the
                                  # backend "config hash" (03): changing another field never forces a replace
types: { "aws:AWS::S3::Bucket": { registry: "sha256:…" }, … }
capabilities: { plan_resource: false, events: false, lro: true, unowned_since: true, sink_schemes: [ssm, secretsmanager], owned_types: true, observe_progress: true }
ownership_codec:                  # see 03 § Ownership codec — provider-wide DEFAULT only; the codec of a
                                  # backend instance is the one WhoAmI returns (it can depend on the account)
  keys: { managed_by: "buldoz:managed-by", stack: "buldoz:stack", address: "buldoz:address" }
  value_charset: "[\\p{L}\\p{Z}\\p{N}_.:/=+\\-@]"
  value_max: 256
  case_sensitive: true
pid_format: "aws/<partition>/<account>/<region|->/<type>/<primary>"   # documentation; pids are opaque to the engine
concurrency:                      # the executor's per-backend limits
  max_inflight: 32
  rates: { "ec2:mutate": 5/s, "ec2:describe": 20/s, "iam:*": 10/s }
  op_family: { "aws:AWS::EC2::VPC": { create: "ec2:mutate", observe: "ec2:describe" } }
```

The executor owns rate limiting and concurrency; backends report `Throttled`
and never sleep-retry internally — over the extension. A provider's
tfplugin6 surface does retry inside ([§ Errors in fallback](#errors-in-fallback),
Retries inside).

**◆ Proposal** (2026-12-18) — `types[t].registry` (`TypeInfo.registry_entry_hash`)
is the entry hash ([11](11-registry-format.md#build-output-bundle)) of the
registry entry the provider builds its calls for `t` from. The engine
compares it, for every type the run uses (a run: the types of the program's
resources and of the rows it may act on; an apply of a plan file: the
entries embedded in the plan; a rebuild: every type of its bundles), with the
entry hash it plans or applies with, and refuses the run before any call
for those types when they differ ("provider `<kind>` serves registry entry
`<h1>` for `<type>`, the plan uses `<h2>`"): the provider loaded another
package or bundle than the engine (a stale install, another import path),
and would build its calls from another entry — e.g. drop a property its
entry calls read-only that the plan sends. So that a provider uses the
engine's entries — a project layer ([11 § Layers](11-registry-format.md#layers))
included — the engine starts it with `BULDOZ_<KIND>_REGISTRY` (the backend
kind upper-cased, other characters than `A-Z0-9` → `_`) naming the bundle
directory it uses for that namespace: in a run and a rebuild the opened
bundle, at the apply of a plan file a bundle written from the entries the
plan embeds (temporary, removed after the apply). A Buldoz provider loads
its entries from that bundle when the variable is set (`buldoz/aws`:
`BULDOZ_AWS_REGISTRY`). A value the provider's `[providers]` `env` (or
`pass_env`) sets wins, and is checked like any other. Types the provider
does not list, or lists without a hash (a plain Terraform provider: the
engine builds those entries itself), are not compared.

A **project provider** ([19](19-project-providers.md)) also sets
`TypeInfo.entry`: the compiled registry entry itself, which the engine reads
at resolve (and only then) to generate the namespace's bundle
([19 § Types and the registry](19-project-providers.md#types-and-the-registry));
`registry_entry_hash` is that entry's hash and is compared as above.
Packaged providers leave `entry` unset.

### `identify(type, desired, backend_config, mode) → Identity`

`mode`:

- `plan`: return the pid if computable from desired properties (`derived`
  identity) or `unknown_until_create`. The engine does not ask it for an
  `assigned: provider` identity ([02 § Identity](02-registry.md#identity):
  known only after create), whose answer can only be `unknown_until_create`.
- `recover`: given a journal intent (`client_token`, `pid_expected`, the
  journaled `identifier` as a hint, ownership tags, time window, and
  `exclude_pids` — the old object during a replace, [03 § Replace](03-state.md#replace)),
  find the object if it exists → `Found(identifier) | NotFound |
  Ambiguous([identifier…])`. Every clue the provider can use counts (the
  candidates are the union): a provider whose API can filter by idempotency
  token (EC2's `client-token` filter, Cloud Control request status) uses the
  `client_token`; the fake does, for its client-token types.

### `validate(type, properties, backend_config) → Diagnostic[]`

Properties may still contain `unknown` markers (planner values not yet
known); validate MUST skip, not fail on, unknown fields.

### `observe(requests[]) → stream of Observation`

Requests are grouped by the engine; the backend chooses the calls.

| Selector | Meaning |
|---|---|
| `by_ids: [identifier…]` | Read these. |
| `by_owner: {store_id, stack}` | Every object of the type carrying our ownership tags (bulk `Describe*` with tag filter). |
| `children_of: {parent pid, collection}` | Every child, owned or not. |
| `by_natural_key: [{…}]` | Find by unique name. |
| `unowned_since: {since}` | Optional: objects of the type **without** our markers created after `since` (orphan-suspect search, [03](03-state.md#recover)). Backends that cannot answer say so; recover then reports that suspects cannot be listed. |
| `inventory: {filter}` | Unowned resources for lookups. |

Observation:

```yaml
pid, identifier, type
properties: {…}          # in the registry schema, NOT normalized (engine normalizes)
tags: {…}
etag: "…"?               # provider version if any
created_at: …?           # when the provider says (needed by unowned_since)
observed_at: …
via: bulk | read
```

Plus `Absent(identifier)` for requested ids that do not exist,
`Partial(error)` when one page fails, and `Done(selector)` when a selector
has been read completely: the engine concludes absence only from selectors
that reached `Done` without `Partial`.

**A failed stream** (decided, Antoine 12-26; buldoz-aws real AWS 12-25). An
`ObserveBatch` RPC that fails before a request's `Done` (the call timeout
or the silence timeout below passed, the plugin is gone) leaves that request
`Partial`, its error the failed RPC's class as for `Apply` and `OwnedTypes`
(`DEADLINE_EXCEEDED`, `UNAVAILABLE`, the silence timeout: `Transient`;
another status: `Fatal`; code `rpc:<status>`, `rpc:SILENCE` for the silence
timeout), what the stream had answered kept. It is never an error out of the
read: the read retries below (and `rebuild`'s owner sweep) take a
`Transient` one like any other. (A Cloud Control `ListResources` answered
after ~38 s; the sweep's stream passed its 30 s and the uncaught
`DEADLINE_EXCEEDED` ended `state rebuild`, the sweep's other listings
cancelled.)

**Silence timeout** (decided, Antoine 12-26). A listing's length grows with
the account (pages, one read per listed object, a cloud's own slow list
handler), so a deadline on the whole stream fails a listing that is slow but
moving. A provider declaring `capabilities.observe_progress` sends
`Progress{steps}` at least once per page or listing step of each request
(per cloud call: a page, a read of a listed object) besides its answers. Its
`ObserveBatch` has no deadline on total time, and no cap however long a
stream keeps progressing: the engine ends the stream only once **60 s**
pass without any message (`Observation`, `Absent`, `Partial`, `Done` or
`Progress`), and the requests without `Done` are then `Partial`,
`Transient`, `rpc:SILENCE` (above). 60 s is botocore's read timeout: one
slow AWS call (a Cloud Control handler answered after ~38 s) never cuts the
stream; a call longer than that fails in the provider first. `Progress`
changes nothing else: it carries no data. A provider without the
capability (or an older one) is read as before: the call timeout covers the
whole stream. An older engine reads neither the capability nor `Progress`
(an unset `oneof` to it, skipped) and keeps the call timeout on the whole
stream.

**◆ Reads from the last provider state** (proposal, step 6 of
[tf-aws](../../plan/tf-aws.md#build-order), hashicorp/aws on Floci,
12-19). A plain Terraform provider's `ReadResource` starts from the state it
is sent: an SDKv2 resource keeps from it what no API returns (config-only
attributes such as `force_destroy` on `aws_s3_bucket`, `timeouts`) and the
spelling of an equivalent value (IAM's policy JSON). Terraform sends the
prior state; so does the engine for a **refresh of a row's object** — the
planner's reads (`by_ids`, and the read of each listed object of a type
whose list objects are incomplete), `bdz refresh`, a plan file's
observation check (08 § Apply step 5, so both reads compare) and the
executor's re-read of an object it just wrote: `current_state` is the row's
last provider state (its `observed`, as the last apply or read returned it,
with the row's identity), `private` the row's `private`. Stored secrets as
SC-12 does for plans, with one rule at plan and at apply: an `enc` field
decrypted when the run holds the store keys (else null), an HMAC null (what
the identity-only read sends; an `enc` path is outside the observation hash
anyway). A prior the current schema cannot encode (a provider upgrade) is
dropped. Every other read — rebuild, import, `identify`, adopt targets —
sends a state built from the identity alone. A **listed** object starts
from no state (`ListResource`): one that lacks a value the row applied and
its last state holds is read again by identifier, from that state (one
read per such object; an object lacking nothing costs nothing more). The
prior travels inside the engine only (the plain layer is engine code):
nothing of it is on the buldoz.v1 wire, and Buldoz providers' reads are
unchanged. (WP-15)

**◆ Read retries** (proposal, real AWS 12-18). A request answered `Partial`
whose every error is `Transient` or `Throttled` (and none asks for a
credential refresh, which gets its one refresh-and-read of 10 § Expiry) is
read again by the engine before the observation counts as incomplete — one
flaky read (a connect timeout, a throttled `Describe*`) must not make
`--strict` refuse a cron's plan. The budget is the executor's
([§ Executor details](#error-taxonomy)): at most `max_attempts` reads in
all (default 8), each pause `retry_after` when the provider gives one,
else a jittered backoff (uniform in `[0, min(retry_cap, retry_base ·
2^attempt)]`, defaults 0.05 s and 2 s; **◆** (real AWS 12-28) when an
error is `Throttled`, `[0, min(throttle_retry_cap, throttle_retry_base ·
2^attempt)]`, defaults 0.25 s and 4 s, the plain kit's pauses of
[§ Retries inside](#errors-in-fallback): ≤ 19.5 s over 8 reads, ~10 s
expected — the connect-timeout scale, ≤ 7.1 s and ~3.5 s, re-sent IAM
role listings, each ~20 calls, into an account-wide throttle that
outlasted it, and four `--strict` runs refused); a read made under a lease (the
executor's re-reads during an apply) never pauses past the lease's
deadline minus its margin (04 § Time). Only what failed is sent again: the
requests of the batch that came back complete are not, and a `by_ids`
request sends only its identifiers left without an answer (neither an
`Observation` nor `Absent`) or named by an error's `identifier` (a provider
may name the item a per-item read failed on; the plain-provider fallback
does, for its parallel `ReadResource`s); answers already given are kept
(an object read twice: the later answer). Any other selector — a listing,
whose partial answer proves nothing about what it did not return — is read
again whole. Errors still there when the budget is spent carry `attempts`,
and the plan names the read: `--strict: incomplete observation (<backend>
<type> <selector>: Throttled ThrottlingException after 8 attempts)`, the
same reason in the plan's warning without `--strict`. Every retry is a log
line (`bdz -v`). There is no rate limiter on plan reads (the AIMD limiters
are the executor's and `rebuild`'s); `rebuild`'s owner sweep retries its
listings itself, through the op family's limiter (RB-12), with the same
budget.

### `plan_resource(type, prior_applied, prior_private, observed, desired) → Planned`

Optional. Returns `planned_properties` (with unknowns), `requires_replace:
[paths]`, `private`. The engine still does its own three-way diff and only
uses this to learn provider computations it cannot derive (Terraform's
`PlanResourceChange`).

**Plain providers (step 5 of [tf-aws](../../plan/tf-aws.md#build-order)).**
A tfplugin schema does not say which attributes force a new object
(SDKv2 `ForceNew`, framework `RequiresReplace`), which defaults the
provider fills, or which spellings it takes as equal (`StateFunc`,
`DiffSuppressFunc`, order-insensitive sets); `PlanResourceChange` does. The
planner asks it — on the backend's `observe` instance (a plan holds observe
credentials only), with the request the apply will send (same builder) —
for every **create** and every **update its own diff plans** of a plain
type, and for nothing else: no call for an engine no-op, a `record`, a
lifecycle-only change, a replace the registry already forces, or a move
(08 § Plain providers). Requests of one dependency level go out together,
in parallel, each backend kind within its `max_inflight`. The answer:

- `requires_replace` on an update → the action is a replace (a possible
  replace, envelope `replace`, when the path's desired value is an
  uncertain unknown or its prior value could not be given);
- paths the engine sees changing that the provider plans as they are drop
  out of the diff (an update left with none is a `record` of D, or nothing
  when only drift was left) — write-only paths and paths whose desired
  value is unknown never drop out;
- the planned values (unknowns included) are what dependents see of the
  object: a default the provider fills is known, an attribute it replans
  is unknown. Sensitive and write-only attributes are compared and dropped
  before anything reaches the plan (only "unchanged or not" is kept).

An error diagnostic refuses the plan (`plan.provider`, 08): the apply would
have failed the same way. The prior state is sent with its sensitive values
as the provider stored them (SC-12): an `enc` field decrypted with the
stack's data key, an observed HMAC of the row's stored secret by that
secret, an HMAC whose plaintext the run holds by it, anything else null (the
path is then never a certain replace). A request needing a value the plan
cannot have (`--no-secrets`: no data key, no secret values) is **deferred**:
planned by the engine's diff alone, with a warning; the apply plans it with
the provider before sending anything (08 § Envelope rule). Nothing new goes
into the plan file: the apply's own `PlanResourceChange` re-derives what was
suppressed.

### `apply(request) → Done | Pending | Error`

```yaml
op: create | update | delete
step: "versioning"?            # composites: exactly one step per call
type, backend_config
identifier?                    # absent on create
desired: {…}                   # fully resolved, secrets resolved (in memory only)
prior: { applied, observed, private, etag, owned_tags }   # owned_tags ◆: 03 `owned_tags` (§ Tags below)
ownership_tags: { "buldoz:managed-by": …, … }   # already encoded by the engine with this backend's codec
client_token: "…"
deadline: …                    # from lifecycle.timeouts
```

- **Tag on create.** On `create`, if the type declares `tag_on_create`, the
  backend MUST send `ownership_tags` (plus user tags) in the create call
  itself (`TagSpecifications`, `Tags` parameter). If it cannot, it creates,
  then tags in the same `apply` call, and the engine knows from the registry
  that the type is exposed to the create-then-tag gap. **◆** (simulation
  finding F5) A tag call that fails after the create made the object
  (in `apply`, or in the `poll` that sees a pending create finish) MUST
  answer the error with that object's **`identifier`** (`Error.identifier`):
  the engine keeps the object, never creates it again. A retryable class →
  the next attempt tags it (an `update` sending the tag property only, a
  composite's `tags` step); a definite one → the row records it with the
  markers missing (03 § Write protocol), which the next apply writes. A
  create-then-tag type with no client token, no natural key and no
  derived identity (`fake:TaggedLate`) has nothing else to find that
  object by.
- **Tags ◆** (simulation finding F8). `prior.owned_tags` are the tag keys
  the engine wrote before (03 `owned_tags`, the markers included). Tags not
  in it are another tool's and survive every write (03 § Ownership markers):
  a separate tag API untags only owned keys the program dropped; a
  **put-style** tag write (one call replacing the whole set: a composite's
  `tags` step, S3 `PutBucketTagging`) reads the object's tags and sends them
  without the owned keys the program dropped, plus the desired ones; a
  cloud whose write merges instead keeps the dropped keys, which the
  provider removes after it. An engine that does not send `owned_tags`:
  the keys of `prior.applied`'s tag property stand for them.
- **Delete prior (PP2).** A `delete` carries the row's last state as
  `prior` — `applied` (its `applied_inputs`), `observed`, `private` — and a
  deposed object's delete its own (`deposed[].applied`, 03): what to tear
  down once the node left the program (a project provider's
  `delete(identifier, prior, ctx)`, `bdz.Command`'s delete command,
  [19 § Authoring](19-project-providers.md#authoring)). The identifier may be
  absent: the row of a not-observable type whose create was interrupted
  has none, and its cleanup delete still runs (19 § Not observable
  resources). A plain provider gets no `prior` on delete (its layer reads
  the object). A provider that ignores it loses nothing. **(decided 12-23,
  19 PP4-1)** `prior.applied` keeps sensitive values as HMAC markers —
  except in a **project provider's** delete: the engine re-resolves each
  marker that keeps its `ref` through the run's secret store at delete
  time and sends the plaintext, in memory only (a delete command gets its
  secrets back; [19 § Secrets](19-project-providers.md#secrets)). A ref
  that cannot be resolved fails the delete (`Fatal`, `SecretUnavailable`).
- **Nested members ◆** (O-20 of buldoz-aws, 12-18). `prior.applied` is the
  row's `applied_inputs` (sensitive values as their HMAC markers, but see
  the delete of a project provider above; empty after
  a rebuild or an import: `applied_unknown`). A provider whose change
  detection keeps the observed members of an object the program does not
  name (03 § three-way diff: `D=· A=·` is another's) tells them from the
  members the program removed (`D=· A≠·`) by their presence in
  `prior.applied`: a removed member is sent removed (or at its default), one
  never applied keeps its observed value. Only presence counts, never a
  value (an HMAC stands for a secret). Without `prior.applied` the provider
  keeps every observed member, as before.
- **Preconditions.** If `prior.etag` is set and the API supports it, the
  backend sends it; a mismatch is `PreconditionFailed`.
- **Deadline ◆** (proposal, review of 12-17). `deadline` is the action's:
  `lifecycle.timeouts[op]`, else the registry's `timeouts[op]`, else 30
  minutes. A provider that waits inside the call (a resource settling) stops
  waiting at it: it answers `Pending` when it can resume the wait in `poll`,
  else `OperationInProgress`. The engine's RPC lasts until the deadline plus
  one ordinary call timeout (30 s), never the ordinary timeout alone. An
  `Apply`/`Poll` RPC that fails without an answer (`DEADLINE_EXCEEDED`,
  `UNAVAILABLE`: `Transient`; another status: `Fatal`) and an LRO still
  pending at the deadline have an **unknown outcome**: the mutation may have
  happened. A create with an unknown outcome is never journaled `failed`:
  the executor asks `identify(recover)` once and, finding its own object,
  records it; else the entry and the `creating` row stay open for `recover`.
  **◆** (proposal, review of 12-18) A create's outcome is also unknown
  when **any** attempt of its entry may have made the object (a `Transient`
  or `OperationInProgress` answer, then retries that gave up, whatever the
  last error) and once the provider accepted it (`Pending`): a poll that
  fails leaves it unknown. This holds for every idempotency — a client
  token is no recover clue — and recover reports orphan suspects for
  tagless client-token types as for non-idempotent ones. The planner adopts
  an object observed at an address without a row when it carries this
  store's, stack's and address's markers (the object of a create whose
  entry recover abandoned before it became visible), never creating a
  second one.
- **Definite errors ◆** (proposal, review of 12-17). A create answering an
  error of any class but `Transient` and `OperationInProgress` has left no
  object — unless the error names it (`identifier`: its tag call failed,
  above). **◆** (simulation, plain mode, seed 40) An `identifier` in a
  create's error means the object exists **whatever the type's tagging**:
  a `tag_on_create` type's create that made its object and then failed (a
  plain provider's read-back after the create, § Errors in fallback) is
  kept in the row like a create-then-tag one, never created again; only
  the lookup of an object the error does not name is for create-then-tag
  types. Otherwise a provider that made the object and then saw it fail while
  waiting for it (AWS: a Lambda function reaching `State: Failed`) deletes it
  before answering. `OperationInProgress` on a create means the object may
  exist, not yet settled (the provider stopped waiting at the deadline):
  when the executor stops retrying such a create (or a `Transient` one), it
  asks `identify(recover)` once and records the object it finds. Otherwise the executor's next attempt (a consistency
  pair retries `Invalid`) would find the failed object carrying its markers
  and record it as created. A rollback that fails is named in the error's
  message (the object is left to the user).
- `Done { identifier, properties?, private? }` — `properties` when the
  response carries the new state (saves a read; `observed_via = apply`).
- `Pending { lro_token, identifier?, retry_after }` — `identifier` as soon as
  known (lets recover find the object without the token, and the executor
  read it instead of sending a lost create again: § poll).

### `poll(lro_token, deadline) → Done | Pending | Error`

Same result shapes as `apply`. The token is an opaque string the engine
journals; it MUST survive a process restart (no in-memory handles).
(proposal, M3) It MUST also be self-contained: `Poll` carries the backend
config, but a provider must not need anything beyond the token to find the
operation again (the AWS provider encodes partition, account, region, op,
type, Cloud Control request token and, for a delete, the identifier). A token
the provider no longer recognizes (operation history expired) is `NotFound`:
`recover` then falls back on `identify` with the journal's clues.

**◆ Lost operation** (proposal, review of 12-18 follow-up). A token still
answering a retryable error (`Throttled`, `Transient`, `OperationInProgress`)
once the poll's retries are spent ([§ Executor details](#error-taxonomy):
same budget, before the deadline) names an operation the provider lost — it
restarted and forgot an in-memory request — or one that ended `FAILED` with a
retryable code (Cloud Control's `ErrorCode` `Throttling`,
`ServiceInternalError`, `ResourceConflict`): polling it again cannot end. The
executor sends the operation again, with a **new client token** (the n-th
re-send: `hash(run_id, address, op, step, n)`; the first one would give back
the failed request), at most `max_attempts` times and never past the
deadline:

- **update, composite step, delete**: sent again as they are (put-style; a
  delete answering `NotFound` is done). An update sent with an `etag` re-reads
  the object first and sends the etag it has now: the lost update may have
  been applied.
- **create, an identifier known** (a `Pending` named it): never sent again.
  The object is read by that identifier: present, it is the create's result;
  absent, the outcome is unknown (§ apply: the entry stays open for recover).
- **create, no identifier known**: sent again only for a type whose objects
  prove they are this address's (`tag_on_create` with a tag property: the
  markers) or that the cloud refuses twice (`idempotency: natural_key`), and
  only after the lookup of a lost create answer (markers, client token,
  natural key; `observe.lag` waited for) found nothing. Any other type is not
  sent again (outcome unknown): a second object could not be told from the
  one the lost operation may have made.

The re-send is journaled before it is sent ([03 § journal](03-state.md#journal--authoritative-append-mostly)
`resends`, the lost `lro_token` cleared): recover never polls a dead token,
and a crash before the new token is journaled leaves a `pending` entry
without one, resolved by the `intent` rules. The gap left: a create the
provider lost while the cloud still runs it, its object not yet visible to
the lookup. A provider whose operations can outlive its process names the
identifier in `Pending` as soon as it knows it; a type whose lists lag
declares `observe.lag`.

### `import(type, identifier) → Observation + private`

For adoption (`adopt`, [01](01-ir.md#adopt)). Does not write tags; the engine plans a tag
update afterwards (an `adopt` journal entry).

### `events(cursor) → [Event], cursor`

Optional. `{pid, kind: changed|deleted, at}`. Used only to invalidate
freshness; never trusted as the content of a change. A cursor-based pull,
not a stream, so the provider keeps no state and the cursor survives
restarts. `cursor_expired` (history lost) makes the engine treat every row
of that backend as stale.

### `owned_types(store_id, stack) → {types, complete_for}`

**◆ Proposal** (rebuild speed-up, 2026-12-16). Optional; served only when
`capabilities.owned_types` is true. Finding behind it: a `bdz state rebuild`
against the AWS provider (~1,700 Cloud Control types, several hundred
list-capable) made ~584 `by_owner` listings one after another, took ~3
minutes and was throttled; the nightly cleanup paid that per leftover stack.

```yaml
request:  { store_id, stack }      # encoded with the instance's codec, compared as-is (like by_owner)
response:
  types: [type…]                   # types with ≥ 1 object of this backend instance carrying BOTH markers
  complete_for: [type…]            # types this answer is complete for
  error?                           # the index could not be read
```

- One call per backend instance, whatever the number of types, answered from
  a provider-wide tag index (AWS: the Resource Groups Tagging API
  `GetResources` with `TagFilters` on `buldoz:managed-by` and `buldoz:stack`,
  resource ARNs mapped back to registry types; global types included).
- `complete_for` lists only the types whose objects the index is known to
  hold: a type the index does not cover (a service the Tagging API does not
  list, a resource type the provider cannot map from an ARN) is left out, and
  the engine lists it by owner as without the capability. A type named in
  `types` that turns out empty is harmless (an index lagging a delete).
- An index lagging a **tag write** would hide a fresh object: a provider
  whose index lags leaves the affected types out of `complete_for`, or
  accepts the gap knowingly; `rebuild` can be told not to use the index
  (setting `owner_index = false`).
- The engine uses it in `rebuild`'s owner sweep
  ([03 § Rebuild](03-state.md#rebuild)): only types in `types` or not in
  `complete_for` are listed by owner. A provider without the capability (or
  an `error`) changes nothing but the number of calls.
- `observe` phase; errors in the taxonomy (`Throttled` is retried by the engine).

## Composites

**(proposal)** The engine iterates the registry's steps and calls `apply`
once per step, journaling each. The backend never loops over steps on its
own. Each step call is idempotent (put-style). This keeps crash recovery
at step granularity without the backend knowing about the journal.

**(proposal, real AWS 12-24)** Each step's `Done` is the object read back
after that step; the provider waits for the properties the step covers, not
the others. On a type whose reads lag (`observe.lag`, [02](02-registry.md)),
the row's observation therefore takes from a step's read-back the
properties its step covers and those no step covers; a property another
step covers keeps that step's read-back (when it ran earlier in the action)
or the observation the action started from. An S3 bucket's cors step read
its lifecycle rules back from a replica answering none: recorded, that made
the next run's stale reads of them look settled ([09 § Freshness](09-drift.md#freshness))
and plan a revert (07 EN-58).

## Error taxonomy

Every error: `{class, message, path?, raw: {code, message, http_status, body?}, correlation_id, retry_after?, refresh_credentials?, identifier?}`
(`identifier` ◆: a create that made its object before failing, § apply).
`path` points at the offending property when the provider says which.

| Class | Meaning | Engine reaction |
|---|---|---|
| `Transient` | 5xx, timeouts, connection reset; expired credentials with `refresh_credentials: true` | Retry with jittered backoff, same `client_token`, bounded by deadline; refresh the phase's credentials first when flagged (one retry) |
| `Throttled` | 429, `Throttling*`, `RequestLimitExceeded` | Retry after `retry_after`; lower the op family's rate (AIMD) |
| `AlreadyExists` | Create conflicts with an existing object | `identify(recover)`: ours (tags/token) → treat as success; foreign → fail with adopt hint |
| `PreconditionFailed` | etag/version mismatch | Re-observe this resource, re-diff; if the plan's intent still holds, retry once; else stop the resource with "changed during apply" |
| `DependencyViolation` | Delete blocked by dependents | Retry with backoff (eventual consistency of detaches) up to deadline; then report the blocking dependents if known |
| `OperationInProgress` | Another operation on the object | Wait and retry (or poll if a token is known) |
| `NotFound` | Object missing | On delete: success. On update/step: drift (deleted outside) → stop the resource, report; recreate only on next plan |
| `Invalid` | Request rejected as malformed | Fail resource, no retry |
| `Forbidden` | Authz failure | Fail resource, no retry; message names the credentials and phase |
| `QuotaExceeded` | Service quota hit | Fail resource, no retry |
| `Fatal` | Anything else / backend bug | Fail resource, no retry; stop the run if `raw` suggests a systemic issue (credentials expired) |

Mapping provider codes to classes is backend-owned and table-driven; unknown
codes map to `Fatal` and are logged with the raw payload so the table grows
(M4 nightly feeds it).

A failed resource blocks its dependents only; independent branches of the
DAG continue unless the run is stopped.

Executor details (settled in step 8b):

- **Retry budget**: every retried class shares one budget per call: a bounded
  number of attempts (default 8) and the action's deadline, whichever comes
  first; then the last error is reported ("gave up after N attempts"). Each
  retry increments the journal entry's `attempt` on the same intent and reuses
  its `client_token`.
- **Lost create responses on types without `client_token`**: before retrying
  a create of a `natural_key` / `none` type the executor calls
  `identify(recover)`; an object it owns (markers present) is the result, so
  a retry never makes a duplicate. **◆** (proposal, review of 12-18) The
  lookup sends `exclude_pids`: the objects the address already tracks (a
  create-before-destroy's old object, deposed ones) carry the same markers
  and are never this create's result. Several candidates (`ambiguous`) →
  the create is not sent again: its outcome is unknown, the entry stays
  open for recover (which reports it ambiguous). "Ours" requires the ownership markers,
  with one exception **◆** (proposal, review of 12-17): a tagless
  `natural_key` type (`AWS::Lambda::Permission`) found on a retry of the
  **same journal entry**, after an attempt whose answer was lost (`Transient`,
  `OperationInProgress`, or an unknown outcome), and equal to what that
  attempt sent (compared like the post-apply check, normalizers applied), is
  ours. An object a first attempt meets (`AlreadyExists` with no lost
  attempt before it) is always foreign. **◆** (simulation findings F4, F14) The same holds for a
  create-then-tag type (no `tag_on_create`) carrying no marker key at all,
  equal to what the create step sent; for such a type an attempt failed
  retryably counts as lost (its create call tags after creating: a
  throttled tag call leaves the object for the retry to meet). **◆** Such an
  object is taken only from the re-sent create's `AlreadyExists`: the lookup
  before a re-send (a retry, a lost operation) does not take it, so the
  create is sent again — a provider whose create of an existing identical
  natural-key object answers it (SQS `CreateQueue`) then tags it in this run
  instead of leaving its markers to the next run's drift. **◆** (simulation
  finding F5) A create-then-tag type with no client token, no natural key
  and no derived identity: an attempt whose outcome is unknown or that
  answered `Transient` / `OperationInProgress` without an `identifier` may
  have made an object nothing can find (its markers never written); a
  second one could not be told from it. The create is **not sent again**:
  the entry and its `creating` row stay open (outcome `possible_orphan`),
  the plan names the address a possible orphan, and recover (the next
  apply's or `bdz recover`) abandons the entry and reports the type's
  unowned objects created in its window for a person to check (03 §
  Recover), never deleting them; then the next plan creates it. `Throttled`
  without an `identifier` made nothing (the create call was refused): retried.
- **Consistency pairs**: an error class listed in a property's
  `consistency.retry` is retried (same budget) only while the referenced
  resource of type `consistency.after` was created in this run, **or** last
  written by an apply (its row's `applied_at`, [03](03-state.md#resources):
  an earlier run's create, or a later update), less than `consistency.for`
  ago. **(proposal, real AWS 12-19; EN-56)** A Lambda function replaced 37 s
  after the previous run created its role was refused as the same-run case
  is; a reference written longer ago than the window gets no retry.
  `applied_at` has second precision and the writing host's clock: a window
  is minutes, the error only waits longer to be reported.
- **Rate limiting**: one AIMD limiter per (backend kind, op family) from
  `concurrency.rates_per_second`, family chosen by `op_family` (a
  `step:<name>` entry wins over the op); success adds 5 % of the declared
  rate (never above it), `Throttled` halves it (never below 0.5/s) and holds
  the family back for `retry_after`. The in-flight cap per backend kind is
  `max_inflight` (an engine setting may only lower it).
- **`PreconditionFailed`**: "intent still holds" = every property the action
  sends still has its prior (observed) value in the re-observation (tags
  compared on the keys the action sends); then one retry with the new etag.
- **`refresh_credentials`**: the engine's refresh hook for (backend kind,
  backend id, phase) is called once per action, then one retry.

## Wire protocol

**(proposal)** One wire protocol for every backend, so the engine has one
client and Terraform providers are not a separate kind of backend.
Message-level contract: [proto/buldoz/v1/extension.proto](proto/buldoz/v1/extension.proto)
([proto/README.md](proto/README.md)).

```
engine ──go-plugin handshake, gRPC──► provider process
          ├─ tfplugin6.Provider        Buldoz's providers; Terraform providers
          │  (tfplugin5.Provider)      speaking protocol 5, negotiated by go-plugin
          └─ buldoz.v1.Extension     Buldoz's providers only
```

- **Process model**: go-plugin conventions (magic-cookie env var, handshake
  line on stdout, gRPC over a Unix socket, AutoMTLS). Any Terraform provider
  binary starts unchanged. Implementation: buldoz-python's `packages/buldoz-provider`
  (`goplugin.py`), each detail traced to go-plugin / terraform-plugin-go source.
- **◆ Proposal — environment** (security review, 2026-12-17): a provider
  process gets an allowlisted environment, never the engine's: the
  variables of [13 § Provider environment](13-cli-config.md#provider-environment)
  plus go-plugin's own. Third-party binaries (plain Terraform providers)
  never see `BULDOZ_PASSPHRASE`, CI tokens or other providers' credentials.
- **AutoMTLS caveat** (found in step 4): go-plugin generates ECDSA **P-521**
  certificates, which gRPC's TLS stacks (BoringSSL; rustls/ring likewise)
  cannot negotiate. Buldoz providers use P-256 and AutoMTLS works with
  them. Plain Terraform providers are launched **without** AutoMTLS (go-plugin
  then serves plaintext) on a Unix socket inside a private `0700` directory
  owned by the engine. **Confirmed** on 2026-12-05 against
  `hashicorp/random` 3.6.3: AutoMTLS fails at the TLS handshake, plaintext
  works (WP-01; a test fails if this ever changes). The reverse direction —
  Terraform or OpenTofu launching a Buldoz provider — fails the same way:
  gRPC's server cannot request go-plugin's P-521 client certificate. A
  Buldoz provider handed such a certificate therefore serves TLS with its
  own certificate (the client still authenticates the server) without client
  authentication, on a socket inside a fresh `0700` directory, so only the
  same user can connect (found 2026-12-12 with OpenTofu 1.13, WP-08).
- **Values**: tfplugin5/6 `DynamicValue`s are cty values encoded against the
  schema's implied type — msgpack from Terraform tools (the engine sends
  msgpack too), JSON only in stored state (`UpgradeResourceState`). The
  codec, with its go-cty sources, is `buldoz_provider.cty` (step 4c).
- **Protocol 5 too.** Almost every Terraform provider still serves only
  protocol **5** (registry.opentofu.org, 2026-12-05: aws, google, azurerm,
  awscc, kubernetes, helm, github, random, null, time, tls, local, http; of
  those checked only cloudflare serves 6). The engine's client therefore
  offers `PLUGIN_PROTOCOL_VERSIONS=5,6` and speaks both (`tfplugin5.10` is
  vendored next to `tfplugin6.10`); the fallback layer maps v5 messages to
  the v6 shapes, which differ mainly in names (`GetSchema`,
  `PrepareProviderConfig`, `ValidateResourceTypeConfig`…). Buldoz's own
  providers serve 6 plus the extension. **Decided** 2026-12-05.
- **tfplugin6** is used as defined upstream (proto source:
  [§ Proto sources](#proto-sources)). Values are cty `DynamicValue`s.
- **`buldoz.v1.Extension`** is a second gRPC service in the same server. It
  carries the semantic operations tfplugin6 lacks. Its values are
  `DynamicValue` with the **JSON** encoding (no schema-typed msgpack needed).
  It is versioned independently (`buldoz.v1`, `v2`…).
- **Capability negotiation**: at start the engine calls
  `Extension.Describe`; `UNIMPLEMENTED` means a plain Terraform provider. The
  answer (or its absence) selects, per operation, the extension path or the
  tfplugin6 fallback below.

### Operation mapping

| Semantic op | Extension (Buldoz providers) | tfplugin6 fallback (plain Terraform providers) | Lost in fallback |
|---|---|---|---|
| `describe` | `Describe` | `GetMetadata` + `GetProviderSchema` + `GetResourceIdentitySchemas` → generated registry layer ([11](11-registry-format.md#layers)); the raw answers are cached per binary (an installed provider: its zip sha256) with a plain marker, so a later start sends no `Describe` probe and launches no process before the first (backend, phase) call; per-type types are built on first use; a provider without `get_provider_schema_optional` gets `GetProviderSchema` on every process it starts **(step 3 of [tf-aws](../../plan/tf-aws.md#build-order))** | ownership codec → declared in a curated overlay ([§ Plain-provider overlay](#plain-provider-overlay)); **pids are built by the engine**: `<kind>/<identity_config values joined by />/<type>/<JCS of the identity attributes>`, `identity_config` declared in the overlay; a key the type lists in `global_config` reads `-` **(proposal, step 17)**. Buldoz providers SHOULD use the same format (the fake does), so a backend keeps its pids if its extension is switched off |
| `whoami` | `WhoAmI` | `ReadDataSource` of a curated identity data source (`aws_caller_identity`, `google_client_config`…) | none if the overlay names one; else refused |
| `update_credentials` | `UpdateCredentials` | one provider instance per (backend, phase), `ConfigureProvider` with that phase's credentials ([10](10-credentials.md#backend-contract-impact)) | in-place refresh: the instance is restarted on refresh |
| `validate` | `ValidateResourceConfig` (tfplugin6) | same | — |
| `observe` | `ObserveBatch` (by owner tag, ids, children, natural keys; streamed) | `by_owner` / `inventory`: `ListResource` when the provider implements it for the type (owner markers / no owner marker); `by_ids`, and `by_natural_key` when the key holds the identity: parallel `ReadResource` (a row's object from its last provider state and `private`, [§ observe](#observerequests--stream-of-observation): tf-aws step 6); `children_of`, `unowned_since`: none (the engine asks `BackendClient.supports` first) | bulk by-owner discovery for types without `ListResource` → `rebuild` limited to state rows (`coverage.not_discoverable`); exclusive collections not listed through the parent; refresh cost per resource |
| `identify` | `Identify` | plan: identity attributes present in the desired values; recover: `ListResource` filtered by the owner markers if available, else `ReadResource` by identity | client-token recovery |
| `plan_resource` | not needed (engine plans with the registry) | `PlanResourceChange` at plan time for the creates and updates the engine's diff plans: requires-replace, planned values, no-change suppression ([§ plan_resource](#plan_resourcetype-prior_applied-prior_private-observed-desired--planned); **step 5 of [tf-aws](../../plan/tf-aws.md#build-order)**) | — |
| `apply` | `Apply` (`step`, `client_token`, returns `Done` or `Pending{lro_token}`) | `PlanResourceChange` + `ApplyResourceChange` (blocks until done; provider waits internally), whole resource; on update, attributes Buldoz never applied keep their observed value and tags others added stay **(proposal, step 17)**; the prior state carries the row's `private` and its sensitive values decrypted (SC-12); an update whose `PlanResourceChange` answers `requires_replace` is not sent (`RequiresReplace` → the action is `exceeded`, 08 § Envelope rule); `Done.planned` (the planned state) spares the post-apply check a suspect where the provider returned what it planned **(step 5 of tf-aws)** | LRO resume after a crash (recover falls back to identify); per-step journaling of composites (the engine treats the resource as one step: capability `steps` false); `client_token` (a lost create is found by its markers instead: capability `client_token` false); etag preconditions; stopping a call at the lease deadline |
| `poll` | `Poll` | never needed (apply is always `Done`) | — |
| `import` | `Import` | `ImportResourceState` + `ReadResource` | — |
| `events` | `Events` | none | event-driven freshness |
| `owned_types` | `OwnedTypes` **◆ Proposal** (`capabilities.owned_types`) | none | `rebuild` lists every list-capable type by owner (more calls, same rows) |
| `lookup` ([06](06-synth-rpc.md)) | `ReadDataSource` (tfplugin6) | same | — |
| `call_function` ([20](20-provider-functions.md), FN3) | `CallFunctions` (batch, JSON values, taxonomy errors); `Describe.functions` names the entry hash per function (checked like `types[t].registry`) | `GetFunctions` at recording time (the generated layer, [11](11-registry-format.md#generated-layer-from-tfplugin-schemas)); `CallFunction` per call, cty `DynamicValue`s typed by the signature (tfplugin5 serves both RPCs too); `FunctionError`/diagnostics → `Invalid` | batching (one RPC per call); typed errors |
| `put_secret` (sinks, [15](15-secrets.md#sinks)) | `PutSecret` | none | sinks need a Buldoz provider for the sink's URI (any account's `aws` provider serves `ssm:`/`secretsmanager:`) |
| `secret_meta` (recover of sinks) | `SecretMeta` | none | with `put_secret` |
| `get_secret` (`secrets` phase, [10](10-credentials.md#phases)) | `GetSecret` **(proposal, step 12)** | none | store refs (`ssm:`, `secretsmanager:`) need a Buldoz provider serving the scheme |
| `wrap_key` / `unwrap_key` (`secrets` phase) | `WrapKey` / `UnwrapKey` **(proposal, step 14)**: KEK operations for store keys, with an encryption context `{store, stack, purpose, key_id}` ([15 § Prototype decisions](15-secrets.md#prototype-decisions-step-14-proposals)); `capabilities.kek_schemes` lists the key URIs served | none | a `kms:` KEK needs a Buldoz provider serving its scheme |

Sensitivity crosses the wire as marks: the extension flags sensitive
attributes in every value it returns; for plain providers the schema's
`sensitive` flags are used. The engine applies [15](15-secrets.md) before
anything is persisted — providers never write state themselves.

### Errors in fallback

tfplugin6 returns `Diagnostic`s (severity, summary, detail, attribute path)
with no machine code. The extension returns the taxonomy directly. For plain
providers the engine classifies diagnostics with a **per-provider pattern
table** (curated overlay: regexes over summary/detail → class); unmatched →
`Fatal`. Plain providers retry internally (SDK retries), so `Throttled` and
`Transient` are rarely seen; the executor only limits concurrency for them,
it cannot drive rates (no AIMD).

**◆ Retries inside** (proposal, real AWS 12-23: IAM answered a plain
update `Throttling (Rate exceeded)`, which came back as the kit's failed
lifecycle). tfplugin6 carries no client token, so nobody sends an
`ApplyResourceChange` again (Terraform does not, nor does the contract kit,
07 CF-02): a provider's tfplugin6 surface **must** retry inside what its
cloud clients do not. A Buldoz provider's clients do not retry (over the
extension the engine does, [§ Executor details](#error-taxonomy)), so the
SDK's plain surface (buldoz-python `buldoz_provider.plain`) sends a failed
cloud call again — that call, not the whole RPC —, in every RPC that calls
the cloud (`ReadResource`, `ApplyResourceChange`, `ImportResourceState`,
`ListResource`, `ReadDataSource`; `PlanResourceChange` calls none):

- `Throttled`: always, a create included — a throttled request (429,
  `Throttling*`, `RequestLimitExceeded`, `SlowDown`…, whatever the provider
  classifies `Throttled`) was refused, not carried out;
- `Transient` (the request may have been carried out): only where a resend
  makes no second object, as the kit decides it — reads (`read`, `list`,
  `poll`, `whoami`), put-style writes (`update`, `tag`, `untag`) and
  deletes (one answering `NotFound` after a lost answer is a success); never
  a create (no client token reaches the plain surface, and the lookup before
  a resend needs the engine's markers), nor an error asking for a credential
  refresh (only the caller can refresh); at most 3 resends.

Each pause is the error's `retry_after`, else uniform in `[0, min(4 s,
0.25 s · 2^n)]` (the kit's pauses, the executor's full jitter), within 60 s
per call (the kit's budget) and never past the RPC's gRPC deadline less
2 s (the engine's call timeout: its answer must reach the engine); a pause
that would end past either is not taken. The last error is then the
diagnostic, its summary unchanged (what the pattern table classifies), its
detail ending `(gave up after N attempts in S s)`. The engine's own retries
of what the table classifies (§ Executor details, [§ observe](#observerequests--stream-of-observation)
read retries) are unchanged: they meet only what outlasted the provider's.
The extension never retries inside: its engine retries, and drives the rates
(AIMD).

**◆** (simulation finding F5; plain mode, seeds 23 and 40) A create's
`ApplyResourceChange` answering error diagnostics **and** a non-null new
state made the object (Terraform keeps it in state, tainted): the error
names it (`identifier`, from the new state's identity), as § apply has it,
for every type. A provider SDK answers at least the identifier when the
read-back after its create fails (buldoz-python), never a null state.

**◆** (proposal, review of 12-18) A pattern match is no proof: a delete
whose diagnostic is classified `NotFound` (which the executor takes as
success) is confirmed by a read of the object; still there → `Fatal` (the
missing thing was another object, such as a referenced security group).

**(proposal, step 17)** The overlay's rules are tried first, then the
engine's default table (expired token → `Transient` with a credential
refresh, throttling, already exists, dependency, access denied, quota, not
found, in progress, invalid). A rule: `{match, field: summary|detail|any,
class | "$class", code?, refresh_credentials?}`; `$class` and `code` may come
from the regex's named groups `class` / `code`. A failed RPC (the plugin
crashed or is unreachable) → `Transient` when `UNAVAILABLE` /
`DEADLINE_EXCEEDED`, else `Fatal`.

### Plain-provider overlay

**(proposal, step 17)** The curated facts a tfplugin schema does not carry,
one JSON file per provider kind, found through the provider's
`plain_overlay` setting or `BULDOZ_PLAIN_OVERLAYS` (directories holding
`<kind>.json`). No overlay → the provider is refused. Keys: `kind`,
`provider` (registry address), `launch.auto_mtls` (false for Go Terraform
providers), `identity_config`, `provider_config` (attribute → `config.<key>`,
`credentials`, `credentials.<key>` or a literal: how each (backend, phase)
instance is configured; `default_tags` / `ignore_tags` that set or hide a
marker key are refused), `identity` (data source, principal and identity
fields for `whoami`), `list_config` (`$owner_tags` = the marker filter,
`config.<key>`, literals; keys a type's list schema lacks are dropped),
`ownership_codec`, `max_inflight`, `types` (registry type → `tf_type`,
`identity` attributes, `global_config`, `tag_attribute`, `tag_format`, and
**(proposal, [tf-aws](../../plan/tf-aws.md) step 1)** `read_id` — the
attribute the provider reads and imports by, filled from the identity
(`read_id_format`, else the single identity value) —, `list_config` for this
type (`{}` = no filter), `list_complete: false` — listed objects lack
attributes, each one is read), `diagnostics` (pattern table), ◆
**(proposal, M7.1)** `permissions` (per type and operation, the provider
actions and an optional resource template: level 2 of [18 § Where
requirements come from](18-permissions.md#where-requirements-come-from), format in
[18 § Providers without the capability](18-permissions.md#providers-without-the-capability)). Full example
and rationale: [step17-plain.md § Overlay](../../plan/step17-plain.md#overlay-proposal).
The fake's overlay is generated from its registry
(`buldoz_fake/overlays/fake.json`). **(proposal, [tf-aws](../../plan/tf-aws.md)
step 4)** A Terraform provider's overlay is generated from its registry
bundle (`bdz-registry overlay`, [11 § Generated layer from tfplugin
schemas](11-registry-format.md#generated-layer-from-tfplugin-schemas)): the
provider-wide keys come from a hand-written base, the `types` from the
bundle's entries (`tf_type`, `identity`, `global_config`, tag attribute and
format, `list_complete: false` for listed types the entry does not mark
complete), the base's curated per-type keys winning. No new overlay key.

### Buldoz providers also serve Terraform

A Buldoz provider implements **both** services completely. Through plain
tfplugin6 it behaves like any Terraform provider: `ApplyResourceChange` waits
for LROs internally, composites run all steps in one call, throttled cloud
calls are sent again inside ([§ Errors in fallback](#errors-in-fallback)),
errors become diagnostics. So the native AWS provider is usable from OpenTofu/Terraform
unchanged, and the engine never needs a second code path for it.

### Proto sources

`tfplugin6.10.proto`, `tfplugin5.10.proto` and go-plugin's
controller/stdio/broker protos are vendored **unmodified**, with their
MPL-2.0 headers and a `NOTICE.md`, in [`docs/specs/m0/proto/`](proto/README.md),
next to `buldoz/v1/extension.proto`, which is ours (Apache-2.0). All of them
are canonical here: language repositories copy them byte for byte and
generate their stubs from the copies (buldoz-python ships them in
`buldoz-provider`, package licence `Apache-2.0 AND MPL-2.0`: MPL is
file-level, so an unmodified MPL file can ship inside an Apache package).
This repository's suite checks the copies of the pinned buldoz-python
commit (`conformance/test_python_copies.py`).

### Proto source check

Checked on 2026-12-04:

| Source | Version | Licence | `ListResource` | Resource identity RPCs | `Deferred` |
|---|---|---|---|---|---|
| `opentofu/opentofu` `docs/plugin-protocol/tfplugin6.10.proto` | 6.10 | MPL-2.0 | ✓ | ✓ | ✓ |
| `hashicorp/terraform-plugin-go` `tfprotov6/internal/tfplugin6/tfplugin6.proto` | 6.11 | MPL-2.0 | ✓ | ✓ | ✓ |

Both declare the same 38 `Provider` RPCs (including ephemeral resources,
functions — used since 20 FN3 (`GetFunctions`, `CallFunction`) —, actions and the state-store RPCs, which Buldoz does not use).

- Pin **OpenTofu 6.10**, as decided in the handoff; diff against 6.11 before
  M5 and move up only if a field we use changed.
- `GetResourceIdentitySchemas` gives, for plain providers, the attributes
  that identify a resource: the fallback `describe` derives the pid format
  from it, and `ListResource` results carry identities in the same shape.
