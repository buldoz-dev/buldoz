# Step 13 — `state rebuild` (plan)

Build-order step 13 ([build-order.md](build-order.md)). Specs:
[03 § Rebuild](../specs/m0/03-state.md#rebuild),
[03 § Ownership codec](../specs/m0/03-state.md#ownership-codec-per-backend),
[02 § Ownership strategy / Collections](../specs/m0/02-registry.md#ownership-strategy),
[05 § Observe](../specs/m0/05-backend.md),
[09](../specs/m0/09-drift.md) (`unverified`),
[14 § Rebuild](../specs/m0/14-stack-moves.md#rebuild) (moved tombstones),
[13](../specs/m0/13-cli-config.md) (`bdz state rebuild [--dry-run] [--prune]`),
[07](../specs/m0/07-conformance.md) RB-01…08, DR-07.

Status: **done** (see § Status at the end).

## Entry points

- `buldoz_engine.rebuild.rebuild(program | None, stack=…, store=…, providers=…, registries=…,
  backends=…, dry_run=False, prune=False, …) -> RebuildReport`.
- `python -m buldoz_engine rebuild --job <job.json>` (job keys of `run`, plus `dry_run`, `prune`;
  `program` optional). Exit 0 when rebuilt (conflicts and vanished rows are reported, not errors),
  1 refused, 5 lease held.
- Conformance adapter: `adapter.rebuild(...)`.

## Inputs

- **With the program** (normal case): synth runs exactly like `plan` (lock file, resolve-phase
  inventories); the IR gives the backends, the addresses to match digest markers against, the
  desired properties for natural keys, and `lifecycle`/`deps`/`origin` of the rebuilt rows.
- **Without the program**: `backends={id: {kind, config}}` is required (the backends to search);
  only what markers and exclusive collections prove is rebuilt.
- The store must carry the **same `store_id`** as the lost one (markers are compared to it).
  **(proposal)** `bdz state init --store-id <id>` (04 `init` option `store_id`, already in both
  store implementations) recreates an empty store under an existing id; the managed-by tag of any
  owned object tells the id.

## Algorithm

Exclusive lease on the whole stack (`dry_run`: no lease, no write, store opened read-only), a
`runs` record of kind `rebuild`, `observe` credentials and `WhoAmI` per backend (ownership codec).
For each backend instance, the types of the registry whose namespace is the backend kind:

1. **Owner markers** (`tags`, and `natural_key` types that carry tags with a `by_owner` bulk
   selector): one `by_owner` request (encoded store id + stack). Each object's address comes from
   its address marker, in this order:
   1. the IR address whose encoding equals the marker (`with IR`);
   2. the type's `address_field`, when `encode(field) == marker`;
   3. the marker itself, when it is not a digest (`h-` + 52 base32) and is a valid address
      (verbatim codecs: aws, azure — and gcp for short lowercase addresses);
   4. otherwise `?<digest>` — **owned, address unknown** (03).
   The managed-by and stack markers are re-checked client-side (RB-05).
2. **Exclusive collections** (`parent_exclusive` children): `children_of` for every owned parent
   found (or already in state) whose type declares an `exclusive` collection. A child's address is
   the IR child node whose parent ref and natural key (normalized, e.g. `cidr@1`) match; without
   the IR, `?` + digest of its pid. With the IR, a child no node describes is **not** rebuilt: it
   is an undeclared child, which the next plan reports as drift (09).
3. **Natural keys** (IR only): every IR node not found yet whose type is not `state_only` and has a
   natural key: the desired key (refs resolved against the rows rebuilt so far, repeated until no
   progress, so `fake:Member` finds its group's id) through `by_natural_key`, or `by_ids` when the
   natural key is the primary identifier. Ownership proof: an object carrying markers must carry
   ours (store, stack, address); an object without markers is accepted for `natural_key` types only
   (a `tags` type without markers is not proven ours, reported `unproven`).
4. `marker` strategy: needs a list-all selector the contract does not have yet — reported
   `unsupported` (no fake type uses it; M2 decides with real types).
5. `state_only`: reported `not_recoverable`; existing rows are kept.

Then, against the rows already in the store:

- **Conflicts**: two objects with one address → reported, no row (03 step 4), whatever the store
  holds.
- An object whose pid is already a live row of this stack → that row is kept untouched (`kept`);
  a `?<digest>` row whose object is now matched to an address is replaced by the addressed row.
- New rows: `status = live`, `applied_inputs = null`, `applied_hash = null`,
  `applied_unknown = true`, `observed` as read (sensitive attributes HMACed), `owned_tags` = the
  marker keys plus the keys of the IR's desired tags, `lifecycle`/`deps`/`origin` from the IR
  node (else empty / `{file: "<rebuild>", line: 1}`), `generation` = the generation whose autoname
  equals the observed name (0…63, else 0) so autonames stay stable.
- **Vanished** (03 step 3): a live row (not `state_only`) whose pid was not found is read by
  identifier: absent → reported `vanished`, kept unless `prune` (then a `gone` tombstone, reason
  `vanished`); present → kept (markers missing: the next plan reverts them, DR-04).
- **Moved tombstones** (14 § Rebuild, MV-21): every live row of another stack whose `aliases` name
  `<this stack>//<address>` recreates a `gone` tombstone (`reason: moved`, `to`) at that address
  when the stack has no row there.
- Partial observations conclude nothing (no vanished, no row from a missing page); listed.

## Coverage report (`dry_run`, and every run)

Per type: `strategy`, `found` (objects found), `rows` (rows written / would write),
`rederived` (natural key or parent), `unknown_address`, `conflicts`, `not_recoverable`
(state rows of `state_only` types), `unsupported`, `unproven`. Plus the lists `rows`, `kept`,
`conflicts`, `vanished`, `moved`, `partial`.

## Decisions (proposals)

- `bdz state init --store-id` to rebuild into a new store (04, 13).
- `owned, address unknown` addresses are `?h-<52 base32>`; the plan schema's address accepts that
  form so such rows can be planned for deletion (plan.schema.json `address`).
- Children of an exclusive collection without the IR get `?` + digest of their pid.
- `address_field`: the planner writes the full address into the field when the codec digests the
  address and the program leaves the field unset (02, 03) — the "backend also writes" of 03 made
  concrete as an engine rule.
- Existing live rows win over what markers say (a row already tracking the pid is kept).
- Exports are not restored, even with the program; the report lists the program's export
  changes (`exports`) and the next apply writes them
  ([fix-engine-followups](fix-engine-followups.md) § 1).

## Limits (not done)

- Natural-key lookups try autonames of generations 0…7 only.
- `marker` strategy: unsupported until a list-all selector exists.
- Rebuild without the IR then a plan with the program: rows of digest addresses stay `?…` (the
  plan deletes them and creates the declared ones); rebuild again *with* the program instead.
  The plan does not match `?<digest>` rows to IR addresses.
- Cross-stack moves themselves are step 15; only the tombstone re-derivation is here.

## Status

Done 2026-12-13.

- Tests: `conformance/rebuild` — RB-01 (with and without the IR, `--dry-run` coverage),
  RB-02…08, MV-21 (rebuild side: moved tombstones, the move itself is step 15), the
  `python -m buldoz_engine rebuild` exit codes; DR-07 now runs against a real rebuild after a
  store loss (`conformance/drift/test_drift.py`).
- Full suite (S3 + real providers): 756 passed, 2 skipped; crash suite 94 passed, 13 skipped
  (unchanged); new tests stable over 3 runs.
- No bug found in earlier steps: the planner's `applied_unknown` path (step 7) gave RB-02 as
  specified on the first run.
- Files: `buldoz_engine/rebuild.py` (new), `__main__.py` (`rebuild`), `plan.py`
  (`address_field` in `_with_markers`), plan schema `address` (both copies), adapter `rebuild`,
  specs 02/03/04/13, build-order.
