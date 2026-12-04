# Fake provider

`python -m buldoz_fake.provider`, started by the engine (or a test) through
the go-plugin handshake (`buldoz_plugin.goplugin.launch`). It serves
`buldoz.v1.Extension` and the tfplugin6 surface and forwards everything to
the fake cloud daemon ([PROTOCOL.md](PROTOCOL.md)); it keeps no state except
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
  daemon's *default* profile (Describe carries no backend; per-instance
  profiles are applied by the daemon's tag rules). Op families `fake:mutate`
  (50/s) and `fake:read` (200/s).
- **WhoAmI**: credentials from `UpdateCredentials` for (backend, phase), else
  the ambient identity named by the backend config.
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
  and objects → `"dynamic"`; read-only or provider-computed → `computed`,
  `sensitive` → `sensitive`, write-only → `write_only`. Resource type names
  `fake:TaggedLate` → `fake_tagged_late`. Other tfplugin6 RPCs come in 4b.
