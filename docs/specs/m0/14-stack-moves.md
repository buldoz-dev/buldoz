# 14 — Moves between stacks

Answers open question 5: moving owned resources from stack A to stack B
(splitting a stack, merging stacks, renaming a stack, moving one resource)
**without destroying and recreating them**.

**(proposal)** — whole doc. The choices most worth challenging are marked ◆.

## Principles

1. **The destination drives.** ◆ The program that will manage the resource
   declares where it comes from (`aliases: [{stack, address}]`) and its plan
   shows the move. The source program only stops declaring it. Rationale: the
   destination is where the resource will be reviewed from now on, and its
   plan can diff the source row against its own desired state in one place.
2. **One protocol for every move.** A move inside one stack (an alias without
   `stack`, [01](01-ir.md#aliases)) is the degenerate case of this protocol
   with A = B. Even then it touches two rows (two addresses), so it never
   assumes cross-row transactions.
3. **Never a create, never a delete.** A move only rewrites ownership
   markers and state rows. A plan that would need a create or a delete to
   complete a move is refused, not "helpfully" completed.
4. **Same store, same physical identity.** A move changes who manages an
   object, never which object it is.

## Declaring a move

In the destination IR:

```jsonc
{ "address": "net/vpc",
  "type": "aws:AWS::EC2::VPC",
  "aliases": [ { "stack": "legacy", "address": "network/vpc" } ],
  … }
```

- `stack` omitted or equal to the node's own stack → move within the stack.
- Resolution at plan time, for each alias in order: the first alias whose row
  exists and is not `gone` is the move source. None found → the alias is
  inert (already moved, or never existed): no action, no error.
- A row at the node's own address **and** a live alias source → plan error
  ("both exist: choose"), never a merge.
- Two nodes (in any stack of the store) claiming the same source cannot be
  detected at synth; the second plan to run finds the source already
  `moving`/`gone` and gets "moved to <stack>/<address> by run R".

Front-end sugar ([12](12-frontend.md)) produces per-node aliases; the IR has
no prefix or bulk alias:

| Sugar | Expands to |
|---|---|
| `Alias("network/vpc", stack="legacy")` | one AliasRef |
| `with group("net", moved_from=Stack("legacy", "network")):` | for every node in the group, an alias with the group prefix replaced (`net/vpc` ← `legacy` / `network/vpc`) |
| `[project] previous_stacks = ["demo-old-{stage}"]` in `buldoz.toml` (stack rename, templated like `stack`, [13](13-cli-config.md)) | every node gets `{stack: "demo-old-prod", address: <same>}` |

### Source side: `moved_out` (recommended for splits)

◆ The source program MAY replace the node by a `moved_out` declaration
(IR envelope field, [01](01-ir.md#document-envelope)):

```json
"moved_out": [ { "address": "network/vpc", "to_stack": "net" } ]
```

| Source row state | Source plan with `moved_out` |
|---|---|
| `live` (move not done yet) | action `await_move`: no call, **never a delete** |
| `gone`, moved to `to_stack` | nothing; info "move complete, `moved_out` can be removed" |
| `gone`, moved elsewhere | plan error |
| absent, no tombstone | warning (nothing to wait for) |

Why it exists: when one PR splits a stack, CI may apply the source stack
first. Without `moved_out`, the source plan sees a resource removed from its
program and plans a **delete** (shown in the plan, blocked by `protect`). With
it, the apply order of the two stacks no longer matters.

◆ **(clarification, MV-23)** A source program left with `moved_out` entries
only (every resource moved, or the rest removed) declares no backend
instance. Its plan still reaches its rows (the `await_move`s, the deletes of
the removed ones) through the instance each row recorded (`backend_config`,
[03](03-state.md#resources)), as `bdz destroy --from-state` does
([13](13-cli-config.md#commands)): the program is not asked to keep a
provider for resources it no longer declares. The same holds for any row
whose backend the program stopped declaring. A backend the program declares
wins over a row's record; a live row without a record (older engine), or two
rows of one backend id recording different configurations, refuse the plan,
naming the rows.

## Preconditions (refusals)

The planner refuses the move (plan error on the destination node, naming the
reason) unless all hold:

| Check | Why |
|---|---|
| Source stack is in the **same store** (`store_id`): a stack absent from `list_stacks` is taken as another store's (proposal, step 15: a store cannot tell "another store" from "never existed"; `previous_stacks` are filtered first, [06](06-synth-rpc.md)) | Rows and journal must be in one store. Across stores: `retain_on_delete` / `bdz state release` in the source, then `adopt` in the destination ([01](01-ir.md#adopt)). ◆ |
| Same type name (`ns:Name`; version may differ, normal diff after the move) | Different type = different object model, not a move. |
| Same backend **kind and config hash** (partition, account, region…) | Different config = different physical identity: that is a replace, not a move. The backend **id** may differ (`aws.paris` → `aws.main`). |
| Source row `live` | `creating`/`deleting`/`moving`: open journal → `recover` first. `partial`, `tainted`, non-empty `deposed`: finish or replace in the source first. |
| Ownership marker rewritable | `marker` strategy whose marker field is create-only → would need a replace → refused. |
| All exclusive-collection children follow | A parent with `exclusive` collections moves only if every child row under it in the source is claimed by an alias in the same plan; else error listing them (the group sugar does this). |
| A `parent_exclusive` child stays with its parent | A child moves to another stack only together with its parent (same plan). Alone, the parent's stack would see it as an extra child and delete it as drift. |

### Source deleted outside

◆ (simulation finding F11) A move rewrites the markers of an object: when
the source's object is **observed absent** (deleted outside), there is
nothing to move — its marker rewrite (X3) would answer `NotFound` at every
apply, recover roll it back (X2: object absent), and the next plan move
again. The planner plans no `move`:

- the destination node is a `create` (reason "alias source … was deleted
  outside"), a drift finding on the source ([09](09-drift.md));
- the source row becomes a tombstone through a `release` (never a delete,
  whatever its `protect` / `retain_on_delete`): the object answers
  `NotFound`, tombstone `vanished` ([08](08-plan.md#actions) ◆ F12); one
  the observation missed is left in the cloud without our markers
  (`released`), never deleted.

Checked before the refusals below, for a source row `live`, `partial` or
`tainted` without `deposed` objects, in the destination's own stack (its
plan observes that row). A source in another stack is not observed by the
destination's plan: its move meets `NotFound`, recover rolls it back, and
the source stack's own plan sees the object deleted outside.

## Plan

New and changed action kinds ([08](08-plan.md#actions)):

| Kind | Meaning |
|---|---|
| `move` | `from: {stack, address}` → the node's address. Rewrites markers and moves the row. Same-stack moves have `from.stack` = own stack. |
| `await_move` | Source side, `moved_out` with a live row. No call. |

- The destination diff is computed **against the source row** (its
  `applied`, `observed`). If the desired state differs, the plan contains the
  `move` followed by a normal `update`/`replace` with `after_actions: [move]`.
  A `replace` right after a move is allowed but shown prominently.
- Preconditions gain a section for rows of other stacks:

  ```jsonc
  "preconditions": {
    "rows": { … },
    "foreign_rows": { "legacy": { "network/vpc": 12 } }
  }
  ```

  Any change → stale plan, like any other row ([08](08-plan.md#apply), exit 4).
- Display: moves get their own section, before changes:
  `legacy/network/vpc → net/vpc  (VPC vpc-0abc…, no create, no delete)`, then
  the follow-up diff if any.

## Locking

The destination apply needs exclusive leases on its own subtrees **and** on
each source address (subtree = the exact address, so the rest of the source
stack stays usable).

- **Ordered acquisition:** all leases of a run are sorted by
  `(stack, subtree)` (bytewise) and acquired in that order. A source address
  already covered by one of the run's own leases (a move within the stack)
  is not requested again.
- **Leases discovered late:** when the recover that starts an apply meets a
  move entry needing a lease the run does not hold, the run releases
  everything and re-acquires the full sorted set (its own subtrees plus the
  move's), never acquiring out of order.
- **No hold-and-wait:** on `Locked`, the run releases every lease it holds,
  backs off with jitter, and retries until `--lock-timeout` (default 5 min),
  then exits 5. Ordering plus release-on-conflict rules out deadlock between,
  for example, a run moving A→B and another moving B→A.
- **Fencing:** each write presents the fence of the lease covering that row:
  the source fence for source-row writes, the destination fence for
  destination-row writes ([04](04-state-store.md#leases-and-fencing)).
- A source-stack apply that holds a lease covering the source address blocks
  the move (and vice versa); the waiting side follows the rule above.

## Move protocol

One journal entry, in the **destination** run's journal: `op: move`,
`stack`/`address` = destination, and

```
intent: { from: {stack, address, row_version}, to: {stack, address, backend},
          pid, markers_before, markers_after }      # markers already encoded by the codec
```

`to.backend` (proposal, step 15): the destination node's backend id, so a
recover that rolls forward writes the destination row with it (MV-11); the
same physical backend instance serves both sides, so its client and codec
are used for the source markers too.

```
X1. dest journal.append(move, status=intent)
X2. source row put (If-Match row_version, source fence):
      status = moving, move = {to_stack, to_address, run_id, seq}
X3. backend.apply(update, owned tags only: stack + address markers := markers_after)
      Pending → journal.update(pending, lro_token) before polling
      skipped for types without markers (tagless, parent_exclusive, state_only)
X4. dest row put (create-only, or If-Match over a `gone` tombstone already at
    that address — its version is pinned in the plan's `rows`; dest fence):
      copy of the source row with stack, address, backend id rewritten,
      aliases += "<from.stack>//<from.address>", status = live
X5. source row put (If-Match, source fence):
      status = gone, tombstone = {at, run, reason: moved, to: {stack, address}}
X6. dest journal.update(done)
```

Crash points are named after the step **completed** before the crash
(X1 = intent written, nothing else).

### Recover

Recover follows its rule from [03](03-state.md#recover): it **never calls
`apply`**; it observes and fixes state. The cloud decides when the cloud was
touched:

| Crash after | State found | Recover does |
|---|---|---|
| X1 | intent; source `live` | `abandoned`. Nothing changed. |
| X2 | source `moving`; dest absent | Observe the object (by pid), repeating the read until two reads agree over the type's consistency window (registry `consistency`, default 30 s); if X3 was journaled `pending`, poll its token first. Markers = `markers_before` → **roll back**: source back to `live`, entry `abandoned`. Markers = `markers_after`, **or** the type has no markers → **roll forward**: X4, X5, done. Any other marker combination (partial write) → roll back; the source's next plan reverts the markers as drift ([09](09-drift.md)). Object absent → roll back; the source's next plan shows it deleted outside. |
| X3 | same as X2, markers rewritten | roll forward (X4, X5, done). |
| X4 | dest row exists; source `moving` | X5, done. |
| X5 | source `gone`/moved; entry open | done. |

- A roll forward by recover writes the destination row's `deps` empty when
  the move crossed stacks (rows list same-stack deps only; the next update
  of the node rewrites them) (proposal, step 15).
- A `moving` source row is recovered by whichever recover meets it first:
  `bdz recover -s <dest>` through the open journal entry, or
  `bdz recover -s <source>` through the row's `move.run_id`/`seq`. Either
  takes both leases (ordered) first.
- Outside recover, a `moving` row makes every other command of the source
  stack refuse to touch it ("move to <stack> in progress, run R; run
  `bdz recover`").
- Digest-encoded providers ([03](03-state.md#ownership-codec-per-backend))
  work unchanged: `markers_before`/`markers_after` are stored encoded and
  compared encoded.

## After the move

### Source program still declaring the node

The source row is `gone` with `reason: moved`. If the source IR still has a
node at that address (and no `moved_out` for it):

- The source plan **fails** with "network/vpc was moved to stack net
  (net/vpc, run R, 2026-12-04). Remove it from this program, or replace it by
  `moved_out`." It never plans a create.
- Cleared by removing the node (or replacing it by `moved_out`). To really
  create a new resource at that address again, the user gives it another
  address or runs `bdz state forget -s legacy network/vpc` on the tombstone
  ([13](13-cli-config.md)), which is explicit.
- `moved` tombstones are **not purged by retention while their chain of moves
  ends in a live row** (A→B→C: A's tombstone stays while C lives); otherwise
  the guard would expire after 30 days, or after an intermediate hop.

### References left in the source program

There are no cross-stack refs. Resources that stay in A and used `ref`s to
the moved resource read it from the other stack instead
([16](16-remote-values.md)):

```python
vpc_id = remote("net").export("vpc_id")          # if net exports it
ec2.Subnet("subnet", key="a", vpc_id=vpc_id, …)
```

- Read live from the same store at synth, recorded in the IR's
  `stack_reads` and pinned in the plan's `foreign_rows`; A is registered as
  a reader of B, so B's plan warns before deleting, replacing or moving what
  A reads ([16 § Readers](16-remote-values.md#readers)).
- The rows' `deps` only list same-stack addresses; the destination row's
  `deps` are rewritten from the destination IR at the move.
- Encrypted fields are re-encrypted under the destination stack's key at X4
  ([15](15-secrets.md#keys)): moving a row with encrypted fields needs the
  `secrets` phase.

### Rebuild

Markers carry the destination after X3, so `state rebuild` of B finds the
object and rebuild of A does not. A state loss in the middle of a move
(between X3 and X4) is therefore resolved in favour of the destination.

Rebuilding A also recreates its `moved` tombstones: it scans the other
stacks of the store for live rows whose `aliases` contain `A//<address>`.
Without that, a rebuild of A would drop the guard of
[§ Source program still declaring the node](#source-program-still-declaring-the-node).
If the whole store is lost, that history is gone with it (like every
tombstone, [03](03-state.md#rebuild)). A source program still declaring the
node then gets `AlreadyExists` / a foreign-owner error on create for
natural-key types, but a provider-assigned type would get a duplicate: the
`rebuild --dry-run` report lists addresses of A's IR whose object carries
another stack's markers, to catch it.

## No `bdz state move` command

◆ Moves are declared in programs and reviewed in plans, like adoption. A
manual command would bypass review and the "destination drives" rule. Cases
it would serve are covered: cross-store → release + adopt; emergency
rollback → move it back with an alias in the old stack. Add one later only if
a real case needs it.
