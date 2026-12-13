# M3: Cloud Control path and fault-injection proxy

Status: **done (first slice)**, branch `m3/cloudcontrol-faults`. Builds on M2
(docs/plan/m2-aws.md): the native AWS provider on Floci.

## Scope

1. **Cloud Control path** in the AWS provider: long-running operations
   (`Pending` + LRO token, `Poll`, resume after a crash from the journaled
   token), chosen per type by the backend config.
2. **Fault-injection proxy** (`packages/buldoz-faultproxy`): an HTTP proxy in
   front of Floci (or any AWS-shaped endpoint) injecting throttling, 5xx,
   connection cuts, held responses and long-running operations, driven by a
   control API from tests.
3. **Conformance scenarios** (`conformance/aws/test_faults.py`) driving the
   real engine through the proxy.

Out of scope: Cloud Control updates (Floci has none, see below), Cloud
Control reads/lists, real AWS (M4 nightly).

## Floci Cloud Control (2.6.0), measured

Probed with botocore 1.44.19 against `floci/floci:2.6.0`.

| Call | Result |
|---|---|
| `CreateResource` | async: `IN_PROGRESS` + `RequestToken`; `DesiredState` honoured (SQS attributes, tags) |
| `GetResourceRequestStatus` | `SUCCESS` almost at once (0–1 poll, < 0.1 s) with `Identifier` + `ResourceModel`; unknown token → `RequestTokenNotFoundException` |
| `DeleteResource` | `SUCCESS` at once |
| `UpdateResource` | `UnsupportedOperation` for every type tried |
| `GetResource` | works, but no `Tags` in the model (SQS: `QueueName`, `Id` only) |
| `ListResources` | VPC, Subnet, SecurityGroup, IAM Role, S3 Bucket only; SQS Queue and SecurityGroupIngress → `UnsupportedActionException` |
| `ListResourceRequests`, `CancelResourceRequest` | unsupported |

Create + delete verified for SQS Queue, EC2 VPC (0.06 s), IAM Role (0.05 s),
S3 Bucket (0.00 s). Identifiers are the native primary identifiers (SQS: the
queue URL, same form as `CreateQueue` returns).

Gaps that matter:

- **`ClientToken` is not an idempotency key**: the same token gives a new
  request token (and here a `FAILED` second create, SQS deduplicating by name).
  Real AWS deduplicates; the engine does not rely on it (it identifies before
  re-sending a create of a type without client-token idempotency).
