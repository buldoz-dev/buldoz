# Step 12 — credentials per phase, `whoami` (plan)

Build-order step 12 ([build-order.md](build-order.md)). Specs:
[10](../specs/m0/10-credentials.md) (phases, configuration, identity check,
expiry), [05 § Wire protocol](../specs/m0/05-backend.md#wire-protocol)
(`UpdateCredentials`, `WhoAmI`, `refresh_credentials`),
[08 § Envelope rule](../specs/m0/08-plan.md#envelope-rule-the-answer-to-q1)
and [15 § Plan without secrets](../specs/m0/15-secrets.md#plan-without-secrets)
(`--no-secrets`), [04 § Operations](../specs/m0/04-state-store.md)
(read-only store access), [06](../specs/m0/06-synth-rpc.md) `inventory`,
[07](../specs/m0/07-conformance.md) CR-01…07.

**Status: done (2026-12-13).**

## Design

### Configuration and sources (`buldoz_engine.credentials`)

- `settings["credentials"]` is 13's `[credentials]` table
  (`{"default"|<backend id>: {"default"|<phase>: {source, …}}}`); parsing
  `buldoz.toml` is the CLI's job (step 18), as for step 11's `max_age`.
- `credential_spec(config, backend, phase)`: 10's chain
  `"<backend>".<phase>` → `"<backend>".default` → `default.<phase>` →
  `default.default` → ambient.
- Sources implemented: `ambient` (nothing handed: the provider's own chain),
  `static` (`credentials` table, tests), `file` (a JSON object re-read on
  every fetch, so a refresh sees a new session; how a CI job can drop
  short-lived credentials next to the run). **(proposal)** `static` and
  `file` join 10's source list. The AWS sources (`profile:`,
  `web_identity`, `assume_role`) need STS: refused with a message naming M2,
  never silently ambient. **Since #40** `profile:<name>` and `assume_role`
  are implemented (botocore; 10 § Configuration), `web_identity` still
  refused.

### `PhaseAuth`: one identity per (backend, phase)

`ensure(backend, phase)`, once per run, before the first call of that phase
on that backend instance: fetch → `UpdateCredentials(phase, creds)` (Buldoz
providers, 10 § Backend contract impact; not one process per phase) →
`WhoAmI(phase)` checked against the backend config (`IdentityMismatch`) →
principal remembered. Where each phase starts:

| Phase | First use | Calls under it |
|---|---|---|
| `resolve` | a provider-backed `inventory` during synth | `ObserveBatch` with the `inventory` selector |
| `observe` | before events/observation (and before `recover`) | `WhoAmI` (codec), `ObserveBatch`, `Identify`, `Events`, `SecretMeta` |
| `secrets` | the first secret ref read through a provider | `GetSecret` |
| `apply` | after the plan, before the executor (never for `plan`) | `Apply`, `Poll`, `Import`, `PutSecret` |
| `state_read` / `state_write` | engine-only (never reach a provider) | the store: a plan gets a `ReadOnlyStore` |

- A wrong account or unobtainable credentials stop the run before any call
  of that phase: `RunResult.status = "refused"` (exit 1), nothing written
  (CR-02).
- `runs.actor.principals = {phase: {backend: principal}}` at `begin_run`;
  the run summary repeats it with phases first used during the run.
- Plan-file apply (`apply_plan`) builds its own `PhaseAuth` from the apply
  job's configuration: credentials are never in the plan, so a deploy job
  applies a PR job's plan with other identities (CR-07). It reads the
  secrets the plan sends before `begin_run` so the run record names the
  `secrets` principal too.

### Plans write nothing: `ReadOnlyStore`

`run(plan_only=True)` wraps the store in `buldoz_store.api.ReadOnlyStore`:
reads pass, every write raises the new store error **`Denied`** **(proposal,
04)** before reaching the backend. "A plan writes nothing" becomes a property
of the code path; CR-03 also hands the adapter's store read-only and deletes
the apply credentials.

### Secrets phase: `GetSecret` and `SecretValues`

- **(proposal)** New extension RPC `GetSecret(phase=SECRETS, backend, uri)
  → {value, version}`: 10 says the `secrets` phase resolves secret refs,
  and the secret stores (`ssm:`, `secretsmanager:`) are cloud APIs, i.e. the
  provider's. The value stays in engine memory (HMAC for diffs, plaintext
  for the call).
- `SecretValues` is the lazy `secrets` mapping the planner and executor get:
  explicit values first (`run(secrets=…)`, `env:` refs of local runs), then
  store refs through their backend's provider (01's backend rule: `@<id>`,
  else the only `aws` backend, else `aws.default`). An absent secret is a
  missing key (the plan sees an unknown), never a crash.

### `--no-secrets`

- `run(no_secrets=True)` (plans only; the job key `no_secrets`): no
  `secrets` phase at all — the plan neither fetches secrets credentials nor
  calls `GetSecret`.
- A secret-fed path becomes `{"$t":"unknown","from":…,"secret":<ref>}`:
  **(proposal, plan schema)** the optional `secret` member tells the apply
  which ref to resolve. Before, such an unknown pointed at its own
  resource, and the executor could not bind it (a real gap of steps 7–10:
  `--no-secrets` plans could not be applied).
- At apply the executor resolves the ref with the `secrets` phase; the
  envelope rule (08) then narrows the update to no change when the HMAC
  equals the row's, and sends it otherwise (CR-04).

### Expiry (10 § Expiry)

- Executor (`apply` phase): a provider error with `refresh_credentials` →
  `PhaseAuth.refresh` (fetch again, `UpdateCredentials`) → the same call is
  retried once, same `client_token`. A refresh that fails, or credentials
  still expired after it, raise `CredentialError`: the run aborts like a
  lost lease (`code: CredentialsExpired`), journal entries stay open, and
  `recover` finishes later (CR-05).
- Other phases: `BackendClient.refresher` retries `WhoAmI`, `Identify`,
  `Events`, `SecretMeta`, `GetSecret` once after a refresh, and redoes an
  `ObserveBatch` once when a partial error carries `refresh_credentials`.

### Fake cloud and provider

- The provider forwards `auth = {phase, credentials}` (what the engine
  handed for that (backend, phase), or none = ambient) with every daemon
  call; the daemon strips it before the operation, so it never reaches the
  call log's digest.
- Call log entries gain `principal` and `phase`; refused calls are logged
  with `error`.
- Controls: `deny_credentials(principal)` (→ `Forbidden`/`AccessDenied`),
  `expire_credentials(session, after=0)` (→ `Transient`/`ExpiredToken`
  after `after` more calls). Credentials of another account than the
  instance's are refused (`AccessDenied`).
- `list` serves the `inventory` selector (`by_ids` / `tags`, unowned objects
  only); `GetSecret` reads `cloud.get_secret`.

### Resolve phase: provider-backed `inventory`

- `ProviderResolver` serves 06's `inventory` from the backend's provider
  (`ObserveBatch` + `inventory` selector, `resolve` phase); answers are
  lock-file pinned as before. Providers now start before synth.
- Front-end: low-level `buldoz.inventory(type, filter, provider=)`, like
  `lookup`; it sends the backend id with the backend so the engine knows
  whose credentials to use (the lock key is unchanged: identity fields only).
  `Resource.get` (12 § B2) will build on it — not done here.
- Lookups (`lookup:`) still come from the lock file / static answers: the
  extension has no data-source RPC yet.

## Tests

`conformance/credentials` (program `conformance/fixtures/credentials`: an
inventory read, a store-ref secret, two resources; one credential file per
phase, `settings["credentials"]`):

| Test | What |
|---|---|
| CR-01 | every call's principal is its phase's; resolve = inventory `list`, secrets = `get_secret`, apply = mutations only; `runs.actor.principals` |
| CR-02 ×2 | apply (observe) credentials of another account → `refused`, only that phase's `whoami`, no mutation, no row |
| CR-03 | plan with a read-only store and the apply credentials deleted → `planned`, rows and meta unchanged, no apply-phase call |
| CR-04 | `--no-secrets` plan files (no secrets-phase call) → same secret: `narrowed`, nothing sent; new secret: one `update`, stored as HMAC |
| CR-05 ×2 | expiry before the first mutation → refreshed, same `client_token`; refresh failure → `CredentialsExpired`, entries open, `recover` finishes, next apply creates |
| CR-06 | the secret key and access key id of every phase absent from stdout/stderr, call log, lock file, plan file and the raw SQLite files |
| CR-07 | plan with one configuration, apply with another and `--expect-hash` → applied; the plan file names no credential; actor shows the apply job's principal |

Units: `credential_spec` chain and sources, `SecretValues`, `secret_refs`
(engine); `ReadOnlyStore` (store); principal/phase log, expiry, deny, other
account, inventory selector (fake daemon).

## Not done

- AWS credential sources (STS: `assume_role`, `web_identity`, `profile:`):
  M2, with the native AWS backend; proactive refresh before `expires_at`
  (only refresh-on-error here).
- Store credentials per phase (S3 clients built from `state_read` /
  `state_write` identities): the prototype receives an opened store; the
  read-only view covers the plan.
- Data-source worker environment (`datasource_env`, resolve-phase
  credentials for user data sources) and provider-backed `lookup:` kinds.
- Plain Terraform providers: one plugin instance per (backend, phase)
  (10) — with the fallback layer, step 17.
