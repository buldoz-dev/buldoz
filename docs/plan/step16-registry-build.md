# Step 16 — registry build tool, post-apply perpetual-diff check (plan)

Build-order step 16 ([build-order.md](build-order.md)). Specs:
[11](../specs/m0/11-registry-format.md) (layers, overlays, bundle, pinning,
finding missing normalizers), [02](../specs/m0/02-registry.md) (information
model), [registry-entry.schema.json](../specs/m0/registry-entry.schema.json)
(compiled entry + the nine semantic rules), [07](../specs/m0/07-conformance.md)
RG-01…08.

Status: **done** (2026-12-13). RG-02, RG-07, RG-08 green; RG-01/03/04/05/06
still green.

## Package: `buldoz-registry`

A new workspace package (import `buldoz_registry`, CLI `bdz-registry` =
`python -m buldoz_registry`). It depends on `buldoz-core` (bundle writer,
entry schema) and `buldoz-engine` (the normalizer catalog, to check rule 7
and run every test vector at build time), plus PyYAML (authoring format).
Kept out of `buldoz-core` so the core stays dependency-light and the
engine never imports the build tool.

| Module | Role |
|---|---|
| `build.py` | `Layer`/`Overlay`, `load_layer(name, dir)`, `cfn_layer(dir)`, `merge`, `build(layers, ns, version, out_dir)`, `base_of` |
| `checks.py` | the nine semantic rules of registry-entry.schema.json |
| `cfn.py` | CloudFormation schema → generated overlay |
| `paths.py` | paths ↔ JSON Pointers, `schema_paths`, `snake_case` |
| `__main__.py` | `build`, `base` (prints the `override.base` to write), `show` (merged entry, no checks) |

```
python -m buldoz_registry build --ns aws --version 2026.12.1 --out <bundle-dir> \
    generated:cfn:registry/upstream/cloudformation curated:registry/aws/curated [extracted:<dir>] [project:<dir>]
python -m buldoz_registry base --type aws:AWS::IAM::Role --point identity generated:cfn:registry/upstream/cloudformation
```

## Merge (11 § Overlay files)

- Layers must come in `generated → curated → extracted → project` order
  (`registry.build.layer_order`); one overlay per type per layer.
- Merge points: every top-level field, and every property block under
  `properties` (YAML shorthand `A/B` = pointer `/A/B`). Replaced whole.
- A merge point a lower layer set needs `override: {base, reason}`, `base`
  = `digest` (JCS SHA-256) of the lower value. Missing → `override_required`
  (the message prints the base to use); wrong base → `stale_override` naming
  the field; override where nothing is set → `stale_override`.
