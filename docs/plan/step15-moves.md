# Step 15 — Moves within and between stacks (plan)

Build-order step 15 ([build-order.md](build-order.md)). Specs:
[14](../specs/m0/14-stack-moves.md) (whole), [03](../specs/m0/03-state.md) (`moving`, `move`,
pid uniqueness exception, recover row), [08](../specs/m0/08-plan.md) (`move`/`await_move`,
`foreign_rows`), [15 § Keys](../specs/m0/15-secrets.md#keys) (re-encryption at X4),
[16 § Readers](../specs/m0/16-remote-values.md#readers), [07](../specs/m0/07-conformance.md)
EN-14, MV-01…21.

Status: **done** (MV-16 left to step 14b).

## Scope

Moves within a stack exist since step 8a (executor X1–X6, recover, planner `move` and
`await_move`). This step generalizes them to moves between stacks of one store and adds what 14
requires around them: refusals, ordered leases across stacks with `--lock-timeout`, recover from
either stack, `moved_out` outcomes, moved-tombstone retention, front-end sugar.

## Design

| Piece | Where | What |
|---|---|---|
| Shared helpers | `buldoz_engine/moves.py` (new) | `acquire_ordered` (sorted `(stack, subtree)` set, release all on `Locked`, jittered backoff until the lock timeout, returns the attempt's start time for lease deadlines); `move_refusal` (14 § Preconditions); `moved_dest_row` (X4 row); `rewrite_tag_list`; `purge_tombstones` + `chain_end` (retention with the chain rule). |
| Planner | `plan.py` | Move source = first alias whose row exists and is not `gone` (a `creating`/`moving`/`partial`/… source is *the* source and gets refused, not skipped). New codes `plan.move_refused` (message names the reason), `plan.moved_elsewhere`. `known_stacks`: an alias to a stack outside the store → refused. `moved_away` only when no alias source is live (a move back over a `moved` tombstone works). `moved_out` outcomes: absent → warning, moved to `to_stack` → "move complete" notice, moved elsewhere → error. Reader findings: a same-stack move checks the source address, `await_move` too. |
| Run | `run.py` | Loads the alias-source stacks' rows (whole stacks: children checks) into `foreign_rows`, passes `known_stacks`, adds their backends to the codec lookup; `hello.previous_stacks` = configured previous names that exist in the store. |
| Executor | `execute.py` | `_row_at`/`_put_at`/`_fence(address, stack)` for rows of other stacks; leases = own subtrees + each foreign source address, acquired by `acquire_ordered` with `settings.lock_timeout` (default 300 s); X1–X6 across stacks with the source fence for source writes; destination backend id, client and codec used for both sides (same instance); `deps`/`lifecycle`/`origin` of the destination row from the destination IR; re-encryption `(src stack, src address) → (dest stack, dest address)`; tombstone purge after a successful apply. |
| Recover | `recover.py` | Pre-scans open move entries (foreign sources) and `moving` rows (foreign destinations), acquires everything in one sorted set, re-acquires the full set if a move is discovered late. `_move` works from either stack; a `moving` row of this stack is recovered through its `move.run_id`/`seq`; a pending X3 is polled first; marker reads repeat until two agree (within the type's window, default 30 s). |
| Front-end | `buldoz` | `buldoz.Stack(name, prefix)`, `group(..., moved_from=Stack(...))`, `buldoz.moved_out(address, to_stack)` (IR `moved_out`), `previous_stacks` from `hello` → aliases. |
| Faults | `faults.py` | `pause:<point>=<s>`: sleep at a crash point (MV-06). |

## Decisions (proposals, marked in the specs)

1. **Another store = a stack absent from `list_stacks`** (14 § Preconditions). A store cannot tell
   "another store" from "never existed"; refusing is the safe side (a provider-assigned type would
   otherwise be created twice). `previous_stacks` are filtered by the engine to stacks that exist
   (06 `hello`), so a fresh environment is not refused.
2. **`to.backend` in the move intent** (14 § Move protocol): recover's roll-forward writes the
   destination backend id (MV-11).
3. **Recover's cross-stack roll-forward writes `deps: []`** (14 § Recover): the destination IR is
   not available to recover; the next update rewrites them.
4. **Tombstone purge at the end of a successful apply** on the rows its leases cover (03 § resources;
   no command purged before).
5. **`pause:<point>=<s>` fault hook** (07 § Fault hooks).
6. **Property-marker (`marker` strategy) moves are refused** as not implemented: X3 rewrites tag
   markers only and no fake or M2 type uses a property marker.
7. Front-end sugar (12 § B5): `Stack`, `group(moved_from=)`, `moved_out()`.

## Bugs found in earlier steps

- **Lifecycle-only changes are never written to the row** (step 7/8): adding `protect=True` (or
  `retain_on_delete`) to an existing resource plans nothing, so the row keeps its old `lifecycle`
  and a later removal is not blocked by `protect`. Not fixed here (planner semantics: a `record` for
  lifecycle changes); MV-09 creates its protected resource with `protect` from the start.
- `plan.takeover_move` said moves between stacks were unavailable; it now points to aliases.

## Tests

- `conformance/moves/test_moves.py`: MV-01, 04 (from either stack), 07, 08, 09, 10, 11, 12, 13
  (plan file, stale on `foreign_rows`), 15, 17, 18, 19, 20, 21; MV-16 skipped (14b).
- `conformance/crash/test_move_stacks.py`: MV-02 (X1–X6 × `fake:Tagged`/`fake:Opaque`; X3 skipped
  for the markerless type), MV-03 (after/before/half markers), MV-14 (gcp digests, and a move back).
- `conformance/crash/test_move_locks.py`: MV-05 (opposite moves + a held lease, no hold-and-wait;
  `--lock-timeout` → exit 5), MV-06 (paused mover fenced out by a recover from the source stack).
- EN-14 (`conformance/engine`) unchanged and passing.

## Not done

- MV-16 (`remote().resource()` after a move, readers): step 14b.
- Marker-strategy rewrite at X3 (refused for now, decision 6).
