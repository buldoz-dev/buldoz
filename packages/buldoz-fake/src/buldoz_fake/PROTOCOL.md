# Fake cloud daemon protocol

The fake cloud ([docs/plan/step4-wire-protocol.md](../../../../docs/plan/step4-wire-protocol.md))
owns every fake object. The fake provider plugin calls `cloud.*`; test
harnesses call `control.*`. Behaviour is driven by the fake registry bundle
([docs/specs/m0/fake-registry](../../../../docs/specs/m0/fake-registry/README.md)).

```
python -m buldoz_fake.daemon --socket <path> --registry <bundle-dir>
```

Unix socket, one thread per connection, any number of connections. Framing
as store-rpc: 4-byte big-endian length + UTF-8 JSON, both directions;
requests are answered in order on a connection.

```
request  {"id": 1, "method": "cloud.create", "params": {...}}
response {"id": 1, "result": ...}
       | {"id": 1, "error": {"class": "AlreadyExists", "code": "...", "message": "...", "retry_after"?: 0.5}}
```

`class` is the 05 error taxonomy (`Transient`, `Throttled`, `AlreadyExists`,
`PreconditionFailed`, `DependencyViolation`, `OperationInProgress`,
`NotFound`, `Invalid`, `Forbidden`, `QuotaExceeded`, `Fatal`); `code` is the
fake's own (`ReadOnlyProperty`, `TagsNotAccepted`, `NoListApi`, …).
Protocol misuse: `Fatal`/`BadRequest`.

## Common shapes

- `instance` = `{partition?, account, region}` — the backend instance
  (`partition` defaults to `fake`). Types whose registry `identity.location`
  is `global` live per account (region stored as `-`).
- `identifier` = the type's primary identifier values, e.g. `{"Id": "tagged-0000000a"}`.
- **View** (what reads return):
  `{pid, type, identifier, properties, etag, created_at, status}`.
  `properties` never contain write-only properties nor generated secrets;
  tags are in the type's tag property (`list_kv`). `pid` =
  `fake/<partition>/<account>/<region|->/<type>/<url-encoded primary values joined by |>`.
  `status`: `available`, or `creating`/`updating`/`deleting` while an LRO runs.
- **Mutation result**: `{"done": View}` or `{"pending": {token, identifier, pid}}`
  for operations the registry lists in `lro`. `create`'s `done` also carries
  `generated: {attr: value}` — generated secrets, returned **only** there.

## cloud.*

