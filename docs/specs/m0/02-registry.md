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
| `schema` | Property schema (JSON Schema subset): types, enums, required. |
| `create_only` | Paths whose change forces **replace**. |
| `read_only` | Attributes the provider assigns (`Arn`, `QueueUrl`). Valid ref targets, never sent. |
| `write_only` | Paths never returned by reads (passwords, policy bodies on some APIs). Diffed through `applied` only; secrets HMACed. |
| `defaults` | Provider-side defaults, used by normalization and by "field removed from config" (see [03](03-state.md#three-way-diff)). |
| `derive` | CEL expressions for attributes computable at plan time (ARN from partition/account/region/name). Feeds partial evaluation. |
| `identity` | See below. |
| `ownership` | See below. |
| `collections` | See below (on parent types). |
| `composite` | See below (optional). |
| `observe` | How to observe in bulk: list operation, filter capability (by tag, by parent), page size. |
| `properties` | Per property path: `normalize` (ordered normalizer refs from the catalog, [11](11-registry-format.md#catalog)), `default`, `set_key`, `provider_computed`, `consistency`, `api_calls`, `autoname`, `sensitive` ([11 § Per-property metadata](11-registry-format.md#per-property-metadata-additions-to-02)). Paths are arrays in the compiled entry; YAML overlays may write them `/`-joined as a shorthand. |
| `timeouts` | Defaults for create/update/delete. |
| `cbd_default` | Default `create_before_destroy`. |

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
      op: create                       # runs on create only; sends Tags (tag on create)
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
  default (or the step's `reset` call, e.g. `DeleteBucketEncryption`).

## M0 type set

The fake backend ([07](07-conformance.md#fake-backend)) exposes types that
cover every combination above; the AWS types of M2 must map onto one of them:

| Fake type | Mirrors |
|---|---|
| `fake:Tagged` (tag_on_create, provider-assigned id) | VPC, Subnet, SQS Queue |
| `fake:TaggedLate` (separate tag call, no idempotency) | create-then-tag APIs |
| `fake:Named` (natural_key, derived identity, tags) | IAM Role |
| `fake:Composite` (3 steps) | S3 Bucket |
| `fake:Parent` + `fake:Rule` (exclusive collection) | SecurityGroup + SecurityGroupIngress |
| `fake:Additive` + `fake:Member` (additive collection) | additive attachments |
| `fake:Opaque` (state_only) | worst case |
| `fake:Single` (tags, **no bulk observe**: per-resource reads only) | types without a list API; exercises `max_age` and events (EN-41, DR-05) |
| `fake:Slow` (LRO create/delete) | Cloud Control, RDS-like |
