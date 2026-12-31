# 11 — Registry format, overlays, normalizer catalog

Answers open question 2. [02](02-registry.md) defines *what* the registry
says about a type; this doc defines how it is authored, merged, pinned,
shipped and loaded, and how normalization is specified.

**(proposal)** — whole doc.

## Goals

- **Startup cost proportional to the types used**, not to the provider size
  (Terraform loads hundreds of MB of schema per command; CloudFormation has
  ~1,300 types).
- **Generated where possible, curated where needed, and the boundary
  visible**: regenerating from upstream must never silently erase or
  silently keep a hand fix.
- **Deterministic**: a registry revision is a content hash; the same hash
  means the same plan.
- **Licence-clean**: every field records where it came from.

## Layers

Merged in this order, later wins:

| # | Layer | Source | Licence | Content |
|---|---|---|---|---|
| 1 | `generated` | CloudFormation resource schemas (later: ARM specs, GCP discovery docs); for plain Terraform providers, `GetProviderSchema` + `GetResourceIdentitySchemas` ([05](05-backend.md#wire-protocol)) | per upstream | schema, identity, create/read/write-only, tagging, handlers' permissions |
| 2 | `curated` | Buldoz repo, hand-written | Apache-2.0 | ownership strategy, composite steps, observe selectors, `derive`, normalizers, consistency pairs, defaults the schema omits; for plain Terraform providers also the ownership codec, the identity data source and the diagnostic pattern table |
| 3 | `extracted` | separate package, from Terraform providers (aws, azurerm) | MPL-2.0 | defaults and diff-suppress knowledge turned into normalizer bindings |
| 4 | `project` | the user's repo (`registry/` next to the program) | user's | local fixes; rare |

A **project provider**'s namespace gets its bundle generated at resolve from
the entries its worker declares (`Describe`'s `TypeInfo.entry`,
[05 § describe](05-backend.md#describe--description)): each entry is
validated against `registry-entry.schema.json` and the build rules, then
written as an ordinary bundle whose manifest `version` is the provider's
**fingerprint** — same fingerprint, same root, bit for bit. The bundle is
cached in `~/.cache/buldoz/registry/<root>/` and pinned like any other:
root in the IR's `registries` and in `buldoz.lock` (`registries.<ns>`)
([19 § Types and the registry](19-project-providers.md#types-and-the-registry)).
Its layers list is empty (no generated/curated/extracted/project layers:
the worker's compiled entries are the whole content).

### Overlay files

One YAML file per type per layer (`curated/aws/AWS/S3/Bucket.yaml`), or per
provider function: an overlay keyed `function` instead of `type`
(`{function: fake::concat, params: […], return: {…}}`,
[20 § Function entry](20-provider-functions.md#function-entry-registry));
an overlay has one of the two keys, and a function overlay has no
`properties`. Authoring format is YAML (JSON accepted); everything after
the build is JCS JSON. A layer directory may also hold `normalizers/vectors.yaml` (`{normalizers:
{ref: [vectors]}}`, same shape as the bundle's file): the test vectors of
the normalizer bindings it adds. **(proposal)**

The `generated` layer for AWS is built from the CloudFormation resource
schemas themselves (vendored in `registry/upstream/cloudformation/`, or the
whole `CloudformationSchema.zip` archive); the mapping is in
[docs/plan/step16-registry-build.md](../../plan/step16-registry-build.md#generated-layer-from-cloudformation),
the at-scale rules (provisionable filter, `skip_invalid`) in
[docs/plan/registry-at-scale.md](../../plan/registry-at-scale.md). **(proposal)**

### Generated layer from tfplugin schemas

**(proposal, [tf-aws](../../plan/tf-aws.md) step 4)** For a plain Terraform
provider the `generated` layer is built from its `GetProviderSchema`,
`GetMetadata`, `GetResourceIdentitySchemas` and `GetFunctions` answers
(`buldoz_registry.tfplugin`). Input: a **recording**, never a live provider,
so builds are offline and reproducible. `bdz-registry record --source <addr>
--version <v> --licence <SPDX> --out <file.json[.gz]> -- <executable>` launches
the provider once and writes `{recording: 1, provider, version, licence,
protocol, GetProviderSchema, GetMetadata, GetResourceIdentitySchemas,
GetFunctions?}`: each answer in proto3 JSON (proto field names), every
`type` field (cty type JSON) as its JSON value. `GetFunctions` (tfplugin
5.5 / 6.5, Terraform 1.8+) is present when the provider answered it — `{}`
when it declares no function — and absent in a recording made before
functions or of a provider without the RPC; the `functions` map that
`GetProviderSchema` also carries is not read, so a provider's functions
enter its bundle when it is re-recorded. A recording without a licence is
refused. Vendored
recordings live in `registry/upstream/tfplugin/` with their `NOTICE.md`.
Layer spec: `generated:tfplugin:<recording>`; type refs are
`<kind>:<tf type>` (`tfrandom:random_id`, [13](13-cli-config.md#providers)),
the namespace being the provider's kind.

| tfplugin | Entry |
|---|---|
| attribute type | `schema`: string, number, bool → boolean, list(T) → array, set(T) → array + `uniqueItems`, map(T) → object + `additionalProperties`, object → object + `properties`, dynamic → `{}`, tuple → array (noted) |
| nested block / v6 nested attribute | single, group → object; list → array of objects (`minItems`, `maxItems`); set → + `uniqueItems`; map → object of objects (flags below it noted, not kept) |
| `required` | `schema.required` (a block: `min_items` ≥ 1) |
| computed, not optional | `read_only` (nested paths too, `*` per element) |
| optional + computed | `properties.<p>.provider_computed` |
| `sensitive` / `write_only` | `properties.<p>.sensitive` / `write_only` |
| `description` | `description` of the type and of each property |
| identity | `id` when the type has one (what SDKv2 and most framework resources read by); else the identity schema's `required_for_import` attributes that are resource attributes; else the type is skipped with its reason. `assigned: derived` + `natural_key` only when every identity attribute is required; `location: regional` |
| `tags` map(string), settable | `ownership` `tags` (`map`, on create, inline, `idempotency: none`); else `natural_key` (derived identity) or `state_only` |
| list resource schema | `observe.bulk`, `by_owner` when taggable; `tag_filter` `server` when the list schema has `tags`, else `client` |

Each `GetFunctions` function becomes a function entry
([20 § Function entry](20-provider-functions.md#function-entry-registry)),
ref `<kind>::<name>` (`tfaws::arn_parse`; no `@v`: the provider binary pins
the behaviour), overlay source `<recording>#functions/<name>`:

| tfplugin `Function` | Function entry |
|---|---|
| `parameters`, in order | `params`: `{name, schema, description?}`, `schema` by the attribute-type mapping above |
| `variadic_parameter` | a last param with `variadic: true`; its `schema` is each value's |
| `allow_null_value` | `schema.type` → `[<type>, "null"]` (dynamic stays `{}`) |
| `return.type` | `return.schema` |
| `summary` / `description` | `summary` / `description` |
| `deprecation_message` | `deprecated` |

`allow_unknown_values` and `description_kind` are not kept: the engine never
calls a function over an unknown ([20 § Unknowns](20-provider-functions.md#unknowns)).
A call's arguments are encoded from the entry, so the importer checks that
each parameter and return schema stands for its cty type exactly (the
implied type below); a function it cannot describe — a tuple type, a name
that is not snake_case, a parameter without an identifier name — is
skipped with its reason (`Layer.skipped`, `--skip-invalid`'s list).

The cty type each `DynamicValue` of a type is encoded against is a function
of its generated schema (`implied_type`, the inverse mapping); the importer
checks it equals the provider's and notes the types where it cannot (tuples,
list or map blocks holding dynamic attributes). Not in a tfplugin schema, so
curated (or, for the first three, the provider plan at plan time): create-only
paths, defaults, normalizations, `location: global`, `list_complete`, a
natural identity read through the overlay's `read_id`.

**Licence.** A schema is the provider's content (descriptions included,
function signatures too). The
recording's licence and a notice (the MPL-2.0 Exhibit A text for MPL
providers) are written to the bundle's `NOTICE.md` and the manifest's layer
`source`; such a bundle ships apart from Apache-2.0 content
([02](02-registry.md): the MPL metadata package).

**Plain-provider overlay from the bundle.** `bdz-registry overlay --bundle
<dir> --base <base.json> --out <kind>.json` writes the provider's overlay
([05 § Plain-provider overlay](05-backend.md#plain-provider-overlay)): the
provider-wide keys from the hand-written base (`kind`, `provider`, `launch`,
`identity_config`, `provider_config`, `identity`, `list_config`,
`ownership_codec`, `max_inflight`, `diagnostics`), and per bundle type:
`tf_type` (the type ref's name), `identity` (the primary attributes),
`global_config` (the base's `global_config`) for `location: global`,
`tag_attribute`/`tag_format` from the ownership's tag property,
`list_complete: false` for listed types unless the entry says
`observe.list_complete: true`; the base's `types` add curated keys
(`read_id`, `list_config`…), which win. The overlay is checked as the engine
loads it. Function entries add nothing to it: their signatures stay in the
bundle.

```yaml
type: aws:AWS::S3::Bucket
ownership: { strategy: tags, tag_property: [Tags], tag_format: list_kv, tag_on_create: true, idempotency: natural_key }
composite: { steps: [...] }
properties:
  BucketPolicy:
    normalize: [iam_policy@2]
  VersioningConfiguration/Status:
    default: Suspended
    override:
      base: "sha256:…"      # hash of the generated value this replaces
      reason: "CFN schema has no default; API returns absent until first enabled"
```

The YAML key `VersioningConfiguration/Status` is shorthand for the JSON
Pointer `/VersioningConfiguration/Status` used in the compiled entry
([registry-entry.schema.json](registry-entry.schema.json)).

Merge rules:

- Merge points are the **top-level fields** of a type entry and **each
  property path** under `properties`. A merge point is replaced whole; there
  is no deep merge inside it (no ambiguity about arrays).
- Setting a field that a lower layer **also** sets requires `override` with
  `base` (hash of the lower layer's value at the time the override was
  written) and a `reason`. The build fails if `base` no longer matches: the
  upstream changed, a human must look again.
- `null` with an `override` removes a lower layer's field.
- Where the override goes: inside the property block for a property path
  (as above); for a top-level field, or for a `null` that removes a property
  block, in the overlay's `overrides` map keyed by the field name or by
  `properties/<path>`:
  `overrides: {identity: {base: "sha256:…", reason: "…"}}`. `bdz-registry base`
  prints the `base` to write. **(proposal)**
- `names` is derived by the build ([snake_case](#names) of each path's last segment,
  for every path of the merged schema; a top-level name that is a Python
  keyword or reserved by `Resource` gets a trailing `_`, [12 § B2](12-frontend.md#b2-modules-and-classes));
  layers only list exceptions, and a name for a path the schema does not
  have is a build error. **(proposal)**
- `methods` is derived by the build the same way, layers listing the
  exceptions ([Front-end methods](#front-end-methods)).
- Every field of the merged entry carries `provenance: layer + source file`
  (stored in a side table of the bundle, not in the entry, so it doesn't
  affect lookups).
- Function overlays merge by the same rules, keyed by the function ref:
  their merge points are their top-level fields (`summary`, `description`,
  `deprecated`, `params` — replaced whole, no per-parameter merge —
  `return`), overrides go in `overrides`, provenance is recorded per field.
  After the merge each function entry is validated against
  [function-entry.schema.json](function-entry.schema.json) and its rules:
  at most the last parameter variadic, unique parameter names
  (`registry.build.function_signature`), the bundle's namespace
  (`registry.build.overlay_invalid`), `@<v>` on built-in (`buldoz::`) refs
  and only there (`registry.build.function_version`).

### Names

`buldoz_registry.paths.snake_case` turns a CloudFormation name into the
`names` spelling:

1. **One-word tokens** first, each ending a word (not followed by a
   lowercase letter):
   - a **plural acronym**, an uppercase run followed by `s`: `NotificationARNs`
     → `notification_arns`, `VPCs` → `vpcs`, `CNAMEs` → `cnames`,
     `CallbackURLs` → `callback_urls`, `SizeInGBs` → `size_in_gbs`
     (`URLsuffix` is not one);
   - a **versioned acronym**, an uppercase run followed by `v<digits>`:
     `IPv6CidrBlock` → `ipv6_cidr_block`, `DynamoDBv2` → `dynamo_dbv2`;
   - a **mixed-case word** of a fixed list (`MIXED_CASE_WORDS`: `DDoS`,
     `ETag`, `FSx`, `GiB`, `IdC`, `IoT`, `KiB`, `MiB`, `MySQL`, `OAuth`,
     `PostgreSQL`, `QnA`, `TiB`, `VCpu`/`vCpu`): `AntiDDoSRuleSet` →
     `anti_ddos_rule_set`, `IdCInstanceArn` → `idc_instance_arn`. A list,
     not a rule: nothing tells `IdC` (one word) from `ToS3`, `IsACL` or
     `TransitionToIA` (two). A word missing from the list is a `names`
     exception in a layer.
2. Then the camel-case split: an uppercase run before a capitalized word
   is one word (`SSEAlgorithm` → `sse_algorithm`, `HTTPSRedirect` →
   `https_redirect`), a word starts at each capital after a lowercase letter
   or digit (`S3Key` → `s3_key`, `KMSKeyId` → `kms_key_id`); digits stay with
   the word before them.
3. Lowercase; other characters become `_`; a name not starting with a
   letter gets `x_` (`3Thing` → `x_3_thing`).

The unit table of tricky names lives in `buldoz-registry`'s
`test_snake_case`. Step 1's rules came in after the first AWS bundles
(`notification_ar_ns` before): a bundle rebuilt with them renames those
properties.

### Front-end methods

`methods` ([02](02-registry.md#type-entry)) lists the generated methods of
compound properties ([12 § A9](12-frontend.md#a9-compound-properties)),
keyed by JSON Pointer, the stem in the Python spelling of `names`:

| Path | Method | Derived stem |
|---|---|---|
| top-level object property with declared `properties` | `set_<stem>` | its name: `/Encryption` → `encryption` |
| list property (`items`) at the top level | `add_<stem>` | singular of its name: `/CorsRules` → `cors_rule` |
| list property in a top-level object property | `add_<stem>` | singular of the names joined by `_`: `/LifecycleConfiguration/Rules` → `lifecycle_configuration_rule` |

- None for read-only paths, the ownership tag property, map types
  (`additionalProperties` only), free-form JSON objects, or deeper paths.
- Singular (`buldoz_registry.methods.singular`), of the last word of the
  joined names, first by table, then by rule:
  - `IRREGULAR` plurals: `aliases` → `alias`, `criteria` → `criterion`,
    `lenses` → `lens`, `children` → `child`, `indices` → `index`, `axes`
    → `axis`, `caches` → `cache`…; `UNCHANGED` words ending in `s` that are
    not plurals: `dns`, `sms`, `sns`, `ddos`, `cors`, `iops`, `series`,
    `alias`…;
  - words ending in `ss`, `us` or `is` stay (`access`, `ingress`,
    `status`, `analysis`), as do words not ending in `s`;
  - `-ies` → `-y` (`policies` → `policy`; `ties` → `tie`); `-yses` →
    `-ysis`; `-sses`, `-xes`, `-ches`, `-shes` lose `-es` (`addresses`,
    `boxes`, `matches`, `meshes`); `-uses` loses `-es` after a consonant
    (`statuses`, `buses`) and `-s` after a vowel (`causes`, `warehouses`);
  - otherwise a final `-s` is dropped (`rules`, `responses`, `databases`,
    `arns`: plural acronyms are one word, [Names](#names)).

  Other irregular words are naming-overlay exceptions.
- **Naming overlay**: a layer's `methods` names the exceptions, keyed like
  `names` — the short name (`/VersioningConfiguration: versioning`, so
  `set_versioning`), an item name the path does not give
  (`/LifecycleConfiguration/Rules: lifecycle_rule`), an irregular plural, or
  `null` to remove a method. A key where no method can be is
  `registry.build.unknown_method`. For AWS the exceptions sit in the curated
  layer with the type's other hand-written facts.
- Two derived methods with the same name, or a derived method named like a
  top-level property (`add_rule` beside a property `AddRule`), are left out:
  a layer names them. A collision left after the layers is
  `registry.build.method_collision` (rule 10 of
  [registry-entry.schema.json](registry-entry.schema.json)).
- A bundle built before `methods` existed has none: its resources only take
  the constructor form until rebuilt.

## Build output (bundle)

`bdz-registry build <layers…>` (`python -m buldoz_registry build`, package
`buldoz-registry`) produces a bundle for one namespace:

```
<ns>-<version>/
  manifest.json            ns, version (2026.12.1), root hash, layer sources+hashes, engine,
                           defaults? {"ns:Name": "ns:Name@v"} when several versions of a type exist (01 § Type ref)
                           backend_defaults? {config key: value}: backend config front-ends set on the
                           namespace's providers (12 § B6), e.g. {"partition": "aws"} (see below)
                           compatibility, files: {path → hash} for vectors.json, provenance.json and
                           tfmap.json
  index.json               type or function ref → entry hash, sorted (stored as its JCS bytes)
  types/<hex>.json         one merged entry per type, stored as its JCS bytes; <hex> = entry hash
                           without the "sha256:" prefix
  functions/<hex>.json     one merged entry per provider function, the same way (absent without functions)
  normalizers/vectors.json {vectors_version, normalizers: {ref: [{args?, ctx?, input, output}]}}
  provenance.json          {provenance_version, entries: {type or function ref: {pointer: {layer, source}}}},
                           "/" = whole entry
  tfmap.json               the Terraform map (below), stored as its JCS bytes (absent without one)
  NOTICE.md                licence notices of upstream content (tfplugin recordings); not hashed, not loaded
```

**Function entries** ([20 § Function entry](20-provider-functions.md#function-entry-registry)):
a bundle may carry provider-function signatures next to its types.
`index.json` maps each function ref (`aws::arn_parse`,
`buldoz::cidrsubnet@1`) to the hash of its entry in `functions/<hex>.json`,
so the root hash covers them; the entry validates against
[function-entry.schema.json](function-entry.schema.json). An index key whose
namespace is followed by `::` is a function; every other key is a type (one
`:` after the namespace, even when the rest holds `::`, as
`aws:AWS::S3::Bucket`). A loader that lists a bundle's types leaves the
function refs out (`buldoz_engine.function_entries.type_refs`) and loads a
function entry on first use, verified like a type entry (index hash, schema
and rules, `function` equal to its key: `function_entry`). A bundle without
functions is byte-identical to one built before functions existed. For a
plain Terraform provider the recording and the generated layer carry
`GetFunctions` ([Generated layer from tfplugin schemas](#generated-layer-from-tfplugin-schemas)).
Front-ends build `ns.fn.*` stubs from the bundle, no provider started
(**(design)**, build-order step FN5).

Reference fixture: [fake-registry/](fake-registry/README.md) (namespace `fake`).
Loader: `buldoz_core.registry.Bundle` (root and entry hashes, entry schema,
lazy per-type loading); `write_bundle` writes compiled entries
deterministically.

- **Root hash** = hash of `index.json` (which lists every entry hash, of
  types and functions): a Merkle root. `vectors.json`, `provenance.json` and `tfmap.json` are not
  covered by it; the manifest's `files` hashes cover them. That is the value pinned in the IR's
  `registries`.
- **(proposal, #40)** `backend_defaults`: what a front-end puts in the
  config of a provider of this namespace (12 § B6) for every key the
  program does not set — the provider identity facts a program should not
  have to repeat, `{"partition": "aws"}` for an AWS-flavoured kind (the
  native `aws` or a plain `tfaws`). Layers carry it (a later layer wins per
  key; `bdz-registry build --backend-default key=value` last): the
  generated layer from CloudFormation schemas, and from a tfplugin
  recording whose provider is named `aws` (`<host>/hashicorp/aws`), sets
  `{"partition": "aws"}`. Not
  covered by the root, like `layers`: a change shows in the IR's
  `backends`, hence in the plan. A bundle without it gives no default but
  the `aws` namespace's `partition: aws` (bundles built before the key);
  never the namespace itself (it was `partition: "tfaws"` for a tfaws
  backend).
- Content-addressed entries: two revisions that share a type share its file.
- The engine loads `manifest` + `index` at startup (tens of KB) and each type
  entry on first use. The Rust engine may repack the bundle (mmap); only the
  canonical content and the root hash are the contract.

## Terraform map

**(proposal, [tf-convert](../../plan/tf-convert.md#the-tfmap-artifact) step
C1)** A provider whose native types replace Terraform types publishes what
it knows about them in its own bundle: `tfmap.json`, one entry per Terraform
resource type (`types`) and data source (`data_sources`) of **one**
Terraform provider (`provider`: `hashicorp/aws`, host-independent). It is
convert-time knowledge, read by `bdz convert` and `bdz import terraform`
through the bundle loader (`buldoz_core.registry.Bundle.tfmap`), never by
synth, plan or apply.

- **Outside the root.** `tfmap.json` is listed in the manifest's `files`
  with its hash, like `vectors.json`; the root does not cover it, so editing
  the map moves no program's registry pin and raises no plan banner. The one
  exception is what it generates in the entries (`classic_aliases`, below).
- **Format**: [tfmap.schema.json](tfmap.schema.json) (version 1), example
  [examples/tfmap.example.json](examples/tfmap.example.json). Per entry:
  `target` (a type, with `extra` nodes; a `property` of a parent Terraform
  resource, found through `parent_by`, with `item`, `exclusive` and the
  front-end `method` of [12 § A9](12-frontend.md#a9-compound-properties); a
  group-3 `mechanism`; or `plain` with its reason), `attrs` (Terraform
  attribute path → native path, with one of the closed transforms `codec`
  `json_string`/`number_string`, `value` remaps, `unit`; or `tags`,
  `autoname_prefix`, `split`), `ignore`, `drop` (with reasons),
  `state_only`, `refs`, `import` (the import-ID format and the primary
  identifier from the instance's attributes), `verified`, `origin`. Data
  source entries target backend facts, a native type read by identifier, a
  converter mechanism, or `plain`. Names, types and nesting only: no
  Terraform description or code is ever copied (aws-coverage ◆10).
- **Versioning.** `tfmap_version` versions the transform vocabulary, which
  is closed. A reader reads a version it knows; for a higher one it
  validates entry by entry against the version it knows, and an entry that
  fails is unusable (the converter falls back to the plain path), never
  guessed. This refines the M0 rule ("refuse an unknown major") for this
  file only: a provider adding a transform must not make a whole map
  unreadable to an older converter.
- **Authoring.** One file per Terraform type (YAML or JSON) named after it,
  data sources under `data/`: for AWS `registry/aws/terraform/<tf_type>.yaml`
  in buldoz-aws. Each file has a `generated:` part, rewritten by the
  generator, and a `curated:` part, written by hand, which wins per
  top-level key, and per Terraform attribute inside `attrs`, `refs` and
  `drop` (`null` removes the generated key); `origin` is `curated` when the
  file has a curated part. Unlike registry layers no `override.base` is
  asked: a regeneration never erases the curated part, and the read oracle
  ([tf-convert § The tfmap artifact](../../plan/tf-convert.md#the-tfmap-artifact))
  checks the result.
- **Provider-level keys (decided 12-31, [tf-import](../../plan/tf-import.md) ◆6).**
  `account_from` (`{attr, format}`): the attribute of a resource that
  names the account its object lives in (`arn`) and its format parsed
  back (`arn:$partition:$service:$region:$account:$resource`), for `bdz
  import terraform`'s account keys. Optional `exclude` (proposal, 12-31):
  the Terraform resource types whose `attr` does not name the account
  their object lives in (an argument naming another object, as
  `aws_cloudwatch_event_target.arn`; an ARN under the account that owns
  the parent, as a subscription to another account's SNS topic); their
  instances are no answer. Authored in the directory's
  `_provider.yaml`, a plain mapping (no generated/curated parts).
- **Build.** `bdz-registry build … --tfmap <provider>=<dir>` merges the
  files, validates each entry against the schema and checks the schema's
  semantic rules against the bundle's merged entries: type refs in the
  bundle (`registry.build.tfmap_unknown_type`), native paths and
  `$self.<Attr>` in the node's schema (`tfmap_unknown_path`),
  `autoname_prefix` on an autonamed type (`tfmap_autoname`), `method` the
  parent's front-end method there (`tfmap_method`), and the structural rules
  (`tfmap_invalid`). With `--skip-invalid` an entry whose file has no
  curated part is left out with its diagnostics (`tfmap:<tf type>`,
  `tfmap:data.<tf type>`); a curated one fails the build. A bundle built
  without a map is byte-identical to one built before maps existed.
- **`classic_aliases`, Terraform half.** Generated from the map at build
  ([Per-property metadata](#per-property-metadata-additions-to-02)): every
  top-level rename of a `type` target (an `attrs` key with a one-segment
  path whose property is neither spelled like it nor named like it in
  `names`) becomes an alias of that property, after the hand-written ones
  (provenance `{layer: tfmap, source: <file>}`). A hand alias naming another
  property of the type, or one Terraform attribute renamed to two properties
  of one type, fails the build (`registry.build.alias_conflict`). Hand
  aliases keep only the names no map produces (Pulumi-classic spellings).
  These aliases are in the entries, so a rename edit moves the root; every
  other map edit does not.
- **The fake.** The fake bundle carries a map for the fake's **plain twin**
  (the fake provider over tfplugin6, types `fake_<type>`,
  [07 § Plain-provider mode](07-conformance.md#plain-provider-mode)), so the
  converter is tested on the fake alone: sources in
  [fake-tfmap/](fake-tfmap/README.md), the twin's recorded schema in
  [fake-plain/](fake-plain/README.md). The twin serves the registry's names
  and shapes, so its map is the identity on names: it exercises targets,
  refs, ignore, import ids (single and composite) and backend facts; the
  other transforms are covered by the build's own cases (07 RG-15).

The converter's other contract is the address map it writes for the
importer, [tf-address-map.schema.json](tf-address-map.schema.json)
([tf-convert § Addresses and the address map](../../plan/tf-convert.md#addresses-and-the-address-map)).

## Pinning and distribution

- The project selects a version per namespace in `buldoz.toml`
  (`[registries] aws = "2026.12"`). The resolved bundle's root hash is
  recorded in `buldoz.lock` (`registries` section, same rules as lookups:
  strict mode refuses to resolve a new one).
- Bundles are cached in `~/.cache/buldoz/registry/<root-hash>/`, verified
  on load against the root hash.
- Distribution channel (PyPI package, HTTPS index, OCI) is not a contract;
  M0 accepts a local directory.
- Upgrading a registry is a lock-file diff. `bdz plan` prints a banner when
  the pinned registry differs from the one used for the stack's last apply,
  because normalizer or default changes can show up as diffs. **(proposal)**
  "Last apply" is per row: the executor records the bundle root in each row
  it writes (`resources.registry`, [03](03-state.md#resources)) and the
  banner names every previous root still behind a live row — the plan reads
  every row anyway, and a stack applied in parts has several.
- A `project` layer changes the root hash (it is merged into the bundle at
  resolve time and the merged root is what gets pinned).

## Per-property metadata (additions to [02](02-registry.md))

| Field | Meaning |
|---|---|
| `normalize` | Ordered list of normalizer refs (`name@version`, or `cel`). |
| `default` | Provider default; absent ≡ default in comparisons. |
| `set_key` | For lists that are sets: element identity path (`[Key]` for tags, whole element if `[]`). Order ignored. |
| `normalize_args` | Extra arguments for this property's normalizers, e.g. `{"template": <CEL>}` for `arn_or_name@1` (the ARN built from `name`, `partition`, `account`, `region`). `set_key` reaches `set@1` without being repeated here. |
| `sensitive` | Treated like a secret in display and HMAC storage even when given as a literal. |
| `autoname` | On the naming property: `{charset, case, max_len, suffix_len, ending?: {text, when: cel}}`; lets programs omit the name ([12 § A5](12-frontend.md#a5-autonaming)). `ending` covers fixed suffixes such as SQS FIFO's `.fifo`, counted in `max_len`. |
| `classic_aliases` | Names other tools use for this property (Pulumi classic / Terraform: `bucket` for `bucket_name`), for "did you mean" errors only. The Terraform half is generated at build from the bundle's [Terraform map](#terraform-map) (every top-level rename); hand-written aliases keep the names no map produces, and one the map contradicts fails the build. |
| `provider_computed` | Value may be set or changed by the provider on create/update → unknown with `certain: false` in plans ([08](08-plan.md#unknowns)). |
| `consistency` | `{after: <type>, retry: Invalid|NotFound, for: PT2M}` — eventual-consistency pairs (IAM role just created → Lambda create fails), by this run or an earlier one ([05](05-backend.md#error-taxonomy)). Drives EN-32, EN-56. |

## Normalization

### Where

- **For comparison only.** Normalizers never change what is sent: the
  provider receives `D` as written.
- Applied **at diff time** to all three sides. State stores `applied_inputs`
  **as sent** and `observed` **as received** (raw), so a normalizer fix takes
  effect on the next plan without migrating state.
  ([03](03-state.md#resources) is updated accordingly.)

### Catalog

Normalizers are **built into the engine**, named and versioned. No user
Python in normalization: the Rust engine must reproduce the prototype
exactly, and both run the shared test vectors.

| Normalizer | Equivalence |
|---|---|
| `json_semantic@1` | JSON given as string or object; key order; whitespace. |
| `iam_policy@1` | `json_semantic` + `Statement`, `Action`/`NotAction`/`Resource`/`NotResource`, each `Principal` and `Condition` value single ↔ list (deduplicated, order irrelevant); missing `Version` = `2008-10-17`. |
| `iam_policy@2` | **(proposal, Antoine 12-28)** `iam_policy@1` + a statement's empty `Sid` (`"Sid": ""`) = no `Sid`, as IAM treats it: hashicorp/aws < 5.0 wrote it, 6.x and converted programs omit it. A non-empty `Sid` is kept. `@1` is frozen and still tells them apart; bindings move to `@2`. |
| `iam_principal@1` | Account ID ↔ `arn:<partition>:iam::<id>:root` (needs context). |
| `case_insensitive@1` | Case folding (enum values, some names). |
| `set@1` | Unordered list; uses `set_key`. |
| `cidr@1` | Canonical CIDR (`10.0.0.1/24` → `10.0.0.0/24`), IPv6 compression. |
| `dns_name@1` | Trailing dot, lowercase. |
| `arn_or_name@1` | Name ↔ ARN for the same object (needs context + target type's `derive`). |
| `number_string@1` | `"5"` ↔ `5`, `"5.5"` ↔ `5.5`; non-canonical spellings (`"05"`) unchanged. |
| `duration@1` | Seconds ↔ ISO 8601 (days, hours, minutes, seconds → integer seconds); months and years, which have no fixed length, unchanged. |
| `trim@1` | Leading/trailing whitespace (e.g. heredoc scripts). |
| `cel` | `{cel: "<expr over v and ctx>"}` for simple one-offs; must be pure; same vectors requirement. |

Implementation: `buldoz_engine.normalize`; CEL (`cel` normalizers, `derive`,
`autoname.ending.when`) runs on `cel-expr-python`, the official CEL runtime for
Python. The CEL environment is the standard library plus the `strings`
extension (`lowerAscii`, `upperAscii`, `replace`, `split`, `trim`…), which
case-insensitive provider values need (proposal; the security-group-ingress
example's `IpProtocol` normalizer uses `lowerAscii`). Vectors: the fake bundle's `normalizers/vectors.json` and
`conformance/fixtures/normalizers/catalog.json`.

Rules:

- **Conservative**: a normalizer may only equate values the provider treats
  as identical. A wrong normalizer hides a real change, which is worse than
  a perpetual diff. Each normalizer binding in `curated`/`extracted` needs at
  least one test vector taken from a real observation.
- Normalizers receive a context: `{partition, account, region}` of the
  backend instance. Nothing else (no network, no state).
- A normalizer's semantics never change under the same version; a change is
  `@2`, and bindings move explicitly.

### Finding missing normalizers (feeds M4)

After every successful apply, the engine diffs `normalize(D)` against
`normalize(observed after apply)` on the paths it just sent. Any non-empty
result is a **perpetual-diff suspect**: logged as a warning with type, path,
sent and returned values, and written to a run report (`runs.summary.perpetual_diff_suspects`,
`[{address, type, path, sent, returned}]`). Sensitive and write-only
properties are never compared (only their HMACs exist), nor tags the run
did not send. The M4 nightly on real
AWS collects these reports; each becomes a normalizer binding plus a test
vector, or a bug.
