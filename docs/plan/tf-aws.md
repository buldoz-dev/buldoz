# TF-AWS: hashicorp/aws through the plain-provider layer

Roadmap item 1 ("a real Terraform provider through the plain-provider
layer", build-order § After M1, M5). Provider chosen by Antoine:
**hashicorp/aws** from `registry.opentofu.org`. Role (decision of 12-14):
a user escape hatch beside the native `aws` provider, not a tier of it.

Status: **plan, measured; build-order steps 1–5 done** (2026-12-18,
§ [Steps 1 and 3](#steps-1-and-3-done-2026-12-18); 2026-12-19,
§ [Step 2](#step-2-done-2026-12-19), § [Step 4](#step-4-done-2026-12-19),
§ [Step 5](#step-5-done-2026-12-19)); step 6 built in buldoz-aws
(#18, 2026-12-19), its engine findings in § [Step 6](#step-6-built-2026-12-19-in-buldoz-aws).
Every number below was
measured on this machine (AMD Ryzen AI MAX+ 395, 32 threads, 121 GB,
NVMe, Debian trixie, kernel 7.3) against hashicorp/aws **6.75.0**
linux_amd64 and Floci 2.6.0 (`buldoz-floci`, region eu-west-1), driven
from Python through `buldoz_plugin` (`goplugin.launch`, `cty`, the
tfplugin5 stubs) and through the engine's own `BackendClient` →
`PlainBackend` (main ac2a76f, read-only use). Scratch scripts were not
committed; each measurement says what it called.

Spec context: [05 § Wire protocol](../specs/m0/05-backend.md#wire-protocol)
(operation mapping, overlay, errors), [step17-plain.md](step17-plain.md),
[11 § Layers](../specs/m0/11-registry-format.md#layers),
[13 § Providers](../specs/m0/13-cli-config.md#providers),
[06 § Lock file](../specs/m0/06-synth-rpc.md#lock-file),
[15](../specs/m0/15-secrets.md) (plain-provider sensitive attributes).

## Summary

- **It works through today's plain path**, with one blocking bug and a few
  overlay limits: on Floci the engine's `PlainBackend` created, read,
  listed by owner, updated, imported, found by markers (`identify`
  recover) and deleted an `aws_s3_bucket` (and created/deleted an IAM
  role), once the overlay used `id` as the identity attribute.
- **Bug**: with the natural identity (`bucket`, `name`) a `ReadResource`
  sent with `id` null answers "gone": `observe by_ids` reports an existing
  bucket **absent**. hashicorp/aws (SDKv2 resources) reads by `id`
  only.
- **Startup is cheap, the schema is not free, memory is the cost**:
  handshake 0.13–0.15 s; `GetProviderSchema` 0.30 s / 6.7 MB (not cached
  by the provider, 1,775 resource types); each configured process ≈ 200 MB
  private memory; the engine's own per-type cty conversion of the whole
  schema costs 1.0 s. With a schema cache, lazy types and no separate
  describe process, a tfaws backend costs ≈ 0.25 s per (backend, phase)
  per command.
- **Provider-internal waits dominate some types**: `aws_sqs_queue` create
  25 s, update 25 s, delete 42 s on Floci (the provider's own
  propagation waiters; S3/IAM/VPC calls take milliseconds). Native: 20 ms.
- **Not derivable from the schema**: create-only paths (no ForceNew in
  tfplugin schemas), defaults, the provider's diff suppression. A
  `PlanResourceChange` at plan time answers all three, in 1–4 ms per
  resource.

## Measurements

### Acquisition

| What | Value |
|---|---|
| Latest version (528 listed) | 6.75.0, protocols `["5.0"]` (the provider logs `tf_proto_version 5.11`; we vendor 5.10, extra fields are ignored) |
| Download metadata | `/v1/providers/hashicorp/aws/6.75.0/download/linux/amd64`: `download_url`, `shasums_url`, `shasums_signature_url`, `shasum`, `signing_keys`, and **`packages`**: `zh:` (zip sha256) + `h1:` hashes and sizes for all 15 platforms, without downloading them |
| Download source | `github.com/opentofu/terraform-provider-aws/releases` (OpenTofu's rebuild: its zip sha256 `165a8e11…62be` differs from HashiCorp's `6b59582c…0c6a`, 177,758,111 B, on releases.hashicorp.com) |
| Zip | 174,492,519 B (166 MiB); download 4.0 s |
| Checksum | zip sha256 = registry `shasum` = its `SHA256SUMS` line; hashing the zip 0.15 s |
| Signature | `SHA256SUMS.sig` **good**, RSA key `0C0AF313E5FD9F80` (fingerprint `E3E6 E43D 84CB 852E ADB0 051D 0C0A F313 E5FD 9F80`, "OpenTofu (This key is used to sign opentofu providers)"), signed 2026-12-03; checked with `gpg` in a throw-away keyring. The key comes in the same registry answer, so it proves nothing unless Buldoz pins the fingerprint |
| Unzipped | one static Go binary `terraform-provider-aws` (no `_vX.Y.Z_x5` suffix) **815,067,296 B (777 MiB)** + CHANGELOG/LICENSE/README; unzip 4.5 s |
| sha256 of the executable | 0.64 s (what `binary_hash` does today on every plan and apply) |

### Startup and schema (4 runs, `goplugin.launch(auto_mtls=False, versions=(5, 6))`)

| What | Value |
|---|---|
| Handshake (start → gRPC ready) | 0.127–0.146 s; 0.15–0.17 s with the binary's pages evicted (`posix_fadvise DONTNEED`) |
| Negotiated protocol | 5 |
| RSS after handshake | 357–363 MB (≈190 MB of it shared text; PSS ≈ 260 MB, private ≈ 200 MB once configured) |
| `GetMetadata` | 21–22 ms, 89 KB: 1,775 resources, 690 data sources, **291 list resources**, 11 ephemeral, 4 functions. Server capabilities: `plan_destroy`, **`get_provider_schema_optional`**, `move_resource_state`, `generate_resource_config` |
| `GetSchema` (v5 name of `GetProviderSchema`) | **0.295–0.319 s, 6,707,651 B**; a second call on the same process 0.28–0.30 s (no provider-side cache); +160 MB private memory in the process that answered it |
| Same bytes compressed | zstd 390,908 B, gzip 564,076 B |
| `GetResourceIdentitySchemas` | 17–19 ms, **594** types with an identity schema |
| Largest resource schemas | `aws_quicksight_dashboard` 628 KB, `aws_quicksight_analysis` 627 KB, `aws_quicksight_template` 627 KB, `aws_wafv2_web_acl` 561 KB, `aws_wafv2_web_acl_rule` 458 KB; median 649 B |
| Types with `tags` / `tags_all` | 884 / 883 of 1,775 |
| Types with write-only attributes | 16 (`aws_db_instance`, `aws_rds_cluster`, `aws_ssm_parameter`, `aws_secretsmanager_secret_version`, `aws_acm_certificate`…) |
| Parse the cached schema bytes (Python protobuf) | 13–17 ms |
| `cty.block_type` of all 1,775 resource schemas (engine, Python) | **0.98 s**: `PlainBackend.__init__` does it for every type |
| `PrepareProviderConfig` | 1.29–1.33 s with an `endpoints` block (329 attributes) and `default_tags`; 0.09 s without. The engine does not call it |
| `Configure` (Floci) | 31–35 ms, 2 API calls (`iam:GetUser`, `sts:GetCallerIdentity`: the account-id lookup) |
| `GRPCController.Shutdown` | 16 ms |
| Engine `BackendClient.start()` (launch, `Describe` → `UNIMPLEMENTED`, schema, metadata, identity schemas, all cty types) | **1.60–1.83 s** |
| 3 processes launched + configured | 0.65 s (≈ 0.22 s each); each ≈ 390–400 MB RSS, 260–270 MB PSS, ≈ 200 MB private |
| First engine call of a (backend, phase) | +0.18–0.30 s (that phase's process: launch + `Configure`) |
| stderr | the provider logs at **trace** level as JSON whatever `TF_LOG` says (`TF_LOG=off` still produced 3,391 trace lines, 2.2 MB for three small lifecycles); the engine keeps the last 200 lines |

### Per-type schemas (the M2 type set)

| TF type | attrs / blocks | identity schema | list config | computed-only |
|---|---|---|---|---|
| `aws_sqs_queue` | 23 / `timeouts` | `url` | `region` | `arn`, `url` |
| `aws_s3_bucket` | 20 / 9 deprecated list/set blocks + `timeouts` | `account_id`, `bucket`, `region` | `region` | 7 (`arn`, `bucket_region`…) |
| `aws_iam_role` | 15 / `inline_policy` (set) | `account_id`, `name` | *(none)* | `arn`, `create_date`, `unique_id` |
| `aws_vpc` | 25 / – | `account_id`, `id`, `region` | `region`, `vpc_ids`, `filter` | 9 |
| `aws_subnet` | 28 / `timeouts` | `account_id`, `id`, `region` | `region`, `subnet_ids`, `filter` | 4 |
| `aws_security_group` | 13 / `timeouts` | `account_id`, `id`, `region` | `region`, `group_ids`, `filter` | `arn`, `owner_id` |
| `aws_vpc_security_group_ingress_rule` (plugin framework) | 15 / – | `account_id`, `id`, `region` | listable | `arn`, `id`, `security_group_rule_id`, `tags_all` |

All seven are listable and have identity schemas. No list config has a tag
filter. Every regional resource carries an optional `region` attribute
(provider v6 "enhanced region support"). None of these types has a
sensitive or write-only attribute.

### On Floci, raw tfplugin5 calls (one process, schema from the cache, no `GetSchema`)

Provider config: `region`, `access_key`/`secret_key` `test`,
`skip_credentials_validation`, `skip_metadata_api_check`,
`s3_use_path_style`, `endpoints` = Floci for sqs/s3/sts/iam/ec2. Times are
per RPC in ms.

| Op | `aws_sqs_queue` | `aws_s3_bucket` | `aws_iam_role` | `aws_vpc` |
|---|---|---|---|---|
| plan (create) | 2 | 6 | 2 | 1 |
| apply (create) | **25,031** | 20 | 5 | 7 |
| read | 3 | 8 | 3 | 4 |
| read with only `id` set | 2 ✓ | 8 ✓ | 3 ✓ | 4 ✓ |
| plan + apply (update: tags; + an attribute for SQS and IAM) | 1 + **25,027** | 6 + 12 | 2 + 5 | 2 + 5 |
| plan with no change | 1, planned = prior | 5, planned = prior | 1, planned = prior | 1, planned = prior |
| import by id + read | ✗ (Floci URL, below) | 2 + 10 | 1 + 3 | 1 + 5 |
| import by identity | ✗ (same) | ✓ 1 | ✓ 1 | ✓ 1 |
| list (`ListResource`) | 3, ours found | 25, ours found | 3, **tags empty** | 6 (0 objects with `skip_requesting_account_id`) |
| delete | **42,061** | 3 | 2 | 3 |
| read after delete | null state (after 35,534) | null | null | null |

AWS API calls per operation, counted from the provider's own log:

| | tfaws read | tfaws create | tfaws delete | native read (registry `api_calls`) |
|---|---|---|---|---|
| S3 bucket | **16** (2 `HeadBucket` + 13 `GetBucket*` + S3 Control `ListTagsForResource`) | 18 | 2 | 7 |
| IAM role | 3 | 4 | 2 | 2 |
| VPC | 7 | 9 | 2 | 2 |
| SQS queue | 2 | 1 + 6 polls (5 s apart) + 1 | 1 + 15 polls (3 s apart) | 2 |

### On Floci through the engine (`BackendClient` → `PlainBackend`, overlay below)

| Op | Time | Result |
|---|---|---|
| `start()` | 1.60–1.83 s | plain, RPCs `GetSchema`, `GetMetadata`, `GetResourceIdentitySchemas` |
| `whoami` (observe instance: launch + `Configure` + `aws_caller_identity`) | 0.18 s | `arn:aws:iam::000000000000:root`, account `000000000000` |
| `apply` create S3 (apply instance launched) | 0.29–0.32 s | markers merged into `tags` ✓ |
| `observe by_ids` S3 | 0.30 s first (instance), then **34–39 ms**; 8 ids in parallel 37–46 ms | ✓ with identity `id`; **absent** with identity `bucket` (bug) |
| `observe by_owner` S3 (`ListResource`) | 0.10 s | 1 found ✓ |
| `apply` update S3 tags | 0.15 s | markers kept, `team` changed ✓ |
| `import` S3 | 44 ms | ✓ (with identity `id`) |
| `identify` recover S3 by markers | 0.11 s | found ✓ |
| `apply` delete S3, then `by_ids` | 5 ms | absent ✓ |
| `apply` create / delete IAM role | 7 / 3 ms | ✓ |
| `observe by_owner` IAM role | – | ✗ `CtyError: unsupported attributes ['region']` (overlay-wide `list_config`) |

### Native provider on Floci, same operations (`buldoz-aws` 7c0a7db's venv, extension path)

| | Native `aws` | tfaws (raw RPC) |
|---|---|---|
| Start to ready | 0.38 s (launch + `Describe`, 1,698 types) | 0.14 s handshake; + 0.30 s schema if not cached |
| Memory | 83 MB RSS (PSS 47) after `Describe`, 118 MB at the end | ≈ 400 MB RSS (≈ 200 MB private) configured, +160 MB with the schema |
| `whoami` | 38 ms | 18 ms (`aws_caller_identity`) |
| SQS queue create / read / update / delete | 20 / 4 / 10 / 3 ms | 25,031 / 3 / 25,028 / 42,061 ms |
| IAM role create / read / update / delete | 28 / 5 / 13 / 3 ms | 5 / 3 / 7 / 2 ms |
| VPC create / read / delete | 83 / 9 / 2 ms | 7 / 4 / 3 ms |
| S3 bucket create / read / delete | 43 / 9 / 3 ms | 20 / 8 / 3 ms |
| by owner (one type) | 6–29 ms | 3–25 ms (`ListResource`), IAM ✗ |

Apart from the SQS waiters, tfaws calls are as fast as or faster than
native (Go vs Python). The real costs are elsewhere: process memory, the
schema, the extra API calls per read (S3 16 vs 7), and the waits. On real
AWS the extra calls add latency per resource, and the SQS waits are the
same as on Floci (they are timers in the provider, not Floci delays).

## What worked on Floci and what did not

Worked: handshake without AutoMTLS (as WP-01 found for `hashicorp/random`);
`Configure` with endpoint overrides; `aws_caller_identity` for `whoami`;
plan/apply create, update, delete for all four types; `ReadResource` from a
state holding only `id`; `PlanResourceChange` with no change returns the
prior state (the provider absorbs its own normalisations: the IAM
`assume_role_policy` came back minified with keys reordered, SQS filled
defaults such as `max_message_size = 262144`); `ImportResourceState` by id
(S3, IAM, VPC) and by identity; `ListResource` with `include_resource_object`
(S3, SQS, VPC objects carry tags); `requires_replace` on name/CIDR changes
(`[bucket] [id]`, `[name] [path] [id]`, `[cidr_block] [id]`); the provider's
`default_tags` (merged into `tags_all`); the whole S3 path through the
engine.

Did not, or only with care:

1. **Reads need `id`** (engine bug, above): the overlay identity must be the
   attribute the provider reads by, or the engine must fill `id`. **Fixed**
   (step 1): overlay `read_id`.
2. **`skip_requesting_account_id = true` breaks identity import** ("Provider
   configured with Account ID "" cannot be used to import resources from
   account 000000000000") **and the VPC list** (0 objects). Floci answers
   `sts:GetCallerIdentity`: never skip it.
3. **SQS import on Floci**: Floci returns queue URLs as
   `http://localhost:4566/000000000000/<name>` (its internal port, not the
   mapped 19566); the provider refuses to parse that as an SQS URL, by id
   and by identity. Reads by that URL work. Real AWS URLs parse.
4. **IAM role list objects have `tags: {}`** (`ListRoles` returns no tags):
   a tag filter on list objects silently misses ours. Owner search must read
   each listed role (or skip the list for this type). **Fixed** (step 1):
   `list_complete: false`.
5. **No tag filter in any list config**: `by_owner` lists every object of
   the type in the region and filters client-side.
6. **Overlay limits** of step 17's format: `list_config` is provider-wide
   (`region` is unknown to `aws_iam_role`'s list schema) and `{}` falls back
   to the default `{tags: $owner_tags}`, which no tfaws list schema has.
   **Fixed** (step 1): per-type `list_config`, keys a list schema lacks
   dropped, `{}` honoured.
7. **Provider waits**: SQS create/update 25 s, delete 42 s, read just after
   delete 35 s, inside single RPCs the engine cannot cut (EN-26 limit).
8. Nested blocks: the engine sends `null` for absent list/set blocks where
   Terraform sends empty collections. SDKv2 accepted it (S3's nine blocks
   planned unknown, then empty); framework resources may not. Send what
   Terraform sends. **Fixed** (step 1).

One stray call: a validation probe configured without the endpoint
overrides reached real AWS STS/IAM with the fake `test` keys and got 403
`InvalidClientTokenId` (no resource touched). Tests must always set the
endpoints, as `aws_smoke` refuses a non-local endpoint.

**Stray calls, found 2026-12-18 in the 12-17 logs**: every S3 bucket read
above also sent S3 Control `ListTagsForResource` to **real AWS**
(`000000000000.s3-control.eu-west-1.amazonaws.com`, 5 requests in
`calls.log`/`list.log`, answered 403 `AccessDenied` to the `test` keys; the
provider then fell back to `GetBucketTagging` on Floci, no resource
touched): `endpoints` overrode `s3` but not `s3control`. With `s3control`
set to Floci the provider addresses S3 Control by host
(`000000000000.127.0.0.1:19566`, "no such host") and the bucket create
fails. So **`aws_s3_bucket` cannot run Floci-only** until Floci answers S3
Control on a host the provider can build (or the provider takes a
path-style S3 Control endpoint); the tfaws Floci CI (step 6) must set
`s3control` and keep S3 cases out, or route `*.127.0.0.1` names. The
2026-12-18 check below leaves S3 out. **No longer holds** (step 6,
2026-12-19): the provider (AWS SDK for Go v2) honours `AWS_ENDPOINT_URL`
and `AWS_ENDPOINT_URL_<SERVICE>`, and with **`localhost`** for S3 and S3
Control (`AWS_ENDPOINT_URL_S3`, `AWS_ENDPOINT_URL_S3_CONTROL`) the
virtual-host names it builds (`<bucket>.localhost`, `<account>.localhost`)
resolve to the loopback (Go and glibc treat `*.localhost` so; `<x>.127.0.0.1`
did not): `aws_s3_bucket` runs on Floci — create, read (with its S3
Control `ListTagsForResource`), list, import, delete — with no `endpoints`
block and no `s3_use_path_style`. The overlay stays the real-AWS one; the
tests route by environment.

## Steps 1 and 3 (done 2026-12-18)

Engine (`plain.py`, `backend.py`, `config.py`, `run.py`), the fake's plain
surface (`buldoz_fake/plain.py`) and buldoz-python (`goplugin` stderr tail,
lazy registry validators). Spec: [05 § Plain-provider
overlay](../specs/m0/05-backend.md#plain-provider-overlay), [step17-plain.md
§ Overlay](step17-plain.md#overlay-proposal); tests WP-10, WP-11
([07](../specs/m0/07-conformance.md)) in `conformance/plain/test_tf_provider.py`,
WP-01 (`hashicorp/random` through `BackendClient`, schema cached).

**Step 1.** Overlay type keys `read_id` (+ `read_id_format`): the engine
fills the provider's read key from the identity before `ReadResource`, a
plan/apply of an existing object and `ImportResourceState` (its id text),
and never sends it in a configuration; `list_config` per type (`{}` = no
filter; values `$owner_tags`, `config.<key>`, literals; keys a type's list
schema lacks dropped); `list_complete: false` (each listed object read, ≤
`max_inflight` in parallel, before the owner filter); absent nested blocks
sent as Terraform does (list/set → `[]`, map → `{}`, group → object of
nulls); `default_tags`/`ignore_tags` setting or hiding a marker key refused
(literals at load, resolved values before the launch); goplugin keeps a
bounded stderr tail without lines below `info` (4 KiB per line), and an RPC
failing on a dead provider quotes its last 20 lines. The fake learnt each
behaviour (`BULDOZ_FAKE_PLAIN_QUIRKS`: `read_by_id`, `blocks`,
`list_untagged`, `list_no_tag_filter`).

**Step 3.** `BackendClient(schema_key=…)`; `config.providers()` sets it to
the installed zip's `sha256:` (this platform's lock hash). The raw
`GetSchema`/`GetMetadata`/`GetResourceIdentitySchemas` answers are cached in
one file, `~/.cache/buldoz/schemas/<zip sha256>.plain` (`BULDOZ_SCHEMA_CACHE`;
header + zlib, written atomically, a damaged entry is dropped and fetched
again); the file is the plain marker: a start with it launches nothing and
sends nothing. Without it, the process that answered `Describe` and the
schema is adopted, unconfigured, as the first (backend, phase) instance.
cty types are built per type on first use; a provider without
`get_provider_schema_optional` gets `GetProviderSchema` before
`ConfigureProvider` on every process (the fake's
`BULDOZ_FAKE_PLAIN_SCHEMA_REQUIRED`). The fake's process starts faster too:
its cloud module and the registry's `jsonschema` validators are loaded on
first use (neither is needed by a provider process).

Measured 2026-12-18 on the shared machine (load average 30–35 on 32 threads:
absolute times are above the unloaded ones of § Measurements; before and
after interleaved in the same minutes):

| | Before (main 8104f86) | After |
|---|---|---|
| Fake: `BackendClient.start()` | 0.30 s (launch, `Describe`, schema, all types) | **0.001 s** (cache: no process) |
| Fake: provider launch + handshake | 0.36 s (median of 12) | **0.28 s** (lazy imports) |
| Fake: start + first call of a phase | 0.60–0.66 s | **0.27–0.29 s** |
| Fake: processes after a plan + apply phase | 3: RSS 209–219 MB, PSS 78–85 MB | 2: RSS 134 MB, PSS 50 MB |
| hashicorp/aws: `start()` | 3.6 s (1.6–1.8 s unloaded, above) | **0.044 s** warm (read + inflate + parse 6.7 MB); 1.1 s without a key (no cty for all types) |
| hashicorp/aws: first start, cold cache | – | 1.4 s, then the first phase only configures (0.08 s) |
| hashicorp/aws: processes after a plan + apply phase, warm | describe process (≈ 560 MB private with the schema) + 2 instances | 2 instances: RSS 841 MB, PSS 627 MB, private 413 MB |
| hashicorp/aws: cache entry | – | 597 KB (zlib) |

The first call of a phase is the provider launch + `Configure`
(hashicorp/aws: 0.44–0.65 s at this load, 0.18–0.30 s unloaded): the cache
removes the describe process, not that launch. A cold-cache start keeps the
process that answered the schema, so that instance holds the schema's
+160 MB (Go does not give it back) for the command.

**hashicorp/aws 6.75.0 on Floci** (manual, not in CI; `endpoints` for sqs,
s3, s3control, sts, iam, ec2): `aws_iam_role` with identity `name` +
`read_id: id` + `list_complete: false`, and `aws_vpc` with the overlay-wide
`list_config: {region: config.region}` (`region` dropped for the role, kept
for the VPC): create, `by_ids` with the natural identity (found; absent after
delete), `by_owner` (the role found by reading each listed role, the VPC by
the list), import by natural identity, delete: all ✓, 8–27 ms per call once
the instances run. Two resource types converted to cty, the other 1,773
never.

## Step 2 (done 2026-12-19)

buldoz-python's installer (`buldoz_provider/install.py`) and the engine
(`config.py`, `backend.py`, `run.py`, `apply.py`, `lock.py`, `cli.py`).
Spec: [13 § Providers](../specs/m0/13-cli-config.md#providers),
[06 § Lock file](../specs/m0/06-synth-rpc.md#lock-file),
[08 § Artifact](../specs/m0/08-plan.md#artifact), `lock.schema.json`; tests
WP-12, PL-17 ([07](../specs/m0/07-conformance.md)) in
`conformance/cli/test_provider_install.py`, the installer's rules in
buldoz-python `tests/test_install.py`. The signature check, the lock
`providers` section and the executable pin were already there (security
review 12-17); step 2 closed what was left:

- **Every lock hash is signed**: the signature of `SHA256SUMS` is checked
  first, then all hashes come from that file — every platform it lists
  (`terraform-provider-<name>_<version>_<os>_<arch>.zip`), the registry's
  `packages` `zh:` hashes and `shasum` having to agree with it; before, the
  other platforms' hashes were the registry JSON's, unsigned. A lock pin
  differing on any platform is refused before the download.
- **Platforms the lock refused**: hashicorp/aws lists `openbsd_*` and
  `solaris_amd64`; `lock.schema.json` allowed linux/darwin/windows/freebsd
  only, so writing its pin failed. Now `<os>_<arch>`, any.
- `protocols` recorded (registry metadata).
- **No per-run executable hash**: the install manifest stamps the
  executable (size, mtime, ctime, inode) and the directory is made
  read-only; a stamp match is trusted (0.07 ms median for the whole cached
  `install()`, measured on hashicorp/random; was a full hash, 0.64 s for
  hashicorp/aws); a mismatch re-hashes once and stamps again (a restored CI
  cache); a lock written on another platform (zip pinned, no executable
  entry) needs no registry call either. `bdz lock verify` always re-hashes.
- **Plan pin from the lock**: `config.providers()` gives an installed
  provider `pin` = this platform's zip hash; `BackendClient(pin=)` returns it
  as `binary_hash`, `apply`'s pin check uses it; providers given as a
  command are still hashed (PL-14).
- **`bdz cache prune [--dry-run] [--keep-lock f]`**: removes installed copies
  and `schemas/<zip>.plain` entries no kept lock pins (any platform), and
  staging directories a day old; refused without a lock.
- Recorded registry answers (registry.opentofu.org discovery, download
  metadata, `SHA256SUMS`, `.sig`) for hashicorp/aws 6.75.0 next to the
  12-17 ones for hashicorp/random 3.6.3; the engine's tests serve the fake
  as a zipped provider from a registry signed by a key made at test time.

◆ Decided: no `h1:` hashes (Buldoz does not read or write OpenTofu's lock
file; additive later); a `packages` platform missing from the signed
`SHA256SUMS` is not recorded; the stamp includes ctime and the inode (a
`touch -r` after a same-size write is caught), at the cost of one re-hash
after a cache restore; `cache prune` keeps the project's lock plus
`--keep-lock` files and refuses with none, does not touch non-hash entries
(`k-*.plain` schemas of command providers, unknown directories).

## Step 4 (done 2026-12-19)

The registry tool (`packages/buldoz-registry`: `tfplugin.py`, `build.py`,
`__main__.py`). Spec: [11 § Generated layer from tfplugin
schemas](../specs/m0/11-registry-format.md#generated-layer-from-tfplugin-schemas),
[05 § Plain-provider overlay](../specs/m0/05-backend.md#plain-provider-overlay);
tests RG-11, RG-12, RG-13 ([07](../specs/m0/07-conformance.md)) in
`conformance/plain/test_generated_layer.py`, mapping corners in
`packages/buldoz-registry/tests/test_tfplugin.py`.

- **Recording, the importer's input**: `bdz-registry record --source …
  --version … --licence … --out f.json[.gz] -- <executable>` launches the
  provider once (no AutoMTLS) and writes its three schema answers (proto3
  JSON, cty types readable). Builds and tests never launch a provider.
  `registry/upstream/tfplugin/hashicorp-random-3.6.3.json` (19.5 KB, 8
  resource types, no identity schemas) is recorded from the WP-01 install,
  with its `NOTICE.md` (MPL-2.0); no binary committed.
- **Importer** (`generated:tfplugin:<recording>`, types `<kind>:<tf type>`):
  schema from attributes, nested blocks and v6 nested attributes;
  computed-only → `read_only`, optional+computed → `provider_computed`,
  `sensitive`, `write_only`, `required`; identity `id`, else the identity
  schema's `required_for_import` attributes, else skipped
  (`random_bytes`); `tags` map(string) → tag ownership; list resource
  schema → bulk, `by_owner`, tag filter `server`/`client`. Each type's
  implied cty type is checked against the provider's `block_type`.
- **Licence travels**: the bundle gets `NOTICE.md` (provider, version,
  licence, the MPL Exhibit A text), the manifest's layer source names the
  licence, provenance names the recording per type.
- **Overlay from the bundle**: `bdz-registry overlay --bundle --base --out`
  (`plain_overlay`): provider-wide keys from a hand-written base, per type
  `tf_type`, `identity`, `global_config` (global types), tag attribute and
  format, `list_complete: false` for listed types; curated base keys win.
  On the fake (generated + a curated layer for what its dynamic `Tags` and
  global types hide) it reproduces the checked-in `fake.json` type for type,
  and runs a lifecycle; on hashicorp/random it is WP-01's hand-written
  overlay, and runs a `random_password` create and read (RG-13).
- No engine change (`cli.py`, `execute.py`, `plain.py` untouched); the
  registry tool reuses `plain.ProviderSchemas`/`fetch_schemas`/`load_overlay`
  and buldoz-python's `cty` and stubs read-only.

◆ Decided (safer defaults):

- **Identity = `id`** when the type has one, not the identity schema's
  natural attributes: a natural identity needs `read_id`, which assumes
  `id` equals the identity value — wrong for one type, every read answers
  "gone" and the engine recreates. The curated layer moves a measured type
  to its natural identity (+ `read_id`). The identity schema serves types
  without `id`. `read_id` is never generated.
- `assigned: derived` (+ `natural_key`) only when every identity attribute
  is `required`; optional+computed names (S3 `bucket`, IAM `name`, which
  have `*_prefix` siblings) stay `provider`.
- `location: regional` always (a regional type wrongly global would share a
  pid across regions; the other mistake only splits one); global is curated.
- `list_complete: false` in the generated overlay unless the entry says
  `true` (02: absent = each listed object is read): correct for IAM roles,
  costs a read per object elsewhere until curated.
- Tags only from an attribute named `tags` of type map(string) (`labels`
  and the like: curated); `tag_on_create: true`, `tag_api: inline` (one
  `ApplyResourceChange`).
- **No `tf` section in entries**: `registry-entry.schema.json` forbids
  unknown fields and its packaged copy lives in buldoz-python's
  buldoz-core (`write_bundle` validates against it). The type name is the
  type ref's; the implied cty type is recomputed from the schema
  (`implied_type`; tuples and list/map blocks holding dynamic attributes
  noted where it cannot); the schema version is not kept (the engine reads
  it from the cached schema). Adding the section is a contract change
  synced to buldoz-python first.
- A recording without a licence is refused; descriptions are kept (the
  bundle is the provider's licence anyway, [§ 3](#3-mapping-tf-resources-into-buldoz)).
- Data sources, list resources, ephemeral resources, functions are not
  imported (resources only).

Not done (later steps): set attributes are arrays with `uniqueItems` but
get no `set@1` binding (needs vectors): an order-only difference shows as a
diff until step 5's no-change suppression, or a curated binding; create-only
paths come from step 5's provider plan. (Both done by step 5: the engine
diff still sees them, the provider's plan replaces or suppresses; one
provider call per plan for an order-only difference the observation keeps.)

## Step 5 (done 2026-12-19)

The engine (`buldoz_engine`: `provider_plan.py` new, `plan.py`,
`knowledge.py`, `plain.py`, `backend.py`, `execute.py`, `run.py`). Spec:
[05 § plan_resource](../specs/m0/05-backend.md#plan_resourcetype-prior_applied-prior_private-observed-desired--planned),
[08 § Planner rules](../specs/m0/08-plan.md#planner-rules) (plain
providers, `plan.provider`) and § Envelope rule, [15 § Plan without
secrets](../specs/m0/15-secrets.md#plan-without-secrets); tests WP-13 and
SC-12 ([07](../specs/m0/07-conformance.md)) in
`conformance/plain/test_provider_plan.py`,
`conformance/planner/test_provider_plan.py` (stub oracle) and
`conformance/sensitive/test_secrets.py`.

- **`plan_resource`** on the plain backend: `PlanResourceChange` on the
  `observe` instance, built by the apply's own request builder (`_change`),
  desired unknowns as cty unknowns; returns planned/prior as JSON (planned
  unknowns kept, cty sets in one order), `requires_replace` paths.
- **Planner**: pass 2 a dependency level at a time; per level the creates
  and the updates its three-way diff plans of plain types are asked
  together (`ProviderPlans.plan_many`: thread pool, each backend kind
  within `max_inflight`), nothing for no-ops, records, lifecycle-only,
  registry replaces, moves. `requires_replace` → replace; paths the
  provider plans as they are drop out (an update left with none: `record`
  "the provider plans no change", or nothing for drift); planned values
  feed dependents (`Knowledge.provider_planned`). Sensitive attributes are
  compared then dropped: the plan holds no planned/prior state, and the
  plan file format is unchanged (`plan.schema.json` is copied in
  buldoz-python).
- **SC-12**: the prior state goes out with its stored secrets decrypted
  (plan time: `ProviderPlans._prior`; apply: `Executor._plain_prior`) and
  the row's `private`.
- **Apply**: an update's `PlanResourceChange` answering `requires_replace`
  → `exceeded`, journal entry `abandoned`, nothing sent; the envelope
  re-diff of an action with unknowns asks the provider too; a returned
  value equal to the provider's planned one is no perpetual-diff suspect
  (`Done.planned`).
- **Fake** (`buldoz_fake/plain.py`): quirks `force_new:<Attr>` (SDKv2
  ForceNew) and `state_func:<Attr>` (lower-casing StateFunc).

Plan time on the fake, plain mode (in-process `adapter.run`, `fake:Single`
× N, one update = one changed value, median of 3 × 2 interleaved runs,
main 3956f85 → this step, seconds):

| N | plan, all creates | plan, no-op | plan, 1 update | plan, N updates | first apply |
|---|---|---|---|---|---|
| 200 | 0.25 → 0.38 | 0.27 → 0.27 | 0.25 → 0.27 | 0.24 → 0.44 | 0.85 → 1.06 |
| 1,000 | 0.25 → 0.72 | 0.29 → 0.29 | 0.29 → 0.30 | 0.35 → 0.96 | 2.2 → 3.0 |

≈ 0.47 ms per planned create and 0.6 ms per planned update (the fake is a
Python provider, its RPCs serialized by its GIL; a Go provider answers in
parallel), nothing for an unchanged object. Target ≤ 5 ms: met.

◆ Decided (safer defaults):

- Asked: every plain create and every update the engine's diff plans; a
  replace the registry forces is not asked (the provider would agree), a
  move neither (14).
- A provider plan error refuses the plan (`plan.provider`), as the apply
  would fail.
- Deferred to the apply (engine diff + warning) when a request needs a
  value the plan does not have (`--no-secrets`, no store keys): the
  apply-time plan decides under the envelope rule.
- Never suppressed: write-only paths (the provider cannot see them), paths
  whose desired value is unknown (known at apply only).
- `requires_replace` on an uncertain unknown, or on a path whose prior was
  sent null (an HMAC without plaintext) → possible replace (envelope), not
  a certain replace.
- A path the provider leaves as it is but the program changed → `record`
  (A := D, so the next plan does not ask again); drift only → nothing, no
  `--strict` finding.
- No new plan-file field (suppressed paths, planned states): the apply
  re-derives them with its own `PlanResourceChange` (the schema is copied
  in buldoz-python).
- A provider-replaced object's attributes stay unknown for dependents (no
  plan of the new object).
- cty sets compared as sets (one canonical order) in the provider's answer.

Owner questions:

- A StateFunc-like value (provider stores another spelling) or an
  order-only set difference the observation keeps costs one provider call
  on every plan of that object (the engine's diff sees drift each time). A
  memo in the row ("provider said equal for this D/O pair") would save it —
  worth a row field (03), or leave it to curated normalizers?
- The plan-time request uses the `observe` instance (observe credentials).
  A provider whose `PlanResourceChange` calls the cloud with permissions an
  observe role lacks would refuse the plan; none seen (hashicorp/aws plans
  offline).

## Step 6 (built 2026-12-19, in buldoz-aws)

buldoz-aws #18 (`docs/plan/tfaws.md` there): the tfaws curated layer and
overlay for the M2 type set, the MPL bundle of 6.75.0, the diagnostics
table, `conformance/tfaws` on Floci (contract kit, backend operations,
lifecycle, drift, rebuild) and its CI workflow. Engine and contract-kit
changes it found, made here and in buldoz-python:

- **A record kept a rebuilt row's `applied_unknown`** (`Executor._do_record`;
  the write path drops it): after a rebuild, a provider-planned no-change
  (the IAM trust policy IAM answers in its own spelling) was a `record` on
  every run. Fixed: the record drops it (WP-14).
- **`ReadResource` was sent a state built from the identity alone**, with
  an empty private. Terraform sends the prior state; SDKv2 resources keep
  from it what no API returns — config-only attributes (`force_destroy` on
  `aws_s3_bucket`, `force_detach_policies` on `aws_iam_role`,
  `revoke_rules_on_delete` on `aws_security_group`: a program setting one
  had a `revert` on every run), `timeouts`, the equivalent-policy spelling
  (`PolicyToSet(old, new)`). Fixed ([05 § observe](../specs/m0/05-backend.md#observerequests--stream-of-observation),
  WP-15): a refresh of a row's object (the planner's `by_ids` reads and
  reads of incompletely listed objects, `bdz refresh`, a plan file's
  observation check, the executor's re-read after a write) sends the row's
  last provider state and `private` — stored secrets as SC-12, one rule at
  plan and apply (`enc` decrypted with the store keys, HMACs null); a listed
  object lacking a value the row applied and holds is read again by
  identifier from that state. Rebuild, import, `identify` and adopt targets
  still read from the identity. The prior is engine-internal (`prior_of` in
  the observe request): nothing on the buldoz.v1 wire. It should also
  spare the per-plan provider call of a role whose observation kept IAM's
  spelling (roles are listed incompletely, so each is read, now from its
  prior, where the provider keeps the applied spelling; buldoz-aws to
  measure). The fake learnt `config_only:<Attr>`.
- **Contract kit** (buldoz-python `contract_kit`, `PlainKit`): identity
  schemas checked for the driver's sample types only (hashicorp/aws has
  594 of 1,775); the refusal step of `configure` from the driver's
  `invalid_provider_config()` (skipped without it: every hashicorp/aws
  provider attribute is optional); `lifecycle` takes the identity from the
  answer's `new_identity`, reads after `ImportResourceState` as Terraform
  does before comparing, and lists with the driver's `list_config()` (or
  skips the list step when the list schema has no `tags`); a tfplugin5
  adapter in the kit (`contract_kit.v5`), so a v5 provider's driver needs
  none of its own.
- **S3 on Floci** through `localhost` endpoints (§ Stray calls above).

## Design

### 1. Acquisition, cache, lock

What existed before step 2 (done: § [Step 2](#step-2-done-2026-12-19)):
`buldoz_plugin.install` (service discovery, metadata, zip sha256 against
`shasum` and `SHA256SUMS`, unzip into
`~/.cache/buldoz/providers/<zip sha256>/`, path-traversal check) and
`[providers]` `source`/`version` in `buldoz.toml` (13). Gaps:

- **Signature**: verify `SHA256SUMS.sig` against a **fingerprint pinned in
  Buldoz** per registry host (OpenTofu's `E3E6…9F80` for
  `registry.opentofu.org`; HashiCorp's for `registry.terraform.io`), not
  against the key the same response carries. Python: `pgpy` or `gpg
  --verify` with a temporary home; ◆ which.
- **Lock entries**: the `providers` section (06, `lock.schema.json`) is
  specified but nothing writes it (`config.providers()` drops `install()`'s
  pin). Write `{tfaws: {source, version, protocols, hashes: {os_arch:
  "sha256:<zip>"}}}` under the resolve/strict rules, with **every platform's
  hash from the registry's `packages`** (`zh:` = zip sha256), so a lock
  written on linux_amd64 also verifies the arm64 CodeBuild runners. ◆ Also
  record `h1:` (OpenTofu's lock-file hash) for interop.
- **Plan pin without re-hashing 815 MB**: `binary_hash` hashes the
  executable on every plan and apply (0.64 s each, more on slower disks). The
  install step writes `<cache>/<zip sha256>/install.json` (zip hash,
  executable sha256, size), and the plan pins the **lock's zip hash** (08 says
  "binary hash per backend kind, from the lock file"); `bdz lock verify`
  re-hashes. The cache directory is made read-only after install.
- **Disk**: 815 MB per version per platform; `bdz cache prune` ◆ keeps the
  versions a lock names.
- Source address decides the binary: OpenTofu's and HashiCorp's zips differ
  (rebuilds), so `registry.terraform.io/hashicorp/aws` 6.75.0 is another
  pin.

### 2. Startup and schema

There is no per-type schema in protocol 5 (or 6): `GetProviderSchema` is
all or nothing, 6.7 MB. But the provider sets
`get_provider_schema_optional`: a process may be configured and used without
ever being asked for its schema (measured: every RPC above ran on processes
that never got `GetSchema`).

- **Schema cache keyed by the zip sha256** (+ protocol): the first use runs
  `GetSchema` + `GetMetadata` + `GetResourceIdentitySchemas` once (0.35 s)
  and stores the raw response bytes (6.7 MB, 391 KB zstd) under
  `~/.cache/buldoz/providers/<sha>/schema/`, plus a marker that the binary
  is plain (no `Describe` probe next time). Better still, the generated
  registry layer (§ 3) carries each type's implied cty type, so the engine
  encodes values from the registry entry and needs the provider schema only
  to build the bundle.
- **No describe process**: today `start()` launches a process only to learn
  "plain" and read the schema, then launches one per (backend, phase). With
  the cache, the first process launched is the (backend, phase) one.
- **Lazy cty types**: convert a type's block when first used (0.5 ms per
  type instead of 1.0 s for all).
- **Process per (backend, phase)** stays (10: credential isolation), lazy
  as today: ≈ 0.22 s and ≈ 200 MB private each. A plan opens `observe`, an
  apply `observe` + `apply`: ≈ 0.4–0.6 GB for one tfaws backend, × each
  account/region backend. ◆ Share one process across phases when both
  phases use the same credentials source?
- **No daemon across commands**: launch + configure is 0.22 s; a daemon
  would save that and add a lifecycle. Revisit for the reconciler (M6),
  where a runner can keep its instances for the iteration.
- **Logs**: drain stderr, parse the JSON lines, keep `warn`/`error` for
  error reports (the 200-line tail is all trace today). Done (step 1): ◆
  the tail keeps `info` and above (and lines without a level: panics).
- Never call `PrepareProviderConfig` on the hot path (1.3 s with
  `endpoints`); validate the provider config against the schema.

### 3. Mapping TF resources into Buldoz

- **Kind and type refs** (13 § Providers): the project's `[providers]` key is
  the kind and the type namespace: `tfaws = { source =
  "registry.opentofu.org/hashicorp/aws", version = "6.75.0" }` → types
  `tfaws:aws_sqs_queue`, `tfaws:aws_s3_bucket` (as `tfrandom:random_id` in
  13). The source address is not in the type ref; the lock pins it. Native
  `aws` and `tfaws` coexist (CL-05).
- **Generated registry layer** from the tfplugin schema (11 § Layers says so;
  `buldoz-registry` has no importer yet): one entry per resource type —
  JSON Schema from attributes and nested blocks, `read_only` =
  computed-only, `provider_computed` = optional+computed, `sensitive`,
  `write_only`, `identity` (see § 5), `observe.bulk` = has a list resource,
  `ownership` from the `tags` map, `names` = the attribute names (already
  snake_case), and a `tf` section (type name, schema version, implied cty
  type). 1,775 types, like the AWS bundle's ~1,700 (lazy per-type loading
  already exists). Done (step 4), **without the `tf` section**: the type
  name is the type ref's (`tfaws:aws_sqs_queue`), the implied cty type a
  function of the generated schema (checked against the provider's); the
  schema version is not kept (§ [Step 4](#step-4-done-2026-12-19)).
- **Licence**: the schema (descriptions included) is MPL-2.0 content; the
  generated bundle ships in a separate MPL package (02).
- **Not in the schema, from `PlanResourceChange`**: ForceNew (create-only),
  SDKv2 defaults, `StateFunc`/`DiffSuppressFunc` normalisations. ◆ Proposal:
  the planner calls `plan_resource` (05, optional op, unused so far) for
  every plain create/update it plans, on the `observe` instance: 1–4 ms
  each measured. It returns `requires_replace` (→ replace, instead of today's
  `Invalid` at apply), the planned unknowns, and a no-change answer
  (planned = prior) that suppresses an engine diff the provider considers
  equal. The engine's three-way diff still decides what Buldoz wants
  (foreign values, tags); the provider's plan decides what the provider
  would change. Same rule under `--no-secrets` as 15 already states.
- **Curated layer** (Apache, by hand, per type used): ownership strategy,
  `list_complete` (false for `aws_iam_role`), `observe.lag`, the identity
  attribute, normalizers only where the provider plan is not enough. The
  overlay (step 17) is generated from generated + curated, as the fake's is.
- ◆ Front-end class names for TF types: `tfaws.SqsQueue`
  (strip `aws_`, CamelCase) or `tfaws.aws_sqs_queue` (as is).

### 4. Ownership tags

- The plain path merges the three markers into the overlay's
  `tag_attribute` on every create/update (`_with_markers`); for tfaws:
  `tags`, format `map`. Measured: markers land, survive a tag update, and
  `by_owner`/`identify` find the bucket. Keep this; **not `default_tags`**:
  the address marker differs per resource, and provider-wide tags would also
  stamp every imported object.
- The overlay's `provider_config` must not set `default_tags` or
  `ignore_tags` touching the `buldoz:` keys; the engine refuses such an
  overlay. Observed tags come from `tags` (equal to `tags_all` without
  `default_tags`).
- 891 types have no `tags`: `natural_key` or `state_only` from the curated
  layer.
- **Owner search cost**: no tag filter in list configs → `by_owner` lists
  the whole type in the region. For IAM roles each listed role must be read
  too. Rebuild cost grows with the account, not the stack (see ◆ 9).
- ◆ **Coexisting with native `aws`**: both use the same marker keys. A
  queue made through `tfaws` is, to the native provider's tag index
  (`owned_types`), an `aws:AWS::SQS::Queue` with our markers; a rebuild
  without the program could restore it under both kinds. Add the kind to
  the markers (a `buldoz:kind` key, or in the address value)?

### 5. Identity, pids, import

- Pids are engine-built (05): `tfaws/<account>/<region|->/<type>/<JCS
  identity>`, `identity_config = [account, region]`, `global_config =
  [region]` for global types (IAM).
- **Identity attribute = `id`** for SDKv2 resources (what `ReadResource`
  reads by). For S3, IAM role and VPC, `id` equals the bucket, role name, VPC
  id; for SQS it is the URL. Engine fix: the overlay names the read key
  (`read_id`), and the engine fills `id` from the identity before
  `ReadResource`/`ImportResourceState`, so a natural identity (`bucket`)
  can still form the pid. Framework resources have their own read keys
  (some `id` computed-only): per type in the generated layer.
- Provider identity schemas (594 types) carry `account_id` and `region`:
  usable for import by identity only when the provider knows its account
  (`skip_requesting_account_id` false, measured).
- ◆ Per-resource `region` (provider v6): one backend = one region
  (`identity_config`), the curated layer marks `region` read-only, or let a
  program set it and take the pid's region from it.

### 6. Drift

`ReadResource` per row (parallel, ≤ 8 per backend today; 35 ms per S3 read
through the engine on Floci, 16 API calls each), sent the row's last
provider state and private as Terraform does (step 6), then the engine's
three-way diff as for native rows. A provider no-change plan (§ 3) filters
provider-side normalisations; the post-apply perpetual-diff check compares
against the provider's planned values rather than the raw desired ones.
`ListResource` serves `by_owner`/`inventory` for the 291 listable types,
reading each object when `list_complete` is false.

### 7. Unknowns

Plan-time unknowns come from the provider plan: SQS create plans `arn`,
`id`, `url`, `policy`, `redrive_*`, `sqs_managed_sse_enabled`… unknown; S3
also plans its nine nested blocks unknown. Without a plan-time call the
generated `provider_computed` (optional+computed) approximates it, with
`certain: false` (08). The apply-time plan must stay inside the plan's
envelope (08 envelope rule), as for `--no-secrets`.

### 8. Sensitive and write-only

- `sensitive` attributes → registry `sensitive`; prior values persisted as
  `enc` fields (15), and **sent back decrypted** (step 5, SC-12: plan-time
  and apply-time `PlanResourceChange`, and the apply; an observed HMAC of
  the row's stored secret is that secret, an HMAC the run holds plaintext
  for is it; only what the engine cannot give is `null`).
- `write_only` (protocol 5 carries it; 16 types) → registry `write_only`:
  HMAC only, sent in `config` of plan/apply, always null in state, never
  compared with observations.

### 9. Errors

Diagnostics only. The AWS provider puts the SDK's error code in the detail
(`… api error InvalidClientTokenId: …`, `ResourceNotFoundException`…). The
tfaws overlay gets one rule `api error (?P<code>\w+)` with a code → class
map (the same table the native provider's `errors.py` uses, copied, not
imported), before the engine's default table. Provider retries and waits
are internal: `Throttled`/`Transient` are rare, and the executor's deadline
cannot cut a call (EN-26, EN-39).

## Test strategy

Respecting the one-way dependency (README § Providers): **the engine never
depends on tfaws**.

- **Engine repo** (`buldoz`), on the fake: the fake's plain surface learns
  what hashicorp/aws does: reads by `id` only (a state with `id` null reads
  as gone), list objects without tags for one type, list configs without a
  tag filter and different per type, `requires_replace` only through
  `PlanResourceChange` (no create-only in the schema), a state-normalised
  attribute (StateFunc-like), an attribute only the provider's state holds
  (config-only, step 6), empty collections for absent blocks, import by
  identity refused without an account, a blocking internal wait. New WP
  tests cover each, plus the schema cache, the lock `providers` section and
  the signature check (on recorded registry answers, offline).
- **`buldoz-aws`** ◆ (it already has Floci CI and the real-AWS account):
  `conformance/tfaws` with the tfaws curated layer and overlay, pinned to one
  provider version (zip cached in CI by its sha256, 174 MB): the contract
  kit (CF-02 "a real Terraform provider in M5"), lifecycle, drift, rebuild
  for the M2 type set, on Floci per push. SQS cases cost ≥ 92 s per queue
  lifecycle: few of them, run in parallel.
- **Real AWS**: tfaws cases join the eu-north-1 nightly (same runner, same
  store id and sweep tag). The runner policy needs the provider's extra
  calls (`iam:GetUser` at configure, the S3 `GetBucket*` set and S3 Control
  `ListTagsForResource`, `ec2:DescribeVpcAttribute`/route tables/ACLs…).
  The nightly writes the side-by-side table below.

### Side by side (same four types)

| | Native `aws` Floci | tfaws Floci | Native real AWS | tfaws real AWS |
|---|---|---|---|---|
| SQS queue create / read / delete | 20 / 4 / 3 ms | 25.0 s / 3 ms / 42.1 s | nightly | nightly (≥ 25 s / – / ≥ 42 s expected: provider timers) |
| S3 bucket create / read / delete | 43 / 9 / 3 ms; read 7 calls | 20 / 8 / 3 ms; read 16 calls | nightly | nightly |
| IAM role create / read / delete | 28 / 5 / 3 ms | 5 / 3 / 2 ms | nightly | nightly |
| VPC create / read / delete | 83 / 9 / 2 ms | 7 / 4 / 3 ms | nightly | nightly |
| Owner discovery | tag index (`owned_types`) or per-type list with tag filter | list everything, filter client-side; IAM: read each | nightly | nightly |
| Provider start / memory | 0.38 s / 83–118 MB | 0.14–0.22 s / ≈ 200 MB private + shared text | nightly | nightly |

## Speed targets

| Metric | Today (measured) | Target |
|---|---|---|
| tfaws overhead per command, warm cache (excl. cloud calls) | 1.6–1.8 s start + 0.2–0.3 s per phase | ≤ 0.3 s per (backend, phase); no describe process — **done**: start 0.044 s, no describe process (§ Steps 1 and 3) |
| First use of a version | not measured as one step: 4 s download + 4.5 s unzip + 0.35 s schema | ≤ 10 s, once per version and platform |
| Engine schema handling | 1.0 s (all types) | ≤ 20 ms + 0.5 ms per type used — 44 ms measured under load (inflate + parse of the cached 6.7 MB) + per type used |
| Provider pin check per plan/apply | 0.64 s hash | ≤ 5 ms (install manifest) — **done**: 0.07 ms median for a cached `install()` (stamp check, no hash; § Step 2) |
| Memory per tfaws backend (plan / apply) | describe process with schema + 2 instances ≈ 0.8–1 GB RSS | ≤ 0.25 GB / ≤ 0.5 GB |
| Plan-time provider plan | n/a | ≤ 5 ms per planned resource (measured 1–4 ms) — **done**: 0 calls for an unchanged object; on the fake (Python, plain mode) +0.47 ms per create, +0.6 ms per update at 1,000 resources (§ Step 5) |
| Per-resource refresh | 35 ms S3 on Floci | bounded by the provider's API calls; ≤ 8 in parallel per backend (raise via overlay `max_inflight`) |

## Open questions

1. ◆ **Repository** for the tfaws content (curated layer, overlay, MPL
   generated bundle, Floci and real-AWS tests): `buldoz-aws` (Floci CI and
   account already there; proposed) or a new `buldoz-tfaws`.
2. ◆ **Registry host**: `registry.opentofu.org` (OpenTofu rebuilds, OpenTofu
   key; proposed default) and/or `registry.terraform.io` (HashiCorp builds,
   HashiCorp key, other hashes).
3. ◆ **Signature check library**: `gpg` subprocess with a throw-away home,
   or `pgpy` (pure Python). **Decided** (security review, 2026-12-17): `gpg`
   (the reference implementation, on CI images, no new dependency; `pgpy`
   is unmaintained); fingerprints pinned per (host, namespace) in
   buldoz-python's installer, `signing_keys` per provider for others
   ([13 § Providers](../specs/m0/13-cli-config.md#providers)).
4. ◆ **Lock hashes**: zip sha256 for every platform from `packages`
   (proposed) + `h1:` for OpenTofu lock interop? **Decided** (step 2): zip
   sha256 of every platform the **signed** `SHA256SUMS` lists (`packages`
   must agree), no `h1:`.
5. ◆ **Provider plan at plan time** (§ 3) as the source of create-only,
   defaults and diff suppression, instead of hand normalizers per type.
   **Decided** (step 5): yes, for every plain create and every update the
   engine's diff plans; normalizers stay where a curated type wants to
   save the call.
6. ◆ **Identity**: pid on `id` (simple, stable within a provider version) or
   on a natural identity with the engine filling `id` (proposed: overlay
   `read_id`). Step 4: the generated layer uses `id`; a curated type moves
   to its natural identity + `read_id` once measured.
7. ◆ **`region` attribute**: forbid per-resource regions (proposed) or
   support them.
8. ◆ **One process per phase** (2 × ≈ 200 MB) or shared when the phases'
   credentials come from the same source.
9. ◆ **Owner discovery cost**: accept list-everything (+ read for IAM), or
   let a tfaws backend use a tag index (Resource Groups Tagging API) like the
   native provider's `owned_types`; that would need Buldoz code next to a
   plain provider.
10. ◆ **Kind in the markers** so native `aws` and `tfaws` objects are told
    apart in a program-less rebuild (§ 4).
11. ◆ **Front-end class names** for TF types (§ 3).
12. ◆ SQS through tfaws: accept the provider's 25/42 s waits; tests keep
    SQS cases few. Floci's `localhost:4566` queue URLs block SQS import
    tests on Floci (could Floci be told its public host?).

## Build order

Each step is one PR. Steps 1–5 are in the engine repository, tested on the
fake only. Package names follow today's layout; the installer, `goplugin`
and `cty` move to `buldoz-python` with the language split, and those steps
follow them there.

| # | Step | Repo | Closes |
|---|---|---|---|
| 1 ✅ | **Plain-path fixes found here**, fake first: overlay `read_id` (fill `id` before read/import), per-type `list_config` (drop keys the list schema lacks, `{}` honoured), `list_complete: false` → read each listed object, empty collections for absent list/set blocks, refuse `default_tags`/`ignore_tags` on marker keys, stderr log filtering. The fake learns the matching behaviours | buldoz | new WP tests (reads by id, list without tags, per-type list config) |
| 2 ✅ | **Acquisition**: lock `providers` section written (resolve/strict, all platforms from `packages`), signature against pinned fingerprints, install manifest + plan pin from the lock (no per-run executable hash), cache prune | buldoz (installer → buldoz-python after the split) | PL pins, offline tests on recorded registry answers |
| 3 ✅ | **Schema cache + lean start**: cache keyed by zip sha256, plain marker (no `Describe` probe), no describe process, lazy cty types; `get_provider_schema_optional` respected | buldoz | start ≤ 0.3 s per (backend, phase) on the fake; WP-01 still green with `hashicorp/random` |
| 4 ✅ | **Generated layer from tfplugin schemas**: `bdz-registry` importer (schema, read-only, provider-computed, sensitive, write-only, identity, list, tags, implied cty type), overlay generated from the bundle | buldoz (registry tool) | RG tests on the fake's schema + a recorded small provider schema |
| 5 ✅ | **Provider plan at plan time** for plain types: `plan_resource` → `requires_replace` (replace), planned unknowns, no-change suppression; sensitive prior values sent decrypted (SC-12) | buldoz | WP tests with a fake ForceNew-only attribute and a StateFunc-like one; SC-12 |
| 6 ✅ | **tfaws content + Floci CI** (buldoz-aws #18; engine findings: WP-14, WP-15, contract-kit changes in buldoz-python): curated layer and overlay for the M2 type set, MPL generated bundle pinned to 6.75.0, diagnostics table, `conformance/tfaws` (contract kit, lifecycle, drift, rebuild) per push | buldoz-aws ◆ | CF-02 on a real Terraform provider (07, M5) |
| 7 | **Real AWS**: tfaws cases in the eu-north-1 nightly, runner policy additions, side-by-side report (timings, API calls, perpetual-diff suspects) native vs tfaws | buldoz-aws | the side-by-side table, measured |
| 8 | **Spec sync**: 05 (overlay keys, schema cache), 11 (tfplugin generated layer), 13/06 (lock `providers` hashes), build-order status | buldoz | CF-01 |
