# M2, first slice: the native AWS provider on Floci

Status: **slice done** (7 types end to end on Floci 2.6.0), rebased on steps
12, 13 and 16 after the Trimaran → Buldoz rename: per-phase credentials,
`GetSecret`, `inventory`, `state rebuild` on AWS, and the registry built from
the generated CloudFormation layer plus curated overlays. See § Status for
what is left in M2.

## Scope

The handoff's M2 types — VPC, Subnet, SecurityGroup, SecurityGroupIngress
(tagless), IAM Role, S3 Bucket (composite), SQS Queue — served by a native
provider process on botocore (`packages/buldoz-aws`, import `buldoz_aws`),
speaking the same wire protocol as every provider (05 § Wire protocol:
go-plugin handshake, `buldoz.v1.Extension` + plain tfplugin6), and driven by
the real engine (synth → observe → plan → execute) against Floci.

Out of this slice: Cloud Control / LROs and the fault-injection proxy (M3),
real AWS nightly and the normalizer catalog (M4), change events, the AWS
credential sources that need STS (`profile:`, `web_identity`, `assume_role`).

## Floci

- Repository `floci-io/floci` (MIT), image `docker.io/floci/floci`. Pinned:
  **2.6.0**, multi-arch index digest
  `sha256:8e4febf54c41f18b68d7970e81143fea68ed5f50c54688fae0f23a122587a7b5`
  (amd64 `sha256:a65fabf9…`, arm64 `sha256:036f7034…`).
- Local:
  `podman run -d --name buldoz-floci -p 127.0.0.1:19566:4566 docker.io/floci/floci:2.6.0`,
  then `BULDOZ_TEST_FLOCI_ENDPOINT=http://127.0.0.1:19566 uv run pytest conformance/aws`.
  Native Quarkus binary, ready in ~0.05 s. Warnings about the Docker socket are
  harmless (only EC2 instances/containers need it).
- CI: the `test` job starts it by digest (`docker run`, port 19566) and sets
  `BULDOZ_TEST_FLOCI_ENDPOINT`; the AWS tests are skipped without it.
- Dummy credentials (`test`/`test`) map to account `000000000000`; a 12-digit
  access key id selects that account (multi-account).

### What works per type (verified by experiment, botocore 1.44.19)

| Type | Create (+tags on create) | Read | Update | Delete | List / tag filter |
|---|---|---|---|---|---|
| SQS Queue | ✅ `tags=` | ✅ attributes + `ListQueueTags` | ✅ `SetQueueAttributes`, Tag/Untag | ✅ | `ListQueues`, client-side tag filter |
| VPC | ✅ `TagSpecifications` | ✅ + `DescribeVpcAttribute` ×2 | ✅ `ModifyVpcAttribute`, Create/DeleteTags | ✅ (DependencyViolation with a subnet) | `DescribeVpcs` with `tag:` filters (server) |
| Subnet | ✅ | ✅ | ✅ `ModifySubnetAttribute` | ✅ | server tag filters |
| SecurityGroup | ✅ | ✅ | tags only (all else create-only) | ✅ | server tag filters |
| SecurityGroupIngress | ✅ returns `SecurityGroupRules[].SecurityGroupRuleId` | ✅ `DescribeSecurityGroupRules` | ✅ `ModifySecurityGroupRules` (Description) | ✅ revoke by rule id | `group-id` filter (children_of) |
| IAM Role | ✅ `Tags=` | ✅ `GetRole` + `ListRoleTags` | ✅ `UpdateAssumeRolePolicy`, `UpdateRole` (see findings), Tag/Untag | ✅ | `ListRoles`, client-side tag filter |
| S3 Bucket | ✅ `CreateBucketConfiguration.Tags` + `LocationConstraint` | ✅ tagging, PAB, encryption, versioning, ownership, object lock | ✅ each step's Put/Delete | ✅ (`BucketNotEmpty` until the `empty` step) | `ListBuckets` (+`BucketRegion`), client-side tags |

Also checked: STS `GetCallerIdentity`, SSM SecureString put/meta with tags
(secret sinks), the Resource Groups Tagging API (answers, not used), EC2
`DryRun`, typed not-found codes (`InvalidVpcID.NotFound`…).

### Findings

1. **IAM enforcement ("refined authorization") is real but opt-in**:
   `FLOCI_SERVICES_IAM_ENFORCEMENT_ENABLED=true` (default false). Verified: a
   user whose policy allows only `sqs:ListQueues` gets `AccessDeniedException`
   on `CreateQueue`. But credentials that are not IAM keys (`test`) still fall
   back to the default account and are **not** denied, so permission tests must
   use real IAM access keys (e.g. the seeded deployer
   `FLOCI_SERVICES_IAM_SEED_DEPLOYER_PRINCIPAL=true`). Useful later for the
   per-phase identities of step 12 (`whoami` returns the user ARN).
2. `UpdateRole` answers without the empty `<UpdateRoleResult/>` element and
   botocore's query parser raises `KeyError` **after** the change is applied.
   The IAM driver tolerates exactly that error (`_update_role`); the read-back
   verifies. Worth an upstream issue.
