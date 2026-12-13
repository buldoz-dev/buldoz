# Step 11 — refresh modes, drift, `--strict` (plan)

Build-order step 11 ([build-order.md](build-order.md)). Specs:
[09](../specs/m0/09-drift.md) (drift table, `--strict`, freshness),
[03 § resources](../specs/m0/03-state.md#resources) (`observed*` columns,
`content_version`), [05 § events / Observe](../specs/m0/05-backend.md),
[08 § Preconditions](../specs/m0/08-plan.md#preconditions),
[13 § Exit codes](../specs/m0/13-cli-config.md#exit-codes-all-commands),
[07](../specs/m0/07-conformance.md) EN-40…42, DR-01…07.

The drift *classification* (three-way diff, the 09 table, exclusive
collections, marker drift) already exists since steps 7–8c; this step adds
what decides **which observations the planner sees** and what the commands
do with strict findings.

## Refresh modes (`observe(refresh=…)`)

| Mode | Types with a `by_owner` bulk selector | Other types (no owner selector, or `bulk: false`) | Exclusive collections |
|---|---|---|---|
| `full` | one owner list per (backend, type); rows not found → `by_ids` | every live row read (`by_ids`) | `children_of` per parent |
| `auto` (default) | same as `full` | row read only when **stale**: no cached `observed`, `observed_at` older than `max_age`, or invalidated by an event; fresh rows → their cached observation | same as `full` |
| `none` | cached observation of every row | cached | not read |

- A cached observation is the row's `observed` with `at = observed_at`,
  `via = observed_via` (marked `cached`); the plan's
  `preconditions.observed` records it like a read one, so a reviewer sees
  how old the data behind each action is, and apply's observation check
  (08 step 5) catches a cache that no longer matches the cloud.
- `max_age`: stack settings `refresh.max_age` (seconds or ISO 8601 `PTnHnMnS`),
  per type `refresh.types.<type>.max_age`; default 10 minutes.
- Apply and `recover` call `observe` with `full` (08 step 5: apply always
  re-observes what it touches, whatever the mode).
- `none`: no backend call at all during the plan (DR-06), adopt targets
  without a row included (→ `plan.adopt_missing`); `--strict` + `none` is
  refused before synth.
- **Partial** observation (EN-42): a request with a failed page concludes
  no absence; the addresses it did not return keep their cached
  observation, and the plan carries a warning naming the type. **(proposal)**
  Under `--strict` an incomplete observation is a refusal (exit 1, "drift
  cannot be asserted"), like `--refresh=none`.

## Events (freshness invalidation)

- Backend client: `events(backend, cursor, types)` → `{events: [{pid, kind,
  at}], cursor, expired}` (`Events` RPC), only when `describe` reports
  `capabilities.events`.
- **Cursor storage (proposal):** `meta.event_cursors["<stack>/<backend id>"]`
  — the store has no other per-stack scratch space; the cursor is a hint,
  written with a CAS retry loop.
- A plan reads events since the stored cursor (no cursor → none) and never
  writes the cursor. A row is invalidated when an event names its pid with
  `at ≥ observed_at` (seconds precision: ties invalidate). `expired` → every
  row of that backend is stale.
- **Who advances the cursor (proposal):** only `bdz refresh`, which writes
  every observed row first; an apply only initialises a missing cursor. An
  apply does not rewrite the rows it only read, so advancing the cursor
  there could hide an invalidation from the next plan. Cost: events
  accumulate between refreshes (they are filtered by `at`, so re-reading
  them is harmless).
- The fake: `cloud.events` reports **out-of-band** changes only
  (`control.mutate` / `control.delete`) — like a CloudTrail filter excluding
  the engine's own principal; `control.events_expire` drops the history.
  `capabilities.events` is now true.

## `bdz refresh` (`run(..., refresh_only=True)`)

Synth (for the backend instances), `whoami`, exclusive lease on the stack,
run record `kind: refresh`, `observe(full)`, observation-only writes
(`content_version` unchanged, 03) of every live row with a new observation,
event cursors advanced, lease released. No cloud mutation; a row observed
`absent` is left as is (the next plan recreates it as drift).

## `--strict` and exit codes

- `run(strict=True)`: the planner's `plan.strict_findings` becomes
  `RunResult(status="strict", findings=…)`: no plan file, no lease, no cloud
  call after observation. Exit 3.
- `strict` + `refresh="none"` → `status="refused"` (exit 1).
- `python -m buldoz_engine` exit codes now follow 13 exactly: 0, 1, 2
  (`detailed_exitcode` and a non-empty plan), 3 strict findings, 4 stale /
  already applied, 5 lease held (`Locked`), 6 partial apply. A blocked
  `recover` (ambiguous objects) moves from 3 to 1: 13 reserves 3 for strict
  findings.

## Tests (`conformance/drift`)

| Test | What |
|---|---|
| EN-40 | N = 1 and N = 6 `fake:Tagged`: one owner `list` call either way |
| EN-41 | `fake:Single` (no bulk) and `fake:Opaque` (no owner selector): fresh rows → no read; `max_age = 0` → read; an out-of-band change → event → read; expired cursor → read |
| EN-42 | `by_ids` list failing → no `deleted outside`, warning; `--strict` refused |
| DR-01 | every "drift: yes" row: field revert, change + drift, deleted outside, exclusive extra child, marker removed, owned tag removed; `--strict` → exit 3, findings listed, no plan file, no mutation |
| DR-02 | every "drift: no" row: converged outside (`record`), others' tag, `ignore_changes`, write-only; `--strict` passes |
| DR-03 | foreign tag + never-set field changed out of band → untouched by the revert |
| DR-04 | ownership marker removed → found by pid, markers reverted |
| DR-05 | `auto`: bulk types one call per type; non-bulk read only past `max_age` |
| DR-06 | `none`: no backend call; with `--strict` refused |
| DR-07 | `unverified` rows (after a real `state rebuild` since step 13; seeded through the store before) → `update`, not drift, `--strict` passes |

## Status

Done 2026-12-12. `conformance/drift` (20 tests: EN-40, EN-41 ×3, EN-42,
DR-01 ×6, DR-02…07, `bdz refresh` ×2, exit codes 2/5), stable over 3 runs.

- `buldoz_engine.observe`: `refresh`, `max_age`, `invalidated`,
  `stale_backends`, `report`; `cached_observation`, `parse_duration`.
- `buldoz_engine.run`: `refresh=`, `refresh_only=` (`bdz refresh`), event
  pull and cursor storage, `status="strict"` / `"refused"` / `"refreshed"`.
- `BackendClient.events`; the fake's change feed (`cloud.events`,
  `control.events_expire`, `Events` RPC, `capabilities.events = true`).
- `python -m buldoz_engine refresh`; job keys `refresh`,
  `detailed_exitcode`; exit codes of 13.
- DR-06 wording in 07: no *observation* call with `none` — the identity
  check (`whoami`) still runs, since the planner needs the instance's
  ownership codec **(proposal)**.

### Bugs found

1. **An object deleted outside could never be recreated** (since step 8):
   the planner's `create` (reason `deleted outside`) reached the executor,
   which refused a create over a live row. The executor now recreates over
   the row, keeping its generation (same autoname).
2. **`--strict` raised instead of answering**: `run()` let the planner's
   `plan.strict_findings` escape as an exception (exit 1). It is now a result
   with the findings (exit 3). The two step-8c engine tests that expected the
   exception now check the result.
3. **The fake lost injected read failures on missing objects**: `read`
   answered `NotFound` before applying `control.fail` rules, so a failing
   read of a deleted object looked like a clean absence. A failing call now
   fails first (EN-42 needs it).
4. **Exit codes**: a blocked `recover` exited 3, which 13 reserves for strict
   findings; it now exits 1.

### Not done here

- `--target` (step 18) and per-stack settings files (`buldoz.toml`
  `[refresh]` is passed as run settings until step 18).
- Events for in-band changes: the fake reports out-of-band changes only;
  a real feed that includes the engine's own writes only costs extra reads
  (an event older than the row's `observed_at` invalidates nothing).
