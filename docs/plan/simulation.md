# Deterministic simulation (seeded fault-injection harness)

Two full reviews (12-17, 12-18) found ~36 engine bugs, almost all in
*combinations* of fault paths (retry × replace × crash × recover × lag):
per-feature tests cover each path alone. `conformance/sim` is a
FoundationDB/TigerBeetle-style simulation: from a seed, a random program
evolves over random edits, out-of-band changes, provider faults and crashes
at random points of the write protocol, followed by `recover`; invariants
are checked against the fake cloud (ground truth) after every step and, at
the end, convergence. A failing seed reruns with one command and shrinks to
the steps that matter.

## Layout

| File | Role |
|---|---|
| `conformance/sim/model.py` | `generate(seed)` → `Scenario`: run settings + steps, all plain JSON from `random.Random(seed)` only |
| `conformance/sim/harness.py` | `World` (one stack, one SQLite store, the shared fake cloud) and `run_scenario`: steps, then the final phase |
| `conformance/sim/invariants.py` | `Checker`: the invariants below |
| `conformance/sim/known.py` | documented, unfixed findings: matching seeds are `xfail` with the finding id |
| `conformance/sim/test_sim.py` | the pytest tiers |
| `conformance/sim/__main__.py` | the runner: one seed, shrink, replay, batches |
| `conformance/fixtures/sim/program.py` | the one program: declares the model passed in config key `sim` |

Reused machinery, no second fake: the fake cloud daemon and its control API
(two controls added: `settle` and `calm`, [PROTOCOL.md](../../packages/buldoz-fake/src/buldoz_fake/PROTOCOL.md)),
the engine through `conformance/adapter.py` (in process; crashed runs as
their own process, `adapter.engine_process`, killed by `SIGKILL` as in
`conformance/crash`), the engine's `BULDOZ_FAULT` crash points, the
registry build tool for the simulation's registry (`observe.lag` declared
on the types that get lag faults, as EN-44 does).

## Generator

A **program** is a list of resources of the fake registry (12 kinds:
`Tagged`, `TaggedLate`, `Named`, `Composite`, `Parent`/`Rule`,
`Additive`/`Member`, `Opaque`, `Slow`, `Single`, `Secretive`), each with
literal or **referencing** properties (`Named.Target` ← `Tagged.Endpoint`
or any `Arn`, `Parent.Description` ← an `Arn`, `Rule.ParentId` ←
`Parent.Id`, `Member.GroupId` ← `Additive.Id`: create-only, so a replace
upstream replaces downstream), literal or autonamed names, groups
(address prefixes), and options: `protect`, `retain_on_delete`,
`delete_before_replace`, `ignore_changes`, `replacement_trigger`,
`custom_timeouts`, aliases; secrets (write-only `Password` from the stack
secret, rotated by an edit) and sinks (`Secretive`).

**Steps** (after a first apply of 2–5 resources; 4–10 more):

