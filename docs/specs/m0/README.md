# M0 — Frozen contracts

M0 freezes the contracts the engine is built against. Nothing here describes
how the engine is written; it describes what crosses each boundary and what
must hold true about it. The AWS needs (composite sub-steps, tag-on-create,
per-type ownership strategy) are built in from the start, so that M2 does not
reopen these documents.

| Doc | Contract | Consumers |
|---|---|---|
| [01-ir.md](01-ir.md) + [ir.schema.json](ir.schema.json) | Program output: the resource graph | front-end, planner, policies |
| [02-registry.md](02-registry.md) | Per-type metadata the engine needs (identity, ownership, composites, collections) | planner, backends, rebuild |
| [03-state.md](03-state.md) | State tables, write protocol, recover, rebuild, migrations | engine, `state` commands |
| [04-state-store.md](04-state-store.md) | Store interface + SQLite and S3 layouts | engine, store impls |
| [05-backend.md](05-backend.md) | Backend operations, error taxonomy, wire protocol (tfplugin6 + `buldoz.v1` extension) | engine, all providers |
| [06-synth-rpc.md](06-synth-rpc.md) | Sandboxed synth ↔ engine channel, lock file | front-end, engine |
| [07-conformance.md](07-conformance.md) | The test list every implementation must pass, incl. the fake backend | everyone |
| [08-plan.md](08-plan.md) | Plan artifact, preconditions, unknowns and envelopes, apply checks (open question 1) | planner, executor, CI |
| [09-drift.md](09-drift.md) | Drift reverted by default, `--strict` fails on drift; refresh modes and freshness (open question 3) | planner, CI |
| [10-credentials.md](10-credentials.md) | One identity per phase, kept out of the IR; `whoami` account check; expiry (open question 4) | engine, backends, CI |
| [11-registry-format.md](11-registry-format.md) | Layers and overlays, content-hashed bundles loaded per type, pinning, normalizer catalog (open question 2) | registry build, engine |
| [12-frontend.md](12-frontend.md) | Front-end: language-neutral contract (addresses, tokens, `apply`, autonaming, options, error codes, the cases every front-end passes) + Pulumi-style Python binding + TypeScript binding (Deno) | users, front-ends |
| [13-cli-config.md](13-cli-config.md) | `buldoz.toml`, environments, precedence, `bdz` commands, `--target`, exit codes | users, CI |
| [14-stack-moves.md](14-stack-moves.md) | Moves between stacks: destination-driven aliases, `moved_out`, ordered leases, journaled move protocol and recover (open question 5) | planner, executor, recover |
| [15-secrets.md](15-secrets.md) | Sensitivity marks, HMAC / encrypted fields / sinks, per-stack keys, `full` mode, redaction | engine, stores |
| [16-remote-values.md](16-remote-values.md) | Values from other stacks: exports as pointers read live (same store), cloud publishing (across stores/tools), readers | users, engine |
| [17-reconciler.md](17-reconciler.md) | **(proposal, M6)** Reconciler ("Argo CD mode"): triggers, per-stack FIFO queue, iteration state machine, holds/gate/approvals, yield and continuation, outbox fan-out, status and health | reconciler runtime, engine, users |
| [18-permissions.md](18-permissions.md) | **(proposal, M7)** Least-privilege permissions: neutral requirement model (phase, native action, resource selector, ownership-tag conditions, why), stack and plan modes, optional `permissions` / render / check backend capability, `bdz permissions show\|policy\|check`, pre-apply check; AWS realization from the Service Authorization Reference | engine, providers, users, CI |
| [19-project-providers.md](19-project-providers.md) | **(proposal, design; PP1–PP5 built)** Project providers (utilities D3): providers written in the project's own code, run by the engine over the one wire protocol via an SDK host worker; declared in `buldoz.toml`, code fingerprint pinned in the lock and the plan, bundle generated from the declared schema, not-observable resources, `bdz.Command` as the first built-in | engine, SDKs, users |
| [20-provider-functions.md](20-provider-functions.md) | **(proposal, design; FN1 landed: function entries in bundles; FN2: the IR `fn` value, built-in catalog minus `templatefile@1`, plan-time evaluation; FN3: `CallFunctions`, plain fallback, hash check, kit checks; FN4: late binding at apply; FN5: front-ends — `ns.fn.*` stubs, `fn:` lock entries)** Provider functions (utilities D5): pure functions declared in provider schemas, IR `fn` expression nodes, engine evaluation at plan (batched, memoized, unknowns late-bound), synth results through lock-pinned `fn:` lookups, signatures as bundle function entries (typed stubs without starting a provider), `CallFunctions` + the tfplugin `GetFunctions`/`CallFunction` plain path, the built-in `buldoz` functions provider (base64, canonical JSON/YAML, hashes/HMAC, CIDR math, `templatefile@1`, date arithmetic) behind the five-rule line, purity contract + kit checks | engine, providers, front-ends, users |

