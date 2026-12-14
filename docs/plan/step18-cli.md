# Step 18 — CLI surface (`buldoz` / `bdz`, `buldoz.toml`)

Spec: [13](../specs/m0/13-cli-config.md). Tests: CL-01…05 (07) in
`conformance/cli`, which run the installed `bdz` script as a separate
process (the suite never imports the CLI).

## Scope

- Console scripts `buldoz` and `bdz` (`buldoz_engine.cli:entry`), global
  options `-C dir`, `-e env`, `-c key=value`, `-s stack`, `--store`,
  `--locked`, `--json` (one JSON event per line on stdout), `-v`.
- `buldoz.toml` loading (`buldoz_engine.config`): `[project]`, `[config]`,
  `[store]`, `[registries]`, `[providers]`, `[refresh]`, `[synth]`,
  `[credentials]`, `[env.<name>]` overlays (tables merge key by key, leaves
  replace), stack name templating, precedence flag > `BULDOZ_*` variable >
  `[env.X]` > top level > default.
- Commands, each wired to the existing engine function (no logic of its
  own beyond argument handling and rendering):

| Command | Engine |
|---|---|
| `init` | writes `buldoz.toml`, `main.py`, `.gitignore` entry |
| `synth` | `run` synth only |
| `plan` (`--out`, `--strict`, `--refresh`, `--no-secrets`, `--target`, `--detailed-exitcode`, `--destroy`) | `run(plan_only)`, plan files (step 10) |
| `apply [plan]` (`--expect-hash`, `--yes`, `--lock-timeout`, …) | `run` / `apply_plan_file` |
| `show <plan\|address>` | `render.py` |
| `refresh`, `recover`, `whoami` | `run(refresh)`, `recover`, `whoami` |
| `output [name]` | exports evaluated from current rows (16) |
| `state init \| list \| show [--reveal] \| keys … \| rekey \| readers \| rebuild \| forget \| migrate \| hmac-audit` | store + `state_cmd`, `rebuild`, `migrate`, `crypto` |
| `state copy --to <url> [--all]` (added by [fix-engine-followups](fix-engine-followups.md)) | `state_copy.copy_state` |
| `lock refresh \| prune \| verify` | `lock.LockFile` |
| `registry upgrade <ns> [version]` | lock file `registries` pin |
| `sdk stubs` | `stubs.py`: `.pyi` per pinned registry under `typings/` |

- `--target` (13 § `--target`): actions only under the target prefixes;
  an action needed outside them is listed in the plan's
  `summary.skipped` (`reason: outside target`) and the targeted
  actions depending on it are blocked (`outside_target`); leases on the
  targets only; exports are not written by a targeted apply.
- Exit codes 0–6 for every command (13 § Exit codes).

## Decisions (proposals, flagged in 13 or the code)

- `sqlite:<path>` stores are created on first use; S3 stores need
  `bdz state init`.
- `-c key=value` and `BULDOZ_CONFIG_*` values are text, as in Pulumi
  (programs use `get_int`, `get_bool`…); only inline TOML arrays and tables
  (`["a"]`, `{ secret = "env:X" }`) are parsed. Parsing every value as TOML
  turned an account id into a number (found by buldoz-aws `test-infra`);
  `BULDOZ_CONFIG_AWS__REGION` → `aws:region` (`__` for `:`).
- `[providers]`: `command = [...]` (+ `env`) runs a local provider
  (development, tests); `source = "buldoz/<name>"` runs the Python package
  `buldoz_<name>` until binaries are published; `source = "<host>/<ns>/<name>"`
  + exact `version` installs a plain Terraform provider (checksum-verified).
  The same kind declared twice is an error (CL-05).
- `[registries]` values: a path, or a version resolved from the provider
  package's shipped bundle, else `~/.cache/buldoz/registries/<ns>/<version>`.
- `state init --kek passphrase` creates a salted Argon2id passphrase KEK
  (`BULDOZ_PASSPHRASE`); a `kms:` KEK from the CLI needs its backend
  instance and is not offered yet.
- Plan schema: `summary.skipped` and the blocker reason
  `outside_target` (for `--target`).

## Not done

- `bdz state history <address>`: needs a store operation listing a row's
  retained generations (S3 keeps 16; SQLite keeps none) — a store contract
  change with its ST test.
- `bdz state release <address>`: needs a single-action run (journal, the
  tags-only update of `_do_release`, tombstone `released`) outside a plan;
  today `retain_on_delete` does it through a plan.
- `state init --hmac-key ssm:/…` (an external HMAC key): refused; the store
  creates its own HMAC key (15).
- `bdz reconcile`: milestone M6 ([17](../specs/m0/17-reconciler.md)).

## Test results

- `conformance/cli`: 14 passed (CL-05 plain provider with
  `BULDOZ_TEST_REAL_PROVIDERS=1`).
- Whole suite (S3, Floci, real providers): 1005 passed, 14 skipped; crash
  suite 112 passed, 14 skipped.
