# Fake provider

`python -m buldoz_fake.provider`, started by the engine (or a test) through
the go-plugin handshake (`buldoz_provider.goplugin.launch`). It serves
`buldoz.v1.Extension` (provider.py) and the plain tfplugin6 surface
(plain.py) and forwards everything to the fake cloud daemon ([PROTOCOL.md](PROTOCOL.md)); it keeps no state except
per-phase credentials, in memory.

Both surfaces are the provider SDK's registry-driven ones
(buldoz-python's `buldoz_provider.extension` and `buldoz_provider.plain`, the
code the AWS provider runs too), the daemon's `cloud.*` operations being
their cloud operation API; the fake adds the daemon connection, `Describe`,
its pid format and its Terraform names. What follows describes that shared
behaviour as the fake shows it.

| Environment | Meaning |
|---|---|
| `BULDOZ_FAKE_SOCKET` | daemon socket (required) |
| `BULDOZ_FAKE_REGISTRY` | fake registry bundle (default: `docs/specs/m0/fake-registry` of the repo) |

## Mapping decisions (step 4a)

- **Plain mode**: every Extension RPC first asks the daemon `cloud.config`
  (per backend instance when the request carries one); `extension: false` →
  gRPC `UNIMPLEMENTED` (07 § Plain-provider mode).
- **Describe**: `kind` `fake`, `identity_config` `[partition, account,
  region]`, types → entry hashes of the bundle index, ownership codec of the
  daemon's *default* profile (Describe carries no backend; the codec of a
  backend instance comes from WhoAmI). Op families `fake:mutate`
  (50/s) and `fake:read` (200/s).
- **Credentials** (step 12): every daemon call carries `auth = {phase,
  credentials}` — what `UpdateCredentials` handed for the request's
  (backend, phase), or `null` (ambient). The daemon logs the principal and
  phase, applies `deny_credentials` / `expire_credentials` and refuses another
  account's credentials; the credentials are never logged.
- **WhoAmI**: credentials from `UpdateCredentials` for (backend, phase), else
  the ambient identity named by the backend config. Returns the **ownership
  codec of that backend instance** (the daemon profile set by
  `control.profile` for its account/region), step 8.
- **ObserveBatch**: `by_ids`/`by_natural_key` use the daemon's `list` when the
  type has bulk observe and the selector, else one `read` per value (`via`
  READ, misses → `Absent`). `children_of` decodes the parent pid. `inventory`
  (06, `resolve` phase) lists the type's objects without `buldoz:`/`buldoz-`
  markers matching the filter `{by_ids: [identifier]}` or `{tags: {k: v}}`
  (step 12). Every request ends with `Done`; a daemon error
  becomes `Partial` then `Done`. Sensitive attributes (registry `sensitive`)
  are listed in `sensitive_paths`.
- **Identify**: PLAN → `found` for `derived` identities (same pid format as
  the daemon), else `unknown_until_create`. RECOVER → union of what
  `pid_expected`, `identifier_hint`, owner tags and the natural key find,
  minus `exclude_pids`: 0 `not_found`, 1 `found`, more `ambiguous`. The client
  token is not a recover clue: the fake cloud, like AWS, only honours it on
  create.
- **Apply create**: ownership tags + desired tags are sent in the create for
  `tag_on_create` types; otherwise the provider creates, then tags (`tag`,
  or the composite `tags` step) **in the same Apply** (05 § apply). Composite
  create only sends the `create` step's properties. A tag call that fails
  after the create (in the Apply, or in the Poll of a pending create)
  answers its error with the object's `identifier` (simulation finding F5).