Machine-readable contracts (validated in CF-01):

| File | Contract | Consumers |
|---|---|---|
| [ir.schema.json](ir.schema.json) | IR (01) | front-ends, engine |
| [registry-entry.schema.json](registry-entry.schema.json) | Compiled registry type entry (02 + 11): paths as arrays, per-property metadata keyed by JSON Pointer, snake_case names, semantic rules | registry build, engine |
| [lock.schema.json](lock.schema.json) | `buldoz.lock`: entries keyed by the derivation rule, providers, registries | engine, CI |
| [plan.schema.json](plan.schema.json) | Plan artifact (08) | planner, executor, CI |
| [function-entry.schema.json](function-entry.schema.json) | Compiled provider-function entry (20 § Function entry, 11 § Build output): ref, positional named params (last may be variadic), return, schemas with nullable types, semantic rules | registry build, engine, front-ends (stubs) |
| [tfmap.schema.json](tfmap.schema.json) | **(proposal, tf-convert C1)** A bundle's Terraform map (`tfmap.json`, 11 § Terraform map): per Terraform type and data source of one provider, the native target (type and extra nodes, a parent's property, a mechanism, or plain), attribute paths and closed transforms, ignored/dropped/state-only attributes, refs, import-ID format, `verified`, `origin`; listed in `files`, outside the root; semantic rules incl. the generated Terraform half of `classic_aliases` | registry build, `bdz convert`, `bdz import terraform` |
| [tf-address-map.schema.json](tf-address-map.schema.json) | **(proposal, tf-convert C1)** `tf-address-map.json`, written by `bdz convert` for `bdz import terraform`: each Terraform address or instance pattern → its nodes (address, type, backend, part), the parent property it was folded into, the address it moved to, or a skip | `bdz convert`, `bdz import terraform` |
| [adopt-file.schema.json](adopt-file.schema.json) | **(decided 12-31, tf-import)** a stack's adoption file (`tf-import/<stack>.json`, `[project] adopt`): address → type, backend and primary identifier, written by `bdz import terraform`, added to the IR as adopts after synth (01 § Adopt) | engine (plan), `bdz import terraform` |
| [permissions.schema.json](permissions.schema.json) | **(proposal, M7.1)** Neutral permission requirements (18): `bdz permissions show --format json` and its `permissions.requirements` event | engine, CI |
| [proto/buldoz/v1/extension.proto](proto/README.md) | `buldoz.v1` extension gRPC service (05) | providers, engine |
| [proto/](proto/README.md) `tfplugin6`, `tfplugin5`, `goplugin` | Terraform plugin protocols and go-plugin services, vendored unmodified (MPL-2.0) (05) | providers, engine |
| [fake-registry/](fake-registry/README.md) | Fixture bundle of the fake provider: 12 types covering every case the suite needs | fake provider, registry loader, suite |
| [fake-tfmap/](fake-tfmap/README.md) | **(tf-convert C1)** Sources of the fake bundle's Terraform map, for the fake's plain twin (`fake_<type>` → `fake:<Type>`, the identity data source → backend facts) | registry build, converter tests |
| [fake-plain/](fake-plain/README.md) | **(tf-convert C1)** The recorded tfplugin schema of the fake's plain twin (`bdz-registry record` format): the converter's provider schema for the fake | converter tests |
| [fake-functions/](fake-functions/README.md) | The fake's declared provider functions: a curated layer of function entries (20) | fake provider, registry build, suite |
| [builtin-functions/](builtin-functions/README.md) | The built-in `buldoz` functions' signatures (20 § Catalog): the layer the engine's own bundle is built from; vectors in `conformance/fixtures/functions/vectors.json` | engines, front-ends (stubs, eager path), suite |
| [examples/](examples/) | Validated examples of each of the above | everyone |

