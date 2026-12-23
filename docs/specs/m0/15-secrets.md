# 15 — Secrets and encryption

How sensitive values are kept out of everything Buldoz persists (state,
journal, plan artifacts, lock file, logs), and how the state itself is
encrypted. Extends [03 § Secrets and HMAC](03-state.md#secrets-and-hmac).

**(proposal)** — whole doc.

## Threat model

| Who has | Must see |
|---|---|
| `state_read` (S3 read access, a copied SQLite file) | infrastructure metadata only; nothing but addresses and pids in `full` mode |
| the git repo (program, lock file) | no secret, ever |
| CI artifacts (plan files) and CI logs | no secret, ever |
| `kms:Decrypt` on a stack's key (`secrets` phase, [10](10-credentials.md)) | that stack's secrets, by design |
| a KMS admin | everything, by design |

## Sensitivity

A value is **sensitive** if any of these holds:

- it comes from `secret()` ([01](01-ir.md#values));
- its registry property is `sensitive` or `write_only` ([11](11-registry-format.md#per-property-metadata-additions-to-02)),
  or the Terraform schema marks the attribute `sensitive` (generated layer);
- it is derived from a sensitive value: through a `ref`, an `interp` part,
  or a `cel` `env` binding (the planner propagates the mark, like cty marks);
- it is read from another stack and sensitive there ([16](16-remote-values.md)).

◆ **(review of 12-18, DX audit E1) At any depth.** Every rule of this
document holds at the full path of a value — map keys and list indexes —
not only per top-level property: a secret set as one variable of a
Lambda function's `Environment.Variables`, or as one element of a command
line, is compared, persisted and printed as a sensitive value at that path,
and the rest of the property stays a plain value. The same holds for the
registry's `sensitive` pointers below the top level (`/Auth/Token`,
`/Rules/*/Secret`, applied by the engine whether the provider marks them or
not), the provider's `sensitive_paths` and the program's `sensitive_paths`.
A ref to a map holding a sensitive value is sensitive (exports, `known`).
**Found by** the DX audit of December 2026: with the mark checked on the
top level only, such a secret showed as drift on every plan (`O` plaintext
compared with `A`'s HMAC), was cached in clear in `observed` (rows, so
`bdz state show` without `--reveal`) and written into plan files (the
drift's `observed`). **Migration**: row schema 2
([03 § Migrations](03-state.md#migrations)).

**(decided 12-23, [19](19-project-providers.md#secrets) PP4-4)** The
program's `sensitive_paths` (`additional_secret_outputs`) hold for
**outputs** too, for every provider: the executor seals an output a node's
`sensitive_paths` names in what it records — the apply's response, an
observation (refresh included: a previous `enc` copy is kept while its
HMAC still matches the observed value), the row — as an encrypted field
(generated class) whether or not the provider marks it and whether or not
the engine sent it; the plan artifact's `nodes` carry the paths so a plan
file applies the same. A value already sealed (an `enc` field the provider
asked for, `project.Secret`) is not sealed twice.

The mark can only be removed explicitly in the program, with
`nonsensitive(value)` ([12](12-frontend.md)); the plan lists every
`nonsensitive` use with its origin, and the journal records it.

## Storage classes

| Class | Examples | Persisted as |
|---|---|---|
| **Given** — a secret Buldoz is given and can fetch again | `secret_ref("ssm:/…")`, `Config().require_secret()`, a write-only password | `{"$t":"hmac","k":key_id,"v":hex,"ref":"ssm:/…"}`. Never the value. `ref` is kept (a ref is not a secret) so the value can be fetched again at apply and by other stacks ([16](16-remote-values.md)). |
| **Generated** — a secret the provider returns and cannot be fetched again | IAM `AccessKey.SecretAccessKey`, Terraform `random_password.result`, `tls_private_key` | **encrypted field** (below), or a **sink** if one is declared. |
| **Echoed** — a given secret that also comes back in a read or a response | Lambda environment variables, a connection string | the same HMAC as the input; the observed copy is replaced by the HMAC before persisting, at its full path (◆ review of 12-18: a list holding a sent HMAC is also searched for the echo at another index — a provider may reorder it). |
| **Needed back by a provider** — sensitive attributes of plain Terraform providers' prior state | any `sensitive` attribute of a plain provider | encrypted field (the provider must receive its prior state verbatim). |

### Encrypted field

```json
{ "$t": "enc", "k": "stack-key-3", "v": "<base64 nonce‖ciphertext‖tag>", "hk": "hmac-key-2", "h": "<hmac hex>" }
```

- AES-256-GCM with the stack's data key `k`; 96-bit random nonce.
- Associated data = `JCS([store_id, stack, address, path])`: a ciphertext
  copied to another row or path fails to decrypt.
- `h` = HMAC of the plaintext under the store HMAC key `hk`: **diffing never decrypts** (it needs the HMAC key, i.e. the `secrets` phase).
- Decrypting needs the `secrets` phase. Done only when a provider needs the
  value back (plain-provider prior state), when another stack resolves it
  ([16](16-remote-values.md)), and for `bdz state show --reveal`.

### Sinks

```python
key = iam.AccessKey("ci", user_name=ci_user.user_name,
                    sinks={"secret_access_key": "ssm:/ci/aws-secret-key"})
```

- A generated sensitive attribute MAY declare a sink: at apply, the engine
  writes the value there (SSM SecureString, Secrets Manager) through the
  backend owning that URI (`Extension.PutSecret`, `apply` phase), **before**
  the row write, and stores only `{"$t":"hmac", …, "ref": "<sink>"}`.
- Dependents then use it as an ordinary given secret.
- Crash between the sink write and the row write: recover finds the object
  (tags) and checks the sink's tags (`Extension.SecretMeta`, never the value): same pid and generation → fine; older
  or absent → the value is lost, the row is marked `tainted` (replace needed:
  a new access key). See [03 § Recover](03-state.md#recover).
- Recommended for long-lived credentials: the secret then lives in one
  place, with its own access control and rotation.

## Keys

Stored in the store's `meta` ([03](03-state.md#meta--authoritative-one-row-per-store)):

```yaml
encryption:
  mode: fields            # fields | full
  keys:
    - key_id: stack-key-3
      stack: demo-prod    # one data key per stack
      wrapped: <base64>   # the data key, wrapped by the KEK
      kek: kms:arn:aws:kms:eu-west-3:123456789012:key/…   # or age:<recipient>, passphrase:argon2id
      status: active      # active | retired
hmac_keys: […]            # unchanged, store-wide (03)
```

- **Per-stack data keys** so `kms:Decrypt` can be granted per stack (a team
  sees its own secrets only).
- **KEK options**: AWS KMS (and later Azure Key Vault, GCP KMS) for shared
  stores; `age` recipient or passphrase (argon2id) for local SQLite.
- **Rotation**: `bdz state keys rotate` adds a new key `active`, the old one
  becomes `retired` but readable; fields are re-encrypted when their row is
  next written; `bdz state rekey` does it eagerly.
- ◆ **(proposal, correctness review 2026-12-18) Key ids** are
  `<stack>-key-<n>` and `hmac-key-<n>` with `n` one above the highest `n`
  in use: never the id of a key still listed (counting the keys reused the
  highest id once a lower key was deleted, and lookups by id then found the
  retired key).
- **Deletion** (`bdz state keys delete`) is refused while any of these may
  still reference the key: a row, journal entry, export set or readers
  entry (scan; `bdz state rekey` re-seals the last two in `full` mode), a run that
  started before the rotation and is still `running`, a plan artifact
  created before the rotation and not yet expired (plans older than
  `settings.plan_max_age`, default 7 days, are refused at apply anyway), or
  S3 object versions younger than the bucket's noncurrent-version
  retention. The same rules apply to HMAC keys. In `full` mode the scan and the run
  check read the store decrypted as well (HMACs, field keys and a run's
  `started_at` are inside the sealed payloads); what cannot be decrypted
  refuses the deletion, and so does a running run whose start is unknown.
  `bdz state hmac-audit` reads the same way.
- **Moves** ([14](14-stack-moves.md)): the associated data contains stack and
  address, so a move re-encrypts each encrypted field under the destination
  key. A move of a row with encrypted fields needs the `secrets` phase.

## Whole-state encryption (`mode: full`)

- Inside each S3 shard (and each SQLite row), every row keeps in plaintext
  only what indexing and fencing need — `stack`, `address`, `pid`, `status`,
  `row_version`, `content_version`, and the shard's fence floors — and its
  payload is one `enc` blob under the stack data key (associated data:
  store, stack, address).
- Journal entries, run records, `exports` and `readers` objects are
  encrypted the same way (payload `enc`, keys in plaintext).
- Without `kms:Decrypt`, `state list` shows addresses only; `state show`
  (and `show ADDRESS`) needs it even without `--reveal` (the row is
  sealed; its encrypted fields still render `(sensitive)`); `plan` needs the
  `secrets` phase, and so do `remote()` reads of a `full`-mode producer
  ([16](16-remote-values.md)). That is the price; hence `fields` is the
  default.
- Independent of the mode, the S3 store refuses a bucket without default
  encryption and recommends SSE-KMS with a key restricted to Buldoz roles
  (defence in depth; it does not replace client-side encryption).

## Everything else that persists

| Artifact | Rule |
|---|---|
| Plan artifact ([08](08-plan.md)) | ◆ (M7.3) its optional `permissions` field (opt-in: `[permissions]` configured or `--check-permissions`) names secret refs (the URI a `get_secret` reads, the ref in `why.note`), sink URIs and KEK key URIs with their encryption context — never a value; sensitive values as HMAC, at any depth, also in a diff's `before`/`observed` (◆ review of 12-18, DX audit E1); ◆ plain providers' planned and prior states are not in it (step 5 of [tf-aws](../../plan/tf-aws.md#build-order): the planner keeps "unchanged or not" for their sensitive attributes and the apply plans with the provider again), so no `enc` field either. `bdz show` prints `(sensitive)`, inside maps and lists too. |
| Journal | `call_digest` already HMACs; `outcome.raw` and every diagnostic are **redacted** (below) before writing. |
| Lock file ([06](06-synth-rpc.md#lock-file)) | never a sensitive value: a lookup or data source returning one is refused unless it returns a `secret` ref. |
| Logs, `--json` events | redacted; sensitive values render as `(sensitive)`. |
| Registry, IR | never contain values of secrets by construction. |

### Redaction

During a run the engine holds the plaintext of every sensitive value it
resolved or received. Before anything is persisted or printed it replaces
each of them (and their base64 / URL-encoded / JSON-escaped forms) by
`(sensitive)` in raw provider errors, diagnostics, journal outcomes, logs
and events. Values shorter than 6 characters are not substring-redacted
(too many false hits); they are still never rendered where the mark is
known. The CLI makes the run's redactor before the run starts, so what it
prints while the run is under way (the plan shown for confirmation) or
when it fails (an exception's message) is redacted too.

◆ **(review of 12-18) SQLite secure delete.** The SQLite store runs with
`PRAGMA secure_delete=ON`: what a write replaces or deletes is zeroed
instead of staying in the page's free space, so a row rewritten without a
plaintext (a migration, `bdz state rekey`) keeps no copy of it in
`state.db`. S3 stores keep noncurrent object versions until the bucket's
lifecycle expires them: a plaintext an older engine wrote stays there until
then.

### Process hygiene

Core dumps disabled for the engine and its provider processes
(`RLIMIT_CORE = 0`, `PR_SET_DUMPABLE = 0` on Linux); secrets are handed to
providers only in the calls that need them; credentials and data keys are
never written to disk.

## Plan without secrets

`--no-secrets` ([10](10-credentials.md#plan-without-secrets)) means no
`secrets` phase, so neither data keys **nor the HMAC key** (state readers
must not be able to test guesses against stored HMACs). Every path compared
through an HMAC (given secrets, write-only fields, `enc` fields) is planned
as unknown with envelope `update` and narrowed at apply. For plain Terraform
providers whose prior state contains `enc` fields — or whose desired values
hold a secret or sensitive literal the plan does not resolve — the engine
plans those resources with its own diff only (a warning lists them) and
lets the provider's `PlanResourceChange` run at apply, under the envelope
rule of [08](08-plan.md#envelope-rule-the-answer-to-q1) (step 5 of
[tf-aws](../../plan/tf-aws.md#build-order), SC-12). With the `secrets`
phase, the plan-time `PlanResourceChange` gets the prior state's sensitive
values decrypted ([05 § plan_resource](05-backend.md#plan_resourcetype-prior_applied-prior_private-observed-desired--planned)); the plaintext stays in the run's memory
(redactor), never in the plan. ◆ A refresh's `ReadResource` of a plain
provider's object sends the row's last provider state the same way (step 6
of tf-aws, [05 § observe](05-backend.md#observerequests--stream-of-observation)):
`enc` fields decrypted when the run holds the store keys, else null; HMACs
null (one rule at plan and at apply, so a plan file's observations compare).

## Prototype decisions (step 14, proposals)

What the Python prototype settled where this spec left room. Each is a
**(proposal)** until reviewed.

- **KEK operations go through the provider** (proposal): `kms:[<backend>@]<key-uri>`
  KEKs are served by the backend owning the key, with two extension calls in
  the `secrets` phase, `WrapKey` / `UnwrapKey`
  ([05](05-backend.md#operation-mapping)), carrying an encryption context
  `{store, stack, purpose, key_id}` (`stack: "*"` for HMAC keys) so a KMS key
  policy can grant decrypt per stack. Providers list the schemes they serve in
  `capabilities.kek_schemes`. The engine never talks to a KMS itself.
- **◆ Proposal — trusted KEKs** (security review, 2026-12-17): the engine
  wraps and unwraps only with a KEK the project trusts — the configured
  one, one listed in `buldoz.toml` `[store] keks`
  ([13](13-cli-config.md#buldoztoml)), or any passphrase KEK (the passphrase
  authenticates the wrapping, `meta` never holds it). A key record or
  `encryption.kek` naming another `kms:` KEK is refused (`kek_not_allowed`).
  **Migration**: a store whose key records use a `kms:` KEK that no job
  passes explicitly must list it in `[store] keks`.
- **Passphrase KEK** (proposal): `passphrase:argon2id:<salt>` for local
  SQLite stores; the passphrase comes from `settings.encryption.passphrase`
  or `BULDOZ_PASSPHRASE`, never from the store. `age` recipients are not
  implemented yet.
- **Legacy mode** (proposal): with no KEK configured and no keys in `meta`,
  15 is not in force — a development HMAC key, and generated secrets
  are HMACed (kept only through a sink). Keys are created by
  `bdz state keys init` or by the first apply once a KEK is configured; a
  plan never creates them.
- ◆ **Proposal — keys on first use (DX audit E2).** A plan file carries a
  sensitive literal (a write-only property such as inline Lambda code, a
  value the program marks sensitive) only sealed, which needs store keys
  (`planfile.sensitive_literal`); a new project met that wall at its first
  `bdz plan`, and the plain store that plan had just made refused `state
  init --kek`. Now:
  - `bdz state init --kek passphrase` on a store that exists **without
    store keys** adds them (fresh passphrase KEK, the HMAC key, the
    project's stack data key) instead of "already initialized"; refused
    while a stack has open journal entries (`bdz recover` first: they were
    made under the old HMAC key). A store that held state sees every
    HMAC-compared value (given secrets, write-only and sensitive literals)
    as changed once — the next apply sends it again, same value — as after
    any HMAC key change. `--store-id` / `--shards` still need a new store.
    `state init --kek passphrase` (new store or not) also creates the
    project's stack data key, which a plan could not.
  - `bdz plan` whose plan file must seal, on a **local (SQLite) store that
    holds nothing** (no stack with rows, runs, journal, exports or
    readers — the store this command made on first use) and has no store
    keys: the CLI creates them as `state init --kek passphrase` does, with
    `BULDOZ_PASSPHRASE`, else a passphrase typed twice on a terminal, says
    so, and plans again (the HMACs must be under the new key). The planning
    itself still writes nothing. Without a passphrase (`--json`, CI), on a
    shared store or on one holding state, it fails with the command to run;
    it never picks a passphrase or a KEK itself.
  - The CLI asks for the passphrase on a terminal when a store's keys are
    wrapped by a passphrase KEK and `BULDOZ_PASSPHRASE` is not set (once
    per command).
  - The store's `dev_hmac_key` is removed when its first wrapped HMAC key
    is created ([03](03-state.md#meta--authoritative-one-row-per-store)).
  Safer options taken: first-use creation only for an empty local store
  (a shared store's KEK is a deliberate choice: KMS, `[store] keks`), only
  with a passphrase the user gives, and the clear development key dropped
  rather than kept beside the wrapped one.
- **◆ Proposal — the development HMAC key is per store** (security review,
  2026-12-17). It was a public constant, so anyone holding a row, a
  journal entry or a plan file could test guesses of a secret offline.
  Each store now gets 32 random bytes at `state init`
  (`meta.dev_hmac_key`, [03](03-state.md#meta--authoritative-one-row-per-store));
  a store made before gets one at its first writing run (apply, refresh,
  recover, rebuild — never a plan or an applied plan file, which keep the
  key their rows or plan were made with). Chosen over refusing sensitive
  values without a KEK, which would end the zero-setup local mode.
  **Residual risk**: the key is in `meta` in clear, so whoever can read the
  store can still test guesses (as with the constant); only a KEK closes
  that (the HMAC key is then wrapped, and `--no-secrets` readers never get
  it). **Migration**: on an older keyless store, the first apply after the
  upgrade sees every HMAC-compared value (given secrets, write-only and
  sensitive literals) as changed and sends it once more, same value.
- **Generated secrets carry their HMAC** (`hk`, `h` in the `enc` field), and
  every rewrite of `observed` (update, refresh, recover, move, rebuild)
  carries the row's `enc` fields over: a provider returns a generated secret
  once.
- **Derived values**: an `interp` or `cel` over sensitive values is stored
  and planned as the HMAC of the computed string, with the secret refs it
  came from (`refs`), so a secret change between plan and apply still stops
  the action ([08](08-plan.md#apply)).
- **Rebuild** ([03 § Rebuild](03-state.md#rebuild)) (proposal): the applied
  inputs are unknown, so a value read back is classified from the program
  and the registry: a property the program sends as a sensitive value (a
  secret, a marked literal, a value derived from one, or a reference to a
  sensitive attribute of another node) is stored as the HMAC of what came
  back (echoed); a provider-marked sensitive property the program does not
  send is stored as an encrypted field when store keys exist (generated),
  else as its HMAC. Without the program only the provider marks are known.
- **`full` mode keeps in clear** (proposal): rows `pid`, `status`, `move`;
  journal `run_id`, `seq`, `stack`, `address`, `status`; runs `run_id`,
  `stack`, `status`, `plan_hash`. Exports and readers are sealed whole.
  Without the stack's data key `state list` shows addresses only and writes
  are refused.
- **◆ Proposal — `full` mode refuses plaintext** (security review,
  2026-12-17): once a store is in `full` mode, a row, journal entry, export
  set or reader list of a stack without its sealed payload (`$p`) is refused
  (`encryption.corrupt`) instead of read as plaintext — otherwise anyone
  with write access to the store could plant rows the engine acts on.
  Stacks that already held plaintext when the mode came into force are
  listed in `encryption.plaintext_stacks` ([03](03-state.md#meta--authoritative-one-row-per-store)) and read
  as they are until `bdz state rekey -s <stack>` reseals them (rows, open
  journal entries refused first, exports, readers) and drops the stack from
  the list. Run records stay readable in clear (history only; the engine
  does not act on them). **Migration:** a `full`-mode store made before
  this change has no list and keeps accepting plaintext in every stack
  until its first `bdz state rekey`, which records the list (every other
  stack); rekey each stack to close it.
- **Plan files** ([08](08-plan.md#artifact)) (proposal): sensitive literals
  of the program and values derived from secrets travel encrypted in a
  top-level `sealed` map (HMAC value → `enc` under the stack data key,
  associated data `[store, stack, "plan", nonce, v]`). A `--no-secrets`
  plan has no HMAC key and so cannot seal: a `--no-secrets` plan whose
  actions send such values cannot be written to a file
  (`planfile.sensitive_literal`); planning in-process still works.