- **(proposal)** Where overrides go: inside the property block for property
  paths (11's example); in the overlay's `overrides` map for top-level
  fields and for `null` removals of a property block (`overrides:
  {identity: {...}, "properties/Path": {...}}`). Written into 11.
- **(proposal)** `names` is derived by the build from the merged schema
  (snake_case of the last segment of every path); layers list exceptions
  only. Otherwise every schema change by a curated overlay (removing the
  inline SG rule lists, say) would force overriding the whole `names` map.
  Rule 9's coverage then holds by construction; collisions are still
  errors. Written into 11.
- Provenance: `{type: {pointer: {layer, source}}}`, `"/"` = the layer that
  introduced the type, `/identity`, `/properties/~1Path`, … for each merge
  point. Manifest `layers`: `[{layer, source, hash}]`.
- Test vectors: each layer may carry `normalizers/vectors.(json|yaml)`; the
  bundle's `vectors.json` holds the vectors of every normalizer the entries
  reference. **(proposal)**, written into 11.

## Semantic rules (`checks.py`)

All nine rules of registry-entry.schema.json, each with its code
(`registry.build.unknown_path`, `read_only_overlap`, `composite_coverage`,
`collection_mismatch`, `natural_key_missing`, `autoname`,
`unknown_normalizer` / `missing_vectors` / `vector_failed`,
`derive_not_read_only`, `name_collision`), plus JSON-schema validation
(`registry.entry_invalid`). Every diagnostic is reported in one
`BuildError`. Rule 4 is checked both ways (an exclusive collection's child
is `parent_exclusive` under it, and a `parent_exclusive` child's parent
declares the collection). Rule 7 runs every vector through the engine's
normalizer, so a vector the implementation does not reproduce fails the
build.

The hand-written fake bundle satisfies every rule: rebuilding it from its
own entries as one curated layer gives exactly its root (conformance test).

## Generated layer from CloudFormation

`registry/upstream/cloudformation/` vendors seven CloudFormation resource
provider schemas **unmodified** (SQS Queue, S3 Bucket, EC2 SecurityGroup,
SecurityGroupIngress, VPC, Subnet, IAM Role) from
`https://schema.cloudformation.us-east-1.amazonaws.com/CloudformationSchema.zip`
(archive and per-file SHA-256 in `SOURCES.json`, checked by a test). The
importer (`cfn.py`) maps:

| CloudFormation | entry |
|---|---|
| `typeName` | `type` = `aws:<typeName>` |
| `properties`, `definitions` | `schema`, reduced to the entry's JSON Schema subset: unknown keywords dropped (`description`, `insertionOrder`, `relationshipRef`, `oneOf`…), `patternProperties` maps → `additionalProperties` |
| `default` anywhere | `properties[<pointer>].default` (02), removed from the schema |
| `primaryIdentifier` | `identity.primary`; `assigned: derived` + `natural_key` = primary when no primary path is read-only, else `provider`; `location: regional` (curated sets `global` for IAM) |
| `create/read/writeOnlyProperties` | `create_only`/`read_only`/`write_only` (read-only wins on overlap; unresolvable paths dropped with a note) |
| `tagging` | `ownership: tags` (`list_kv` for a list, `map` for an object or a `patternProperties` map), `tag_on_create` from `tagOnCreate`, `tag_api: separate` when tagging lists permissions, `idempotency: none`; not taggable (or tags below a top-level property) → `natural_key` when the identity is derived, else `state_only` (changed by [registry-at-scale.md](registry-at-scale.md)) |
| `handlers` | `api_calls` (`create`, `read`, `delete`, `observe` = list, `update:all` = the whole update handler); `observe.bulk` iff a list handler that needs no parent property (`handlerSchema.required`), selectors `by_ids` (+ `by_owner`, `tag_filter: client` when taggable and bulk), `list_operation`/`read_operation` = the type's own call (`ec2:DescribeVpcs`); schemas without `create` or `read` handler are skipped ([registry-at-scale.md](registry-at-scale.md)) |

The generated entries are valid on their own (all seven build into a bundle
the loader opens) but unreviewed: idempotency, natural keys, collections,
composites, normalizers and observe selectors are the curated layer's job.

**For M2 (AWS provider, now in `buldoz-dev/buldoz-aws`):** curated overlays go in `registry/aws/curated/`
(one YAML per type, e.g. `registry/aws/curated/AWS/SQS/Queue.yaml`, plus
`normalizers/vectors.yaml`), built with
`generated:cfn:registry/upstream/cloudformation curated:registry/aws/curated`.
Use `bdz-registry base` to get each override's `base`; when the vendored
schemas are refreshed, every override whose upstream value changed fails
with `stale_override`. The curated examples in
`docs/specs/m0/examples/registry-entry.*.json` are the target content.
Known gaps of the generated layer to fix in curated: SQS `RedrivePolicy`
is `object|string` without properties upstream; S3 `read_operation`
(`s3:GetBucketPublicAccessBlock`) is a guess; IAM `location`.

## Post-apply perpetual-diff check (RG-07)

`buldoz_engine.suspects.perpetual_diff_suspects`, called by the executor
from `_row_data` (one hook, `_post_apply`, after every successful write that
returned the object): for every property it sent, compare
`normalize(sent)` with `normalize(returned)` (property default for an
absent returned value), leaf by leaf on the sent side; tags per key sent.
Never compared: read-only, sensitive, write-only, values holding a tagged
object. Each suspect `{address, type, path, sent, returned}` is logged
(`buldoz.engine.suspects`, warning) and listed in
`ExecutionResult.suspects` and the run summary
(`runs.summary.perpetual_diff_suspects`).

Fake support: `control.respell {type, property, how}` makes reads and
mutation results return an equivalent spelling (`upper`, `lower`, `cidr`,
`reverse`, `trailing_dot`, `json_spaced`), stored value unchanged.

RG-07 test: the fake returns `Mode` upper-cased; with the fake bundle
(`case_insensitive@1` bound) nothing is reported and the next plan is
empty; with a bundle built by the tool with a project layer dropping that
binding, the suspect is reported.

## Registry pins and banner (RG-08)

- `LockFile.registry_pin/pin_registry`; `registry_pins.pin_registries` at
  each synth: resolve mode records `{version, root}` per namespace in
  `buldoz.lock`; strict mode refuses (`RunResult.status = "refused"`, exit
  1 path) a namespace not pinned or pinned to another root.
- Banner **(proposal)**: the executor writes the bundle root into every row
  it writes (`resources.registry`, 03); the planner adds one
  `summary.warnings` entry per (namespace, previous root) still behind a
  live row (`registry_pins.registry_banner`). Rows instead of
  `runs.registries`: the store has no "last apply run of a stack" query,
  the plan reads every row anyway, and a stack applied in parts has rows of
  several revisions. `runs.registries` stays an audit column.

## Files touched in the engine (rebase notes)

- `execute.py`: import of `perpetual_diff_suspects`; `ExecutionResult.suspects`
  + summary key; `self._suspects` in `__init__`; `result.suspects` set where
  `result.stats` is set; `_row_data` calls the new `_post_apply` (new method
  right after it).
- `plan.py`: `warnings` initialized with `registry_banner(...)`; one import.
- `run.py`: `pin_registries(lock, bundles, mode)` in `do_synth`; the first
  `do_synth()` wrapped to return `refused` on `RegistryNotPinned`; one import.
- `lock.py`: two methods. New modules: `suspects.py`, `registry_pins.py`.
- Fake: `cloud.py` (`respellings`, `_spelled`, `control_respell`),
  `daemon.py` (`respell` in `CONTROL_METHODS`), `PROTOCOL.md`.
- `conformance/adapter.py`: `registry_build`, `registry_base`,
  `RegistryBuildFailed`; `run(…, mode, lock_path)` and `suspects` in its
  result.

## Not done

- `bdz plan --target` interplay with the banner (step 18 CLI).
- Extracted layer content (MPL package from Terraform providers): the tool
  merges any `extracted` directory, none exists yet.
- Distribution (cache `~/.cache/buldoz/registry/<root>/`, `[registries]`
  version resolution from `buldoz.toml`): step 18 with the config file;
  runs still take bundle directories.
