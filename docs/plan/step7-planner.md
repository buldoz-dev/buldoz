# Step 7 — the planner (plan)

Build-order step 7 ([build-order.md](build-order.md)), first step of M1: from
an IR, the stack's state rows and observations, produce a **plan artifact**
([plan.schema.json](../specs/m0/plan.schema.json)). No cloud calls, no
writes: the executor is step 8. Specs: [03](../specs/m0/03-state.md)
(three-way diff, replace, statuses), [08](../specs/m0/08-plan.md) (artifact,
preconditions, unknowns, envelopes), [09](../specs/m0/09-drift.md) (drift
classes, strict findings), [11](../specs/m0/11-registry-format.md)
(normalizers), [12 § A4–A6](../specs/m0/12-frontend.md) (known reads,
autonaming, options), [14](../specs/m0/14-stack-moves.md) (move actions),
[15](../specs/m0/15-secrets.md) (HMAC / enc values).

## Shape

The planner is a **pure function** in `buldoz_engine.plan`:

```
plan(ir, *, rows, foreign_rows, observations, registries, store_id,
     settings, secrets=None, now) -> PlanArtifact
```

- `rows`: the stack's resource rows (store `Row`s, incl. `content_version`).
- `observations`: normalized-later raw observations per address (from the
  backend's `observe`; gathering them, refresh modes and freshness are step
  11 — tests pass them in).
- `registries`: opened `Bundle`s by namespace (step 5).
- `secrets`: resolved secret values for HMAC comparison, or `None`
  (`--no-secrets`: HMAC-compared paths become unknown, 15).

Being pure keeps the planner testable without a provider, a store or a
synth, and is what the `known` RPC needs: the synth host asks the planner's
knowledge (`Knowledge` object built from the same inputs) whether a value
is known before apply.

## Sub-steps

| # | Scope | Closes |
|---|---|---|
| 7a | **Resolve + normalize + evaluate**: type pinning (IR-11), registry validation layer of the IR (properties exist, ref paths valid, required present or derivable, create-only not behind `ignore_changes`), the normalizer catalog (`case_insensitive@1`, `cidr@1`, `json_semantic@1`, `set@1`, `iam_policy@1`, `number_string@1`, `trim@1`, `dns_name@1`, `duration@1` + `cel`) run on the shared vectors, a CEL evaluator for `derive` and IR `cel` values (cel-expr-python if usable in-process, else a documented subset), autoname resolution `prefix-base32(sha256(store_id, stack, address, generation))[:n]` (FE-16 engine half) | IR-11, RG-05, RG-06, FE-16 |
| 7b | **Three-way diff** per leaf path (03 table): config change, drift (09 classes), converged outside (`record`), owned by others, removed from config (reset to default), `ignore_changes`, create-only → replace, write-only and sensitive paths via HMAC (`--no-secrets` → unknown), `applied_unknown` rows (unverified); unknowns with `certain` and envelopes (08); the `Knowledge` object answering `known` (literals, derived values, autonames, unchanged attributes of existing rows) and the `known_reads` check (FE-15) | EN-02, EN-03, FE-15 |
| 7c | **Actions + artifact**: action kinds (create, update, replace.create/delete with CBD/DBR per 12 § A6, delete ordered by state `deps`, release, move/await_move, adopt, resume, record, revert), DAG edges, `protect` vs envelopes (PL-10), certain unknown → replace (PL-07), deposed deletes, blocked rows (03 § Recover: non-terminal rows block, strict finding), preconditions (`rows` content_version, `foreign_rows`, `foreign_exports`, `observed`, `secrets`), embedded registry entries, provider pins, nonce, `plan_hash`, summary (counts, strict findings), validation against `plan.schema.json` | EN-01 (plan half), EN-04, EN-05, PL-07, PL-10, FE-21 |

7a and the artifact plumbing of 7c are independent; 7b needs 7a.

## Status

- **7a done (2026-12-05)**: `buldoz_engine.resolve` (pinning + Registry
  layer, codes in its docstring), `.normalize` (full 11 catalog + `cel`),
  `.cel` (cel-expr-python: official runtime, wheels for Linux/macOS/Windows,
  ~2 ms import), `.autoname` (exact encoding in 12 § A5). IR-11, RG-05,
  RG-06, FE-16 (engine half) pass. Registry schema gained
  `properties.<path>.normalize_args` (`arn_or_name@1` template).
- **7b + 7c done (2026-12-05)**: `buldoz_engine.knowledge`
  (`Knowledge`, `KnowledgeResolver` for the synth `known` RPC),
  `.diff` (three-way diff), `.plan` (`plan()` → artifact, `plan_hash()`).
  EN-01 (plan half), EN-02 (every row of the 03 table), EN-03, EN-04,
  EN-05, PL-07, PL-10, FE-15, FE-21, DR planner side, moves basics; every
  plan validated against `plan.schema.json`.
- Not yet: extra children of exclusive collections (needs the observe
  `children_of` input, step 11), drift of ownership markers on objects found
  only by pid (step 11), adopt of an object observed under another owner
  (`takeover`, with the executor).
