# 10 — Credentials per phase

Answers open question 4. **(proposal)** — whole doc. Implemented in the
prototype by step 12 ([plan](../../plan/step12-credentials.md)); the AWS
sources `assume_role` and `profile:<name>` since buldoz#40 (`web_identity`
not yet).

## Principles

1. **Credentials are never in the program or the IR.** The program says
   *where* (backend config: partition, account, region); the engine
   configuration says *as whom*. Changing a role never changes an IR or plan
   hash, and the same plan can be produced by a PR job and applied by a
   deploy job with different identities.
2. **One identity per phase.** Each phase gets the least privilege it needs.
   Locally, all phases default to the same ambient credentials, so nothing
   needs configuring to start.
3. **Verify before use.** Before the first call of a phase, the engine asks
   the backend who it is and refuses to continue if the identity does not
   match the backend config (wrong account is the classic disaster).

## Phases

| Phase | Used by | Needs (AWS) | Typical CI holder |
|---|---|---|---|
| `resolve` | lookups, inventory snapshot, user data-source worker ([06](06-synth-rpc.md)) | read-only on lookup targets | PR job |
| `observe` | plan refresh, apply's re-observation, recover, rebuild | `Describe*`/`List*`/`Get*` on managed types, tag reads | PR job + deploy job |
| `secrets` | secret refs resolution, HMAC key read, `kms:Decrypt` of stack data keys ([15](15-secrets.md#keys)) — including other stacks' keys for sensitive remote reads ([16](16-remote-values.md#sensitive-values)) | `ssm:GetParameter` / `secretsmanager:GetSecretValue` on referenced secrets, the HMAC key | deploy job (optional for plan) |
| `apply` | `apply`, `poll`, `import`, `put_secret` (sinks) | write on managed types and on sink paths | deploy job only |
| `state_read` | every command, `remote()` reads of other stacks ([16](16-remote-values.md)) | store read (S3 `GetObject`/`ListBucket`, SQLite file read); **no** decrypt | PR job + deploy job |
| `state_write` | apply, refresh, recover, rebuild, `state *` | store write (S3 `PutObject` with conditions) | deploy job only |

**(proposal, M6)** The reconciler adds `approve` (write approvals of stored
plans) and `reconcile_admin` (enrollment, policy floor, suspend/resume),
held by people, never by the reconciler's runtime
([17 § Isolation and credentials](17-reconciler.md#isolation-and-credentials)).

Consequence for state: **`bdz plan` writes nothing** — no lease, no cache
update. It reads a snapshot, and the plan's row preconditions
([08](08-plan.md#preconditions)) catch anything that changes before apply.
The engine plans against a read-only view of the store: a write would fail
with `Denied` ([04](04-state-store.md#operations)) before reaching it
**(proposal, step 12)**, and `apply` credentials are never fetched.
(This replaces the shared lease for plans in [03](03-state.md#locks--authoritative-while-held-disposable-after-expiry);
`refresh` takes an exclusive lease since it writes rows.)

### Plan without secrets

`bdz plan --no-secrets` (for jobs that must not read secrets, e.g. PRs from
forks): secret values are not resolved and the HMAC key is not read; every
path compared through an HMAC becomes an unknown with `certain: false`, so
its action's envelope includes an update of that path
([15](15-secrets.md#plan-without-secrets)). The unknown names the secret
ref it stands for (`{"$t":"unknown","from":…,"secret":R}`, plan schema;
**(proposal, step 12)**), so the apply knows what to resolve. At apply, the
`secrets` phase resolves them and the envelope rule
of [08](08-plan.md#envelope-rule-the-answer-to-q1) applies: same HMAC →
narrowed to no change; different → the planned update.

Secret refs served by a cloud secret store (`ssm:`, `secretsmanager:`) are
read through the provider of their backend: `GetSecret(phase=SECRETS)`
([05](05-backend.md#operation-mapping); **(proposal, step 12)**).

## Configuration

Lives in the engine configuration (`buldoz.toml` next to the program, plus
environment overrides for CI), never in the IR. Logical model:

```toml
[credentials.default]               # all phases, all backends, unless overridden
source = "ambient"                  # SDK default chain

[credentials."aws.paris".observe]   # backend instance id . phase
source = "assume_role"
role_arn = "arn:aws:iam::123456789012:role/buldoz-observe"
base = "ambient"                    # or "web_identity" (CI OIDC), "profile:<name>"

[credentials."aws.paris".apply]
source = "assume_role"
role_arn = "arn:aws:iam::123456789012:role/buldoz-apply"
base = "web_identity"
```

Resolution order for (backend, phase): `"<backend>".<phase>` →
`"<backend>".default` → `default.<phase>` → `default.default` → ambient.

Sources (AWS): `ambient`, `profile:<name>`, `web_identity` (token file from
CI), `assume_role` (with `base`, optional `external_id`, `session_name`
default `buldoz-<run_id>`, `duration`). Other kinds define their own
(Azure: managed identity, workload identity federation; GCP: ADC,
impersonation).

**(proposal, #40)** What the AWS sources hand the provider, and how:

- `profile:<name>`: the named profile of the AWS shared config and
  credentials files, resolved by the AWS SDK (static keys,
  `credential_process`, SSO, `role_arn` + `source_profile` chains). The
  engine reads the profile only: never the `AWS_ACCESS_KEY_ID` family of
  environment variables, nor the instance or container role a profile
  without credentials would fall back to (refused: "holds no credentials").
  The files' locations follow the SDK (`AWS_CONFIG_FILE`,
  `AWS_SHARED_CREDENTIALS_FILE`).
- `assume_role`: STS `AssumeRole` signed with the credentials of `base` —
  `"ambient"` (default; the SDK default chain, environment variables
  included), `"profile:<name>"`, or a table holding any source (`static`,
  `file`, another `assume_role`: role chaining). `role_arn` is required;
  `duration` is seconds or ISO 8601 (default `PT1H`); `session_name`
  defaults to `buldoz-<id>`, the run's id when the reconciler names it,
  else a fresh one per engine run; optional `region` names the STS region
  (default: the backend config's `region`, else `us-east-1`: a regional
  endpoint, never the global one). The typical member-account setup:

  ```toml
  [credentials."aws.sandbox".default]
  source = "assume_role"
  role_arn = "arn:aws:iam::992382842455:role/OrganizationAccountAccessRole"
  base = "profile:management"     # or "ambient" under aws-vault exec
  ```

- Both hand `{access_key_id, secret_access_key, session_token?}` with the
  session's expiry (`expires_at` of `UpdateCredentials`); one STS session
  serves every (backend, phase) with the same source while it is not
  about to expire. A failure names the role or profile and the AWS error
  code, never key material.

Kind-independent sources **(proposal, step 12)**: `static` (a `credentials`
table handed as is; tests) and `file` (`path` to a JSON object re-read at
every fetch, so a refresh sees a new session; a CI job can drop short-lived
credentials there). Both are what the engine hands through
`UpdateCredentials`; `ambient` hands nothing (the provider's own chain).

The engine holds credentials in memory only. It never writes them to state,
journal, plan, logs or the lock file; their secret parts (secret keys,
session tokens) join the run's redaction set ([15](15-secrets.md#redaction)).

## Identity check (`whoami`)

New required backend operation ([05](05-backend.md)):

```
whoami(phase) → { principal: "arn:aws:sts::123456789012:assumed-role/buldoz-apply/…",
                  identity: { partition: "aws", account: "123456789012" },
                  ownership_codec: {…} }   # the codec of this backend instance (03)
```

`identity` holds the backend kind's `identity_config` fields that a
credential determines ([05](05-backend.md#describe--description)): AWS
partition + account, Azure tenant + subscription, GCP project.

- Called once per (backend, phase) per run, before the first call of that
  phase. It is a read: an answer of class `Transient` or `Throttled` is sent
  again with the pauses of the read retries ([05](05-backend.md) § observe;
  real AWS 12-19, a connect timeout to STS that failed a whole run).
- Every field of `identity` MUST match the backend config, else the run stops with "credentials for
  phase X of backend Y point to account Z, expected W".
- Principals are recorded in `runs.actor` per phase, so every mutation is
  attributable.

## Expiry during long runs

- STS sessions expire (1 h default for chained roles). The engine refreshes
  each phase's credentials before expiry from its `base`: **(proposal,
  #40)** before each executor call and each read, credentials that expire
  within 5 minutes are fetched again (a new `AssumeRole`) and handed over;
  credentials without an expiry (`static`, `file`, static profile keys)
  are not. A plain provider's instance for that (backend, phase) is
  replaced, the old process finishing the calls already sent to it.
- A provider error meaning "credentials expired" (`ExpiredToken`,
  `RequestExpired`) is mapped by the backend to `Transient` with
  `refresh_credentials: true`: the engine refreshes, retries once with the
  same `client_token`. If refresh fails — or the credentials are still
  expired after it — the run stops cleanly (journal is consistent at every
  point, `recover` finishes later). Reads (observe, identify, events,
  secrets) are retried once after a refresh as well.
- LROs survive this: `poll` uses the refreshed credentials; the `lro_token`
  is not tied to a session.

## Backend contract impact

- Every request carries `phase`. Buldoz providers receive short-lived
  credentials through `Extension.UpdateCredentials(phase, creds, expires_at)`
  before use and on each refresh — never long-lived keys
  ([05](05-backend.md#wire-protocol)).
- Plain Terraform providers: one plugin instance per (backend, phase), each
  `ConfigureProvider`d with that phase's credentials; a refresh restarts the
  instance.

## Later

Least-privilege permissions per phase (`bdz permissions show|policy|check`,
a pre-apply check): **(proposal, M7)** [18](18-permissions.md). The registry
records the provider calls per operation (`api_calls`) since M2, which is
the fallback source there.
