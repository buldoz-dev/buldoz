# Registry at scale: every CloudFormation type (plan)

Engine side of the AWS provider's generic Cloud Control tier (buldoz-aws
`docs/plan/m2-cloudcontrol-generic.md`): the registry is generated for every
type of the public `CloudformationSchema.zip` (about 1,700 provisionable
types), not for a dozen hand-picked ones. Branch `feat/registry-at-scale`.

Measured on the eu-west-1 archive of 2026-12-14 (1,808 schemas): 101 have no
`create` handler, 7 no `read` handler, 3 a nested primary identifier; the
other 1,697 import and pass every rule. The built entries weigh 27 MB, 73 %
of it `names` (§ Proposals).

## Changes

### Importer (`buldoz_registry.cfn`)

- **Sources**: `load_cfn_sources(*sources)` / `cfn_layer(*sources)` take
  directories of schemas and `CloudformationSchema.zip` archives, read in
  memory (members must be flat `*.json`; anything else refuses the archive).
  Priority order: a type found in an earlier source is not taken from a later
  one (the provider pins the schemas of its curated types in a directory and
  takes the rest from a fresh archive). CLI: `generated:cfn:<a>,<b>`.
- **Provisionable filter** (`provisionable`): no `create` handler
  (`NON_PROVISIONABLE`) or no `read` handler → skipped with that reason; a
  nested `primaryIdentifier` (`/properties/Schedule/ScheduleId`) → skipped
  (pids, `TypeSpec.primary` and the front-end key on top-level properties).
  Skips are listed in `Layer.skipped` and `BuildResult.skipped`, never
  errors.
- **Ownership defaults**: not taggable + `derived` identity → `natural_key`
  (was `state_only`): the user names the object, the stack owns it by that
  name, `rebuild` finds it by `by_ids` (02, 03). A tag property below the top
  level (`TagSpecifications/*/Tags`: EC2 CapacityReservation(Fleet),
  ClientVpnEndpoint) cannot carry markers the engine and the providers can
  handle → treated as not taggable, with a note. A `patternProperties` map
  without `type` (`AWS::PCS::*`) is a `map`.
- **Observe**: a `list` handler whose `handlerSchema` requires properties
  (334 types: `AWS::ApiGateway::Resource` needs `RestApiId`) cannot list
  without a parent → `bulk: false`, `by_ids` only, with a note.

### Build (`buldoz_registry.build`)

- **`skip_invalid`** (`--skip-invalid`): a type whose every diagnostic is its
  own and that only the `generated` layer defines is left out of the bundle
  and listed in `BuildResult.skipped` with its diagnostics; a type a curated
  (or later) layer touches still fails the build. A refresh of the upstream
  archive can then never break the whole build, and reviewed types stay
  guarded.
- **Reserved names**: derived top-level names that are Python keywords or
  `Resource`'s own arguments/attributes get a trailing `_` (`key_`,
  `address_`, `resource_name_`: 5 AWS types today); a layer naming one
  explicitly is `registry.build.reserved_name`.
- **Binding collisions** (`registry.build.binding_collision`): two types bound
  to the same Python module and class; every type of the group gets the
  diagnostic (with `skip_invalid`: all skipped, none wins by ordering). None
  today.

### Shared naming rule (`buldoz_core.naming`)

`binding(type) → (service module, class)`, `property_name(snake)`,
`RESERVED`: used by the front-end, `bdz sdk stubs` and the build. A keyword
service gets a trailing `_`: `aws.lambda_.Function` (Pulumi's spelling;
`aws.lambda` is a syntax error).

### Front-end and stubs

- `buldoz.providers.<ns>` reads the index only and creates each service
  submodule on first access (PEP 562 `__getattr__`), each class on first use.
- `bdz sdk stubs`: binding rule above; docstrings escaped (upstream
  descriptions with backslashes or `"""`); reserved names never emitted as
  arguments.

### Entry schema (`observe.list_complete`, proposal)

`true` when the type's list operation returns complete objects (properties
and tags), so bulk observations can be built from it alone. Absent = not
known: the backend reads each listed object it keeps. CloudFormation list
handlers only promise the primary identifier (Floci: VPC complete, IAM Role
and S3 Bucket identifiers or partial models), and nothing in the schema says
which; the generated layer never sets it, curated overlays may.

### buldoz_fake (the surfaces the AWS provider reuses)

- `FakeRegistry.types` is a lazy mapping (entries read and validated on first
  use), `collections` computed on first use; the plain tfplugin6 surface keeps
  its per-type caches lazy. A provider of ~1,700 types starts in the time it
  takes to read the index.
- Tag property values in both formats (`list_kv`, `map`) in the extension,
  the plain surface and the daemon (`buldoz_fake.tags`); the daemon's `tag`
  operation still takes `[{Key, Value}]`.
- The plain surface's tfplugin6 schema maps a union-typed property
  (`"type": ["string", "object"]`, e.g. `AWS::Events::EventBus.Policy`) to
  DynamicPseudoType (it raised before).
- `Extension._instance(backend)`: one hook building the instance every
  operation receives (observe, identify, import, apply, poll gate) from the
  backend config; the fake keeps the identity keys, a provider adds what its
  operations need (the AWS provider: the `api` tier choice per type). Before,
  the AWS provider had to override `Apply` to see `api`, so observe and
  identify could not route a type to its tier.

## Tests

- `packages/buldoz-registry/tests/test_scale.py`: ownership defaults, nested
  tags, map tags, parent-requiring lists, archive import with reasons and
  source priority, flat-member check, `skip_invalid` (generated vs curated),
  reserved names, binding collisions, CLI (RG-09).
- `packages/buldoz-frontend/tests/test_bindings.py`: naming rules,
  `aws.lambda_` and `key_` in a program, lazy service modules, stubs parse for
  keyword services and odd descriptions.
- `packages/buldoz-fake/tests/test_lazy.py`: no entry read until used; tag
  helpers.
- `conformance/engine/test_map_tags.py` (EN-43): map-format ownership tags end
  to end through the fake (fails without the fake's format support).

## Proposals

- `observe.list_complete` (above).
- `names` holds every path, definitions expanded at each use: 20 of the 27 MB
  (QuickSight Dashboard/Analysis/Template: 5.6 MB each, 27k paths). Storing
  only the exceptions in the bundle (the build already derives the rest) and
  deriving at load would cut the bundle to ~7.5 MB and the entry load of
  those types from ~6 MB of JSON; it changes the entry format (02 `names`,
  the front-end, stubs, rule 9), so it is left for a decision.
- Rebuild discovery asks `by_owner` of every bulk tagged type of each bundle
  (`rebuild.discover`): with the AWS bundle, ~1,170 list calls per region.
  When the IR is present, scoping discovery to the program's types (plus their
  children and the types of rows in state) would keep a rebuild proportional
  to the stack; without the IR the provider needs a cross-type owner query
  (AWS: Resource Groups Tagging API).
- `idempotency` stays `none` for generated types, although Cloud Control
  deduplicates `ClientToken` on real AWS: claiming `client_token` needs a
  `find_by_token` the generic handler cannot answer (Cloud Control has no
  lookup by client token).