- **Failures carry no `ErrorCode`**: an invalid `VisibilityTimeout` ends
  `FAILED` with `ErrorCode` absent and a misleading message ("CreateResource is
  not supported for AWS::SQS::Queue"). The provider classifies a missing code
  as `Fatal` (never guessed retryable).
- **Operations finish at once**, so Pending/Poll/crash can only be tested with
  the proxy's `lro` fault holding them `IN_PROGRESS`.

## Cloud Control path (buldoz_aws)

- **Opt-in per backend** (proposal, Describe `config_schema`):
  `{"api": {"AWS::SQS::Queue": "cloudcontrol"}}`, `"*"` = every supported type.
  Default `native`: M2 behaviour unchanged. A type named explicitly but not
  supported is refused (`Invalid`), `"*"` skips unsupported types.
- **Supported** (`cloudcontrol.SUPPORTED`): SQS Queue, EC2 VPC, IAM Role — the
  types whose create and delete were verified and whose identifier maps 1:1.
  S3 Bucket works on Floci but is composite (its create step covers two
  properties; the other steps stay native): left out of this slice.
- **create / delete** go through `CreateResource` / `DeleteResource`;
  update, read, list, tag/untag stay native (Floci has no Cloud Control update;
  `GetResource` has no tags).
- **Desired state** = the registry's (CloudFormation-shaped) properties + `Tags`
  (ownership markers included: tag on create). Driver hook `cc_desired`
  (SQS drops `FifoQueue=false`, like `CreateQueue`). `ClientToken` = the
  engine's client token.
- **Result**: a terminal first event resolves at once; otherwise `Pending`
  with token `cc1:` + base64url(JSON{partition, account, region, op, type,
  request token, identifier for deletes}). `Poll` decodes it: no state in the
  provider, survives restarts (05 § poll, proposal).
- **SUCCESS on create**: read back natively; if the object lacks our markers
  it predates the call (SQS returns an existing same-name queue) →
  `AlreadyExists`, never claimed.
- **FAILED**: `ErrorCode` (HandlerErrorCode) → 05 class
  (`cloudcontrol.ERROR_CLASSES`); none → `Fatal`. API-level Cloud Control
  exceptions added to `errors.EXACT`.
- Describe: `capabilities.lro = true`. The plain tfplugin6 surface already
  polls LROs itself.

## Fault proxy (buldoz_faultproxy)

Stdlib only (`ThreadingHTTPServer` + `http.client`). Forwards every request
unchanged (Host header kept, so SigV4 signatures stay valid), parses the
service from the SigV4 credential scope and the action from `X-Amz-Target`,
the form/query `Action`, or S3 method + subresource (`CreateBucket`,
`PutBucketTagging`, …). Runs in-process (`FaultProxy`) or as a process
(`python -m buldoz_faultproxy --upstream URL --port-file F`).

Control API on the same port, `/__faults/…` (`FaultClient`):
`POST rules`, `GET rules`, `DELETE rules`, `POST release {id?}`,
`GET log?since=`, `POST wait {timeout}` (next event).

Rules: `match {service, action (or list), method, path_contains,
body_contains}`, `times` (default 1, -1 = always), `skip`. Fault kinds:

| Kind | Effect |
|---|---|
| `error` | AWS error body in the request's protocol (JSON `__type` + `x-amzn-ErrorType`, EC2 `<Response><Errors>`, query `<ErrorResponse>`, S3 `<Error>`); default code per status (429 → `ThrottlingException`/`RequestLimitExceeded`/`Throttling`/`SlowDown`). `forward: true` = applied upstream, error to the client |
| `reset` | TCP RST, no answer; `forward: true` = after the upstream applied it ("the create succeeded, the response was lost") |
| `delay` | wait `seconds` then forward |
| `hold` | park the request (`when: before|after` the upstream) until released; raises an event |
| `lro` | rewrite Cloud Control `CreateResource`/`UpdateResource`/`DeleteResource`/`GetResourceRequestStatus` answers to `IN_PROGRESS` for `polls` status reads per request token, or until released; event on a token's first rewrite. Other rules win over `lro` on the same request |

The log records each request's service, action, status, upstream status, the
rule applied, and for Cloud Control the request and client tokens.

## Scenarios (conformance/aws/test_faults.py)

| Test | Fault | Checked |
|---|---|---|
| throttling, Cloud Control | 429 ×3 on `CreateResource` | `throttled = 3`, AIMD rate below declared, 4 calls with **one** client token, one queue |
| throttling, EC2 | `RequestLimitExceeded` ×2 on `CreateVpc` | retried, one VPC |
| 5xx | 503 ×2 on `CreateQueue`; 500 ×2 on `GetResourceRequestStatus` | Transient retries on the create and on the poll |
| cut after create ×4 | reset after forward on `CreateQueue`, `CreateVpc`, `CreateResource` (queue, VPC) | one object; for the VPC (no client token, no natural key) found by its markers before any second create (`identified_existing = 1`) |
| cut between create and tag, transient | reset on `TagQueue` (SQS made create-then-tag by a test bundle) | retry finds the untagged queue by natural key, tags it; one queue |
| cut between create and tag, persistent | `AccessDenied` on every `TagQueue` | run fails, the queue is **recorded** in its row (not leaked); next run restores the markers |
| LRO crash, create and delete | `lro` hold; engine SIGKILLed after journaling and polling | open entry `pending` with the same request token; `recover` polls **that** token only, sends no new create/delete; row live / gone; plan empty |
| LRO token unknown | `RequestTokenNotFoundException` on every poll | `recover` falls back on identify (ownership tags), row live |

The create-then-tag case needs a test bundle: none of the 7 AWS types lacks
tag-on-create (S3 tags in `CreateBucketConfiguration`). The fixture rewrites
the SQS entry with `tag_on_create: false` and `write_bundle`.

## Decisions (proposals, for review)

1. Cloud Control is **opt-in per backend and type**, native by default; only
   create/delete use it until Cloud Control update is testable.
2. The **LRO token is self-contained** (05 § poll amended): no provider state.
3. A Cloud Control **FAILED without ErrorCode is `Fatal`**.
4. A Cloud Control create that lands on an object **without our markers is
   `AlreadyExists`** (same rule as the native SQS driver).
5. Proxy rule precedence: non-`lro` rules first.

## Status / not yet

- Engine: no bug found; every scenario passed against the M2 engine
  unchanged.
- Not yet: Cloud Control update (M4 on real AWS), S3 Bucket and the other
  types through Cloud Control, real-AWS `ClientToken` idempotency (M4),
  delete-side faults beyond the LRO crash, `delay`-based deadline tests.
