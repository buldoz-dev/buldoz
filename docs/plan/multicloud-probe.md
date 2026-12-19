# Multicloud probe: is Buldoz AWS-shaped?

Goal: check, before the engine contracts and the native mapping format freeze
(the format is meant to carry over to the Rust implementation), that neither
assumes AWS. Then plan cheap real-cloud runs on GCP and Azure.

Method:
- Run five non-AWS Terraform providers through today's plain-provider path,
  against local emulators: hashicorp/google, hashicorp/azurerm,
  hashicorp/kubernetes, cyrilgdn/postgresql, and integrations/github
  (read-only).
- Review the native mapping format (`buldoz-aws/docs/specs/mapping-format.md`)
  against GCP's and Azure's API definitions, without running anything.
- Research the real-cloud setup: credentials, cost, and cleanup.

Status: **probe done, plan proposed** (2026-12-19). Nothing was changed in the
engine and nothing touched AWS test-infra.

Evidence is in [`probes/multicloud/`](../../probes/multicloud/): scripts,
generated overlays and JSON results; its README says how to rerun them. All
numbers were measured on this machine against engine main 4e0a5b8 (the
AMD laptop of [tf-aws.md](tf-aws.md)), through two drivers:
- `BackendClient` → `PlainBackend`, driven by `lifecycle.py`;
- the real `bdz` CLI, driven by `cli.py` (GCP and Azure only).

Spec context: [05](../specs/m0/05-backend.md) (operations, poll/LRO,
etag preconditions, error taxonomy, plain overlay),
[09](../specs/m0/09-drift.md) (refresh `auto`, `max_age`),
[03 § Ownership codec](../specs/m0/03-state.md) (azure/gcp marker profiles
already specified), [18](../specs/m0/18-permissions.md) (permission model,
GCP/Azure sketches), [tf-aws.md](tf-aws.md) (the AWS run of the same path).

## Summary

**The engine contracts hold.** Pids, markers, the error taxonomy, plan-time
provider plans, natural keys and `identify(recover)` all worked unchanged
for every provider. The ownership codec already had the right GCP and Azure
profiles (spec 03): GCP addresses were digested to 54 characters, Azure tags
were written verbatim.

**The plain overlay, the importer and the CLI defaults are AWS-shaped.**
That is where every failure came from. Of the 22 gaps below:
- most are overlay keys and importer rules: identity default,
  `read_id_format`, label read/write split, nested tag paths, label rules;
- a few are CLI and front-end defaults that only know `region`/`account`;
- six are engine semantics that the clouds stress differently: refresh of
  label-less types, delete confirmation, parent-scoped lists, an index for
  owner lookups, ID normalisation, and in-call LROs.

**Per provider:**

| Provider (version) | Emulator | Result |
|---|---|---|
| google 8.12.0 | floci-gcp 0.16.0 | Create, read, delete, firewall update, drift, import and recover work, **once the identity is natural with `read_id`**. With the importer's default identity `id`, reads answered an empty object as found and deletes silently did nothing (objects leaked). Bucket markers are written but never seen again (`labels` vs `effective_labels`), so `by_owner` and rebuild miss the bucket. A plain `plan` does not see firewall drift (label-less type, `max_age`). Every Compute operation takes ≈ 10 s: the provider's own polling. |
| azurerm 5.16.0 | floci-az 0.20.0 (TLS) | Everything works: create, update, drift (markers removed outside are restored, foreign tags kept), import, destroy. Resource group ≈ 20 s, every other operation ≈ 10 s (provider LRO polling). The rebuild finds the resource group and NSG but **not the vnet or subnet**: the vnet's list resource needs `resource_group_name`, and subnets carry no tags. |
| kubernetes 3.6.0 | k3s 1.34 (control plane only) | Namespace, configmap and deployment: create, update, drift, revert and import work in milliseconds. **No markers at all**: labels sit in `metadata[0].labels` and the importer classes all 80 types `state_only`. The revert dropped a foreign label: the provider owns the whole map. Reading a namespace right after its 6 s delete still finds it (Terminating). `kubernetes_manifest` (CRDs, custom objects) cannot be imported (nested, dynamic identity). |
| postgresql 1.27.0 | postgres 17 | With natural identities and `read_id_format`, everything works in milliseconds, including natural key and recover. With identity `id`, grants were "not found" and their deletes failed Fatal. Grant and default privileges support no import (rebuild by natural key only), change only by replace, and read as still **present** after delete (empty privileges). No `whoami`. |
| github 6.13.0 | the real API, read-only | `whoami`, repository read and import work (0.7–1.1 s per call). A label read by id answers not found: the provider reads `repository`/`name` from prior state, not from `id`. No list resources, no identity schemas, no tags. Mutations were not run: the CLI token cannot delete repositories, so a sandbox repository would have been left behind. |

**Native mapping format.** v1 is AWS-shaped in five places, the "SDK boundary":
- operation and shape names come from botocore;
- error classification uses AWS codes;
- pagination comes from botocore paginators;
- tag APIs (and the `aws:` prefix rule);
- the Resource Groups Tagging index.

Everything else carries over: calls, `wait`, `let`, selectors, natural keys,
codecs, conformance vectors.

The proposal (additive, `format: 1` kept) has two parts:
1. Declare an **API family** per mapping (`aws` / `google` / `azure`) with a
   family **adapter**: auth, request encoding, pagination, LRO polling,
   error envelope, idempotency parameter.
2. Add four constructs: `lro`, `precondition`, `tags.via`, and `owned.index`.