**Decision: contracts are canonical in this repository; language
repositories carry copies.** The JSON schemas, the protos and the
language-neutral test vectors live here only as sources. A language
repository (buldoz-python: the front-end, buldoz-core, the provider SDK)
copies what it needs byte for byte and generates its stubs from the copies,
recording the commit it copied from (buldoz-python: `scripts/sync_contracts.py`,
`CONTRACTS_REV`); it never pins or checks out this repository. This
repository pins each language repository (`BULDOZ_PYTHON_REV`) and its suite
checks that the pinned copies still match the sources
(`conformance/test_python_copies.py`). The same rule holds for any future
language repository.

## Conventions used in all M0 docs

- **MUST / SHOULD / MAY** as in RFC 2119.
- **Canonical JSON** = RFC 8785 (JCS). Every hash in Buldoz is
  `sha256:` + hex of the JCS bytes. Two documents that differ only in key order
  or number formatting hash the same.
- **Paths** into a value are JSON arrays of segments (`["Tags", 0, "Key"]`),
  never dotted strings — property names may contain dots.
- **Durations** are ISO 8601 (`PT30M`). **Timestamps** are RFC 3339 UTC.
- **IDs**: run IDs are ULIDs (time-sortable, used for ordering across runs).
- Every format carries a version field. Readers MUST refuse a major version
  they do not know, and MUST ignore unknown fields within a known major.

## Vocabulary

| Term | Meaning |
|---|---|
| stack | Unit of ownership and locking, same meaning as a Pulumi/CloudFormation/CDK stack. Every owned resource is tagged with it. (Called "scope" before 2026-12-04.) |
| address | Stable logical name of a resource within a stack. |
| pid | Physical identity: (partition, account, region, type, primary identifier). |
| applied | The inputs Buldoz last successfully sent for a resource. |
| observed | What the cloud last reported, with a freshness timestamp. |
| owned tags | Tag keys Buldoz wrote; the only tags it may remove. |
| relevé | An observation pass (bulk or per resource). |
| bornes | The ownership tags. |
| triangulation | The three-way diff desired / applied / observed. |

## Decisions recorded here (beyond the handoff)

These fill gaps the design conversation left open. Each is marked
**(proposal)** in its doc; challenge them before M0 is frozen.