| Method | Params | Result / errors |
|---|---|---|
| `whoami` | `credentials: {account, principal?, partition?}` | `{principal, identity: {partition, account}}`; no account → `Forbidden` |
| *(every op)* | `auth?: {phase, credentials}` | who calls (step 12): stripped by the daemon before the op; logged as `principal`/`phase` (`null` credentials = `ambient`). Refused, and logged with `error`: a `deny_credentials` principal (`Forbidden`/`AccessDenied`), an expired session (`Transient`/`ExpiredToken`), credentials of another account than `instance`'s (`Forbidden`/`AccessDenied`) |
| `config` | `instance?` | `{extension: bool, profile, owned_types: bool, observe_progress: bool, update_applied?: bool, permissions, permissions_inject, impure_functions, function_hashes}` — what the provider reads to decide its mode, tag rules, whether it serves the tag index, whether it declares `capabilities.observe_progress`, whether `update` takes `applied` (a cloud without the key never gets it) and what it serves of the permissions capability (`on`\|`off`\|`render_off`\|`check_off`; 18, M7.2); which of its functions answer impurely and which `Describe` entry hashes it overrides (20, FN3: `control.functions`) |
| `create` | `instance, type, properties, client_token?` | mutation result. `Invalid`: unknown/invalid property (registry schema), read-only given, tags on a type without `tag_on_create`, composite property outside the `create` step, unknown parent. `AlreadyExists`: natural key taken. Same `client_token` on a `client_token` type → the existing object (different parameters → `Invalid`/`IdempotentParameterMismatch`) |
| `read` | `instance, type, identifier` | View; `NotFound` |
| `update` | `instance, type, identifier, properties, step?, etag?, applied?` | mutation result. Patch semantics: given keys set, `null` removes (back to the registry default if any). `applied`: the request's `prior.applied` when known, sent only to a cloud whose `config` says `update_applied` (05 § apply, Nested members): for a cloud that keeps the nested members it is not sent. The fake says so and ignores it: it replaces each given property whole. Composites: `step` required and `properties` ⊆ the step's `covers`; an absent covered property is reset. `Invalid` on create-only change, read-only given, tags on a `tag_api: separate` non-composite type. `PreconditionFailed` on etag mismatch; `OperationInProgress` during an LRO |
| `delete` | `instance, type, identifier, step?` | mutation result (`done: {pid, deleted}`); `step: "empty"` for composites with that optional delete step (`done: {pid, emptied}`). `DependencyViolation` while collection children exist |
| `tag` / `untag` | `instance, type, identifier, tags` / `keys` | mutation result; tag rules of the instance's profile |
| `list` | `instance, type, selector, next_token?` | `{items: [View], absent: [identifier], done: true, next_token?}`; a listing selector split in pages (`control.list_pages`) answers `next_token` on every page but the last (those pages empty), the caller sends it back for the next page; exactly one selector among the type's `observe.selectors`: `by_ids: [identifier]`, `by_owner: {tags: {k: v}}`, `children_of: {parent_id, parent_type?}`, `by_natural_key: [{prop: value}]`, `unowned_since: {since, marker_prefixes?}` (objects without any tag key starting with `buldoz:`/`buldoz-` created at or after `since`), `inventory: {by_ids?, tags?}` (any bulk type: objects without those markers, step 12). Types with `observe.bulk: false` → `Invalid`/`NoListApi` |
| `poll` | `token` | `{"pending": {..., polls_left}}` until the configured number of polls is consumed, then `{"done": View}` (or `{"done": {pid, deleted}}`) — repeated polls keep answering the result |
| `put_secret` | `uri, value, tags?` | `{version}` (sinks, 15 § Sinks) |
| `get_secret` | `uri` | `{value, tags, version}`; `NotFound` |
| `kms_wrap` / `kms_unwrap` | `key_uri, plaintext` / `wrapped`, `context` | `{wrapped}` / `{plaintext}`: AES-GCM under a per-URI fake key, the context as associated data; a mismatched context fails (step 14) |
| `secret_meta` | `uri` | `{exists, tags?, version?}`, never the value (recover of a `sink` entry) |
| `events` | `instance, cursor?="", types?` | `{events: [{seq, pid, kind: changed\|deleted, at}], cursor, cursor_expired}`: **out-of-band** changes (`control.mutate`/`control.delete`) of the instance's objects after `cursor` (05 § events); empty cursor → the current cursor, no events; a cursor older than `events_expire` → `cursor_expired: true` |
| `owned_types` | `instance, tags: {k: v}` | `{types, complete_for}`: the tag index (05 § owned_types, proposal; AWS: the Resource Groups Tagging API), one call for every type: `types` = types holding an object of the instance (its global scope included) carrying every `tags` pair, `complete_for` = every type with a tag property except the `control.owned_types` `incomplete` ones. Logged, faults and the `read` throttle apply; switched off → `Invalid`/`NoTagIndex` |
| `find_by_token` | `instance, type, client_token` | `{items}`: objects created with that idempotency token (client-token types; EC2's `client-token` filter) |
| `simulate` | `principal, requirements` | `{principal, results: [{index, decision, denied_by?, reason, missing_context}]}`: each neutral requirement against `principal`'s `enforce_permissions` document (no document: `allowed`; a statement with the action, a selector covering the requirement's and a subset of its conditions: `allowed` — a marker guard `request_tag_keys disjoint` counts as met when the requirement writes no `request_tag` on those keys (M7.3); else `denied`, `not_granted`); `check_answer` rules first; under enforcement the caller needs `fake:SimulatePrincipalPolicy`. Behind the provider's `CheckPermissions` (18, M7.2) |

## control.*

