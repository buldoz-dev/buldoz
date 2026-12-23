# Performance: targets, baseline, hotspots (plan)

Buldoz must be fast. The measurement pass (branch `perf/bench`): a
benchmark harness (`bench/`), opt-in engine timings (`BULDOZ_PERF`), the
baseline of the Python prototype at `ac2a76f`, profiles of the slow
scenarios, and a ranked fix list. The engine-side fixes, their measured
gains and the CI guard are in [Results](#results-perffixes-engine) (branch
`perf/fixes-engine`); the library side (jsonschema-rs, fast JCS, registry
cache, provider exit) landed in buldoz-python#2.

## Targets (proposal)

| What | Target | Baseline (below) |
|---|---|---|
| `bdz --help` | < 50 ms | 235 ms |
| no-op plan, 1,000 resources | < 1 s | 2.64 s |
| no-op plan, 5,000 resources | < 3 s, linear in N | 11.6 s (×4.4 for ×5) |
| first apply | bounded by provider latency × DAG depth / concurrency; engine overhead < 10 % | engine-bound: 1,000 resources take 8.3 s with or without a 20 ms API latency; 5,000 take 266 s (quadratic) |

## Harness

`uv run python -m bench` (top-level `bench/`, not shipped, results under
`bench/results/`, ignored by git). `--help` lists the options.

- **Program** (`bench/program.py`): N resources of the fake registry, a mix
  repeating every 20: 9 `fake:Tagged` (provider-assigned id), 6 `fake:Named`
  wired to the previous Tagged's `id`, 1 `fake:Composite` (journaled
  sub-steps), 4 chained `fake:Named` (`Target` = the previous link's `arn`:
  DAG depth 5). Groups of 100, one export per 10 resources (at most 100).
  `-c bump=1` changes one `Size`: the "one change" scenarios.
- **Each repetition** starts a fresh fake cloud daemon and a fresh store and
  runs the real `bdz` (one subprocess per scenario): `synth` → `plan`
  (first) → `apply` (first) → `plan` (no-op, refresh auto) → `plan
  --refresh none` → `plan -c bump=1` → `apply -c bump=1` → `apply
  --destroy`; plus `bdz --help`.
- **Per run**: wall time; CPU and max RSS of the whole process tree
  (`wait4`); the engine's own split from `BULDOZ_PERF` (below). Median of
  `--repeat` (3) to `results.json` / `results.md`, raw runs to `runs.jsonl`;
  `--report DIR…` re-prints (and merges) earlier runs.
- **Variants**: `--store sqlite,s3` (S3 = VersityGW `buldoz-vgw` on
  127.0.0.1:19200; the harness initialises the store in test mode because
  VersityGW has no bucket default encryption); `--latency on` (the daemon
  answers every cloud call after 20 ms, lists after 50 ms:
  `control.latency`); `--rates declared|off` (below); `--workdir` (projects
  and SQLite stores on a real disk by default, so commits pay their fsync).
- **Provider rates.** The fake provider declares 50 mutations/s and 200
  reads/s (`Describe.concurrency`), which the executor honours (AIMD token
  buckets). With them a first apply of 1,000 resources takes ≥ 21 s whatever
  the engine does, so the default is `--rates off`: the harness sets
  `BULDOZ_FAKE_CONCURRENCY={"rates_per_second": {}}` (new, fake provider
  only; in-flight cap 32 kept).

### `BULDOZ_PERF` (`buldoz_engine/perf.py`)

