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
2. **The fake backend is a provider process** speaking the
   [wire protocol](../specs/m0/05-backend.md#wire-protocol): go-plugin
   handshake, gRPC, tfplugin6 + `buldoz.v1` extension. Same reason: both
   engines test against the same fake, and the fallback path for plain
   Terraform providers is tested from M1 by switching the extension off.
   Values in the extension use JSON `DynamicValue`; the fake's tfplugin6
   surface also speaks schema-typed msgpack (step 4c), which real Terraform
   tools and providers use.
3. **Crash injection kills the real process.** Backend-side points (C2,
   C3) are triggered by the fake, which has the harness `SIGKILL` the
   engine; engine- and store-side points by the test-only `BULDOZ_FAULT`
   hook, where the engine `SIGKILL`s itself
   ([07 § Fault hooks](../specs/m0/07-conformance.md#fault-hooks)). No
   simulated exceptions: they run `finally` blocks and flush buffers a real
   crash would not.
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
    buldoz-plugin/        go-plugin handshake, tfplugin6 client (OpenTofu 6.10 proto), buldoz.v1
                            extension proto + server helpers, fallback layer, contract kit (CF-02)
    buldoz-fake/          fake provider process (both services) + control API + fake registry bundle
  conformance/              the suite: pytest, black-box, parametrized over stores/profiles
  docs/
```

Since the split of 2026-12-17, `buldoz-core`, `buldoz-frontend` and
`buldoz-plugin` (renamed `buldoz-provider`) live in
[buldoz-dev/buldoz-python](https://github.com/buldoz-dev/buldoz-python);
this repository keeps the engine, the store, the fake, the registry build
tool (`buldoz-registry`) and the suite ([README](../../README.md)).

Tooling: Python 3.13, uv, pytest, `jsonschema`, `hypothesis` (property
tests for JCS, the diff table, the token codec), `cel-expr-python`.

## Steps

| # | Step | Packages | Closes |
|---|---|---|---|
| 1 ✅ | JCS + hashing + IR shape/graph validation (done 2026-12-04: `packages/buldoz-core`, `conformance/`) | core | IR-01…10, IR-12, CF-01 (IR-11 needs the registry: step 5) |
| 2 ✅ | Store interface + SQLite + store-rpc harness (done 2026-12-04: `packages/buldoz-store`, `conformance/store`) | store | ST-01…12, ST-14…17 (ST-12: meta version; row-level is MG-01) |
| 3 ✅ | S3 store: create-only generations, lease record, fence floors (done 2026-12-04; VersityGW locally and in CI) | store | ST-01…17 on S3 |
| 4 ✅ | Wire protocol: handshake, tfplugin6 client, extension proto; fake provider (both services) + control API + contract kit (done 2026-12-12: 4a/4b 12-05, 4c msgpack 12-12; plan: [step4-wire-protocol.md](step4-wire-protocol.md)) | plugin, fake | CF-02 on fake (both modes), WP-01, WP-08 |
| 5 ✅ | Registry loader + hand-written fake bundle (done 2026-12-05: `buldoz_core.registry`; the fake daemon loads through it) | core, fake | RG-01 (compiled entries; layer merge is step 16), RG-03, RG-04 |
| 6 ✅ | Front-end (contract + Pulumi-style Python binding) + synth subprocess + RPC (`known` answered from state in step 7) + lock file + sandbox (done 2026-12-05; plan: [step6-frontend.md](step6-frontend.md)) | frontend, engine | FE-01…12, FE-17…20, SY-* (FE-13…16, FE-21 close in step 7, with the planner) |

**M0 done** = steps 1–6 green: contracts frozen in code, fake and suite
ready, engine still empty. Reached 2026-12-12 (step 4c).

| # | Step | Closes |
|---|---|---|
| 7 ✅ | Planner: resolve, normalizers, CEL, autonames, three-way diff, knowledge (`known` RPC), actions DAG, plan artifact (done 2026-12-05; plan: [step7-planner.md](step7-planner.md)) | EN-01 (plan half), EN-02…05, PL-07, PL-10, RG-05, RG-06, IR-11, FE-15, FE-16, FE-21 |
| 8 ✅ | Executor + write protocol + journal, no crashes yet (done 2026-12-12: 8a 12-05, 8b errors and 8c adopt 12-12; plan: [step8-executor.md](step8-executor.md)) | EN-01, EN-06…13, EN-15, EN-16, EN-30…34 |
| 9 ✅ | Fault hooks + crash injection + `recover`, replace protocol (done 2026-12-12; plan: [step9-recover.md](step9-recover.md)) | EN-20…29, EN-35, PL-11 |
| 10 ✅ | Apply from artifact: preconditions, embedded registry, provider pins, observation/secret checks, envelope rule (done 2026-12-12; plan: [step10-planfile.md](step10-planfile.md)) | PL-01…06, PL-08, PL-09, PL-12…15 |
| 11 ✅ | Refresh modes, drift, `--strict`, `bdz refresh`, event invalidation (done 2026-12-12; plan: [step11-drift.md](step11-drift.md)) | EN-40…42, DR-* |
| 12 ✅ | Credentials per phase (fake identities), `whoami`, `--no-secrets`, read-only plans, `GetSecret`, provider-backed `inventory` (done 2026-12-13; plan: [step12-credentials.md](step12-credentials.md)) | CR-* |
| 13 ✅ | `state rebuild` (with or without the program, `--dry-run` coverage, `--prune`, moved tombstones), `state init --store-id` (done 2026-12-13; plan: [step13-rebuild.md](step13-rebuild.md)) | RB-*, DR-07 (real rebuild) |
| 14 ✅ | Secrets: sensitivity marks, HMAC, encrypted fields, per-stack keys, sinks, redaction, `full` mode; migrations (done 2026-12-13; plan: [step14-secrets.md](step14-secrets.md)) | SE-*, SC-*, MG-01, RB-09 |
| 14b ✅ | Exports, `StackReference` reads, `stack_reads`, readers, `bdz output` / `bdz state readers` functions (done 2026-12-13; plan: [step14b-remote.md](step14b-remote.md)) | RV-* |
| 15 ✅ | Moves (within stack, then between stacks) (done 2026-12-13; plan: [step15-moves.md](step15-moves.md)) | EN-14, MV-* |
| 16 ✅ | Registry build tool (layers, overrides, provenance, CloudFormation-generated layer), post-apply perpetual-diff check, registry pins + banner (done 2026-12-13: `packages/buldoz-registry`; plan: [step16-registry-build.md](step16-registry-build.md)) | RG-02, RG-07, RG-08 |
| 17 ✅ | Plain-provider mode: fallback layer per operation, diagnostic pattern table, plain-provider overlay (done 2026-12-13: `buldoz_engine/plain.py`, [step17-plain.md](step17-plain.md); SC-12 done 2026-12-19, tf-aws step 5) | WP-02…07, WP-09, whole suite with `extension(off)` |
| 18 ✅ | CLI surface: precedence, environments, `--target`, exit codes, `[providers]` (done 2026-12-14; plan: [step18-cli.md](step18-cli.md); `state history`, `state release` and `state init --hmac-key` not yet) | CL-* |

**M1 done** = every test in 07 green on SQLite and S3, all three fake
profiles (`aws`/`azure`/`gcp`), with the extension on, and with it off
(degraded tests per WP). Not reached yet: every step above is built, but
some 07 tests are still skipped (SC-12, plain-provider mode with encrypted
fields, among them: done 2026-12-19 by [tf-aws](tf-aws.md#step-5-done-2026-12-19) step 5).

## After M1

- **M2 — native AWS provider on Floci** (VPC, Subnet, SecurityGroup,
  SecurityGroupIngress, IAM Role, S3 Bucket, SQS Queue); can start once
  steps 8–10 are green (see the notes below). ✅ First slice done
  2026-12-13 (the 7 types end to end on Floci; `buldoz-dev/buldoz-aws`
  `docs/plan/m2-aws.md`).
- M3 (Cloud Control path + fault-injection proxy), M4 (nightly on real
  AWS), M5 (Lambda, plain-provider adapter for a real Terraform provider
  — hashicorp/aws, plan: [tf-aws.md](tf-aws.md), its steps 1 and 3 done
  2026-12-18 —, Azure, GCP) as in the
  handoff plan. In `buldoz-dev/buldoz-aws` (`docs/plan`): M3 first slice
  done 2026-12-13 (`m3-cloudcontrol-faults.md`); M4 nightly running on
  real AWS (`m4-real-aws.md`, findings per night); M5's Lambda (Function,
  Permission, EventSourceMapping) done on Floci 2026-12-17
  (`m2-lambda.md`).

Follow-ups outside the numbered steps, all merged:

- Developer-experience audit (buldoz-python `docs/dx-audit.md`), engine
  side: E1, E6, E7 (review follow-ups of 2026-12-18), E2 (store keys on
  first use), E3 (`bdz destroy`), E4, E5 (plan and apply output), E9, E10
  (program errors and logs) (2026-12-18, buldoz#3). E8 (`bdz config set`,
  optional) not done; E11 noted only.
- Simulation ([simulation.md](simulation.md)): findings F1–F17 fixed, the
  last ones (F5, F6, F8, F11) on 2026-12-18 (buldoz#7); seeds 0–3999 leave
  no known finding.

### M6 — Reconciler (proposal)

Spec: [17-reconciler.md](../specs/m0/17-reconciler.md). Needs M1 steps
14b (exports, `readers`) and 18 (CLI) for M6.1–M6.5, and M2 (AWS
provider) for M6.6. M6.1–M6.5 run entirely against the fake, the
in-memory queue/scheduler and a local git repository.

| # | Step | Closes |
|---|---|---|
| M6.1 ✅ | Queue and scheduler interfaces (in-memory + SQLite, fake clock); enrollment; `bdz reconcile --once` iteration R1–R8 without policy; `runs` additions, status record (done 2026-12-18; plan: [m6-reconciler.md](m6-reconciler.md); store documents, ST-22) | RC-01, RC-02, RC-21 |
| M6.2 | Policy: holds (`self_heal`, `prune`), gate in CEL, stored plans, `bdz approve`/`reject`, supersede and expiry, policy floor, `approve`/`reconcile_admin` phases | RC-05…10, RC-17, RC-20 |
| M6.3 | Deadline-aware executor, yield, continuation of yielded and interrupted runs, K1–K8 fault hooks | RC-03, RC-04 |
| M6.4 | Outbox (reconciler and CLI applies), `stack_changed` from export value changes, `settled`, parking and ordering | RC-13…15 |
| M6.5 | Registry `health`, status aggregation, failure budget, fighting detection, `lock: managed` and `config` triggers, drift hints | RC-11, RC-12, RC-16, RC-18, RC-19 |
| M6.6 | AWS runtime: container image, Lambda + Fargate/CodeBuild runners, SQS FIFO, EventBridge rules (webhook, SSM/AppConfig, CloudTrail), Scheduler, per-trust-domain roles; deployed as a Buldoz stack | RC-* on AWS (nightly) |

### M7 — Permissions (proposal)

Spec: [18-permissions.md](../specs/m0/18-permissions.md). Least-privilege
requirements per phase (stack mode and plan mode), native documents, and a
pre-apply identity check. Needs M1 step 18 (CLI) for M7.1; M7.1–M7.3 run
entirely against the fake; M7.4–M7.5 are in `buldoz-dev/buldoz-aws`.
Status: spec merged 2026-12-18 (buldoz#4, proposal); M7.1 done 2026-12-19
(what it decided: [18 § M7.1 as built](../specs/m0/18-permissions.md#m71-as-built));
M7.2 done 2026-12-19 ([18 § M7.2 as built](../specs/m0/18-permissions.md#m72-as-built));
M7.3 done 2026-12-19 ([18 § M7.3 as built](../specs/m0/18-permissions.md#m73-as-built)).

| # | Step | Repos | Closes |
|---|---|---|---|
| M7.1 ✅ | Neutral model + `permissions.schema.json`, aggregation, stack and plan mode from registry `api_calls` and plain overlays, S3 store requirements, `bdz permissions show` (done 2026-12-19) | buldoz | PM-01, PM-02 (registry level), PM-11, PM-12, PM-18, PM-20 |
| M7.2 ✅ | `buldoz.v1` additions (`Permissions`, `RenderPermissionDocuments`, `CheckPermissions`); provider SDK + contract-kit checks; fake capability + `enforce_permissions` control (done 2026-12-19) | buldoz, buldoz-python | PM-03, PM-04, PM-06, PM-07, PM-16, PM-19 |
| M7.3 ✅ | `bdz permissions policy` / `check`, plan artifact `permissions`, `plan --check-permissions`, apply pre-check (08 step 4b), `Forbidden` enrichment, `[permissions]` config (done 2026-12-19) | buldoz (buldoz-python: plan schema copy) | PM-05, PM-08…10, PM-13…15, PM-17; PM-11's `check`, PM-18's `policy` |
| M7.4 ✅ | AWS: Service Authorization Reference snapshot, derivation from mappings (`x-permissions`), hook call declarations, CloudFormation cross-check, Cloud Control types, IAM policy render with splitting, `SimulatePrincipalPolicy` check | buldoz-aws | provider tests (18 § Conformance) |
| M7.5 | test-infra runner allows generated (diffed against the hand-written ones, then replacing them); nightly under the generated documents | buldoz-aws | nightly green |

### Front-ends (proposal)

| # | Step | Repos | Closes |
|---|---|---|---|
| F1 ✅ | Language-neutral front-end cases (`conformance/fixtures/frontend-cases`, 69 cases; 12 § A7 error codes, § A8), copied by buldoz-python (programs + runner; its relevant tests ported) and run here against the pinned Python programs; minimal TypeScript front-end under Deno (`[project] runtime = "deno"`, two-pipe channel, sandbox flags; 67 cases pass, 2 skipped: JavaScript truthiness and `==`), its CI; `program.python` optional, `program.runtime` (done 2026-12-19) | buldoz, buldoz-python, buldoz-javascript | FE-22, FE-23 |
| F2 ✅ | TypeScript: generated `.d.ts` per bundle (`bdz sdk stubs`, engine-rendered, golden vendored by buldoz-javascript), in-process `testing.synth` (`@buldoz-dev/buldoz/testing`), data sources (`b.dataSource`, engine Deno worker; 06 § User data sources, Deno form), CLI property display in camelCase (13 § Program spelling), JSR publishing prepared (done 2026-12-21) | buldoz-javascript, buldoz | — |

### Utility providers (proposal)

What replaces hashicorp/random, null, time, local, external, template, tls, archive, http and cloudinit (derived values, generators, the plan's clock, pinned lookups, assets), with its own build order: [utilities.md](utilities.md).

### Project providers (proposal, design)

Providers written in the project's own code (utilities D3 / D3 amended), run
by the engine as providers over the one wire protocol, pinned by a code
fingerprint in the lock; `bdz.Command` as the first built-in. Design, spec
deltas and its own build order (PP1–PP5, all done):
[19-project-providers.md](../specs/m0/19-project-providers.md#build-order).

### Provider functions (proposal, design; FN1–FN6 done)

Pure functions declared by providers (utilities D5), evaluated by the
engine at plan time as IR `fn` expression nodes; typed stubs from bundle
function entries; the built-in `buldoz` functions provider. Design, spec
deltas and its own build order (FN1–FN8):
[20-provider-functions.md](../specs/m0/20-provider-functions.md#build-order).
FN1 (registry: function entries in bundles, recordings' `GetFunctions`, the
generated layer for plain providers) is done. FN2 (the IR `fn` value,
resolve validation and pinning, the built-in `buldoz` provider in the engine
with its catalog minus `templatefile@1` and the shared vectors, plan-time
evaluation memoized by argument hash) is done. FN3 (`CallFunctions` and
`Describe.functions` in extension.proto, the provider SDK serving both
services' function RPCs, provider calls at plan batched per wave, the plain
fallback over `CallFunction` on v6 and v5, the hash check, the kit's
function checks, the fake's functions and controls) is done. FN4 (late
binding: the `fn` plan value and the embedded function entries in
plan.schema.json, the executor's evaluation at apply, apply-side errors,
plan files applied with their embedded entries) is done. FN5 (the
front-ends: `ns.fn.*` and `buldoz.fn.*` / `b.fn.*` from the bundles, the
call node, `fe.sensitive_function_arg`, inspection through lock-pinned
`fn:` lookups, `bdz sdk stubs` writing `fn` stubs for Python and Deno; the
`fn:` lock kind; synth's evaluation of a miss, the built-in bundle in
`hello.registries.buldoz`; the fake's functions in the fake registry
bundle; the A8 cases) is done. FN6 (`templatefile@1`: Terraform's template
language reproduced and checked byte for byte against Terraform's
`templatefile`, the planner rendering around unknowns as an `interp`, the
front-ends' `templatefile(path, …)` file sugar) is done.

### Terraform conversion (design, decided)

`bdz convert`: a one-shot Terraform → Buldoz converter (decided 12-22: no
HCL front-end) writing a Python or TypeScript program the user owns,
targeting native `aws:` types through a provider-published Terraform
mapping (tfmap), with local modules as components, registry modules
specialized to their call, and an address map for `bdz import terraform`.
Converter in its own repo `buldoz-convert`. Design, decisions (12-22)
and its own build order (C0–C11):
[tf-convert.md](tf-convert.md).

### Terraform state migration (design, decided 12-31)

`bdz import terraform`: reads the Terraform state (local file or the S3
backend, read only) and the converter's address map, and writes an
adoption file (address → primary identifier) the engine adds to the IR as
`adopt`s, plus the account keys the converter left empty; `bdz plan
--strict` is the zero-diff check. Design, ◆ points and build order
(I0–I6): [tf-import.md](tf-import.md).

## Notes on order

- Step 1 established the test conventions every later step follows:
  conformance tests reach the implementation only through
  `conformance/adapter.py` (in-process for now; `bdz internal …` subprocess
  calls once the CLI exists, which is also how the Rust engine will run the
  suite), and their inputs are language-neutral data under
  `conformance/fixtures/` (RFC 8785 vectors, IR base documents + JSON Patch
  cases with expected diagnostic codes).

- Step 7 before 8 on purpose: a planner that can only produce artifacts is
  testable alone, and plan correctness is where the three-way diff bugs
  will be.
- Crashes (9) come right after the happy path (8), before features pile up
  on an unproven write protocol.
- Moves (15) last in M1: they reuse leases, journal, recover and plan
  preconditions, so every piece they depend on is proven first.
- M2 (AWS on Floci) can start in parallel with step 11 once 8–10 are green:
  the AWS provider only needs the wire protocol and the registry, not the
  rest. It is written as a provider process serving both services.
  First slice (7 types on Floci 2.6.0) and M3 (Cloud Control, fault proxy):
  in the provider's own repository, `buldoz-dev/buldoz-aws` (its
  `docs/plan`). This repository keeps a local-only AWS smoke test
  (`conformance/aws_smoke`) and never depends on a provider.
- Plain-provider mode (17) could move earlier if a Terraform provider is
  needed sooner; it only depends on 8–10. The msgpack `DynamicValue` codec
  exists since step 4c, so M5 shrinks to curated overlays for the chosen
  provider.
