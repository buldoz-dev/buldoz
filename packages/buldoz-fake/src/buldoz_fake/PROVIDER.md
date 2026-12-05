# Fake provider

`python -m buldoz_fake.provider`, started by the engine (or a test) through
the go-plugin handshake (`buldoz_plugin.goplugin.launch`). It serves
`buldoz.v1.Extension` (provider.py) and the plain tfplugin6 surface
(plain.py) and forwards everything to the fake cloud daemon ([PROTOCOL.md](PROTOCOL.md)); it keeps no state except
per-phase credentials, in memory.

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
- **WhoAmI**: credentials from `UpdateCredentials` for (backend, phase), else
  the ambient identity named by the backend config. Returns the **ownership
  codec of that backend instance** (the daemon profile set by
  `control.profile` for its account/region), step 8.
- **ObserveBatch**: `by_ids`/`by_natural_key` use the daemon's `list` when the
  type has bulk observe and the selector, else one `read` per value (`via`
  READ, misses → `Absent`). `children_of` decodes the parent pid. `inventory`
  is not served (→ `Partial`). Every request ends with `Done`; a daemon error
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
  create only sends the `create` step's properties.
- **Apply update**: composites update exactly one step (`step` required);
  others send the writable desired properties, `null` for those applied
  before and now absent (back to default). Tags: `inline` types merge into the
  update; `separate` types `tag` changed keys and `untag` only keys applied
  before and no longer wanted (foreign tags survive, 03).
- **Apply delete**: `step: "empty"` is passed through for composites; a
  daemon `NotFound` is reported as `NOT_FOUND` (the engine treats it as
  success on delete, 05 § error taxonomy).
- **Events**: `UNIMPLEMENTED` (`capabilities.events=false`).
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
always uses it. Values are **JSON** `DynamicValue`s; msgpack is step 4c (a
msgpack-only request is refused with an explicit error).

- **State** is a JSON object with every schema attribute, `null` when unset.
  Write-only attributes are never stored (`null`); generated secrets are
  stored from the create response and carried over by reads (the cloud
  cannot return them again) — which is why the engine must store plain
  providers' sensitive state encrypted (15).
- **Unknowns.** JSON has no cty unknown. A planned unknown is `null` in
  `planned_state` **and** listed in `planned_private` as
  `{"unknown_paths": [["Id"], ["Arn"]]}`; `ApplyResourceChange` fills them.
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
- **UpgradeResourceState** passes the JSON state through (schema version 1).
