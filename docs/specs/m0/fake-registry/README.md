# Fake registry bundle (`fake` namespace)

Hand-written fixture: the registry bundle of the fake provider
([07 § Fake backend](../07-conformance.md#fake-backend)). It is the input of
build-order steps 4–5 (fake provider, registry loader) and of every engine
test that names a `fake:*` type. Layout and hashing follow
[11 § Build output](../11-registry-format.md#build-output-bundle); every
entry validates against [registry-entry.schema.json](../registry-entry.schema.json)
and satisfies the semantic rules listed in that schema's description.

```
manifest.json            ns, version, root hash, hashes of the side files, engine compatibility,
                         backend_defaults {"partition": "fake"} (12 § B6)
index.json               type or function ref → entry hash, sorted
types/<hex>.json         one entry per type; file name = entry hash without "sha256:"
functions/<hex>.json     one entry per declared function (20, since FN5), the same naming
normalizers/vectors.json test vectors of every normalizer the entries reference
provenance.json          side table: every entry is layer "curated", hand-written
tfmap.json               the Terraform map of the fake's plain twin (11 § Terraform map), compiled
                         from fake-tfmap/; in manifest.files, outside the root
```

The functions (`fake::concat`, `coalesce`, `echo`, `parse_port`, `split`)
are the second curated layer, [fake-functions/](../fake-functions/README.md);
an index key whose namespace is followed by `::` is a function ref, every
other key a type ([20 § Function refs](../20-provider-functions.md#reference-grammar)).
Language loaders leave function refs out of their type lists.

## Types

| Type | Exercises | Used by |
|---|---|---|
| `fake:Tagged` | tags on create, provider-assigned `Id`, autonamed create-only `Name`, set-typed `Labels` (`set_key: []`), `case_insensitive@1` on `Mode`, **provider-computed** `Endpoint` (changes on every write; the daemon's `stable_computed` control keeps it, PL-08) | EN-01/02/04, EN-15/16, MV-01/02, FE-16, PL-08, PL-09 (as the source), WP-08 |
| `fake:TaggedLate` | create then tag, **idempotency none** (non-idempotent create), `unowned_since` | EN-21, EN-20 (tag-after-create row) |
| `fake:Named` | natural key + **derived identity** (`derive` Arn), autonamed `Name`, **create-only `Target`** to wire to `fake:Tagged.Endpoint`, `json_semantic@1` on `Policy` | EN-03, EN-12/13, PL-07, PL-09, FE-21 |
| `fake:Composite` | 5 steps (create, tags, versioning, encryption with `reset`, config), delete steps with optional `empty`, tags not accepted by create; compound properties of 12 § A9 (`Encryption`, `PublicAccessBlockConfiguration`, `LifecycleConfiguration` with a required `Rules` list, `CorsRules`) and a `methods` naming overlay (`set_lifecycle`, `add_lifecycle_rule`, `set_public_access_block`) | EN-22, EN-23, WP-04, FE-24 |
| `fake:Parent` + `fake:Rule` | **exclusive** collection; tagless `parent_exclusive` child with natural key; `cidr@1` on `Cidr`; consistency pair on `ParentId` (after `fake:Parent`, retry `Invalid`/`NotFound` for `PT1M`) | EN-10, EN-32, RB-06, MV-12, MV-19, RG-05, RG-07 |
| `fake:Additive` + `fake:Member` | **additive** collection; tagless natural-key member | EN-11 |
| `fake:Opaque` | **state_only**, client-token idempotency (the client-token row of EN-20) | EN-20, MV-02, RB-01 |
| `fake:Slow` | **LRO** create and delete | EN-24, EN-25, WP-03 |
| `fake:Single` | **no bulk observe** (per-resource reads), natural key | EN-41, DR-05, WP-05, WP-09 |
| `fake:Secretive` | **generated sensitive** read-only `Secret`, **write-only sensitive** `Password` | SC-01…04, SC-11, EN-02 (write-only row), EN-29, SE-01…04 |

`methods` (front-end `set_`/`add_` methods, [11 § Front-end methods](../11-registry-format.md#front-end-methods))
is derived by the build; only `fake:Composite`'s three exceptions are
hand-written.

Every type except `fake:Rule`, `fake:Member` and `fake:Opaque` carries the
ownership markers in `Tags` (`list_kv`, `set@1` with `set_key: ["Key"]`).

## Hashes

- Entry hash = `sha256:` + hex(SHA-256(JCS(entry))). `types/*.json` and
  `index.json` are stored **as their JCS bytes**, so hashing the file bytes
  gives the same value.
- Root hash (manifest `root`, the value pinned in an IR's `registries`) =
  hash of `index.json`.
- `manifest.files` holds the hashes of `normalizers/vectors.json`,
  `provenance.json` and `tfmap.json`, which the root does not cover.
- JCS assumption: these documents contain no floating-point numbers and only
  ASCII object keys, so RFC 8785 output equals
  `json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`.
  The engine's JCS module must reproduce the same bytes (its own RFC 8785
  vectors cover the general case).

## Changing the fixture

Edit an entry, recompute its hash, rename its file, update `index.json`,
the manifest's `root` and `files`. The registry build tool does all of it:
copy `types/*.json` and `normalizers/vectors.json` into a directory, edit,
and run `python -m buldoz_registry build --ns fake --version <v> --out <dir>
curated:<that directory> curated:docs/specs/m0/fake-functions
--tfmap buldoz/fake=docs/specs/m0/fake-tfmap` (the build
checks every rule of [registry-entry.schema.json](../registry-entry.schema.json)
and [function-entry.schema.json](../function-entry.schema.json); rebuilding
the unchanged fixture from both layers gives its current root, a
conformance test; with the map, its `tfmap.json` too: RG-16). Keep the
hand-written `provenance.json` and manifest `layers` wording, or take the
tool's.