3. Duplicate ingress rule accepted (AWS: `InvalidPermission.Duplicate`).
4. A `/99` VPC CIDR is accepted (AWS: `InvalidVpcRange`/`InvalidParameterValue`).
5. New buckets come with AWS's defaults (public access block on, SSE-S3), so
   the registry defaults of the S3 entry hold on Floci.
6. `CreateBucket` with tags works — and botocore's model documents it for
   general purpose buckets — so the 02 note "CreateBucket takes no tags" is
   outdated; the AWS bundle sets `tag_on_create: true` (real AWS: M4).

## Design

**Reuse, not a second implementation.** buldoz_fake's `Extension` and plain
tfplugin6 `Provider` are registry-driven: all type behaviour (tags on create or
after, foreign-tag preservation, composite steps, recover candidates, plain-mode
plans with unknowns, msgpack) comes from the entries, and they talk to the cloud
through a dozen daemon operations. `buldoz_aws.cloud.AwsCloud` implements
exactly those operations (`create`, `read`, `update`, `delete`, `tag`, `untag`,
`list`, `whoami`, `config`, `put_secret`, `secret_meta`) over botocore, so the
AWS provider is the fake's two surfaces plus:

- `Describe` (kind `aws`, config schema, op families per service with starting
  rates, capabilities: no events, no LRO, `unowned_since`, `ssm` sinks);
- AWS pids — `aws/<partition>/<account>/<region|->/<Type>/<primary>` (03),
  last segment encoded like the fake's so pid parsing is shared;
- `children_of` (parent type from the AWS pid), Identify PLAN (derived
  identities: S3 Bucket, IAM Role), `PutSecret`/`SecretMeta` with the instance;
- Terraform names `aws_<service>_<name>` (`aws_ec2_security_group_ingress`).

The fake gained three hooks in `plain.py` for this (`tf_name`,
`identity_data_source`, `default_partition`); no behaviour change. When the
fake's surfaces move to a shared module (after step 12 lands, to avoid
conflicts), `buldoz-aws` stops depending on `buldoz-fake`.

**Drivers** (`types/`): one class per type, CloudFormation-shaped properties
in and out, nothing else — create, read (raises NotFound), update (a diff of
changed keys only: `AwsCloud` drops unchanged keys and refuses create-only
changes), tag/untag, list_all / list_tagged (EC2: server-side `tag:` filters;
others: client-side), read_many (EC2: one describe with an id *filter*, so
absent ids don't fail the batch), children (ingress rules of a group),
composite steps (S3). Types are converted on read to the schema's (SQS
integers/booleans, RedrivePolicy object) so plain tfplugin6 state is typed.

**Errors** (`errors.py`): exact AWS codes, then patterns (`.NotFound`,
`.Duplicate`, `*LimitExceeded`, `Invalid*`), then HTTP status; unknown 4xx →
`Fatal`, never guessed retryable. `QueueDeletedRecently` carries
`retry_after: 60`. Botocore clients are wrapped so drivers only ever see
`CloudError` (paginators included).

**Retries**: botocore retries are off (`total_max_attempts: 1`); the engine
owns retry/backoff/AIMD (05). The only provider-side retry is the read right
after a write (eventual consistency, ≤ ~3 s on `NotFound`).

**Endpoint & credentials**: botocore's own chain. `AWS_ENDPOINT_URL` selects
Floci (S3 then uses path-style addressing). Per phase (10, step 12): the
fake's Extension keeps the material each `UpdateCredentials` hands for a
(backend, phase) and passes it with every call (`auth`); `AwsCloud` selects a
botocore client set per credential set (named by a digest of the material,
never logged) — `{"access_key_id", "secret_access_key", "session_token"}`;
nothing handed = ambient chain. `WhoAmI` = STS `GetCallerIdentity` under the
phase's credentials. `GetSecret` reads `ssm:<name>` (SecureString,
decrypted) and `secretsmanager:<id>` (SecretString) under the secrets-phase
credentials, in the backend's region. The `inventory` selector (06, resolve
phase) lists objects carrying no `buldoz:` marker, narrowed by `by_ids` or
`tags`. Tests mask the host's AWS configuration (`AWS_CONFIG_FILE=/dev/null`,
…) so they cannot reach an account.

## Registry

Built with the step-16 tool (`python -m buldoz_aws.registry.build`, a test
fails when the checked-in `buldoz_aws/bundle` is stale), two layers:

- `generated`: the seven CloudFormation schemas vendored unmodified in
  `registry/upstream/cloudformation` (step 16 importer);
- `curated`: `registry/aws/curated/AWS/<Service>/<Name>.yaml` plus
  `normalizers/vectors.yaml`. Every value replacing a generated one carries
  `override: {base, reason}`, so a refresh of the vendored schemas fails the
  build with `stale_override` on each value that moved upstream (tested by
  mutating the generated layer in memory).