| Method | Params | Effect |
|---|---|---|
| `mutate` | `pid, patch` | out-of-band change (drift); recomputes derived/provider-computed attributes |
| `delete` | `pid` | out-of-band delete |
| `create` | `instance, type, properties` | out-of-band create (foreign resources): no tag-on-create restriction, not logged, no faults |
| `fail` | `op, error, type?, address?, times?=1, step?` | next matching calls fail with `error` (a class name or `{class, code?, message?, retry_after?}`); `address` matches the value of a tag whose key ends in `address` (the encoded address marker) on the request or the object; `step` matches an update's composite step; `created` (◆, `op: create` only): the object is made first, then rolled back (deleted) and the error returned — a provider whose wait saw the new object fail (engine 05 § apply) |
| `lose_response` | `op, type?, times?=1` | perform the call, then answer `Transient`/`ResponseLost` (C2 without a crash) |
| `crash_at` | `point` (`C2`\|`C3`), `op?, type?, times?=1` | after the matching call is performed (`C3`: only if it returned `pending`), **hold** its response and publish an event |
| `wait_event` | `timeout?=10` | next held-response event `{id, point, op, type, client_token, pending, done_pid}` or `null` |
| `release` / `abandon` | `event_id` | deliver the held response / close the caller's connection without answering |
| `lag` | `type, reads, results?=false` | after each write, the next `reads` reads of that object return its previous state (`NotFound` for a create); `results`: an update's or tag's own result too (counts as one of those reads), as a provider reading back from a stale replica |
| `missing` | `type, property, step?, results?=1, reads?=0` | a replica that has not got `property`: the next `results` update results of `type` (of composite step `step` when given) lack it, then the next `reads` reads (`read`, `list`) of that object: S3 answering `NoSuchLifecycleConfiguration` to the cors step's read-back right after the lifecycle step's put, and to the next run's reads (buldoz-aws nightly of 12-24, engine EN-58); `calm` clears every rule |
| `propagation` | `type, property, seconds, error?=Invalid` | a create of `type` whose `property` names an object (an identifier value or its `Arn`) created less than `seconds` ago fails with `error` (a class name or `{class, code?, message?}`; default code `NotYetUsable`), however often sent: an IAM role a Lambda function cannot assume yet (real AWS 12-19, engine EN-56); `seconds: null` clears; `calm` clears every one |
| `list_lag` | `type, lists` | a created or retagged object is missing from the next `lists` searches that match it (`list` with any selector but `by_ids`, `find_by_token`) while reads see it: a tag index behind the object store (SQS `ListQueues`, M4 night of 12-16) |
| `throttle` | `family` (`mutate`\|`read`\|`*`), `rate` (per second, `null` clears) | token bucket; over the rate → `Throttled` with `retry_after = 1/rate` |
| `lro` | `type, polls, ops?` | polls before an LRO completes (default 2); `ops`: which of `create`/`update`/`delete` answer `pending` for `type` (default: the registry's `lro`) |
| `lose_operation` | `error?=Transient, op?, type?, times?=1, outcome?=completes, anonymous?=false` | the next `times` long-running operations (of `op`/`type`) are lost: every `poll` of their token answers `error` (a class name or `{class, code?, message?, retry_after?}`; default code `OperationLost`) — a provider restarted and forgot the request, Cloud Control's `FAILED` with a retryable `ErrorCode`. `outcome`: `completes` (the cloud finished it: a create's object available, a delete's gone) or `fails` (`create`/`delete` only: it left nothing — the create's object removed, the delete's object back to available). `anonymous`: the operation's `pending` answers carry no `identifier`/`pid` (engine 05 § poll, EN-51) |
| `owned_types` | `on?=true, incomplete?` | serve the tag index (`cloud.config` reports it, the provider's `Describe` declares `capabilities.owned_types`) and leave the `incomplete` types out of its `complete_for`; `BULDOZ_FAKE_OWNED_TYPES=off` starts the daemon with it off |
| `observe_progress` | `on?=true` | the provider's `Describe` declares `capabilities.observe_progress` (05 § observe, silence timeout; on by default; the SDK's `ObserveBatch` sends a `Progress` after every call); off: an older provider, its `ObserveBatch` stream keeps the call timeout as a whole |
| `list_pages` | `pages, type?` | listings (`by_owner`, `children_of`, `unowned_since`, `inventory`) of `type` (every type when omitted) answer in `pages` pages, all but the last empty (`next_token`); with `latency(op=list)` each page takes that long: a long listing that keeps progressing; `null`/`1` clears |
| `latency` | `op, seconds, times?` | every `cloud.<op>` call takes `seconds` more, outside the cloud lock (concurrent callers overlap); with `times`, only the next `times` calls; `0`/`null` clears |
| `inflight` | `reset?=false` | `{op: peak}`: the most `cloud.<op>` calls received and not yet answered at once since the last reset (`reset`: count again after answering) |
| `profile` | `instance, name` (`aws`\|`azure`\|`gcp`) | tag rules (03 § Ownership codec): count, key/value length and charset |
| `extension` | `on, instance?` | the flag `cloud.config` reports (whole daemon or one instance) |
| `stable_computed` | `type, on?=true` | provider-computed attributes of `type` stop changing on writes (by default they change on every write, PL-09; stable: PL-08) |
| `returns_existing` | `type, on?=true` | a create of `type` (a natural key) whose object already exists with the same attributes (tags aside) answers that object, as made, instead of `AlreadyExists` (SQS `CreateQueue`); different attributes still answer `AlreadyExists`. A behaviour, not a fault: `calm` keeps it |
| `respell` | `type, property, how?` | reads and mutation results return `property` of `type` spelled `how` (`upper`, `lower`, `cidr`, `reverse`, `trailing_dot`, `json_spaced`, `omit:<key>=<value>`: every nested `<key>` holding `<value>` left out, as AWS Budgets leaves out `ThresholdType: PERCENTAGE`): an equivalent value, the stored one unchanged; `how: null` clears (RG-07 post-apply check) |
| `events_expire` | — | drop the change history: every cursor handed out so far is expired |
| `kms_restrict` | `principal, stacks` | `kms_wrap`/`kms_unwrap` by `principal` refused (`Forbidden`) unless the context's `stack` is listed; `stacks: null` clears (SC-10) |
| `deny_credentials` | `principal` | every later call with that principal → `Forbidden`/`AccessDenied` |
| `expire_credentials` | `session, after?=0` | credentials carrying `session` expire after `after` more calls → `Transient`/`ExpiredToken` |
| `enforce_permissions` | `principal, document?` | every later call by `principal` is authorized against `document` (a `fake-document` `{version: 1, statements: [{action, resource, conditions}]}`, its rendered form, or a list of either): each action the call needs (`api_calls` of its operation, `fake:Update<Type>` for an update the entry lists none for, the untyped `fake:GetResources`, `fake:ListEvents`, `fake:GetSecretValue`, `fake:PutSecretValue`, `fake:DescribeSecret`, `fake:Encrypt`/`fake:Decrypt`) on its resource `fake:<account>:<Type>/<ids>` must be granted by a statement whose conditions hold: request tags and tag keys as sent, the object's tags as they are (a missing object: `resource_tag` skipped), the KMS context (`native fake:EncryptionContext/<k>`). Refused → `Forbidden`/`AccessDenied`, logged with `action`, `resource`. `document: null` = allow all (default) (18, M7.2) |
| `permissions` | `mode?=on, inject?` | the provider serves the permissions capability (`on`), not at all (`off`: registry fallback), or without render / check (`render_off`, `check_off`); ◆ `inject: {phase, action, …}`: a requirement (labels `write` by default) added to every `Permissions` answer of that phase (the phase-violation tests) |
| `check_answer` | `match?, decision, denied_by?, reason?, missing_context?` | force the `simulate` decision of every requirement whose fields equal `match`'s; no `match`: forget them all |
| `functions` | `impure?, hashes?` | provider functions (20, FN3): `impure` = the function names (bare or `fake::` refs) whose result changes at each call (a counter mixed into it: the purity kit must fail naming them, FN-09), `[]` clears; `hashes` = `{ref: hash}` the provider's `Describe.functions` names instead of the entry's hash (FN-11), a null hash restores it. Returns `{impure, hashes}`; `reset` clears both. The provider evaluates its functions itself (no cloud call): it reads `config` once per `CallFunctions` batch, per `CallFunction` in plain mode |
| `calls` | `since?=0` | call log `[{seq, op, type, step, client_token, args_digest, at, principal, phase, selector, needs, error?, action?, resource?}]` (`selector`: the `list` selector kind, `by_owner`, `by_ids`…; `needs`, while some principal is held to a document: `[{action, resource}]` the call needed, `resource` null for lists; `action`/`resource`: what an `AccessDenied` refused; out-of-band and control calls are not logged) |
| `objects` | `type?` | every object with hidden fields (`write_only`, `all_properties`) — inspection only |
| `reset` | — | empty cloud, rules, log; held responses are abandoned |
| `settle` | — | time passes (between two simulation steps, docs/plan/simulation.md): lagging reads and searches catch up, every operation in flight completes as its last poll would; the rules stay |
| `calm` | — | the faults stop, the objects stay: `settle`, and the fail/lose/crash rules, `lag`/`list_lag`/`missing`, throttles, latencies, `list_pages` and `lro` lengths cleared (the simulation's final phase) |
| `ping` | — | `{pid}` |

Crash-point protocol (backend-side C2/C3, 07 § Fault hooks): the harness sets
`crash_at`, starts the engine, long-polls `wait_event`, `SIGKILL`s the engine
when the event arrives, then calls `abandon` (or `release` to let a still
living caller read the answer).
