# Step 8 — the executor (plan)

Build-order step 8 ([build-order.md](build-order.md)): execute a plan
against providers, with the write protocol and the journal; no crash
injection yet (step 9), no plan-file apply checks yet (step 10). Specs:
[03 § Write protocol / Replace / Recover](../specs/m0/03-state.md),
[04](../specs/m0/04-state-store.md) (leases, fences, runs),
[05](../specs/m0/05-backend.md) (operations, error taxonomy and reactions,
composites, wire protocol), [08](../specs/m0/08-plan.md) (actions, DAG,
late binding), [10](../specs/m0/10-credentials.md) (phases, whoami).

## Decision: ownership codec per backend instance

`Describe` takes no backend, so it can only report a provider-wide default
codec. The codec of a **backend instance** (which depends on its account /
profile) is reported by **`WhoAmI`**, which already receives the backend
config and is called once per (backend, phase) before any other call:
`WhoAmIResponse.ownership_codec` (additive field, `buldoz.v1` stays
compatible). The engine encodes markers with that codec; `Describe`'s codec
is only a default for tooling. (Settles the gap recorded in
[step4-wire-protocol.md](step4-wire-protocol.md).)

## Shape

`buldoz_engine.run`:

```
run(program_root, *, stack, store, backends, providers, registries, mode, …) -> RunResult
  synth (step 6) → observe → plan (step 7) → execute (this step)
```

- **Backend client** (`buldoz_engine.backend`): launches each provider
  through go-plugin (`buldoz_plugin.goplugin.launch`), negotiates the
  extension (`Describe`), `WhoAmI` + identity check (10), `UpdateCredentials`
  per phase, and exposes the semantic operations (observe, identify, apply,
  poll, import, put_secret) as Python calls with the 05 error taxonomy.
  Plain-provider fallback is step 17.
- **Observe** (minimal, enough to plan; refresh modes and freshness are step
  11): bulk `by_owner` per type that supports it, `by_ids` for the rest,
  normalized later by the planner.
- **Executor** (`buldoz_engine.execute`): exclusive leases on the plan's
  subtrees (fence used on every write), `begin_run`, DAG execution with
  per-backend concurrency (`Describe.concurrency`), the write protocol of
  03 for every action kind (journal intent → row → call → pending/poll →
  row → journal done), late binding of unknowns from earlier results,
  composites one step per call, the 05 error reactions (retries with the
  same `client_token`, AIMD on `Throttled`, `AlreadyExists` → identify,
  `PreconditionFailed` → re-observe, `DependencyViolation` retry,
  `NotFound` on delete = success, failed action blocks its dependents only),
  `end_run` with the summary.

## Sub-steps

| # | Scope | Closes |
|---|---|---|
| 8a | backend client + whoami codec; observe; executor happy path for create/update/delete/replace/release/record/move-within-stack; journal + rows + leases + runs; `run()` end to end with the fake provider daemon | EN-01, EN-06, EN-07, EN-08, EN-11, EN-14 (within stack), EN-15, EN-16 |
| 8b | error taxonomy reactions and the executor's concurrency control | EN-30…34 |
| 8c | adopt (+ takeover), foreign store id, exclusive collections (needs `children_of` observe) | EN-10, EN-12, EN-13 |

## 8a — decisions taken while building

- **Modules**: `backend` (client), `markers` (codec `encode`, `\p{…}`
  classes via `unicodedata`: Python `re` has none), `observe`, `execute`,
  `run`. `run(program, stack=, store=, providers=, registries=, config=,
  secrets=, answers=, plan_only=)` → `RunResult`.
- **Sensitive values on the wire**: the plan carries HMACs only; the executor
  sends plaintext found by HMAC (secret refs → `secrets`, sensitive literals of
  the IR, sensitive results of earlier actions) and stores the HMAC in
  `applied_inputs`. Generated secrets are stored as HMACs until encryption (14).
- **Prior of an update** = the observation the plan was computed from (its
  `etag` and properties), not the row: an out-of-band change after the
  observation is a `PreconditionFailed` (EN-33, 8b).
- **Moves**: the planner diffs a moved row with its markers already rewritten
  to the destination (`_moved_row`), so an alias move is one `move` action
  (X3 rewrites the markers with a tags-only update), not move + update.
- **Release / move marker rewrite**: tags-only update; the observed
  properties are sent back as desired and write-only properties are left out
  of `prior.applied`, so nothing else changes.
- **Composites**: create = the `create` step (the provider tags in the same
  Apply), then one update per non-`tags` step whose covered properties are
  set; the etag is chained from step to step.
- **Failed action**: its open journal entries are closed `failed`, a
  `creating` row is deleted, its dependents are `blocked`; independent
  branches continue.
- **Store use from threads**: the executor serializes its store calls; the
  SQLite store opens one connection per thread.
- **Fake provider**: the `azure` profile codec allowed values only from the
  tag-*name* charset; values accept any character (03 table), so azure
  markers are verbatim as EN-15 expects.

## 8b — decisions taken while building

- **Executor reactions**: spelled out in
  [05 § Error taxonomy](../specs/m0/05-backend.md) "Executor details" (retry
  budget, identify before re-creating a non-`client_token` type, consistency
  window counted from a creation in this run, AIMD constants, intent check of
  `PreconditionFailed`, refresh hook).
- **Modules**: `ratelimit` (per-family AIMD token buckets); `execute._call`
  maps a class to its reaction, `_attempts` is the shared retry loop.
  `Describe.concurrency` now carries `op_family` through the backend client.
- **Engine settings** (`run(settings=…)`): `max_attempts`, `retry_base`,
  `retry_cap`, `max_inflight` (per kind, may only lower Describe's),
  `refresh_credentials(kind, backend, phase)`; `_before_execute(plan)` is a
  test-only seam (EN-33 changes an object between observation and call).
  `ExecutionResult.stats` (retries, throttles, identified objects, peak
  in-flight, family rates) goes into the run summary.
- **Fake provider**: expired-credential codes (`ExpiredToken`, …) set
  `refresh_credentials`; the fake registry declares one consistency pair
  (`fake:Rule./ParentId` after `fake:Parent`, retry `Invalid`/`NotFound`,
  `PT1M`) for EN-32 (bundle root `sha256:844cd5a2…`).

Left for later: recover before planning (9), plan files (10), freshness (11),
exports written after apply (16), backends of removed rows are only known if
passed in `backends=` (rows keep the backend id and config hash only).
