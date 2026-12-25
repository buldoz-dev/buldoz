# Step 17 — plain-provider mode (fallback layer, diagnostic pattern table)

Build-order step 17 ([build-order.md](build-order.md)). Spec:
[05 § Wire protocol](../specs/m0/05-backend.md#wire-protocol) (operation
mapping, errors in fallback, plain-provider overlay), [10](../specs/m0/10-credentials.md)
(one plugin instance per backend and phase), [15](../specs/m0/15-secrets.md) (SC-12).
Tests: WP-02…WP-07, WP-09 (`conformance/plain`), and the engine suites with
the extension off.

Status: **done** (2026-12-13), except SC-12 (needs step 14) — done
2026-12-19 with [tf-aws](tf-aws.md#step-5-done-2026-12-19) step 5.

## Scope

- A fallback adapter behind `BackendClient`'s semantic interface: when
  `Extension.Describe` answers `UNIMPLEMENTED`, every operation goes through
  tfplugin6 (or tfplugin5) with msgpack `DynamicValue`s (`buldoz_plugin.cty`).
- A curated **plain-provider overlay** per provider and a **default pattern
  table** in the engine.
- The fake's plain surface gains what a real provider has and the tests need
  (credentials in the provider configuration, types without `ListResource`).
- The engine suites run against the fake with the extension off
  (`BULDOZ_TEST_EXTENSION=off`); extension-only tests are skipped with a
  listed reason (below).

## Design

**Where.** `packages/buldoz-engine/src/buldoz_engine/plain.py`
(`PlainBackend`). `BackendClient.start()` launches the provider with
`versions=(5, 6)`; when `Describe` is `UNIMPLEMENTED` and an overlay is found
(the provider's `plain_overlay` setting, else `BULDOZ_PLAIN_OVERLAYS/<kind>.json`)
it builds a `PlainBackend` and every public method delegates to it. Without
an overlay: `PlainProviderUnsupported`, as before. A thin `_TF` facade hides
the v5/v6 name differences (`GetSchema`, `Configure`) — the message fields the
fallback uses are identical.

**Schema.** `GetProviderSchema` (+ `GetMetadata` for the listable types,
`GetResourceIdentitySchemas`) is read once on the process that answered
`Describe`. An overlay type the schema lacks is not served: refused when
used (`NoFallback`, naming the missing resource type), not at start — a
provider older than its overlay, or a Buldoz provider with its extension
off serving a plan file's subset bundle, still serves its other types
(2026-12-18). Since
[tf-aws](tf-aws.md) step 3 (2026-12-18): the raw answers are cached under the
provider spec's `schema_key` (an installed provider: its zip sha256, set by
`config.providers()`) in `BULDOZ_SCHEMA_CACHE` (default
`~/.cache/buldoz/schemas/<zip sha256>.plain`, zlib); a cached entry is the
plain marker, so the next start launches nothing and sends no `Describe`.
Without a cached entry, the process that answered `Describe` and the schema
is kept, unconfigured, and becomes the first (backend, phase) instance (no
describe process). cty types are built per type on first use. A provider
whose answers lack `get_provider_schema_optional` gets `GetProviderSchema`
on every process before `ConfigureProvider`.

**One instance per (backend, phase)** (10). `update_credentials` stores the
phase's credentials and drops that instance; the next call launches a fresh
process and `ConfigureProvider`s it from the overlay's `provider_config`
template (backend config + that phase's credentials). A refresh is the same
thing (restart).

**Pids** are built by the engine: `<kind>/<identity_config values>/<type>/<JCS
of the identity>`; keys a type lists in `global_config` read `-` (global
resources: every backend sees the same pid).

**Per operation** (05 § Operation mapping):

| op | fallback |
|---|---|
| `whoami` | `ReadDataSource` of the overlay's identity data source; its fields → identity; none → `IdentityUnavailable` (an `IdentityMismatch`: the run is refused before the phase's first call) |
| `observe` | `by_ids`: parallel `ReadResource` (≤8), null state or `NotFound` → absent, other errors → partial; `by_owner`: `ListResource` with the owner markers as tag filter (types the provider lists and the overlay tags), results re-filtered; `by_natural_key`: read by id when the key holds the identity attributes; `inventory`: `ListResource` without owner filter, objects without a managed-by marker; `children_of`, `unowned_since`: partial (`NoFallback`) |
| `identify` | plan: identity attributes present in the desired values → pid, else `unknown_until_create`; recover: `ListResource` by the markers (one → found, several → ambiguous), else `ReadResource` by identity |
| `apply` | `PlanResourceChange` + `ApplyResourceChange`, always `Done`, whole resource. Config = every schema attribute (computed-only nulled), markers merged into the overlay's tag attribute. Update: ProposedNew carries computed values over; an attribute Buldoz never applied and does not set keeps its observed value, tags others added stay (three-way rule — a plain write is whole-resource). `requires_replace` on an update → `Invalid` (the registry must mark the path create-only). A create answering an error *and* a new state made its object (Terraform keeps it, tainted): the error names it (`identifier`, 05 § apply, F5); the executor's retag of such an object sends every desired value over the object read now (whole resource), not the tags alone (2026-12-18) |
| `import` | `ImportResourceState` (identity when the provider has a schema for it) + `ReadResource` |
| `events` | `None` (no capability) |
| `poll`, `put_secret`, `secret_meta`, `get_secret` | `Invalid`/`NoFallback` |

**Description** synthesized for the engine: `contract 0`, `plain: true`,
capabilities all false (`events`, `lro`, `unowned_since`, `put_secret`, and
two new ones the engine reads with default true: `steps`, `client_token`),
the overlay's codec, `concurrency = {max_inflight: overlay or 8, rates: {},
op_family: {}}`.

**Engine changes** (minimal; the rest of the engine is unchanged):

- `BackendClient.supports(type, selector)`: always true with the extension.
  `observe.py` uses it for the owner list and `children_of`; `rebuild.py`
  marks a bulk type the provider cannot list `coverage.not_discoverable` and
  skips `children_of` / `by_natural_key` it cannot serve.
- `execute.py` (`_stepwise`): composite steps are separate calls only when
  `capabilities.steps` is not false; otherwise the composite is one call
  (create, update, tags-only revert) and its row has no `substeps`.
  `recover.py` builds no `substeps` either.
- `execute.py`: a create of a client-token type on a provider without client
  tokens takes the same "look for the first attempt's object" path as types
  without one (markers via `identify`), so a lost create response creates
  no duplicate (WP-09).
- `run._clients`: a provider spec may carry `plain_overlay`.

**Errors.** `classify()` reads the first error diagnostic: the overlay's
rules (`match` regex, `field` summary/detail/any, `class` or `$class` from a
named group, optional `code`, `refresh_credentials`), then the engine's
`DEFAULT_PATTERNS` (expired token → Transient + refresh, throttling, already
exists, dependency, access denied, quota, not found, in progress, invalid),
unmatched → `Fatal`. A failed RPC (plugin crash) → `Transient` when
unavailable / deadline, else `Fatal`.

**The fake.** Its plain surface takes `credentials` (optional, sensitive,
dynamic) in the provider configuration and forwards them on every daemon
call with `surface: tfplugin` (the call log records `surface`); its pids now
use the plain format (same pids whether the extension is on or off);
`BULDOZ_FAKE_PLAIN_UNLISTED` hides `ListResource` for listed types (WP-05);
`BULDOZ_FAKE_PLAIN_QUIRKS` gives types what hashicorp/aws does (reads by
`id` only, nested blocks refusing null, list objects without tags, a list
configuration without a tag filter) and `BULDOZ_FAKE_PLAIN_SCHEMA_REQUIRED`
drops `get_provider_schema_optional` (WP-10, WP-11; `buldoz_fake/plain.py`);
`BULDOZ_FAKE_EXTENSION=off` starts the daemon with the extension off. Its
overlay `buldoz_fake/overlays/fake.json` is generated from the registry
(`python -m buldoz_fake.overlay <registry>`; a test keeps them equal).

## Overlay (proposal)

```json
{
  "kind": "fake",
  "provider": "registry.opentofu.org/buldoz/fake",
  "launch": {"auto_mtls": true},
  "identity_config": ["partition", "account", "region"],
  "provider_config": {"account": "config.account", "region": "config.region", "credentials": "credentials"},
  "identity": {"data_source": "fake_caller_identity", "principal": "principal",
               "fields": {"partition": "partition", "account": "account"}},
  "list_config": {"tags": "$owner_tags"},
  "ownership_codec": {"keys": {"managed_by": "buldoz:managed-by", "stack": "buldoz:stack",
                               "address": "buldoz:address"},
                      "value_charset": "…", "value_max": 256, "case_sensitive": true},
  "max_inflight": 8,
  "types": {"fake:Named": {"tf_type": "fake_named", "identity": ["Name"], "global_config": ["region"],
                           "tag_attribute": "Tags", "tag_format": "list_kv"}},
  "diagnostics": [{"match": "^(?P<class>Throttled|…): (?P<code>\\w+)$", "field": "summary", "class": "$class"}]
}
```

`provider_config` values: `"config.<key>"` (backend config), `"credentials"`
(the phase's credentials object), `"credentials.<key>"`, or a literal; a
`default_tags` that sets, or an `ignore_tags` that hides (`keys`,
`key_prefixes`), a marker key is refused, at load for literals and before
the launch for resolved values.

Per-type keys added by [tf-aws](tf-aws.md) step 1 (2026-12-18), for what
hashicorp/aws does:

- `read_id`: the attribute the provider reads and imports by (SDKv2: `id`).
  The engine fills it from the identity before `ReadResource`, a plan/apply
  of an existing object and `ImportResourceState` (the import id text), and
  never sends it in a configuration. Value: `read_id_format`
  (`"{GroupId}/{MemberName}"` over the identity) or the single identity
  attribute's value.
- `list_config`: this type's list configuration (`{}` = no filter),
  instead of the overlay-wide one (default `{tags: "$owner_tags"}`). Values:
  `$owner_tags`, `config.<key>`, literals; keys the type's list schema lacks
  are dropped.
- `list_complete: false`: listed objects lack attributes (IAM roles are
  listed without tags): each one is read (≤ `max_inflight` in parallel)
  before the owner filter.

Values sent for absent nested blocks follow Terraform: list and set blocks
→ empty collections, map → `{}`, group → an object of nulls.
`launch.auto_mtls: false` for Go Terraform providers (step 4b caveat).
Registry property names are the provider's attribute names (the registry
layer generated from `GetProviderSchema`, 11); a mapping between
CloudFormation-style and provider names is out of scope here.

## Test results

- `conformance/plain` (WP-02…07, WP-09) + units: 42 passed, SC-12 skipped
  (step 14); 3 runs identical.
- Whole suite, extension on (S3 + real providers): 842 passed, 3 skipped;
  crash suite 94 passed, 13 skipped (as before).
- Extension-off run (`BULDOZ_TEST_EXTENSION=off`): engine, drift, planfile,
  credentials, rebuild, registry 72 passed, 29 skipped; crash 82 passed,
  25 skipped (13 as with the extension + 12 extension-only). Every
  extension-only skip is listed below.
- After rebasing onto steps 14, 14b, 15 and M2/M3: whole suite, extension on
  (S3, Floci, real providers): 991 passed, 14 skipped; crash 112 passed,
  14 skipped. Extension off, whole `conformance/` except `aws/` and `crash/`:
  every test passes or is skipped with its reason (KMS stack keys, secret
  sinks and the extension's own contract tests added to the list). The AWS
  provider now parses its own pids (the fake's pids became JCS-based here).
- 2026-12-18: the run had rotted (101 failures on main, nothing ran it):
  fixed in the engine (overlay types the provider lacks, failed creates
  answering a state, whole-resource retag, the call timeout), in the
  harness (`bdz` and custom-bundle tests without the overlay, the rebuild
  harness's backend config), or listed below. Whole suite, extension off:
  891 passed, 255 skipped. In CI since then: job `plain` of
  `.github/workflows/ci.yml` (pull requests and main; the suites that start
  a provider).

## Extension-only tests (skipped in plain mode)

Source of truth: `conformance/plain_skips.py`.

| Test | Reason |
|---|---|
| SC-10, RV-06 (decrypt rights) | stack keys wrapped by a backend KMS: kms wrap/unwrap have no tfplugin fallback |
| SC-04, RV-10, PP-09 (sink variant) | secret sinks: put_secret / secret_meta have no tfplugin fallback |
| CF-02 extension mode (permissions check too), WP-06 | they test the extension itself |
| EN-10, DR-01 `exclusive_extra_child`, RB-06 | no `children_of` fallback: exclusive collections are not listed through their parent |
| DR-07, RB-01 (with and without IR), RB-02, DR-05 | same (their stacks hold rules to rebuild or list); WP-05 rebuilds the other types |
| EN-15 `[gcp]`, EN-16, RB-07, RB-08 | one ownership codec per plain provider (the overlay's): no per-instance codec from `WhoAmI` (gcp-profile hashed addresses) |
| EN-30 same client token, EN-20 `C2/C4-create-opaque` | no client token; a `state_only` object has no markers to be found by |
| EN-31 | no op families / rates from `Describe`: concurrency cap only |
| EN-55 throttled past `max_attempts`, RB-12 | a plain provider sends a throttled call again inside (05 § Errors in fallback, WP-16): the engine never sees the injected throttles whose retries the tests count (EN-30's throttled case runs, expecting none) |
| EN-33 (both) | no etag precondition: a concurrent change is not detected at apply |
| EN-41 (fresh/stale), EN-42 | `by_ids` is one `ReadResource` per row, not a batched list |
| EN-41 (events, expired history) | no change events: freshness is `max_age` only |
| CR-* (whole suite) | the suite's program reads `db_password` from the fake's secret store; `get_secret` has no tfplugin fallback. Per-phase instances: WP-07 |
| EN-21 | no `unowned_since` selector: no orphan-suspect listing |
| EN-22, EN-23 (both) | no composite steps: the whole resource is one call (WP-04) |
| EN-24 rejected token, EN-25, EN-51 (all, crash too) | no LRO token: nothing to resume or lose (WP-03) |
| EN-26 | a plain provider waits inside its call (internal polling): the engine cannot stop it at the lease deadline |
| EN-39 | a plain provider polls a long-running delete inside its call: the engine's delete deadline cannot stop it (the provider's own LRO limit does) |
| EN-29 (both) | secret sinks need a Buldoz provider |
| EN-54 (refusals, plan file too) | a plain provider reports no registry entry hash (the engine builds its entries): nothing to compare |
| CF-02 lagging / throttled / cleanup, `check_*` variants | the contract kit's extension checks drive buldoz.v1 RPCs (the `plain_check_*` variants run) |
| FN-09 extension variants, FN-11, FN-09 hash variant | the kit's `check_functions` drives `CallFunctions`; a plain provider lists no function entry hash (`plain_check_functions` and FN-10 run) |
| FN-10 extension comparison | compares the plain path with the extension's `CallFunctions` |
| F5 unfindable type made then failed | no `unowned_since` selector: no orphan-suspect listing |
| sink write failing after the create, F9, F13 | secret sinks need a Buldoz provider |
| create whose polls fail | no LRO token: Pending and polls happen inside the provider's call |
| F15 | no etag precondition: the lost update's retry is not refused |
| PM-03, PM-04, PM-05, PM-06, PM-07, PM-08, PM-09, PM-10, PM-13 (the field; its absence in plain mode runs), PM-14, PM-15, PM-16, PM-17, PM-19, `permissions check` and `policy` text (M7.3) | the permissions capability is a buldoz.v1 service: a plain provider is taken at overlay level (PM-11), nothing renders or enforces |
| finding 6 (partial composite converged outside) | no composite steps |
| finding 13 (store consistency error stops running actions) | a plain provider waits inside its call: an abort cannot stop the call already running |
| EN-47 lost create of a tagless type | a tagless type whose identity the provider generates: found by markers or identity only, not by natural key |
| EN-44 (both), RB-15 `[True]` | the overlay's identity of `fake:Named` / `fake:Composite` is their natural key: read by identity at once, no search to lag (the tests' premise) |
| EN-45 without the declaration | a plain provider reads the object back after its update: the lagging update result never reaches the engine |
| EN-57 stale read after an update (run and plan), after a create, outside the window, `bdz refresh` | a plain provider reads the object back after its write: that read and the apply's settle reads (EN-45) take the fake's lagging reads before the next run (the change within the window, the counter-case and the agreeing read run) |
| EN-58 a later step's read-back on a lagging composite | no composite steps on a plain provider: the whole resource is one `ApplyResourceChange` (WP-04) |
| RB-10, RB-13 | no `owned_types` index: rebuild lists every type |
| MV-14 | one ownership codec per plain provider (gcp-profile digest markers) |
| the simulation (`conformance/sim`) | every seed draws extension-only features (sinks, LRO polls and C3 crashes, composite steps, client tokens). Seeds 23 and 40 (a create whose read-back failed: buldoz-python answered a null state, then the engine dropped the object an error named on a `tag_on_create` type) run clean in plain mode since buldoz-python ed23a21 and the engine fix of 12-18 |

## Decisions (proposals, for review)

1. **Overlay format** above; found through `plain_overlay` or
   `BULDOZ_PLAIN_OVERLAYS`. No overlay → refused, as before step 17.
2. **The fake's pids use the plain format** (`…/<type>/<JCS identity>`), so
   a backend keeps its pids when the extension is switched off. Buldoz
   providers SHOULD do the same.
3. **`global_config`** per overlay type: identity-config keys that do not
   scope a global resource read `-` in its pid (05's formula alone would give
   two pids to one global object seen from two regions).
4. **Whole-resource writes keep foreign values**: on update, attributes Buldoz
   never applied keep their observed value and foreign tags stay. Without
   this, every plain update would erase what others set (EN-08, DR-03 fail).
5. **Two new capabilities** read with default true, `steps` and
   `client_token`, so the executor needs no "is plain" test.
6. **`by_natural_key` → `ReadResource`** when the key holds the identity
   attributes; **`inventory` → `ListResource`** without owner filter.
7. **Lost create on a client-token type without client tokens** → identify
   by markers before retrying (no duplicate; WP-09).

## Known limits

- EN-26: a blocking provider call outlives the lease deadline. A future
  `StopProvider` on deadline would cut it.
- Per-instance ownership codecs (several tag profiles behind one plain
  provider) are not expressible in the overlay.
- Secrets and sinks need a Buldoz provider (05 mapping table).
- Concurrency in plain mode is the overlay cap only; not measured by a test.
