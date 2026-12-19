# 02 — Schema registry (the parts M0 depends on)

The registry is separate from the IR: per-type metadata the planner, the
backends and `state rebuild` need. This doc is the **information model**;
authoring, overlays, bundles, pinning and the normalizer catalog are in
[11](11-registry-format.md).

For AWS, entries are generated from the CloudFormation resource schemas
(`primaryIdentifier`, `createOnlyProperties`, `readOnlyProperties`,
`writeOnlyProperties`, `tagging`, `handlers`) and completed by hand-written
overlays (composite steps, observe strategy, normalizers). Generated content
from MPL-licensed sources goes to the separate MPL metadata package.

A registry revision is immutable and identified by its hash; the IR pins one
revision per namespace.

## Type entry

| Field | Meaning |
|---|---|
| `type` | Pinned type ref, e.g. `aws:AWS::S3::Bucket`. |
| `schema` | Property schema (JSON Schema subset): types, enums, required. A `default` found in an upstream schema is moved by the build to `properties.<path>.default`. |
| `names` | JSON Pointer → snake_case name for every property and attribute (front-end mapping, [12 § B2](12-frontend.md#b2-modules-and-classes)). |
| `methods` | JSON Pointer → method stem: the front-end's `set_<stem>` of a top-level object property and `add_<stem>` of a list property (top level or in such an object), [12 § A9](12-frontend.md#a9-compound-properties). Derived by the build; layers name the exceptions ([11 § Front-end methods](11-registry-format.md#front-end-methods)). |
| `create_only` | Paths whose change forces **replace**. |
| `read_only` | Attributes the provider assigns (`Arn`, `QueueUrl`). Valid ref targets, never sent. |
| `write_only` | Paths never returned by reads (passwords, policy bodies on some APIs). Diffed through `applied` only; secrets HMACed. |
| `derive` | CEL expressions for attributes computable at plan time (ARN from partition/account/region/name). Feeds partial evaluation. |
| `identity` | See below. |
| `ownership` | See below. |
| `collections` | See below (on parent types). |
| `composite` | See below (optional). |
| `observe` | `bulk` (bool), `list_operation`, `read_operation`, `selectors` (subset of [05](05-backend.md#observerequests--stream-of-observation)'s the type supports), `tag_filter` (`server` · `client` · `none`), `page_size`, `list_complete` **(proposal)**: `true` when the list operation returns complete objects (properties and tags); absent = not known, the backend reads each listed object it keeps (CloudFormation list handlers only promise the primary identifier). `lag` **(proposal)**: ISO 8601 duration the provider's lists and reads may trail a write (an object just created or retagged missing from searches, a write read back stale); the executor and recover ask `identify(recover)` again for that long before concluding a create left nothing, and the post-apply check reads a write back again before calling a difference a perpetual-diff suspect, keeping the fresh observation (07 EN-44, EN-45; SQS and KMS, M4 night of 12-16). ◆ Only a difference a stale replica would show is read again (the write changed the property and it read back with its value before the write, or absent after a create); any other is a normalizer gap, reported at once. The reads happen after the row and journal writes (an observation-only write keeps the fresh value), never between the call and the row; dependents wait for them (review of 12-17). ◆ (proposal, real AWS 12-19: S3 lifecycle rules read back old, new or absent for a while after a write) The lag outlives the apply: a later run's observe reads a row of the type again while its `applied_at` is within the lag, when the read looks stale ([09 § Freshness](09-drift.md#freshness), 07 EN-57). Absent: reads and lists are current. |
| `lro` | Operations that are long-running for this type (`create`, `update`, `delete`): the extension returns `Pending` for them. |
| `api_calls` | Per operation (`read`, `observe`, `create`, `update:<step>`, `delete`, `delete:<step>`), the provider actions used. Feeds the future least-privilege policy generator ([10](10-credentials.md#later)). |
| `properties` | Keyed by JSON Pointer (RFC 6901, `*` for every list element): `normalize` (ordered normalizer refs from the catalog, [11](11-registry-format.md#catalog)), `default` (provider default: normalization and "field removed from config", [03](03-state.md#three-way-diff); **(proposal)** at a pointer below a top-level property it fills a key missing from an object that is there — never a missing parent — on both sides of the diff and of the post-apply check, for APIs leaving a default out of their answers, 07 RG-10), `set_key`, `provider_computed`, `consistency`, `autoname`, `sensitive`, `classic_aliases` ([11 § Per-property metadata](11-registry-format.md#per-property-metadata-additions-to-02)). Path *values* elsewhere in the entry are arrays. |
| `timeouts` | Defaults for create/update/delete. |
| `cbd_default` | Default `create_before_destroy`. |
| `health` | **(proposal, M6)** CEL over observed properties: `progressing`, `degraded`, `message` — reconciler status only, never drives applies ([17 § Status and health](17-reconciler.md#status-and-health)). |

## Identity

```yaml
identity:
  primary: [QueueUrl]          # CFN primaryIdentifier, in order
  location: regional           # regional | global (region part of pid is "-")
  assigned: provider           # provider: known only after create
                               # derived: computable from desired props (derive)
  natural_key: [QueueName]     # props that make the resource unique in (account, region)
```

pid canonical string: backend-defined per kind
([03](03-state.md#physical-identity)); for AWS
`aws/<partition>/<account>/<region|->/<type>/<primary values joined by "|">`.
`location: regional|global` is AWS vocabulary; other kinds declare their own
location parts (Azure: subscription + resource group; GCP: project + zone or
region).

When `assigned: derived`, the planner knows the pid before apply. When
`assigned: provider` but a `natural_key` exists, the resource can still be
found before create (adopt, recover, AlreadyExists handling).

## Ownership strategy

Exactly one per type. It answers: *how do we prove a cloud object is ours,
and how do we find ours again without state?*

| Strategy | Proof of ownership | Found by `rebuild` via | Example |
|---|---|---|---|
| `tags` | ownership markers in the resource's tags/labels ([codec](03-state.md#ownership-codec-per-backend)) | bulk observe filtered by the encoded stack marker | VPC, Subnet, SQS Queue, S3 Bucket, IAM Role |
| `natural_key` | identity derived from desired props + state row (tags if any) | IR + natural key lookup | resources without tags but with a unique name |
| `marker` | a marker string written in a free-text field: `bdz:<store_id>:<stack>/<address>`, encoded by the codec | listing + marker match (store id included, like the managed-by tag) | SG rule `Description` when chosen |
| `parent_exclusive` | parent is owned and its collection is `exclusive` | listing the parent's children | `AWS::EC2::SecurityGroupIngress` under an owned SG |
| `state_only` | state row only | — (reported as not recoverable) | anything else |

Fields per strategy:

```yaml
ownership:
  strategy: tags
  tag_property: [Tags]           # where tags live in the schema
  tag_format: list_kv            # list_kv ([{Key,Value}]) | map ({k: v})
  tag_on_create: true            # create API accepts tags atomically (TagSpecifications…)
  tag_api: separate              # inline | separate: tags changed through a different call
  idempotency: none              # client_token | natural_key | none
```

- `tag_on_create: false` **and** `idempotency: none` marks the type as
  **non-idempotent create**: a crash between create and the tagging call can
  leave an untagged orphan. Recover handles it by the orphan-suspect search
  ([03](03-state.md#recover)); the conformance suite exercises it (M3 cut test).
- `marker` declares `marker_property` and the marker template.
- `parent_exclusive` declares `parent: {type, ref_property}` and requires the
  parent type to declare the collection as `exclusive`.
- `address_field` (`tags` and `natural_key` with tags): **(proposal)** when the
  backend's codec digests the address, the planner writes the full address in
  that field unless the program sets it; `rebuild` without the IR reads it back
  ([03 § Ownership codec](03-state.md#ownership-codec-per-backend)).
- `marker` types are not rebuilt yet: finding them needs a list-all selector the
  backend contract does not have (step 13 reports them `unsupported`).
- `rebuild --dry-run` reports, per type in the stack, which strategy applies
  and how many state rows it could not re-derive (`state_only`, broken markers).

## Collections

Declared on the **parent** type, one per child kind:

```yaml
collections:
  ingress:
    child: aws:AWS::EC2::SecurityGroupIngress
    parent_property: [GroupId]
    mode: exclusive          # exclusive | additive
```

A parent type MUST NOT also expose those children inline (e.g. the
CloudFormation `SecurityGroupIngress` list on `AWS::EC2::SecurityGroup`): the
curated overlay removes the inline property, otherwise two owners would
diff the same rules.

- `exclusive`: every child observed under an owned parent that is not in the
  IR is **planned for deletion** (and reported as drift before that, per the
  drift policy). Children need no tags: `parent_exclusive` ownership.
- `additive`: children not in the IR are someone else's; never touched.
- The IR can override the mode per parent instance through a
  `lifecycle`-level field later; not in M0.

## Composites

A composite type is applied as an ordered list of **sub-steps**, each a single
backend call journaled separately. S3 Bucket is the reference case:

```yaml
composite:
  steps:
    - name: create
      op: create                       # runs on create only. CreateBucket takes tags (CreateBucketConfiguration.Tags,
                                       # botocore 1.44 model; Floci accepts them): the AWS bundle sets
                                       # tag_on_create: true (buldoz-aws docs/plan/m2-aws.md; real AWS: M4). `tags` = later changes
      covers: [BucketName, ObjectLockEnabled]
    - name: tags                       # every later tag change, incl. ownership-marker rewrites (moves)
      covers: [Tags]
    - name: ownership_controls
      covers: [OwnershipControls]
    - name: public_access_block
      covers: [PublicAccessBlockConfiguration]
    - name: encryption
      covers: [BucketEncryption]
    - name: versioning
      covers: [VersioningConfiguration]
    - name: lifecycle
      covers: [LifecycleConfiguration]
    - name: policy
      covers: [BucketPolicy]           # if modelled on the bucket; else own type
  delete_steps:
    - name: empty                      # opt-in only (force_destroy-like), never by default
      optional: true
    - name: delete
```

Rules:

- Every non-read-only property is covered by exactly one step.
- On create: `create`, then every step whose covered properties are set in the
  desired state, in declared order.
- On update: only the steps whose covered paths differ (after normalization).
- A step is **idempotent by construction** (put-style call with the full
  covered value). Retrying a step is always safe; that is what makes the
  journal replayable.
- Step status is stored in `resources.substeps` ([03](03-state.md#resources));
  a resource with any step not `done` is `partial` and the next plan resumes
  from the first unfinished step.
- Removing a covered property from the config runs the step with the registry
  default (or the step's `reset` call, e.g. `DeleteBucketEncryption`), when
  Buldoz applied it: the three-way diff classes it `reset`
  ([03](03-state.md#three-way-diff), [08 § Planner rules](08-plan.md#planner-rules)).
  With neither a default nor a `reset`, the property is no longer managed
  (left as it is).

## M0 type set

The fake backend ([07](07-conformance.md#fake-backend)) exposes types that
cover every combination above; the AWS types of M2 must map onto one of them:

Shape of a compiled entry: [registry-entry.schema.json](registry-entry.schema.json); examples in [examples/](examples/). Location vocabularies beyond AWS's `regional|global` are listed in that schema.

| Fake type | Mirrors |
|---|---|
| `fake:Tagged` (tag on create, provider-assigned id, autoname, provider-computed `Endpoint`, set list) | VPC, Subnet, SQS Queue |
| `fake:TaggedLate` (create then tag, idempotency none) | create-then-tag APIs |
| `fake:Named` (natural key, derived identity + `derive` Arn, create-only `Target`) | IAM Role |
| `fake:Composite` (4 steps: create, tags, versioning, encryption with reset; optional `empty` on delete) | S3 Bucket |
| `fake:Parent` + `fake:Rule` (exclusive collection; tagless parent_exclusive child, `cidr@1`, consistency pair on `ParentId`) | SecurityGroup + SecurityGroupIngress |
| `fake:Additive` + `fake:Member` (additive collection; tagless natural-key member) | additive attachments |
| `fake:Opaque` (state_only, client-token idempotency) | worst case |
| `fake:Single` (tags, no bulk observe, natural key) | types without a list API (EN-41, DR-05) |
| `fake:Slow` (LRO create/delete) | Cloud Control, RDS-like |
| `fake:Secretive` (generated sensitive attribute + write-only sensitive property) | IAM AccessKey, DB passwords |

Bundle: [fake-registry/](fake-registry/README.md).
