# 12 — Front-end

What a Buldoz program looks like, and how a front-end turns it into IR
([01](01-ir.md)) inside the sandboxed synth ([06](06-synth-rpc.md)). A
front-end only builds the graph: it never talks to a cloud and never writes
state; everything it learns from outside comes through the synth RPC.

- **Part A** is the **language-neutral contract** every front-end follows
  (Python first, TypeScript next). The engine enforces it on the IR, and the
  language-neutral cases of [A8](#a8-language-neutral-cases) check each
  front-end against it.
- **Part C** is the **TypeScript/JavaScript binding** (Deno), in
  buldoz-dev/buldoz-javascript.
- **Part B** is the **Python binding**. **Decided:** its surface follows
  Pulumi's (names, options object, components, `Output`), because that is
  what people and AI models already write; property names follow
  CloudFormation in snake_case, like `pulumi-aws-native` and AWS CDK L1.

**(proposal)** for the details. The choices most worth challenging are
marked ◆.

---

# Part A — Language-neutral contract

## A1. Runtimes

`[project] runtime` in `buldoz.toml` ([13](13-cli-config.md)) selects the
front-end: `python` or `deno` (TypeScript and JavaScript, [Part C](#part-c--typescript-and-javascript-binding)).
The synth host picks the process from the entry's suffix (`.py`; `.ts`,
`.mts`, `.js`, `.mjs`), so both stay one command line away from each other.
One program per stack; stacks in different languages read each other
through [16](16-remote-values.md).

| Concern | Python | TypeScript / JavaScript (Deno) | Compiled languages (later) |
|---|---|---|---|
| Synth guard | PEP 578 audit hook | Deno permissions ([06 § Process model, Deno](06-synth-rpc.md#process-model-deno)) | OS isolation (Landlock + seccomp) |
| Channel | inherited socket, fd 3 | two inherited pipes, named by `BULDOZ_SYNTH_IN` / `BULDOZ_SYNTH_OUT` | inherited socket |
| Resource classes | built from the registry bundle at import | built from the registry bundle at run time (a Proxy per namespace) | generated |
| Origin | stack inspection | `Error().stack` (V8 frames, TypeScript lines) | `runtime.Caller` and equivalents |

The guard is a determinism aid in every language, not a security boundary
([06 § Sandbox](06-synth-rpc.md#sandbox)).

## A2. Addresses

A resource's address ([01](01-ir.md#address)) is built from its **name**,
optional **key**, and its **parent components**:

```
address = parent-component segments joined by "/"  "/"  name [":" key]
segment = component name [":" component key]
```

A component's segment has the same form as a resource's: its name, and its
key when it has one ([B5](#b5-components); a keyed `group()` or
`ComponentResource`), so `site:eu/bucket` is the bucket of the `eu`
instance of component `site`.

- Name charset is relaxed to what people (and Pulumi code) actually write:
  `[A-Za-z0-9][A-Za-z0-9_.-]*`. The grammar of [01](01-ir.md#address) is
  updated accordingly; the ownership codec copes with any of it
  ([03](03-state.md#ownership-codec-per-backend)).
- An invalid name is an error at the call, never mangled: a silently
  rewritten address would destroy and recreate the resource.
- Duplicate address → error naming both origins.

## A3. Tokens

The only way a reference (or secret) travels through a language's string
machinery is as a token:

```
token = U+E000 "bdz:" index ":" check U+E001
index = 1*DIGIT          ; position in this synth's token table
check = 8HEXDIG          ; lowercase, first 4 bytes of HMAC-SHA256(run_key, index)
```

- `run_key` is random per synth run and never leaves the process; the IR
  never contains a token, so it stays deterministic.
- On emit, every string in properties is scanned: well-formed tokens are
  split into an `interp` (a string that is exactly one token becomes the bare
  value); a lone U+E000/U+E001, a token with a bad check, or the bare pattern
  `bdz:\d+:[0-9a-f]{8}` → **mangled token** error with the property path and
  origin. The engine re-checks this on every IR it loads.
- Tokens are invalid in map keys, names, keys, component names and config.

## A4. Deferred functions (`apply`)

A program often needs a function of a value that is not a literal at synth
(the ARN of a bucket inside a policy document). Every front-end offers an
`apply(value, fn)` operation with this contract:

1. **Known at plan time → run for real.** The front-end asks the engine
   (`known` RPC, [06](06-synth-rpc.md)) whether the value is known. It is when
   it can be computed without applying anything: a literal, a value derived
   by partial evaluation (ARN from partition, account, region and name), an
   autoname ([A5](#a5-autonaming)), or an attribute of an existing resource
   in state that this plan will not change. Then `fn` runs on the real value
   and its result goes into the IR as a literal. The IR records the read in
   `known_reads` (address, path, value hash). A property the program itself
   set to a literal is known without asking the engine (and is not recorded).
2. **Not known (a resource created or replaced in this plan) → trace.** `fn`
   runs once with a token in place of the value. A result that carries the
   token intact (string building, JSON documents) becomes an `interp`. A
   result where the token was inspected (split, sliced, parsed, compared) is
   a mangled token or an exception → error with the origin and two ways out:
   `cel()` for a lazy expression, or applying once so the value becomes
   known. Rule applied: **every unknown input must reach the result intact**;
   a result that does not carry one of them (e.g. `len(v) > 3`, or a function
   that ignores the value) is treated as inspection too.
3. **Plan check.** The planner verifies every `known_reads` entry: if the
   action planned for that resource changes the attribute read (an update of
   it, a replace), the plan fails with "apply() at main.py:42 used
   net/vpc.VpcId, which this plan changes; split the change or use cel()".
   The rows read are pinned like any row ([08](08-plan.md#preconditions)).

Rule users can remember: **an `apply` function may inspect anything that is
known before the apply starts.** `fn` must be pure; it runs once per synth.

## A5. Autonaming

When a program omits a type's naming property (`bucket_name`, `queue_name`,
`role_name`…), the front-end emits an `autoname` value instead of failing:

```json
{ "$t": "autoname", "prefix": "orders", "suffix_len": 7 }
```

- The registry declares, per type, the naming property, its charset, case,
  maximum length and any fixed ending such as `.fifo` (`autoname` in [11](11-registry-format.md#per-property-metadata-additions-to-02));
  types without one have provider-assigned identities and need nothing.
- The front-end's `prefix` is the logical resource name sanitized to the
  property's rules: case applied, characters outside `charset` replaced by
  `-` (dropped when `-` is not allowed), runs of `-` collapsed, cut so that
  `prefix-<suffix>` plus the `ending` fits `max_len`. Room for `ending` is
  always reserved (its CEL `when` is the engine's to evaluate; a prefix one
  ending shorter is always valid). A name with nothing left is an error.
- The **engine** resolves it at plan (`buldoz_engine.autoname`):
  `prefix + sep + suffix [+ ending]` where
  `suffix = base32(sha256(JCS([store_id, stack, address, generation])))`,
  lowercase, no padding, first `suffix_len` characters (uppercased when the
  property's `case` is `upper`); `sep` is `-` when the property's charset
  allows it, else empty; `ending.text` is appended when its CEL `when` holds
  over `{props, partition, account, region}`. The result is checked against
  `max_len` and the charset; the front-end already truncated the prefix,
  never the suffix. Vectors: `conformance/fixtures/autoname/vectors.json`.
- `generation` is stored on the resource row ([03](03-state.md#resources)),
  starting at 0, incremented on every replace: the replacement gets a new
  name, so **create-before-destroy works** for autonamed resources.
- An existing row (or the source row of a move, [14](14-stack-moves.md))
  keeps its applied name: renaming an address through an alias does not
  rename the cloud object.
- The resolved name is known at plan time: identity, ARNs and `apply` on it
  behave like any literal.

## A6. Resource options → IR

Every front-end exposes the same options; Part B gives the Python names.

| Option | IR |
|---|---|
| protect | `lifecycle.protect` |
| retain on delete | `lifecycle.retain_on_delete` |
| ignore changes (own property paths) | `lifecycle.ignore_changes` |
| replace on changes (own property paths) | `lifecycle.replace_on_paths` |
| replacement trigger (any value) | `lifecycle.replace_on` |
| delete before replace | `lifecycle.create_before_destroy = false` |
| depends on (resources; a component stands for the resources under it, [B5](#b5-components)) | `lifecycle.depends_on` |
| custom timeouts | `lifecycle.timeouts` |
| aliases | `aliases` |
| import (adopt) | `adopt`; `import_=Adopt(identifier, if_missing="create", takeover=True)` (Buldoz extension) sets `if_missing`/`takeover` ([01](01-ir.md#adopt)) |
| parent | address prefix |
| provider | `backend` |
| additional sensitive outputs | marks the listed attributes sensitive ([15](15-secrets.md#sensitivity)) |

Default replacement order ◆: **create-before-destroy**, like Pulumi, when the
identity is provider-assigned or autonamed; **delete-before-replace** when
the program sets a natural-key name literally (two objects cannot share it);
the plan says which and why.

## A7. Errors

Every error carries the origin (file, line, column, user stack) and, when a
construct exists elsewhere but not in Buldoz, a hint naming the Buldoz
way ([B9](#b9-differences-from-pulumi)).

Every user error also carries a **code**, the same in every language, sent
as `code` on the `log` record of the failure ([06](06-synth-rpc.md#methods-synth--engine);
the message stays the language's own). The cases of [A8](#a8-language-neutral-cases)
expect these codes:

| Code | The program… |
|---|---|
| `fe.invalid_name` | gave an invalid resource / component / stack name or key, or an address longer than 256 |
| `fe.unknown_in_name` | built a name, key, component name, provider config or tag key from a value known only at apply |
| `fe.token_in_map_key` | used such a value as a map key |
| `fe.mangled_token` | altered a token (case change, slicing, encoding) |
| `fe.not_a_string` | turned a combination of values (`all`) or a structure holding unknowns into text |
| `fe.unknown_at_synth` | inspected a value known only at apply outside `apply` (truth value, comparison, length, iteration, number), a function result among them when an argument is such a value ([A10](#a10-function-calls)) |
| `fe.apply_inspected` | inspected such a value inside a traced `apply` ([A4](#a4-deferred-functions-apply)) |
| `fe.unknown_property` | named a property, attribute or nested key the type does not have |
| `fe.missing_required` | omitted a required property (or the source of a derived identifier) |
| `fe.invalid_value` | gave a literal the schema refuses (type, enum, pattern, length, bounds), or called a function with the wrong number of arguments (or, in Python, an unknown keyword), or gave `templatefile` a file synth cannot read as UTF-8 ([A10](#a10-function-calls)) |
| `fe.read_only` | set a read-only property |
| `fe.unordered_collection` | gave a set where the IR needs an ordered list |
| `fe.ownership_tag` | set a `buldoz:` / `buldoz-` tag |
| `fe.no_provider`, `fe.ambiguous_provider`, `fe.wrong_provider`, `fe.duplicate_provider` | left the backend of a resource undecidable or wrong |
| `fe.unsupported` | used a Pulumi construct Buldoz does not have (option, credentials in the program, remote component, async `apply`) |
| `fe.invalid_option` | gave an unknown or ill-formed option, a node-only option to a component, or a component in the `depends_on` of a resource or component declared inside it ([B5](#b5-components)) |
| `fe.duplicate_address`, `fe.duplicate_component` | declared an address or a component twice |
| `fe.invalid_export` | gave an invalid or duplicate export name |
| `fe.sensitive_literal` | put a sensitive literal where it would be stored in clear (export, replacement trigger) |
| `fe.sensitive_function_arg` | passed a sensitive value (a secret ref, a secret config value, a value marked or derived from one) to a function call ([A10](#a10-function-calls), [20 § Sensitivity](20-provider-functions.md#sensitivity)) |
| `fe.not_referencable` | read an attribute that is recorded but not referencable (`bdz.Command`'s `stdout` / `stderr`, [19](19-project-providers.md#bdzcommand-the-first-built-in)) |
| `fe.config_missing`, `fe.config_type` | read a missing configuration key, or one of the wrong type |
| `fe.no_registry`, `fe.invalid_data_source`, `fe.invalid_move`, `fe.not_in_synth` | used a namespace without a bundle, a malformed data source, a malformed `moved_out`, or the API outside synth |
| `fe.already_set` | configured a compound property twice ([A9](#a9-compound-properties)): `set_<prop>` on a property that already has a value (constructor argument, an earlier `set_`, items an `add_` put in it), or `add_<item>` into a list given whole as a value known only at apply |
| `fe.not_a_resource` | gave a property handle ([A9](#a9-compound-properties)) where a resource is expected (`depends_on`, `parent`, `provider`, an address), or asked one for its address or identifier |
| `fe.changed_after_read` | changed a property with `set_`/`add_` after an `apply` (or a `known` question to the engine) read it or a value inside it ([A9](#a9-compound-properties)) |
| `fe.error` | anything else a front-end diagnoses |

Errors the engine answers ([06](06-synth-rpc.md#methods-synth--engine): `LockMiss`,
`LookupFailed`, `InvalidIR`) keep their code; a program that returns
without declaring anything is `NoEmit`. An exception the front-end did not
diagnose (a bug in the program) has no code.

## A8. Language-neutral cases

`conformance/fixtures/frontend-cases/<case>/` (◆ canonical here, in the
engine repository) states, once for every language, what a front-end must
produce:

- `case.json`: `summary`, `covers` (07 ids), `program` (what the program
  declares, in prose, step by step: each front-end writes it in its
  language), `hello` (`stack`, `project`, `config`, `previous_stacks`: what
  the engine sends), `registries` (the bundles hello names: `"fake"`, the
  fake bundle of `docs/specs/m0/fake-registry`, and `"buldoz"`, the
  engine's built-in functions bundle, for a case calling built-ins: 20),
  `mode`, `answers` (the engine's answers to
  `known` and `stack_read`, in `StaticResolver` form), `lock` (a lock file
  answering lookups), `repeat` (runs that must give byte-identical IRs) and
  `expect`: `{"ir": "expected.ir.json"}` or `{"error": {"code", "origin":
  "entry"}}` (an [A7](#a7-errors) or 06 code; the failure's origin is in the
  entry file).
- `expected.ir.json`: the IR without `program`, `diagnostics`, node
  `origin` and function calls' `origin` (the call site of a `fn` value, 20;
  all language-specific), compared as JSON values.
- JSON is written with sorted keys, 2-space indent and a trailing newline.

Each front-end repository copies the cases byte for byte (its
`vendor/SOURCES.json`, `CONTRACTS_REV`), holds one program per case
(`conformance/<case>/main.<ext>` there) and a runner that synthesizes each
and compares; a case a language cannot express is listed as a skip with the
reason. The engine's own suite runs the pinned buldoz-python programs
through its real synth host (07 § B′), and the buldoz-javascript programs
when Deno and a checkout are at hand.

What stays out of the cases because it is language-specific: the text of a
known non-string value inside a string (01 fixes it, but JavaScript's own
`JSON.stringify` spacing differs from Python's `json.dumps`, so a JSON
helper's output is not compared), the integer/float distinction of
JavaScript numbers (`1.0` is `1`), error messages, origins, and the
`program` block.

## A9. Compound properties

**Decided (12-19).** A type like an S3 bucket carries several compound
settings: versioning, encryption, a public access block (single nested
objects), lifecycle rules, CORS rules (lists). A program configures them in
one of two ways, and both give the same IR:

1. **Nested constructor arguments**, the primary form (Pulumi aws-native,
   CDK L1 props): `s3.Bucket("b", versioning_configuration={"status": "Enabled"})`.
2. **Generated methods on the resource**, from the type's registry entry:
   - `set_<prop>(…)` for each **single nested object** property:
     `b.set_versioning(status="Enabled")`, `b.set_encryption(…)`,
     `b.set_public_access_block(…)`. Callable **once**: a second call, or a
     call for a property the constructor was given, is `fe.already_set`.
   - `add_<item>(…)` for each **list** property: `b.add_lifecycle_rule(…)`,
     `b.add_cors_rule(…)`. Callable any number of times, from anywhere in
     the program (a function, a component given the bucket), until synth
     ends. Items go **after** the ones the constructor or `set_` gave, in
     call order; the list (and, one level down, the object holding it) is
     created when absent.

No method chaining: a method never returns the resource to configure it
further.

**Which methods.** The entry's `methods` field
([02](02-registry.md#type-entry), [11](11-registry-format.md#front-end-methods))
lists them, keyed by JSON Pointer, alongside `names`:

- a top-level object property with declared properties → `set_<stem>`;
- a list property at the top level, or inside such an object (one level
  down: `LifecycleConfiguration.Rules`) → `add_<stem>`;
- read-only properties and the ownership tag property (tags have their own
  map form, [B6](#b6-providers)) get none; deeper paths are set through the
  value given to the method.

The registry build derives every stem: a `set_` stem is the property's name
(`encryption`), an `add_` stem the singular of the path's names joined by
`_` (`/CorsRules` → `cors_rule`, `/Aliases` → `alias`, `/NotificationARNs`
→ `notification_arn`; rules and tables in
[11 § Front-end methods](11-registry-format.md#front-end-methods)). Where that reads badly, the **naming
overlay** names it: an exception in a registry layer's `methods`, keyed like
`names` (`/VersioningConfiguration: versioning`,
`/LifecycleConfiguration/Rules: lifecycle_rule`; `null` removes a method).
It lives in the curated layer next to the type's other hand-written facts
(buldoz-aws: `registry/curated`), and the bundle carries the merged result,
so every front-end reads the same list and none derives names itself.
Method names never collide with each other or with a property name (a
registry build error, rule 10). Stems are in the Python spelling of `names`;
JavaScript writes `setVersioning`, `addLifecycleRule` ([C2](#c2-names)).

**Arguments and checks.** `set_` takes the object (a mapping, or keyword
fields in the program's spelling); `add_` takes the item (a mapping or
keyword fields for an object item, the value itself for a list of scalars).
The value is checked at the call, with the call's origin, exactly like the
same value given to the constructor: names, types, enums, patterns, bounds,
read-only, required keys inside it, sensitivity (a secret given to a method
marks its path in `sensitive_paths`, list index included). One exception: a
**required list that has an `add_` method** may still be empty when its
object is given (`set_lifecycle(transition_default_minimum_object_size=…)`
before any `add_lifecycle_rule`); it is checked when synth ends
(`fe.missing_required`, origin: the resource).

**Return value: a handle.** `set_` and `add_` return a handle on the
property they filled (`b.versioning`, `b.lifecycle_configuration.rules[2]`):

- not a resource: no address, no identifier, no IR node of its own. Given
  where a resource is expected (`depends_on`, `parent`, `provider`, an
  address-taking API), or asked for its address or `id` (names its value
  does not have: a lifecycle rule's `id` is the rule's `Id`), it is
  `fe.not_a_resource`.
- its values are referenced like outputs: `v.status` is a `ref` into the
  parent's property path (`{"$t": "ref", "address": "b", "path":
  ["VersioningConfiguration", "Status"]}`); the handle itself as a value is
  a ref to the whole object or item. A part the program set to a literal is
  known without asking the engine ([A4](#a4-deferred-functions-apply)). An
  unknown name is `fe.unknown_property`.
- diagnostics name it by the parent's address and the property path in the
  program's spelling (`b.versioning`, `site.lifecycle_configuration.rules[2]`);
  a plan shows the parent's one node, its property paths as usual
  ([13](13-cli-config.md)).

**One owner, one node.** Every form folds into the parent's single IR node:
one owner per cloud object, so the plan, the diff and the state see one
resource, applied by its composite steps ([02](02-registry.md#composites)).
Synth emits the IR when the program ends, so a change before then is safe —
with one guard: an `apply` that read a property (or a value inside it), or a
`known` question the engine answered about it, must not see it change
afterwards; a `set_`/`add_` touching such a path is `fe.changed_after_read`
(the function would have run on a stale value).

**Only on resources the program declares.** A handle needs the resource
object. Objects the program reads but does not own (`Resource.get`,
`StackReference.resource`) have no methods (`fe.unsupported`): configuring
a sub-setting of an object another stack, or nobody, manages is a future
partial-ownership design, out of scope here.

**Terraform conversion.** The split S3 resources of Terraform's AWS provider
(`aws_s3_bucket_versioning`, `aws_s3_bucket_server_side_encryption_configuration`,
`aws_s3_bucket_public_access_block`, `aws_s3_bucket_lifecycle_configuration`,
`aws_s3_bucket_cors_configuration`…) configure one setting of the bucket's
cloud object. Principle for a converter (designed in
[tf-convert.md](../../plan/tf-convert.md), not built): such a resource
becomes a method call on the parent declared in the same program
(`b.set_versioning(…)`, `b.set_encryption(…)`, one `b.add_lifecycle_rule(…)`
per `rule` block, or `set_lifecycle(rules=[…])`); its `bucket = aws_s3_bucket.b.id`
argument is what names the parent. Where CloudFormation has a type of its
own for it (`aws_s3_bucket_policy` → `AWS::S3::BucketPolicy`), it stays a
resource. A sub-resource whose parent the program does not declare is the
partial-ownership case above.

**Speed.** Methods are built once per class from `methods`, when the class
is built (only the types a program uses); a resource that calls none pays
nothing, and a call costs what converting the same constructor argument
costs.

## A10. Function calls

**(FN5)** Provider functions and the engine's built-ins
([20](20-provider-functions.md)) are called from the program; every
front-end offers the same contract:

1. **Surface.** A namespace's functions are its `fn` member (`fake.fn.split`;
   a namespace with a service named `fn` keeps the service); the engine's
   built-ins are the package's `fn` (`buldoz.fn.cidrsubnet`, `b.fn.cidrsubnet`).
   They are built from the bundles `hello.registries` names — the engine
   names its built-in bundle `buldoz` there — like resource classes: no
   provider process, no RPC. A name the bundle does not have is an
   attribute error with a suggestion.
2. **A call is lazy.** It checks the arguments — the arity against the
   entry's `params` (a variadic last parameter takes the rest):
   `fe.invalid_value`; no sensitive value at any depth:
   `fe.sensitive_function_arg` — and returns an unknown `Output` holding the
   IR call node `{"$t": "fn", "fn": <pinned ref>, "args": [...], "origin":
   <call site>}`; the namespace joins the IR's `registries`. Arguments are
   ordinary values (literals, refs, strings with tokens, other calls). The
   pinned ref follows [20 § Reference grammar](20-provider-functions.md#reference-grammar).
3. **Inspecting** a result (the language's inspection points, [A4](#a4-deferred-functions-apply))
   needs its value at synth: each argument must be a literal (a nested call
   is inspected first), else `fe.unknown_at_synth` naming the argument;
   the value is the answer to the `lookup` RPC with kind `fn:<pinned ref>`,
   `backend: null`, `args: {"args": [...]}`, lock-pinned
   ([20 § Synth-time results](20-provider-functions.md#synth-time-results));
   asked once per distinct call, counted in `lock_hash`. A strict-mode miss
   is `LockMiss` with the call's origin.
4. **`apply`** over a result: arguments known at plan (literals, `known`
   answers) → the same lookup, the function runs for real; otherwise traced.
5. **Stubs.** `bdz sdk stubs` types the functions from the same entries.
6. **(FN6) `templatefile`** is the one built-in whose binding is not its
   entry's signature ([20 § templatefile@1](20-provider-functions.md#templatefile1)):
   `templatefile(path, vars)` reads the file at synth — a relative path
   from the program root, its bytes decoded as UTF-8 with their line ends
   and byte order mark kept, else `fe.invalid_value` — and makes the call
   `buldoz::templatefile@1(<text>, <vars object>)`; the path never reaches
   the IR. The path must be known at synth; the vars are ordinary values.
   The stubs type that signature.

The cases `fn-builtin`, `fn-provider`, `fn-inspect`, `fn-templatefile` and
`err-fn-*` ([A8](#a8-language-neutral-cases)) state the contract.


---

# Part B — Python binding

## B1. A program

```python
import buldoz
from buldoz import Config, ResourceOptions, Output, export
import buldoz_aws as aws

config = Config()
stage = config.require("stage")

dlq = aws.sqs.Queue("orders-dlq")                         # autonamed: orders-dlq-k3f9a2q

orders = aws.sqs.Queue(
    "orders",
    redrive_policy={"dead_letter_target_arn": dlq.arn, "max_receive_count": 5},
    opts=ResourceOptions(protect=stage == "prod"),
)

policy = aws.sqs.QueuePolicy(
    "orders-policy",
    queues=[orders.queue_url],
    policy_document=dlq.arn.apply(lambda arn: {           # traced: arn is unknown on first apply
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Principal": {"Service": "sns.amazonaws.com"},
                       "Action": "sqs:SendMessage", "Resource": arn}],
    }),
)

export("orders_url", orders.queue_url)
```

## B2. Modules and classes

- `import buldoz` (core) and one module per provider namespace:
  **`buldoz.providers.<ns>`** (`from buldoz.providers import aws`), the
  canonical path (decided in step 6b). `buldoz_<ns>` distributions
  (`import buldoz_aws as aws`, mirroring `pulumi_aws`) will be thin shims
  re-exporting it for real providers; `buldoz_fake` is already the fake
  cloud daemon's package.
- One class per registry type, by service: `aws.sqs.Queue` ↔
  `aws:AWS::SQS::Queue` (types `ns:Org::Service::Name` get a service
  submodule; `fake:Tagged` is `fake.Tagged`; a service that is a Python
  keyword gets a trailing `_`: `aws.lambda_.Function`). Every namespace
  module has a `Provider` class; service submodules are created on first
  access (the AWS bundle has ~1,700 types). ◆ Built at runtime from the bundle the engine names in
  `hello.registries` ([06](06-synth-rpc.md#methods-synth--engine)), reading
  only the entries of the types used (no jsonschema in synth); `bdz sdk stubs`
  generates `.pyi` stubs for IDEs and type checkers.
- Constructor, as in Pulumi: `Type(resource_name, args=None, opts=None,
  *, key=None, **properties)`. `args` accepts a generated `TypeArgs`
  dataclass or a dict; keyword properties work too.
- **Property names: CloudFormation in snake_case** (`queue_name`,
  `vpc_id`, `bucket_name`), the same names as `pulumi_aws_native` and CDK L1.
  Acronyms stay whole words, plural (`NotificationARNs` →
  `notification_arns`, `VPCs` → `vpcs`), versioned (`IPv6Address` →
  `ipv6_address`) or mixed-case from a fixed list (`DDoS` → `ddos`, `OAuth`
  → `oauth`, `IdC` → `idc`); the rule is [11 § Names](11-registry-format.md#names).
  The mapping is generated into the bundle; collisions are registry build
  errors. A top-level name that is a Python keyword or an argument/attribute
  of `Resource` (`key`, `address`, `resource_name`, `args`, `opts`, `sinks`,
  `self`, `props`) gets a trailing `_` (`key_`); the rule lives in
  `buldoz_core.naming`, shared by the front-end, the stubs and the build. Pulumi-classic names that differ (`bucket` for `bucket_name`) get
  a "did you mean" error from a generated alias table.
- Validation at construction with the origin: unknown property, missing
  required property, literal type and enum checks (strings carrying tokens
  skip length/pattern checks).
- Every attribute read is an `Output`: `dlq.arn`, `bucket.website_configuration["index_document"]`.
  `Resource.get(name, id)` reads an existing, unowned resource
  ([06](06-synth-rpc.md) `inventory`): its attributes are known `Output`s.

## B3. `Output`

`Output[T]` is the Python face of IR refs and of known values.

| API | Behaviour |
|---|---|
| `out.apply(fn)` | [A4](#a4-deferred-functions-apply): run on the known value, else traced |
| `Output.all(a, b, …).apply(lambda args: …)` | same, over several values |
| `Output.concat(*parts)`, `Output.format(fmt, *args)` | `interp` |
| `Output.json_dumps(obj)` | JSON string with tokens → `interp` |
| `Output.from_input(v)` | wraps a literal |
| `Output.secret(v)` / `Output.unsecret(v)` | add / remove the sensitive mark; `unsecret` is listed in the plan ([15](15-secrets.md#sensitivity)) |
| `out["key"]`, `out.attr` | path into the value (lifting) |
| f-strings, `str(out)`, `.format`, `%` | token → `interp` (Pulumi forbids this; here it works) |
| `bool`, `==`, `int`, `len`, iteration | `UnknownAtSynth` error with origin and hint, unless the value is known |
| `cel(expr, **env)` | Buldoz extension: lazy expression evaluated by the engine |

## B4. Resource options

```python
ResourceOptions(
    parent=self, provider=paris, depends_on=[role],
    protect=True, retain_on_delete=False,
    ignore_changes=["tags", "redrive_policy.max_receive_count"],
    replace_on_changes=["fifo_queue"], replacement_trigger=image.digest,
    delete_before_replace=False,
    custom_timeouts=CustomTimeouts(create="30m", delete="1h"),   # Go-style durations, as in Pulumi
    aliases=[Alias(name="old-orders"), Alias(name="orders", stack="legacy")],
    import_="https://sqs.eu-west-3.amazonaws.com/123456789012/legacy-orders",
    additional_secret_outputs=["queue_url"],
)
```

Mapping: [A6](#a6-resource-options--ir). Buldoz-only extras are plain
keyword arguments on the resource, not options: `key=`, `sinks=`
([15](15-secrets.md#sinks)); `key=` on a component too ([B5](#b5-components)).

## B5. Components

```python
class Network(buldoz.ComponentResource):
    def __init__(self, name, cidr, opts=None):
        super().__init__("acme:index:Network", name, None, opts)
        self.vpc = aws.ec2.Vpc(f"{name}-vpc", cidr_block=cidr,
                               opts=ResourceOptions(parent=self))
        self.register_outputs({"vpc_id": self.vpc.vpc_id})       # accepted, no effect

net = Network("prod", "10.0.0.0/16")        # address of the VPC: prod/prod-vpc
```

- A component contributes one address segment (its name) to its children;
  it has no IR node of its own. Its type and name are kept in each child's
  `origin.components` (outermost first, [01 § Origin](01-ir.md#origin)) for
  display.
- ◆ **Key (decided 12-28).** `ComponentResource(t, name, props, opts,
  key="eu")` gives the segment `name:key`, exactly as `key=` on a resource
  ([A2](#a2-addresses)): one instance of a repeated component (a loop, a
  Terraform module call with `count`/`for_each`). A subclass forwards it
  (`super().__init__("acme:index:Site", name, None, opts, key=key)`). The
  key is checked like a resource's (charset of 01 → `fe.invalid_name`; a
  value known only at apply → `fe.unknown_in_name`); the same name with
  different keys, or with and without one, are distinct components;
  `Alias(name=…)` on a keyed component keeps its key (as on a resource).
  `origin.components` keeps the name only (the key is in the address).
- `ResourceOptions(providers=[…])` (or `provider=`) on a component applies to
  its children and nested components, unless a child names its own provider.
- ◆ **Default provider (decided 12-28).** `component.provider_for(ns)` is
  the provider of namespace `ns` the component's children get when they
  name none: the one `providers`/`provider` passed down (on it or an
  enclosing component), else the program's default. `buldoz.default_provider(ns)`
  is the provider a resource declared outside any component gets when it
  names none ([B6](#b6-providers): `<ns>.default` from the config keys, else
  the only declared provider of `ns`; `fe.no_provider` /
  `fe.ambiguous_provider` as for that resource). Both return the `Provider`,
  usable in `provider=`/`providers=` of another resource or component.
- ◆ **Components in `depends_on` (decided 12-28).** A component in
  `ResourceOptions(depends_on=[…])`, of a resource or of a component, stands
  for every resource declared under it: its children and its nested
  components' children, recursively, also those declared after the
  dependent. The front-end expands it into resource addresses when synth
  ends, so the IR's `lifecycle.depends_on` still names resources only (01
  unchanged); a component without resources adds no edge. A resource or
  component cannot depend on a component it is declared in (it would
  depend on itself): `fe.invalid_option`.
- `with buldoz.group("network", key=None):` is sugar for an anonymous
  component; resources and components declared inside without an explicit
  `parent` get its prefix. A component declared twice at the same prefix is
  an error.
- Moves ([14](14-stack-moves.md#declaring-a-move)):
  `group("net", moved_from=buldoz.Stack("legacy", "network"))` gives every
  resource inside an alias to stack `legacy` with the group's prefix
  replaced by `network` (`net/vpc` ← `legacy`/`network/vpc`; an empty prefix
  drops it). `buldoz.moved_out(address, to_stack)` declares a source-side
  `moved_out` entry (an address the program still declares is an error).
  The engine's `previous_stacks` (`hello`, [06](06-synth-rpc.md)) gives
  every node an alias `{stack: <previous>, address: <same>}`, after the
  explicit ones. **(proposal, step 15)**

## B6. Providers

```python
paris = aws.Provider("paris", region="eu-west-3", allowed_account_ids=["123456789012"],
                     default_tags={"tags": {"stage": stage}})
bucket = aws.s3.Bucket("logs", opts=ResourceOptions(provider=paris))
```

- `aws.Provider(name, …)` declares the IR backend `aws.<name>`.
  `allowed_account_ids` must name exactly one account (it becomes the
  backend's `account`, part of every pid).
- **(proposal, #40)** Every config key the program does not set and the
  namespace's bundle names in `backend_defaults`
  ([11 § Build output](11-registry-format.md#build-output-bundle)) gets that
  value: `partition: "aws"` for `aws` and `tfaws`, `"fake"` for the fake.
  A bundle without `backend_defaults` gives none, except `partition: "aws"`
  in the `aws` namespace; a project provider's backend config stays `{}`
  ([19](19-project-providers.md)).
- The **default provider** is configured as in Pulumi, from config keys
  `aws:region` and (Buldoz-specific, required) `aws:account`, and emitted
  as the IR backend `aws.default`.
- Credentials arguments (`profile`, `access_key`, `assume_role`…) are
  refused with a hint: credentials live in `buldoz.toml`, per phase
  ([10](10-credentials.md)).
- `default_tags` merge into every taggable resource (resource tags win); the
  IR shows final tags. Ownership markers are invisible; setting a
  `buldoz:` tag is an error.

## B7. Values from outside the program

| API | Returns | Mechanism |
|---|---|---|
| `Config(ns=None).require(k)` / `.get(k, default)` / `.require_int`, `.get_bool`… | literal | `hello.config` (`[config]` in `buldoz.toml`, `-c k=v`) |
| `Config().require_secret(k)` | sensitive `Output` | config value declared `{ secret = "ssm:/…" }` → IR `secret` ([13](13-cli-config.md)) |
| `buldoz.get_stack()`, `get_project()` | literal | `hello` |
| `aws.ec2.get_ami(…)`, `aws.get_caller_identity()`, `aws.ssm.get_parameter(name=…)`, `aws.cloudformation.get_export(name=…)` | plain result objects (literals) | `lookup` RPC, lock-file backed ([06](06-synth-rpc.md#lock-file)) |
| `aws.ec2.Vpc.get("legacy", "vpc-0abc")` | resource with known `Output`s | `inventory` RPC |
| `@buldoz.data_source` function | literal (JSON) | `data` RPC, engine worker |
| `StackReference("net").get_output("vpc_id")` (Pulumi's `org/project/stack` accepted, last segment is the stack) | known `Output` (sensitive if the export is) | `stack_read` RPC ([16](16-remote-values.md)) |
| `StackReference("net").get_output_details("vpc_id").value` / `.secret_value` | literal / sensitive `Output` | same |
| `StackReference("net").resource("net/vpc")` | Buldoz extension: another stack's resource — one `stack_read {stack, address, path: []}` returning its attribute map; attributes by registry or snake_case name; sensitive attributes are secret handles | same |
| `buldoz.secret_ref("ssm:/prod/db/password")` | sensitive `Output` | IR `secret` value |
| `aws.fn.arn_parse(role.arn)`, `buldoz.fn.cidrsubnet(…)` (FN5) | lazy `Output` (an IR `fn` node; inspecting it — truth value, `==`, `int()`, `float()`, `len()`, iteration, `in`, indexing, a format spec — evaluates through a lock-pinned `fn:` lookup) | [A10](#a10-function-calls), [20](20-provider-functions.md): built from the bundle's function entries, like resource classes; arguments by position or by parameter name (a variadic parameter takes positional values); `bdz sdk stubs` writes `buldoz/fn.pyi` and `providers/<ns>/fn.pyi`; **(FN6)** `buldoz.fn.templatefile(path, vars=None, /, **vars)` reads the file (a `str` or `os.PathLike`) |

Lookup function names follow Pulumi's names for the same provider where one
exists (generated table in the registry bundle).

## B8. Exports and sensitivity

- `export(name, value)` declares an export ([16](16-remote-values.md#b-exports-producer-side)):
  stored as a pointer, never a value.
- Sensitivity propagates ([15](15-secrets.md#sensitivity));
  `Output.unsecret()` is the explicit removal (`{"$t": "nonsensitive"}`).
  `Output.secret(v)` used as a property adds that property's path to the
  node's `sensitive_paths`; secret refs carry their mark in the value itself.
- **No explicit emit.** The first declaration (resource, provider, export)
  arms an end-of-program hook: when the program returns, the IR is built
  from the declarations and emitted, with `lock_hash`, `stack_reads` and
  `known_reads` computed from the answers the program received. A program
  may still call `buldoz.synth.emit(ir)` itself (low level); a program
  declaring nothing and not emitting fails with `NoEmit`.
- `buldoz.lookup(kind, args, provider=None)` is the low-level lock-backed
  lookup provider modules wrap as `get_*` functions.
- `buldoz.inventory(type, filter=None, provider=None)` is the low-level
  lock-backed `inventory` read ([06](06-synth-rpc.md)): `[{pid, properties,
  tags}]` of existing resources no stack manages; `Resource.get` builds on
  it. **(proposal, step 12)**

## B9. Differences from Pulumi

Kept short on purpose: this table becomes the `AGENTS.md` / `llms.txt` page
shipped with the SDK.

| Pulumi | Buldoz |
|---|---|
| program runs during deployment; `apply` callbacks run when values resolve | program runs at synth; `apply` runs on values known at plan, else traced (A4) |
| `Pulumi.<stack>.yaml`, `pulumi config set --secret` | `buldoz.toml` `[config]`, `[env.<name>]`; secrets are refs (`{ secret = "ssm:/…" }`) |
| `pulumi up` / `preview` / `refresh` / `destroy` | `bdz apply` / `plan` / `refresh`; `bdz destroy` (◆ DX audit E3; or `bdz apply --destroy`, [13](13-cli-config.md#commands)), or remove from the program |
| URN, `urn=` option | address (A2) |
| random autoname suffix stored in state | deterministic suffix from store, stack, address, generation (A5) |
| property names of `pulumi_aws` (Terraform-shaped) | CloudFormation names, as `pulumi_aws_native` |
| provider credentials as provider arguments | per-phase credentials in `buldoz.toml` |
| stack outputs stored with values | exports are pointers, read live (16) |
| dynamic providers (`pulumi.dynamic.ResourceProvider`) | **project providers** ([19](19-project-providers.md)): a `project.Resource` class next to the program (`create`/`read`/`update`/`delete`, `check`; no `diff` — the engine diffs with the declared fields), declared in `buldoz.toml` (`[providers] hooks = { project = "providers/hooks" }`), run by an engine-managed worker and pinned by its code fingerprint in `buldoz.lock`, never serialized into state. `buldoz.dynamic` raises `fe.unsupported` naming them |
| `command.local.Command` | `buldoz.command.Command`, the built-in project provider `buldoz:command` ([19 § bdz.Command](19-project-providers.md#bdzcommand-the-first-built-in)): same argument names; not observable; `stdout`/`stderr` recorded as digests, not referencable (`fe.not_referencable`); a replace runs the delete command first. TypeScript: `new Command(name, {create, …})` from `@buldoz-dev/buldoz/command`, same IR, no callables (decided 12-23) |
| `transformations` / `transforms`, `hooks`, Automation API, `deleted_with`, `version=` | not supported: error with hint (functions from providers, utilities D5: [20](20-provider-functions.md)) |
| `Output` in f-strings is an error | works (token → `interp`) |
| compound settings only as nested arguments (aws-native), or split resources (`pulumi_aws` `BucketVersioningV2`) | nested arguments, or `set_<prop>` / `add_<item>` on the resource, folded into its one node (A9, B11) |

## B10. Determinism and testing

- Resources are emitted sorted by address, properties as JCS; declaration
  order does not matter. `PYTHONHASHSEED=0`; a `set` into a property is
  sorted when the registry says the property is a set, an error otherwise.
- `buldoz.testing.synth(entry, config={…}, registries={ns: bundle_dir},
  lock=path, stack="test", project="test", known={"<address>#<dotted path>": value},
  stacks={"net": {"exports": {…}, "resources": {…}}})` runs synth in-process
  (no sandbox, no engine): lookups and inspected function results (`fn:`)
  from the lock file only (a miss raises `RpcError("LockMiss")`), the
  built-in functions bundle from the package's copy unless `registries`
  names one, `known` values and other stacks' values supplied
  by the test, `autoname` left unresolved; the IR is validated (01) and
  returned for the user's unit tests.

## B11. Compound properties

[A9](#a9-compound-properties) in Python:

```python
site = aws.s3.Bucket("site", versioning_configuration={"status": "Enabled"})   # constructor form
enc = site.set_encryption(server_side_encryption_configuration=[...])          # once
site.set_public_access_block(block_public_acls=True, restrict_public_buckets=True)

def expire_logs(bucket, days):                    # anywhere, until the program returns
    return bucket.add_lifecycle_rule(id="logs", status="Enabled", expiration_in_days=days)

rule = expire_logs(site, 30)                      # handle: site.lifecycle_configuration.rules[0]
aws.ssm.Parameter("rule-id", type="String", value=rule.id)   # ref into site's properties
```

- Methods are plain methods of the generated class (`set_<stem>(args=None,
  /, **fields)`, `add_<stem>(item=None, /, **fields)`), so IDEs and `bdz sdk
  stubs` see them; the handle is a `buldoz.PropertyHandle`, an `Output` on
  the parent's property path (`.apply`, f-strings, lifting all work).
- `None` fields are left out, as in the constructor.

---

# Part C — TypeScript and JavaScript binding

**(proposal, minimal)** buldoz-dev/buldoz-javascript, package
`@buldoz-dev/buldoz` (not published), synth under Deno
([06 § Process model, Deno](06-synth-rpc.md#process-model-deno)). Same
surface as Part B where JavaScript allows it, in Pulumi's TypeScript
spelling.

## C1. A program

```ts
import * as b from "@buldoz-dev/buldoz";
const { fake } = b.providers; // b.providers.aws.s3.Bucket, …

const stage = new b.Config().require("stage");
const dlq = new fake.Tagged("orders-dlq", { name: `${stage}-orders-dlq` });
const orders = new fake.Tagged("orders", { name: `${stage}-orders`, size: 5, tags: { team: "core" } }, {
  protect: stage === "prod",
});
new fake.Named("orders-policy", {
  name: `${stage}-orders-policy`,
  policy: { Version: "2012-10-17", Statement: [{ Effect: "Allow", Action: "queue:Send", Resource: dlq.arn }] },
  target: b.concat("https://", orders.endpoint, "/hook"),
});
b.export("orders_arn", orders.arn);
```

The IR is emitted when the program is done (the event loop is empty); a
program that declares nothing is `NoEmit`.

## C2. Names

- `new ns.Type(name, args?, opts?)`. Classes are built at run time from the
  bundle (as in Python, [B2](#b2-modules-and-classes)): `providers.<ns>` is
  a Proxy, `ns:Name` → `ns.Name`, `ns:Org::Service::Name` →
  `ns.<service>.Name` with the service lowercased (`aws.s3.Bucket`,
  `aws.lambda.Function`: no keyword suffix in JavaScript). Each namespace
  has a `Provider` class: `new aws.Provider("paris", {region: …})`.
- ◆ Property and attribute names are **camelCase**: the bundle's `names`
  (the Python spelling, [02](02-registry.md)) with a trailing `_` dropped
  and `_x` → `X` (`queue_name` → `queueName`, `key_` → `key`). The registry
  names (`QueueName`) are accepted too. Typing is loose by itself
  (attributes and namespace members are `any`); ◆ `bdz sdk stubs` (F2)
  renders one `.d.ts` per registry bundle — camelCase args and `Output`
  attributes, `set`/`add` methods, a `ProviderRegistry` augmentation — that
  a program loads through `compilerOptions.types` for editor completion and
  `deno check`.
- `addressOf(resource)` gives the address (01); `resource.id` is the primary
  identifier, as in Python.
- Compound properties ([A9](#a9-compound-properties)): `set` / `add` and
  the camelCase stem (`b.setVersioning({status: "Enabled"})`,
  `b.addLifecycleRule({id: "logs", status: "Enabled"})`, `b.addLabel("x")`
  for a list of scalars); the handle is an `Output` on the parent's path
  (`rule.id`, `${rule.status}`), and `addressOf(handle)` is
  `fe.not_a_resource`.
- Options ([A6](#a6-resource-options--ir)) in camelCase: `protect`,
  `retainOnDelete`, `ignoreChanges`, `replaceOnChanges`,
  `replacementTrigger`, `deleteBeforeReplace`, `dependsOn`,
  `customTimeouts`, `aliases` (`{name, parent, stack, key}` or address
  strings), `import` (an identifier, or `adopt(id, {ifMissing, takeover})`),
  `parent`, `provider`, `providers`, `additionalSecretOutputs`; and Buldoz's
  `key` (address `name:key`, on a component too: `new Site("site", {}, {key:
  "eu"})`) and `sinks`, which Python passes as keyword arguments.
  `dependsOn` takes resources and components ([B5](#b5-components)). Paths in options are dotted program paths (`"tags.0.value"`).
- Provider configuration keys are camelCase or snake_case
  (`allowedAccountIds`, `defaultTags`), written snake_case in the IR.
- `Config`: `get`, `require`, `getNumber`, `getBoolean`, `getObject`,
  `getSecret` and their `require*`; `getStack()`, `getProject()`.
  `StackReference`: `getOutput`, `requireOutput`, `getOutputDetails`
  (`{value}` or `{secretValue}`), `resource(address)`.
- `b.export(name, value)` (also `exportValue`); module-level `export`s are
  not read. `b.group(name, {key, opts, movedFrom}?, fn)` is the anonymous
  component (`fn` runs synchronously); `ComponentResource` as in Pulumi.
  `component.providerFor(ns)` and `b.defaultProvider(ns)` are Python's
  `provider_for` and `default_provider` ([B5](#b5-components)).
  `lookup(kind, args, {provider})`, `inventory`, `movedOut`, `Stack`.
- Functions ([A10](#a10-function-calls), FN5): `providers.<ns>.fn.<camelName>(…)`
  and `b.fn.<camelName>(…)` (`fake.fn.parsePort`, `b.fn.cidrsubnet`),
  positional arguments only; **(FN6)** `b.fn.templatefile(path, vars?)`,
  `path` a string or a `URL` (`new URL("./web.tftpl", import.meta.url)`
  for a module-relative file). `BuiltinFunctions`, the type of `b.fn`, is
  loose by itself and augmented by the `buldoz.d.ts` stub; a namespace's
  `.d.ts` has a `readonly fn: { … }` member.

## C3. `Output`

- Template literals, `String()` and `+` with a string turn an `Output` into
  a token ([A3](#a3-tokens)); `interpolate` (tagged template), `concat` and
  `all([…])` / `all({…})` as in Pulumi; `jsonStringify` is Python's
  `Output.json_dumps` with JavaScript's spacing. A JSON text for an object
  property is decoded, as in Python (`policy: JSON.stringify({…})`).
- Lifting through a Proxy: `bucket.tags[0].value` is a longer `ref`.
- ◆ JavaScript cannot intercept an object's truth value or `==`/`===`
  with a string: `if (output)` is always true and `output == "x"` compares a
  token. These are the two language-neutral cases this front-end skips
  (`err-unknown-bool`, `err-unknown-eq`); `cel()` and `apply()` are the way.
  `Number()`, iteration and `.length` of an unknown `Output` raise
  `fe.unknown_at_synth` — except a function result ([A10](#a10-function-calls)),
  which they (and indexing) evaluate through the `fn:` lookup.
- `apply(fn)`: synchronous functions only (a promise is `fe.unsupported`).
- A known `Output` converts to its value (`Number(output(1)) + 1`).

## C4. Determinism and testing

- `--seed=1` (06): `Math.random` repeats. Resources, backends and exports
  are emitted sorted; object keys keep insertion order but the IR is
  compared as JCS. A `Set` given as a property is `fe.unordered_collection`.
- ◆ In-process testing (F2), as Python's `buldoz.testing.synth` (B10):
  `import { synth } from "@buldoz-dev/buldoz/testing"` runs an entry in the
  test's own Deno process — no engine, no sandbox, no network — lookups,
  data and inspected function results answered from the given lock only
  (`b.fn.*` needs the built-in bundle in `registries.buldoz`; Python's
  ships a copy and names it itself), `known` values and other stacks'
  values from the arguments, `answers` taking the engine's answer lists;
  the IR is returned (shape-checked by the caller's assertions; the full
  01 validation lives in the engine). buldoz-javascript's `tests/host.ts`
  remains the stand-in for the engine's synth host (the real sandbox
  flags, FIFOs for the channel), answering from a case file.
- ◆ Data sources (F2): `export const latestAmi = b.dataSource("latestAmi",
  async (args) => …)` at a module's top level; calling it sends the `data`
  RPC ([06 § User data sources](06-synth-rpc.md#user-data-sources), Deno
  form). One object argument, passed by the engine as the lock entry's
  `args`; the name is repeated so the engine can check the declaration
  statically.

## C5. Contract notes from the second front-end

Python-isms the TypeScript front-end found, and what became of them:

- `program.python` was required in the IR schema → optional, with
  `program.runtime` beside it (01).
- The inherited socket of 06 cannot be used by Deno → two pipes
  (06 § Process model, Deno).
- The text of a non-string `interp` part was defined as `json.dumps` →
  defined by its separators and escapes (01); reproduced by hand in
  JavaScript, where `JSON.stringify` differs.
- The bundle's `names` carry the Python binding (keyword suffix `_`) → each
  front-end derives its spelling from them (C2); a language-neutral
  spelling in the registry would be cleaner (02, later).
- Error identity was the Python exception class → codes (A7).
- CLI property display uses the Python spelling (13).