1. The address is provider-independent (`network/subnet:eu-west-3a`, ≤ 256
   chars). Each backend's **ownership codec** writes it into tags/labels:
   verbatim when the provider accepts it (AWS, Azure), a sha256 digest when not
   (GCP labels). pids are backend-defined and opaque to the engine
   ([01](01-ir.md#address), [03](03-state.md#ownership-markers)).
2. Values use a single reserved key `"$t"` for tagged values; literal maps that
   contain `$t` are escaped ([01](01-ir.md#values)).
3. The managed-by marker carries the **store ID**, so two installations using the
   same stack name in one account cannot claim each other's resources ([03](03-state.md#ownership-markers)).
4. S3 store shards resource rows into a fixed number of objects, and every
   object is a chain of immutable generations written with `If-None-Match`
   only (`If-Match` is not atomic on the S3 emulators measured); a shard
   generation is a snapshot or a delta of the rows one write changes
   ([04](04-state-store.md#s3-layout), [delta generations](04-state-store.md#delta-generations));
   such layout changes have their own `meta.layout_version`, apart from
   `state_version` ([03](03-state.md#migrations)).
5. A composite's sub-step is one `apply` call; the engine journals sub-steps,
   the backend never loops over them itself ([05](05-backend.md#composites)).
6. Leases carry a **fencing token**; every state write presents it ([04](04-state-store.md#leases-and-fencing)).
7. The PEP 578 sandbox is a determinism guard, not a security boundary
   ([06](06-synth-rpc.md#sandbox)).
8. Every move (within or between stacks) uses one journaled protocol that
   touches two rows with single-row CAS only; recover decides roll back or
   forward from the object's markers, without calling `apply`
   ([14](14-stack-moves.md#move-protocol)).
9. One wire protocol for every backend: tfplugin6 (OpenTofu 6.10) plus a
   `buldoz.v1` extension service in Buldoz's own providers. One engine
   client with per-operation fallbacks replaces the separate Terraform
   adapter; Buldoz providers also work from OpenTofu/Terraform
   ([05](05-backend.md#wire-protocol)).
10. Nothing sensitive is persisted in clear: given secrets as HMAC (+ ref),
    generated ones as per-field AES-GCM under per-stack KMS-wrapped keys or
    routed to a sink; optional whole-state encryption ([15](15-secrets.md)).
11. **Decided:** no output values stored. Exports are pointers evaluated at
    read time; same-store consumers read live (`stack_reads` in the IR,
    `foreign_rows` in the plan, `readers` for warnings); across stores or
    tools, publish in the cloud ([16](16-remote-values.md)).
12. **Decided:** the Python front-end follows Pulumi's surface (`ResourceOptions`,
    `ComponentResource`, `Provider`, `Config`, `export`, `StackReference`,
    `Output`), property names follow CloudFormation in snake_case; other
    languages implement the same contract ([12](12-frontend.md)).
13. **Decided:** `scope` renamed `stack` everywhere (2026-12-04).
14. `apply` runs on values known at plan time, is traced otherwise; the
    plan rejects a known read that the same plan changes ([12 § A4](12-frontend.md#a4-deferred-functions-apply)).
15. **Decided:** deterministic autonaming from (store, stack, address,
    generation), resolved by the engine at plan ([12 § A5](12-frontend.md#a5-autonaming)).
16. A reconciler adds no engine semantics: one iteration is recover → synth
    → plan → policy → apply; policy only **holds** planned actions or stores
    the whole plan for approval by `plan_hash`; an iteration can span
    invocations by continuing the same plan; cross-stack fan-out follows
    value changes through `readers` via an outbox ([17](17-reconciler.md)).
17. Permissions are cloud-neutral in the engine: a requirement is a phase, an
    opaque provider-native action, a resource selector, conditions (ownership
    markers only where the provider says the cloud enforces them) and a
    `why`; providers contribute through an optional capability (requirements,
    native documents, identity checks) and fall back to the registry's
    `api_calls` ([18](18-permissions.md)).
18. Front-ends are checked against language-neutral cases kept here
    (`conformance/fixtures/frontend-cases`, expected IR or error code;
    errors carry codes, not language exception classes); the TypeScript
    front-end runs under Deno with the engine's permission flags, its
    channel two inherited pipes ([12 § A7, A8, Part C](12-frontend.md),
    [06 § Process model, Deno](06-synth-rpc.md#process-model-deno)).

## Open questions from the handoff

All five now have a doc:

| # | Question | Status |
|---|---|---|
| 1 | Plan artifact, unknown resolving to a replace | proposal, [08](08-plan.md): apply does the approved plan or less; anything larger stops that resource |
| 2 | Registry format, overlays, normalizer catalog | proposal, [11](11-registry-format.md) |
| 3 | Drift policy, freshness | **decided**, [09](09-drift.md): drift reverted by default, `--strict` fails on it |
| 4 | Credentials per phase | proposal, [10](10-credentials.md) |
| 5 | Refactoring: aliases and moves between stacks | proposal, [14](14-stack-moves.md): the destination drives, same store only, no create/delete, no `bdz state move` |

Nothing is left reserved-but-unspecified in M0.
