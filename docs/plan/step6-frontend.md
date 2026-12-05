# Step 6 — front-end and synth (plan)

Build-order step 6 ([build-order.md](build-order.md)), the last of M0.
Specs: [06 synth RPC](../specs/m0/06-synth-rpc.md), [12 front-end](../specs/m0/12-frontend.md),
[01 IR](../specs/m0/01-ir.md).

## Packages

| Package | Import | Runs where | Contents |
|---|---|---|---|
| `buldoz-engine` | `buldoz_engine` | engine process | synth host (spawn, sandbox setup, RPC server side), lock file, resolver interface; later planner/executor/CLI |
| `buldoz-frontend` | `buldoz` (user-facing, 12 § B2) | inside the synth subprocess | runtime (fd 3 RPC client, sandbox audit hook, entry runner, `emit`); 6b/6c add the Pulumi-style API |

## The synth channel (06, made concrete)

- The engine creates a `socketpair`, passes one end as **fd 3** (`pass_fds`)
  and runs `python -I -m buldoz.synth <entry>` with a scrubbed environment
  (`BULDOZ_*`, `LANG`/`LC_*`, `PATH`, `PYTHONHASHSEED=0`, plus
  `BULDOZ_SYNTH_TMP` = a fresh temp dir, the only writable place).
- Framing: 4-byte big-endian length + UTF-8 JSON, the same as store-rpc.
  Only the synth side sends requests; the engine answers each in order.
- Engine side, in `buldoz_engine.synth`: `run_synth(entry, *, hello,
  resolver, lock, mode, timeout) -> SynthResult(ir, ir_hash, lock_hash,
  consumed_keys, diagnostics, logs)`. Every lookup-like method goes through
  a **`Resolver`** protocol (`lookup`, `inventory`, `data`, `stack_read`,
  `known`, `secret_exists`), so tests (and later the planner) plug in their
  own; real providers come with the engine steps.
- Lock file, in `buldoz_engine.lock`: load/validate (`lock.schema.json`),
  key derivation `sha256(JCS([kind, backend|null, args, source_hash|null]))`,
  resolve mode (miss → resolver, write entry) vs strict (`LockMiss`),
  `lock_hash` over consumed entries (`{key: value}`), deterministic write
  (JCS, sorted), prune report.
- `emit` is validated with `buldoz_core.ir.validate_ir`; diagnostics come
  back as an `InvalidIR` error to the program, which exits non-zero.

## Sub-steps

| # | Scope | Closes |
|---|---|---|
| 6a | engine synth host + lock file + resolver interface; front-end runtime: RPC client, sandbox, runner, raw `emit` | SY-01…SY-10 (with hand-built IR in test programs) |
| 6b | Pulumi-style core: resources from the registry bundle, `ResourceOptions`, `Output`, tokens, `Config`, `export`, addresses, origin | FE-01…12, FE-17…20 |
| 6c | `apply` (traced / known), autonaming IR, components, `StackReference`, `Config.require_secret` | FE-13…16, FE-21 (with the planner, step 7) |

## Status

- **6a done (2026-12-05)**: `buldoz-engine` (synth host, lock file,
  `Resolver`, data-source worker) and `buldoz-frontend` runtime
  (`buldoz.synth`: fd RPC client, sandbox, runner). SY-01…10 pass.
- Found: `python -I` ignores `PYTHONHASHSEED` → launch with `-P -s` (06
  updated); `lookup`/`inventory`/`data` answers carry `lock_key`, and the
  engine cross-checks the emitted `lock_hash`, `stack_reads` and
  `known_reads` against what it answered. Test programs compute those
  fields by hand today; the 6b API must do it automatically.
- **6b done (2026-12-05)**: Pulumi-style API in `buldoz` — `Output`
  (tokens, interp, lifting, `concat`/`format`/`json_dumps`/`secret`/`unsecret`),
  `ResourceOptions`/`CustomTimeouts`/`Alias` → IR, `Config`, `get_stack`,
  `get_project`, `export`, `secret_ref`, `cel`, `nonsensitive`, `lookup`,
  providers with default provider `<ns>.default`, resource classes from the
  bundle in `hello.registries` under `buldoz.providers.<ns>`, validation at
  construction, origins, automatic emit at program end, `buldoz.testing`.
  FE-01…12, FE-17, FE-18, FE-20 pass. Spec edits: 06 `hello.registries`;
  12 § B2 module path, § B8 auto-emit / `Output.secret`, § B10 `testing.synth`.
- Seams for 6c: `Output.apply` / `Output.all` on unknowns raise
  `NotImplementedError` (A4); autoname-capable properties may be omitted but
  no `autoname` value is emitted yet; `ResourceOptions(parent=…)` reads
  `parent._address_prefix` (set by `ComponentResource`); `program().stack_reads`
  / `known_reads` are emitted when filled (`StackReference`, `known` RPC);
  `testing.synth(known=…)` already answers `known`.
- **6c done (2026-12-05)**: `Output.apply` / `Output.all` (known at plan →
  real call, `known` RPC answers recorded in `known_reads`; else traced, every
  unknown input must reach the result intact), autoname values emitted for
  omitted naming properties, `ComponentResource` / `group` with provider
  propagation and `origin.components`, `StackReference` (`get_output`,
  `get_output_details`, `resource`) recording `stack_reads`.
- **Closes only with the planner (step 7):** FE-15 (plan error when a
  `known_reads` value changes in the same plan), FE-16's engine half
  (resolving autonames from store/stack/address/generation, CBD with a new
  generation, moves keep the name), FE-21 (default replacement order and the
  CBD + literal natural key error). The `known` answers come from
  `StaticResolver` until then.
