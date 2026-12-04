# 05 — Backend contract

A backend turns engine requests into provider calls for one `kind` (`aws`,
`fake`, later `tfplugin`, `azure`, `gcp`). It has **no hidden state**: every
piece of information it needs across calls comes back through the arguments,
the only exception being the opaque `private` blob the engine stores for it.

Transport: in-process in the Python prototype, a separate process with a
versioned RPC in the Rust engine. The contract is the same; all payloads are
JSON-serializable (bytes as base64).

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

### `describe() → Description`

```yaml
kind: aws
contract: 1                       # backend contract major
config_schema: {…}                # validates IR backends[*].config
types: { "aws:AWS::S3::Bucket": { registry: "sha256:…" }, … }
capabilities: { plan_resource: false, events: false, lro: true }
ownership_codec:                  # see 03 § Ownership codec
  keys: { managed_by: "buldoz:managed-by", scope: "buldoz:scope", address: "buldoz:address" }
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
and never sleep-retry internally.

### `identify(type, desired, backend_config, mode) → Identity`

`mode`:

- `plan`: return the pid if computable from desired properties (`derived`
  identity) or `unknown_until_create`.
- `recover`: given a journal intent (`client_token`, ownership tags, time
  window), find the object if it exists → `Found(identifier) | NotFound |
  Ambiguous([identifier…])`.

### `validate(type, properties, backend_config) → Diagnostic[]`

Properties may still contain `unknown` markers (planner values not yet
known); validate MUST skip, not fail on, unknown fields.

### `observe(requests[]) → stream of Observation`

Requests are grouped by the engine; the backend chooses the calls.

| Selector | Meaning |
|---|---|
| `by_ids: [identifier…]` | Read these. |
| `by_owner: {store_id, scope}` | Every object of the type carrying our ownership tags (bulk `Describe*` with tag filter). |
| `children_of: {parent pid, collection}` | Every child, owned or not. |
| `by_natural_key: [{…}]` | Find by unique name. |
| `inventory: {filter}` | Unowned resources for lookups. |

Observation:

```yaml
pid, identifier, type
properties: {…}          # in the registry schema, NOT normalized (engine normalizes)
tags: {…}
etag: "…"?               # provider version if any
observed_at: …
via: bulk | read
```

Plus `Absent(identifier)` for requested ids that do not exist, and
`Partial(error)` when one page fails (the engine knows which selectors are
incomplete and does not conclude absence from them).

### `plan_resource(type, prior_applied, prior_private, observed, desired) → Planned`

Optional. Returns `planned_properties` (with unknowns), `requires_replace:
[paths]`, `private`. The engine still does its own three-way diff and only
uses this to learn provider computations it cannot derive (Terraform's
`PlanResourceChange`).

### `apply(request) → Done | Pending | Error`

```yaml
op: create | update | delete
step: "versioning"?            # composites: exactly one step per call
type, backend_config
identifier?                    # absent on create
desired: {…}                   # fully resolved, secrets resolved (in memory only)
prior: { applied, observed, private, etag }
ownership_tags: { "buldoz:managed-by": …, … }   # already encoded by the engine with this backend's codec
client_token: "…"
deadline: …                    # from lifecycle.timeouts
```

- **Tag on create.** On `create`, if the type declares `tag_on_create`, the
  backend MUST send `ownership_tags` (plus user tags) in the create call
  itself (`TagSpecifications`, `Tags` parameter). If it cannot, it creates,
  then tags in the same `apply` call, and the engine knows from the registry
  that the type is exposed to the create-then-tag gap.
- **Preconditions.** If `prior.etag` is set and the API supports it, the
  backend sends it; a mismatch is `PreconditionFailed`.
- `Done { identifier, properties?, private? }` — `properties` when the
  response carries the new state (saves a read; `observed_via = apply`).
- `Pending { lro_token, identifier?, retry_after }` — `identifier` as soon as
  known (lets recover find the object without the token).

### `poll(lro_token, deadline) → Done | Pending | Error`

Same result shapes as `apply`. The token is an opaque string the engine
journals; it MUST survive a process restart (no in-memory handles).

### `import(type, identifier) → Observation + private`

For adoption and `bdz import`. Does not write tags; the engine plans a tag
update afterwards (an `adopt` journal entry).

### `events(cursor) → [Event], cursor`

Optional. `{pid, kind: changed|deleted, at}`. Used only to invalidate
freshness; never trusted as the content of a change.

## Composites

**(proposal)** The engine iterates the registry's steps and calls `apply`
once per step, journaling each. The backend never loops over steps on its
own. Each step call is idempotent (put-style). This keeps crash recovery
at step granularity without the backend knowing about the journal.

## Error taxonomy

Every error: `{class, message, path?, raw: {code, message, http_status, body?}, correlation_id, retry_after?}`.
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