`BULDOZ_PERF=<file> bdz …` writes, at exit, a JSON report: phases (`with
perf.phase("observe")`: wall time and count per name, nested phases allowed),
store calls (proxy over the opened store), provider RPCs (proxy over the
extension stub; `ObserveBatch` timed while its stream is read), counters,
`marks.main` (seconds from the engine's first import to `main()`), CPU and
max RSS of the engine and of its waited-for children. The variable is popped
from the environment when the module is imported, so the synth front-end and
the providers never see it.

Off (the default) it costs nothing that scales: `phase()` returns one shared
`nullcontext`, `wrap_store`/`wrap_stub` return their argument (no proxy on
the hot path), `count`/`mark` test one boolean; the module imports only
`atexit`, `contextlib`, `os`, `threading`, `time` (the CLI imports them
anyway). Phases wrap whole steps (provider start/stop, keys, synth,
validate_ir, resolve, events, observe, plan, plan hash/write, recover, apply,
rebuild discover/write), never a per-resource loop. Tests:
`packages/buldoz-engine/tests/test_perf.py`.

## Baseline

Laptop (32 threads, NVMe ext4 on LUKS), Python 3.13.5, commit `ac2a76f`,
SQLite store on disk, provider rates off, median of 3. Seconds.

| scenario | N=10 | 100 | 1,000 | 5,000 |
|---|---|---|---|---|
| `bdz --help` | 0.235 | | | |
| synth | 0.583 | 0.673 | 1.441 | 4.631 |
| plan (first) | 0.622 | 0.850 | 2.659 | 11.871 |
| apply (first) | 0.681 | 1.299 | 8.652 | 266.1 |
| plan, no-op (refresh auto) | 0.622 | 0.812 | 2.640 | 11.641 |
| plan, no-op (`--refresh none`) | 0.620 | 0.808 | 2.484 | 11.167 |
| plan, 1 change | 0.634 | 0.818 | 2.638 | 11.569 |
| apply, 1 change | 0.623 | 0.881 | 2.707 | 12.386 |
| destroy | 0.659 | 1.173 | 7.178 | 296.6 |

Split of the no-op plan (refresh auto), from `BULDOZ_PERF`:

| part | N=10 | 1,000 | 5,000 |
|---|---|---|---|
| interpreter start + imports until `main()` + exit | 0.22 | 0.22 | 0.22 |
| `provider.start` (launch + handshake + `Describe`) | 0.18 | 0.19 | 0.18 |
| `synth` (subprocess, program, RPC) | 0.08 | 0.91 | 4.15 |
| … of which `validate_ir` (engine side of `emit`) | 0.008 | 0.75 | 3.6 |
| `observe` | 0.01 | 0.12 | 0.56 |
| `plan` | 0.02 | 1.03 | 6.19 |
| … of which `validate_ir` again | 0.008 | 0.75 | 3.6 |
| … of which `_topo` | | 0.05 | 1.65 |
| `provider.stop` | 0.065 | 0.065 | 0.065 |

Variants (N=1,000 unless said, median of 3):

| variant | plan no-op | apply first | destroy |
|---|---|---|---|
| SQLite, disk (baseline) | 2.64 | 8.65 | 7.18 |
| SQLite, tmpfs (no fsync cost) | 2.58 | 7.55 | 6.69 |
| SQLite, API latency 20 ms / list 50 ms | 2.83 | 8.32 | 7.34 |
| SQLite, declared provider rates (50 mutations/s) | | 23.9 | 21.9 |
| S3 store (local VersityGW) | 2.96 | 57.1 | 74.7 |
| S3 store, N=100 | 1.14 | 5.01 | 5.62 |
| SQLite, declared rates, N=5,000 (1 run) | 11.5 | 279 | 311 |

What the numbers say:

- **Fixed cost ≈ 0.6 s** per command at N=10: 0.22 s Python start and
  imports, 0.18 s waiting for the provider process, 0.08 s synth, 0.065 s
  waiting for the provider to exit.
- **Plans are dominated by IR validation**: `validate_ir` runs twice per
  run (engine side of the synth `emit`, then again in `plan()`), 0.75 s each
  at 1,000 resources — 57 % of the no-op plan.
- **Plans grow faster than N** (×4.4 for ×5 from 1,000 to 5,000): the
  planner's topological sort is quadratic.
- **Applies are engine-bound, not API-bound**: a 20 ms API latency does not
  change the first apply of 1,000 resources (8.3 s vs 8.7 s): the engine
  process burns 8 CPU-seconds for 8.7 wall-seconds. 5,000 resources take
  266 s (×31 for ×5): quadratic, in the executor's scheduler. With the fake's
  declared rates the bound is 21 s for 1,000 (rate-limited, the engine hides
  under it), but 279 s for 5,000 where the rate limit alone needs 105 s.
- **The S3 store is 6–10× slower than SQLite** for writes, CPU-bound in the
  engine (50 CPU-s for a 57 s apply), and quadratic (each row write rewrites
  a whole shard).
- **Observe is cheap here** (3 types) but serial; with latency it is the only
  part of a plan that grows (0.12 → 0.27 s).
- **fsync** (`synchronous=FULL`, 4 commits per created resource) costs ≈ 1.1 s
  per 1,000 creates on this NVMe.
- Max RSS of the engine: 75 MB at N=10, ≈ 100 MB at 1,000, ≈ 240 MB at 5,000.

## Hotspots (profiles)

`py-spy record --threads` (on-CPU samples) of the engine process, cProfile
for call counts, `python -X importtime` for the start. Numbers are shares of
the engine's samples.

1. **IR validation with `jsonschema`** (`buldoz_core.ir.validate._shape`,
   called from `synth._emit` and `plan.plan`). No-op plan, 1,000 resources:
   65 % of the samples (`oneOf` branches building `ValidationError`s,
   `referencing` lookups); 5,000: 70 %. Same 1,000-resource IR, best of 3:
   `jsonschema` 713 ms, `fastjsonschema` 70 ms (compile 39 ms),
   **`jsonschema-rs` 1.0 ms** (`is_valid`; `iter_errors` 1.2 ms). The second
   call validates the dict the first one already validated.
2. **Executor scheduling is O(N²)** (`execute._run_dag`): after every
   finished action it rescans every action, and `action_id in
   running.values()` scans the running set for each pending one. First apply
   of 1,000 (rates off): `_run_dag` self time = 32 % of the samples; 5,000:
   **85 %** (line 455 alone: 28,318 of 34,766 samples).
3. **Store writes per created resource**: `append_journal`, `put_resource`
   (transitional), `put_resource` (final), `get_journal` (only to learn the
   entry's version), `update_journal` — 5 calls, 4 commits, each through the
   executor's global `_Serialized` RLock. SQLite: 5.4 s of store time per
   1,000 creates (≈ 1.1 ms per write, ≈ 0.27 ms of it fsync), serialized.
   S3: 15.8 ms per `put_resource` at 1,000 rows, 25 ms during destroy.
4. **S3 store rewrites a whole shard per row write** (`S3Store.put_resource`
   → `_update(shard)`): LIST + GET + `deepcopy` + JCS + PUT of a document
   holding N/16 rows. Per-write cost grows with N: `put_resource` 6.9 ms at
   100 rows, 15.8 ms at 1,000 (9.4 → 25.1 ms during destroy); apply
   100 → 1,000 = ×11, destroy ×13; engine CPU 50 s of a 57 s apply.
5. **Planner topological sort is O(N² log N)** (`plan._topo`: `sorted(remaining)`
   and list membership per popped node): 54 ms at 1,000, 1.65 s at 5,000
   (15 % of the 5,000 no-op plan).

Smaller ones:

6. **Start**: `bdz --help` = 14 ms interpreter + 157 ms imports + ≈ 31 ms
   teardown + argparse. `cli` imports `config` → `observe` → `backend` →
   `grpc` (28 ms), `buldoz_plugin` (26 ms); `buldoz_engine/__init__` →
   `lock` → `jsonschema` (41 ms); `cryptography.x509` (19 ms). Nothing of it
   is needed for `--help`.
7. **Provider lifecycle**: 0.18 s waiting for the provider's handshake (its
   own Python imports), before synth starts; 0.065 s waiting for it to exit
   (`PluginClient.shutdown` → `process.wait`). Both on the critical path of
   every command.
8. **Observe is serial**: one `ObserveBatch` per (backend, type), one after
   the other, although the RPC takes a list of requests. The fake's
   `control.inflight` peak for `list` is 1. With 30 AWS types at ~300 ms a
   list page this would be ~9 s per plan. The `by_ids` path also has O(M²)
   bits (`identifier not in ids` on a list, a linear `next(...)` per
   observation, absent × missing loop) that only show when many rows miss
   the owner list (after a rebuild, `--refresh full`).
9. **Identify before every create**, even for provider-assigned identities
   (`fake:Tagged`, VPC-like) where 05 § identify can only answer
   `unknown_until_create`: 1,000 of the 2,057 RPCs of the first apply.
10. **JCS** (`buldoz_core.jcs`, pure Python): 40 ms for the 1,000-resource IR
    where `json.dumps(sort_keys=True)` takes 2.6 ms; every hash, row write
    and S3 generation goes through it (4–5 % of a plan).
11. **Registry entries are verified per process** (JCS hash + `jsonschema`
    validation on first access, in the engine and again in the synth
    subprocess): with the AWS bundle (1,698 types, 33 MB), 2–17 ms per
    common type, 1.4 s for `AWS::QuickSight::Dashboard` (5.8 MB);
    `Bundle.open` 36 ms (JCS of the index).
12. **Executor workers** = min(16, max_inflight): the fake declares 32. Not
    visible today (the engine is CPU-bound) but caps throughput once it is
    not.

Not hotspots: `resolve` (29 ms at 1,000, called twice), `plan.hash`
(84 ms at 1,000), registry open with the fake bundle (< 1 ms), the synth
front-end itself (≈ 0.16 s at 1,000, ≈ 0.5 s at 5,000), lock file, keys.

## Fix list (ranked by gain × effort)

| # | Fix | Where | Gain (measured/estimated) | Effort | Python or Rust |
|---|---|---|---|---|---|
| 1 | Validate the IR once per run (plan trusts the `emit`-validated dict; keep it for plan files and `run` without synth) | engine `plan.py`, `run.py` | −0.75 s at 1k, −3.6 s at 5k (−28 % / −31 % of a no-op plan) | XS | Python |
| 2 | Kahn scheduler in `_run_dag`: dependents map, remaining-deps counters, ready queue; `running` as a set | engine `execute.py` | apply 5k: −85 % of CPU (266 s → est. 40 s); 1k: −30 % | S | Python |
| 3 | IR shape check with a compiled validator (`jsonschema-rs`, the Rust crate the Rust engine will use) — fall back to `jsonschema` only to word the diagnostics of an invalid IR | core `ir/validate.py` (moving to buldoz-python) | −0.75 s at 1k, −3.6 s at 5k (713 ms → 1 ms per call) | S | Python (new wheel dependency) |
| 4 | `_topo` with a heap (same order: smallest ready address first) | engine `plan.py` | −1.6 s at 5k; makes plans linear | XS | Python |
| 5 | Start providers concurrently with synth (synth only needs them at its first `known`/inventory RPC); don't wait for the provider to exit (Shutdown, then reap in the background or at exit) | engine `run.py`, `backend.py`; plugin `goplugin.shutdown` | −0.14 s (N=10: synth is short, the stop wait goes) to −0.25 s per command (≈ 25 % of a small plan) | S–M | Python |
| 6 | Lazy imports: `cli` imports subsystems inside the commands; `buldoz_engine/__init__` via PEP 562 | engine | `--help` 235 → est. ~40 ms; other commands keep ~100 ms (grpc, protobuf, cryptography) | S | Python (Rust: ~2 ms) |
| 7 | Fewer store round trips per write: keep the journal entry version (no `get_journal`), and a batched write (journal + row in one transaction, store API `write_many`); drop the executor-wide `_Serialized` lock for stores that are thread-safe | engine `execute.py`, store API (04), SQLite, S3 | apply −30 to −40 % on SQLite (est.), more on S3 | M (spec 04 + both stores) | Python |
| 8 | S3 store: shard count that grows with the row count (or one object per row + manifest), remember the latest generation written per prefix (PUT n+1 directly, re-list only on 412), no `deepcopy` of the whole shard | store `s3.py`, spec 04 § S3 layout | removes the O(N²); apply 1k 57 s → est. < 15 s locally; matters most on real S3 latency | M–L | Python |
| 9 | Observe all (backend, type) requests in one `ObserveBatch` (or a pool under `max_inflight`); dicts instead of list scans in the `by_ids` path | engine `observe.py` | small on the fake (0.27 → ~0.1 s with latency); ~9 s → <1 s for 30 AWS types | S | Python |
| 10 | Skip `identify(plan)` when the entry's identity is `assigned: provider`; better: the planner already computes derived pids (EN-03) and could put `pid_expected` in the action | engine `execute.py` (`_pid_expected`) | −1 RPC per create of provider-assigned types (half the RPCs here) | XS–S | Python |
| 11 | JCS fast path: `json.dumps(sort_keys=True, ensure_ascii=False, separators=…)` when keys are BMP and numbers are ints, pure-Python fallback otherwise; RFC 8785 vectors stay the test | core `jcs.py` | 40 → ~3 ms per 1k IR; −4 % plan, more on S3 writes | S | Python |
| 12 | Registry entries: validate with `jsonschema-rs` (3), or cache verified entry hashes (content-addressed) | core `registry.py` | −2–17 ms per type per process (AWS); −1.4 s for the largest | S | Python |
| 13 | Executor workers = the declared `max_inflight` (32), not min(16, …) | engine `execute.py` | only once 2 and 7 are in: 2× throughput against a slow API | XS | Python |

Expected after 1–6 (Python only, from the splits above): no-op plan ≈ 0.9 s
at 1,000 and ≈ 2.7 s at 5,000, linear; `--help` ≈ 40 ms. After 2 and 7, a first apply of 1,000
is still CPU-bound at roughly 2–3 ms of engine CPU per resource (gRPC
marshalling, JSON, JCS, SQLite, all under the GIL): ≈ 3 s, against an API
bound of ≈ 1.3 s (2,057 calls × 20 ms / 32 in flight) — the "< 10 % engine
overhead" target is out of reach for the Python engine at high concurrency.

**Rust engine.** What only the rewrite fixes: the GIL (one core for the
executor's 16 threads: apply CPU ≈ wall), per-resource constant costs in
the planner and executor (diff, resolve, JCS, protobuf/JSON conversion: ~1.5
s left at 5,000 after the fixes above), process start (~2 ms instead of
~200 ms) and import of heavy modules. Everything ranked above is worth doing
in Python first: the hotspots are algorithmic (quadratic loops, double work,
interpreted validation), the Rust engine would inherit the same design
mistakes (shard rewrites, serial observe, five store calls per create) if
they stay in the specs.

## Results (`perf/fixes-engine`)

Same harness and laptop, SQLite on disk, rates off, seconds. The baseline
is `main` (`0ca3bbd`) re-measured the same day, because other jobs loaded the
machine (load 8–13) during all these runs: absolute numbers are 5–10 %
noisy, N=5,000 rows other than the last are one run.

| step | `--help` | 1k plan no-op | 1k apply first | 1k destroy | 5k plan no-op | 5k apply first | 5k destroy |
|---|---|---|---|---|---|---|---|
| `main` `0ca3bbd` | 0.230 | 2.689 | 9.650 | 7.990 | 11.68 | 268.8 | 369.7 |
| fixes 1, 2, 4, 13, 10 (`9400919`) | | 2.496 | 6.198 | 8.185 | 7.0 | 61.4 | 30.1 |
| + 9 and buldoz-python#2 (3, 11, 12, provider exit) (`c226a01`) | 0.259 | 0.850 | 3.533 | 3.126 | 2.41 | 20.9 | 25.4 |
| + 6, 5, 7 (`e96c7b2`) | 0.052 | 0.785 | 2.973 | 2.344 | 2.50 | 19.38 | 18.39 |
| + linear delete wiring, completion queue (`62b3146`, median of 3) | 0.052 | **0.712** | **2.220** | **1.675** | **2.21** | **9.99** | **7.49** |

Gains: no-op plan ×3.8 at 1k, ×5.3 at 5k; first apply ×4.3 at 1k, ×27 at
5k; destroy ×4.8 at 1k, ×49 at 5k; `--help` ×4.4. 1k → 5k is now ×3.1 (plan),
×4.5 (apply), ×4.5 (destroy): linear. Targets met: `--help` < 50 ms (52 ms
with the harness's process accounting, 40 ms import time), no-op plan < 1 s
at 1k and < 3 s at 5k.

What each fix did (numbers of the fix list above):

| # | commit | what | measured |
|---|---|---|---|
| 1 | `edf7fb9` | `plan()` trusts the IR `emit` validated (`ir_validated`); plan files, destroy and `run` without synth still validate | `validate_ir` 2 → 1 per run (−0.75 s at 1k with the old validator) |
| 2 | `40f3ec5` | `_run_dag`: dependents map, waiting-deps counters, ready set in plan order | apply 5k 269 → 61 s (with 1, 4, 13, 10) |
| 4 | `0779013` | heap `_topo`, same order (checked against the old one on 400 random graphs) | plan phase 5k 6.2 → 0.9 s |
| 13 | `a68aef0` | executor workers = sum of the declared `max_inflight` (cap 256) | 32 workers for the fake (was 16) |
| 10 | `9400919` | no plan-mode `identify` for `identity.assigned: provider` (05 § identify: such types can only answer `unknown_until_create`; the sentence is now explicit) | Identify RPCs of a 1k first apply 2,057 → 1,607 |
| 9 | `927e8bd` | observe: one task per (backend, type) on a thread pool, at most `max_inflight` per backend kind (plain: 1), results merged in sorted group order; dicts in the `by_ids` path | identical output; with 30 types at 300 ms a page: ≈ 9 s → ≈ 0.3 s (not measurable on the fake's 3 types) |
| — | `c226a01` | `BULDOZ_PYTHON_REV` → buldoz-python#2; plan file, lock and registry build use `buldoz_core.schema` validators; `close()` does not wait for executor threads | 1k plan no-op 2.50 → 0.85 s |
| 6 | `bf0ebc9` | lazy imports (`cli`, PEP 562 `buldoz_engine/__init__`), `bdz --version` | `--help` 0.259 → 0.052 s |
| 5 | `f0a02fc` | providers start in a background thread while synth runs; the run waits for them after synth | −0.06 to −0.08 s per command (synth overlaps `provider.start`) |
| 7 | `e96c7b2` | executor keeps journal entry versions (no `get_journal`); thread-safe stores without the executor-wide lock; SQLite group commit (04 § SQLite layout ◆); S3 per-chain locks, no `deepcopy` | store calls per create 5 → 4 (≈ 4.2 with composites), commits shared; 1k apply 3.53 → 2.52 s, destroy 3.13 → 2.03 s |
| — | `83b4c2d` | `_wire_dag`: dep → rows index instead of a rows scan per removed row; executor completions through a queue (`add_done_callback`) instead of `concurrent.futures.wait` | 5k apply 19.4 → 10.0 s, destroy 18.4 → 7.5 s |
| 8 | `62b3146` | S3: the latest body per chain is remembered; the GET is skipped when the LIST names that key | S3 1k apply 45 → 27.5 s with 7 (below) |

S3 store (VersityGW): see [S3 store](#s3-store-the-quadratic-shard-rewrite-delta-generations-implemented).

Left after these fixes:

- **First apply and destroy are CPU-bound under the GIL**: 5k apply = 10 s
  wall for 11.5 s of engine CPU, ≈ 2 ms per resource (gRPC/protobuf
  conversion, JSON, JCS, SQLite, thread hand-offs). With a 20 ms API latency
  at 32 in flight the API bound is ≈ 1 s per 1,000 creates (1,607 calls): the
  "< 10 % engine overhead" target needs the Rust engine.
- **No-op plan 5k (2.2 s)**: plan 0.80 s (diff, resolve, hash: per-resource
  constants), observe 0.49 s (decoding 5,000 observations), synth 0.44 s
  (the front-end subprocess), fixed ≈ 0.27 s (start, provider start).
- **Provider start ≈ 0.19 s** is now hidden behind synth only when synth is
  longer; for small projects it is the largest fixed cost (the provider's
  own Python imports). **(12-23, 20 FN5)** Not under `--locked`: a strict
  run starts its providers only after synth passed the lock check, so its
  provider start is no longer overlapped (a CI plan pays it after synth);
  normal runs keep item 5's overlap.
- **S3 writes** were O(shard) per write: delta generations since 12-22 (below).

## CI perf guard

`conformance/perf/test_perf_guard.py`, marker `perf`, excluded from the
default run (`addopts = -m 'not perf'`), CI job `perf`: `uv run pytest -m
perf conformance/perf`, serially, alone on its runner. It runs the bench
lifecycle (`apply`, no-op `plan`, `apply --destroy`) at N=100 and N=1,000
on SQLite, rates off (≈ 7 s locally), and checks:

- **Exact counts** from `BULDOZ_PERF` (machine independent): one
  `validate_ir` per run; no `get_journal` in apply; `append_journal` =
  `update_journal` = N + N/20 (composite sub-steps), `put_resource` = 2N +
  N/20; `Apply` RPCs = N + N/20, `Identify` = N − 9N/20; `ObserveBatch` ≤ 6
  per apply, = 3 per no-op plan; a plan writes nothing and lists rows once.
- **Scaling** (catches O(N²)): engine phase time at N=1,000 / N=100 ≤ 18
  (apply), 15 (plan, observe); linear is 10, measured 10.7 / 6.8 / 5.1; the
  old scheduler gave 19.7.
- **Budgets** (generous, a slow runner passes, the old orders of magnitude
  do not): `--help` 0.25 s, N=1,000 plan 5 s, apply 15 s, destroy 15 s.
- `bdz --version`, and that `bdz --help` imports none of grpc,
  cryptography, jsonschema, the stores or the provider client
  (`packages/buldoz-engine/tests/test_perf.py`, default run).

Not done: the job does not post `results.md` on pull requests.

## Parallel test suite

pytest-xdist, `--dist loadgroup`. The suite was already isolated: every
fake cloud daemon and provider binds its own Unix socket in a temp dir,
stores and projects live in `tmp_path`, S3 tests use a fresh prefix per test
in the shared bucket, and the environment is patched with `monkeypatch`.
One timing test (RB-11, list latency against a capped rebuild) raced under
load; its latency is now 10 ms. The crash suite (lease TTL 1.5 s) passes in
parallel too.

| run (32 threads, load ≈ 8 from other jobs) | serial | `-n 4` | `-n auto` |
|---|---|---|---|
| main suite (`--ignore=conformance/crash`), S3 on | 556 s | 153 s | 50 s |
| crash suite | 463 s | 119 s | 29 s |

CI (`ubuntu-latest`, 4 vCPU): `-n 4` for both jobs, so ≈ 4× faster than
serial (est. ≈ 3–4 min per job instead of ≈ 10–12). The perf guard is its own
serial job.

## S3 store: the quadratic shard rewrite (delta generations, implemented)

Measured (VersityGW, 1 run each, same day):

| S3 store | 100 plan no-op | 100 apply | 100 destroy | 1k plan no-op | 1k apply | 1k destroy |
|---|---|---|---|---|---|---|
| `main` `0ca3bbd` | 0.962 | 4.520 | 5.087 | 1.347 | 45.1 | 50.2 |
| `62b3146` | 0.679 | 3.129 | 3.587 | 1.012 | 27.5 | 30.3 |
| `main` `695b0b7`, median of 3 (12-23) | 0.844 | 3.875 | 3.998 | 1.185 | 36.4 | 42.1 |
| delta generations, K=8, median of 3 (12-23, right before) | 0.815 | 3.660 | 3.745 | 1.259 | 24.8 | 23.6 |

The two 12-23 rows ran back to back on a laptop shared with other work
(load 5–8), so compare them with each other only. A quieter pair, on an
earlier revision of this branch (without the row slicing below): `main`
0.878 / 3.319 / 3.402 / 1.031 / 31.1 / 32.5 against 0.956 / 3.504 / 3.449 /
1.315 / 23.5 / 22.3; interleaved A/B runs gave the same picture (1k apply
42.9 → 29.1 s, destroy 43.4 → 28.8 s). 5k, one run each: apply 239 s →
121–145 s, destroy 284 s → 111–140 s, no-op plan 2.8 s → 3.3–3.5 s.

The apply was CPU-bound in the engine (31 s of CPU for 27.5 s): parsing and
canonicalising a shard of N/16 rows per row write. A row write was LIST +
GET + PUT of a shard holding N/16 rows, so a first apply cost O(N²/16)
bytes; `62b3146` only removed the GET when this process wrote the latest
generation. Options that were weighed, in order of preference:

1. **Delta generations** — ◆ **implemented (decided 2026-12-22)**, spec 04
   [§ Delta generations](../specs/m0/04-state-store.md#delta-generations),
   S3 `layout_version` 2 (its own version, apart from `state_version`:
   decided 12-23): a generation is either a full snapshot or a delta
   (the rows it changes + the floors it checked), naming its base
   generation; readers fold the deltas since the last snapshot (a process
   keeps the folded state of each shard), a writer compacts into a snapshot
   every K deltas or B bytes. Floors stay in the shard (the fence check stays
   atomic with the row write: a delta is only created at `n + 1` after the
   writer read `n`).
2. **Shards that grow with the row count** (split a shard into two when it
   passes R rows, recorded in `meta`): O(R) per write, but a split is a
   multi-object step that needs its own crash protocol.
3. One object per row + a manifest: the fence check is no longer atomic
   with the row write; rejected.

What the implementation does beyond the proposal, and why (`s3.py`):

- **The compaction is the write itself**: the writer of `n + 1` writes a
  snapshot (its change included) instead of a delta. One PUT, so no crash
  point between a delta and its compaction.
- **Compaction at `release`** (◆ kept, decided 12-23): a writer releasing its lease tops each shard
  it left deltas in with a snapshot (no row change, best effort), so the
  plan after an apply reads one generation a shard, as before. Without it
  the no-op plan after a 1k apply cost +0.23 s (K=4) or +0.43 s (K=8) on
  `main`'s 1.12 s: up to K + 1 GETs a shard.
- **Snapshots are assembled from bytes**: the folded state keeps each row's
  canonical (JCS) bytes, so a snapshot is a concatenation in UTF-16 key
  order, not a re-encoding of the shard. A fetched generation is not
  re-encoded either: each row is the slice of the body that holds it
  (generations are written canonical), so a cold read pays one parse, and
  the kept state is bytes the garbage collector does not walk. Readers
  decode their own copy.
- **Short LISTs**: a process that holds the folded state of a shard lists
  only the keys after it (`StartAfter`), usually none or one. A full LIST,
  and GC, only happen after a snapshot, and the old generations go in one
  `DeleteObjects` call. Before, every row write listed the whole chain —
  with the 10-second GC rule, ≈ 30–100 keys at a busy shard, whose
  XML/date parsing in botocore was by then the largest cost of a write.
- **Requests per row write**: ≈ 2.2 (short LIST + PUT, a full LIST +
  DeleteObjects every K + 1 writes), was ≈ 3 (LIST + PUT + DELETE, plus a
  GET when another process wrote last).

**Choosing K and B.** Write cost: one O(row) PUT, plus an O(shard) snapshot
every K + 1 writes. Cold read of a shard left with deltas (a writer that
died, or one still writing): up to K + 1 GETs instead of 1. Measured with
`S3Store` alone (one process creating rows of ≈ 1 KB in turn, then a fresh
process listing them, no release): 1,000 writes 19.6 s (`main`) → K=2
12.5 s, K=4 10.6 s, K=8 9.3 s, K=16 8.6 s, and a cold `list_resources`
0.13 s (`main`) → 0.16 / 0.21 / 0.28 / 0.33 s; 4,000 writes 43.7 s (K=4),
36.5 s (K=8), 33.5 s (K=16), constant per write. With the compaction at
`release` the bench's plans no longer depend on K (1k no-op plan 1.31 s at
K=4 and K=8, one run each), its applies a little (1k: 24.5 s at K=4, 23.5 s
at K=8): **K = 8** (`settings.snapshot_every`). **B = 256 KiB**
(`settings.snapshot_bytes`) only matters for large rows (a delta is one
row: 8 rows of 32 KB). Both are per-store layout settings (`bdz state
copy` keeps the target's); on real S3, where bytes cost more than
requests, K = 16 may be worth measuring.

What is left (py-spy, BULDOZ_PERF of the 1k apply):

- **The S3 apply is now bound by the number of requests**, ≈ 10,000 for
  1,000 resources: the row writes ≈ 4,400, the journal ≈ 5,300
  (`append_journal` = LIST + PUT, `update_journal` = 2 LISTs + PUT, the run
  checked at each), the rest ≈ 400. Fewer round trips per write is fix 7
  (batched writes), not the layout. ◆ **Follow-up (12-23)**: batching the
  journal writes (journal + row in one request where the store allows, or
  one journal object per batch) is the next S3 bottleneck; not started.
- **VersityGW answers `Connection: close`**: every request of the local
  numbers pays a TCP connect (about half the engine samples of the 1k apply
  are in `connect`), for `main` as for this branch. Real S3 keeps connections
  alive, so these numbers overstate the cost per request — and the cold
  read's extra GETs.
- **Linear now**: 1k → 5k apply ×5–6 (was ×7.7), destroy ×5–6 (was ×8.7).
- **The no-op plan pays ≈ +0.03–0.3 s at 1k** (store time of
  `list_resources` 0.17–0.18 → 0.24 s, the rest is noise between runs). Not
  the fold — after the compaction at `release` a shard is one GET — but the
  chain's length: GC keeps every generation younger than 10 s, and a faster
  apply leaves more of them (≈ 980 keys against ≈ 710 at 1k), all in the
  cold LIST until the next snapshot on that shard collects them (GC runs
  on writes only). Spec 04's 10-second rule is the knob, not K.

Not safe: remembering the latest generation number to skip the LIST
(another writer's generation is invisible without it, and see below). The
short LIST above still lists: it only skips the keys this process already
folded. ◆ **Open item (12-23)**: skipping the LIST stays unsafe unless it is
shown that the 10-second GC rule makes it so (a writer that PUTs `n + 1`
blind can only land behind if `n + 1` was collected, which that rule
delays but does not by itself rule out for a writer whose state is older
than 10 s). Not done until that is argued in spec 04.

**Finding: a stale writer can lose a write after GC.** `_collect` deletes
generations older than `newest − history_generations` (16). A writer that
LISTed `n` and stalls while others write `n+1 … n+17` sees its `PUT n+1
If-None-Match: *` succeed (that key was deleted), and its write is silently
behind the latest generation. Needs ≥ 16 writes to one shard during one
stall, so unlikely, but not impossible on a busy stack (several runs on
subtrees of one stack share its shards). Fixed (2026-12-18, spec 04 § S3
layout ◆): GC waits until the next generation is 10 s old, and a write
slower than that checks after its PUT that it did not land behind.

## Running it

```sh
uv run python -m bench --sizes 10,100,1000 --repeat 3                 # baseline
uv run python -m bench --sizes 100,1000 --latency on                  # API latency
uv run python -m bench --sizes 1000 --rates declared                  # provider rate limits
uv run python -m bench --sizes 100,1000 --store s3                    # VersityGW on 127.0.0.1:19200 (BULDOZ_BENCH_S3_ENDPOINT)
uv run python -m bench --report bench/results/sqlite bench/results/s3 # print/merge tables
BULDOZ_PERF=/tmp/perf.json bdz plan                                   # one run, any project
uv run pytest -m perf conformance/perf                                # CI perf guard
```

Profiles: `py-spy record --threads -r 200 --format raw -o out.raw --
.venv/bin/python .venv/bin/bdz plan` in a project left by `--keep`.