- **Apply update**: composites update exactly one step (`step` required);
  others send the writable desired properties, `null` for those applied
  before and now absent (back to default). Tags: `inline` types merge into the
  update; `separate` types `tag` changed keys and `untag` only keys applied
  before and no longer wanted (foreign tags survive, 03). "Applied before" is
  `prior.owned_tags` (03 `owned_tags`; else `prior.applied`'s tag keys). A
  composite's `tags` step replaces the whole tag set in the daemon
  (put-style, like S3 `PutBucketTagging`): the provider reads the object's
  tags and sends them without the owned keys the program dropped, plus the
  wanted ones (simulation finding F8).
- **Apply delete**: `step: "empty"` is passed through for composites; a
  daemon `NotFound` is reported as `NOT_FOUND` (the engine treats it as
  success on delete, 05 § error taxonomy).
- **Events** (`capabilities.events=true`): the daemon's change feed (`cloud.events`): out-of-band
  changes only; the cursor is the daemon's change sequence number, `max_events` pages by it.
- **OwnedTypes** (`capabilities.owned_types`, proposal, 05 § owned_types): the
  daemon's tag index (`cloud.owned_types`) with the instance profile's marker
  keys; a daemon error is returned in `OwnedTypesResponse.error`. The
  capability follows `cloud.config`'s `owned_types` flag at `Describe` time.
- **Permissions** (`capabilities.permissions`, proposal, 18, M7.2): requirements
  through the SDK (`calls_for`: the calls `Extension` makes; actions from the
  registry's `api_calls`, resources `fake:<account>:<Type>/<ids>`, ownership
  conditions on tagged types), `RenderPermissionDocuments` in `fake-document`
  (statements per phase, bin-packed under `max_document_size`; the marker
  guard: see 18 § M7.2 as built), `CheckPermissions` through `cloud.simulate`.
  What it serves follows `cloud.config`'s `permissions` at `Describe` time;
  `Permissions` and the render make no logged cloud call.
- **PutSecret**: the secret is tagged with `buldoz:pid` and
  `buldoz:generation` so recover can tell fresh from stale (03 § Recover).
- **tfplugin6 schema**: one attribute per registry property; `string` →
  `"string"`, `integer`/`number` → `"number"`, `boolean` → `"bool"`, arrays
  and objects → `"dynamic"`; read-only → `computed` only, provider-computed
  or registry-defaulted → `optional`+`computed`, `sensitive` → `sensitive`,
  write-only → `write_only`. Resource type names `fake:TaggedLate` →
  `fake_tagged_late`.

- **Expired credentials** (step 8b): a daemon error whose code is `ExpiredToken`,
  `ExpiredTokenException` or `RequestExpired` (inject it with `control.fail`)
  carries `refresh_credentials: true`, so the engine refreshes and retries once
  (10 § Expiry).

## Plain tfplugin6 surface (step 4b, plain.py)

Served whatever the daemon's `extension` flag says: a plain Terraform tool
always uses it. Values come in both `DynamicValue` encodings (step 4c), and
each answer uses the encoding of the request's values:

- **msgpack** — what Terraform and OpenTofu send: cty values encoded against
  each schema's implied type (`buldoz_provider.cty`). Dynamic attributes
  (registry arrays and objects) travel as `[type JSON, value]`; values the
  provider returns are typed the way Terraform types literals (list → tuple,
  object → object), so they equal the configuration Terraform compares them
  with. A request with no value (`UpgradeResourceState`, whose stored state
  is cty JSON) answers in msgpack once any msgpack request has been seen.
  Numbers that are not exact in binary (`0.8`) stay `Decimal` and go back as
  the same decimal text, never as a float64.
- **JSON** — the contract kit's dialect from step 4b: plain JSON, dynamic
  attributes without cty's `{"value", "type"}` wrapper.

WP-08 runs OpenTofu (and, locally, Terraform) against this surface.

- **State** is an object with every schema attribute, `null` when unset.
  Write-only attributes are never stored (`null`); generated secrets are
  stored from the create response and carried over by reads (the cloud
  cannot return them again) — which is why the engine must store plain
  providers' sensitive state encrypted (15).
- **Unknowns.** In msgpack, a planned unknown is a real cty unknown. JSON has
  no unknown: there it is `null` in `planned_state` **and** listed in
  `planned_private` as `{"unknown_paths": [["Id"], ["Arn"]]}`.
  `ApplyResourceChange` fills them either way.
  Create: every read-only and provider-computed attribute is unknown.
  Update: provider-computed attributes are unknown (recomputed on every
  write), read-only ones keep their prior value. Replace (a `create_only`
  attribute changed): `requires_replace` lists it and every read-only /
  provider-computed attribute is unknown. Registry defaults are applied at
  plan time (known), so the applied state matches the plan.
- **No-op plan** returns the prior state unchanged.
- **ConfigureProvider** takes `{partition?, account, region}` (`partition`
  defaults to `fake`); resource RPCs before it answer the diagnostic
  `Invalid: ProviderNotConfigured`.
- **ApplyResourceChange blocks until done**: LROs are polled internally
  (20 ms interval); types without tag-on-create are created then tagged in
  the same call (composites through their `tags` step); composites run the
  `create` step, then every other step whose covered properties are set, in
  one call. A failure after the object exists returns its state **and** the
  error (Terraform taints it). Update sends the changed attributes (composites:
  one daemon update per changed step); `separate` tag APIs tag/untag the
  difference between prior and planned tags (a plain tool owns all of them).
  Delete treats `NotFound` as success.
- **Diagnostics**: error severity, `summary` = `"<class>: <code>"` (e.g.
  `"Throttled: RequestLimitExceeded"`), `detail` = the daemon message —
  the text the engine's per-provider pattern table classifies (05 § Errors
  in fallback). No class field exists in tfplugin6.
- **ReadResource**: `NotFound` → `new_state` null (Terraform drops it).
- **ImportResourceState**: identity data (`ResourceIdentityData`) when given,
  else the `id` string as the single primary identifier value (a JSON object
  for multi-key identities).
- **GetResourceIdentitySchemas**: identity = the registry primary identifier;
  `new_identity`/`planned_identity` are returned when known.
- **ListResource** (types with bulk observe and the `by_owner` selector): list
  config `{tags?: {k: v}}` → daemon `by_owner` filter; events carry the
  identity, the pid as display name and, if asked, the resource object.
- **Data source** `fake_caller_identity` → daemon `whoami` for the configured
  account: `{account, partition, principal}` — the curated identity data
  source of WP-07.
- **UpgradeResourceState** passes the stored state through (schema version 1):
  decoded as cty JSON in msgpack mode (Terraform's state file), as the plain
  dialect otherwise.
- **Values handed to the daemon** are plain JSON: unknowns become `null`,
  `Decimal`s become numbers.
- **Attribute names** are the registry's (`Name`, `Tags`): OpenTofu validates
  block type names but not attribute names (`configschema/internal_validate.go`,
  check commented out), so `Name = "…"` works in HCL.
- **GetSecret** (step 12): `cloud.get_secret(uri)` → the value (bytes, UTF-8) and
  version; absent → `NOT_FOUND`. `secrets` phase.
- **WrapKey / UnwrapKey** (step 14, proposal): `cloud.kms_wrap` / `kms_unwrap` under a
  per-URI fake key, the encryption context as associated data; `kms_restrict` limits a
  principal to some stacks (SC-10). `capabilities.kek_schemes` = `["kms"]`. `secrets` phase.
