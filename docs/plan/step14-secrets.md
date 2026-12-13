# Step 14 — secrets, encrypted fields, per-stack keys, `full` mode, migrations

Build-order step 14 (M1). Specs: [15](../specs/m0/15-secrets.md) (main),
[03](../specs/m0/03-state.md), [04](../specs/m0/04-state-store.md),
[05](../specs/m0/05-backend.md), [08](../specs/m0/08-plan.md),
[10](../specs/m0/10-credentials.md), [12](../specs/m0/12-frontend.md),
[13](../specs/m0/13-cli-config.md). Tests: SC-01…SC-11, SC-13, MG-01
(SC-12 is plain-provider mode → step 17).

## Scope

| Area | What | Where |
|---|---|---|
| Keys | HMAC keys + per-stack data keys in `meta`, wrapped by a KEK; init, rotate, delete (with the deletion rules), lazy re-encryption, `rekey` | `crypto.py` (`Keys`), `state_cmd.py` |
| KEKs | `kms:[<backend>@]<uri>` through the provider (new `WrapKey`/`UnwrapKey` extension RPCs, secrets phase), `passphrase:argon2id:<salt>` for local stores | `crypto.py`, `backend.py`, extension proto, fake cloud/provider |
| Fields | AES-256-GCM `enc` fields for generated secrets, AAD = JCS([store_id, stack, address, [column, *path]]); HMAC-SHA256 for given and echoed secrets | `crypto.py`, `execute.py`, `recover.py`, `run.py` |
| Sensitivity | registry marks, program marks (`sensitive_paths`), propagation through `ref`, `interp`, `cel`; echoed inputs persisted as HMACs; `nonsensitive()` listed in the plan | `knowledge.py`, `diff.py`, `plan.py`, `observe.py` |
| Plan files | sensitive literals (and values derived from secrets) travel encrypted in `sealed`; lifts the step-10 refusal | `run.py` (`_seal_literals`), `planfile.py`, `execute.py` (`_unseal`) |
| `--no-secrets` | no HMAC key: sensitive literals planned as unknowns (`literal: true`), envelope `update`, narrowed at apply | `knowledge.py`, `plan.py`, `diff.py`, `execute.py` |
| Redaction | every plaintext the run touches is registered; provider errors, journal, run summary, `--json` output, messages are redacted; core dumps off | `crypto.py` (`Redactor`, `harden_process`), `run.py`, `apply.py`, `__main__.py`, `credentials.py` |
| `full` mode | client-side sealing of row payloads, journal, runs, exports, readers (`SealedStore`); without decrypt rights `state list` shows addresses only, writes refused | `crypto.py` |
| S3 | bucket without default encryption refused at `init` (already in step 3 behind `options.require_bucket_encryption`; tested here, SC-13) | `buldoz-store` |
| Migrations | per-row `row_schema`, upgrades on read, stamp on write, too-new rows refused on write, `meta.state_version` bumped | `migrate.py` (`MigratingStore`) |
| Rebuild (step 13) | rebuilt rows use the store keys like an apply: echoes of program-sensitive values → HMAC, provider-marked sensitive values → `enc` (else HMAC in legacy mode); `full` sealing and row migrations apply (RB-09) | `rebuild.py` |

## Design

- **Keys live in `meta`** (`hmac_keys`, `encryption`), always wrapped. One
  active HMAC key per store, one active data key per stack. A run unwraps
  only what it needs, with the **secrets** phase (10). Keys are created by
  `bdz state keys init` or by the first apply when a KEK is configured.
- **Legacy mode**: no KEK configured and no keys in `meta` → the fixed
  development HMAC key of steps 7–12; generated secrets are HMACed (kept
  only through a sink). Every test of steps 1–13 runs in this mode
  unchanged.
- **Generated secrets** are stored `enc` with their HMAC alongside (`hk`,
  `h`), so the diff compares HMACs and never decrypts (SC-03). A reference
  to another row's generated secret is planned as `hmac` with `from`; the
  executor decrypts that field to send it.
- **Every rewrite of `observed`** (update, refresh, recover, move) carries
  the row's `enc` fields: a provider never returns a generated secret
  twice.
