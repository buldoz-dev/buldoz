# 06 — Synth ↔ engine RPC

Synth runs the user's program (Python, or TypeScript/JavaScript under Deno,
[12 § A1](12-frontend.md#a1-runtimes)) in a **subprocess** and returns an IR.
The only way out of the subprocess is one RPC channel to the engine. Every
answer the program can get from the outside world goes through it, which is
what makes synth deterministic given the lock file.

## Process model

```
engine ──spawn──► synth (python -P -s -m buldoz.synth <entry>)
   ▲                 │  audit hook installed before user code is imported
   └── socketpair ───┘  framed JSON messages, both directions
```

- **Launch with `-P -s`, not `-I`**: `-I` implies `-E`, which ignores
  `PYTHONHASHSEED`, so `set`/`dict` ordering would not be deterministic
  (found in step 6a). The runtime re-execs itself once with `-P -s` if it
  finds hash randomization on.
- The channel is an inherited socketpair; its fd is named by
  `BULDOZ_SYNTH_FD` (fd 3 if unset). No other fd is writable except
  stdout/stderr (captured as logs).
- Environment is scrubbed to an allowlist (`BULDOZ_*`, locale, `PATH`),
  plus `PYTHONHASHSEED=0` and `BULDOZ_SYNTH_TMP` (the per-run temp dir,
  the only writable place; ◆ removed when the synth ends, kept with
  `BULDOZ_SYNTH_KEEP_TMP=1` in the engine's environment for debugging —
  review of 12-18, DX audit E7: every run left its directory behind); no other `PYTHON*` variable. User configuration
  reaches the program through the `hello` message, not env vars.
- Exit: the program ends by sending `emit` with the IR; exit code 0 without
  `emit` is an error (`NoEmit`); an uncaught exception is logged and exits 1
  (`ProgramFailed`). Timeouts: wall-clock limit (default 120 s, `Timeout`).
- Implementation: engine side `packages/buldoz-engine` (`synth.py`),
  program side buldoz-python's `packages/buldoz-frontend` (`buldoz.synth`).

## Process model, Deno

For an entry ending in `.ts`, `.mts`, `.js` or `.mjs` (`[project] runtime =
"deno"`, [13](13-cli-config.md)) ◆:

```
engine ──spawn──► deno run <flags> --preload @buldoz-dev/buldoz/synth <entry>
   ▲   pipe /dev/fd/<in>  ──►│  the preloaded runtime sends hello, then the
   └── pipe /dev/fd/<out> ◄──┘  entry runs as the main module
```

- **Channel: two inherited pipes**, not the socketpair: Deno has no API that
  opens a file descriptor by number, and opening `/dev/fd/<n>` of a socket
  fails (`ENXIO` on Linux). The engine passes the program's ends of two pipes
  and names them `BULDOZ_SYNTH_IN` (engine → program) and
  `BULDOZ_SYNTH_OUT` (program → engine) as `/dev/fd/<n>` paths; the runtime
  opens them synchronously (the API stays synchronous, as in Python).
  Framing and methods are unchanged. A test host may pass FIFOs.
- **Flags** (the sandbox):
  `--quiet --no-prompt --cached-only --no-lock --seed=1 --deny-net --deny-run
  --deny-ffi --deny-sys --allow-read=<root>,<tmp>,<registry bundle dirs>,/dev/fd/<in>
  --allow-write=<tmp>,/dev/fd/<out>
  --allow-env=BULDOZ_SYNTH_IN,BULDOZ_SYNTH_OUT,BULDOZ_SYNTH_TMP,BULDOZ_SYNTH_TRACEBACK`.
  Reads of the program root (templates, the sources hash) and of the bundles
  the engine verified; nothing else. The entry and its static imports are
  Deno's main module graph, which Deno loads without a read permission (a
  dynamic `import()` outside the root is refused). `--cached-only`: the
  program's dependencies come from `DENO_DIR` and are never downloaded during
  synth (◆ the lock file of 06 pins answers, not code; `deno install` or `deno
  cache` belongs before synth). `--no-lock`: synth never writes `deno.lock`
  into the project. A path with a comma cannot be expressed in Deno's
  permission lists: refused (`InvalidArgs`).
