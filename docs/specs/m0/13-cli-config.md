# 13 — CLI and project configuration

The user-facing surface: `buldoz.toml` and the `bdz` commands. Behaviour
lives in the other docs; this one only names it and fixes precedence.

**(proposal)** — whole doc.

## Project layout

```
myinfra/
  buldoz.toml        project configuration (committed)
  buldoz.lock        lookups, provider and registry pins (committed, 06 / 11 / 13)
  main.py              entry (configurable)
  registry/            optional project overlay layer (11)
  .buldoz/           local only, git-ignored: state.db (SQLite store), plans/
```

Caches (registry bundles, inventory) live in `~/.cache/buldoz/`, never in
the project.

## `buldoz.toml`

```toml
[project]
name = "demo"                     # get_project()
runtime = "python"                # python or deno (TypeScript/JavaScript, 12 § A1)
entry = "main.py"                 # default main.py (python), main.ts (deno); suffix must fit the runtime
stack = "demo-{stage}"            # formatted with config values; must be a valid stack name (01)
previous_stacks = []              # stack rename: e.g. ["demo-old-{stage}"], see 14
adopt = "tf-import/{stack}.json"  # (decided 12-31) the stack's adoption file, when it exists (01 § Adopt); written by bdz import terraform
python = ">=3.12"

[config]                          # Config().get/require("…"); Config("aws").require("region")
stage = "dev"
"aws:region" = "eu-west-3"        # default provider (12 § B6)
"aws:account" = "123456789012"
db_password = { secret = "ssm:/demo/db-password" }   # Config().require_secret("db_password")

[store]
url = "sqlite:.buldoz/state.db" # or "s3://bucket/prefix?region=eu-west-3"
keks = []                         # ◆ KEKs this project trusts: ["kms:aws.paris@alias/buldoz"] (15 § Keys)

[registries]
aws = "2026.12"                   # resolved to a root hash in buldoz.lock

[providers]                       # backend kinds this project uses (05 § Wire protocol)
aws = { source = "buldoz/aws", version = "0.3" }                             # Buldoz provider
tfrandom = { source = "registry.opentofu.org/hashicorp/random", version = "3.6.3" }   # plain Terraform provider

[refresh]
max_age = "PT10M"
[refresh.types."aws:AWS::IAM::Role"]
max_age = "PT1H"

[synth]
timeout = "PT2M"

[credentials.default]             # see 10
source = "ambient"

[reconcile]                       # (proposal, M6) read by the reconciler at the reconciled revision, 17
resync = "PT1H"

[permissions]                     # (proposal, M7.3) the apply pre-check and documents, 18 § CLI
check = "warn"                    # off (default) | warn | enforce; unknown = "warn" | "fail"; check_with = "observe"
record = true                     # plans carry `permissions` (default false: a plain plan computes nothing)
[permissions.principals."aws.paris"]
apply = "arn:aws:iam::123456789012:role/buldoz-apply"

# Environments: overlays on everything above, selected with -e / BULDOZ_ENV
[env.prod]
config = { stage = "prod" }
store = { url = "s3://acme-buldoz-state/demo?region=eu-west-3" }
[env.prod.credentials."aws.paris".apply]
source = "assume_role"
role_arn = "arn:aws:iam::123456789012:role/buldoz-apply"
base = "web_identity"
```

- Environments overlay tables key by key (same merge-point rule as registry
  overlays: a leaf replaces, tables merge).