One model-driven driver fits all three clouds. The per-cloud code is a protocol
adapter of a few hundred lines; per-resource curation stays unavoidable (none
of the three clouds' API definitions says which fields are create-only, except
Azure's `x-ms-mutability`).

**Real-cloud runs are almost free.** All the probe types are free or nearly:
VPC networks, subnets, firewall rules, resource groups, vnets, subnets, NSGs,
and empty buckets / storage accounts with a few dozen operations. A nightly run
costs **< $0.05/month per cloud** in cloud charges, plus a few minutes of the
existing CodeBuild runner. The credential path needs no stored secret:
1. **AWS IAM outbound identity federation** (GA 2025-11) gives the CodeBuild
   role a signed JWT.
2. **GCP Workload Identity Federation** (OIDC provider) and an **Entra
   federated credential** each trust that JWT.

The Entra half is documented by Microsoft only for Agent ID, so it is verified
on the first run, with GitHub OIDC as the fallback. ◆ decisions are at the end.

## Part 1: the probe

### Acquisition and import (engine installer, schema cache, `bdz-registry`)

| Provider | Version | Executable | Install (cold / cached) | `GetProviderSchema` | Schema | Types / data sources / list resources / identity schemas | Protocol |
|---|---|---|---|---|---|---|---|
| hashicorp/google | 8.12.0 | 141 MB | 1.52 s / 0.13 ms | 0.24 s | 6.66 MB | 1,423 / 476 / 154 / 976 | 5 |
| hashicorp/azurerm | 5.16.0 | 228 MB | 1.92 s / 0.14 ms | 0.18 s | 2.65 MB | 1,115 / 399 / 132 / 206 | 5 |
| hashicorp/kubernetes | 3.6.0 | 66 MB | 1.03 s / 0.13 ms | 0.08 s | 2.19 MB | 81 / 27 / 0 / 42 | **6** |
| cyrilgdn/postgresql | 1.27.0 | 28 MB | 1.17 s / 0.13 ms | 0.03 s | 18 KB | 15 / 3 / 0 / 0 | 5 |
| integrations/github | 6.13.0 | 27 MB | 1.37 s / 0.13 ms | 0.03 s | 128 KB | 88 / 75 / 0 / 0 | 5 |

The installer works unchanged from `registry.opentofu.org` (lock pins 13–15
platforms per provider), and protocol 6 (kubernetes) went through the same
path without a change. The third-party namespaces need `signing_keys`
fingerprints, which the probe took
from the registry's answer:
- postgresql `3F2775D8EBF631141A8353BD418F268A88A6D481`;
- github `F31928FACE52F1A13A6C60EA38027F80D7FD5FB2`.

This is as designed (13 § Providers), but a user adding a third-party provider
has to find the fingerprint somewhere; see gap G21.

**Importer.** google: import 1.2 s, build 0.8 s; azurerm: 0.7 s + 0.5 s.
What it got wrong:
- **google**: it maps `tags` to ownership on 20 types. Those `tags` are
  Resource Manager tags: input-only, bound to `tagKeys/…` IDs, not labels.
  It misses `labels` on the 322 labelled types (329 types have tags or labels).
  Result: 1,403 types `state_only`, 20 wrong `tags`.
- **azurerm**: it finds 390 types with tags and classes 725 `state_only`.
  That is right for subnets and child objects.
- **kubernetes**: all 80 importable types are `state_only` (labels are nested
  in `metadata`). `kubernetes_manifest` is skipped: "no id attribute and no
  identity schema attribute required for import".
- Every type gets identity `id` (the step 4 default). For GCP, PostgreSQL
  and GitHub that default is **unsafe** (G1, G2).

### GCP: hashicorp/google 8.12.0 on floci-gcp 0.16.0

**Types:**
- `google_compute_network`, `google_compute_firewall`: global;
- `google_compute_subnetwork`: europe-west1;
- `google_storage_bucket`.

**Provider config (overlay):**
- `compute_custom_endpoint` / `storage_custom_endpoint` /
  `resource_manager_custom_endpoint` pointing at floci;
- `access_token` from credentials;
- `add_terraform_attribution_label: false`. Otherwise the provider adds
  `goog-terraform-provisioned` to every label set.

**Lifecycle through `BackendClient`** (natural identity `name`, `read_id: id`,
`read_id_format` with a literal project):

| Type | create | read | update | drift seen / reverted | delete | read after delete |
|---|---|---|---|---|---|---|
| network | 10.1 s | 8 ms | ✗ floci 501 | ✗ floci 501 | 10.0 s | absent |
| subnetwork | 10.0 s | 8 ms | ✗ floci 501 (`setPrivateIpGoogleAccess`) | ✗ floci 501 | 10.0 s | absent |
| firewall | 10.0 s | 8 ms | 10.0 s | ✓ `source_ranges` / ✓ (10.0 s) | 10.0 s | absent |
| bucket | 13 ms | 10 ms | 20 ms | ✓ labels / ✓ foreign labels kept | 6 ms | absent |

**Other steps:**
- `whoami` (`google_client_config`): 93 ms.
- Natural key, `identify(recover)` and import pid = create pid: ✓ for all four.
- The bucket's `by_owner` finds nothing and its imported tags are `{}` (G4).
- Create-only changes: `description` on network and subnetwork, `location` on
  the bucket.
- On the firewall, the create-only change chosen (`network`) came back with
  `requires_replace: []`. Not explained; to check on real GCP.

**The 10 s are the provider's.** floci completes Compute operations in 50 ms.
The provider polls the operation, and the first poll lands about 10 s after the
call. The engine sees one blocking `ApplyResourceChange`. Real GCP operations
on these types take a few seconds, so the floor is the provider's poll interval,
not the API.

**The importer's default identity `id` is unsafe on google**
(`results/lifecycle-gcp-identity-id.json`):
- The provider builds the read URL from `name`. With `name` null it GETs the
  collection and returns an empty object, which the engine counts as **found**.
- Updates then planned false `requires_replace [name, id]`.
- Deletes were no-ops: objects leaked and were removed by hand.

The natural identity `name` *without* `read_id` failed the other way (SDKv2
needs a non-empty `id`): reads answered "gone" and deletes were silent no-ops.
Only natural identity plus `read_id` plus `read_id_format` works (G1, G2).
And `read_id_format` can only use identity values, so the project had to be
written in literally: `projects/bdz-probe/global/networks/{name}`.

**Full engine (`bdz`, `results/cli-gcp.json`):**

| Step | Result |
|---|---|
| plan (create) | 1.1 s, 4 creates |
| apply | 20.6 s: network 10 s, then firewall, subnetwork and bucket in parallel 10 s |
| plan, no change expected | **perpetual bucket revert**: `force_destroy: true → true [drift]` (virtual field, G9) and labels shown as drifted (markers not observed, G4) |
| firewall drift (REST PATCH) then plan | **not seen**: the firewall has no tags and so no bulk owner selector, and 09's `auto` refresh re-reads it only after `max_age` (10 min). `bdz refresh` sees it (G8). |
| apply revert / apply `-c v=2` | 0.7 s / 10.7 s |
| rebuild into an empty store, same store id, with program | 3 rows: network, firewall and subnetwork by natural key. **The bucket is missing**: its markers are not observed (G4). The plan afterwards: bucket `create`, firewall and subnetwork `record`. |
| `rebuild --no-program` | refused: "no backend to search: give the program, or `backends=`" (G16) |
| destroy | 20.6 s |

**Perpetual-diff suspects for the real run:**
- the `network` reference on subnetwork and firewall: a short name is sent and
  a full self-link comes back (G12);
- `force_destroy`;
- the three label maps (`labels`, `terraform_labels`, `effective_labels`).

### Azure: hashicorp/azurerm 5.16.0 on floci-az 0.20.0

**Types:** `azurerm_resource_group`, `azurerm_virtual_network`,
`azurerm_subnet` (`state_only`: subnets cannot carry tags),
`azurerm_network_security_group`.

**Provider config:**
- `environment = "stack"` with `metadata_host` pointing at floci;
- `resource_provider_registrations = "none"`;
- `use_cli = false`;
- client id and secret from credentials;
- floci's CA added to `SSL_CERT_FILE` (already in the allowlist). azurerm
  refuses plain http.

**Lifecycle through `BackendClient`:**

| Type | create | read | update | drift seen / reverted | delete |
|---|---|---|---|---|---|
| resource group | 20.2 s | 34 ms | 13 ms | ✓ tags / ✓ markers back, foreign kept | 20.0 s |
| virtual network | 10.0 s | 10 ms | 10.0 s | ✓ / ✓ (10.0 s) | 10.0 s |
| subnet | 10.0 s | 10 ms | 10.0 s | — (no tags) | 10.0 s |
| NSG | 10.0 s | 13 ms | 10.0 s | ✓ / ✓ (10.0 s) | 10.0 s |

**Other steps:**
- `whoami` (`azurerm_client_config`): 427 ms.
- Import pid = create pid on all four; imported tags include the markers.
- `by_owner` and recover:
  - ✓ for the resource group and the NSG;
  - **∅ for the vnet**: its list resource requires `resource_group_name`, an
    RG-scoped exclusive container (G13);
  - not supported for the subnet (no tags; its list needs
    `virtual_network_id`).
- Create-only `location` and `virtual_network_name`: ✓.

As on GCP, the 10 s and 20 s are the provider's LRO polling; floci answers
at once.

**Full engine (`results/cli-azure.json`):**
- plan: 1.6 s.
- apply: 41.1 s, three waves: RG, then vnet and NSG, then subnet.
- no-change plan: **No changes**.
- Drift: an outside PATCH replaced the tags, removing the markers. `plan` shows
  it, and the apply restores the markers (10.7 s).
- Update: 10.9 s.
- Rebuild with program: **2 rows (RG, NSG)**. The vnet and subnet are missing,
  so the next plan would create them again, a duplicate vnet (G13).
- `--no-program`: refused (G16).
- destroy: 41.0 s.

**Not observed but certain on real Azure.** ARM IDs are case-insensitive, and
API answers do not keep the case of the request (`resourceGroups` vs
`resourcegroups`). The plain pid is the JCS of the provider's `id`, so the
same object can get two pids. Spec 03 already lowercases for the native `azure`
kind; the plain path needs the same rule (G14).

### Kubernetes: hashicorp/kubernetes 3.6.0 on k3s 1.34

**Setup.** Control plane only (`server --disable-agent`; rootless podman has no
cpuset cgroup), so no pod ever ran. The deployment used
`wait_for_rollout = false`: the default would block until the provider's
10-minute timeout.

**Types:** `kubernetes_namespace_v1`, `kubernetes_config_map_v1`,
`kubernetes_deployment_v1`. Identity `id` (`ns/name`) works here: the provider
reads by `id`.

| Type | create | read | update | drift seen / reverted | delete | read after delete |
|---|---|---|---|---|---|---|
| namespace | 63 ms | 8 ms | 11 ms | ✓ labels / ✓, **foreign label removed** | 6.2 s | **still present** (Terminating) |
| configmap | 14 ms | 15 ms | 15 ms | ✓ `data` / ✓, added key removed | 8 ms | absent |
| deployment | 48 ms | 19 ms | 47 ms | ✓ `kubectl scale` 2→5 / ✓ back to 2 | 16 ms | absent |

**Whoami.** `kubernetes_server_version` returns `1.34.2+k3s1`, the cluster,
not the caller. There is no `SelfSubjectReview` data source.

**No markers, no owner listing, no program-less rebuild.**
- Labels are at `metadata[0].labels`, and `tag_attribute` is top-level only
  (G5).
- The provider has no list resources.
- Natural key and recover therefore answer ∅. Import works.

**Exclusive maps.** Without server-side apply the provider replaces the whole
`labels` and `data` maps. Foreign labels (a controller's, another team's) are
removed on every revert. The engine keeps foreign *tags* only for
`tag_attribute` (`_keep_foreign`).

The SSA variant (`kubernetes_manifest`, `field_manager`) would keep fields
other managers own, which is the Kubernetes-native answer to "foreign". It is
also what HPA-managed `replicas` needs: here the revert of `kubectl scale`
would fight an autoscaler.

**Diff granularity.** The drift report showed the whole `metadata` block as
changed, because `resource_version` moves on every write. The revert was right
(only `labels` were sent), but the report is noisy. Nested blocks need a
per-leaf diff that skips computed leaves (`resource_version`, `uid`,
`generation`) (G10).

**Finalizers.** The namespace delete returned after 6.2 s (the provider waits
for part of the termination). A read right after still found it, Terminating;
it disappeared some seconds later. The engine accepts a delete's success as
final; a confirming read needs a "terminating counts as absent" rule (G7).

**CRDs and custom objects.** Out of reach through the plain path:
- `kubernetes_manifest` has a dynamic schema (`manifest` is
  DynamicPseudoType) and an identity nested inside it.
- It needs API access at plan time to fetch the CRD's OpenAPI.

A native Kubernetes driver would take schemas from the cluster
(`/openapi/v3`, CRDs included). That makes the schema a property of the
cluster, not of a provider version. The registry would then need a "schema
from the target" layer, keyed by CRD name and version. resourceVersion is a
real etag (05 preconditions), and `watch` would make 09's `events` refresh
cheap. Noted, not designed (◆ D9).

### PostgreSQL: cyrilgdn/postgresql 1.27.0 on postgres 17

**Types and natural identities:**

| Type | Identity | `read_id_format` |
|---|---|---|
| `postgresql_role` | `name` | `{name}` |
| `postgresql_database` | `name` | `{name}` |
| `postgresql_schema` | `database`, `name` | `{database}.{name}` |
| `postgresql_grant` | `role`, `database`, `schema`, `object_type` | `_`-joined |
| `postgresql_default_privileges` | `role`, `database`, `schema`, `owner`, `object_type` | `_`-joined |

Everything is ownership `natural_key`: nothing here has tags.

| Type | create | read | update | drift | import | delete / read after |
|---|---|---|---|---|---|---|
| role | 52 ms | 34 ms | 27 ms | ✓ `connection_limit` 20→5, reverted | ✓ | 15 ms / absent |
| database | 158 ms | 51 ms | 44 ms | — | ✓ | 123 ms / absent |
| schema | 53 ms | 38 ms | 21 ms | — | ✓ | 16 ms / absent |
| grant | 38 ms | 28 ms | ✗ replace only | not exercised | ✗ not supported by the provider | 18 ms / **present** |
| default privileges | 44 ms | 33 ms | ✗ replace only | — | ✗ not supported | 18 ms / **present** |

Natural key and recover: ✓ for all five. Whoami: none (the provider has no
identity data source).

**What this provider shows:**
- **Identity `id` breaks relationship resources**
  (`results/lifecycle-pg-identity-id.json`):
  - grant and default privileges read by `id` answered not found, because the
    provider reads them by fields;
  - their deletes failed Fatal ("could not find schema ''", "zero-length
    delimited identifier") because the prior state the engine sent had empty
    fields;
  - natural key lookups returned `[]` because in plain mode
    `by_natural_key` only works when the key is the identity (G3).
- **Provider ids are ambiguous**: `bdz_app_bdz_db_app_schema` joins names with
  `_`. The engine must never parse them; the natural identity is the key.
- **Replace-only relationships**: a privileges change plans
  `requires_replace`. The engine correctly refused it as an update (the probe
  sent one). The real plan is delete-then-create on the same natural key: a
  window with no privilege, and create-before-destroy is impossible. The
  planner must order it and say so.
- **Exclusive collections**: a grant resource owns every privilege of its
  key, and revokes the ones it does not list. Two resources on one key fight;
  the engine's natural-key uniqueness check within a program catches that.
- **"Gone" = empty**: after revoke, the provider still reads the grant (empty
  `privileges`), so a confirming read says present (G7).
- **Reachability and credentials**: a real database is on a private network.
  The runner needs a route to it (VPC runner, SSM tunnel), and per-phase
  credentials (`credentials.username`/`password`, or the provider's RDS IAM
  auth) go through the overlay as on AWS. Nothing to change in the engine
  contracts.
- **Rebuild without tags**: works through natural keys with the program.
  Without the program there is nothing to search (G16).

### GitHub: integrations/github 6.13.0, read-only against buldoz-dev/buldoz

**Why read-only.** The CLI token's scopes are `admin:public_key`, `gist`,
`read:org`, `repo`, with **no `delete_repo`**. A `buldoz-probe-sandbox`
repository created by the probe could not have been deleted afterwards, so it
was not created. Mutations wait for the `buldoz-sandbox` org (Part 3). The
free org plan would anyway refuse branch protection and rulesets on private
repositories.

| Step | Result |
|---|---|
| whoami (`github_user`, empty username) | ✓ the authenticated user, 1.1 s |
| `github_repository` read by `id` = `buldoz` | ✓ 0.79 s |
| repository import | ✓ pid `tfgithub/buldoz-dev/tfgithub:github_repository/{"id":"buldoz"}` |
| repository natural key | ∅: identity is `id`, so the key cannot be served (G3) |
| `github_issue_label` read by `id` = `buldoz:bug` | **not found** although the label exists |
| label import | **NotFound**; cause not diagnosed (the importer itself parses `id`) |

**Label read.** The provider reads `repository` and `name` from prior state,
not from `id` (source: `resource_github_issue_label.go` at v6.13.0,
`resourceGithubIssueLabelRead`, lines 112–137). The same reads also send the
prior `etag` as `If-None-Match` and treat **304 as "unchanged, keep the prior
state"**. So the prior state the engine hands a read must be complete, or the
read silently answers stale data. Natural identity `repository`, `name` with
`read_id` is the fix, as for PostgreSQL (G1).

**Other properties:**
- No list resources, no identity schemas, and no tags on anything. Ownership is
  natural key only, and rebuild needs the program.
- Rate limits: 5,000 requests/h per user token (4,990 left after the probe);
  GitHub App installations get their own budget. Secondary limits apply to
  bursts of mutations, so the GitHub overlay should set a low `max_inflight`
  (◆ D10).
- Write-only `github_actions_secret` values were not exercised.

### Engine gaps (precise; none fixed here)

Ordered by impact. "Plain" means `buldoz_engine/plain.py` and the overlay
schema (05 § Plain overlay). The engine has no code for "Registry tool"
items: they are `buldoz-registry` rules.

| # | Gap | Evidence | Change |
|---|---|---|---|
| G1 | **Identity default `id` is unsafe** when a provider reads by other fields: google (empty object = found, leaked objects), postgresql (grant not found, Fatal deletes), github (label not found) | GCP id run, pg id run, github label | Registry tool: default to the natural identity + `read_id` whenever `id` is computed-only and the provider's import id is derivable (identity schema or curated `read_id_format`). Plain: refuse to create with an identity that is all-null before create (`id` alone, provider-assigned) unless the type is curated `assigned: provider`. 05: document "a type's identity must be enough to read it". |
| G2 | **`read_id_format` cannot reference config** (GCP project, region; Azure subscription) | literal `projects/bdz-probe/…` | Plain: allow `{config.<k>}` and `{identity_config.<k>}` in `read_id_format`, from the same values `provider_config` gets. |
| G3 | **`by_natural_key` (plain) requires key = identity** | pg/github natural key `[]` with identity `id` | Plain: when the natural key differs from the identity, serve the lookup by list + filter (if a list resource exists) or by a read with the key filled into the identity attributes (types whose read works from those fields). |
| G4 | **Tag write attribute ≠ tag read attribute** (google `labels` is config-only; markers come back only in `effective_labels`/`terraform_labels`) | bucket `by_owner` ∅, imported tags `{}`, perpetual label diff, bucket missed by rebuild | Overlay: `tag_attribute` → `{write: labels, read: effective_labels}` (string form stays the short form); `_tags_of` reads `read`, `_with_markers` writes `write`, diff ignores the read-only copies. |
| G5 | **Nested tag path** (k8s `metadata[0].labels`, also some azurerm/google nested label blocks) | k8s: no markers, 80 types `state_only` | Overlay: `tag_attribute` accepts a path (`metadata.0.labels`); registry tool detects `metadata` blocks with `labels`. |
| G6 | **Importer tag rules** | google 20 RM-tag types mapped, 322 `labels` types missed | Registry tool: `labels` map (+ `effective_labels` → G4 form) is ownership; `tags` on google whose description says "Resource Manager tags" / input-only is not; per-provider rules file rather than one global rule. |
| G7 | **Delete success is not confirmed, and "absent" has more shapes than NotFound**: k8s Terminating, pg grant with empty privileges, and the G1 empty object | namespace, grant reads after delete | Engine: after a plain delete, one confirming read; a type may declare `absent_if` (overlay, an expression over the read result, e.g. `status.phase == "Terminating"`, `privileges == []`) and the executor polls (05 poll) until absent or deadline. The same rule makes an empty-object read "absent", not "found". |
| G8 | **Label-less types lose always-on drift detection** (09 `auto`: only types with a bulk owner selector are observed at every plan) | firewall drift invisible to `plan`, seen by `bdz refresh` | 09: in `auto`, also re-read every row of types without a bulk selector when the stack is small (threshold, e.g. ≤ 200 rows), or let the overlay give a type's default `max_age` (today only the stack settings override it per type, 09). GCP Compute networking, Azure subnets and all k8s/pg/github types are in this class. |
| G9 | **Virtual / state-only fields** (`force_destroy`, `deletion_policy`, `wait_for_rollout`) cause perpetual drift | bucket revert on every plan | Registry tool: schema attributes that the provider never reads back (Optional, not Computed, absent from read) are marked `virtual`; plain diff excludes them from drift, includes them in config changes. Curated list for the ones the schema cannot tell. |
| G10 | **Nested-block diff granularity** | k8s `metadata` shown whole on drift | Plain: diff nested blocks per leaf; computed-only leaves are not drift. |
| G11 | **CLI drops `plain_overlay`** from a `[providers]` source entry (`config.providers()`), then the AutoMTLS fallback fails after ≈ 30 s with gRPC SSL errors | Azure CLI first run | Config: keep `plain_overlay`; plain path: a plain marker in the schema cache means never AutoMTLS; fail fast with "no overlay for a plain provider". |
| G12 | **Reference normalisation** (GCP self-links vs short names, Azure IDs vs names) | GCP perpetual-diff suspects | Overlay `normalize` per attribute: `self_link` (strip `https://www.googleapis.com/<api>/v1/`), `arm_id` (case-insensitive compare); same codecs as the mapping-format proposal. |
| G13 | **Parent-scoped lists** (Azure vnet needs `resource_group_name`, subnet `virtual_network_id`; GCP subnetworks per region) | vnet missing from `by_owner`, recover, rebuild → duplicate | Overlay `list_config` per type with `scopes: {resource_group_name: from rows of azurerm_resource_group}` (the engine fans out over known parents and over a configured list); and/or an index (G15). |
| G14 | **Case-insensitive ids** (ARM) | spec 03 lowercases for `azure`; plain pid uses raw `id` | Plain: identity attribute flag `case_insensitive` → JCS over the lowercased value for the pid, original kept in properties. |
| G15 | **No owner index for plain providers** (Azure Resource Graph, GCP Cloud Asset Inventory, AWS Tagging API) | tf-aws ◆ 9, again here | Engine: an optional `owner_index` backend (05 `owned_types`-like) next to a plain provider: returns `(type, provider id)` pairs by marker, then the plain read confirms. Python: three small adapters. Free on GCP and Azure. |
| G16 | **`rebuild --no-program` needs `backends=`** | refused on both clouds | CLI: build the backend list from the stack's `buldoz.toml` providers and the config they would have (13), or accept `--provider` flags. |
| G17 | **Front-end default provider is AWS-shaped** (reads only `<ns>:region` / `<ns>:account` / partition / default_tags) | programs had to declare `Provider("default", …)` | buldoz-python: default provider config from the overlay's `identity_config` keys (`project`, `region` / `subscription_id`, `tenant_id` / `kubeconfig` / `host` / `owner`). |
| G18 | **Whoami data sources need arguments or do not exist** (pg: none; k8s: server version, not the caller; github: `github_user` with empty username) | whoami results | Overlay `identity` accepts data source arguments and `none` (then 18's identity checks are skipped with a warning); k8s → a `SelfSubjectReview` call needs native code (◆ D9). |
| G19 | **No LRO on the plain path**: providers block 10–20 s inside `ApplyResourceChange` | every GCP Compute / Azure op | Accept (provider-internal, like tfaws SQS); raise `max_inflight` defaults for these kinds (latency-bound, not CPU-bound): GCP 16, Azure 16; native drivers use 05 poll tokens. |
| G20 | **Codec constraints per cloud** beyond charset and length: k8s label values must start and end alphanumeric; Azure tag names are case-insensitive | codec review | `ownership_codec`: `value_pattern` (regex) in addition to charset and max; `keys_case_insensitive` for Azure (marker key compare). |
| G21 | **Third-party signing keys** must be found by hand | pg, github installs | Registry tool / installer: `bdz provider trust <ns>` prints the registry's key and asks; the fingerprint goes into the lock. |
| G22 | **`kubernetes_manifest` unsupported** (dynamic schema, nested identity, plan-time API calls) | importer skip | Out of scope for plain; a native k8s driver if ever wanted (◆ D9). |

**Contracts that did not need a change:** pids, the marker keys and values, the
error taxonomy mapping of plain diagnostics, plan-time `PlanResourceChange`
(requires_replace was right everywhere it was checked), `identify(recover)`,
import, natural-key ownership, and the store-id rule of rebuild.

## Part 2: the native mapping format on GCP and Azure

### API definitions per cloud

| | AWS | GCP | Azure |
|---|---|---|---|
| Machine-readable source | botocore `data/` (JSON service models, paginators, waiters); Smithy `api-models-aws` (the source; SDK for Rust is generated from it) | **Discovery documents** (`discovery.googleapis.com/discovery/v1/apis`, 516 docs); protos in `googleapis/googleapis` for gRPC-first APIs | **azure-rest-api-specs**: TypeSpec is the source, OpenAPI 2.0 (Swagger) the published artifact |
| Licence | Apache-2.0 | Apache-2.0 | MIT |
| Size | botocore data 133 MB; Smithy models 186 MB | 139.6 MB for all; compute v1 6.5 MB | Network folder 201 MB (all versions); one stable Network version 3.2 MB; Storage 0.73 MB |
| Versioning | per service, dated model versions | per API `v1`/`beta`; Discovery revision date | per resource provider, dated `api-version` (sent on every call) |
| Who generates from it | boto3/botocore at runtime; every SDK | Go client (`google-api-go-client`) from Discovery; Python `google-api-python-client` builds from Discovery at runtime (maintenance mode); Cloud Client Libraries from protos (compute.proto is itself converted from Discovery). **Not** the Terraform provider: Magic Modules uses hand-written YAML (1,065 resources, MPL) plus Go hooks | Go/Python/… SDKs; HashiCorp **Pandora** imports the Swagger for azurerm's newer resources; Pulumi azure-native is metadata-driven from it (generic CRUD engine + a replacement map + ~15 custom resources) |
| Create-only (immutable) fields | not in botocore (CloudFormation schemas have `createOnlyProperties`) | not in Discovery; protos have `google.api.field_behavior` `IMMUTABLE` for proto-first APIs only | **yes**: `x-ms-mutability: [create, read]`; `readOnly` for output |
| LRO | per-operation waiters (`waiters-2.json`), resource-state polling | Compute: the call returns an `Operation` (poll `…Operations.get`/`wait`, error in `error.errors[]`); newer APIs: `google.longrunning.Operation` (`name`, `done`, `error`, `response`); a few legacy shapes (GKE, SQL) | `x-ms-long-running-operation: true` + `x-ms-long-running-operation-options.final-state-via` (`azure-async-operation`, `location`, `original-uri`); poll `Azure-AsyncOperation` / `Location` headers with `Retry-After`. 90 LRO operations in `virtualNetwork.json` alone |
| Idempotency | `idempotencyToken` trait (SDK fills a UUID) | `requestId` query parameter on 491 of 631 Compute mutations (UUID; the server dedupes for a while) | PUT is idempotent by resource ID; no request token |
| Optimistic concurrency | rare (ETags on a few services, e.g. CloudFront `IfMatch`) | `fingerprint` / `labelFingerprint` in bodies (**absent** on Network and Firewall), Storage `ifMetagenerationMatch` query parameter; 412 `conditionNotMet` | `etag` property + `If-Match` header; only 6 of 93 Network mutations accept it |
| Pagination | `paginators-1.json` (tokens, `more_results`, `limit_key`) | convention: `pageToken` → `nextPageToken`, `maxResults`; `aggregatedList` returns a map of scopes | `x-ms-pageable` (`nextLinkName`, default `nextLink` = full URL; `itemName`, default `value`) |
| Errors | code (`__type`, `Error.Code`) + status | HTTP status + `error.status` (canonical gRPC code) + `error.errors[].reason` (`notFound`, `alreadyExists`, `resourceInUseByAnotherResource`, `rateLimitExceeded`, `conditionNotMet`…) | HTTP status + `error.code` (`ResourceNotFound`, `ResourceGroupNotFound`, `AnotherOperationInProgress`, `InUseSubnetCannotBeDeleted`, `PreconditionFailed`…) + `Retry-After` |
| Auth | SigV4 | OAuth2 bearer (external-account / WIF tokens) | Entra bearer (`https://management.azure.com/.default`) |
| Tags | per-service APIs; Resource Groups Tagging API index | labels in the resource body (lowercase, ≤ 63, 64 per resource; many Compute types have none); RM tags are separate objects; Cloud Asset Inventory `searchAllResources` by label | `tags` in the body of most ARM resources; a generic `Microsoft.Resources/tags` API at any scope; Resource Graph index |

What a dynamic client needs **beyond the definitions**, in each cloud:
- auth and signing;
- an endpoint rule (AWS endpoint rules; GCP `rootUrl` + `servicePath`;
  Azure the ARM host + `api-version`);
- request encoding:
  - AWS: four protocols;
  - GCP: path / query / JSON body, from Discovery `location`;
  - Azure: OpenAPI `in`;
- the pagination strategy;
- the LRO poller;
- error envelope parsing and classification.

None of these is per-resource. GCP Discovery and Azure OpenAPI each need one
REST client, which is less than botocore's four protocols.

**Conclusion: one model-driven driver fits all three.** Same mapping format,
Python now, Rust later. The per-cloud code is a **protocol adapter**: auth,
endpoint, encoding, pagination, LRO, error envelope, idempotency parameter.
It is a few hundred lines each, and model-driven within its cloud.

Per-resource curation is unavoidable everywhere: create-only fields (except
Azure), defaults, read-back quirks, absent-vs-deleted, tag placement.
Magic Modules and Pulumi azure-native confirm it: both keep a hand-written
layer on top of the generated one. Pulumi's google-native, the purely
generated attempt, was archived in May 2026.

### What in mapping-format v1 is AWS-specific

| § | v1 says | AWS assumption | Generic need |
|---|---|---|---|
| 4 `service`, 9 `op` | botocore service name; botocore operation name | botocore is the model | an API family + model reference: GCP Discovery method id (`compute.firewalls.insert`), Azure operationId (`SecurityRules_CreateOrUpdate`) + `api-version` |
| 7.1 responses | model member names, `ResponseMetadata` removed, IAM policy URL-decoding | botocore output shapes | the same rule over Discovery / OpenAPI JSON names (already JSON; nothing to strip). Azure's `properties` envelope stays visible (mappings address `$out.properties.addressSpace`) |
| 7.2 requests | botocore `ParamValidator`; SDK fills idempotency tokens | botocore | family adapter validates against the model (required, unknown, types); fills the family's idempotency parameter (`requestId` for GCP, from the engine's client token) |
| 8 `instance` | `{partition, account, region}`, `partition` default `aws` | AWS partitions | `instance` is already open (`…`): document `{project, region, zone}` (GCP) and `{tenant, subscription, location}` (Azure); `partition` default per family |
| 9.6 `wait` | resource-state polling | AWS has no operation objects | keep `wait` for resource states; **add operation LROs** (below) |
| 10.7 tags | `tag`/`untag` or `replace`/`clear` calls; drop `aws:` keys | per-service tag APIs | tags often live **in the resource body** (GCP labels, Azure `tags`): update through the normal update entry, or a generic tag API (Azure tags-at-scope, GCP `setLabels` with fingerprint) |
| 10.8 `owned` | Resource Groups Tagging API | AWS index | index per family: Cloud Asset Inventory (`searchAllResources`, `labels.k:v`, asset type), Resource Graph (KQL by tag and type) |
| 12 codecs | `int_string`, `bool_string`, `json_string`, `json`, `iam_json` | AWS wire quirks | add `self_link` and `arm_id` (normalise references; `arm_id` compares case-insensitively) |
| 14.1 classification | 110 AWS codes, AWS patterns | AWS error codes | per-family classification tables (status, gRPC canonical status, `reason`, ARM `error.code`) pinned in `classification-<family>.json` |
| 14.3 SDK failures | botocore exception names (`ParamValidationError`, `KeyError`, `EndpointConnectionError`…) | botocore | keep the names as **format codes**, defined by the format, not the SDK (same names, so no mapping changes) |
| 15 pagination | botocore paginators | botocore | per-family strategy from the model: `aws` (paginators-1.json), `google` (`pageToken`/`nextPageToken`/`maxResults`; aggregated lists via `items`), `azure` (`x-ms-pageable`, `nextLink`) |
| 16 SDK rules | the botocore list | botocore | one list per family adapter (GCP: `requestId` reuse on retry, aggregatedList scope warnings; Azure: `api-version`, async headers, `Retry-After`) |
| 17 vectors | recorded AWS calls | — | unchanged: vectors record (op, params) → answer; the family is in the mapping |

### Proposal (additive; `format` stays `1`)

1. **`api`** (top level, alternative to `service`):
   ```yaml
   api: {family: google, model: compute/v1}             # Discovery name/version
   api: {family: azure, model: Microsoft.Network/2024-05-01}   # RP + api-version
   ```
   `service: sqs` stays the AWS short form (`api: {family: aws, model: sqs}`).
   `op` keeps its meaning: an operation name in that model (Discovery method
   id, OpenAPI operationId). Request bodies go under the parameter name the
   model gives (`body` for Discovery's `request`, `parameters` for Azure's
   body parameter).
2. **`lro`** on a call: `auto` (default when the model marks the operation:
   Compute `Operation` response, `google.longrunning.Operation`,
   `x-ms-long-running-operation`), `none`, or `{result: response | read}`.
   The adapter polls the operation within the engine deadline (§ 9.7). Past
   it, the operation ends `OperationInProgress` with a **poll token** (the
   operation name / `Azure-AsyncOperation` URL) for 05's poll. An operation
   error is classified by the family table. `wait` stays for resource states.
3. **`precondition`** on update and delete calls:
   ```yaml
   precondition: {version: $current.fingerprint, send: {body: fingerprint}}   # GCP Compute
   precondition: {version: $current.metageneration, send: {query: ifMetagenerationMatch}}  # GCS
   precondition: {version: $current.etag, send: {header: If-Match}}           # Azure
   ```
   `read.version` (an expression) gives the object's version to the engine
   (05 etag preconditions). A mismatch is `PreconditionFailed`, which the
   engine re-plans. AWS mappings do not use it.
4. **`tags.via`**:
   - `{via: property}`: tags are a property of the body, changed by the
     update entry that covers it, with optional `set_call` (GCP `setLabels`
     + `labelFingerprint`, Compute instances);
   - `{via: scope_api}`: Azure `Tags_UpdateAtScope` with `id`;
   - the v1 `tag`/`untag` / `replace`/`clear` stay;
   - `reserved_prefixes` replaces the hard-coded `aws:` (AWS `aws:`, GCP
     `goog-`, Azure `microsoft`/`azure`/`windows`), with `key_case:
     insensitive` for Azure.
5. **`owned.index`**:
   - `{index: aws_tagging, resource_type: sqs}` (today's form, renamed);
   - `{index: gcp_asset, asset_type: storage.googleapis.com/Bucket}`;
   - `{index: azure_graph, type: microsoft.network/virtualnetworks}`.

   The provider shell answers `list_by_owner` from it and confirms each hit by
   a read, as today.
6. **`children_of` scopes for exclusive containers**: v1 already has
   `list.params.children_of`. Mappings should declare, per type, the parent
   type whose rows scope the list (`parent: ResourceGroup`), so the engine can
   fan out (the native twin of G13). Aggregated lists (GCP `aggregatedList`,
   Azure `ListAll`) remain plain calls with `items` expressions
   (`values(items)[].firewalls[]`).
7. **Codecs** `self_link`, `arm_id` (§ 12), and the family classification
   files (§ 14.1).

Example: a GCP firewall with the proposal (abridged):
```yaml
format: 1
type: gcp:compute/Firewall
api: {family: google, model: compute/v1}
natural_key: [$props.name]
create:
  call: {op: compute.firewalls.insert, params: {project: $instance.project, body: $wire}}  # lro: auto
  identifier: {name: $props.name}
read:
  calls: [{op: compute.firewalls.get, params: {project: $instance.project, firewall: $id.name}, as: fw}]
  version: $fw.fingerprint          # absent on Firewall today → no precondition
  properties: …
update:
  - {keys: [sourceRanges, allowed, description], call: {op: compute.firewalls.patch, params: {project: $instance.project, firewall: $id.name, body: $patch}}}
delete: {op: compute.firewalls.delete, params: {project: $instance.project, firewall: $id.name}}
list: {call: {op: compute.firewalls.list, params: {project: $instance.project}, items: items}, identifier: {name: $item.name}}
```
and an Azure NSG: `api: {family: azure, model: Microsoft.Network/2024-05-01}`,
`op: NetworkSecurityGroups_CreateOrUpdate` (`lro: auto`, `final-state-via:
azure-async-operation`), `tags: {via: property}`,
`owned: {index: azure_graph, type: microsoft.network/networksecuritygroups}`,
`parent: ResourceGroup`.

Not proposed: generating whole mappings from Discovery or OpenAPI. The models
give operations, shapes, pagination and LRO; the curation (create-only,
defaults, absent rules, tag placement) is what a mapping is for. A generator
can produce the **skeleton** (calls, identifiers, update keys from Azure
`x-ms-mutability`), as `bdz-registry` does from tfplugin schemas.

## Part 3: real-cloud runs, cost-wise

### Decided (Antoine, 2026-12-19): one bootstrap and test-infra per provider

Each provider repository owns its test infrastructure in its own cloud, the
way buldoz-aws does (a small hand-deployed bootstrap that rarely changes,
then a `test-infra/` stack applied by Buldoz itself, a scheduled runner, a
janitor, a budget, results reported to GitHub through a GitHub App). No cloud
depends on another cloud's runner:

| Provider repo | Bootstrap (by hand, rarely) | Runner | Credentials | Reports to GitHub |
|---|---|---|---|---|
| buldoz-aws | CloudFormation template (exists) | CodeBuild + EventBridge Scheduler (exists) | the CodeBuild role | GitHub App key in Secrets Manager (exists) |
| buldoz-gcp | a `gcloud` script run once in Cloud Shell (project, APIs, service account, state bucket, Cloud Build trigger + Cloud Scheduler, budget) | Cloud Build (free tier: 2,500 build-min/month) on a Cloud Scheduler job | the build's own service account; no key, no federation | GitHub App key in Secret Manager |
| buldoz-azure | a Bicep template deployed once from Cloud Shell (resource group, managed identity, storage for state, Container Apps job on a cron, budget) | Container Apps job (monthly free grant) | its user-assigned managed identity; no secret, no federation | GitHub App key in Key Vault |
| GitHub provider tests | the `buldoz-sandbox` org + its App (below) | GitHub Actions in a repo of `buldoz-sandbox` (that org's own free minutes, not buldoz-dev's) | the sandbox App's installation token | native |

Consequences:
- No AWS outbound identity federation, no Workload Identity Federation pool
  trusting AWS, no Azure federated credential: each runner uses its cloud's
  native workload identity. The subsections below on federation from the AWS
  runner are kept as a **superseded alternative**.
- One stored secret per cloud: **one `buldoz-ci` GitHub App with one private
  key per cloud** (AWS, GCP, Azure; an App can hold up to 25 keys), each in
  that cloud's secret store, revocable and rotated on its own (Antoine,
  12-19). Keys don't scope permissions, so `buldoz-ci` stays low-privilege
  (statuses, checks, issues, contents read; nothing admin), and each runner
  mints installation tokens restricted to its own repository and the
  permissions it needs. GitHub-provider tests keep their own App
  (`buldoz-sandbox-tests`, sandbox org only), since they need admin
  permissions `buldoz-ci` must never have.
- `test-infra/` of buldoz-gcp and buldoz-azure is applied by Buldoz too:
  through hashicorp/google and azurerm on the plain path first (this probe
  shows it works once natural identities are fixed, G1), then through the
  native drivers as they land.
- Kubernetes and PostgreSQL tests stay on local containers (kind/k3s,
  postgres) inside whichever runner hosts them; no cloud bill.

Nothing here touches AWS test-infra.

### What would run

*(Superseded by the table above for where it runs; the type lists stay.)*
Nightly, from the existing CodeBuild runner (AWS test account, eu-north-1):
- **GCP:** network, subnetwork, firewall and bucket through tfgoogle;
  later the same types through a native driver.
- **Azure:** resource group, vnet, subnet and NSG; a storage account is
  optional.
- **Kubernetes and PostgreSQL:** stay on local containers in the runner (kind
  or k3s in a privileged build, postgres container). There is no cloud bill.

### Setup steps for Antoine

**GCP**
1. Create the project `buldoz-tests` (no organization needed) and link it to
   a billing account.
2. Budget: $5/month on that project, email alerts at 50/90/100%
   ([budgets](https://docs.cloud.google.com/billing/docs/how-to/budgets)).
   Budgets alert, they do not stop spending.
   - [Spend caps](https://docs.cloud.google.com/billing/docs/how-to/budgets-spend-caps)
     (announced 2026-11) cover only some services.
   - The [disable-billing function](https://docs.cloud.google.com/billing/docs/how-to/disable-billing-with-notifications)
     deletes nothing but can break the project; not recommended for this
     amount.
3. Enable the `compute`, `storage`, `iam`, `sts`, `iamcredentials` and
   `cloudasset` APIs.
4. Workload Identity Federation:
   - Pool `buldoz-ci`, with an **OIDC provider** whose issuer is the AWS
     account's outbound issuer (`https://<id>.tokens.sts.global.api.aws`) and
     whose audience is the provider's resource name.
   - Attribute mapping `google.subject = assertion.sub` (the role ARN), and
     an attribute condition on the CodeBuild role's ARN.
   - Grant the principal `roles/compute.networkAdmin`,
     `roles/compute.securityAdmin`, `roles/storage.admin` and
     `roles/cloudasset.viewer` **on the project** (direct resource access, no
     service account key)
     ([WIF with other providers](https://docs.cloud.google.com/iam/docs/workload-identity-federation-with-other-providers)).
   - The alternative is an **AWS provider** in the pool
     ([WIF with other clouds](https://docs.cloud.google.com/iam/docs/workload-identity-federation-with-other-clouds)).
     It works without outbound federation, but google-auth (Python) and
     x/oauth2 (Go, i.e. the provider) read AWS credentials only from
     `AWS_*` variables or IMDS, not from CodeBuild's container endpoint.
     The runner would have to export the role's session credentials as
     environment variables (sources: `golang/oauth2` `google/externalaccount/aws.go`,
     `google-auth-library-python` `google/auth/aws.py`).

**Azure**
1. Create a pay-as-you-go subscription `buldoz-tests` in the existing tenant
   (or a new tenant). Allow up to 48 h before it accepts every resource type.
2. Budget: €5/month on the subscription, email action group at 50/90/100%
   ([budgets](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/tutorial-acm-create-budgets)).
   - Pay-as-you-go has **no spending limit**
     ([spending limit](https://learn.microsoft.com/en-us/azure/cost-management-billing/manage/spending-limit)).
   - Cost data lags 8–24 h.
3. Leave **Defender for Cloud plans off**: Defender for Storage costs
   ≈ $10/month per storage account when enabled.
4. App registration `buldoz-ci`:
   - Add a **federated identity credential**, "Other issuer": issuer = the
     AWS outbound issuer, subject = the CodeBuild role ARN, audience
     `api://AzureADTokenExchange`
     ([create trust](https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation-create-trust),
     [considerations](https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation-considerations):
     exact match, RS256, 20 per app).
   - Role: **Contributor on the subscription**. Creating resource groups needs
     subscription scope; the subscription holds nothing else.
5. Azure's verification risk:
   - Microsoft documents the AWS issuer for
     [Agent ID](https://learn.microsoft.com/en-us/entra/agent-id/integrate-aws-agent),
     not for plain app registrations. The generic "Other issuer" rules allow
     it (HTTPS issuer, public JWKS, RS256), so it is verified on the first run.
   - Fallback: a GitHub Actions workflow with GitHub OIDC
     ([guide](https://docs.github.com/en/actions/security-for-github-actions/security-hardening-your-deployments/configuring-openid-connect-in-azure);
     Actions minutes are free for public repositories).
   - Flexible FICs (preview) are GitHub/GitLab/TFC only.

**AWS (test account; needs Antoine's go, later)**
1. Run `aws iam enable-outbound-web-identity-federation` once, then note the
   issuer URL.
   - Sources: [outbound identity federation](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_providers_outbound.html),
     [getting started](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_providers_outbound_getting_started.html),
     [claims](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_providers_outbound_token_claims.html),
     [launch, 2025-11-19](https://aws.amazon.com/about-aws/whats-new/2025/11/aws-iam-identity-federation-external-services-jwts),
     [blog](https://aws.amazon.com/blogs/aws/simplify-access-to-external-services-using-aws-iam-outbound-identity-federation/).
   - Free, in all commercial regions.
2. Allow the runner role `sts:GetWebIdentityToken`, conditioned on the two
   audiences (the GCP provider resource name and `api://AzureADTokenExchange`).
3. In the nightly job:
   - Call the **regional** STS endpoint (`sts.eu-north-1.amazonaws.com`):
     `aws sts get-web-identity-token --audience … --signing-algorithm RS256
     --duration-seconds 3600`.
   - Write the token to a file.
   - GCP: a credential config with `credential_source.file`, or an
     executable source that refreshes it.
   - Azure: `ARM_USE_OIDC=true` + `ARM_OIDC_TOKEN_FILE_PATH`.
   - Tokens last ≤ 1 h. Runs are short; the job refetches between phases.

**GitHub (`buldoz-sandbox`)**
1. The org `buldoz-sandbox` exists (Free plan, created by Antoine 12-19; the name was
   free on 12-19). It holds every GitHub-provider test beyond this probe:
   - isolation from buldoz-dev (public repos, Pages, the buldoz-ci App,
     secrets);
   - org-level types need org admin;
   - separate rate limits;
   - cleanup is "delete everything older than X".
2. GitHub App `buldoz-sandbox-tests` (App ID 6296947, created 12-19), owned by that org and
   installable **only on this account** (the guard that keeps it off
   buldoz-dev), installed on all its repositories, webhook inactive.
   - **Permissions: broad on the App, narrow on the token** (Antoine, 12-19).
     The App has every repository and organization permission, so adding a
     tested type never needs a new installation approval. Workflows
     (`.github/workflows/` files) and Blocking users (`github_organization_block`)
     back real resources; trimming them would barely reduce risk, since the
     App already has organization administration write. Only personal access
     tokens and their requests (runtime approvals, no resource) may be dropped.
     What protects the sandbox is the key (created late, only in the runner's
     secrets), the narrow per-run tokens, and the org being disposable.
   - Each test run mints its installation token with **exactly the permissions
     the GitHub provider declares** (spec 18, M7). A missing declaration makes
     the tests fail, so the sandbox checks the provider's permissions for free.
   - Its private key is generated only when GitHub-provider tests start and
     goes straight into the Actions secrets of the runner repo in
     `buldoz-sandbox`; the `.pem` is deleted once uploaded (never kept on the
     laptop).
3. Optional: one machine account (the GitHub ToS allows one per person) for
   membership and team tests.
4. Cost: €0. Runs on GitHub Actions in `buldoz-sandbox` (that org's own free
   minutes, not buldoz-dev's).

This probe's use of buldoz-dev was a one-off: repo-level reads only, nothing
created.

### Janitor (label-scoped, per cloud)

Every test object carries the markers, plus a name prefix `bdz-t-<run id>`,
because GCP Compute networking and Azure subnets cannot carry labels or tags.

- **GCP**:
  - Cloud Asset Inventory `searchAllResources` on the project with
    `labels.buldoz-managed-by:*`, plus a name-prefix query for label-less
    types ([searching](https://docs.cloud.google.com/asset-inventory/docs/searching-resources);
    free, 400 requests/min).
  - It deletes what is older than 6 h, in dependency order: firewalls and
    subnetworks before networks.
  - The project holds nothing else, so as a last resort, "everything except
    the `default` network older than 24 h".
- **Azure**:
  - Resource Graph `resourcecontainers | where type =~
    'microsoft.resources/subscriptions/resourcegroups' and name startswith
    'bdz-t-'` and `tags['buldoz:managed-by']` (free, ≈ 15 queries per 5 s,
    [overview](https://learn.microsoft.com/en-us/azure/governance/resource-graph/overview)).
  - It deletes old resource groups whole: one LRO deletes the contents.
    `forceDeletionTypes` only covers VMs and scale sets.
- **GitHub**: the App lists repositories in `buldoz-sandbox` created more than
  24 h ago and deletes them.
- The janitor runs at the start of each nightly run and as its own weekly job.
  It reports what it deleted (the islam.ad sweep pattern).

### Cost

| Item | Price | Nightly use | Monthly |
|---|---|---|---|
| GCP VPC network, subnetwork | no charge ([VPC pricing](https://cloud.google.com/vpc/network-pricing)) | 2 create/delete | $0 |
| GCP VPC firewall rules (standard) | no charge ([firewall pricing](https://cloud.google.com/firewall/pricing)) | 1 | $0 |
| GCP bucket, empty | storage ≈ $0; Class A $0.005 per 1,000 ops, Class B $0.0004 per 1,000 ([storage pricing](https://cloud.google.com/storage/pricing)) | ≈ 10 A + 20 B | < $0.01 |
| GCP Cloud Asset Inventory search, IAM, STS | free ([asset pricing](https://cloud.google.com/asset-inventory/pricing), [IAM pricing](https://cloud.google.com/iam/pricing)) | janitor | $0 |
| Azure resource group, VNet, subnet | free ([virtual network pricing](https://azure.microsoft.com/en-us/pricing/details/virtual-network/)) | 3 | $0 |
| Azure NSG | free ([Q&A](https://learn.microsoft.com/en-us/answers/a/1160898)) | 1 | $0 |
| Azure storage account, empty (optional type) | capacity ≈ $0; operations a few cents per 10,000 ([retail prices API](https://prices.azure.com/api/retail/prices)) | ≈ 30 ops | < $0.01 |
| Azure Resource Graph | free | janitor | $0 |
| AWS outbound federation | free | 2 tokens | $0 |
| CodeBuild minutes (existing runner) | per-minute small Linux rate ([CodeBuild pricing](https://aws.amazon.com/codebuild/pricing/)) | GCP ≈ 2 min (10 s per Compute op), Azure ≈ 3 min (RG 20 s ×2, others 10 s) | ≈ 150 min, **< $1** |
| GitHub sandbox | Free plan | — | $0 |

The total is **under $0.05 in GCP and Azure charges and under $1 of runner
time a month.** These types stay free as long as no compute, NAT, load
balancer, public IP or Defender plan appears in them. The budgets guard that.
Downloading the providers (141 MB + 228 MB per run) is inbound traffic, so
free; a CodeBuild or S3 cache saves the time.

### Free or cheap types for later runs

**Free:**
- GCP: networks, subnetworks, firewall rules, routes, RM tags, IAM custom
  roles, service accounts, Pub/Sub topics (idle), empty buckets.
- Azure: resource groups, VNets, subnets, NSGs, route tables, user-assigned
  identities, role assignments, empty storage accounts, Key Vault (operations
  only).

**Billed per hour while they exist** (not priced here):
- public IPs;
- Cloud NAT and Azure NAT gateways;
- load balancers;
- anything with compute.

Keep these out of the nightly set or delete them within the run.

## Build order

Each step is one PR.
- Steps 1–3 are in this repository, fake first, and closing the gaps does not
  wait for any cloud.
- Steps 4–6 need Antoine's setup and, for anything in AWS test-infra, his go.

| # | Step | Repo | Closes |
|---|---|---|---|
| 1 | **Plain overlay and executor fixes**: G1 (identity check, natural default), G2 (`config` in `read_id_format`), G3, G4 (`tag_attribute` read/write), G5 (nested path), G7 (`absent_if` + confirming read), G9/G10 (virtual fields, per-leaf diff), G11, G12/G14 (normalisers, case-insensitive ids), G20. The fake learns each behaviour (an SDKv2-like "read by fields" type, a label-split type, a terminating type) | buldoz | WP tests per gap |
| 2 | **Registry tool rules**: G6 (labels, RM tags), virtual fields, natural identity default, per-provider rule files; G21 trust command | buldoz (registry tool) | RG tests on trimmed google/azurerm/k8s recordings |
| 3 | **Refresh, rebuild and CLI**: G8 (`auto` for label-less types), G13 (parent scopes), G16 (`--no-program` backends from config), G17 (front-end default provider from `identity_config`), G18 (whoami args/none) | buldoz (+ buldoz-python for G17) | 09/13 conformance cases |
| 4 | **Mapping format v1 additive**: `api`, `lro`, `precondition`, `tags.via`, `reserved_prefixes`, `owned.index`, `parent`, codecs `self_link`/`arm_id`, family classification files; the Python driver gets a `google` and an `azure` adapter, tested on floci-gcp / floci-az vectors | buldoz-aws today (◆ D2: the format moves to a neutral home) | vectors per family |
| 5 | **`buldoz-gcp` and `buldoz-azure` repos** (◆ D3): tfgoogle and tfazurerm curated layers + overlays for the probe types, floci CI per push (the probe's `lifecycle.py` cases become conformance), then native mappings for the same four types on the step 4 driver | new repos | CF-02 on google/azurerm on emulators |
| 6 | **Real clouds**: the Part 3 setup, the nightly job in the AWS runner (outbound federation, two token files), janitors, budgets; then the `buldoz-sandbox` GitHub tests | buldoz-aws test-infra (Antoine's go) + the two repos | nightly green on GCP and Azure; first real run settles the Azure "Other issuer" question |
| 7 | **Spec sync**: 05 (overlay keys `read_id_format` config, `tag_attribute` object/path, `absent_if`, `normalize`, `owner_index`), 09 (`auto` rule), 13 (default provider), mapping-format § 4/9/10/12/14/15/16 | buldoz, buldoz-aws | CF-01 |

## ◆ Decisions

1. ◆ **D1: default identity for generated plain types.** Natural identity +
   `read_id` (proposed; the probe shows `id` leaks objects on google and
   breaks relationship types) vs keeping tf-aws step 4's `id` default with a
   per-provider override.
2. ◆ **D2: home of the mapping format spec.** Move `mapping-format.md` and the
   family classification files to the engine repo, since the format is
   cloud-neutral (proposed), or keep it in buldoz-aws with GCP/Azure annexes.
3. ◆ **D3: repositories.** `buldoz-gcp` + `buldoz-azure` from step 5, each
   holding the tf content first and the native driver later (proposed,
   mirrors tf-aws's open question 1), vs tf content in the engine repo until
   a native driver starts.
4. ~~D4: GCP credential path~~ — superseded (Antoine, 12-19): each provider
   has its own bootstrap and runner in its own cloud, using native workload
   identity (§ Part 3, Decided). Reporting: one `buldoz-ci` App, one key per
   cloud, repo-scoped tokens; separate sandbox App for GitHub tests.
5. ◆ **D5: Azure scope.** Dedicated subscription + Contributor (proposed;
   resource group creation needs subscription scope) vs a custom role
   limited to `Microsoft.Resources/subscriptions/resourceGroups/*`,
   `Microsoft.Network/*` and `Microsoft.Storage/*`.
6. ◆ **D6: hard stop.** Budgets with alerts only (proposed, at < $1/month
   expected) vs GCP's disable-billing function (risky) and nothing equivalent
   on Azure pay-as-you-go.
7. ◆ **D7: refresh of label-less types** (G8): re-read every row in `auto`
   below a size threshold (proposed) vs per-type `max_age: 0` in overlays.
8. ◆ **D8: owner index for plain providers** (G15, tf-aws ◆ 9): an optional
   `owner_index` backend (Resource Graph, Asset Inventory, Tagging API)
   (proposed) vs list-everything plus parent fan-out (G13) only.
9. ◆ **D9: Kubernetes.** Plain path only, with nested tag path and SSA left to
   the provider (proposed), vs a native driver later (schemas from the
   cluster, resourceVersion, watch). Not before the GCP/Azure steps.
10. ◆ **D10: GitHub.** Tests only in `buldoz-sandbox` with the App (as asked);
    low `max_inflight` (2) for the github kind because of secondary rate
    limits.
11. ◆ **D11: grant-like replace-only relationships.** The planner orders
    delete-then-create on the same natural key and flags the gap window
    (proposed) vs refusing such replaces without an explicit
    `allow_gap = true` on the resource.