- **Executable**: `BULDOZ_DENO` in the engine's environment, else `deno` on
  `PATH`; missing → `RuntimeNotFound`. The program's `deno.json` maps
  `@buldoz-dev/buldoz` and `@buldoz-dev/buldoz/synth` to the front-end.
- **Environment**: `LANG`, `LC_*`, `PATH`, `DENO_DIR` (the engine's, else
  Deno's default cache directory), `DENO_NO_UPDATE_CHECK=1`, `NO_COLOR=1`,
  `BULDOZ_SYNTH_TMP` and the two channel paths; cwd = the program root.
- **End**: the IR is emitted when the event loop is empty (`beforeunload`,
  after any top-level `await`); an uncaught error (an `unhandledrejection` for
  module code) is logged with its code and exits 1. A program Deno cannot
  load (syntax error, missing module) exits 1 before the runtime runs: no
  `hello`, Deno's message on stderr (`ProgramFailed`).
- Implementation: engine side `synth.py` (`deno_flags`, `_deno_launch`),
  program side buldoz-javascript's `src/synth.ts`.

## Framing

4-byte big-endian length + UTF-8 JSON. Request/response correlated by `id`;
the synth side is synchronous (one outstanding request), the engine may
answer out of order in the future but M0 doesn't need it.

```jsonc
{ "id": 7, "method": "lookup", "params": {…} }
{ "id": 7, "result": {…} }
{ "id": 7, "error": { "code": "LockMiss", "message": "…", "data": {…} } }
```

## Methods (synth → engine)

| Method | Params | Result | Notes |
|---|---|---|---|
| `hello` | `{synth_version, ir_versions}` | `{stack, project, backends, mode: strict|resolve, config, registries}` | First message. `config` = user parameters (stage, etc.). `registries` = `{ns: {root, path}}`: the bundles the engine opened and verified (11), read by the front-end to build resource classes (12 § B2). Optional `previous_stacks`: the `[project] previous_stacks` of 13 that exist in the store (a stack rename, 14) — the engine drops the others, so a fresh environment without the old stack is not refused as a move across stores **(proposal, step 15)**. A project provider's namespace is marked `"project": true` (its default backend is `{kind, config: {}}`, [19](19-project-providers.md#types-and-the-registry)); an SDK built-in's also carries `"builtin": "<name>"` and `"code": [absolute dirs]` (the front-end's `buldoz.command.Command` finds its namespace and checks a callable lies under a `code` dir, 19 § bdz.Command, PP4). **(FN5)** `registries.buldoz` is always present: the engine's built-in functions bundle ([20](20-provider-functions.md#the-built-in-buldoz-functions-provider)), which the front-end reads for `buldoz.fn.*`. |
| `lookup` | `{kind, backend, args}` | `{value}` | Built-in lookups (AMI by filter, AZs, account ID, caller identity, SSM parameter, CloudFormation export…). Lock-file backed.  Result also carries `lock_key` (the front-end needs it for `lock_hash`). **(FN5)** Kind `fn:<pinned fn ref>`, `backend: null`, `args: {"args": [...]}`: a function result the program inspects ([20 § Synth-time results](20-provider-functions.md#synth-time-results)). |
| `known` | `{address, path, node}` — `node` is the IR node so far (desired properties for derived values and autonames) | `{value}` or `{unknown: reason}` | Is this value known before apply (literal, derived by partial evaluation, autoname, unchanged attribute of an existing row)? Used by `apply` ([12 § A4](12-frontend.md#a4-deferred-functions-apply)); every `value` answer is recorded in the IR's `known_reads`. `state_read` phase. |
| `stack_read` | `{stack, export}` or `{stack, address, path}` | `{value}` or `{handle}` (sensitive) | Another stack of the same store, `state_read` phase. **Not** lock-file backed: recorded in the IR's `stack_reads` ([16](16-remote-values.md)). |
| `inventory` | `{backend, type, filter}` | `{items: [{pid, properties, tags}]}` | Existing unowned resources, from the preloaded snapshot. Lock-file backed.  Result also carries `lock_key`. `backend` may carry the backend `id` (the engine reads through that backend's provider, `ObserveBatch` with the `inventory` selector, `resolve`-phase credentials; the lock key keeps identity fields only — step 12). |
| `data` | `{name, args}` | `{value}` | User-written Python data source, run by the engine in a worker process. Lock-file backed.  Result also carries `lock_key`. |
| `secret` | `{ref}` | `{handle: {"$t":"secret","ref":…}}` | Never returns the value. Lets the program validate that a ref exists. |
| `log` | `{level, message, origin, code?}` | `null` | Becomes an IR diagnostic or console output. `code`: on the `error` record of a failed program, the language-neutral error code of [12 § A7](12-frontend.md#a7-errors). ◆ **(DX audit E10)** The CLI shows the records of a synth that succeeded (`info` and up, `debug` under `-v`) and the program's stdout/stderr, as `synth:` lines on stderr ([13 § Commands](13-cli-config.md#commands)). |
| `emit` | `{ir}` | `{ir_hash}` | Final. The engine validates (shape + graph) before acknowledging. |

Errors: `LockMiss` (strict mode), `LookupFailed` (resolution error, with raw
provider error), `Forbidden` (sandbox: should not reach here, see below),
`InvalidArgs`, `InvalidIR` (on `emit`; data: the diagnostics, including the
engine's cross-checks `synth.lock_hash_mismatch`, `synth.stack_reads_mismatch`,
`synth.known_reads_mismatch`), `Timeout`; process-level outcomes `NoEmit`,
`ProgramFailed`, `RuntimeNotFound` (the runtime's executable is missing). Every method may carry an optional `origin`, echoed in
`LockMiss` data.

## Lock file

`buldoz.lock`, JSON, committed with the program; on disk deterministic
pretty JSON (sorted keys, 2-space indent, trailing newline) so diffs stay
readable; hashes depend only on entry contents, never on file bytes;
written atomically (a temporary file flushed to disk, then renamed over
it: a crash never leaves it truncated). Shape:
[lock.schema.json](lock.schema.json); full example:
[examples/buldoz.lock.example.json](examples/buldoz.lock.example.json).

```jsonc
{
  "lock_version": 1,
  "entries": {
    "sha256:<key>": {
      "kind": "lookup:aws.ec2.get_ami",
      "backend": { "kind": "aws", "partition": "aws", "account": "123456789012", "region": "eu-west-3" },
      "args": { "owners": ["amazon"], "name": "al2023-ami-*-x86_64", "most_recent": true },
      "value": { "id": "ami-0abc…" },
      "resolved_at": "2026-12-03T20:00:00Z"
    }
  },
  "providers": { … },
  "registries": { … }
}
```

- Kinds: `lookup:<ns>.<function path>`, `inventory:<pinned type ref>`,
  `data:<module>:<function>`; `fn:<ns>::<name>[@<v>]` **(FN5)** — a
  function result a program inspected at synth, no `backend` key (null in
  the key), `args: {"args": [...]}`, a built-in ref with its version and a
  provider function's without
  ([20 § Synth-time results](20-provider-functions.md#synth-time-results)).
- `key = sha256(JCS([kind, backend | null, args, source_hash | null]))`, where
  `backend` is the backend's `kind` plus its `identity_config` fields only
  (never credentials, [05](05-backend.md#describe--description)) and
  `source_hash` is the data source module's hash (data sources only).
- The stored `value` is exactly the RPC result (for `inventory`: `{items: [...]}`).
- `lock_hash` (IR, [01](01-ir.md#document-envelope)) = `sha256(JCS({key: value}))`
  over the entries consumed by this synth, values only: `resolved_at` is
  excluded, so a refresh returning the same value does not change the IR.
  Providers and registries are not in it (registries are pinned in the IR,
  provider hashes in the plan).
- **resolve mode** (local default): hit → answer; miss → engine resolves,
  writes the entry, answers.
- **strict mode** (CI, `--locked`): miss → `LockMiss`, synth fails with the
  origin of the call. Nothing is written.
- `bdz lock refresh [--kind K]` re-resolves entries explicitly. Entries never
  expire on their own: a change of value is always a visible lock-file diff.
- Unused entries are reported by `bdz lock prune`; the IR's `lock_hash`
  covers only the entries consumed by the synth that produced it.
- Secret values are never in the lock file (only refs exist). A lookup or
  data source whose result is sensitive is refused unless it returns a
  `secret` ref ([15](15-secrets.md#everything-else-that-persists)).
- A `providers` section pins each provider binary: `{kind: {source, version,
  protocols?, hashes: {<os_arch>: sha256}, executables?: {<os_arch>:
  sha256}}}` ([13](13-cli-config.md#providers),
  [lock.schema.json](lock.schema.json)), same resolve/strict rules. For a
  plain Terraform provider `hashes` holds the release archive's hash of
  every platform its signed `SHA256SUMS` lists (`openbsd_386`,
  `solaris_amd64`… included), and this platform's is what a plan pins
  ([08](08-plan.md#artifact)). A **project provider**'s entry takes the
  project shape instead — `{kind: {project, code_dirs, runtime, sdk, code,
  deps, fingerprint}}` ([19 § Fingerprint and lock](19-project-providers.md#fingerprint-and-lock),
  [lock.schema.json](lock.schema.json)): no binary exists, the code is
  pinned by its content, and `--locked` refuses a mismatch before any
  worker process starts.
- A `registries` section pins each namespace's registry bundle:
  `{ns: {version, root}}`, `root` being the bundle root hash pinned in the IR
  ([11](11-registry-format.md#pinning-and-distribution)), under the same
  resolve/strict rules.

## User data sources

- Declared in the program with a decorator. The `data` call carries the
  data source's qualified name (`module:function`); the engine imports it in
  the worker. The lock key includes the hash of that module's source, so
  editing a data source invalidates its entries.
- Executed by the engine in a **separate worker process**, not in synth, with
  network allowed and short-lived credentials of the `resolve` phase only
  ([10](10-credentials.md)). Its result
  must be JSON and goes into the lock file like any lookup. The
  project-provider worker ([19](19-project-providers.md)) reuses this
  process model and environment.
- **◆ Proposal — environment** (security review, 2026-12-17): the synth
  process gets `LANG`, `LC_*`, `PATH`, `PYTHONHASHSEED=0` and its own
  `BULDOZ_SYNTH_*` variables — no other `BULDOZ_*` variable (never
  `BULDOZ_PASSPHRASE`); the worker gets the same plus the proxy and CA
  variables and the resolve-phase credentials
  ([13 § Provider environment](13-cli-config.md#provider-environment)).
- **◆ Proposal — registered data sources only** (security review,
  2026-12-17): the `data` RPC used to import and call any `module:function`
  under the program root, outside the sandbox and with resolve credentials.
  Now the decorator is `@buldoz.data_source` (keyword arguments only, on a
  top-level function), and the engine runs a name only if (1) the module's
  file under the root, read statically (`ast`, before any of it runs),
  defines that function at the top level with a decorator named
  `data_source` (`@data_source`, `@buldoz.data_source`, called or not),
  else `InvalidArgs`; (2) in the worker, the imported module is that same
  file (not a module of the same name already loaded, e.g. the stdlib's);
  (3) the function carries the decorator's marker
  (`__buldoz_data_source__`). Other front-ends set the same marker.
- ◆ **Deno form** (F2). The TypeScript front-end's registered form is a
  top-level named export, `export const latestAmi =
  b.dataSource("latestAmi", async (args) => …)`; the `data` name's module
  part is the module's root-relative path with `/` → `.` and the suffix
  dropped (`data/ami.ts` → `data.ami:latestAmi`). The engine checks the
  declaration statically (the export, the repeated name, a callee named
  `dataSource`), then runs the engine's Deno worker
  (`datasource_worker.ts`: `deno run --cached-only --allow-read --allow-net
  --allow-env`, cwd the program root and the program's `deno.json` as
  `--config`, so its import map resolves the user module's imports) with
  the same stdin/stdout contract and environment as the
  Python worker; the worker imports the checked file by path and requires
  the marker on the export. Lock key, `source.hash` and entry shape are
  identical across runtimes.

## Sandbox

Installed with `sys.addaudithook` before user imports. Blocks (raises
`PermissionError` with a Buldoz message pointing to the right API):

- `socket.*` (connect, bind, getaddrinfo…), `urllib.Request`, `http.client.connect`
- `subprocess.Popen`, `os.system`, `os.exec*`, `os.posix_spawn*`, `os.fork`,
  `os.forkpty`
- `open` with a write/append/create mode, `os.remove`, `os.rename`,
  `os.mkdir`, `shutil.*` writes — except under a per-run temp dir
- `ctypes.dlopen`, `ctypes.*` calls, `sys.setprofile`/`settrace` from user code
- `import` of known escape modules is allowed but their audited actions are not
- **◆ Proposal — known holes closed** (security review, 2026-12-17), each
  with a probe in the front-end's tests: `sqlite3.connect` is refused except
  for `:memory:` and files in the per-run temp dir; `import ctypes` (and
  `_ctypes`) is refused outright, since its memory functions and foreign
  calls raise no audit event; `_posixsubprocess.fork_exec` (also through
  `subprocess._fork_exec` or a fresh copy of the module) is refused; the
  hook's tables, temp dir and helper functions are bound in its default
  arguments as read-only copies, and reading or replacing the hook's (or
  its helpers') code or defaults, and `gc.get_referents`/`get_referrers`/
  `get_objects`, are refused — so user code cannot clear the tables or
  widen the temp dir by editing module globals. Deeper monkeypatching remains possible: this is still
  not a security boundary (below).

Under Deno the guard is Deno's permission system, set by the engine's flags
([Process model, Deno](#process-model-deno)): network, processes, FFI,
system information, environment variables (but the synth ones) and files
outside the root, the temp dir and the bundles are refused by Deno itself
(`NotCapable`), with no front-end code to bypass. It is a sturdier guard
than the audit hook, still not the OS isolation below.

**(proposal, important)** PEP 578 audit hooks are documented as *not* a
security boundary: native extensions and ctypes tricks can bypass them. The
sandbox exists to make synth **deterministic and side-effect free by
accident-proofing**, not to run untrusted programs. Running untrusted code
safely needs OS isolation (Landlock + seccomp on Linux, or a microVM) — a
later milestone, the RPC design doesn't change.

## Determinism rules (checked in conformance)

- Same program sources + same lock file + same `hello` + same answers to
  `stack_read` and `known` (recorded as `stack_reads` / `known_reads` in the IR) → byte-identical IR
  (JCS). Dict ordering, `set` iteration and `random` without a seed are the
  usual culprits; the front-end sorts what it emits.
- `PYTHONHASHSEED=0` is set for the subprocess; Deno runs with `--seed=1`
  (`Math.random` and `crypto.getRandomValues` repeat; the token run key of
  12 § A3 is then repeatable too, which costs nothing: it guards against
  accidents, not against the program).
- Time: `time.time()` and `datetime.now()` are allowed but produce a warning
  diagnostic if their result flows into the IR (front-end taint tracking —
  optional in M0).
