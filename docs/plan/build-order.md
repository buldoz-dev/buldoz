# Build order — M0 and M1 (Python prototype)

What to write, in which order, and which conformance tests ([07](../specs/m0/07-conformance.md))
close each step. Antoine writes the code; this is the sequencing and the
few architectural constraints that are expensive to change later.

## Constraints to respect from the first line

1. **The conformance suite drives the engine from outside.** It calls `bdz`
   (with `--json`) as a subprocess and talks to the fake backend and the
   store through their own interfaces, never through Python internals of
   the engine. Otherwise the Rust engine cannot reuse it, and the suite is
   the thing that proves the rewrite is faithful.
2. **The fake backend runs out of process**, speaking the backend RPC of
   [05](../specs/m0/05-backend.md). Same reason: both engines must test
   against the same fake. This forces the backend RPC transport to exist in
   M0 (length-prefixed JSON like [06](../specs/m0/06-synth-rpc.md) is
   enough), which the Rust engine needs anyway.
3. **Crash injection kills the real process.** The fake blocks at the
   requested point (C1–C5, X1–X5, between composite steps) and tells the
   harness, which `SIGKILL`s the engine. No simulated exceptions: they
   run `finally` blocks and flush buffers a real crash would not.
4. **Canonical JSON and hashing are one module used everywhere**, with its
   own test vectors (RFC 8785 has them). Every hash in every artifact goes
   through it.

## Repository layout (uv workspace)

```
app/
  pyproject.toml            workspace root
  packages/
    buldoz-core/          JCS + hashing, IR model + validation, value tags, errors
    buldoz-frontend/      the user-facing `buldoz` package (12), token codec
    buldoz-engine/        synth host, planner, executor, recover, rebuild, CLI `bdz`
    buldoz-store/         store interface + SQLite + S3
    buldoz-backend-rpc/   backend RPC client/server + contract kit (CF-02)
    buldoz-fake/          fake backend process + control API + fake registry bundle
  conformance/              the suite: pytest, black-box, parametrized over stores/profiles
  docs/
```

Tooling: Python 3.13, uv, pytest, `jsonschema`, `hypothesis` (property
tests for JCS, the diff table, the token codec), `cel-expr-python`.

## Steps

| # | Step | Packages | Closes |
|---|---|---|---|
| 1 | JCS + hashing + IR shape/graph validation | core | IR-01…12, CF-01 |
| 2 | Store interface + SQLite | store | ST-01…12, ST-14 |
| 3 | S3 store (MinIO in CI; group commit, fencing check) | store | ST-01…14 on S3 |
| 4 | Backend RPC + fake backend + control API + contract kit | backend-rpc, fake | CF-02 on fake |
| 5 | Registry loader + hand-written fake bundle (`fake:*` types of [02](../specs/m0/02-registry.md#m0-type-set)) | core, fake | RG-01, RG-03, RG-04 |
| 6 | Front-end + synth subprocess + RPC + lock file + sandbox | frontend, engine | FE-*, SY-* |

**M0 done** = steps 1–6 green: contracts frozen in code, fake and suite
ready, engine still empty.

| # | Step | Closes |
|---|---|---|
| 7 | Planner: three-way diff, normalization at diff time, actions DAG, plan artifact (no apply yet) | EN-01 (plan half), EN-02…05, PL-07, PL-10, RG-05, RG-06 |
| 8 | Executor + write protocol + journal, no crashes yet | EN-01, EN-06…16, EN-30…34 |
| 9 | Crash injection + `recover` | EN-20…27, PL-11 |
| 10 | Apply from artifact: preconditions, observation/secret checks, envelope rule | PL-01…06, PL-08, PL-09, PL-12 |
| 11 | Refresh modes, drift, `--strict` | EN-40…42, DR-* |
| 12 | Credentials per phase (fake identities), `whoami` | CR-* |
| 13 | `state rebuild` | RB-* |
| 14 | Secrets HMAC, key rotation, migrations | SE-*, MG-01 |
| 15 | Moves (within scope, then between scopes) | MV-* |
| 16 | Registry build tool (layers, overrides, provenance), post-apply perpetual-diff check | RG-02, RG-07, RG-08 |

**M1 done** = every test in 07 green on SQLite and S3, all three fake
profiles (`aws`/`azure`/`gcp`).

## Notes on order

- Step 7 before 8 on purpose: a planner that can only produce artifacts is
  testable alone, and plan correctness is where the three-way diff bugs
  will be.
- Crashes (9) come right after the happy path (8), before features pile up
  on an unproven write protocol.
- Moves (15) last in M1: they reuse leases, journal, recover and plan
  preconditions, so every piece they depend on is proven first.
- M2 (AWS on Floci) can start in parallel with step 11 once 8–10 are green:
  the AWS backend only needs the backend RPC and the registry, not the rest.