| Step | Weight | What |
|---|---|---|
| `apply` | 10 | an edit (75 %) then an in-process apply, with 0–3 fault rules (60 %) |
| `crash` | 4 | an edit (75 %), then a run killed at a crash point; then `recover` (50 %) or the next apply's |
| `oob` | 2 | out-of-band: delete an object, drift an updatable property, add a foreign tag, strip the address marker, create a foreign object (unowned, or another store's markers on one of our addresses) |
| `plan` | 1 | a plan (must not mutate anything) |
| `protected` | 0.3 | apply without a protected resource (must be refused, nothing deleted) |

**Edits**: add (with references to earlier resources), update an updatable
property, replace (change a create-only property or the trigger), remove
(dependents removed with it), rename with an alias (move), rewire a
reference, toggle a lifecycle option, rotate the secret. Protect only lands
on resources without references (a replace upstream would make every plan
`plan.protected`); `retain_on_delete` on children of collections too:
removed with their parent, the plan is refused (`plan.retained_child`,
F6) and the harness keeps the previous program, as a user keeping the
parent would.

**Faults** (fake control rules, armed for one engine step; they also reach
the `recover`/`plan` steps until the next engine step):

| Fault | Rule |
|---|---|
| retryable errors | `fail(op ∈ create/update/delete/tag/untag/read/list, Transient/Throttled/OperationInProgress, times 1–3)` |
| definite errors | `fail(op, class, times 1)`: the classes a provider can give per call (no `NotFound` on a delete: success to the engine; no `AlreadyExists` but on a create); composite steps targeted |
| failed after create | `fail(create, created=True)`: Transient/OperationInProgress keep the object, definite classes roll it back (05 § apply) |
| lost responses | `lose_response(create/update/delete/tag, times 1–2)` |
| LRO length, poll failures | `lro(fake:Slow, polls 0–40)`, `fail(poll, Transient/Throttled)` |
| deadlines | `custom_timeouts(create=2s)` on a `Slow` with a long LRO: the create outlives its deadline |
| observe lag | `lag(reads 1–2, results?)`, `list_lag(lists 1–2, lookups?)` on the types declaring `observe.lag` (PT2S) |
| throttling | `throttle(mutate/read, 20–50/s)` |
| crashes | engine side: `C1/C4/C5@1–3`, `R1–R7`, `D1–D4`, `X1–X6`, `step:<name>`, `store:412@2–9`; backend side: C2 on create/update/delete/tag/poll, C3 on `Slow` create/delete |

**Time.** Between two steps time passes (`control.settle`): lags catch up
(steps are further apart than the declared `observe.lag`) and LROs in flight
complete. After a crash the dead run's lease is expired by a takeover at a
later store time (`adapter.expire_leases`): no TTL wait. Runs use the
default 60 s lease (short TTLs make a loaded machine lose its lease), and
short backoffs (the fake answers at once).

**Determinism.** Everything comes from the seed; the store id is derived
from it (autonames repeat). 75 % of seeds run the executor serially
(`max_inflight: 1`, actions in plan order), 25 % with 4 calls in flight:
those cover concurrency and may not repeat exactly (the shrinker tries each
candidate twice and finally tries the serial executor). Run ids and LRO
tokens are random but nothing depends on their values.

## Invariants

After every step (`Checker.after_step`), with the fake's objects as ground
truth and what the simulation itself did (out-of-band objects, deletes,
tags) kept apart:

| Code | Invariant |
|---|---|
| `duplicate` | at most one live object per address: objects carrying this store's, stack's and an address's markers, minus those the row tracks (pid, deposed), allowing one per open journal entry or `replacing` row |
| `orphan` | at quiescent points (no open entry, no transitional row): every object the engine made is tracked by a row (pid or deposed), was released (`retain_on_delete`), or was reported as an orphan suspect; an untracked object carrying all our markers for an address the program declares is allowed until the end (the next plan adopts it, 05 § apply) |
| `dangling-ref` | at quiescent points: no tracked object references (`Target`, `Description`, `ParentId`, `GroupId`) an object that no longer exists, unless deleted out of band or by a delete-before-replace |
| `protected-deleted` | no object of a protected resource is deleted (except by the simulation) |
| `protected-not-refused` | removing a protected resource is refused (`plan.protected`) |
| `foreign-deleted` / `foreign-adopted` | foreign objects are never deleted nor tracked |
| `foreign-tag-removed` | tags added out of band stay while their object does |
| `plan-mutates` / `recover-mutates` | a plan and a recover make no mutating call (EN-27) |
| `store-verify` | `verify` finds nothing (duplicate pids, `moving` rows without their entry, open entries of a finished run) |
| `journal-open` / `transitional-row` / `recover-blocked` | a finished recover leaves no open entry, no `creating`/`deleting`/`moving`/`replacing` row, nothing ambiguous |
| `engine-crash` | no Python error (`KeyError`, `TypeError`… a provider error is not one) |

**Final phase**: the faults stop (`control.calm`), `recover`, then the last
program is applied until a plan is empty, at most 4 applies (a possible
replace resolving to a replace is stopped `exceeded` and needs the next
plan, 08), each followed by `recover` (what a plan asks for when an entry is
open). A user's way out is taken when the engine asks for it: protection
lifted on `plan.protected`, renames undone for one apply on
`plan.move_refused`. Then, with no allowance:

| Code | Invariant |
|---|---|
| `final-apply-failed` / `final-apply-error` | no action fails in a calm cloud |
| `no-convergence` | a plan is empty within 4 applies |
| `not-converged` | every declared resource has a `live` row whose object exists and has the program's literal values, references equal to the referenced object's current attributes, exactly the markers, the user tags and the foreign ones as tags, the current secret as its write-only `Password`, and its sink holding its pid |
| `stale-row` | no non-`gone` row outside the program |
| plus | no open entry, transitional row or deposed object; orphans, duplicates, dangling references, foreign objects as above |

## Running it

```sh
uv run python conformance/sim --seed 17               # one seed and its trace
uv run python conformance/sim --seed 17 --shrink      # minimize: sim-seed17-min.json
uv run python conformance/sim --replay sim-seed17-min.json
uv run python conformance/sim --seeds 0:2000 -j 16    # a batch (one fake per worker), failing seeds listed
uv run pytest conformance/sim -n 8                    # the fast tier (SEEDS_FAST = 60 seeds)
BULDOZ_SIM_SEEDS=5000 uv run pytest conformance/sim -n 16          # long mode: seeds 0–4999
BULDOZ_SIM_SEEDS=10000:20000 uv run pytest conformance/sim -n 30   # another range
BULDOZ_SIM_STRICT=1 …                                 # known findings fail instead of xfail
```

The trace is one line per step (`#3 crash [!r4.owner] at C1@1 -> killed;
recover -> finished recovered create:abandoned`) and `!!` lines for
violations. A shrunk scenario is plain JSON (the steps carry whole
programs, so dropping steps keeps the others meaningful).

**CI.** The fast tier is part of the suite (`testpaths`): 60 seeds, about
4.5 s of one core per seed (33 s wall with `-n 8` on the 32-core laptop,
about 70 s expected on the runner's 4 vCPUs). The workflow runs it in the
`crash` job (it kills engines like the crash tests) and leaves it out of
`test`. Long mode is for nightly or manual runs (a scheduled job with
`BULDOZ_SIM_SEEDS=<range>` and `-n` = cores; not added). A batch through
the runner (`--seeds A:B -j N`) is the same per seed: 4,000 seeds take
about 24 min at `-j 26`.

## Coverage

Covered: the write protocol and its crash points, replace (CBD/DBR) and
deposed objects, composites and their steps, create-then-tag and tagless
types, client-token / natural-key / non-idempotent creates, LROs and
deadlines, retries, throttling, lost responses, observe lag, moves
(renames), drift, deletes outside, foreign objects and tags, protect /
retain / ignore_changes / replace triggers, secrets (write-only, rotation)
and sinks, recover (explicit and the apply's), verify.

Not covered yet: the S3 store (the adapter drives SQLite; an S3 variant
needs a store URL through `adapter.run`), several stacks and moves between
stacks, two engines racing for a lease, `rebuild`, `refresh` and plan files
(apply of a stale plan), adoption (`import_`), store keys / `mode: full`,
plain-provider mode (`BULDOZ_TEST_EXTENSION=off`), other ownership-codec
profiles (gcp digests), exports and stack references.

## Findings

Seeds run on 12-18 (32-core laptop): about 14,000 in batches between
rounds of fixes (0–2999, 1000–2999, 3000–5999, 6000–8999), and, with the
final code, **0–3999: no unknown violation**; 29 seeds xfail on known
findings (F5: 25, F8: 2, F11: 3; some seeds hit two). With F5, F6, F8 and
F11 fixed (decisions of 12-18), **0–3999: 0 failing, no known finding
left** (1662 s, 16 workers). Classes: **engine**
bug, **fake** (or provider SDK) bug, **harness** bug, **spec** gap. Seeds
are those of the first sighting; the generator changed since (fixes H*),
so an old seed may no longer reproduce its finding — the regression tests
do.

| Id | Class | Seed (shrunk) | Finding | Status |
|---|---|---|---|---|
| F1 | engine (store) | 1 | `verify` reported the open entries of a `failed` run (an aborted run, a create whose outcome is unknown) as `open_entry_of_finished_run` (corrupt), though 03 leaves them open on purpose | fixed: only a `finished` run's; ST-05 test |
| F2 | engine (planner) | 8 | a dependent (CBD) of a resource replaced delete-before-replace: cyclic DAG, every action blocked, plan after plan | fixed: the dependent is replaced DBR too, `plan.replace_order` if explicitly CBD (08 ◆); planner test |
| F3 | engine (executor) | 604, 124 | a lost update answer: the retry's `PreconditionFailed` re-read found the action's own write and stopped it "changed during apply" (forever on `state_only` types); a tags-only update (move, release) compared provider-computed attributes its first attempt changed | fixed: `_intent_holds` accepts a value already as sent and ignores read-only attributes; engine tests |
| F4 | engine (executor, recover) | 90 | a create-then-tag composite whose create answer was lost: the object has no markers yet; the retry's `AlreadyExists` took it for another owner's, recover compared every input (not the create step's) and abandoned it: untracked, its name taken, the address blocked for good | fixed: no marker key at all + equal to the create step's inputs = ours (as 03 ◆ says for recover); engine + crash tests |
| F5 | spec gap | 326, 459, 663 (25 of 0–3999) | create-then-tag `none` type (`fake:TaggedLate`): a create whose tag call fails definitively leaves an untagged object (05 says a definite error leaves none; 03 says the engine looks it up — impossible without a client token, natural key or derived identity); a create whose answer was lost is retried and the first object stays untagged. Neither is tracked nor reported as an orphan suspect (only recover searches `unowned_since`) | fixed (decision of 12-18): a tag call failing after the create names the object in its error (`Error.identifier`, 05 § apply ◆): kept, tagged by the next attempt (retryable) or the next apply (definite); such a type (no client token, natural key or derived identity) whose attempt may have made the object without naming it is not sent again: entry open (`possible_orphan`), the plan names it, recover reports the suspects; engine tests (EN-52), provider SDK test |
| F6 | spec gap | 689, 3428 | `retain_on_delete` on a child of an exclusive collection whose parent is removed: the parent's delete meets `DependencyViolation` at every apply (an additive collection's parent too, seed 3428) | fixed (decision of 12-18, for exclusive collections; extended to additive ones, blocked the same way): the planner refuses it, `plan.retained_child` (08 ◆: keep the parent or drop `retain_on_delete`); the generator puts `retain_on_delete` on children again, the harness keeps the previous program when refused; planner test (PL-16) |
| F7 | engine (executor) | 124, 127 | a move whose marker rewrite (X3) failed closed its entry and left the source row `moving` without it (verify: corrupt), for recover to roll back without looking at the markers | fixed: the entry stays open, recover follows 14's X2 rules; engine test |
| F8 | fake / provider SDK, spec gap | 808, 1364 | a composite's `tags` step (put-style) replaces the whole tag set: tags another tool added are removed (03: never removed). The inline-tags path merges them; the composite step does not | fixed (decision of 12-18): the engine sends the keys it owned before (`Prior.owned_tags`, 05 § apply ◆ Tags); a put-style tag write reads the object's tags and sends them without the owned keys the program dropped, plus the wanted ones (buldoz-python `put_tags`); engine test (EN-53), provider SDK tests |
| F9 | engine (executor) | 549 | a create answer without its generated secret (a retry deduplicated by client token, an object found after a lost answer): the sink was skipped and the row left `live`, the secret lost for good | fixed: the row is `tainted` (as recover judges it); engine test |
| F10 | engine (planner) | 696 (4 steps) | an autonamed natural-key object deleted outside was recreated with the next generation's name, its row keeping the generation: the next replace picked that name again, `AlreadyExists` on its own object, plan after plan | fixed: a recreate keeps its generation (09); engine test |
| F11 | engine / spec gap | 1162, 1857, 3910 | a rename (alias move) of an object deleted outside: the marker rewrite fails `NotFound` at every apply (recover rolls the move back, the next plan moves again) | fixed (decision of 12-18): a same-stack alias whose source is observed absent is no move: `create` at the destination, `release` of the source (tombstone `vanished`; 14 § Source deleted outside ◆); planner and engine tests (MV-22) |
| F12 | engine (executor) | 2667 | a `retain_on_delete` object deleted outside, then removed from the program: its release (marker removal) failed `NotFound` at every apply | fixed: nothing to release, tombstone `vanished` (08 ◆); engine test |
| F13 | engine (recover) | 2640 | an update changing only a secret (write-only), killed before its call (C1): recover skipped what it cannot read back, closed the entry `done` and wrote the new HMAC as applied: empty plan, the old password for good | fixed: unless its LRO poll completed, such an entry is `abandoned` and the next plan sends the value (03 ◆); crash test |
| F14 | engine (executor) | 3068, 3135, 3229, 3316 | a create-then-tag composite whose create call's tag call was throttled: the retried create met `AlreadyExists` on its own unmarked object, failed apply after apply (object untracked, name taken) | fixed: an attempt failed retryably on such a type counts as lost, F4's proof applies (05 ◆); engine test |
| F15 | engine (executor) | 5267 | a type planned from the row's cached observation (no list API, `max_age` 10 min) whose update failed after a lost answer had changed it: every plan reused the stale etag, "changed during apply" at every apply until `max_age` | fixed: a failed update clears the row's `observed_at` (09 ◆); engine test |
| F16 | engine (planner) | 5209, 5727 | a CBD replace's old object was deleted after its dependent's *new* object only; the dependent, replaced too, kept its old object referencing it until its own delete: a serial executor (or a crash between) deleted it under that reference | fixed: the old object's delete also waits for the dependents' old-object deletes (03 ◆); planner test |
| F17 | engine (planner / executor) | 1 (parallel, intermittent) | a tainted row (replace) that also keeps a deposed object: the replace's delete and the deposed delete ran in parallel, both rewriting the row: `StoreConflict`, run aborted (then again in a calm cloud) | fixed: the deletes of one address are chained (08 ◆); planner test. The executor itself does not serialize two actions on one row: a per-address lock would make this class impossible |
| H1–H8 | harness | 9, 10, 59, 129, 234, 1238, 1503, 2287, 7584, 7632 | the simulation's own bugs, fixed: a group declared twice; the refused program of a `protected` step taken as the program; the protect check after the final phase lifted it; foreign tags followed by pid (a derived pid outlives its object); out-of-contract faults (`NotFound` on a delete, `AlreadyExists` on a tag step); a rename the engine refuses until its partial source is finished (14); a `protected` step leaving a transitive dependent of what it removes; a refusal expected for a protected resource whose create had failed (no row) | fixed |

## Next steps

- The executor does not serialize two actions writing one row (F17 was
  fixed in the planner): a per-address lock would remove the class.
- Coverage: S3 store variant, two stacks with moves between them, a racing
  second engine, `rebuild` after state loss (with the program and
  without), plan files applied late (stale plans), adoption, store keys,
  the plain-provider mode, the gcp codec profile.
- A nightly job: `BULDOZ_SIM_SEEDS=<a new range each night>` so the seed
  space keeps moving; failing seeds shrunk and filed.
