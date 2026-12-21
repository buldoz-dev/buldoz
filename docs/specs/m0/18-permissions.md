# 18 — Permissions (least privilege)

**(proposal)** — whole doc. Not part of M1; built as milestone M7
([build order](../../plan/build-order.md#m7--permissions-proposal)).
Replaces the "Later" note of [10](10-credentials.md#later).

**Status (2026-12-19)**: M7.1 built in the engine — the neutral model
([permissions.schema.json](permissions.schema.json)), aggregation, stack and
plan mode at levels 0–2 (registry `api_calls`, plain overlays), the S3
store's requirements and `bdz permissions show`; what it decided where this
doc left a choice: [§ M7.1 as built](#m71-as-built). M7.2 built — the
`buldoz.v1` additions, the provider SDK surface and contract-kit check
(buldoz-python), the fake's capability and enforcement, the engine at
level 3: [§ M7.2 as built](#m72-as-built). M7.3 built — the plan
artifact's `permissions`, `plan --check-permissions`, the pre-apply check
(08 step 4b), runtime `Forbidden` enrichment, `bdz permissions policy` /
`check`, the `[permissions]` section: [§ M7.3 as built](#m73-as-built).
M7.4 built in buldoz-aws (derivation, render, check): [§ M7.4 as built](#m74-as-built).
M7.5 not started.

Terraform's pain point: nothing tells you which permissions a plan needs, so
people run it as administrator. Buldoz already knows most of the answer —
the registry lists the provider calls per operation and per composite step
([02](02-registry.md#type-entry) `api_calls`), the plan says exactly which
operations will run ([08](08-plan.md#actions)), credentials are separate per
phase ([10](10-credentials.md)) and every owned object carries ownership
markers ([03](03-state.md#ownership-markers)). This doc turns that into a
**cloud-neutral** feature of the engine: a permission requirement model, an
optional backend capability through which each provider contributes what it
can (native action names, resources, conditions, documents, checks), and a
CLI that shows, renders and checks them.

## Goals

1. For a stack, list **every permission its types may need**, per phase,
   without credentials and without any cloud call (CI can generate the roles
   before the first run).
2. For a plan file, list **exactly the permissions the planned actions
   need**, per phase, plus the ones a crash or lost response may need
   (`contingent`, below).
3. Render requirements as the provider's **native documents** (an AWS IAM
   policy, a GCP custom role and bindings, an Azure role definition and
   assignments), narrowed to known resources and to the stack's ownership
   markers wherever the provider says the cloud can enforce it.
4. **Check an identity before apply**: fail before the first change, naming
   the missing permission, the resource and the address/operation that needs
   it; show the gaps in the plan output.
5. Read-only phases (`resolve`, `observe`) stay read-only by construction:
   their requirements never contain a write.
6. The engine stays cloud-neutral: action strings, resource names and
   condition keys are **opaque, provider-native strings** to it. Providers
   without the capability degrade to what the registry knows, or to an
   explicit "unknown".

## Non-goals

- Granting anything. Buldoz never creates or attaches the documents it
  renders (a stack may, like any resource: the test-infra example below).
- Proving least privilege. The output is what Buldoz's own calls need; it is
  only as exact as the provider's knowledge. Conformance tests check
  sufficiency and tightness against the fake; real providers check
  sufficiency nightly.
- Evaluating organisation guardrails (SCPs, Azure Policy, GCP org policies)
  beyond what the cloud's own checking API reports.
- Permissions for what the deployed resources do at runtime (a Lambda
  function's own role): that is the program's business, written as
  resources.
- Deny statements and escalation guards. Requirements are allows; guards
  (no boundary removal, no sharing) stay hand-written, rendered next to the
  generated document if the user wants (§ AWS, test-infra example). One
  narrow exception is offered as a render option: protecting the marker
  keys (§ Ownership conditions).

## User stories

| # | As | I run | I get |
|---|---|---|---|
| US-1 | platform engineer creating CI roles | `bdz permissions policy -s prod --phase observe` and `--phase apply` | two native documents for the PR job (read-only) and the deploy job, from the program and its state, no credentials needed |
| US-2 | reviewer of a PR | `bdz plan --out p.bdz-plan --check-permissions` | the plan, plus a "Permissions" section: what the plan's apply needs, and which of it the deploy role lacks |
| US-3 | deploy job | `bdz apply p.bdz-plan` | with `permissions.check = "enforce"`, an abort before the first cloud call: `sqs:TagQueue on arn:aws:sqs:…:orders-k3x9q2a denied for role/buldoz-apply — jobs/queue (create: CreateQueue sends tags)` |
| US-4 | security reviewer | `bdz permissions policy --plan p.bdz-plan --format native` | the document scoped to this change only (a one-off break-glass role) |
| US-5 | anyone reading a failure | a `Forbidden` during apply | the error names the requirement that failed and why it was needed, not only the cloud's message |
| US-6 | user of a plain Terraform provider | `bdz permissions show` | the AWS part listed, and `unknown for backend tfrandom (no permissions data)` for the rest |

## Vocabulary

| Term | Meaning |
|---|---|
| requirement | One permission one phase's identity needs: `{phase, backend, action, resource, conditions, why}` (§ Model). |
| action | Provider-native permission string: `sqs:CreateQueue`, `compute.networks.create`, `Microsoft.Network/virtualNetworks/write`. Opaque to the engine. |
| resource selector | What the action is authorized against: `exact`, `pattern` or `any`. |
| condition | A restriction the cloud evaluates at call time: ownership tags on the request or on the resource, or a provider-native key. |
| query | What the engine asks a provider: one (type, operation) with the values it knows. |
| contingent | Needed only if something goes wrong (lost response, crash, `recover`). |
| coverage | Per backend, where the requirements came from: `provider`, `registry`, `overlay` or `none`. |
| document | A provider-native rendering (policy, role definition) of a set of requirements. |

## Model

### Requirement

```jsonc
{
  "phase": "apply",                       // 10 § Phases: resolve | observe | secrets | apply | state_read | state_write
  "backend": "aws.paris",                 // backend instance (IR); "store" for the engine's store (§ Engine requirements)
  "kind": "aws",                          // provider kind that understands the strings below
  "action": "sqs:CreateQueue",            // provider-native, opaque
  "resource": { "pattern": "arn:aws:sqs:eu-west-3:123456789012:orders-*" },
                                          // one of {"exact": s} | {"pattern": s} | {"any": true}
  "conditions": [                         // ANDed; values inside one condition are ORed
    { "kind": "request_tag", "key": "buldoz:stack", "values": ["prod"] },
    { "kind": "request_tag", "key": "buldoz:managed-by", "values": ["k3x9…"] }
  ],
  "certainty": "always",                  // always | conditional (depends on a value) | possible (provider cannot tell)
  "contingent": false,
  "labels": ["write"],                    // provider classification: list | read | write | tagging | permission_management
  "source": "provider",                   // provider | registry | overlay | engine
  "why": [
    { "type": "aws:AWS::SQS::Queue", "address": "jobs/queue", "operation": "create",
      "action_id": "a3", "note": "CreateQueue (tags in the request)" }
  ]
}
```

- **`action`, `resource` strings and condition `key`s are opaque.** The engine
  compares them byte for byte (dedup) and matches patterns with the neutral
  grammar below; it never parses an ARN or a permission name.
- **Pattern grammar** (neutral): `*` matches any run of characters, nothing
  else is special. A provider renders it in its own syntax (AWS `*`, GCP
  `resource.name.startsWith()` or an `extract`, Azure a broader scope) and
  says when it cannot (§ Render).
- **Condition kinds**:

  | Kind | Meaning | Fields |
  |---|---|---|
  | `request_tag` | The request carries this tag (create with tags, tag calls) | `key`, `values` |
  | `resource_tag` | The existing resource carries this tag | `key`, `values`, `op: equals \| absent` |
  | `request_tag_keys` | The tag keys the request sets or removes are within / outside a set | `keys`, `op: subset \| disjoint` |
  | `native` | Anything else, verbatim: `aws:RequestedRegion`, `iam:PassedToService`, `ec2:CreateAction`, a CEL expression | `key`, `operator`, `values` |

  Tag keys and values are the **encoded** marker keys and values of the
  backend instance's codec ([03 § Ownership codec](03-state.md#ownership-codec-per-backend)).
- **`why`** keeps provenance through aggregation: every requirement says
  which type, address (when known), operation and plan action (plan mode)
  needed it. `operation` uses the registry's operation keys
  ([02](02-registry.md#type-entry) `api_calls`) plus the engine's: `create`,
  `read`, `observe:<selector>`, `update:<step>`, `delete`, `delete:<step>`,
  `tag`, `untag`, `import`, `identify:recover`, `poll`, `lookup:<fn>`,
  `get_secret`, `put_secret`, `secret_meta`, `wrap_key`, `unwrap_key`,
  `owned_types`, `events`.

### Operations and phases

Each engine operation runs under one phase's identity
([10 § Phases](10-credentials.md#phases)); the requirement inherits it.
Reads made **inside** an `apply` call (read-back after a write, settle
waits, `returns_existing` reads, a hook's lookups) are the `apply` phase's.

| Engine operation | Phase | Requirement source (operation keys) |
|---|---|---|
| plan refresh, apply step 5 re-observation, `bdz refresh` | `observe` | `observe:by_owner` / `observe:by_ids` / `observe:children_of` / `observe:by_natural_key` (only the selectors the type and refresh mode use) |
| `identify(recover)`, `unowned_since`, `owned_types`, `rebuild` | `observe` | `identify:recover` (contingent in apply runs), `observe:unowned_since`, `owned_types` |
| `apply` create / update step / delete / delete step | `apply` | `create`, `update:<step>`, `delete`, `delete:<step>`, plus the reads inside them |
| tag rewrite (move, adopt, release, a `tags` step) | `apply` | `tag`, `untag` (or `update:tags` for composites) |
| `poll` | `apply` | `poll` |
| change feed (`refresh auto`, [05 § events](05-backend.md)) | `observe` | `events` (M7.3) |
| the pre-apply check (§ Pre-apply check) | `check_with` (default `observe`) | `check_permissions` (M7.3) |
| `import` (adopt) | `apply` | `import` |
| `put_secret` (sinks) | `apply` | `put_secret` |
| `GetSecret`, `WrapKey`, `UnwrapKey` | `secrets` | `get_secret`, `wrap_key`, `unwrap_key` (with the encryption context) |
| synth lookups, inventory | `resolve` | `lookup:<fn>` from the lock file entries ([06](06-synth-rpc.md)) |
| store reads / writes | `state_read` / `state_write` | the store implementation (§ Engine requirements) |

**Rule — read-only phases**: a provider MUST NOT return a requirement
labelled `write`, `tagging` or `permission_management` for `resolve` or
`observe`; the engine refuses such an answer (`permissions.phase_violation`)
rather than render it (PM-07).

### Where requirements come from

Per backend, the best available source wins, per type:

| Level | Source | What it gives | Coverage |
|---|---|---|---|
| 3 | provider capability `permissions` (§ Backend contract) | native actions incl. dependent ones, resources narrowed, conditions, certainty, labels | `provider` |
| 2 | plain-provider overlay `permissions` section ([05 § Plain-provider overlay](05-backend.md#plain-provider-overlay)) | per type × operation: actions, optional resource template | `overlay` |
| 1 | registry `api_calls` | per operation: actions, every resource `any`, no conditions, `certainty: possible` | `registry` |
| 0 | nothing | the type is listed as unknown | `none` |

Rendering and checking need level 3 (the provider's `render` / `check`);
at levels 1–2 the engine emits its neutral JSON only, and `check` answers
`unknown` for every requirement of that backend.

### Stack mode and plan mode

**Stack mode** (`bdz permissions … -s S`, no plan): synth (or the IR file),
the stack's state rows (for deletes of rows the program dropped, and the
deposed objects), the lock file (lookups) and the registry; no cloud call,
no credentials. For each type in the IR or the rows, every operation the
registry declares for it: `observe:*` for the selectors its refresh can use,
`read`, `create`, every `update:<step>`, `tag`/`untag`, `delete` and its
steps (an `optional` delete step such as `empty` only when some node opts
in), `import` when a node declares `adopt`, `identify:recover` and
`observe:unowned_since` (contingent), `poll` for its `lro` operations.
Queries carry the desired values the IR knows (refs unresolved:
`unknown`), so a provider still answers conditional actions it can decide
(a Lambda function with no `Layers` needs no `lambda:GetLayerVersion`).
Plus, per backend instance (M7.3, level 3 only: no registry entry
describes them): `events` where the provider serves a change feed (a
plan's `refresh auto` reads it), `check_permissions` where it serves
`check` and `permissions.check` is not `off`, `get_secret` per store ref
of the IR, `put_secret` per sink, and the store keys' `unwrap_key` (and
`wrap_key` when the stack has no data key yet) under a `kms:` KEK.

**Plan mode** (`--plan FILE`): what applying this artifact needs, from its
actions only ([08 § Actions](08-plan.md#actions)):

| Action kind | Operations queried (apply phase unless noted) |
|---|---|
| `create`, `replace.create` | `create`; composites: `create` plus each step whose covered paths are set in `after` (the `tags` step when not `tag_on_create`); `poll` if the type's create is `lro`; contingent: `identify:recover` (observe) |
| `update`, `revert` | `update:<step>` for each step in `steps`, or the update entries whose covered paths intersect the `diff` paths (non-composite types); `tag`/`untag` when tag paths differ |
| `resume` | the listed unfinished steps |
| `delete`, `replace.delete` | `delete` and each non-optional delete step (an optional one only when the node opts in); `poll` if `lro` |
| `adopt` | `import`, then `tag` (markers); ◆ **(proposal, #40)** plus the type's update operations (composites: its update steps) when the adopt's `diff` has a path beyond the tags: the update changes the object found |
| `move` | `tag` and `untag` on the object, with the source stack's markers on the resource and the destination's in the request |
| `release` | `untag` of the marker keys |
| `record`, `await_move` | none |
| every type the artifact embeds (its actions' types, its rows' types, collection children) | the apply's step 5 re-observation (observe phase): `observe:by_owner` (where the type's refresh lists by owner) and `observe:by_ids`, plus `observe:children_of` for collection children; a type no action names is asked of every backend of its kind (M7.2) |
| plan with `preconditions.secrets` | `get_secret` per ref the run reads (secrets phase); `unwrap_key` for the store's HMAC key and the stack's data keys under a `kms:` KEK, `wrap_key` when the stack has no data key yet (secrets phase, M7.3) |
| `create` / `replace.create` of a node with sinks | `put_secret` per sink (apply phase, M7.3) |
| a backend whose provider serves `check`, with `permissions.check` not `off` | `check_permissions` (the pre-apply check itself, `check_with` phase, M7.3) |

Plus the store's `state_read`/`state_write` requirements for the stack's
prefix. Values: the action's `after` (plan values; secrets as HMACs, never
resolved for this), the row's identifier when known, the encoded ownership
tags.

### Narrowing resources

The provider builds the selector from what the plan knows; the engine only
passes values and merges:

- **exact** when the object's identity is known at plan: `assigned: derived`
  identities and `derive`d ARNs ([02 § Identity](02-registry.md#identity)),
  rows with an identifier (update, delete), autonames in plan mode (the
  generation is known, so the name is: [12 § A5](12-frontend.md#a5-autonaming)).
- **pattern** when part of it is unknown: a provider-assigned identifier
  (`arn:aws:ec2:eu-west-3:123456789012:vpc/*`), an autoname in stack mode
  (`<prefix><sep>*`: the suffix changes with the generation), a ref to an
  object created in the same plan.
- **any** when the cloud authorizes the action on no resource at all (most
  `List*`/`Describe*` on AWS, `CreateKey`), or the provider cannot tell.

The **authorization resource is not always the Buldoz object**: an
`AWS::EC2::SecurityGroupIngress` rule is authorized against its security
group, `iam:PassRole` against the passed role, a Lambda function with
environment variables makes Lambda use the caller's rights on a KMS key. The
provider names the resource the cloud checks; `why` still names the object.

### Ownership conditions

Ownership markers ([03](03-state.md#ownership-markers)) become conditions
**only when the provider says the cloud evaluates them for that action**
(query answer); the engine never invents one. With `scope_tags` on (default
in documents, § CLI), the provider adds, per operation:

| Operation | Condition | Notes |
|---|---|---|
| `create`, type `tag_on_create` | `request_tag` managed-by = store id **and** stack = S | the create request carries the markers ([05 § apply](05-backend.md#applyrequest--done--pending--error)) |
| `create`, create-then-tag type | none on the create (resource narrowed only); `request_tag` on the following `tag` call, plus the provider's "only during create" key when it has one (AWS EC2 `ec2:CreateAction`) | ◆ the tag call alone also lets the identity tag a foreign untagged object as its own (a takeover the markers would then hide): see open question 3 |
| `update:*`, `delete*`, `tag`, `untag`, `poll`, apply-phase reads of an owned object | `resource_tag` managed-by = store id and stack = S | |
| `move` (tag rewrite between stacks) | `resource_tag` stack = source **and** `request_tag` stack = destination | two stacks' rights in one identity, by design ([14](14-stack-moves.md)) |
| `release` | `resource_tag` as above; `request_tag_keys` subset of the marker keys | |
| `import` (adopt) | none: the object is not ours yet | the import read and the first marker write (`tag` with `resource_tag` absent) are unscoped, narrowed to the adopted identifier (exact, known from `adopt`); note "adoption" |
| `observe:*` (lists), `identify:recover`, `owned_types` | **never** | a list reads every object of the type to find the owned ones, and one denied read makes it incomplete: `--strict` refuses and `rebuild` misses the type (buldoz-aws, night of 12-15). Lists and the reads they make on every object are `any` (or type-wide patterns) |
| tagless types (`parent_exclusive`, `natural_key` without tags, `state_only`, `marker`) | the parent's `resource_tag` when the provider says the action is authorized on the parent (SG ingress on its SG), else none | |

- The `address` marker is never a condition: it is per object and would
  defeat aggregation; store id + stack is the ownership boundary.
- Marker values are encoded with the instance's codec, which `WhoAmI`
  returns ([03](03-state.md#ownership-codec-per-backend)). Offline
  (`permissions show/policy` without credentials) the engine uses the
  provider's `Describe` default codec and says so in the output; a codec
  that differs per account is then a known gap (`codec: default`).
- **Marker guard** (render option `guard_markers`, default on with
  `scope_tags`): the provider adds what its document language allows to stop
  the identity from removing or rewriting marker keys outside `release` and
  `move` (AWS: a `Deny` on the untag/tag actions whose `aws:TagKeys` hit the
  marker keys unless the stack is the request's). Without it, tag
  conditions prove little: whoever can untag can step out of the scope.

### Aggregation, deduplication, minimisation

Applied by the engine, in this order, before display or rendering; all
deterministic (same inputs → byte-identical output):

1. **Dedup**: requirements equal on `(backend, phase, action, resource,
   conditions)` (conditions compared as a canonical set: each condition's
   `values` sorted, conditions sorted by JCS) merge into one; `why` lists are
   concatenated and sorted; `certainty` takes the strongest (`always` >
   `conditional` > `possible`); `contingent` is true only if every merged
   one was; `labels` are unioned.
2. **Subsumption**: within one `(backend, phase, action)`, a requirement is
   dropped (its `why` moved to the survivor) when another one has a selector
   that covers it (`any` covers all; a pattern covers an exact or narrower
   pattern it matches) **and** a condition set that is a subset of its own
   (fewer conditions = broader). Never the other way round.
3. **No action wildcards**: the engine never turns `sqs:GetQueueAttributes`
   into `sqs:Get*`. A provider MAY compact at render time when the user asks
   (`--compact`), and reports every widening.
4. **No cross-phase merge**: requirements of different phases stay apart; a
   multi-phase request (`--phase observe,apply`) renders one document per
   phase unless `--merge-phases` (one identity for several phases, the local
   default of [10](10-credentials.md#principles)).
5. **No cross-backend merge** in the neutral form; a provider MAY put the
   requirements of several of its instances in one document set (same
   account) when asked (`group_by: account`).
6. **Order**: by `(backend, phase, action, resource, conditions)` in JCS
   order; `why` entries by `(address, operation, action_id)`.
7. **Contingent** requirements are kept and marked; `--exclude-contingent`
   drops them (the minimal set for a run nothing goes wrong in).

### Engine requirements

Some requirements come from the engine itself, not from a provider type:

- **State store** ([04](04-state-store.md)): the S3 store emits `state_read`
  (`s3:GetObject`, `s3:ListBucket` on its bucket/prefix) and `state_write`
  (`s3:PutObject` on the prefix, conditional writes) requirements, `kind:
  aws`, `source: engine`. They render through any `aws` provider of the
  project when there is one, else as neutral JSON. SQLite: none.
- **KEKs** ([15](15-secrets.md#keys)): `unwrap_key` / `wrap_key` queries go
  to the provider serving the KEK scheme, with the encryption context, so
  per-stack decrypt rights (`kms:EncryptionContext:stack`, SC-10) appear as
  conditions.

## Backend contract extension

One optional capability, advertised in `Describe`; three RPCs. None is
required: a provider may serve `Permissions` only (the engine renders
neutral JSON), or all three.

### `describe` addition

```yaml
capabilities:
  permissions:
    requirements: true               # Permissions RPC served
    render_formats: [aws-iam-policy] # RenderPermissionDocuments formats; empty = none
    check: true                      # CheckPermissions RPC served
    condition_kinds: [request_tag, resource_tag, request_tag_keys, native]
```

### `permissions(queries) → answers`

Pure: **no cloud call, no credentials**. Inputs per query: `query_id`,
`type`, `operation`, `step`, the phase it runs under, the plan action kind
(plan mode), `desired` (plan values, unknowns marked, secrets as HMACs),
`identifier` when known, the encoded ownership tags, extras for the
non-type operations (`lookup` function and args, secret URI, key URI and
encryption context). `BackendConfig` gives partition/account/region etc.
for resource names.

Answer per query: requirements (without `why`, which the engine fills from
the query), or `unsupported` (the provider has no data for that type or
operation: the engine falls back to level 1 for it), or an error.
Requirements the provider cannot decide from unknown values come back with
`certainty: conditional` and a `note` naming the value
(`"when Environment is set"`).

### `render(requirements, options) → documents`

Pure. The provider turns a set of (already aggregated) requirements of its
kind into native documents. Options: `format` (one of
`render_formats`), `name_prefix`, `scope_tags` (keep or drop ownership
conditions), `guard_markers`, `compact`, `max_document_size` (override),
`group_by`. Output: documents `{name, media_type, content, requirement
indexes}` — every input requirement is covered by at least one document,
or listed in `not_rendered` with a reason (a condition the document
language cannot express is never silently dropped: either the requirement
is rendered without it and reported `widened`, or not rendered) — plus
warnings (`widened`, `split`, `compacted`).

### `check(principal, requirements) → results`

Not pure: calls the cloud's checking API under the credentials of the
request's phase (default `observe`, § Pre-apply check). `principal` is the
identity to evaluate (the apply phase's), as the provider names it (an IAM
role ARN). Result per requirement: `allowed | denied | unknown`, with
`reason`, `denied_by` (`identity | boundary | organization |
resource_policy | explicit_deny | not_granted`), the native statement that
matched when known, and `missing_context` (condition keys the checker could
not evaluate). `unknown` is never treated as `allowed`.

### Proto diff (`proto/buldoz/v1/extension.proto`)

Additive within `buldoz.v1` (the file's rule). Not applied yet: the
`.proto` changes with M7.2.

```diff
 service Extension {
   …
   rpc OwnedTypes(OwnedTypesRequest) returns (OwnedTypesResponse);
+
+  // 18 § Backend contract (proposal, M7). Served only when
+  // Capabilities.permissions says so. Permissions and
+  // RenderPermissionDocuments are pure (no cloud call, no credentials: phase
+  // UNSPECIFIED); CheckPermissions calls the cloud under `phase`.
+  rpc Permissions(PermissionsRequest) returns (PermissionsResponse);
+  rpc RenderPermissionDocuments(RenderPermissionDocumentsRequest) returns (RenderPermissionDocumentsResponse);
+  rpc CheckPermissions(CheckPermissionsRequest) returns (CheckPermissionsResponse);
 }

 message Capabilities {
   …
   bool owned_types = 7;
+  // 18 (proposal, M7). Absent: no permissions data from this provider (the
+  // engine falls back to the registry's api_calls).
+  PermissionsCapability permissions = 8;
 }
+
+message PermissionsCapability {
+  bool requirements = 1;                 // Permissions served
+  repeated string render_formats = 2;    // e.g. "aws-iam-policy", "gcp-custom-role", "azure-role-definition"
+  bool check = 3;                        // CheckPermissions served
+  repeated ConditionKind condition_kinds = 4;
+}
+
+// ───────────────────────────── Permissions (18) ─────────────────────────────
+
+enum ConditionKind {
+  CONDITION_KIND_UNSPECIFIED = 0;
+  REQUEST_TAG = 1;
+  RESOURCE_TAG = 2;
+  REQUEST_TAG_KEYS = 3;
+  NATIVE = 4;
+}
+
+message PermissionCondition {
+  ConditionKind kind = 1;
+  string key = 2;                 // encoded tag key (tag kinds) or native condition key
+  repeated string values = 3;     // ORed
+  string operator = 4;            // tag kinds: "equals" | "absent" | "subset" | "disjoint"; NATIVE: provider operator
+}
+
+message ResourceSelector {
+  oneof selector {
+    string exact = 1;
+    string pattern = 2;           // neutral grammar: `*` = any run of characters
+    bool any = 3;
+  }
+}
+
+message PermissionRequirement {
+  Phase phase = 1;
+  string action = 2;              // provider-native, opaque to the engine
+  ResourceSelector resource = 3;
+  repeated PermissionCondition conditions = 4;   // ANDed
+  enum Certainty { CERTAINTY_UNSPECIFIED = 0; ALWAYS = 1; CONDITIONAL = 2; POSSIBLE = 3; }
+  Certainty certainty = 5;
+  bool contingent = 6;
+  repeated string labels = 7;     // "list" | "read" | "write" | "tagging" | "permission_management"
+  string note = 8;                // why, in the provider's words ("CreateQueue sends tags")
+}
+
+message PermissionQuery {
+  uint32 query_id = 1;            // echoed; unique within the request
+  Phase phase = 2;                // the phase the operation runs under (18 § Operations and phases)
+  string type = 3;                // registry type; empty for non-type operations
+  string operation = 4;           // "create" | "update:<step>" | "observe:by_owner" | "get_secret" | …
+  string action_kind = 5;         // plan mode: 08 action kind ("create", "move"…); empty in stack mode
+  JsonValue desired = 6;          // plan values (unknown markers, HMACs for secrets), or IR values
+  JsonValue identifier = 7;       // when known
+  map<string, string> ownership_tags = 8;        // encoded markers of the stack (move: the destination's)
+  map<string, string> source_ownership_tags = 9; // move: the source stack's markers
+  string uri = 10;                // get_secret / put_secret / secret_meta / wrap_key / unwrap_key
+  map<string, string> context = 11;              // wrap_key / unwrap_key encryption context
+  string lookup = 12;             // lookup:<fn>: the function; args in `desired`
+}
+
+message PermissionsRequest {
+  BackendConfig backend = 1;
+  repeated PermissionQuery queries = 2;
+}
+
+message PermissionsResponse {
+  message Answer {
+    uint32 query_id = 1;
+    repeated PermissionRequirement requirements = 2;
+    bool unsupported = 3;         // no data for this (type, operation): the engine falls back (18 § Where requirements come from)
+    Error error = 4;
+  }
+  repeated Answer answers = 1;
+}
+
+message RenderPermissionDocumentsRequest {
+  BackendConfig backend = 1;
+  repeated PermissionRequirement requirements = 2;  // aggregated by the engine (18 § Aggregation)
+  string format = 3;              // one of PermissionsCapability.render_formats
+  string name_prefix = 4;
+  bool scope_tags = 5;
+  bool guard_markers = 6;
+  bool compact = 7;
+  uint32 max_document_size = 8;   // 0 = the cloud's limit
+  map<string, string> options = 9;               // provider-specific (documented by the provider)
+}
+
+message PermissionDocument {
+  string name = 1;                // e.g. "buldoz-prod-apply-1"
+  string media_type = 2;          // e.g. "application/vnd.aws.iam-policy+json"
+  bytes content = 3;
+  repeated uint32 requirement_indexes = 4;       // indexes into the request's requirements
+}
+
+message RenderPermissionDocumentsResponse {
+  repeated PermissionDocument documents = 1;
+  message NotRendered { uint32 requirement_index = 1; string reason = 2; }
+  repeated NotRendered not_rendered = 2;
+  message Warning { string code = 1; string message = 2; repeated uint32 requirement_indexes = 3; }
+  repeated Warning warnings = 3;  // "widened" | "split" | "compacted"
+  Error error = 4;
+}
+
+message CheckPermissionsRequest {
+  Phase phase = 1;                // credentials that RUN the check (default PHASE_OBSERVE)
+  BackendConfig backend = 2;
+  string principal = 3;           // identity evaluated, provider-native (WhoAmI principal or configured)
+  repeated PermissionRequirement requirements = 4;
+}
+
+message CheckPermissionsResponse {
+  message Result {
+    uint32 requirement_index = 1;
+    enum Decision { DECISION_UNSPECIFIED = 0; ALLOWED = 1; DENIED = 2; UNKNOWN = 3; }
+    Decision decision = 2;
+    enum DeniedBy {
+      DENIED_BY_UNSPECIFIED = 0; NOT_GRANTED = 1; EXPLICIT_DENY = 2; BOUNDARY = 3;
+      ORGANIZATION = 4; RESOURCE_POLICY = 5;
+    }
+    DeniedBy denied_by = 3;
+    string reason = 4;
+    string matched = 5;           // native statement id / role / binding, when known
+    repeated string missing_context = 6;
+  }
+  string evaluated_principal = 1; // what the provider actually evaluated (a session ARN mapped to its role)
+  repeated Result results = 2;
+  Error error = 3;                // the check could not run at all: every requirement is UNKNOWN
+}
```

### Providers without the capability

- **Buldoz providers without it**: level 1 from the registry's `api_calls`
  (`any` resources, no conditions, `certainty: possible`); `check` answers
  `unknown for backend X (provider has no permission check)`.
- **Plain Terraform providers** ([05](05-backend.md#plain-provider-overlay)):
  their schemas carry nothing about permissions. The plain overlay MAY add
  `permissions: {<type>: {<operation>: {actions: […], resource?: "<template>"}}}`
  (level 2). Without it the backend's types are listed as `unknown` with
  coverage `none`; nothing else changes (the plan and apply work as before).
  ◆ (M7.1) `<type>` is the registry type; `<operation>` an `api_calls` key
  (`observe`, `read`, `create`, `update:<s>`, `delete`, `delete:<s>`) or an
  engine operation name (`observe:by_owner`, `tag`…), looked up first; the
  template fills `{config.<key>}` from the backend instance and
  `{<Property>}` from the values the plan or the IR knows, `*` for anything
  unknown (then the selector is a `pattern`, else `exact`; `{…}` alone or
  `*` = `any`); list operations fill the config only (never narrowed by an
  object). A plain provider's registry `api_calls` are **not** used: they
  describe a Buldoz provider's calls, not the Terraform provider's.
- **◆ Later — recorded calls**: run the plan's apply against an emulator
  (Floci for AWS) with the provider's call log on, and turn the calls
  actually made into requirements (the iamlive approach). Useful for plain
  providers and for checking a provider's own derivation; not exact (an
  emulator skips calls the cloud makes, and authorizes nothing).

## Plan and apply integration

### In the plan artifact

A plan made with a provider serving `Permissions` **and asked for it**
(owner default 12-19, speed first: `permissions.check` not `off`,
`permissions.record = true`, `--permissions-check warn|enforce` on `bdz
apply`, or `plan --check-permissions`; a plain plan computes nothing)
carries a top-level `permissions` field ([08 § Artifact](08-plan.md#artifact); additive within
`plan_version` 1, optional in [plan.schema.json](plan.schema.json) since
M7.3):

```jsonc
"permissions": {
  "requirements": [ … ],                  // plan mode, aggregated, all phases the apply run uses
  "coverage": { "aws.paris": { "level": "provider", "codec": "instance" },
                "tfrandom": { "level": "none", "unknown_types": ["tfrandom:random_id"] } }
}
```

- It is covered by `plan_hash`: a reviewer approves the permissions with
  the change. It depends only on the plan's inputs (provider binaries are
  pinned in `inputs.providers`), never on an identity, so changing who
  applies never changes the hash (as CR-07).
- **Check results are never in the artifact** (they depend on the identity
  and the moment): they go to the plan output, the `plan` event and the run
  record.

### `bdz plan --check-permissions`

After planning, the engine checks the artifact's `apply`-phase (and
`observe`, `secrets`) requirements against the **principals that will run
the apply**, not the plan job's own identity:
`permissions.principals.<backend>.<phase>` if set, else the `role_arn` of
`credentials.<backend>.<phase>` when its source is `assume_role`
([10 § Configuration](10-credentials.md#configuration)), else the phase's
`WhoAmI` principal when those credentials are available, else `unknown`.
The check itself runs with `permissions.check_with` credentials (default
`observe`), so a read-only PR job can do it.

Output: a "Permissions" section (§ CLI). A denied, non-contingent
requirement is a **strict finding** (`permission_denied` in
`summary.strict_findings`, exit 3 under `--strict`); without `--strict` it
is a warning.

### Pre-apply check

**◆ Inserted between steps 4 and 5 of [08 § Apply](08-plan.md#apply)**
(after the row check: cheapest failures first; before any cloud mutation):

4b. With `permissions.check` = `warn` or `enforce` (owner default 12-19:
`off` when nothing is configured — a plain `bdz apply` makes no check
call) and a provider serving `check`: check the artifact's requirements (recomputed by the engine for
`bdz apply` without a file) against the principals of this run's phases
(their `WhoAmI` principals, already known from step 3's identity check).

| Result | `warn` | `enforce` |
|---|---|---|
| all allowed | proceed | proceed |
| a non-contingent requirement `denied` | warning event, proceed | **abort before the first cloud call**: `apply.permissions_denied`, exit 1, `summary.aborted: permissions`; like a stale plan, the run does not count as applied (the same file can be applied once fixed) |
| a contingent requirement `denied` | warning | warning (recover may need it; never blocks) |
| `unknown` | warning | warning, or abort when `permissions.unknown = "fail"` |

The message names everything needed to fix it:

```
error[apply.permissions_denied]: the apply identity lacks 1 permission this plan needs
  arn:aws:iam::123456789012:role/buldoz-apply (phase apply, backend aws.paris)
  sqs:TagQueue on arn:aws:sqs:eu-west-3:123456789012:orders-k3x9q2a
      when aws:RequestTag/buldoz:stack = prod
      needed by jobs/queue (create, action a3): CreateQueue sends tags
      not granted by any statement (implicit deny)
  nothing was changed; fix the role or apply with --permissions-check warn
```

- Checking APIs simulate; they can be wrong both ways (§ AWS: session
  policies, resource-control policies). `enforce` is therefore opt-in
  (owner default 12-19: `off` unless configured, open question 1), and
  `--permissions-check off|warn|enforce` overrides the setting for one run.
- **Runtime `Forbidden` enrichment**: whether or not a check ran, a
  `Forbidden` error ([05 § Error taxonomy](05-backend.md#error-taxonomy))
  on an action whose plan has requirements is reported with the
  requirements of that (address, operation): `Forbidden: … (needed:
  sqs:TagQueue on … — jobs/queue create)`. No extra call.

## CLI

Neutral names everywhere (the word `policy` alone is taken by drift and
reconciler gates, [09](09-drift.md), [17](17-reconciler.md#policy)):

| Command | Does |
|---|---|
| `bdz permissions show [--plan FILE \| --ir FILE] [--phase P[,P…]] [--backend B…] [--target p…] [--scope-tags\|--no-scope-tags] [--exclude-contingent] [--format text\|json]` | The neutral requirement list (stack mode, or plan mode with `--plan`), aggregated, with coverage per backend. `--ir FILE`: stack mode from a synthesized IR (`bdz synth --out`), the program not run. No credentials, no cloud call (the store is read when it exists: `state_read`; one that does not exist yet means no rows, M7.2). |
| `bdz permissions policy [--plan FILE] [--phase …] [--backend B…] [--format native\|json] [--out DIR] [--scope-tags\|--no-scope-tags] [--no-guard-markers] [--compact] [--merge-phases]` | Provider-native document(s) per (backend, phase): `native` through the provider's render, `json` = the neutral list. Backends without render: neutral JSON, said on stderr. `--out DIR` writes one file per document (`<backend>.<phase>.<n>.json`) plus `index.json` (requirement → document). |
| `bdz permissions check [--plan FILE] [--phase …] [--principal B=ID…] [--format text\|json] [--fail-on-unknown]` | Check requirements against principals (defaults as in § `plan --check-permissions`). Exit 0 nothing denied, 3 something denied (a finding, as `--strict`), 1 error; `--fail-on-unknown` makes `unknown` a finding. |
| `bdz plan … --check-permissions` | § above. |
| `bdz apply … --permissions-check off\|warn\|enforce` | Overrides `permissions.check` for this run. |

Configuration (`buldoz.toml`, environment overlays as usual,
[13](13-cli-config.md#buldoztoml)):

```toml
[permissions]
check = "off"                  # off (default) | warn | enforce — the apply pre-check
record = false                 # true: plans carry `permissions` without a check
unknown = "warn"               # warn | fail
check_with = "observe"         # phase whose credentials run checks
scope_tags = true              # ownership conditions in documents
guard_markers = true
include_contingent = true

[permissions.principals."aws.paris"]       # who will run each phase; default: the credentials' role_arn
apply = "arn:aws:iam::123456789012:role/buldoz-apply"

[permissions.render.aws]                   # provider options, passed through
name_prefix = "buldoz-prod"
```

Output examples:

```
$ bdz permissions show -s prod --phase apply
Permissions for stack prod (stack mode, codec: instance)
backend aws.paris (aws, coverage: provider) — phase apply
  sqs:CreateQueue        arn:aws:sqs:eu-west-3:123456789012:orders-*      request tag buldoz:stack=prod, buldoz:managed-by=k3x9…   jobs/queue create
  sqs:TagQueue           arn:aws:sqs:eu-west-3:123456789012:orders-*      request tag (same)                                       jobs/queue create, tag
  sqs:SetQueueAttributes arn:aws:sqs:eu-west-3:123456789012:orders-*      resource tag buldoz:stack=prod, …                        jobs/queue update:attributes
  iam:PassRole           arn:aws:iam::123456789012:role/app/handler-*     iam:PassedToService=lambda.amazonaws.com                 fn/handler create, update  [permission_management]
  kms:CreateGrant        arn:aws:kms:eu-west-3:123456789012:key/*         kms:ViaService=lambda.eu-west-3.amazonaws.com            fn/handler create (when Environment is set)  [conditional]
  …
backend tfrandom (tfrandom, coverage: none)
  unknown: tfrandom:random_id (create, delete) — no permissions data for this provider
41 requirements (3 contingent, 2 conditional), 1 backend unknown
```

```
$ bdz plan --out p.bdz-plan --check-permissions
…
Plan: 2 to create, 1 to update.

Permissions (apply as arn:aws:iam::123456789012:role/buldoz-apply, checked with the observe role)
  allowed   17
  DENIED    sqs:TagQueue on arn:aws:sqs:eu-west-3:123456789012:orders-k3x9q2a   jobs/queue (create)   implicit deny
  unknown   kms:CreateGrant on arn:aws:kms:eu-west-3:123456789012:key/*         fn/handler (create)   missing context kms:ViaService
  contingent: 2 allowed
```

`--json` events: `permissions.requirements` (show/policy), `permissions.check`
(`{principal, results: [{requirement, decision, denied_by, reason}]}`), and
on `plan`/`apply` the same `permissions.check` event before the summary.

## AWS realization (normative for buldoz-aws)

### Sources

**AWS Service Authorization Reference, machine-readable** (verified
2026-12-18): `https://servicereference.us-east-1.amazonaws.com/` returns a
JSON array of 477 services `{service, serviceName, url, modified}`; each
`url` (`…/v1/<service>/<service>.json`) is a document with `Version`
(`v1.5`), `Name` (the IAM service prefix), `ServiceName`, and:

| Field | Content | Used for |
|---|---|---|
| `Actions[]` | `Name`, `ActionConditionKeys` (e.g. `sqs:CreateQueue`: `aws:RequestTag/${TagKey}`, `aws:TagKeys`), `Resources[]` (resource type names; EC2 also puts per-resource `ConditionKeys` here), `Annotations.Properties` (`IsList`, `IsWrite`, `IsPermissionManagement`, `IsTaggingOnly`, sometimes `IsDataPlane`) | action names, which condition keys an action takes, `labels` |
| `Resources[]` | `Name`, `ARNFormats` (`arn:${Partition}:sqs:${Region}:${Account}:${QueueName}`), `ConditionKeys` (`aws:ResourceTag/${TagKey}` for `queue`, `role`, `key`, `bucket`…) | resource selectors, `resource_tag` support |
| `ConditionKeys[]` | `Name`, `Types` | condition value types |
| `Operations[]` | `Name` (API operation), `AuthorizedActions[]` (`{Service, Name, Context?}`), `SDK[]` (`{Name: boto3 client, Method, Package}`) | **operation → actions, incl. dependent ones** |

Checked examples (2026-12-18):

| Operation (boto3 client) | `AuthorizedActions` |
|---|---|
| `CreateQueue` (sqs) | `sqs:CreateQueue`, `sqs:TagQueue` |
| `HeadBucket` (s3) | `s3:ListBucket` (the mapping trap test-infra documents by hand) |
| `GetBucketEncryption` (s3) | `s3:GetEncryptionConfiguration` |
| `CreateBucket` (s3) | `s3:CreateBucket`, `s3:PutBucketAcl`, `s3:PutBucketObjectLockConfiguration`, `s3:PutBucketOwnershipControls`, `s3:PutBucketVersioning` |
| `CreateKey` (kms) | `kms:CreateKey`, `kms:PutKeyPolicy`, `kms:TagResource` |
| `CreateVpc` (ec2) | `ec2:CreateTags`, `ec2:CreateVpc` |
| `CreateRole` (iam) | `iam:CreateRole`, `iam:TagRole` |
| `CreateFunction` (lambda) | `lambda:CreateFunction`, `iam:PassRole`, `lambda:TagResource`, `lambda:GetLayerVersion`, `lambda:AssociateRuntimeAlias`, `lambda:AssociateRuntimeVersion`, `lambda:PassCapacityProvider` |
| `CreateResource` (cloudcontrol, in `cloudformation.json`) | `cloudformation:CreateResource`, `iam:PassRole` with `Context: {iam:PassedToService: [cloudformation.amazonaws.com]}` |

What the reference does **not** say, and the provider must:

1. **Which parameter triggers a dependent action.** `AuthorizedActions` is
   the union: `CreateBucket` lists `PutBucketAcl` (only with an ACL
   parameter), `CreateKey` lists `PutKeyPolicy` (only with `Policy`),
   `CreateFunction` lists `GetLayerVersion` (only with `Layers`). Including
   them all would grant `s3:PutBucketAcl`, which test-infra denies on
   purpose (`NoBucketExposure`).
2. **Calls a service makes with the caller's rights** that are not API
   operations of the caller: Lambda's `kms:CreateGrant` on `aws/lambda` for
   a function with environment variables (night of 12-18; absent from
   `CreateFunction`'s `AuthorizedActions`, present in the CloudFormation
   schema's `handlers.create.permissions`).
3. **Whether a listed condition key is enforced for every action** of a
   resource type. ◆ The reference lists `aws:ResourceTag/${TagKey}` per
   resource type; AWS documents exceptions per service. The nightly
   verifies the provider's tag conditions on real AWS (below).

**CloudFormation resource schemas** (`handlers.<create|read|update|delete|list>.permissions`,
already vendored in `registry/upstream/cloudformation/` and used by the
registry build for `api_calls`): what CloudFormation's handler needs. A
superset for our purposes (the Lambda create handler lists `ecr:*`,
`elasticfilesystem:*`, `s3:GetObject`…), but it names service-side calls
(2. above). Used as the cross-check below, and as the requirement source
for Cloud Control types.

### Derivation from mappings

Built at provider build time into a versioned artifact in the bundle
(`permissions.json` next to the registry, content-hashed), never fetched at
run time: `bdz permissions` works offline and the plan's provider pin fixes
the answer.

1. **Snapshot** the service reference files of the services the mappings
   use (`registry/upstream/service-reference/`, verbatim, `SOURCES.json`
   with URL, `modified`, SHA-256), refreshed by a script like the
   CloudFormation upstream.
2. **Walk each mapping** (buldoz-aws `native/mapping.schema.json`) and
   collect every call: `create.call` (+ its `wait.call`),
   `create.returns_existing` reads, `read.calls`, each `update[].call`,
   `unset`, `wait`, `settle` reads, `delete` and `delete_steps`, `tags.tag`
   / `untag` / `replace` / `clear`, `list.call` and the reads of
   `unreadable`, `lookup.call`. Each lands under its operation key
   (`create`, `update:<n>` …) and its phase (§ Operations and phases).
3. **Resolve** `(mapping.service, op)` → the reference document whose
   `Operations[]` has `Name == op` and an `SDK[]` entry with `Name ==
   mapping.service` and `Package == Boto3` (the SDK client name, not the
   file: Cloud Control's operations live in `cloudformation.json`). An
   unresolved call fails the provider build.
4. **Classify dependent actions**: the operation's own action (same name)
   is `always`; every other `AuthorizedActions` entry needs a mapping
   annotation, else the build fails:

   ```yaml
   create:
     call:
       op: CreateBucket
       …
       x-permissions:                       # proposal, mapping format addition
         s3:PutBucketAcl: never              # we never send ACL / grant headers
         s3:PutBucketObjectLockConfiguration: {when: "$props.ObjectLockEnabled"}
         s3:PutBucketOwnershipControls: {when: "$props.OwnershipControls"}   # ◆ verify: only with x-amz-object-ownership
         s3:PutBucketVersioning: never
   ```

   `when` is the mapping's own expression language over the call's values:
   the provider evaluates it on the query's `desired`; unknown → `certainty:
   conditional`.
5. **Service-side calls**: `x-permissions.extra: [{action, resource, when,
   conditions, note}]` per call (Lambda: `kms:CreateGrant` on the function's
   `KmsKeyArn` or the `aws/lambda` alias key, `kms:ViaService`, when
   `Environment` is set).
6. **Hooks** (buldoz-aws `native/hooks.py`) declare their calls
   (`calls: [iam:ListPolicyVersions, iam:DeletePolicyVersion]` next to the
   hook name); a test runs each hook against Floci with the call recorder
   and fails if it made an undeclared call.
7. **Cross-check** (build report, not a failure): actions in the
   CloudFormation handler permissions of the type that the derivation did
   not produce and no `x-permissions.dismissed: [{action, reason}]` entry
   explains. This is how 2. above is found before a night is red.

### Resources

- The action's `Resources[].Name` → the resource type's `ARNFormats` →
  variables bound per type in the mapping:
  `x-permissions.arn: {queue: {QueueName: "$props.QueueName"}}`, or the
  registry's `derive.Arn` when the type has one. `${Partition}`,
  `${Region}`, `${Account}` come from `BackendConfig`; global types
  (`location: global`) use an empty region as their ARN format says.
- A variable whose value is unknown becomes `*` in that segment (pattern);
  a ref to a role/key/function in the same stack whose ARN is derived stays
  exact.
- **An action with no `Resources` is `any`** (it supports only `"*"`).
  Counted 2026-12-18: 265 of 841 EC2 actions, 52 of 226 IAM, 15 of 183 S3,
  11 of 58 KMS, 1 of 20 SQS (`ListQueues`) — EC2 `Describe*`, `CreateKey`,
  `ListAllMyBuckets` among them.
- `iam:PassRole`: resource = the role ARN in the call's values (Lambda
  `Role`, CodeBuild `ServiceRole`, Scheduler `Target.RoleArn`), condition
  `iam:PassedToService` from `AuthorizedActions[].Context` or the mapping;
  labelled `permission_management`.
- **Region**: every requirement of a regional backend instance carries
  `native aws:RequestedRegion = <region>` unless the action belongs to a
  global service (IAM, the `us-east-1` calls of global types); it costs
  nothing and keeps a document from working elsewhere.

### Tag conditions

- `request_tag` only for actions whose `ActionConditionKeys` (or, EC2, the
  action's resource entry's `ConditionKeys`) include
  `aws:RequestTag/${TagKey}`; rendered as `aws:RequestTag/<encoded key>`.
- `resource_tag` only when the resource type's `ConditionKeys` (or the
  action's resource entry) include `aws:ResourceTag/${TagKey}`; rendered as
  `aws:ResourceTag/<key>`. Actions with resource `any` get no tag condition.
- `request_tag_keys` → `aws:TagKeys` (`ForAllValues:StringEquals` for
  subset; the marker guard's `Deny` uses `ForAnyValue:StringEquals`).
- EC2 create-then-tag: `ec2:CreateTags` with `ec2:CreateAction` = the
  create's API name, so tagging is allowed only inside a create.
- **Lists** (`observe:*`, `identify:recover`, `owned_types`,
  `tag:GetResources`) and every read a list makes on each object (the
  mapping's `list`, `unreadable`, the reads of `list_complete: false`
  types) are `any` / type-wide and never tag-scoped, even with
  `--scope-tags`: night of 12-15 (`GetRole` on `/managed/` roles denied →
  incomplete list → `--strict` refused, rebuild missed the type).

### Cloud Control types

Types served through Cloud Control
(buldoz-aws `cloudcontrol.py`) need two sets:

- the caller's: `cloudformation:CreateResource` / `GetResource` /
  `UpdateResource` / `DeleteResource` / `ListResources` /
  `GetResourceRequestStatus` (resource `any`; ◆ verify whether Cloud
  Control evaluates type-level conditions);
- the handler's, from the schema's `handlers.<op>.permissions`: run with
  the **caller's** credentials when no `RoleArn` is passed (the provider's
  case today). Resources and condition keys are looked up per action in the
  service reference; the handler list says nothing about which are
  conditional, so they are `certainty: possible` unless an overlay
  classifies them.

◆ With a `RoleArn` (a provider option, not implemented), the caller would
need only the Cloud Control actions and `iam:PassRole` to
`cloudformation.amazonaws.com`, and the handler set would be a second
document for that role: `render` returns two documents with different
`name`s.

### Rendering (`aws-iam-policy`)

- Statements group requirements with the same `(resource set, conditions)`;
  `Action` lists sorted; `Sid` = `<Phase><Service><n>` deterministic.
- Size: a managed policy holds **6,144 characters** without whitespace
  (test-infra splits its runner into two documents for this); inline role
  policies 10,240 in total per role; ◆ 10 managed policies per role by
  default (quota, up to 20). The provider bin-packs statements in order
  into documents ≤ `max_document_size` (default 6,144), never splitting a
  statement it can keep whole; a statement larger than the limit is split
  by resources, then by actions; more than 10 documents → warning
  `split` with the count. Documents are named `<name_prefix>-<phase>-<n>`.
- `--compact`: action wildcards only where every action matching the
  wildcard **in the service reference snapshot** is already required
  (exact compaction, never a widening); reported.
- Marker guard (`guard_markers`): one `Deny` per document set on
  `*:UntagResource`-style actions present in the set, with
  `ForAnyValue:StringEquals aws:TagKeys` on the marker keys, except when
  `aws:ResourceTag/<stack key>` is the stack and the requirement came from
  `release` or `move`. Statement shape settled in M7.4: [§ M7.4 as built](#m74-as-built).
- **The guard protects the managed-by and stack marker keys only**, never
  the address key (owner default, 12-19, from M7.2): the address marker is
  no ownership boundary, and a move within the stack rewrites only it with
  an ordinary tag call. A guard on it would refuse that move.

### Checking (`CheckPermissions`)

`iam:SimulatePrincipalPolicy` (verified against the API reference
2026-12-18):

- `PolicySourceArn` must be a user, group or **role** ARN — not an
  assumed-role session ARN. The provider maps
  `arn:aws:sts::A:assumed-role/R/S` to the role (`iam:GetRole` on `R` for
  its path) and returns it as `evaluated_principal`.
- Inputs: `ActionNames`, `ResourceArns` (default `*`; resources need not
  exist), `ContextEntries` (the requirement's conditions:
  `aws:RequestTag/…`, `aws:ResourceTag/…`, `aws:TagKeys`,
  `aws:RequestedRegion`, `iam:PassedToService`), paginated with
  `MaxItems` ≤ 1000. The provider batches requirements sharing resource
  and context into one call.
- Outputs: `EvalDecision` (`allowed`, `explicitDeny`, `implicitDeny`),
  `MatchedStatements`, `MissingContextValues` (→ `unknown`),
  `PermissionsBoundaryDecisionDetail` (→ `boundary`),
  `OrganizationsDecisionDetail` (→ `organization`).
- It evaluates identity policies, the attached boundary and SCPs. It does
  **not** evaluate resource control policies ("not supported in this
  release"), session policies, nor resource-based policies for roles
  (`ResourcePolicy` is "not supported for IAM roles"). So: a session
  policy on the apply session can deny what the simulator allows, and a
  key or bucket policy can allow what it denies (cross-account KMS keys) —
  hence never `enforce` by default (the engine's default is `off`, owner
  default 12-19; `warn` is the cautious choice when a check is wanted).
- Pattern resources: the simulator matches resource strings literally; the
  provider substitutes a synthetic name for each `*` segment
  (`orders-buldozcheck`) so `arn:…:orders-*` statements match. ◆ Verify on
  real AWS that wildcards in `ResourceArns` are not themselves matched as
  wildcards.
- The checker needs `iam:SimulatePrincipalPolicy` and `iam:GetRole` on the
  apply role: requirements of the `observe` phase (`check_with`), listed by
  `bdz permissions show` when `permissions.check` is not `off`.

### Lessons from test-infra, as rules

| Hand fix (buldoz-aws) | Rule above that would have produced it |
|---|---|
| `99bbca3`: lists need reads on every role, bucket, topic | lists and their per-object reads are `any`, never tag-scoped |
| `99bbca3`: `CreateKey` with tags needs `kms:TagResource` | `AuthorizedActions` of `CreateKey` |
| `HeadBucket` needs `s3:ListBucket` (comment in `policies.py`) | operation → action from the reference, not the operation's name |
| `a8421cf`: Lambda needs `kms:CreateGrant` through `aws/lambda` | `x-permissions.extra`, found by the CloudFormation cross-check |
| `iam:PassRole` to CodeBuild, Scheduler, Lambda only | `PassRole` with `iam:PassedToService` from the reference's `Context` |
| two managed policies (6,144 characters) | render splitting |
| KMS `PutKeyPolicy` AccessDenied revealed a provider bug (m4 night table) | a requirement nobody expects is visible in `bdz permissions show` before a night is red |

### Example: generating the test-infra runner

Today `test-infra/policies.py` hand-writes the runner's allows (two
managed policies) and its denies, and needed four fixes after real nights.
With M7 the allows come from the suite's own stacks:

```
bdz permissions policy -C conformance/aws/programs/<each> --phase observe,apply \
    --merge-phases --no-scope-tags --format native --out build/runner/
```

(no ownership scoping: the suite creates fresh store ids per run, and the
sweep must delete any stack's objects), with the name patterns narrowed by
the test prefix (`bdzt`, an autoname prefix rule), then `main.py` attaches
the generated documents and keeps the **hand-written guard document**
(`NoEscalation`, `NoBucketExposure`, `TestRolesBounded`, the hands-off
denies) and the ceiling unchanged. A test diffs the generated allows
against the current hand-written ones until the nightly has run green on
the generated ones; then the hand-written allows go.

## GCP sketch (future provider)

| Concept | GCP | Fit |
|---|---|---|
| action | permission `compute.networks.create`, `storage.buckets.update`; pass-role analogue `iam.serviceAccounts.actAs` | opaque string ✓ |
| resource | full resource name `//compute.googleapis.com/projects/p/global/networks/n`; in IAM Conditions `resource.name` (service-specific format, e.g. `projects/_/buckets/b`), `resource.type`, `resource.service` | exact / pattern (`resource.name.startsWith(…)`) ✓ |
| ownership condition | IAM Conditions (CEL) on **tags**: `resource.matchTag('<org or project>/buldoz-stack', 'prod')`. **Labels** — what the GCP codec writes ([03](03-state.md#ownership-codec-per-backend)) — are not usable in IAM Conditions | ◆ needs Resource Manager tags as a second marker set (tag keys/values must exist first; binding them needs `resourcemanager.tagValueBindings.create`); until then `resource_tag` is unsupported, documents are scoped by project and names only |
| document | custom role `{title, includedPermissions, stage}` + IAM policy **bindings** `{role, members, condition: {title, expression}}` — conditions live on bindings, not roles | render returns the role and the bindings (`gcp-custom-role`) ✓ |
| limits | ◆ verify: custom role permission count limit; some permissions cannot be in custom roles (`customRolesSupportLevel`, from `permissions.queryTestablePermissions`) — the provider drops those with `not_rendered` | ✓ |
| operation → permission | ◆ no machine-readable per-method map known; reference pages list "required permissions" per method in HTML | provider-curated per mapping (like `x-permissions`), recorded-calls mode as a check |
| check | Policy Troubleshooter `iam:troubleshoot` (v3: principal, full resource name, permission → overall access state; allow and deny policies; principal access boundaries in v3beta); `testIamPermissions` on a resource answers for the **caller** only | `check` ✓ for another principal via the troubleshooter; ◆ verify its state names and that the checker needs policy-read rights on the org, else `unknown` |

## Azure sketch (future provider)

| Concept | Azure | Fit |
|---|---|---|
| action | `Microsoft.Network/virtualNetworks/write`, `…/read`, `…/delete`, `…/subnets/join/action` (linked access check, like `PassRole`), `Microsoft.ManagedIdentity/userAssignedIdentities/assign/action`; data plane in `dataActions` | opaque ✓; ARM operations map to actions deterministically from the HTTP method and resource path (PUT/PATCH → `write`, GET → `read`, DELETE → `delete`, POST → `<name>/action`); the catalog is machine-readable through `Microsoft.Authorization/providerOperations` (◆ verify) |
| resource | ARM ID as **scope**: subscription, resource group, resource | exact = resource scope, pattern = a broader scope (resource group): the render reports `widened` |
| ownership condition | ABAC conditions (`condition`, `conditionVersion: "2.0"`) on role **assignments**; ◆ mostly data actions (Storage); control-plane writes conditioned on resource tags: verify current support | likely `resource_tag` unsupported for ARM writes → scope by resource group (one stack per group is the natural Azure layout) |
| document | custom role definition `{Name, IsCustom, Description, Actions, NotActions, DataActions, NotDataActions, AssignableScopes}` + role assignments `{roleDefinitionId, principalId, scope, condition?}` | `azure-role-definition` ✓ |
| check | `GET {scope}/providers/Microsoft.Authorization/permissions` lists the **caller's** effective actions at a scope; for another principal: role assignments + definitions + deny assignments evaluated by the provider (conditions → `unknown`) | ◆ an official check-access API for another principal: verify |

The model holds for both: opaque actions, selectors that may widen to a
scope, tag conditions that a cloud may not support (then the provider says
so), documents that are more than one object (role + bindings).

## Conformance (`PM-`)

The fake gains the capability (M7.2): actions `fake:<Op>` from its
registry's `api_calls`, resources `fake:<account>:<type>/<id>`, tag
conditions on tagged types, render format `fake-document` (the neutral list
as statements), and enforcement. New controls:

| Control | Effect |
|---|---|
| `enforce_permissions(principal, document \| null)` | Every call by `principal` is authorized against `document` (actions, selectors, tag conditions evaluated on the request and on the object); a refused call answers `Forbidden` and is logged in `calls()` with the action and resource it needed. `null` = allow all (default). |
| `permissions(on \| off \| render_off \| check_off)` | Serve or hide the capability or parts of it (fallback tests). |
| `check_answer(requirement match, decision)` | Force a check decision (`unknown`, a false `allowed`). |

| ID | Test |
|---|---|
| PM-01 | Stack mode over a program using every fake type: one requirement set per (backend, phase); every operation the registry declares appears in a `why`; `observe`/`resolve` hold no write; output valid against the requirement schema and byte-identical on a second run. |
| PM-02 | Plan mode: a plan with a `create` of `fake:Tagged`, an `update` of `fake:Composite` touching `versioning` only and a `delete` of `fake:Opaque` → requirements of exactly those operations (no `update:encryption`, no `delete:empty`), each `why` naming its action id. |
| PM-03 | **Sufficiency**: for each action kind (create, update step, replace both orders, delete, adopt, move within and between stacks, release, resume), the apply run under principals enforcing the rendered plan-mode documents (one per phase) succeeds with no `Forbidden` in `calls()`. |
| PM-04 | **Tightness**: every non-contingent requirement of PM-03's plans is used by at least one call of the run (`calls()` action + resource match); contingent ones are flagged and not required to be used. |
| PM-05 | Contingent: crash at C2 on a `fake:TaggedLate` create, then `recover` under a document without contingent requirements → `Forbidden` naming `identify:recover`; with them → recovered. |
| PM-06 | Ownership scoping: with `scope_tags`, an update or delete of an object carrying another stack's (or store's) markers is refused under the rendered document; the stack's own succeed; a `tag_on_create` create carries the request tags; a create-then-tag type's create is unconditioned and its tag call request-tagged. |
| PM-07 | Lists never tag-scoped: a `by_owner` refresh with foreign objects of the type present succeeds under the scoped `observe` document and the list is complete (`Done` without `Partial`); a provider answering a write for `observe` → `permissions.phase_violation`. |
| PM-08 | Pre-apply `enforce`: the enforced document lacks one required action → `bdz apply plan` aborts before any mutating call (`calls()` holds no create/update/delete), exit 1, message names action, resource, address, operation and principal; `summary.aborted: permissions`; after granting it, the same plan file applies. |
| PM-09 | `warn`: same setup → warning event, apply proceeds, the call fails `Forbidden`, and the error carries the requirement (runtime enrichment); with the capability off, a `Forbidden` still reports the cloud's message only. |
| PM-10 | `unknown` decisions (`check_answer`): warning under `warn` and `enforce`; abort with `permissions.unknown = "fail"`; contingent `denied` never aborts. |
| PM-11 | Fallbacks: `permissions(off)` → requirements from `api_calls`, resources `any`, coverage `registry`; an entry without `api_calls` → listed unknown, coverage `none`, exit 0; plain mode (`extension(off)`) uses the plain overlay's `permissions` when present, else unknown; `check` → `unknown for backend`. |
| PM-12 | Aggregation: two addresses needing the same action on one pattern → one requirement with two `why`s; an exact selector covered by a pattern with a condition subset is dropped; a broader selector with **more** conditions does not absorb a narrower unconditioned one; order deterministic. |
| PM-13 | Plan artifact: `permissions` present, covered by `plan_hash`, valid against `plan.schema.json`; changing `permissions.principals` or credentials between plan and apply leaves `plan_hash` unchanged (as CR-07). |
| PM-14 | `bdz plan --check-permissions --strict` with one denied requirement → exit 3, `strict_findings` holds `permission_denied`; without `--strict` → warning, usual exit code. |
| PM-15 | Render splitting: `max_document_size` small → several documents, each within the size, the union of `requirement_indexes` covers every requirement, deterministic names; one requirement larger than the limit → `not_rendered` with a reason, never dropped silently. |
| PM-16 | Narrowing: `fake:Named` (derived identity) → `exact` in plan and stack mode; `fake:Tagged` create → `pattern`, its update → `exact`; an autonamed type → exact name in plan mode, `<prefix>-*` in stack mode. |
| PM-17 | Secrets and keys: a plan with secret refs lists `get_secret` per ref (secrets phase); stack keys list `unwrap_key` with a condition on the encryption context's stack (as SC-10). |
| PM-18 | `bdz permissions show` and `policy` need no credentials: `calls()` shows only `Describe` and the pure RPCs; no credential material in their output (as CR-06). |
| PM-19 | Move between stacks: the tag rewrite requires `resource_tag` = source stack and `request_tag` = destination; the destination's document alone is refused, both together succeed. |
| PM-20 | Engine requirements: an S3-store project lists `state_read`/`state_write` requirements for its bucket prefix (`source: engine`); a SQLite project lists none. |

Built with M7.1 (`conformance/permissions/`): PM-01, PM-02 at registry and
overlay level (the provider level comes with M7.2), PM-11 but its `check`
clause (M7.3), PM-12, PM-18 for `show` (`policy` with M7.3), PM-20.

Provider-side tests (buldoz-aws, M7.4): every mapping call resolves in the
service reference snapshot; every dependent action is classified; hooks
make only declared calls (Floci recorder); the CloudFormation cross-check
report is current; render output passes `iam:ValidatePolicy`-style checks
offline (◆ IAM Access Analyzer `ValidatePolicy` online, nightly); nightly:
the conformance programs run under the generated documents (sufficiency on
real AWS, the only place IAM is enforced — Floci does not evaluate it).

## Build order

Milestone **M7** ([build-order.md](../../plan/build-order.md#m7--permissions-proposal)):

| # | Step | Repos | Closes |
|---|---|---|---|
| M7.1 ✅ | Neutral model + `permissions.schema.json`, aggregation, stack and plan mode from registry `api_calls` and plain overlays, engine requirements (S3 store), `bdz permissions show` | buldoz | PM-01, PM-02 (registry level), PM-11, PM-12, PM-18, PM-20 |
| M7.2 ✅ | Proto additions; provider SDK surface (`permissions`, `render`, `check` handlers, contract-kit checks: phase rules, pure RPCs make no call); fake capability + `enforce_permissions` | buldoz (proto, fake), buldoz-python (SDK copies, kit) | PM-03, PM-04, PM-06, PM-07, PM-16, PM-19, CF-01/CF-02 additions |
| M7.3 ✅ | `bdz permissions policy` / `check`, plan artifact field, `plan --check-permissions`, apply step 4b, `Forbidden` enrichment, config keys | buldoz (buldoz-python: schema copies) | PM-05, PM-08…10, PM-13…15, PM-17, PM-11's `check`, PM-18's `policy` |
| M7.4 ✅ | AWS: service-reference snapshot + sync script, derivation from mappings, `x-permissions` (classification, extras, ARN bindings), hook declarations, CloudFormation cross-check, Cloud Control types, `aws-iam-policy` render with splitting and guards, `SimulatePrincipalPolicy` check | buldoz-aws | provider tests above |
| M7.5 | test-infra: generated runner allows next to the hand-written ones (diff test), nightly under the generated documents, then the hand-written allows removed | buldoz-aws | nightly green under generated documents |
| later | GCP and Azure providers' capability; recorded-calls mode on Floci | providers | |

M7.1 needs M1 step 18 (CLI); M7.4 needs M7.2. M7.1–M7.3 run entirely on
the fake.

## M7.1 as built

**(2026-12-19)** Engine module `buldoz_engine/permissions.py`, command
`bdz permissions show`, schema [permissions.schema.json](permissions.schema.json)
(document `{permissions_version: 1, mode, stack, plan_hash?, phases?,
requirements, coverage, summary}`), the S3 store's
`S3Store.permission_requirements`, the fake's overlay `permissions` section;
tests PM-01, PM-02, PM-11, PM-12, PM-18, PM-20
(`conformance/permissions/`). Where the doc left a choice, the safer one
(◆):

- **Registry keys an engine operation reads.** `observe:<selector>`,
  `identify:recover` and inventories (`lookup:inventory`) read `observe`
  (else `read`: a type without a list API, `fake:Single`); `tag`/`untag`
  read `update:tags` (a type whose tags ride on its update, `tag_api:
  inline`: its `update:<key>`s); `import` and `poll` read `read`; the rest
  the key of the same name. A key a known type lacks is reported under
  `coverage.<backend>.missing`, never guessed.
- **Updates of non-composite types**: they have no covered paths, so a
  plan's non-tag diff needs every `update:<key>` the source lists but
  `update:tags`, which is the type's `tag`/`untag` (a tag-path diff). A
  diff no key covers is `missing: update`.
- **Labels at levels 1–2** come from the operation (`read` for observe,
  read, import, poll and lookups; `tagging` for tag rewrites; `write`
  otherwise): the read-only rule is then checked on every answer;
  `aggregate` refuses a write label in `resolve`/`observe`
  (`permissions.phase_violation`). Certainty is `possible` at both levels.
- **Contingent**: `identify:recover` (plan mode, after a create) and
  `observe:unowned_since` (stack mode) are contingent; merged with the same
  list action needed by a refresh they are not (18 § Aggregation 1).
- **Optional delete steps** (`delete:empty`) are never listed: no IR field
  opts a node in yet (02 § Composites). PM-01 exempts them.
- **Stack-mode narrowing** uses the IR's literal values only, not a live
  row's identifier: a stack-mode document must outlive a replace (new
  identifier). Rows the program dropped and deposed objects, which exist
  and are deleted as they are, are narrowed by their identifiers.
- **Plan-mode narrowing** uses the action's `after`: the artifact carries
  pids, not identifiers, so an update or delete of a provider-assigned
  identity stays a pattern until queries carry the `identifier` (M7.2).
- **Coverage** per backend: `level` = the lowest of its types (one unknown
  type makes the backend `none`), `types` (type → level), `unknown_types`
  (with the operations they would need), `missing`, `plain`. The engine's
  own requirements (backend `store`) have no coverage entry.
- **Lock entries** (stack mode): `inventory:<type>` → `resolve`-phase
  `lookup:inventory` from that type's `observe`; `lookup:<fn>` → `missing`
  (a provider function no registry describes; providers answer from
  M7.2); `data:` (the program's own code) → nothing. The entry's backend
  identity is matched to the IR instance of that kind whose config has the
  same values.
- **S3 store** (PM-20): `state_read` = `s3:ListBucket` on the bucket with
  `native s3:prefix StringLike <prefix>/*` (none at the bucket root) and
  `s3:GetObject` on `<bucket>/<prefix>/*`; `state_write` = `s3:PutObject`
  and `s3:DeleteObject` (old generations, a write that landed behind) on
  the prefix; `certainty: always`, `kind: aws`, partition from the URL's
  region (`cn-*`, `us-gov-*`). Store-wide, not per stack (runs, journal and
  plans are store-wide; a run reads other stacks' rows and exports). `bdz
  state init`'s `GetEncryptionConfiguration` is not a run's.
- **CLI**: `--json` emits one `permissions.requirements` event carrying the
  document; `--format json` prints the document alone (for files, CI);
  `--scope-tags`/`--no-scope-tags` are accepted and change nothing until a
  provider gives conditions (M7.2); `--target` keeps the `why`s under the
  prefixes (the store's stay); `--backend store` selects the engine's.
  Providers are started for `Describe` only (plain or not, and the overlay);
  a provider that cannot start leaves its backend at registry level with a
  warning. Stack mode runs synth like `bdz synth` (its status line shows
  while synth runs, 13 § Status line) and reads the rows: a local SQLite
  store is made on first use as `bdz synth` does, an S3 store must exist
  (`bdz state init`). Plan mode reads the plan file only (no store, no
  status line). Exit 0, unknown types included.

## M7.2 as built

**(2026-12-19)** Proto: the diff above, verbatim (`REQUEST_TAG_KEYS`
carries its keys in `values`, `key` empty). buldoz-python: the contract
copies, `buldoz_provider.permissions` (wire conversions, `calls_for`,
`marker_conditions`, the evaluation helpers `allows` / `selector_covers`),
the `Extension` hooks and RPCs, the contract kit's `check_permissions`
(CF-02). buldoz: the fake's capability (`buldoz_fake/permissions.py`,
controls `enforce_permissions`, `permissions`, `check_answer`, cloud op
`simulate`), the engine at level 3 (`permissions.py`: `open_sources`,
`render_documents`, `check_requirements`), `bdz permissions show` asking the
provider; tests PM-03, PM-04, PM-06, PM-07, PM-16, PM-19 and PM-01/PM-02 at
provider level (`conformance/permissions/test_provider_level.py`), CF-02's
permissions check. Where the doc left a choice (◆):

- **SDK: requirements from the calls the SDK makes.** `calls_for(spec,
  query)` names the cloud operations the SDK's `Extension` makes for an
  engine operation (a create then its tags step or tag call, an update's
  read of the current tags, a delete's steps, a list's reads…), each with
  its target (the object, a new one, the type, a URI) and what ownership
  it can be scoped by; a provider maps each call to native actions
  (`call_requirements`, the fake: `api_calls`) or overrides the whole
  answer (`permission_requirements`). `None` = `unsupported`: the engine
  takes that query from the registry / overlay. Certainty is `conditional`
  when the call depends on a value the query does not tell (a composite
  step's reset action while its covered values are unknown), else
  `always`. A test pins `calls_for` to the calls `Extension` really makes.
- **One `Permissions` call per backend and command**, all queries
  batched, the markers encoded with `Describe`'s default codec (coverage
  says `codec: default`), the store id only when the store exists (else the
  stack marker alone). A provider error or a missing answer stops the
  command (`permissions.provider_error`): never a silent fall back to a
  wider level. A type the provider does not serve stays at levels 0–2.
- **Plan mode reads the store's rows** (when the store exists, is the
  plan's and is not `full`-encrypted): the identifier of the object an
  update, delete, tag call or replace's old half acts on (a move: the
  source row; by pid for deposed objects), so they narrow to the object
  (PM-16). Without the store: patterns, as in M7.1.
- **The apply's re-observation is the whole stack.** Applying a plan file
  re-observes every type the artifact embeds (actions, rows, collection
  children: plan.py `_embed_registry`), through `by_owner` where its
  refresh lists by owner — the "every action: `observe:by_ids`" row of §
  Stack mode and plan mode was not enough (PM-03 found it). Plan mode asks
  for `observe:by_owner` + `observe:by_ids` (+ `observe:children_of` for
  collection children) per embedded type; a type no action names is asked
  of every backend of its kind. (M7.3: the normative table of § Stack mode
  and plan mode now says so.)
- **Tag rewrites**: a move is one tag call (the markers' values change,
  never their keys), no untag; adopt and release write markers only on
  tagged types; a non-composite's tag diff asks `tag` when a key is added
  or changed, `untag` when one is removed, both when the diff cannot tell.
- **`--no-scope-tags`** drops every tag condition (`request_tag`,
  `resource_tag`, `request_tag_keys`) before aggregating, and renders
  with `scope_tags: false`.
- **The fake's documents only allow.** Its marker guard (`guard_markers`,
  with `scope_tags`) turns a tagging statement with nothing on the request
  side (an ordinary tag diff) into two allows: the request's keys disjoint
  from the managed-by and stack keys, or the request carrying the object's
  own values for them (a put-style tags step re-sends them). The address
  marker is no ownership boundary and stays unguarded (a move within the
  stack rewrites only it). Without the guard a stack's own document could
  rewrite its objects' stack marker to another stack (PM-19 found it).
- **The fake's actions** are its registry's `api_calls`; an update the
  entry lists no `update:<key>` for (`fake:Parent`, `fake:Additive`) needs
  `fake:Update<Type>`, which the provider level reports and the registry
  level cannot. Untyped operations: `fake:GetResources` (owned_types),
  `fake:ListEvents`, `fake:GetSecretValue`, `fake:PutSecretValue`,
  `fake:DescribeSecret`, `fake:Encrypt` / `fake:Decrypt` with `native`
  conditions `fake:EncryptionContext/<key>`. Enforcement evaluates the
  object's tags as they are; a missing object has none to test, so
  `resource_tag` conditions are skipped there (the call then fails
  `NotFound` as it would). `CheckPermissions` is the cloud's `simulate`
  (no document: allowed; `check_answer` forces a decision).
- **`bdz permissions show` is read-only** (owner default, 12-19): a store
  that does not exist yet (before `bdz state init` or the first apply, a
  local SQLite file included) means no rows and no store id, with a
  warning, and is not created; synth then runs against a scratch store.
  `--ir FILE` (stack mode) takes a synthesized IR instead of running the
  program; every lock entry counts as consumed (synth did not say which it
  read); `--ir` with `--plan` is refused. Supersedes M7.1's "a local SQLite
  store is made on first use".
- **Unchanged (owner defaults, 12-19)**: the S3 store's requirements stay
  store-wide; `identify:recover` / `observe:unowned_since` stay
  non-contingent at registry level when merged with a refresh's list.
- **Render and check in the engine** are library functions for M7.3
  (`render_documents` refuses a render that drops a requirement silently;
  `check_requirements` answers `unknown` for each requirement of a provider
  without the check, never `allowed`); the tests reach them through the
  adapter. The CLI's `policy` / `check` came with M7.3.

## M7.3 as built

**(2026-12-19)** Schema: `plan.schema.json`'s optional `permissions`
(`{requirements, coverage}`, items of
[permissions.schema.json](permissions.schema.json); buldoz-python's copies
and SDK op `check_permissions`). Engine: `permissions.py` (`plan_field`,
`check`, `pre_apply_check` / `gate`, `refusal_message`, the secrets / keys /
sinks / feed / check requirements), `run.py` (the field before `plan_hash`,
`plan --check-permissions`), `apply.py` / `execute.py` (step 4b, `Forbidden`
enrichment, `summary.aborted: permissions`), `recover.py` (a refused
identification names `identify:recover`), `config.py` (`[permissions]`),
`cli.py` (`permissions policy` / `check`, `plan --check-permissions`, `apply
--permissions-check`). Tests PM-05, PM-08…10, PM-11's `check`, PM-13…15,
PM-17, PM-18's `policy` (`conformance/permissions/test_checks.py`). Where
the doc left a choice (◆):

- **The field is opt-in** (owner default 12-19, speed first; supersedes
  open question 2's "always"): computed only when the run asks for it —
  `permissions.check` (or `--permissions-check`) not `off`,
  `permissions.record = true` (the field without any check: a reviewer
  sees the permissions in the plan), or `plan --check-permissions`; and
  only when a provider of the plan serves `Permissions` (never with plain
  providers or the capability off). Plan mode, aggregated, every phase, the
  engine's `store` requirements included, coverage per backend with
  `codec: instance` (the run's `WhoAmI` codecs). Computed after the plan,
  before `plan_hash`; a provider error stops the plan
  (`permissions.provider_error`). It depends on the plan's inputs and on
  that configuration (the check's own `check_permissions` is listed only
  with a check on), never on an identity: changing principals or
  credentials keeps the hash (PM-13).
- **Requirements no type gives** (level 3 only, else `missing`):
  `get_secret` per store ref the run reads (`ssm:` / `secretsmanager:`,
  resource the URI without its `backend@`; `env:` refs need nothing;
  another stack's `buldoz:` handles are not listed — the producer's key is
  read through the store — **left for M7.4**, owner default 12-19); `put_secret` per sink of a
  created node; `unwrap_key` of the store's HMAC key (context stack `*`)
  and the stack's data keys under a `kms:` KEK, `wrap_key` when an apply
  makes the stack's first data key, the context `{store, stack, purpose}`
  without the key id (◆ a rotation changes no document; SC-10's per-stack
  grant is the stack); `events` (stack mode: a plan's `refresh auto` reads
  the feed — ◆ found by PM-14: a read-only document from `policy --phase
  observe` refused `bdz plan`; plan mode lists none, applying a file reads
  no feed); `check_permissions` under `check_with`.
- **`plan --check-permissions`**: principals as § above (`--principal` is
  `permissions check`'s), the check under `check_with` credentials, one
  `CheckPermissions` per (backend, phase). Under `--strict` a denial is a
  `permission_denied` strict finding: status `strict`, exit 3, no plan file
  written (as the other strict findings); without it a warning, the usual
  exit code. The result goes to the `permissions.check` event and the
  "Permissions" section, never into the artifact.
- **Step 4b** runs only with a check on (default `off`: no call at all),
  where the artifact has the field and a provider of the plan serves
  `check`. A check asked for (`--permissions-check warn`) on a plan file
  without the field is a run warning, not a call. Principals: this
  run's `WhoAmI` per phase (`permissions.principals` is for plan time and
  `permissions check`: at apply the identities are known); a phase whose
  credentials this run cannot get answers `unknown`. `bdz apply` without a
  file checks the field its own plan step just computed. A refusal: run
  status `failed`, `summary.aborted: permissions`, `summary.permissions_check`
  (counts and principals), `apply.permissions_denied` message (exit 1); the
  same file applies once fixed. Warnings (`warn`, contingent denials,
  unknowns) are run warnings `{kind: permissions}`; the refusal's own items
  are not repeated as warnings.
- **Defaults cost nothing** (owner default 12-19: `check = "off"`, field
  opt-in). On the fake at N=1,000 (min of 3, bench lifecycle): with no
  `[permissions]` section, first plan 0.60 s and first apply 2.38 s
  against 0.58 s and 2.35 s before M7.3 (noise; field and check phases
  0); with `check = "warn"`, the field adds 0.32 s to the plan (7 ms for a
  no-op plan) and the check 26 ms to the apply (5 ms for a one-change
  apply). Building it, the aggregation's subsumption pass was quadratic
  (1.3 s at N=1,000): exact selectors are now indexed and equality keys
  are sorted-key JSON (the output order stays JCS's).
- **`Forbidden` enrichment** comes from the artifact's apply-phase
  requirements of the action (`why.action_id`): the message gains `(needed:
  <action> on <resource> — <address> <operations>; …)` and the error a
  `needed` list. Without the field (capability off) the cloud's message
  only (PM-09).
- **PM-05 uses `fake:Named`, not `fake:TaggedLate`**: TaggedLate's recover
  lists by owner, which every refresh needs (non-contingent), so a document
  without contingent requirements still recovers it. Named's recover reads
  the expected identity (`fake:GetNamed` on the object, contingent): refused
  under such a document, with `identify:recover` named; recovered with it.
- **`permissions policy`**: `--format native` renders through each
  backend's provider (the format `[permissions.render.<kind>] format`, else
  the provider's first); a backend whose provider renders nothing gets the
  neutral list per phase (said on stderr); `--format json` is the neutral
  list per (backend, phase). The engine's `store` requirements render
  through a backend of their kind (the S3 store's through an `aws`
  backend), else neutral. Files `<backend>.<phase>.<n>.json` in document
  order; `index.json` = `{requirements, coverage, documents (file, name,
  phase, format, requirement indexes), not_rendered, warnings}`. Render
  options: `name_prefix` (default `buldoz-<stack>`), `max_document_size`,
  `compact`, `format`; the rest of the table goes to the provider as
  strings. `--merge-phases` folds the phases asked into the broadest of
  them (apply > secrets > observe > resolve) and re-aggregates: one
  document set. `show`, `policy` and `check` share the requirement options
  (`--ir`, `--target`, `--exclude-contingent` too); `include_contingent =
  false` is `--exclude-contingent`'s default.
- **`permissions check`**: default phases observe, secrets, apply;
  principal per (backend, phase): `--principal B=ID`, then
  `permissions.principals`, an `assume_role` source's role, the phase's
  `WhoAmI`; exit 0, 3 (a non-contingent denial, or an unknown with
  `--fail-on-unknown`), 1. Text: `Permissions (apply as …; observe as …,
  checked with the observe role)`.
- **The fake's check honours the marker guard**: `simulate` treats a
  statement's `request_tag_keys disjoint` on marker keys as met by a
  requirement that writes no `request_tag` on them (the engine's
  requirements name every marker their calls write); without it a rendered
  document's own tag statements read as denied. Its check needs
  `fake:SimulatePrincipalPolicy` under enforcement, like the real API.
- **`[permissions]` is validated** at load: `check` off|warn|enforce,
  `unknown` warn|fail, `check_with` a provider phase, booleans (`record`,
  `scope_tags`, `guard_markers`, `include_contingent`),
  `principals.<backend>.<phase>` non-empty strings, `render.<kind>` tables.

## M7.4 as built

**(2026-12-19, buldoz-dev/buldoz-aws#21)** Details in buldoz-aws
`docs/plan/m7-aws-permissions.md`.
Where the doc left a choice (◆):

- **The marker guard's statement shape** (§ Rendering ◆):
  per-key `Deny` on `aws:TagKeys` + `StringNotEquals aws:RequestTag/<key>`
  the set's values; a removal `Deny` with `Null aws:RequestTag/<key>`; a
  release exception on `aws:ResourceTag/<stack key>`; only on actions taking
  `aws:TagKeys` (others: warning `unguarded`); managed-by and stack keys
  only; in the phase's first document:

```jsonc
{"Sid": "ApplyGuardMarkersBuldozStack", "Effect": "Deny", "Resource": "*",
 "Action": ["sqs:TagQueue"],
 "Condition": {"ForAnyValue:StringEquals": {"aws:TagKeys": ["buldoz:stack"]},
               "StringNotEquals": {"aws:RequestTag/buldoz:stack": ["app"]}}}
{"Sid": "ApplyGuardMarkersRemoval", "Effect": "Deny", "Resource": "*",
 "Action": ["sqs:UntagQueue", …],
 "Condition": {"ForAnyValue:StringEquals": {"aws:TagKeys": ["buldoz:managed-by", "buldoz:stack"]},
               "Null": {"aws:RequestTag/buldoz:managed-by": "true", "aws:RequestTag/buldoz:stack": "true"}}}
```

- **`x-permissions` is a top-level mapping key**, not per call (spec §
  Derivation 4 showed it under `create.call`): one overlay per type,
  classifications keyed by API operation (`calls.<Op>`), so a call used by
  several parts (a read in `read` and in `list`) is classified once; the
  mapping schema already leaves `x-*` free, the derivation validates it.
  `extra` entries name their operation (`op`).
- **`derived.json` ships in the package**, not in the registry bundle
  (spec § Derivation: "`permissions.json` next to the registry"): it derives
  from the mappings and the snapshot, both in this repository, not from the
  bundle's inputs; checked in and verified by `derive --check` like the
  registry report. It records the snapshot and mapping hashes.
- **Cloud Control handler permissions** (§ Cloud Control types): resource
  `any`, `possible`, no region condition (a handler may call a global
  service), no tag condition; write-labelled actions of a read handler are
  dropped in read-only phases. The caller's Cloud Control actions carry the
  region. ◆ still open: whether Cloud Control evaluates type-level
  conditions.
- **S3 buckets carry no `resource_tag`** (`resource_tag_off`): bucket tags
  are only evaluated with ABAC enabled on the bucket, which the provider
  does not do; names (and the `bdzt` prefix on the nightly) scope them.
- **Overlay choices worth knowing**: S3 `CreateBucket`'s
  `PutBucketOwnershipControls` `never` (the mapping sends no
  `x-amz-object-ownership` header; `OwnershipControls` is its own
  `PutBucketOwnershipControls` call after the create: the spec's ◆
  "verify" made moot by the mapping);
  Budgets' `aws-portal:*` dependent actions `never` (legacy billing
  actions, superseded); CloudWatch Logs `TagLogGroup` `possible` (the
  legacy action `CreateLogGroup` with tags still authorizes); an extra
  `s3:TagResource` on `CreateBucket` with tags; Lambda `kms:CreateGrant`
  (`kms:ViaService`), `s3:GetObject` for S3-sourced code and the EC2
  describes of a VPC config as `extra`.
- **Related resources take no marker condition**: a passed role, the VPC of
  a subnet, a security group of a rule do not carry this object's markers.
- **The check's own requirements**: `iam:SimulatePrincipalPolicy` on
  `role/*` and `user/*` (any path), `iam:GetRole` `conditional` (an
  assumed-role session only).
- **Hook declarations** live in `native/hooks.py` `CALLS` (a dict beside
  `HOOKS`), not in the mapping next to the hook name: the hook's code and
  its calls change together.
- **Not served, left open**: another stack's `buldoz:` secret handles
  (M7.3 left them for M7.4: the AWS provider serves no `kms_wrap` /
  `kms_unwrap`, so `wrap_key` / `unwrap_key` answer unsupported and the
  engine lists them missing); an SSM SecureString parameter's customer
  key (`kms:Decrypt` on a CMK) for `get_secret` is not listed (the
  provider cannot know the key from the URI); IAM Access Analyzer
  `ValidatePolicy` on the rendered documents (nightly, spec ◆); the
  simulator's wildcard handling in `ResourceArns` on real AWS (spec ◆);
  sufficiency on real AWS under generated documents (M7.5).

Performance (this laptop): `derived.json` load + imports ~0.2 s once per
process; 1,000 `Permissions` queries across the 18 native and 2 Cloud
Control sample types ~0.23 s (~0.2 ms each, ~5,900 requirements); render of
a ~500-requirement stack ~7 ms; check batching ~4 ms (68 simulator calls).

## ◆ Open questions for the owner

1. ✅ *Owner default 12-19: `off` unless configured; the plan field is
   opt-in too (question 2).* **Default of `permissions.check`**: `warn` (proposed: simulators can be
   wrong both ways) or `enforce` when the provider serves `check`?
2. ✅ *Owner default 12-19: opt-in (§ M7.3 as built).* **Plan artifact**: always carry `permissions` when the provider serves
   it (proposed), or only with `--check-permissions`? Always means a
   provider upgrade that refines its derivation changes plan hashes (it
   already changes `inputs.providers`).
3. **Create-then-tag types**: the tag call is only conditioned on the
   request's tags, so an identity allowed to tag can mark a foreign
   untagged object as its own. Accept (documented), add a `resource_tag
   absent` + "created in this request" condition where the cloud has one
   (EC2 `ec2:CreateAction`) and leave others unscoped, or refuse
   `--scope-tags` for those types?
4. **Marker guard**: render a `Deny` by default with `scope_tags` (proposed),
   or leave every deny to hand-written guard documents?
5. **Stack-scoped name patterns**: autoname prefixes come from logical
   names, so stack-mode patterns (`orders-*`) are not stack-unique and rely
   on tag conditions. Add an optional stack-level name prefix to autonaming
   ([12 § A5](12-frontend.md#a5-autonaming)) so name patterns scope by
   stack on clouds without tag conditions (Azure, GCP labels)?
6. **Who runs the check**: `observe` credentials by default (proposed: a PR
   job can check), which then need `iam:SimulatePrincipalPolicy` on the
   apply role — a read of another identity's rights. Or a separate
   optional phase `permissions_check`?
7. **AWS dependent-action defaults**: fail the provider build on an
   unclassified dependent action (proposed), or include it as `possible`
   with a warning (more permissive, never blocks a new type)?
8. **GCP ownership**: add Resource Manager tags as a second marker set
   (enables IAM Conditions; costs tag-key setup per org/project and a tag
   binding call per object), or accept project/name scoping only?
9. **Plain providers**: curate `permissions` overlays for chosen Terraform
   providers (hashicorp/aws could reuse buldoz-aws's derivation by type
   mapping), or wait for the recorded-calls mode?
10. **Where generated documents live**: only CLI output (proposed), or also
    a front-end helper returning a stack's requirements as values so a
    "platform" stack can create the roles of another stack (with the
    bootstrap problem that implies)?

## Sources checked (2026-12-18)

Verified: the service reference index and the per-service files of `sqs`,
`s3`, `lambda`, `kms`, `iam`, `ec2`, `logs`, `elasticloadbalancing`,
`cloudformation` (fields, `Operations[].AuthorizedActions` with `Context`,
the examples and counts above); the `iam:SimulatePrincipalPolicy` API
reference (inputs, outputs, SCPs evaluated, RCPs and role resource policies
not, assumed-role ARNs refused as caller); the Lambda CloudFormation schema's
`handlers.create.permissions` (lists `kms:CreateGrant`, `iam:PassRole`);
buldoz-aws `test-infra/policies.py` and its fix history. Policy Troubleshooter
v3 (`iam:troubleshoot`, allow and deny policies) from Google's reference
index only. Everything marked ◆ in the GCP and Azure sketches, and the AWS
points marked ◆, are unverified.
