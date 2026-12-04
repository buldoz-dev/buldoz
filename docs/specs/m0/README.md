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
| [05-backend.md](05-backend.md) | Backend operations, error taxonomy | engine, AWS/fake/TF-adapter backends |
| [06-synth-rpc.md](06-synth-rpc.md) | Sandboxed synth ↔ engine channel, lock file | front-end, engine |
| [07-conformance.md](07-conformance.md) | The test list every implementation must pass, incl. the fake backend | everyone |
| [08-plan.md](08-plan.md) | Plan artifact, preconditions, unknowns and envelopes, apply checks (open question 1) | planner, executor, CI |
| [09-drift.md](09-drift.md) | Drift reverted by default, `--strict` fails on drift; refresh modes and freshness (open question 3) | planner, CI |
| [10-credentials.md](10-credentials.md) | One identity per phase, kept out of the IR; `whoami` account check; expiry (open question 4) | engine, backends, CI |
| [11-registry-format.md](11-registry-format.md) | Layers and overlays, content-hashed bundles loaded per type, pinning, normalizer catalog (open question 2) | registry build, engine |
| [12-frontend.md](12-frontend.md) | Python authoring API: resource classes, addresses, refs, tokens, lookups, tags | users, front-end |
| [13-cli-config.md](13-cli-config.md) | `buldoz.toml`, environments, precedence, `bdz` commands, `--target`, exit codes | users, CI |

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
| scope | Unit of ownership and locking (≈ a stack). Every owned resource is tagged with it. |
| address | Stable logical name of a resource within a scope. |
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
   same scope name in one account cannot claim each other's resources ([03](03-state.md#ownership-markers)).
4. S3 store shards resource rows into a fixed number of objects with group
   commit, instead of one object per row (read cost) or one object per scope
   (contention) ([04](04-state-store.md#s3-layout)).
5. A composite's sub-step is one `apply` call; the engine journals sub-steps,
   the backend never loops over them itself ([05](05-backend.md#composites)).
6. Leases carry a **fencing token**; every state write presents it ([04](04-state-store.md#leases)).
7. The PEP 578 sandbox is a determinism guard, not a security boundary
   ([06](06-synth-rpc.md#sandbox)).

## Out of M0 (still open)

Open question 1 (plan artifact, unknown resolving to a replace) has a
proposal in [08](08-plan.md): apply does the approved plan or less; anything
larger stops that resource. Open question 3 is decided ([09](09-drift.md)):
drift reverted by default, `--strict` fails on it. Open question 4 has a
proposal in [10](10-credentials.md), open question 2 in
[11](11-registry-format.md). Still open: moves between scopes.
M0 leaves hooks for each (fields reserved, behaviour unspecified) and says so
where they appear.