The overlays were derived from the slice's reviewed entries (started from the
spec examples), and the build reproduces those entries exactly. What the
generated layer still supplies unchanged: VPC/Subnet `identity` and
`ownership`, S3 `identity`, SG `create_only`, SG ingress and IAM Role
`read_only`, IAM `Path` and S3 `VersioningConfiguration/Status` metadata.
Everything else is overridden — chiefly `schema`: the native drivers serve a
reviewed subset of each CloudFormation schema, so the curated `schema`
replaces the upstream one (and with it `create_only`/`read_only`/`write_only`,
`api_calls`, `observe`). Widening a type to the full upstream schema is per
driver work: drop the `schema` override once the driver handles every
property. Known generated-layer gaps the curated layer fixes: IAM Role
`location: global`, SQS `RedrivePolicy` (no properties upstream), the S3 read
operation.

Test vectors (rule 7): one set per normalizer the bundle uses (`set@1`,
`cidr@1`, `number_string@1`, `json_semantic@1`, `iam_policy@1`,
`arn_or_name@1`, the ingress `IpProtocol` CEL); inputs are the spellings
Floci returns for values the drivers send. M4 adds vectors from real AWS.

Deviations from the spec examples: S3 `tag_on_create: true` and no
`lifecycle` step yet; IAM Role without inline `Policies` /
`ManagedPolicyArns` yet.

## Decisions (proposals, for review)

- **CEL environment = standard library + `strings` extension** (11 §
  Normalization). The security-group-ingress example's `IpProtocol` normalizer
  calls `lowerAscii()`, which the engine's CEL environment did not have: the
  second plan of any program with an ingress rule failed to compile it. Enabled
  in `buldoz_engine.cel` (one line). The Rust engine must offer the same.
- S3 Bucket tags on create (finding 6).
- Terraform type names `aws_<service>_<snake name>`; provider local name `aws`.
- A program that removes every resource still declares its provider
  (`aws.Provider("default", …)`), otherwise synth fails `NoEmit` (12) or the
  engine cannot resolve the rows' backend. A `bdz destroy` that needs no
  program is CLI work (step 18).

## Tests

- `packages/buldoz-aws/tests`: error table, bundle freshness, pid round trip,
  Terraform names (no endpoint).
- `packages/buldoz-aws/tests` also: the manifest's two layers and per-field
  provenance; an upstream schema change fails the build as `stale_override`.
- `conformance/aws` (needs `BULDOZ_TEST_FLOCI_ENDPOINT`):
  - CF-02 contract kit, extension mode and plain mode (JSON and msgpack): 23
    pass; 9 skipped with a reason (no `late_tag`, `lro` or `secret` type in
    the slice). No fault injection on a real endpoint: error classes come from
    real failures instead (`test_errors.py`: AlreadyExists, NotFound, Invalid,
    DependencyViolation).
  - Engine scenarios (`test_engine.py`): create 7 → empty plan → update (VPC
    DNS, queue timeout, role description, bucket `versioning` step, a new rule)
    → empty plan → destroy 8 → empty plan; drift: managed field reverted,
    foreign tag kept, removed ownership marker restored, extra rule in the
    exclusive ingress collection deleted, `--strict` → status `strict`; queue
    deleted out of band → recreated; ownership markers on every tagged object
    and the tagless rule found through its group (rebuild readiness).
  - `test_rebuild_credentials.py`: RB-01/02/06 on AWS — the store is deleted,
    `state rebuild` (under the old store id) finds all seven objects through
    their tags (the rule through its group), same pids, `--strict` passes and
    the next plan is empty; CR-02 — observe credentials of account
    111111111111 (Floci maps a 12-digit key id to an account) → `refused`,
    nothing created; CR-01 — explicit observe and apply credentials, each
    checked by `whoami`, the run applies and destroys.
  - `test_secrets_inventory.py`: `GetSecret` from SSM and Secrets Manager
    (NotFound for a missing parameter); `inventory` returns the unmanaged
    queue and not the one carrying `buldoz:stack`.

## Status / not yet

Done: the 7 types end to end, both surfaces, CF-02, engine scenarios, CI job;
per-phase credentials with `whoami`, `GetSecret`, `inventory`; rebuild on AWS;
registry from generated + curated layers.

Left in M2 and after:
- AWS credential sources needing STS (`profile:<name>`, `web_identity`,
  `assume_role`) and refresh before expiry; permission tests with Floci IAM
  enforcement (`FLOCI_SERVICES_IAM_ENFORCEMENT_ENABLED=true`, real IAM keys);
- S3 `lifecycle` step; IAM inline policies and managed-policy attachments;
- VPC/Subnet: IPv6, IPAM, `DefaultSecurityGroup`/`CidrBlockAssociations` outputs;
- widening drivers to the full CloudFormation schemas (then dropping the
  curated `schema` overrides);
- change events (CloudTrail/EventBridge) — capability off;
- `buldoz-aws` still reuses buldoz_fake's two surfaces; they move to a shared
  module (then the dependency goes);
- M3: Cloud Control path (LROs) and the fault-injection proxy (enables the kit's
  injected error classes against AWS); M4: real AWS nightly.