- **Derived values**: an `interp` or `cel` over sensitive values whose
  plaintext the plan holds is the HMAC of the computed string, with the
  secret refs it came from (`refs`), so the apply's secret check still
  stops it when a secret changed.
- **Echoes**: a property whose applied input is an HMAC is persisted and
  compared as the HMAC of what came back, whatever the registry says.
- **Plaintext map**: the planner records hmac v → plaintext for this run
  (`settings["_plain"]`); the executor sends from it in-process, and plan
  files carry exactly those values sealed.

## Decisions (proposals, marked in the specs)

1. **KEK operations through the provider**: two extension RPCs, `WrapKey` /
   `UnwrapKey`, with an encryption context `{store, stack, purpose, key_id}`
   (`stack: "*"` for HMAC keys). The fake implements them with per-principal
   stack restrictions (`control kms_restrict`) for SC-10. Capabilities gain
   `kek_schemes`.
2. **Plan schema**: `hmac.from` (another row's encrypted field),
   `hmac.refs` (secret refs a derived value came from), `unknown.literal`
   (sensitive literal planned without secrets), top-level `sealed`
   (hmac v → enc under the stack key, AAD [store, stack, "plan", nonce, v]).
3. **`--no-secrets` plan files with sensitive literals are refused**: the
   apply has no program to read them from. A PR job without secrets can
   still plan (in-process, report only).
4. **Passphrase KEK** (Argon2id) for local SQLite stores; the passphrase
   comes from `settings.encryption.passphrase` or `BULDOZ_PASSPHRASE`.
5. **`full` mode keeps in clear**: rows `pid`, `status`, `move`; journal
   `run_id`, `seq`, `stack`, `address`, `status`; runs `run_id`, `stack`,
   `status`, `plan_hash`. Exports and readers are sealed whole.
6. **Migrations** are per row (`row_schema`), not per store sweep: a newer
   engine upgrades rows as it reads them; an older engine refuses to write
   a row stamped newer than it knows (it still reads the store).
7. **Rebuild classification**: with no applied inputs, a value read back is
   echoed (HMAC) when the program sends that property as a sensitive value
   — a secret, a marked literal, a value derived from one, or a reference to
   another node's sensitive attribute — and generated (`enc` with store keys)
   when only the provider marks it sensitive. Without the program only the
   provider marks are known.

## Security trade-offs (flagged)

- The redactor matches plaintexts of 6 characters or more (and their
  JSON-escaped, URL-encoded and base64 forms); shorter secrets are not
  redacted from free text.
- Plaintexts live in process memory for the run; core dumps are disabled
  (best effort: `RLIMIT_CORE=0`, `PR_SET_DUMPABLE=0`), swap is not
  prevented.
- In legacy mode the HMAC key is a public constant: HMACs of guessable
  secrets can be brute-forced from a stolen store. Configuring a KEK
  removes this; `bdz plan` warns nothing yet (CLI, step 18).

## Status

Done (restarted after the Trimaran → Buldoz rename; the first agent's work
was rebased onto main with steps 13 and 16).

- Tests: `conformance/sensitive` — SC-01 (×2), SC-02 (×2), SC-03 (×3),
  SC-04, SC-05, SC-06, SC-07, SC-08, SC-09, SC-10, SC-11, SC-13 (S3), MG-01,
  RB-09 (rebuild × keys); SC-12 skipped (plain-provider mode, step 17).
- Found while rebasing onto step 13: `rebuild` used the fixed development
  HMAC key and stored provider-sensitive values as HMACs only, and values
  the program sends as sensitive but the provider does not mark (a marked
  literal, an interp over a secret, a reference to a generated secret) in
  **plaintext**. Fixed: rebuild opens the store keys like an apply and
  classifies values from the program (decision 7).
- Out of scope: SC-12 (step 17), moves between stacks (step 15: only moves
  inside a stack re-encrypt here), `bdz` CLI wiring of the `state keys` /
  `rekey` / `show --reveal` commands (step 18; the functions exist in
  `state_cmd.py`), `age` KEKs.
