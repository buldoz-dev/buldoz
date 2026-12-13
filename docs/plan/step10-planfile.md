# Step 10 — apply from a plan file (plan)

Build-order step 10 ([build-order.md](build-order.md)): a plan is written to
disk and applied later, in another process, with nothing but the artifact,
the store, the providers and the secrets. Specs:
[08 § Artifact / Envelope rule / Apply](../specs/m0/08-plan.md),
[15 § Everything else that persists](../specs/m0/15-secrets.md),
[13 § Exit codes / Providers](../specs/m0/13-cli-config.md),
[11 § Build output](../specs/m0/11-registry-format.md), [10](../specs/m0/10-credentials.md)
(phases), [07](../specs/m0/07-conformance.md) PL-01…06, PL-08, PL-09, PL-12…15.

## Plan files

- `buldoz_engine.planfile.write_plan(artifact, directory)` writes the JCS
  bytes to `<stack>.<hash12>.bdz-plan`; `load_plan(path, expect_hash=)`
  checks the bytes are canonical, the schema, the name's `hash12` and
  `--expect-hash`.
- **Self-sufficient artifact.** The executor needs, besides the actions, the
  backend instances (`{id: {kind, config}}`) and a few facts of each acted
  node (lifecycle, dependencies, referenced addresses for consistency pairs,
  sinks, adopt identifier). Both become plan fields (`backends`, `nodes`) —
  without property values, so nothing sensitive comes with them.
- **Registry from the artifact.** An `EmbeddedRegistry` serves the entries
  of `registry`, each checked (entry hash, schema, type) before use; no
  bundle on disk.
- **Provider pins.** `inputs.providers` holds the sha256 of each provider
  binary (the command's executable, or an explicit `binary`); apply hashes
  the binary it would start and refuses a different one before launching
  anything.

## Apply (08 order)

`apply_plan(path, *, store, providers, secrets, expect_hash, settings)`:

1. load + verify (hash, store id, stack, embedded entries);
2. `find_run(plan_hash)` → "already applied" (exit 4);
3. provider pins, start providers, `whoami`, recover the subtrees;
4. executor leases → **row check** (`rows`, `foreign_rows`,
   `foreign_exports`; any mismatch aborts before the first call, exit 4);
5. **observation check**: bulk re-observe the acted resources, compare the
   precondition hash; a changed one → that action `stale`;
6. **secrets check**: HMAC of each resolved secret vs the plan's; a changed
   one stops the actions using it (`stale`, value never printed);
7. execute with late binding and the **envelope rule**: an action whose
   inputs had unknowns is re-diffed with concrete values; smaller →
   `narrowed` (noop skips the call), equal → done, larger → `exceeded`;
   dependents of stale/exceeded/failed actions are `blocked`; exit 6.

`python -m buldoz_engine plan --job` writes the file;
`python -m buldoz_engine apply --plan <file> --job <job> [--expect-hash]`
applies it (the job carries only store, providers, secrets, settings).

## Carry-over from step 9

A create whose every attempt failed with a retryable error, on a type with
no idempotency (`none`): the object may exist and nothing can prove it does
not, so the entry stays open (and the `creating` row) for `recover`.

## Tests (conformance/planfile)

PL-01 (fresh process, program, lock file and bundle deleted), PL-02, PL-03,
PL-04, PL-05, PL-06, PL-08, PL-09, PL-12, PL-13, PL-14, PL-15; the
carry-over case.

## Status (2026-12-12): done

Code: `buldoz_engine/planfile.py` (write, load, `EmbeddedRegistry`),
`apply.py` (`apply_plan` and the checks), the executor's `preflight`,
outcomes and envelope rule (`execute.py`), plan fields `backends`/`nodes`
(`plan.py`), binary pins (`backend.py`), `python -m buldoz_engine
plan|apply` (`__main__.py`), the fake's `stable_computed` control. Tests:
`conformance/planfile/` (PL-01…06, PL-08, PL-09 ×2, PL-12…15, the
sensitive-literal refusal), two carry-over tests in
`conformance/engine/test_errors.py`.

### Found while building

1. **The artifact was not self-sufficient.** The executor read the IR
   (lifecycle, deps, refs for consistency pairs, sinks, adopt) and the
   backend configs, neither in the plan. New plan fields `backends` and
   `nodes` (schema, 08, example); the in-process path uses them too, so both
   paths run the same executor input.
2. **`replace_on` with refs never matched.** The executor hashed the IR
   form (`{"$t":"ref"…}`) into `replace_on_hash` while the planner compares
   the resolved values: a `replace_on` that references another resource
   would have replaced it on every plan. `nodes.replace_on` now carries the
   resolved plan values.
3. **A may-change `replace_on` was planned as no change.** An uncertain
   unknown in `replace_on` returned "unchanged"; it now raises the envelope
   to `replace` (08 § Unknowns), so `protect` sees it and apply can check it.
4. **Provider pins were the Describe contract string**, not a binary hash
   (and failed the schema pattern). Now sha256 of the provider binary.

### Decisions

- **Sensitive literals cannot go to a file** until encrypted fields
  (step 14): `write_plan` refuses HMACs without `ref` in actions
  (`planfile.sensitive_literal`); in-process apply still works.
- **Envelope `replace` resolving to a replace → `exceeded`** (08, marked
  proposal): an update action cannot carry out a replace; the next plan does.
- **In-process apply skips the row/observation/secret checks** (08, marked
  proposal): same process, same reads; the etag precondition covers the gap.
- **Stale abort is recorded as a `failed` run** with `summary.aborted:
  "stale plan"` (runs have no `stale` status); "already applied" ignores it.
- **Binary hash**: `binary` in the provider spec if given, else the
  command's executable from `PATH`.
- **Exit codes**: `run` and `apply` return 6 when some action is not done
  and the run was not aborted (lease/store: 1), 4 for stale / already applied,
  1 for a refused file.
- **Carry-over**: a create whose last error is retryable (gave up or
  deadline) on a type with idempotency `none`, not found afterwards, leaves
  its entry open and the `creating` row; recover looks again and reports
  orphan suspects. Client-token and natural-key types are still closed
  `failed` (a retry would have found the object).

### Not covered

- 08 step 7's re-read of foreign rows right before late binding uses them:
  nothing late-binds from another stack before exports (14b) and moves (15).
- Leases are still taken after recover (step 9's simplification); the row
  check under the executor's leases catches a writer in between.
- zstd compression of plan files.