- What is **not** here, on purpose: the HMAC key location and S3 shard count
  (they belong to the store, set once by `bdz state init`, stored in `meta`,
  [03](03-state.md#meta--authoritative-one-row-per-store)), and anything that
  changes what the program declares (that's the program). The two exceptions
  are `stack` and `previous_stacks`: they name the stack rather than its
  content, and are templated with config values like it.
- **◆ Proposal** (security review, 2026-12-17): `[store] keks` is not the
  KEK's location but a **trust anchor**: the KEK URIs this project accepts
  in the store's key records. `meta` is writable by whoever can write the
  store, so a `kms:` KEK named only there (a planted data key wrapped under
  an attacker's KMS key, or a planted `encryption.kek` new keys would be
  wrapped with) is refused (`kek_not_allowed`) unless it is listed here or
  given explicitly (`settings.encryption.kek`). Passphrase KEKs need no
  entry: their wrapping is authenticated by the passphrase.

### Providers

- The key of each `[providers]` entry **is the backend kind**, i.e. the
  type namespace in the IR (`aws:AWS::S3::Bucket`, `tfrandom:random_id`).
  Buldoz providers suggest their own kind (`aws`); a plain Terraform
  provider gets the key the project chooses, and a key used twice is an
  error. So Buldoz's native `aws` and HashiCorp's AWS provider (`tfaws`,
  say) can coexist.
- `source` is a Buldoz provider name or a Terraform registry address
  (`registry.opentofu.org/<ns>/<name>`); `version` is exact.
- **(proposal, #40)** `plain_overlay` (a `source` or `command` entry): the
  path of the plain-provider overlay ([05](05-backend.md#plain-provider-overlay)),
  relative to the project root; without it, `<kind>.json` in the
  `BULDOZ_PLAIN_OVERLAYS` directories. A binary the schema cache marks as
  a plain provider and whose overlay is not found is refused before
  launch.
- A **project provider** is declared with `project =` instead of
  `source`/`version`: code next to the program, run by an engine-managed
  worker and pinned by a **code fingerprint** in `buldoz.lock`
  ([19 § Declaration](19-project-providers.md#declaration)).

  ```toml
  [providers]
  hooks = { project = "providers/hooks", allow = { net = ["hooks.internal"] } }
  ```

  - `project` is the boundary: a directory under the project root holding a
    Python package (or a Deno module directory, its `mod.ts`), or `buldoz:<name>`
    for an SDK built-in (`buldoz:command`, `bdz.Command`; it implies its
    allowances — `run = true` — and a contrary `allow` key is an error,
    [19 § Declaration](19-project-providers.md#declaration)). Required;
    exclusive with `source` and `command` — exactly one of the three.
  - `runtime` (`python` | `deno`; default `[project] runtime`; an SDK
    built-in always runs on `python`), `code`
    (extra fingerprinted, importable directories under the root, default
    `[]`), and `allow` (worker allowances: `run`, `net`, `read`, `write`,
    `env`; default none of them — deny all) are per
    [19 § Declaration](19-project-providers.md#declaration); `pass_env` and
    `env` work as for any provider.
  - A `project` path outside the root, a key used twice, or `source` next
    to `project` is a configuration error.
  - At resolve the engine fingerprints the code, generates the namespace's
    bundle from the worker's entries (cached by fingerprint) and writes the
    lock's `providers.<kind>` (project shape) and `registries.<kind>`
    entries; `--locked` refuses a changed fingerprint **before any worker
    starts** ([19 § Fingerprint and lock](19-project-providers.md#fingerprint-and-lock)).
- The resolved binary's hash per platform is recorded in `buldoz.lock`
  (`providers` section, [06](06-synth-rpc.md#lock-file)), and the plan pins
  the hash it used ([08](08-plan.md#artifact)); a different binary at apply
  is refused. Binaries are cached in `~/.cache/buldoz/providers/<hash>/`.
- **◆ Proposal — pins enforced** (security review, 2026-12-17), for plain
  Terraform providers:
  - `hashes` are the release archive's (zip) SHA-256 for **every** platform
    the release's **signed** `SHA256SUMS` lists
    (`terraform-provider-<name>_<version>_<os>_<arch>.zip`; hashicorp/aws
    6.75.0 lists 15, `openbsd_386` and `solaris_amd64` among them), the
    registry's `packages` (`zh:`) hashes having to agree with it (a
    `packages` platform the file does not list is not recorded);
    `protocols` the plugin protocols the registry lists; `executables` the
    unpacked executable's SHA-256 on the platforms where it was installed
    ([lock.schema.json](lock.schema.json)). **◆ Decided** (tf-aws step 2):
    no `h1:` hashes — Buldoz neither reads nor writes OpenTofu's lock file;
    adding them later is additive.
  - Install checks the **OpenPGP signature of `SHA256SUMS`** against a
    signing-key fingerprint pinned in Buldoz (OpenTofu's key for
    `registry.opentofu.org/hashicorp|opentofu`, HashiCorp's for
    `registry.terraform.io/hashicorp`) or listed in the entry's
    `signing_keys = ["<fingerprint>"]` — never against the key the same
    registry answer carries alone — then the registry `shasum` and the
    lock's pin (every platform) against that signed file, all **before**
    downloading the archive, then the archive's hash. `gpg` runs in a
    throw-away home; without GnuPG the install fails.
  - **◆ Proposal** (tf-aws step 2) — install manifest, no per-run hash:
    the installed directory gets `.buldoz-install.json` (zip and
    executable hashes, protocols, and a stamp of the executable: size,
    mtime, ctime, inode) and is made read-only. A cached copy is used if
    its manifest names the zip, records the lock's `executables` hash
    (when pinned) and its stamp still matches: no hash of the executable
    (0.64 s for hashicorp/aws's 815 MB; the check costs < 0.2 ms). A stamp
    that no longer matches (a restored CI cache, a write, a `touch`, a
    chmod — ctime cannot be set back without root) re-hashes it once and
    stamps it again; a hash mismatch is refused, never silently replaced.
    `bdz lock verify` always re-hashes. With this platform's zip pinned
    and its copy cached, no registry call is made, also when the lock was
    written on another platform (no `executables` entry for this one).
  - The plan pins this platform's zip hash from the lock
    ([08](08-plan.md#artifact)); at apply the installer checks the cached
    copy against the lock, then the plan's pin is compared with the lock's.
  - **◆ Proposal** `bdz cache prune [--dry-run] [--keep-lock <file>…]`:
    removes the installed copies (and their cached schemas) no kept lock
    pins on any platform — the project's `buldoz.lock` and each
    `--keep-lock` — plus staging directories of installs that stopped a
    day ago; refused when there is no lock to keep. The cache is shared
    by every project of the machine: a copy another project needs is
    downloaded and verified again on its next run.
  - Strict mode (`--locked`, CI) refuses a provider the lock does not pin,
    pinned for another source or version, or without this platform's
    hash; resolve mode records the pin. A registry answer differing from
    the pin fails in both modes.

### Provider environment

**◆ Proposal** (security review, 2026-12-17). A provider process does not
inherit the engine's environment. It gets:

1. the allowlist: `PATH`, `HOME`, `USER`, `LOGNAME`, `TMPDIR`, `TMP`,
   `TEMP`, `TZ`, `LANG`, `LC_*`, the proxy variables (`HTTP_PROXY`,
   `HTTPS_PROXY`, `NO_PROXY`, `ALL_PROXY`, lower-case forms too) and
   `SSL_CERT_FILE` / `SSL_CERT_DIR`;
2. the variables its entry's `pass_env` names — exact names or prefixes
   ending in `*` (`pass_env = ["AWS_*", "TF_LOG"]`). A provider whose
   source's name is `aws` (`buldoz/aws`, `<host>/hashicorp/aws`) passes
   `AWS_*` by default: its credential chain for `source = "ambient"`
   ([10](10-credentials.md));
3. the values of its entry's `env` table;
4. **◆ proposal** (2026-12-18) for a Buldoz provider run as a Python package
   (`source = "buldoz/<name>"`): `PYTHONPATH` = the `sys.path` entry the
   engine found the package under, unless it is a site directory or 2–3 set
   it. The process imports the package, and the bundle it ships, that the
   engine resolved — also when the engine found it through its own
   `PYTHONPATH`, which is not passed. The registry entries it implements
   are checked ([05 § describe](05-backend.md#describe--description));
5. **◆ proposal** (2026-12-18) for every provider whose namespace has a
   registry bundle: `BULDOZ_<KIND>_REGISTRY` = the bundle the engine uses
   (a project layer included; at the apply of a plan file, the entries the
   plan embeds), unless 2–3 set it
   ([05 § describe](05-backend.md#describe--description)). A layered
   project needs no provider setting.

`BULDOZ_PASSPHRASE` is never passed: the engine reads it once at start and
removes it from its own environment. Other `BULDOZ_*` variables are not
passed unless listed (or set by the engine, 5). The synth program gets
`LANG`, `LC_*`, `PATH` only (a Deno program also `DENO_DIR` and Deno's own
switches, [06 § Process model, Deno](06-synth-rpc.md#process-model-deno));
the data-source worker those plus the proxy and CA variables
([06](06-synth-rpc.md#user-data-sources)). `BULDOZ_DENO` (engine side, not
passed) names the `deno` executable when it is not on `PATH`.

```toml
[providers]
tfaws = { source = "registry.opentofu.org/hashicorp/aws", version = "6.75.0" }   # AWS_* by default
gh = { source = "registry.opentofu.org/integrations/github", version = "6.6.0", pass_env = ["GITHUB_TOKEN"] }
```

### Precedence

CLI flag > environment variable > `[env.<name>]` > top level > built-in default.

| Setting | Flag | Variable |
|---|---|---|
| program root | `-C <dir>` | — |
| environment | `-e <name>` | `BULDOZ_ENV` |
| config value | `-c key=value` (repeatable) | `BULDOZ_CONFIG_<KEY>` |
| stack | `-s <stack>` | `BULDOZ_STACK` |
| store | `--store <url>` | `BULDOZ_STORE` |
| strict lock file | `--locked` | `BULDOZ_LOCKED=1` (CI) |
| status line **(proposal)** | `--json` (off) | `BULDOZ_NO_PROGRESS=1`, `BULDOZ_PROGRESS=off\|ascii`; also off with `CI`, `TERM=dumb`; `NO_COLOR`, `COLORTERM` ([§ Status line](#status-line)) |

Config values from `-c` and `BULDOZ_CONFIG_<KEY>` are **text** (programs
convert with `get_int`, `get_bool`…); only an inline TOML array or table is
parsed, e.g. `{ secret = "env:X" }`. `__` in a variable name stands for `:`
(`BULDOZ_CONFIG_AWS__ACCOUNT` → `aws:account`). When synth fails, the CLI
prints the end of the program's stderr (redacted) **(proposal)**.

## Commands

Global: `-C`, `-e`, `-c`, `-s`, `--store`, `--json` (JSON-lines events on
stdout for CI), `-v`. ◆ `-v` also shows the engine's log lines (a read
retried, [05 § observe](05-backend.md#observerequests--stream-of-observation);
a perpetual-diff suspect) on stderr as `info: …` / `warning: …`, redacted;
with `--json`, `log` events (`level`, `logger`, `message`). ◆ **(proposal)** `bdz --version` prints `bdz <version>
(<engine>)` on stdout and exits 0; `--help` and `--version` load nothing but
the CLI (target: < 50 ms).

**(proposal)** Export changes are changes like resource actions: the plan's
summary line counts them (`Plan: 1 update, 1 export change.`, `Plan: 0
resource changes, 1 export change.`), the `plan` event carries `changes:
{resources, exports}` next to `exports`, and `apply` reports what it wrote
(`Exports written: vpc_id (added).`; event `apply.exports: [{name,
change}]`).

◆ **(DX audit E4, E5)** What a plan sends and what an apply did, as a
reader needs it (human output; `--json` only gains fields):

- **Program spelling.** Property paths read as the program wrote them: the
  registry's `names` (the front-end mapping of [02](02-registry.md), embedded
  in the plan's `registry`) turn `VisibilityTimeout` into
  `visibility_timeout` and `Tags.owner` into `tags.owner`; map keys stay as
  written. The `python` runtime spells properties that way
  ([12 § B2](12-frontend.md#b2-modules-and-classes)); the JSON keeps the
  registry names. ◆ A `deno` program spells them in camelCase
  ([12 § C2](12-frontend.md#c2-names)): the display picks the spelling from
  `[project] runtime` (`visibilityTimeout`; a plan file shown outside a
  project falls back to the snake spelling).
- **A create lists its inputs**, one leaf a line (`redrive_policy.max_receive_count: 5`),
  without the engine's ownership markers (`buldoz:…` tags, `buldoz-…`
  labels), sensitive values as `(sensitive)`; folded past 12 lines, all
  with `-v`.
- **Values known only after apply are named**, with where they go:
  `dlq.arn → queue.redrive_policy` (the plan's `unknowns`).
- **Export changes show their value** when the plan knows it, sensitive
  ones excepted (`export bucket_name: added = uploads-h6le5um`; `= (known
  after apply: bucket.arn)`, `= (sensitive)`); `plan` event:
  `exports[].value`. The value is computed by the planner for the CLI and
  is **not** in the plan artifact (no schema change): `bdz show <plan>`
  shows literal values only.
- **Apply streams one line per action as it ends**, in completion order,
  with its duration (`done      create worker (5.1 s)`); the final report
  lists only the rest (stale, blocked before starting), `Exports written:`,
  then the stack's export values as `bdz output` prints them (`Outputs:`,
  sensitive ones `(sensitive)`) when the apply did something. `apply`
  event: `outcomes[].seconds`, `outputs: {name: value}`.
- **What an action's provider printed is folded under it (decided 12-23,
  [19](19-project-providers.md#the-worker) PP4-2).** For a project
  provider (a `bdz.Command`'s command output), the lines the worker printed
  while serving the action are captured engine side and shown under the
  action's line: the last 5, indented, `… N earlier lines (-v shows them
  all)` above them when there are more; the worker's `INFO
  buldoz.project.<kind>:` prefix is dropped, other levels read
  `warning: …`. Redacted like every log line; a sensitive stream stays
  `<redacted> (N bytes, sensitive)`. With `-v` the lines are shown whole
  as they come (the log lines above) and not folded again. With `--json`
  they are `log` events (`level`, `logger: buldoz.engine.project`,
  `message`, plus `action` and `address`), emitted when the action ends
  (as they come with `-v`).

◆ **(DX audit E9, E10)** What the program says is shown, as Pulumi's
"Diagnostics": every command that runs synth prints the program's `log`
records (`buldoz.log.info/warn/error`; `debug` under `-v`), then what it
printed on stdout and stderr, one `synth: <line>` each on **stderr** (stdout
stays the command's own: the IR of `bdz synth`, the plan), before its own
output; `--json` carries them in a `synth_output` event (`logs`, `stdout`,
`stderr`). A program that raised is reported by the runtime's own text
([12 § A7](12-frontend.md#a7-errors), `main.py:12: <message>` …) as the error, after
what it logged and printed — not wrapped in `SynthError: ProgramFailed: the
program exited with code 1`; exit code 1 as any error (the program's own
exit code is not passed through: 2–7 mean something else here). Other synth
errors (`LockMiss`, `InvalidIR`, `NoEmit`, `Timeout`, …) keep their code.

| Command | Does | Spec |
|---|---|---|
| `bdz init` | Create `buldoz.toml`, `main.py`, `.gitignore` entry. | |
| `bdz synth [--out f]` | Run synth, print/write the IR. A provider is started only when the program reads through it (an inventory, a lookup's credentials) **(proposal, #40)**. | 06, 12 |
| `bdz plan [--out f] [--strict] [--refresh auto\|full\|none] [--no-secrets] [--target p…] [--detailed-exitcode] [--check-permissions]` | Synth + observe + plan. Writes nothing to the store. ◆ **(DX audit E2)** Except, on an empty local store, the store keys a plan file needs to seal a sensitive literal (passphrase KEK, [15](15-secrets.md#prototype-decisions-step-14-proposals)). **(proposal, M7.3)** `--check-permissions`: computes the plan's `permissions` field (otherwise only with `[permissions]` `check` on or `record = true`) and checks it against the identities that will apply it, a "Permissions" section and a `permissions.check` event; a denial is a `permission_denied` strict finding ([18 § plan --check-permissions](18-permissions.md#bdz-plan---check-permissions)). | 08, 09, 10, 18 |
| `bdz apply [plan] [--expect-hash h] [--yes] [--strict] [--target p…] [--destroy] [--permissions-check off\|warn\|enforce]` | Apply a plan file, or plan+confirm+apply. `--destroy` plans as if the program declared nothing (all owned resources deleted, `protect` still applies). **◆** A plan file needs its `.auth` sidecar, or `--expect-hash` ([08 § Apply](08-plan.md#apply)). **(proposal, M7.3)** `--permissions-check` overrides `[permissions] check` (default `off`: no check call) for this run (08 step 4b). | 08, 18 |
| `bdz destroy [--yes] [--target p…] [--refresh auto\|full\|none] [--from-state]` | **◆ Proposal (DX audit E3)** `apply --destroy` under its own name; the plan's reasons read `destroy` (also for `plan --destroy`), and a `protect`ed resource is refused with "cannot be destroyed (remove `protect` first)". When the program does not synthesize, the stack is destroyed from its **state**: an IR declaring nothing, whose backend instances are the ones the rows recorded (`backend_config`, [03](03-state.md#resources)); on a terminal after a warning naming the synth error and the usual confirmation of the plan, otherwise (`--yes`, `--json`, no terminal) only with `--from-state`: a script never falls back silently. `--from-state` does not run the program at all. A live row written by an engine that did not record its backend instance refuses the destroy from the state. | 08 |
| `bdz show <plan>` / `bdz show <address>` | Render a plan / a resource (state + last observation + origin). | 08 |
| `bdz refresh [--target p…]` | Observe and update the cache rows; no changes in the cloud. | 09 |
| `bdz recover` | Finish or roll back interrupted journal entries, including moves found from either stack. | 03, 14 |
| `bdz whoami` | Principal per (backend, phase), checked against backend config. | 10 |
| `bdz state init [--hmac-key ssm:/…] [--kek kms:…\|age:…\|passphrase] [--encryption fields\|full] [--shards n] [--store-id id]` | Create the store's `meta`. **(proposal)** `--store-id` reuses the id of a lost store (the managed-by marker of any owned object), so `state rebuild` can find its objects. ◆ **(DX audit E2)** `--kek passphrase` also creates the project's stack data key, and on a store that exists without store keys adds them instead of refusing ([15](15-secrets.md#prototype-decisions-step-14-proposals)). | 03, 04, 15 |
| `bdz state list \| show <a> [--reveal] \| history <a>` | Inspect rows; `--reveal` decrypts sensitive fields (`secrets` phase). | 03, 15 |
| `bdz state keys list \| rotate [--stack s] [--hmac] \| delete <key_id>` | Data and HMAC key management; deletion rules in 15. | 15 |
| `bdz state rekey [-s stack]` | Re-encrypt fields under the active data key. | 15 |
| `bdz state readers [<address>\|export:<name>] [--prune]` | Which stacks read this stack's rows and exports. | 16 |
| `bdz output [name]` | Evaluate the stack's exports now from current rows; sensitive ones shown as `(sensitive)`. | 16 |
| `bdz state rebuild [--dry-run] [--prune] [--no-owner-index]` | Rebuild rows from the cloud; with the program when it is available (digest addresses, natural keys), else from markers and exclusive collections only. Exit 0 whether or not conflicts or vanished rows were reported (they are in the report), 1 refused, 5 lease held. **(proposal)** Exports are not restored: the report lists the program's export changes, which the next apply writes ([16](16-remote-values.md#b-exports-producer-side)). **◆ Proposal** `--no-owner-index`: list every type by owner even when the provider serves a tag index ([03 § Rebuild](03-state.md#rebuild), [05 § owned_types](05-backend.md#owned_typesstore_id-stack--types-complete_for)). | 03 |
| `bdz state release <a>` | Remove markers and tombstone, leave the object (manual `retain_on_delete`). | 03 |
| `bdz state forget <a>` | Drop a row without touching the cloud. Requires typing the address. | |
| `bdz state migrate \| hmac-audit` | Eager migration; key rotation audit. | 03 |
| `bdz state copy --to <url> [--all]` | **(proposal)** Copy the stack's state (`--all`: every stack's) into another store keeping the same store id: rows with their versions, tombstones, exports with their version, readers entries, and `meta` (store id, HMAC and wrapped data keys, settings, event cursors); encrypted fields travel as they are. The target must be empty: not initialised, or initialised with `state init --store-id <same id>` and holding nothing. Refused when a copied stack has open journal entries or transitional rows (`bdz recover` first) or a live lease (exit 5); holds an exclusive lease on each copied stack while copying; verifies by reading back (counts and content hashes); never writes or deletes anything else in the source. A copy that did not finish leaves the target flagged (`meta.copy`) and every command refuses it: delete the target and copy again. Runs and journal history are not copied. A relative SQLite path is relative to the project root. | 03, 04 |
| `bdz lock refresh [--kind k] \| prune \| verify` | Lock file maintenance. **◆ Proposal** (tf-aws step 2): `verify` also re-hashes the installed copy of every plain Terraform provider the lock pins for this platform (exit 1 on a mismatch). | 06 |
| `bdz cache prune [--dry-run] [--keep-lock <file>…]` | **◆ Proposal** (tf-aws step 2) Remove installed providers and cached schemas no kept lock pins ([§ Providers](#providers)). | 13 |
| `bdz registry upgrade <ns> [version]` | Move a registry pin. | 11 |
| `bdz sdk stubs` | Generate `.pyi` stubs for the pinned registries. | 12 |
| `bdz permissions show [--plan f] [--phase p[,p…]] [--backend b…] [--target p…] [--scope-tags\|--no-scope-tags] [--exclude-contingent] [--format text\|json]` | **(proposal, M7.1)** The permissions the stack's identities need, per backend and phase (stack mode: synth, rows, lock file, registry; plan mode: what applying the plan file needs), aggregated, with coverage per backend; no credentials, no cloud call (stack mode reads the store). Text by default; `--format json` prints the neutral document ([permissions.schema.json](permissions.schema.json)); `--json`: one `permissions.requirements` event carrying it. Exit 0, unknown types included. `--ir f`: stack mode from a synthesized IR. | 18 |
| `bdz permissions policy [--plan f \| --ir f] [--phase p[,p…]] [--backend b…] [--format native\|json] [--out dir] [--scope-tags\|--no-scope-tags] [--no-guard-markers] [--compact] [--merge-phases]` | **(proposal, M7.3)** Provider-native documents per (backend, phase) through each provider's render (`json`: the neutral list; a backend whose provider renders nothing: the neutral list, said on stderr); `--out dir`: `<backend>.<phase>.<n>.json` plus `index.json`; options from `[permissions.render.<kind>]`. No credentials, no cloud call. Exit 0. | 18 |
| `bdz permissions check [--plan f \| --ir f] [--phase p[,p…]] [--principal b=id…] [--format text\|json] [--fail-on-unknown]` | **(proposal, M7.3)** The requirements (default phases observe, secrets, apply) against the principals that will run them, through each provider's check with the `check_with` credentials. Exit 0 nothing denied, 3 a denial (or an unknown with `--fail-on-unknown`), 1 error. | 18 |
| `bdz reconcile …` | **(proposal, M6)** One reconcile iteration (`--once`), status, enrollment: [17 § CLI additions](17-reconciler.md#cli-additions) (◆ what M6.1 built is listed there). | 17 |
| `bdz convert <dir> …` | **(proposal, tf-convert)** Served by the optional `buldoz-convert` package through the `buldoz.commands` entry point group (`convert = buldoz_convert.cli:command`, called with the arguments after `convert` and `prog`; it prints its own output and `exit` event); every argument after `convert` is the package's (a `--json` before it is passed on). Without the package: the error names it, exit 1. `--help` lists the command without looking the entry point up. Options and exit codes: [tf-convert § CLI](../../plan/tf-convert.md#cli). | |
| `bdz import terraform [--state PATH\|s3://…] [--workspace NAME] [--map FILE] [--registries ns=path…] [--dry-run] [--report FILE] [--fail-on-secrets]` | **(decided 12-31, [tf-import](../../plan/tf-import.md))** Reads a Terraform state (format 4: a local file, the S3 object of the address map's `state`, or `--state`) and the converter's `tf-address-map.json`, read only (one S3 `GetObject` with ambient credentials; never the Terraform lock, the store or another cloud call). Writes the stack's adoption file (`[project] adopt`, added when absent) and fills the empty account keys the map's `accounts` names; `--dry-run` writes nothing. Exit 0 written, 1 error (unreadable or encrypted state, invalid map, tainted or deposed instances, an account key set to another account), 3 written with something that needs a human (or a secret, with `--fail-on-secrets`). The next step is `bdz plan --strict`. | 01, tf-import |

Adoption and moves have no command: they are declared in the program
(`adopt=`, `aliases=`, `moved_out`) or **(decided 12-31)** in the project's
adoption file (`[project] adopt`, [01 § Adopt](01-ir.md#adopt)), so they
are reviewed in a plan like any other change
([14](14-stack-moves.md#no-bdz-state-move-command)). `bdz import
terraform` only writes that file; the plan adopts.

`bdz apply` also takes `--lock-timeout <duration>` (default `PT5M`): how long
to keep retrying lease acquisition before exit 5 ([14](14-stack-moves.md#locking)).

### Status line

**(proposal, 2026-12-19)** While a command that reads or changes the cloud
runs (the commands that run the engine: `plan`, `apply`, `destroy`,
`refresh`, `recover`, `state rebuild`, also `synth`, `lock`, `whoami`,
◆ `permissions show` in stack mode (its synth; not with `--plan`); not
`reconcile`, meant for unattended runs), one status line at the bottom of the
terminal says what it does, redrawn about 10 times a second, and is
erased when the command ends: the output, the streamed action lines
included, is exactly that of the same command without a terminal.

```
Bdz(                    0/8 · observing 120 resources · 0.4s
         Bdz(⣀          5/8 · updating sqs:jobs · 11s
            Bdz(⣦   ▂   5/8 · waiting lambda:api (settling) · 15s
       Bdz╰         ▄   5/8 · ✖ 1 failed · ⚠ throttled, retrying in 2s · 17s
```

**When.** On stderr (stdout stays the command's output), only when stderr
is a terminal, after the command has run 300 ms (fast commands never show
it). Never with `--json`, `CI` set (any value), `BULDOZ_NO_PROGRESS` set
(but to `0` or empty), `BULDOZ_PROGRESS=off` (or `0`, `no`, `false`,
`none`), `TERM=dumb`. `NO_COLOR` removes the colours, not the line.
`BULDOZ_PROGRESS=ascii` draws it in ASCII. Other output (action lines,
warnings, `-v` log lines) clears the line, is printed, and the line is
drawn again under it; a prompt (the apply confirmation, a passphrase, a
forget confirmation) pauses it. The cursor is hidden while the line is
drawn and shown again when the command ends, also on an error or
Ctrl-C. **(proposal)** `SIGTERM` and `SIGHUP` too: while the line runs
(handlers installed from the main thread only, never over an ignored
signal, the previous ones put back when the line stops), the signal erases
the line, shows the cursor, puts the previous handler back and is sent
again: the command ends killed by it (exit status 128 + signum), its journal
and leases as they would be without the line. The line never wraps: it is cut to the terminal's width less one
column (`…`), re-read at each frame.

**Text.** `<done>/<total> · ✖ <n> failed · <what> · <elapsed>`, the
counter only in a phase with a total, the failed count only when some
item of the phase failed. `<what>`: the latest wait (`waiting lambda:api
(settling)`, `waiting net/db (operation running)`, `lease held by another
run, retrying in 3s`; warnings signed: `⚠ throttled, retrying in 2s`,
`⚠ read incomplete, retrying in 1s`), `, +N more` when several; else the
actions running, grouped by verb (`creating lambda:api, kms:key, updating
sqs:jobs`, at most 8 then `, +N more`); else the phase (`synthesizing`,
`starting providers`, `checking credentials`, `recovering`, `reading change
feeds`, `observing 120 resources`, `reading collections`, `planning`,
`applying`, `writing observations`, `searching backends`, `writing rows`).
Phases with a total: observing (the resources read) and applying (the
actions). `<elapsed>` since the command started: `0.4s` below 10 s, then
`14s`, `2m05s`, `1h02m`. The text is redacted like all output (15).

**The dozer.** `Bdz(` on a track of at most 21 columns; the text starts 3
columns after the track (its end is implied by the counter column). The
track shrinks on a narrow terminal to keep 28 columns of text; under 12
columns, the text alone is shown.

- *Progress mode*: the dozer's place on the track is the phase's progress
  (done/total). It slides there one column at a time (about 0.09 s a
  column), never jumping; moving left it reverses, its blade tilted back:
  `Bdz╰`. A phase with a total starts again at the left.
- *The load*: every column moved forward scrapes dirt in front of the
  blade, one character of braille dots in two stacks filled from the
  bottom (a dot always rests on the bottom or on another dot): one dot
  `⢀` first, a new dot on the shorter stack (right on a tie) as the
  distance grows, up to 6 dots (`⣶`) over the whole track, and at a column
  that adds no dot one dot rolls to the other stack (`⣰` `⢸` `⣰`…): the load
  changes at every column. It stays while the dozer stops; it stops
  against the pile (or the column where the first dump lands).
- *Wait mode*: after 2 s with nothing finished (a long provider call, an
  operation polled, settling, a backoff, a lease wait), or at once in a
  phase without a total: the dozer pushes on to the end of the track with
  its load, dwells there 0.15 s, dumps it on the pile, backs up to the left
  (`Bdz╰`, empty blade) and pushes again: one pass about every 3 s. When
  something finishes it slides back to its real place.
- *The pile*: at the end of the track, `▁▂▃▄▅▆▇█`; each dump raises it by
  2/8 of a cell whatever the load (it grows evenly); a full column (`█`)
  overflows to the next column left, at most 4 columns. A load dumped when
  the dozer turns left (the progress went back) lands on the pile too. The
  pile starts empty when the line first appears and stays for the rest of
  the command: a record of the waits.

**Glyphs and colours.** The blade (`(` and `╰`) is amber: 256-colour 214,
or `#FFB800` when `COLORTERM` is `truecolor` or `24bit`; `Bdz` and the
dirt use the default colour. The failed count (`✖ 1 failed`) is red (SGR
31), a warning (`⚠ …`) yellow (SGR 33). No colour with `NO_COLOR`; the
signs stay. Every glyph is one column wide (`⚠` U+26A0 and `✖` U+2716
without the emoji selector). ASCII (`BULDOZ_PROGRESS=ascii`): `Bdz(`
forward, `Bdz\` reversing, load `.` `.` `:` `:` `#` `#` (1 to 6 dots), pile
heights `..:::###` (1/8 to 8/8), separator ` - `, signs `!` and `x`, cut
text ending in `...`.

The engine reports through a narrow, thread-safe interface (a phase and
its total, an item started or finished, a wait); without the line it is a
no-op, and nothing of it is loaded by `bdz --help` / `--version`.

### `--target`

- Value: address prefix(es), segment-wise (`network` covers `network/vpc`).
- Plan considers targeted resources **and observes their dependencies**, but
  only produces actions under the targets. An action required outside the
  targets (a dependency needs an update first) is reported as `skipped:
  outside target`, and any targeted action depending on it is blocked.
  **(proposal)** In the plan: `summary.skipped` lists them, the
  blocked actions carry the blocker reason `outside_target`.
- Apply takes leases on the target subtrees only; preconditions cover the
  rows read (targets + dependencies).

### Exit codes (all commands)

`0` success / nothing to do · `1` error · `2` changes planned (`plan
--detailed-exitcode`; resource actions or, **(proposal)**, export changes
alone — not under `--target`, which leaves exports untouched) · `3` strict findings under `--strict` (drift, a
change breaking another stack's reads, blocked resources, ◆ an adopted
object that differs from the program, #40) · `4` stale plan
or plan already applied · `5` lease held by another run · `6` apply
finished with some actions `failed`, `stale`, `exceeded` or `blocked` (the
rest applied) · `7` **(proposal, M6)** reconcile iteration ended with a plan
awaiting approval or held actions ([17 § CLI additions](17-reconciler.md#cli-additions)).
A usage error (unknown flag, invalid value) is `1`, with the usual `exit`
event under `--json`, never the argument parser's customary `2`, which CI
would read as "changes planned".
