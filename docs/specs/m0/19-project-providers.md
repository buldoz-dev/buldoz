# 19 — Project providers

A **project provider** is a provider written in the project's own code, next
to the program: a resource type with real create/read/update/delete, run by
the engine like any provider — diffable, journaled, recovered, owned —
instead of untracked commands. It is pinned by a **code fingerprint** in the
lock file, so a plan applies exactly the code it was reviewed with.

Decision record: [utilities.md § Decided](../../plan/utilities.md#decided-antoine-2026-12-19)
(D3, D3 amended, the "project providers" name — not "inline", not
"dynamic"). This reverses [12 § B9](12-frontend.md#b9-differences-from-pulumi)'s
"dynamic providers: not supported".

**(proposal, design)** — except what PP1–PP5 landed
([§ Build order](#build-order)). PP1: the authoring surface and worker host
(buldoz-python `buldoz_provider.project` / `buldoz_provider.host`), the
declaration, fingerprint, bundle-at-resolve, lock entries and front-end
classes (with the 05/06/11/13 deltas' real text). PP2: the operations
served by the host (`Apply`, `ObserveBatch`, `Identify`, `Import`, tfplugin6
`UpgradeResourceState`), the engine's planner/executor/journal/recover over
project types, [§ Not observable resources](#not-observable-resources),
[§ State](#state) (columns and upgrades; 03/05/08/09 real text), the
sample provider in the suite and the contract kit run. PP3: the
enforcement — the plan pin and its apply refusal, the `--locked` refusal
before any spawn, the import boundary, the Python guard's allowances, the
worker environment and identity, secrets in the worker's output (the
"(PP3, as implemented)" notes below). PP4: the SDK built-ins
(`project = "buldoz:<name>"`) and `bdz.Command` — the built-in, the
front-end wrapper `buldoz.command.Command`, callables from `code` dirs —
with the 12 § B9 and FE-18 text (the "(PP4, as implemented)" notes). PP5:
Deno project providers — the TypeScript authoring surface and worker host
(buldoz-javascript `@buldoz-dev/buldoz/provider` and `/provider-host`: the
Deno worker is the provider process itself, go-plugin and the provider
protocol served natively in Deno), the engine's command line and its
permission flags from `allow`, the Deno fingerprint labels, the TypeScript front-end's default backend for a
project namespace (the "(PP5, as implemented)" notes). Open choices for
Antoine were marked ◆ and are decided at the end (12-21). The open questions
of PP4 and PP5 that were still open were decided 12-23 (the "(decided
12-23)" notes; [§ Decisions](#decisions-antoine-2026-12-21) item 6).

## What it is, in one example

```python
# providers/hooks/__init__.py — the provider, next to the program
from buldoz_provider import project

class Webhook(project.Resource):
    schema_version = 1
    url: project.Input[str]
    token: project.Input[str] = project.input(sensitive=True, required=False)
    hook_id: project.Output[str] = project.output(identifier=True)

    def create(self, desired, ctx): ...     # calls an internal API
    def read(self, identifier, ctx): ...    # omit it → the type is not observable
    def update(self, identifier, desired, prior, ctx): ...
    def delete(self, identifier, prior, ctx): ...
```

```toml
# buldoz.toml
[providers]
hooks = { project = "providers/hooks", allow = { net = ["hooks.internal"] } }
```

```python
# main.py — the program
from buldoz.providers import hooks
hook = hooks.Webhook("deploy", url=f"https://hooks.internal/{stage}")
```

The engine starts a **worker** process for the provider, fingerprints its
code into `buldoz.lock`, generates its registry entries into a bundle, and
from there everything is the ordinary machine: three-way diff, plan
artifact, journal and write protocol, recover, moves, `--strict`.

## What it is not

- **Not synth code.** The program's sandbox stays strict
  ([06 § Sandbox](06-synth-rpc.md#sandbox)); provider code runs only in the
  engine-run worker, at plan reads and at apply. Processes are spawned only
  in engine-run workers (the data-source worker of
  [06](06-synth-rpc.md#user-data-sources), this one) — never in synth.
- **Not a packaged provider.** No registry address, no version, no release:
  the code is the project's, pinned by its content. A provider worth sharing
  between projects graduates to a real provider repository.
- **Not the way to a cloud.** A resource a real provider serves (or could)
  belongs there: it gets observe-by-owner, permissions, normalizers and a
  nightly. Project providers are for the small, local, or internal things —
  and the docs of `bdz.Command` say so
  ([§ bdz.Command](#bdzcommand-the-first-built-in)).

## Vocabulary

| Term | Meaning |
|---|---|
| project provider | A provider whose code lives in the project (or ships with the SDK), declared in `buldoz.toml` with `project =`. |
| boundary | The declared directory (plus `code` extras) the provider's code must stay inside; the unit the fingerprint covers. |
| fingerprint | Hash pinning the provider's code, its third-party dependencies (the project's lockfile) and its runtime ([§ Fingerprint and lock](#fingerprint-and-lock)). |
| worker | The engine-run process serving the provider over the ordinary wire protocol ([§ The worker](#the-worker)). |
| not observable | A type without `read`: no drift, no refresh, no rebuild from the cloud ([§ Not observable resources](#not-observable-resources)). |
| built-in project provider | One shipped with the front-end SDK, declared as `project = "buldoz:<name>"`; `bdz.Command` is the first. |

## Declaration

A project provider is a `[providers]` entry ([13 § Providers](13-cli-config.md#providers))
with `project =` instead of `source`/`version`. The key is, as for every
provider, the backend kind and the type namespace.

```toml
[providers]
hooks = { project = "providers/hooks" }                 # package under the project root
cmd   = { project = "buldoz:command", code = ["ops"] }  # SDK built-in + callable dirs
```

| Key | Meaning |
|---|---|
| `project` | The boundary: a directory under the project root holding a Python package (or a Deno module directory: its `mod.ts`, PP5), or `buldoz:<name>` for an SDK built-in. Required; exclusive with `source`. |
| `runtime` | `python` or `deno`; default `[project] runtime` (an SDK built-in: always `python`, PP5). |
| `code` | Extra directories under the root fingerprinted with the boundary and importable in the worker — for `bdz.Command` callables ([§ bdz.Command](#bdzcommand-the-first-built-in)). Default `[]`. |
| `allow` | Worker allowances ([§ Allowances](#allowances)): `run` (spawn processes), `net` (hosts, or `true`), `read` / `write` (paths), `env` (names or prefixes). Default: none of them. |
| `pass_env`, `env` | As for any provider ([13 § Provider environment](13-cli-config.md#provider-environment)). |

A `project` path outside the root, a key used twice, or `source` next to
`project` is a configuration error.

**(PP4, as implemented) SDK built-ins.** `project = "buldoz:<name>"` names
a project provider shipped in the provider SDK
(`buldoz_provider.builtins`; `buldoz:command` is the only one). Its
boundary is its package in the installed SDK; `code` dirs are the
project's part of it. An unknown name is a configuration error listing the
known ones. A built-in implies allowances (`bdz.Command`: `run = true`):
the engine writes them into the worker's declaration, and an `allow` key
contradicting one (`allow = { run = false }`) is a configuration error.
`runtime` is `python`. **(PP5, conservative)** A built-in's code is the
Python SDK's, so it runs on Python whatever `[project] runtime` says (a
Deno program declares `cmd = { project = "buldoz:command" }` as is);
`runtime = "deno"` on a built-in is a configuration error. No Deno
built-in exists: TypeScript programs get `bdz.Command` through a typed
wrapper over the same Python built-in, without callables (PP5-2, decided
12-23, [§ `bdz.Command`](#bdzcommand-the-first-built-in)).

## Authoring

The provider SDK (buldoz-python's `buldoz-provider`; under Deno,
buldoz-javascript's `@buldoz-dev/buldoz/provider`, PP5) gives a
`project.Resource` base class; the surface below is the contract, the exact
spelling is settled at implementation (PP1).

- **Inputs and outputs** are declared fields (type, required, sensitive,
  `identifier=True` on the output(s) forming the primary identifier). The
  SDK compiles them into a registry entry; no JSON Schema is written by hand
  and nothing CloudFormation-shaped exists anywhere.
- **Operations** map one to one onto [05](05-backend.md)'s semantics,
  through the SDK host:

  | Method | Backend op | Notes |
  |---|---|---|
  | `create(desired, ctx)` | `apply(create)` | returns the identifier and the output values; a long operation may return a token and implement `poll`. |
  | `read(identifier, ctx)` | `observe(by_ids)`, `import` | optional; omitted → the type is **not observable**. Returns the observation or `None` (absent). |
  | `update(identifier, desired, prior, ctx)` | `apply(update)` | optional; omitted → every input is `create_only` (changes replace). |
  | `delete(identifier, prior, ctx)` | `apply(delete)` | optional; omitted → delete is state-only (nothing to tear down). MUST be idempotent (absent → done). |
  | `check(desired, ctx)` | `validate` | optional; SDK default accepts. |
  | `upgrade(state, from_version)` | tfplugin6 `UpgradeResourceState` | optional; with `schema_version` ([§ State](#state)). |

  `ctx` carries the backend config, the phase, a logger and a temp dir —
  never engine internals. Errors are raised as SDK error classes mapping to
  the [05 taxonomy](05-backend.md#error-taxonomy); anything else is `Fatal`
  with the (redacted) traceback.

  **(PP2, spelling settled)** `create` returns a dict of output values (the
  identifier outputs included); `read` the object's values (inputs and
  outputs) or `None`; `update` the outputs that changed (`None`: none);
  `delete` nothing. `prior` is the row's last state: the inputs as last
  applied (a sensitive one as its HMAC marker, never plaintext — except a
  secret ref in a delete, re-resolved: [§ Secrets](#secrets)) over the
  last observed values; `identifier` may be `None` in a delete (an
  interrupted create of a not-observable type, below). The error classes
  are `project.Transient`, `project.Throttled`, `project.NotFound`, … (one
  per taxonomy class, `code=` and `retry_after=` optional);
  `project.Context` is `ctx` (`config`, `phase`, `log`, `tmp`, `kind`,
  `type`; **(PP4)** also `root` and `code`, the project root and the
  declared `code` dirs as absolute paths, and `deadline`, the action's
  deadline from `ApplyRequest.deadline` — `None` for reads). A sensitive input never comes back from the worker (the row keeps
  its HMAC); a sensitive output is marked as such. Long operations
  (`poll`) are not served yet.
- **No `diff` hook.** The engine plans with the registry entry
  (`create_only`, defaults, normalizers from the catalog — never user code
  in normalization, [11 § Catalog](11-registry-format.md#catalog)); there is
  no `plan_resource`. Pulumi's `check`/`diff` pair is replaced by the entry
  plus `check`.
- **Declared entry facts**, all optional: `create_only` paths, `defaults`,
  catalog normalizer bindings, `identity` (`assigned: provider` default;
  `derived` with a `derive` expression; `natural_key`), `ownership`
  (`state_only` default; `tags` when the resource really carries tags the
  provider can search by — then `rebuild` works), `timeouts`, `lro` ops,
  `api_calls` strings for [18](18-permissions.md), `consistency` pairs.
  **(PP2)** Spelled so far: `create_only=True` and `default=` on inputs,
  `schema_version`, and `ownership = "tags"` — one `project.input(tags=True)`
  dict field (the tag map; the engine's markers are merged into it on
  create and update, put-style: other keys survive) plus `read` and a
  `list(ctx)` method returning every object's values (the host filters by
  the markers: `observe.selectors: [by_ids, by_owner]`,
  `tag_on_create: true`). **(PP4)** Also: `timeouts = {"create":
  "PT10M", …}` → the entry's `timeouts`; `create_before_destroy = False` →
  `cbd_default` (a replace deletes first); `project.input(name="create")`
  → the property's name when the attribute cannot carry it (a property
  named like an operation); `project.Input[typing.Any]` → a property of
  any JSON type; an operation may return `project.Secret(value)` for an
  output that is sensitive for this object only (the host lists it in the
  answer's `sensitive_paths`: the engine seals it as a generated value,
  and the worker's output redacts it). The other facts come with later
  steps.
- **Provider config**: a module-level `project.Provider` subclass may
  declare config fields (an endpoint, a tenant); the program sets them with
  `<ns>.Provider(...)` or config keys, as for any backend
  ([12 § B6](12-frontend.md#b6-providers)). Fields named in
  `identity_config` become part of pids; default none.

**(PP5, as implemented) The TypeScript surface.** buldoz-javascript
`@buldoz-dev/buldoz/provider` (`src/provider.ts`): the boundary's `mod.ts`
(else `mod.js`, `mod.mts`, `mod.mjs`) **exports** its types — the exported
`project.Resource` subclasses (recognised by a `Symbol.for` brand, so two
copies of the module agree); the type's name is the class name. TypeScript
types vanish at runtime, so fields are declared as data:

```ts
import * as project from "@buldoz-dev/buldoz/provider";

export class Webhook extends project.Resource {
  static override fields = {
    url: project.input("string"),
    token: project.input("string", { sensitive: true, required: false }),
    hook_id: project.output("string", { identifier: true }),
  };
  async create(desired: project.Values, ctx: project.Context) { … }   // the same operations, maybe async
}
```

`project.input(type, {required, sensitive, default, createOnly, doc,
tags})`, `project.output(type, {identifier, sensitive, doc})` with `type`
one of `string`, `integer`, `number`, `boolean`, `object`, `array`, `any`;
the settings are statics (`schemaVersion`, `ownership`, `timeouts`,
`createBeforeDestroy`, `description` — the docstring's first line in
Python); errors `project.Transient`, `project.NotFound`, … (base
`project.ProviderError`, `{code, retryAfter}`); `new project.Secret(v)`;
`ctx` as in Python (`deadline` a `Date`). `compileEntry` produces the entry
buldoz-python compiles from the same declaration (checked by the suite,
PP-10 Deno). Field names are not restricted to non-operation names (they
live in `fields`, not on the class), so `bdz.Command`'s `create` needs no
`name=`.

## Types and the registry

- **Namespacing (decided 12-21).** Each project provider is its own namespace: the
  `[providers]` key names the kind and the types are `hooks:Webhook`,
  `cmd:Command` — exactly the rule every provider follows
  ([13 § Providers](13-cli-config.md#providers)), so nothing downstream
  changes (IR-10, pids, `[providers]` coexistence). Rejected alternative: a
  single reserved `project:` namespace with provider-qualified names
  (`project:hooks.Webhook`) — one more naming scheme, and two project
  providers would share a kind while running in two workers.
- **Bundle at resolve.** The engine computes the fingerprint, then (resolve
  mode, on a cache miss) starts the worker once, reads the compiled entries
  it declares (`Describe`, [§ The worker](#the-worker)), validates each
  against `registry-entry.schema.json` and the build rules, and writes an
  ordinary bundle ([11 § Build output](11-registry-format.md#build-output-bundle)):
  index, content-addressed entries, manifest whose `version` is the
  fingerprint. The bundle is cached in `~/.cache/buldoz/registry/<root>/`
  and pinned like any other: root hash in the IR's `registries` and in
  `buldoz.lock` (`registries.<ns>`), entries embedded in plan files, the
  per-type `registry` hash check of
  [05 § describe](05-backend.md#describe--description) included. Same
  fingerprint → same root, bit for bit.
- **Front-end**: classes come from the bundle like every namespace
  (`buldoz.providers.hooks.Webhook`, `b.providers.hooks` under Deno); when a
  type is used and no provider is declared in the program, the front-end
  emits the backend `{"kind": "<ns>", "config": {}}`. Built-ins may ship a
  typed wrapper (`buldoz.command.Command`). **(PP5)** The TypeScript
  front-end does too (the hello entry's `"project": true`), and adds no
  implied `partition` to a project namespace's config. **(decided 12-23,
  PP5-2)** It ships the `Command` wrapper too (buldoz-javascript
  `@buldoz-dev/buldoz/command`), without callables
  ([§ `bdz.Command`](#bdzcommand-the-first-built-in)).
- **Strict mode runs only reviewed code.** Under `--locked`, the computed
  fingerprint must equal the pinned one before the worker ever starts: a
  mismatch is a `LockMiss`-class refusal naming the provider and the changed
  hash, with **no process spawned**. A pull request that edits provider code
  cannot make `bdz plan --locked` execute it; the lock diff is the review.
  (A lost bundle cache is rebuilt by starting the worker whose fingerprint
  matches the lock: that code is the reviewed code.) Resolve mode starts the
  worker and updates the lock, as for any lock entry. **(PP3, as
  implemented)** The refusal is a configuration error (exit 1) naming
  `[providers] <kind>`, the computed and the pinned fingerprints, the lock
  fields that differ (`changed: code, fingerprint`), and that no worker was
  started.

## The worker

One process per declared project provider (decided: not
pooled), engine-managed, speaking the one wire protocol
([05 § Wire protocol](05-backend.md#wire-protocol)) — go-plugin handshake,
tfplugin6 **plus** `buldoz.v1`, AutoMTLS with P-256 — through an SDK **host**
that loads the boundary package and serves its resource classes. The engine
has one client; the contract kit (CF-02) runs against a project provider
unchanged.

- **Launch.** Python: the synth interpreter (the project's environment),
  `python -P -m buldoz_provider.host <declaration.json>`. Deno:
  `deno run <allowance flags> --cached-only jsr:@buldoz-dev/buldoz/provider-host <declaration.json>`
  (flags from `allow`, [§ Allowances](#allowances)). Started lazily before
  the first call that needs it (bundle generation, a plan read, an apply
  action), stopped at the end of the run.

  **(PP5, as implemented) Deno: the worker is the provider process
  (decided 12-22: no Python in a Deno provider's path).** The engine
  launches

  ```
  deno run <flags, § Allowances> @buldoz-dev/buldoz/provider-host <declaration.json> <worker dir>
  ```

  (the bare specifier resolved by the project's `deno.json`, as synth's
  `--preload @buldoz-dev/buldoz/synth`) and talks to it like to any
  provider. The host (buldoz-javascript `src/provider_host.ts`, `src/host/`)
  does the go-plugin handshake itself — the magic cookie, protocol version
  6 from `PLUGIN_PROTOCOL_VERSIONS`, AutoMTLS: the engine's certificate
  from `PLUGIN_CLIENT_CERT` is the only client certificate it accepts, its
  own is a fresh self-signed ECDSA P-256 one (CN/DNS `localhost`, the
  Python SDK's `generate_cert` shape, built in DER by hand), announced
  base64-RawStd on the stdout line `1|6|unix|<worker dir>/plugin.sock|grpc|<cert>`
  — and serves, over HTTP/2 on that Unix socket (`node:http2` from Deno's
  Node compatibility layer; a hand-written protocol-buffers codec of the
  contracts' messages; no dependency outside Deno): gRPC health (service
  `plugin`), `plugin.GRPCController/Shutdown`, `plugin.GRPCStdio` (open,
  empty, as the Python SDK), `plugin.GRPCBroker` (drained), `buldoz.v1`
  and tfplugin6 `UpgradeResourceState`, with the Python host's semantics
  (`Describe` with the compiled entries, static `WhoAmI`, `ObserveBatch`
  by ids and by owner, `Identify`, `Import`, `Apply`, the RPCs it does not
  serve answering the same `Invalid`/`NotServed` errors or `UNIMPLEMENTED`).
  It exits on `Shutdown` (code 0, 10 s watchdog), and stops by itself when
  its parent process changes (the engine was killed).

  The **worker directory** is fresh per launch (`<socket dir>/w-<random>`,
  mode 0700, removed with the engine's socket directory): `plugin.sock` and
  the worker's temp dir `tmp/` (`TMPDIR`, `ctx.tmp`). The engine's command
  carries a placeholder for it (`{buldoz-worker}`), replaced at each launch
  and restart — Deno grants a Unix socket only by its exact path, so the
  path must be known before the process starts. The working directory is
  the engine's (as a Python worker's).

  **What the host needs beyond the provider's allowances**, and nothing
  else: `--allow-net=unix:<worker dir>/plugin.sock` and `read`/`write` of
  that one path (Deno checks both to listen on it); `read` of the
  declaration file; `env` for `TF_PLUGIN_MAGIC_COOKIE`,
  `PLUGIN_PROTOCOL_VERSIONS` and `PLUGIN_CLIENT_CERT`. The host reads the
  three variables first, deletes them from its environment and revokes its
  permission to read them (`Deno.permissions.revoke`), then imports the
  provider: provider code never sees them (a child process it spawns with
  `allow.run` does not inherit them). No `sys`, no `ffi`, no `run`, no other
  network; key generation and signing (`node:crypto`) need no permission.

  Startup (launch → handshake → `Describe` answered, the hooks sample's
  TypeScript twin, median of 15, Deno 2.9.9, a laptop): ≈ 110 ms native,
  against ≈ 175 ms for PP5's first shape (the protocol in a Python worker
  forwarding to a Deno process) and ≈ 150 ms for the Python host.

  The provider's console writes to stderr (stdout carries the handshake
  line only), through the redactor ([§ Secrets](#secrets)); `ctx.log`
  writes `LEVEL buldoz.project.<kind>: message` there too. A rejected
  promise the provider did not await, or an exception thrown from its timer
  callback, is logged and the worker goes on (as a Python worker's thread).
- **Lifecycle.** Crash or unreachable RPC → `Transient` / `Fatal` per
  [05 § Errors in fallback](05-backend.md#errors-in-fallback); the engine
  restarts the worker at most once per action, and the journal and recover
  rules already cover a mutation whose answer was lost. **(PP2, as
  implemented)** A worker found dead is started again before the next call
  to it, at most three times per run (the engine's client does not track
  actions); the call whose answer was lost follows the executor's rules (a
  create of a `tags` type is found again by its markers, a not-observable
  create or update is never re-sent). Timeouts are the
  action's deadline ([05 § apply](05-backend.md#applyrequest--done--pending--error));
  a worker still running at the engine's shutdown is killed after a grace
  period (its journal entry stays open for recover).
- **Environment**: exactly [13 § Provider environment](13-cli-config.md#provider-environment)
  (allowlist + `pass_env` + `env` + `BULDOZ_<KIND>_REGISTRY`), never
  `BULDOZ_PASSPHRASE`, plus a per-run temp dir. Worker stdout/stderr are
  captured as logs and **redacted** ([15 § Redaction](15-secrets.md#redaction));
  process hygiene (no core dumps) applies as to any provider.
  **(PP3, as implemented)** No `pass_env` default (no source, so no
  `AWS_*`): a project provider gets the allowlist, its declared
  `pass_env`/`env`, `BULDOZ_<KIND>_REGISTRY` and the go-plugin handshake
  variables. The per-run temp dir is the host's own (`TMPDIR` and
  `tempfile` point at it; removed at exit). What the provider prints while
  it loads goes to stderr (stdout carries the handshake line). Every
  stderr line becomes an engine log line `project provider <kind>: …`
  (shown with `-v`, `log` events with `--json`), through the run's
  redactor; the host redacts first every sensitive value it received or
  returned ([§ Secrets](#secrets)).
- **Output per action (decided 12-23, PP4-2).** The engine captures the
  worker's stderr lines per apply action, engine side, with no protocol
  change: what a call printed is shown folded under its action in the
  default apply output (13 § Output) and as `log` events with `--json`.
  Concurrent actions on one worker would mix their lines, so the engine
  asks the host to **tag** them: the worker's declaration carries
  `"action_tags": true`, and a host that knows the convention prefixes each
  line printed while it serves an `Apply` with `[bdz:<tag>] ` (`<tag>`: the
  first 16 characters of `ApplyRequest.client_token`, hex as the engine
  makes it; a token whose prefix is not all `[0-9A-Za-z_-]` gets no tag) and writes `[bdz:<tag>]` alone when the call ends,
  before answering; the engine strips the prefix (the log line is the same
  as untagged) and waits for that end line (2 s at most) before it closes
  the action's capture, so no line is lost to the pipe racing the gRPC
  answer. A host that does not tag (an older SDK) still works: its lines
  go to the one action in flight on that worker, or to the log only when
  several are; after one missing end line the engine stops waiting for
  that worker. Both SDK hosts tag (buldoz-python `buldoz_provider.host`,
  buldoz-javascript's Deno host).
- **Phases and credentials.** Calls carry their phase as usual (reads
  `observe`, mutations `apply`), but the worker holds **no cloud identity**:
  `UpdateCredentials` is never sent, and `whoami` (SDK-provided) answers a
  static principal (`project:<ns>`) with an empty `identity`, so the
  [10](10-credentials.md#identity-check-whoami) check passes trivially.
  Cloud credentials (decided): in v1 a project provider that must call a cloud gets
  them only the explicit way — `pass_env = ["AWS_*"]` and its own SDK chain
  — which the review of `buldoz.toml` shows; per-phase `UpdateCredentials`
  for project providers is a possible v2, not proposed now. **(PP3, as
  implemented)** The engine skips project backends when it hands
  credentials: a `[credentials]` source that covers them (a
  `[credentials.default]` table) is never fetched for them nor sent.
- **Concurrency**: `describe.concurrency` from the SDK (default
  `max_inflight: 8`; a provider may declare less).

### Allowances

The worker is outside the synth sandbox, but what it may do is **declared**
in the entry's `allow` table and enforced by the runtime guard — Deno's
permission flags there, the SDK host's audit-hook guard in Python (an
accident-proofing guard, not a security boundary, as in
[06 § Sandbox](06-synth-rpc.md#sandbox)).

| `allow` key | Deno flags | Python guard |
|---|---|---|
| *(default)* | `--deny-net --deny-run --deny-ffi --deny-sys`, read: boundary + `code` dirs + temp dir (PP5: no registry bundle — the host compiles its own entries), write: temp dir (PP5: plus what the host itself needs — its socket, its declaration, the go-plugin variables — and net is only that socket; env: `TMPDIR` and the variables the engine passes, § Allowances notes below) | same refusals via audit hook (socket, subprocess/fork, writes outside the temp dir) |
| `run = true` | `--allow-run` | subprocess/exec allowed |
| `net = ["host", …]` / `true` | `--allow-net=<hosts>` | sockets allowed (hosts not enforced — a documented limitation: the Python hook sees addresses late; Deno does enforce them) |
| `read` / `write` = paths | added to `--allow-read/-write` | allowed under those paths |
| `env = ["NAME", "PFX_*"]` | `--allow-env=<names>` (PP5: the variables `pass_env` / `env` pass are readable without it) | nothing to enforce (the environment is already scrubbed; this widens `pass_env` matching for the guard's report) |

**Default allowances (decided)**: the table's first row — read the boundary and the
temp dir, nothing else — is the proposed default. Alternative: default
`net = true` (most project providers call something); rejected as proposed,
because the declaration is the review surface: a provider that talks to the
network should say so in `buldoz.toml`.

**(PP3, as implemented — the Python guard)** `buldoz_provider.guard`,
installed by the host before the boundary package is imported, so it
covers import-time code too:

- refused without the key: processes (`subprocess`, `os.system`,
  `os.exec*`/`spawn*`/`posix_spawn*`, `os.fork`, `pty.spawn`) without
  `run = true`; sockets and name resolution without `net`; writes (`open`
  for writing, `os.remove`/`rename`/`mkdir`/…, `shutil` copies, moves and
  `rmtree`, `sqlite3.connect` to a file) outside the worker's temp dir (and
  its plugin socket dir) and the `write` paths. Each refusal is a
  `PermissionError` naming the provider, the action and the `allow` key
  that permits it; inside an operation it is that operation's `Fatal`; at
  import it stops the worker (the engine's error quotes its stderr).
- not enforced in Python, documented: the `net` hosts (any `net` allows
  sockets) and **reads** — the `read` paths and `env` names are accepted
  and change nothing (the interpreter reads its standard library and
  site-packages; the import boundary is what pins the provider's code;
  the environment is already scrubbed). Deno (PP5) enforces both.
- `read`/`write` paths are relative to the project root, or absolute; the
  engine writes them absolute into the worker's declaration.

**(PP5, as implemented — the Deno flags)** `buldoz_engine.project_providers.deno_flags`,
after `deno run` (`<w>` the worker directory):

```
--quiet --no-prompt --cached-only --lock=<root>/deno.lock --frozen
--config=<root>/deno.json --deny-ffi --deny-sys
--allow-net=unix:<w>/plugin.sock[,<allow.net hosts…>]   | --allow-net    # allow.net = true
--deny-run | --allow-run                                                 # allow.run
--allow-read=<w>/plugin.sock,<w>/tmp,<declaration>,<boundary>,<code dirs…>[,<allow.read…>]
--allow-write=<w>/plugin.sock,<w>/tmp[,<allow.write…>]
--allow-env=TF_PLUGIN_MAGIC_COOKIE,PLUGIN_PROTOCOL_VERSIONS,PLUGIN_CLIENT_CERT,TMPDIR,
            <the variables the engine passes…>[,<allow.env…>]
@buldoz-dev/buldoz/provider-host <declaration> <w>
```

- Deno enforces all of it, `net` hosts and reads included. A refusal
  inside an operation is that operation's `Fatal` (code
  `PermissionError`), worded as the Python guard's: `<type>.<op> raised
  PermissionError: buldoz project provider <kind>: <access> access to
  <target> refused: <what the allow key permits> on [providers] <kind> in
  buldoz.toml (19 § Allowances)` — `allow.run`, `allow.net`,
  `allow.write`, `allow.read` or `allow.env`; `sys` and `ffi` are never
  allowed.
- **`env` (decided 12-22): a variable passed is a variable readable.**
  The worker's environment is [§ The worker](#the-worker)'s (allowlist +
  `pass_env` + `env`); the provider may read every variable the engine
  passes it from `pass_env` (the matches, by name) and `env` (the keys) —
  one declaration, as for a Python worker — plus `TMPDIR`. `allow.env`
  (names, prefixes `PFX_*`) adds the variables the engine passes anyway
  but does not mean for the provider: its allowlist (`HOME`, `PATH`,
  `LANG`, `TZ`, the proxy variables…), readable only when named. Deno
  refuses the rest (`Deno.env.get` throws, worded as above).
- The environment also carries `DENO_DIR` (the engine's, as for synth),
  `DENO_NO_UPDATE_CHECK=1` and `NO_COLOR=1` (read by Deno, not by the
  provider), and the go-plugin variables, gone before the provider loads.
- `--cached-only`: remote dependencies (`jsr:`, `npm:`, `https:`) come from
  `DENO_DIR`, never downloaded by the worker. A path, host or variable
  name with a comma cannot be a Deno permission: a configuration error.
- **`--lock=<root>/deno.lock --frozen` (decided 12-23, PP5-4).** Deno
  checks every remote module the worker loads against the project's
  `deno.lock` (the file `deps` hashes) and never writes it: a cached module
  whose bytes differ from the lock's integrity hash is refused
  (`Integrity check failed`), and so is a remote module the lock does not
  list (`The lockfile is out of date`). Without a `deno.lock`, remote
  imports are refused the same way and a provider importing only local
  modules (its boundary, `code` dirs, a local SDK checkout mapped in
  `deno.json`) runs as before. The engine adds the way out to the worker's
  start failure: pin the module with `deno install --entrypoint <the
  provider's mod.ts>` and commit `deno.lock`, or re-fetch the cache with
  `deno install --reload --entrypoint …` when the integrity check fails.
  Synth keeps `--no-lock` ([06 § Deno](06-synth-rpc.md): it never writes
  `deno.lock`); checking the program's own remote modules is out of
  this decision's scope.

## Import boundary

The fingerprint covers the **declared** boundary, not "whatever the code
imports", so the host refuses imports from outside it:

- allowed: the boundary (and `code` dirs), the standard library, installed
  third-party packages (pinned by the project lockfile hash, below), the
  provider SDK;
- refused: any module whose file resolves under the project root but outside
  the boundary — `ProviderImportOutsideBoundary`, naming the importing file,
  the module, and the two ways out (move it into the boundary, or list its
  directory in `code`).

Python enforces it in the host's import hook (checked at import time, before
the module runs); Deno by walking the module graph before serving (a dynamic
`import()` outside is refused by the read allowance anyway). The same check
runs for `bdz.Command` callables (their module must be under a `code` dir).

**(PP5, as implemented — Deno)** The read allowance is the boundary: the
host imports the boundary's `mod.ts` dynamically, and Deno checks every
local module of that graph (and of any later `import()`) against
`--allow-read` before it runs — measured with Deno 2.9: a project file
outside the boundary and the `code` dirs is refused at load. No separate
graph walk (`deno info` would need `--allow-run`). The host turns the
refusal into `ProviderImportOutsideBoundary`, worded as Python's
(`project provider <kind>: <importer> imports <file>, a project file outside
its boundary (<boundary>): ProviderImportOutsideBoundary — … Move it into
<boundary>, or list its directory in code (code = ["<dir>"]) …`), and the
worker exits at load (code 2, before its handshake: the engine reports the
worker's stderr). The host's own modules and the SDK are Deno's main
module graph (no read needed); a provider importing
`@buldoz-dev/buldoz/provider` gets the instance the host loaded.

**(PP3, as implemented — Python)** A `sys.meta_path` finder placed first
resolves each import through the other finders and raises
`ProviderImportOutsideBoundary` (an `ImportError`) for a module whose file
is under the project root, outside the boundary and the `code` dirs, and
not under the interpreter's prefixes or site directories (so a `.venv`
inside the project counts as installed). The message names the importing
file, the module and its file, and the two ways out (`Move it into
<boundary>, or list its directory in code (code = ["<dir>"])`). The
project root is appended to `sys.path`, so a `code` dir's modules import
by their path under the root, as in the program (`code = ["ops"]` →
`import ops.seed`); the boundary package itself is loaded by file location
(`buldoz_project_<kind>`). A refused import at load stops the worker; one
inside an operation (a lazy import) is that operation's `Fatal`.

Limitation, stated in the docs: the engine hashes the project **lockfile**
(`uv.lock`, `deno.lock`, `package-lock.json`), not the installed
environment; an environment drifted from its lockfile is not detected.
**(decided 12-23, PP5-4)** Except a Deno provider's remote modules: Deno
checks them against `deno.lock` at load
([§ Allowances](#allowances), `--frozen`), so a cache drifted from the lock
is refused.

## Fingerprint and lock

`buldoz.lock`'s `providers.<kind>` entry takes a **project** shape (instead
of `source`/`version`/`hashes`):

```jsonc
"providers": {
  "hooks": {
    "project": "providers/hooks",
    "code_dirs": [],                       // the entry's `code`
    "runtime": "python 3.13.1",            // interpreter that runs the worker
    "sdk": "buldoz-provider 0.4.0",        // provider SDK version
    "code": "sha256:…",                    // manifest hash of the boundary + code dirs
    "deps": "sha256:…",                    // hash of the project lockfile bytes; null when none
    "fingerprint": "sha256:…"              // see below
  }
}
```

- `code` = `sha256(JCS(manifest))` where the manifest is the **canonical
  source manifest** of [U8](../../plan/utilities.md#u8-content-addressed-assets):
  sorted `(relative path, exec bit, sha256(content))` over every file under
  the boundary and the `code` dirs, excluding directories named
  `__pycache__`, `node_modules` or starting with `.`, and `*.pyc` files.
  mtime, OS and checkout path play no part.
- **(PP4)** For an SDK built-in, the manifest also covers the built-in's
  package (its files listed as `buldoz:<name>/<relative path>`, same
  exclusions): editing the SDK's copy changes `code` even when `sdk`
  (the version) does not.
- **(PP5)** A Deno provider: `runtime` = `deno <version>` (`deno
  --version` of the engine's Deno, `BULDOZ_DENO` else `PATH` — the runtime
  binary, not the provider's code: no worker starts); `sdk` =
  `@buldoz-dev/buldoz <version>` as the project's `deno.json` maps
  `@buldoz-dev/buldoz/provider-host` (a `jsr:` mapping gives its version
  requirement; a local checkout the version in its own `deno.json`, never
  its path); `deps` = `deno.lock` (else `package-lock.json`; `uv.lock` is
  not a Deno worker's). A Deno provider without the project's `deno.json`
  mapping the package is a configuration error.
- `fingerprint` = `sha256(JCS([project, code_dirs, code, deps, runtime, sdk]))`.
  A runtime or SDK upgrade changes it — on purpose: the worker's behaviour
  may change with either, and the diff is one reviewable line.
- **Where it is pinned and checked**:

  | Place | Rule |
  |---|---|
  | `buldoz.lock` `providers.<kind>` | resolve mode writes it; `--locked` refuses a mismatch **before starting the worker** ([§ Types and the registry](#types-and-the-registry)). |
  | `buldoz.lock` `registries.<ns>` | the generated bundle's root, `version` = the fingerprint. |
  | IR `registries.<ns>` | the bundle root, as for any namespace. |
  | plan `inputs.providers.<kind>` | the fingerprint (where packaged providers pin a binary hash, [08 § Artifact](08-plan.md#artifact)). **Plan→apply refusal**: apply recomputes it from the checkout and refuses a mismatch before any call and before the worker starts — the plan is applied with exactly the code it was made with. |
  | state rows | the fingerprint that last applied the row ([§ State](#state)). |

- **The plan file is self-sufficient, the code is not in it.** Applying a
  plan with project-provider actions needs the project checkout (the
  boundary at the pinned fingerprint) on the applying machine — the stated
  exception to [08](08-plan.md#principles)'s "never needs the program": no
  synth runs, but the worker's code must be present, exactly as a packaged
  provider's binary must be installable. The fingerprint check is what makes
  that safe. The same holds for `bdz destroy` and for deleting rows whose
  node left the program: the declaration and the code must still exist
  (refused naming the provider otherwise).
- **(PP3, as implemented)** `bdz apply <plan>` only fingerprints the
  checkout's project providers: no bundle is generated (the plan embeds the
  entries), no worker starts and `buldoz.lock` is not written before the
  plan's pin is checked (08 § Apply step 3). A mismatch is
  `planfile.provider_changed` — "project provider '<kind>' (<boundary>):
  its code changed since the plan was made (fingerprint now …, the plan's
  …); no worker was started" — with no call made; restoring the code makes
  the same plan apply.

## Plan and apply semantics

Nothing new: a project provider is a backend. Diffs are the three-way table
of [03](03-state.md#three-way-diff) with the entry's normalizers and
defaults; actions are journaled with the write protocol
([03 § Write protocol](03-state.md#write-protocol)); crash points and
recover apply; `replace_on`, `protect`, `retain_on_delete`, `depends_on`,
timeouts, aliases and moves within a stack work unchanged; `--strict`,
`--target`, plan files, the observation and secrets checks of
[08 § Apply](08-plan.md#apply) apply as to any type.

Provider-specific points:

- **Ownership** defaults to `state_only` ([02 § Ownership strategy](02-registry.md#ownership-strategy)):
  the state row is the proof, `rebuild` reports the rows as not recoverable
  and keeps them. A type that declares `tags` ownership (its `read`/search
  can filter by the markers) gets `by_owner` observe and rebuild like any
  tagged type.
- **Identity** defaults to `assigned: provider` (the create returns the
  identifier); pids are `<kind>/<type>/<JCS of the identity attributes>`
  (the engine-built format of [05 § Operation mapping](05-backend.md#operation-mapping),
  with no account/region parts unless the provider declares
  `identity_config`).
- **Adopt / import** work for observable types (`read` serves `import`);
  refused for not-observable ones (below).
- **Moves between stacks**: allowed for `tags`-ownership types (the marker
  rewrite has something to rewrite); a `state_only` type moves with the row
  only, markers step skipped ([14](14-stack-moves.md)).

### Not observable resources

A type whose provider has no `read` compiles to an entry with
`observe.selectors: []` — **not observable**, the honest version of what
`null_resource` + provisioners always were:

- the planner never reads it: `O := A`, the diff is desired vs applied
  two-way; **no drift, ever**, and `--strict` has nothing to fail on;
- `bdz refresh` and the plan's refresh skip it; the apply-time observation
  check ([08 § Apply](08-plan.md#apply) step 5) skips its actions;
- `adopt` / `import` are refused (`plan.not_observable`): there is nothing
  to read;
- `rebuild` keeps its rows (`state_only` already does);
- the plan marks such actions `not observable` so a reviewer knows the
  engine is trusting the row.

**Recover** deviates from the default rules, because an interrupted
operation on an unobservable resource can be neither verified nor safely
re-sent, and may have had side effects:

| Interrupted | Resolution |
|---|---|
| create, update | entry `abandoned`, row kept **`tainted`** (reason `action interrupted`). Recover itself never re-runs anything ([03 § Recover](03-state.md#recover) still holds: it only fixes state); the **next plan** shows a visible `replace` (reason `action interrupted`) — delete first (cleanup), then create. |
| delete | entry `abandoned`, row back to its prior status; the next plan deletes again. Delete handlers MUST therefore be idempotent (the SDK docs and `bdz.Command`'s say so). |

## State

Rows of a project provider's types add two columns to
[03 § resources](03-state.md#resources):

| Column | Meaning |
|---|---|
| `provider_fingerprint` | The fingerprint of the code that last applied the row (provenance; `bdz state show` prints it). There is **no old-code replay**: the current code acts on rows older code wrote. |
| `provider_schema` | The type's declared `schema_version` at last apply. |

**Schema upgrades.** A breaking change to a type's state shape bumps its
`schema_version` and implements `upgrade(state, from_version)`, exactly
Terraform's model: when a row's `provider_schema` is older than the declared
version, the engine calls the worker's upgrade (tfplugin6
`UpgradeResourceState`, which the host already serves) on the row's
`applied_inputs` and `private` before diffing, and writes the upgraded form
with the row's next write. A row **newer** than the declared version is
refused ("provider code older than its state"). A shape change without a
version bump is on the author — the plan will show it as a change, never
silently coerce.

**(PP2, as implemented)** The declared version is the compiled entry's
`schema_version` (pinned in the bundle and the plan, so a plan file needs
no worker to know it). `UpgradeResourceState` gets `type_name`, the
recorded `version` and `raw_state.json` = the row's applied inputs over its
last observed values (one flat map, markers as they are); the host calls
`upgrade(state, from_version)` once (from the recorded version straight to
the current one: chaining versions is the author's) and answers the map.
The engine takes its non-output values as `applied_inputs` (unless the row
is `applied_unknown`) and all of it as `observed`; an identifier output it
changed changes the row's identifier and pid. `private` passes unchanged
(the SDK's resources have none). The run plans with the upgraded rows
(a warning per row); an apply writes them first, under its leases, as
observation-only writes ([08 § Planner rules](08-plan.md#planner-rules));
so a plan after that apply calls no upgrade.

## Secrets

The classes of [15 § Storage classes](15-secrets.md#storage-classes) apply
unchanged:

- a **sensitive input** (a `secret` ref, a marked literal) reaches the
  worker only inside the `apply` call that needs it, in memory; the row
  keeps the HMAC; the worker's logs are redacted;
- a **sensitive declared output** is the *generated* class: an `enc` field,
  or a **sink** when the node declares one (`sinks=` — the sink write goes
  through the backend owning the URI, never through the project provider);
  an output the **program** marks (the node's `sensitive_paths`,
  `additional_secret_outputs`) is sealed the same way, whatever the
  provider says (15 § Sensitivity; decided 12-23, PP4-4);
- a lookup-style result that is sensitive is refused unless it is a
  `secret` ref, as everywhere (SC-06).

**(PP3, as implemented)** The host's stdout/stderr write through a
redactor holding every sensitive value the worker has seen — the sensitive
inputs of each apply (before the provider runs) and the sensitive outputs
it returned (from then on) — replaced by `<redacted>` (values shorter than
4 characters are left alone); the engine's redactor then applies to the
captured lines ([§ The worker](#the-worker)).

**Secrets for a delete (decided 12-23, PP4-1).** A project provider's
delete gets the row's secret refs back: when the engine sends `prior` to a
project provider's delete, it re-resolves every HMAC marker of
`prior.applied` that keeps its `ref` (a `secret` ref input) through the
run's secret store, at delete time, and sends the plaintext in memory, as
for a create — never stored, added to the run's redactor. This is the one
exception to [05 § apply](05-backend.md#applyrequest--done--pending--error)'s "`Prior.applied`: sensitive values
are HMACs, never plaintext", for project providers only (a packaged
provider's delete keeps the HMACs: its delete needs the identifier, not
the secrets). The current value of the ref is sent (a rotated secret gives
its new value: the row's HMAC is not compared). A ref the store cannot
resolve fails the delete (`Fatal`, `SecretUnavailable`, naming the ref and
the input); a marker without `ref` (a sensitive literal or a value derived
from secrets) is sent as plaintext when the program still has it this run,
else stays a marker, which the provider receives as such
(`bdz.Command` refuses to run a delete with one, below).

## Permissions and credentials

By default a project provider needs **nothing**: no cloud identity, no
requirement — `bdz permissions show` reports its backend with empty
requirements (coverage `registry`, from entries whose `api_calls` are
empty). A provider that does call a cloud (through `pass_env` credentials,
decided above) SHOULD declare `api_calls` strings per operation in its entries, so
[18](18-permissions.md#where-requirements-come-from)'s registry level
reports them; serving the full `permissions` capability from the SDK is
possible later, not required.

## `bdz.Command`, the first built-in

`bdz.Command` ships with the provider SDK as a **ready-made project
provider** — one mechanism, the familiar entry point (Pulumi's
`command.local.Command`, Terraform's `null_resource` + `local-exec`,
[U6](../../plan/utilities.md#u6-command-) as decided in
[D3 amended](../../plan/utilities.md#decided-antoine-2026-12-19)). This
section is normative for it.

**Declaration and use:**

```toml
[providers]
cmd = { project = "buldoz:command", code = ["ops"] }   # allow.run is implied by this built-in
```

```python
from buldoz.command import Command   # emits a <kind>:Command node (kind: the entry with project = "buldoz:command")

seed = Command("seed-db",
    create=["./seed.sh", db.endpoint],          # argv (no shell) — or "…" (run with /bin/sh -c), or a callable
    delete=["./unseed.sh"],                     # relative to dir
    environment={"PGPASSWORD": buldoz.secret_ref("ssm:/db/password")},
    dir="ops",
    triggers=[db.endpoint, schema_hash])
```

**Inputs** (the registry entry the SDK declares):

| Input | Meaning |
|---|---|
| `create` | Required. An argv list (executed directly, no shell), a string (run with `/bin/sh -c`, `interpreter=` to override), or a **callable**. A callable is recorded as `{"call": "module:function"}`; its module MUST lie under a `code` dir (fingerprinted, import-boundary checked) and is imported and called in the worker. |
| `update` | Optional, same forms. Present: input changes plan an `update` that runs it. Absent: the front-end sets `lifecycle.replace_on_paths` over every input, so **any change replaces** (delete, then create) — `triggers` semantics for the inputs themselves. |
| `delete` | Optional, same forms. Runs on delete and on the delete half of a replace; kept in the row's `applied_inputs`, so it runs after the node leaves the program (the `prior` of the delete call carries it). MUST be idempotent. Absent: delete is state-only. |
| `triggers` | Any values (refs, file hashes); front-end sugar for `lifecycle.replace_on` — a change plans a replace, and the plan names the trigger as the reason. |
| `environment` | Map of name → value or `secret` ref; refs resolved at apply, in the worker's memory only (the row keeps HMACs). |
| `dir` | Working directory, relative to the project root; default the root. |

**Semantics:**

- **Not observable** ([§ Not observable resources](#not-observable-resources)):
  no read, no drift, no rebuild from the cloud; created once, run again only
  when its inputs or triggers change. The plan says so.
- The command text is an ordinary input: a change is a visible plan diff;
  the code behind a callable (and the SDK's own code) is pinned by the
  fingerprint in the lock. Together, nothing a `Command` runs can change
  without a reviewable diff.
- A non-zero exit is `Fatal` (no retry), with the exit code and a redacted
  stderr tail in the error; the action's deadline
  (`lifecycle.timeouts`, default `PT10M` per op) kills the process
  (`Transient` is never used: the engine must not re-run a command on its
  own). A crash mid-command follows the not-observable recover rule: row
  `tainted`, the next plan shows the replace, the delete command runs first.
- **Outputs** `stdout` and `stderr` are **recorded, not referencable**:
  shown in the apply output (folded; whole with `-v`), stored in the row as
  their sha256 digests (change detection and audit, never the text —
  commands can be huge), `(sensitive)` when listed in
  `additional_secret_outputs` (then even the display is redacted). A ref to
  them is refused at synth with the nudge: a result the program needs is a
  data source ([06 § User data sources](06-synth-rpc.md#user-data-sources),
  D6); a script that manages something with state deserves its own project
  provider with a real `read` — then drift, import and rebuild exist.
- Runs in the project-provider worker with `allow.run` (implied by the
  built-in) and the declared environment; the synth sandbox stays strict.

**(PP4, as implemented)** buldoz-python `buldoz_provider.builtins.command`
(the provider) and `buldoz.command` (the wrapper); its user docs and the
migration notes are buldoz-python `docs/command.md`.

- **The entry** (`<kind>:Command`): inputs `create` (required), `update`,
  `delete` (any JSON value: argv list, string, `{"call": …}`),
  `environment` (map), `dir` (string), `interpreter` (list, default
  `["/bin/sh", "-c"]`), `secret_outputs` (below); outputs `id` (random,
  the identifier), `stdout`, `stderr`; `observe.selectors: []` (not
  observable), `timeouts` `PT10M` for create, update and delete, and
  `cbd_default: false` — **a replace runs the delete command, then the
  create command** (the 12 § A6 default would create first; a command
  pair is cleanup-then-setup, as `null_resource`'s).
- **The wrapper** `buldoz.command.Command(name, create=…, update=…,
  delete=…, environment=…, dir=…, interpreter=…, triggers=…, opts=…,
  key=…)` emits the node in the namespace whose hello entry the engine
  marks `"builtin": "command"` (06 § Methods; the only one, or the
  namespace of `opts.provider`; none → `fe.no_provider` naming the
  `[providers]` line to add); `buldoz.providers.<kind>.Command` is the same
  class. Without `update=` it puts every input in
  `lifecycle.replace_on_paths`; `triggers` become `lifecycle.replace_on`
  entries (a sensitive literal refused, `fe.sensitive_literal`). A
  function is recorded as `{"call": "<module>:<qualname>"}` when it is a
  module-level function of a module under a `code` dir (hello's `code`,
  absolute paths); one defined in the program, nested, a lambda, or
  outside the `code` dirs is refused at synth (`fe.invalid_value`).
  `c.stdout` / `c.stderr` raise `fe.not_referencable` with the
  data-source / project-provider nudge (12 § A7).
- **Running** (the worker): argv runs directly; a string runs as
  `interpreter + [string]`; the command inherits the worker's environment
  (allowlist + `pass_env`/`env`) without the go-plugin and `BULDOZ_*`
  variables, plus `environment`; `dir` must stay under the root (else
  `Invalid`); stdin is `/dev/null`; each command gets its own session, so
  the deadline (`ApplyRequest.deadline`) kills its whole process group —
  `Fatal` (`DeadlineExceeded`). A non-zero exit is `Fatal`
  (`CommandFailed`) quoting the last 20 stderr lines (redacted by the
  host's and then the engine's redactor). Each output line goes to the
  worker's log as `<op> \`<command>\` stdout: <line>` (the engine's `-v`
  lines). A callable is imported in the worker, refused unless its module
  file is under a `code` dir (`CallableOutsideCode`; a project file
  outside them is already refused by the import boundary,
  `CallableRefused`), and called with a `Call` (`op`, `environment`,
  `dir`, `prior`, `log`, `tmp`, `deadline`); it returns `None` or the text
  recorded as its stdout. An update without an update command (a node not
  built by the wrapper) records the inputs and runs nothing.
- **Delete** runs `prior["delete"]` with `prior`'s `environment`,
  `dir` and `interpreter`. **(decided 12-23, PP4-1)** A secret ref in
  `environment` comes back resolved ([§ Secrets](#secrets)), so the delete
  command gets the value the create had (its current value). A value the
  engine could not give back (still an HMAC marker in `prior`) is refused:
  the delete fails `Fatal` (`SecretUnavailable`) naming the variable,
  instead of running without it.
- **`additional_secret_outputs=["stdout"]`**: the wrapper adds the node's
  `sensitive_paths` as usual and sets the input `secret_outputs:
  ["stdout"]` (under `lifecycle.ignore_changes`: changing it never runs
  anything). The worker then logs only `<redacted> (N bytes,
  sensitive)`, redacts the error's stderr tail when `stderr` is listed,
  and returns the digest as `project.Secret`: the row keeps it as an
  `enc` field. **(decided 12-23, PP4-4)** The executor seals the outputs
  the node's `sensitive_paths` names anyway, for every provider; the
  worker's `project.Secret` stays (its redaction of the display is the
  provider's) and the value is sealed once: an output already an `enc`
  field is kept as it is.
- **Display (decided 12-23, PP4-2)**: under each `Command` action the
  default apply output shows the last 5 lines of what the command printed
  (`… N earlier lines (-v shows them all)` above them when there are
  more); `-v` shows every line as it comes; `--json` gives them as `log`
  events carrying the action's `action` id and `address`. A sensitive
  stdout/stderr stays `<redacted> (N bytes, sensitive)` everywhere.
- **Replace reasons (decided 12-23, PP4-3)**: a trigger change plans
  `replace: trigger <n> (<label>) changed` — `<n>` the 1-based entry of
  `triggers` (of `lifecycle.replace_on` for any node), `<label>` the
  trigger's ref (`db.endpoint`), secret ref, `sensitive`, or its value
  shortened; an entry added or removed is named as such. The row keeps
  one hash per entry (03 `replace_on_hashes`).

- **The TypeScript wrapper (decided 12-23, PP5-2).** buldoz-javascript
  `@buldoz-dev/buldoz/command`: `new Command(name, {create, update,
  delete, environment, dir, interpreter, triggers}, opts?)` emits the same
  node as the Python wrapper for the same program (the shared front-end
  cases `command-*` check the IR): argv (`string[]`) and shell (`string`)
  forms, `triggers` as `lifecycle.replace_on`, every input in
  `lifecycle.replace_on_paths` without `update` (merged with
  `opts.replaceOnChanges`), `opts.additionalSecretOutputs: ["stdout"]` as
  Python's `additional_secret_outputs`, `stdout`/`stderr` refs refused
  (`fe.not_referencable`), the same `fe.no_provider` / ambiguity errors.
  **No callables**: a function given as a command is refused at synth
  (`fe.invalid_value`) — the built-in is Python's, and there is no Deno
  built-in host running TypeScript `code` dirs.

**Open questions (PP4)**, all decided 12-23 (the notes above):

1. *Secrets for a delete command.* **Decided:** a project provider's
   delete gets the row's secret refs re-resolved at delete time
   ([§ Secrets](#secrets)); 05 § Prior says so for project providers.
2. *Folded output in the default apply display.* **Decided:** engine-side
   capture of the worker's lines per action, no protocol change; a folded
   tail of 5 lines under the action, all of it with `-v`, `log` events
   with `--json` ([§ The worker](#the-worker), 13 § Output).
3. *Naming which trigger changed.* **Decided:** one hash per entry in the
   row (03 `replace_on_hashes`); a row with the old single hash compares
   as "some trigger changed" once and is rewritten per entry by the next
   apply. Holds for every `replace_on`, not only `bdz.Command`'s.
4. *`additional_secret_outputs` on outputs in general.* **Decided:** the
   executor seals every output named by the node's `sensitive_paths`, sent
   or not, for every provider (15 § Sensitivity); `bdz.Command` keeps its
   `project.Secret` without double sealing.

## Migration

| From | To | Notes |
|---|---|---|
| `null_resource` / `terraform_data` + `triggers` only | no node: consumers' `replace_on` | already decided ([utilities § 2](../../plan/utilities.md#2-null-and-terraform_data)); the importer seeds `replace_on_hashes`. |
| `null_resource` + `local-exec` provisioner | `bdz.Command` | `command` → `create` (string form keeps shell semantics; `interpreter` maps), `when = destroy` → `delete`, `environment` → `environment` (secrets become refs), `working_dir` → `dir`, `triggers` → `triggers`. On-destroy provisioners now run after the node leaves the program (the row keeps the delete command) — terraform#13549 solved by design. `when = update` → `update`. |
| Pulumi dynamic providers (`pulumi.dynamic.ResourceProvider`) | a project provider | `create`/`read`/`update`/`delete` map one to one; `check` → `check` + the declared schema; `diff` disappears (the engine diffs with the entry: `create_only`, normalizers). The serialized-closure model disappears too: code is pinned by fingerprint in the lock, not captured into state — nothing secret or stale ever lives in a state file. |
| scottwinkler/shell (`shell_script`) | a project provider (or `bdz.Command` when there is no state) | `lifecycle_commands` create/read/update/delete map one to one; its JSON-on-stdout state becomes declared outputs; `read` makes the type observable, so drift works where the shell provider only re-read on refresh. |
| `external` as a pseudo-resource | `bdz.Command` or a project provider | reads stay data sources (D6, [U7](../../plan/utilities.md#u7-engine-lookups-pinned-in-the-lock)); only effects belong here. |

## Conformance (`PP-`)

Contract kit reuse first: a **sample project provider lives in the
conformance suite** (the engine repository never depends on a provider
repository; the suite's sample plays the role the fake plays for packaged
providers, [07 § Fake backend](07-conformance.md#fake-backend)) — one
observable type, one not-observable one, one with a sensitive output, plus
`bdz.Command` through a pinned buldoz-python.

| ID | Test |
|---|---|
| PP-01 | Declaration and bundle: a Python project provider declared with `project =` resolves — worker started once, entries validated against `registry-entry.schema.json`, bundle written and cached, root pinned in IR and lock, fingerprint in `providers.<kind>` — and the front-end builds its classes from the bundle; building twice from the same code gives the same root, bit for bit; `project` outside the root, or next to `source`, refused. |
| PP-02 | Contract: the sample provider passes the contract kit (CF-02, both services); a full run of its types converges (create, update, replace, delete, plan empty after each apply); errors raised in the provider map to their taxonomy classes; worker crash at C2 on a create of the observable type → recover per [03](03-state.md#recover), no duplicate. |
| PP-03 | Fingerprint: editing one byte of one file in the boundary (content, not mtime) changes `code` and the fingerprint; the same tree at another path and on another machine gives the same fingerprint; `__pycache__` and `.pyc` do not count; editing the project lockfile changes `deps`; a runtime or SDK version change changes the fingerprint. |
| PP-04 | Stale code refused: `--locked` with a fingerprint differing from the lock → refused naming the provider, **no worker process spawned** (marker file absent); resolve mode re-resolves and the lock diff shows it. A plan file applied after the boundary changed → refused before any call and before the worker starts; restored → the same plan applies. |
| PP-05 | Import boundary: a provider module importing a project file outside the boundary → refused at load, naming the file and both ways out; stdlib and installed third-party imports pass; a `code` dir makes its modules importable and fingerprinted. |
| PP-06 | State: an applied row records `provider_fingerprint` and `provider_schema`; bumping `schema_version` with an `upgrade` → the next plan upgrades the row once (worker's `UpgradeResourceState` called with the recorded version) and is empty; a row whose `provider_schema` is newer than the declared version → refused. |
| PP-07 | Not observable: the type without `read` is never observed (call log: no observe, no apply-time observation check for it), diffs D vs A, never drifts, passes `--strict`, is skipped by `bdz refresh`; `adopt`/`import` refused (`plan.not_observable`); rebuild keeps its rows; the plan marks its actions `not observable`. |
| PP-08 | Observable type: out-of-band change through the provider's own store → drift reverted by default, `--strict` exit 3; with declared `tags` ownership, rebuild restores the rows; `state_only` types are reported not recoverable and kept. |
| PP-09 | Secrets: a `secret` ref input reaches the worker only in the apply call (call log), the row holds the HMAC; a sensitive declared output lands as an `enc` field (sink variant: `put_secret` through the sink's backend, not the worker); SC-05-style grep over store, journal, plan file, lock, logs **and the worker's captured stdout/stderr** finds no plaintext. |
| PP-10 | Allowances: default — the Deno worker's command line denies net/run/ffi/sys, reads only the boundary + temp dir (PP5: + its socket and declaration; net: only its socket) and checks remote modules against `deno.lock` (`--lock --frozen`, decided 12-23); with a real Deno, a cached remote module that differs from the lock (or one the lock lacks) is refused with the way out; the Python guard refuses `subprocess` without `allow.run` and sockets without `allow.net`, each with a message naming the `allow` key; declared allowances appear in the flags / are accepted by the guard. **(PP5)** Every variable the engine passes is readable by a Deno provider without `allow.env`. With a real Deno: each refusal (run, net, write, read, env) names its `allow` key and the declared allowance passes; the go-plugin variables are not readable; a project file outside the boundary is refused at load; the TypeScript and Python SDKs compile the same declaration to the same entry; the contract kit passes against the Deno worker as against the Python host (PP-02's checks and skips). |
| PP-11 | Worker environment and identity: the environment is the allowlist (+ declared `pass_env`/`env`), never `BULDOZ_PASSPHRASE` or another provider's credentials; `UpdateCredentials` is never sent; `whoami` answers the static principal and the identity check passes; calls are recorded with their phase. |
| PP-12 | `bdz.Command`: create runs the argv once (exit 0), second plan empty; a `triggers` change plans a replace naming the trigger (`trigger <n> (<label>) changed`, one hash per trigger in the row; an old single-hash row: "some trigger changed" once); with `update=` an input change runs only the update command; without it, any change replaces; node removed from the program → the delete command from the row runs, with its `environment`'s secret refs resolved again; string form goes through the shell, argv form does not; a callable outside the `code` dirs is refused. The TypeScript wrapper gives the Python wrapper's IR (front-end cases `command-*`). |
| PP-13 | `bdz.Command` interrupted: worker killed mid-create → recover closes the entry `abandoned`, row `tainted`, **nothing re-run by recover** (call log); the next plan shows `replace (action interrupted)` and the apply runs delete then create; a non-zero exit is `Fatal` with the redacted stderr tail; the deadline kills a hanging command. |
| PP-14 | `bdz.Command` outputs: `stdout`/`stderr` stored as digests only (never the text), shown folded under the action (last 5 lines) and whole with `-v`, `(sensitive)` when marked; a ref to them is refused at synth with the data-source / real-provider nudge; a secret in `environment` is HMAC in `applied_inputs` and absent from logs. |

## Build order

Each step is usable on its own; none blocks other milestones. The 01/03/05/06/11/12/13
spec deltas and the FE-18 text land with the step that implements them.

| # | Step | Repos | Closes |
|---|---|---|---|
| PP1 | SDK authoring surface + worker host (Python): `project.Resource`, compiled entries, go-plugin server, static `whoami`; engine: declaration, fingerprint, bundle at resolve, lock `providers`/`registries` entries, front-end classes from the bundle | buldoz-python, buldoz | PP-01, PP-03 |
| PP2 | Engine integration: planner/executor/journal/recover over project types, not-observable semantics, state columns + schema upgrades; sample provider in the suite, contract kit run | buldoz | PP-02, PP-06, PP-07, PP-08 |
| PP3 | Enforcement: plan pin + apply refusal, `--locked` refusal before spawn, import boundary, Python guard allowances, worker environment, secrets | buldoz, buldoz-python | PP-04, PP-05, PP-09, PP-10 (Python), PP-11 |
| PP4 | `bdz.Command` (built-in provider, front-end wrapper, callables via `code`), migration notes in the SDK docs; 12 § B9 and FE-18 final text | buldoz-python, buldoz | PP-12, PP-13, PP-14 |
| PP5 | Deno project providers: host under Deno, allowance flags, buldoz-javascript surface — **done** (the "(PP5, as implemented)" notes) | buldoz-javascript, buldoz | PP-10 (Deno) |
| 12-23 | The PP4/PP5 open questions decided 12-23: delete secrets, folded output and action tags, per-trigger hashes, sealing `sensitive_paths` outputs, the TypeScript `Command` wrapper, Deno's `deno.lock` check | buldoz, buldoz-python, buldoz-javascript | PP-10, PP-12, PP-14, SC-02 |

**Open questions (PP5)** (PP5-1, the worker's shape, and PP5-3, `pass_env`
and `allow.env`, were decided 12-22: the native host, a passed variable is
readable; PP5-2 and PP5-4 were decided 12-23):

2. *`bdz.Command` from a Deno program.* **Decided:** a TypeScript
   `Command` wrapper with the Python wrapper's sugar (argv and shell
   forms, `triggers`, `replace_on_paths`, update/delete commands,
   `environment`, `dir`, `additionalSecretOutputs`) and **no TypeScript
   callables** — no Deno built-in host
   ([§ `bdz.Command`](#bdzcommand-the-first-built-in)).
4. *Remote modules.* **Decided:** the Deno worker runs with
   `--lock=<root>/deno.lock --frozen` instead of `--no-lock`: a cached
   module that does not match the lock is refused; without a `deno.lock`
   remote imports are refused and local-only providers run
   ([§ Allowances](#allowances)). Measured in the suite with a crafted
   cache entry (no network).

**Parity with the Python host (PP5)**: the contract kit passes the same
checks (late tag and LRO skipped by both: no such role for a project
provider). Known differences: the Python host's `ObserveBatch` crashes the
stream on a `children_of` selector (an index error) where the Deno host
answers `Invalid`/`NotSupported` (never sent: no project type has
collections); error messages name JavaScript types (`an array`, `an
object`) where Python's name Python's (`list`, `dict`); what the provider
writes straight to `Deno.stdout`/`Deno.stderr` (not through `console`)
bypasses the redactor, as `os.write(2, …)` does in Python; `GRPCStdio`
and the broker are as minimal as the Python SDK's.

## Decisions (Antoine, 2026-12-21)

1. **Namespacing: one namespace per project provider**, named by its
   `[providers]` key (`dbgrants:Grant`), like installed providers. Renaming
   the key is a move ([14](14-stack-moves.md) applies as for any type
   rename).
2. **Allowances: deny everything by default** — no network, no process
   spawning, reads limited to the declared `code` directories and the
   worker's tmp; every opt-in is declared in `allow = {...}` and visible in
   review. `bdz.Command` declares `run = true`. **(12-22, PP5)** Under
   Deno, `pass_env` implies `allow.env`: a variable the engine passes
   (`pass_env`, `env`) is readable without listing it again.
3. **Cloud credentials: v1 is `pass_env` only.** No per-phase
   `UpdateCredentials` for project providers; needing real per-phase cloud
   credentials is the sign to become an installed provider. Revisited on
   demand.
4. **One worker per declared provider.** No pooled host: allowances,
   fingerprints and crash blast radius stay per provider.
5. **(12-22, PP5) No Python in a Deno provider's path.** The Deno worker
   is the provider process: the go-plugin handshake, AutoMTLS and the
   provider protocol are served by `@buldoz-dev/buldoz/provider-host`
   itself (§ The worker).
6. **(12-23) The PP4 and PP5 open questions.** A project provider's
   delete gets the row's secret refs re-resolved (PP4-1); each command's
   output is folded under its action, captured engine side (PP4-2); the
   row keeps one hash per trigger and the reason names it (PP4-3); the
   executor seals every output named by `sensitive_paths`, for every
   provider (PP4-4); a TypeScript `Command` wrapper without callables
   (PP5-2); the Deno worker checks remote modules against `deno.lock`
   (PP5-4).
