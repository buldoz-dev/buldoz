# 09 — Drift policy and freshness

Answers open question 3.

**Decided:** drift is **reverted by default**; `--strict` makes drift a
failure instead. The stale-plan check of [08](08-plan.md#apply) is unaffected
(always whole-plan).

## Why reverting by default is safe here

Terraform-style "revert everything" is dangerous because it cannot tell its
own fields from other people's. The three-way diff can: only paths present in
`applied` (fields Buldoz set) are ever reverted. Tags and fields written by
other tools, controllers or humans on paths Buldoz never set are
"owned by others" and never touched ([03](03-state.md#three-way-diff)).

## What is drift

| Situation | Drift? | Default (revert) | `--strict` |
|---|---|---|---|
| Path in `A`, not ignored, `O ≠ A`, `D = A` | yes | `revert` action: send `D` | fail |
| Same, and `D ≠ A` too (change + drift) | yes | `update` (desired wins), drift reported | fail |
| Owned object absent (deleted outside) | yes | `create`, reason `deleted outside` (over its row: **◆** its `deposed` objects and aliases are kept, review of 12-18) | fail |
| Extra child in an `exclusive` collection | yes | `delete`, reason `drift`, at `<parent>/<collection>:<sha256(pid)[:12]>` (no row; the journal entry is the record) | fail |
| Ownership marker removed or altered (object found by pid) | yes | `revert` of the markers | fail |
| Owned tag (in `owned_tags`) changed or removed | yes | `revert` | fail |
| `O = D`, `A ≠ D` (converged outside) | no | `record` | — |
| Path not in `A` (owned by others) | no | — | — |
| Path in `ignore_changes` | no | — | — |
| Write-only path | no (cannot be observed) | — | — |
| Sensitive path (a secret or a sensitive value, at any depth: `Environment.Variables.DB_PASSWORD`) | no — `O` is never read there ([03](03-state.md#three-way-diff)); ◆ review of 12-18, DX audit E1: before, a secret inside a map was a `revert` on every plan | — | — |
| `unverified` (after rebuild, `A` unknown) | no | `update` | — (shown, not a failure) |
| **(PP2)** A type that cannot be read ([19 § Not observable resources](19-project-providers.md#not-observable-resources)) | never: `O := A`, never read | — | — (nothing to fail on) |
| Object changed between plan and apply | no — staleness | action `stale` ([08](08-plan.md#apply)) | same |

## `--strict`

- Available on `bdz plan` and `bdz apply` (without a plan file).
- The plan is computed exactly as by default; if it contains any **strict
  finding**, the command **fails**: report printed, exit code 3, no plan
  artifact written (plan) or no cloud call made (apply). Strict findings
  are: every drift row of the table above; a delete, replace, move or
  export change that breaks another stack's reads ([16 § Readers](16-remote-values.md#readers));
  resources blocked by an unfinished operation ([03 § Recover](03-state.md#recover));
  ◆ **(proposal, #40)** an adopt whose object differs from the program
  (`adopt_differs`: its `diff`, ownership markers apart, is not empty,
  [01 § Adopt](01-ir.md#adopt)) — a strict adopt adopts only an object that
  already matches. Not drift (nothing was applied), and reported under
  `--strict` only, so never in a written artifact (as `permission_denied`):
  by default the adopt's update makes the object match.
- Typical uses: CI gate on the main branch, scheduled drift check
  (`bdz plan --strict` in a cron, alert on exit 3).
- `--strict` with `--refresh=none` is refused: drift cannot be asserted from
  cache.

Exit code `3` = strict findings under `--strict` (full list in
[13](13-cli-config.md#exit-codes-all-commands)).

## Display

Drift is always shown in its own section, before config changes, with
before (applied), observed, and what will be sent. A run's `summary` counts
drift findings and reverts separately from config changes, so a stack that
keeps getting reverted is visible in `runs` history.

## Escape hatch

Something else legitimately writes a field Buldoz also sets (Lambda code
deployed by a pipeline, an autoscaler's desired count): use
`lifecycle.ignore_changes`. No per-resource drift policy in M0; add one only
if a real case needs "report but don't revert" for a field that must stay
managed.

## Freshness

Revert-by-default makes stale observations costlier (missed drift), so the
default leans on bulk reads, which cost per type, not per resource.

`--refresh` modes:

| Mode | Behaviour |
|---|---|
| `auto` (default) | Types with a bulk owner selector: **always** observed at plan (one paged list per type × account × region, run in parallel). Types without one: read per resource if `observed_at` is older than `max_age` or invalidated by an event. |
| `full` | Every resource read, ignoring the cache. |
| `none` | Cache only. Plan marked `refresh: none`; drift detection not asserted. Refused with `--strict`. |

**(PP2)** Whatever the mode, a type that cannot be read is never read (its
rows serve `O := A`), and `bdz refresh` skips its rows (its summary lists
them as `not_observable`).

- `max_age` default **10 minutes**, overridable per stack and per type in the
  stack settings.
- **◆** (simulation finding F15) A failed update clears its row's
  `observed_at`: an attempt may have changed the object (its answer lost),
  or it met a change (`PreconditionFailed`); the next plan reads the object
  instead of planning from the stale cache and etag.
- `events` (when a backend supports them, e.g. EventBridge/CloudTrail later)
  only invalidate cache entries; they never replace a read. A row is
  invalidated by an event on its pid at or after its `observed_at`; an
  expired cursor makes every row of that backend stale.
- **(proposal)** Event cursors are kept per stack and backend instance in
  `meta.event_cursors` ([03](03-state.md#meta--authoritative-one-row-per-store)).
  A plan reads events since the stored cursor and never writes it; only
  `bdz refresh` advances it (after writing every row it observed), an apply
  only initialises a missing one: an apply does not rewrite the rows it only
  read, so advancing there could hide an invalidation from the next plan.
- **◆** (step 6 of [tf-aws](../../plan/tf-aws.md#build-order)) A plain
  Terraform provider's object is read from its row's last provider state
  ([05 § observe](05-backend.md#observerequests--stream-of-observation)):
  an attribute only the provider's state holds (`force_destroy`) is not
  drift, everything the provider reads still is. A listed object lacking a
  value the row applied and holds is read again by identifier (one read
  per such object in `auto` and `full`).
- **(proposal)** Exclusive collections are read per owned parent
  (`children_of`) in `auto` and `full`, not in `none`.
- **(proposal)** An incomplete observation (a page failed, 05 `Partial`)
  concludes no absence: the addresses it did not return keep their cached
  observation and the plan carries a warning. Under `--strict` it is a
  refusal (exit 1), like `--refresh=none`: drift cannot be asserted.
- `bdz refresh` observes every live row (`full`) under an exclusive lease
  and writes the observations back as observation-only writes
  (`content_version` unchanged, so approved plans stay valid); an object
  found absent is left to the next plan.
- **◆ (proposal, real AWS 12-19)** A type whose reads lag (registry
  `observe.lag`, [02](02-registry.md)) may still answer from a stale
  replica when the next run starts (an S3 bucket's lifecycle rules read
  old, new or absent for a while after a write: a no-op run right after an
  update re-sent the lifecycle step). In every mode that reads (`auto`,
  `full`, `bdz refresh`, apply's step 5), a row of such a type whose
  `applied_at` is within the lag of now and whose read looks stale is read
  again by identifier, with the executor's settle pauses (`retry_base` ·
  2^n, capped by `consistency_cap`), until it no longer looks stale or
  `applied_at` + lag passes; the plan uses the last read. A read **looks
  stale** when the object is absent, or when a property the row's last
  write sent (`applied_inputs`) reads with neither the value sent nor the
  row's own observation after that write (`observed`, the read-back),
  normalized as the diff does (an absent property counts as its default;
  for the tag property, the keys the row applied; sensitive, write-only and
  ignored paths are skipped). The value before the write is not kept, so
  a change made out of band within the window looks the same: it is
  reverted (or fails `--strict`) at most one lag late. A read served from
  the cache, a row outside its window and a type without a lag cost
  nothing more (07 EN-57).
- Apply always re-observes the resources it touches (step 5 of
  [08](08-plan.md#apply)), whatever the mode.
- The plan records, per observation used, `observed_at` and `via`, so a
  reviewer can see how old the data behind each action was.
