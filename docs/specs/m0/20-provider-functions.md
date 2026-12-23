# 20 — Provider functions

A **provider function** is a **pure** function a provider declares in its
schema — name, typed parameters, return type — and the **engine** evaluates
at plan time. Front-ends generate typed stubs (`aws.fn.arn_parse(...)`,
`buldoz.fn.cidrsubnet(...)`); a call in the program is an IR **expression
node**, not a value, so synth makes no provider round-trip and no heavy
provider is started just to compute a string. A small built-in `buldoz`
functions provider ships with the engine, behind a strict five-rule line.

Decision record: [utilities.md § Decided](../../plan/utilities.md#decided-antoine-2026-12-19)
(**D5**: functions come from providers; supersedes U1's per-SDK
`buldoz.fn.*` library and its CEL-extension column). Terraform providers'
functions come free: tfplugin carries `GetFunctions` / `CallFunction` since
Terraform 1.8 (protocols 5.5 and 6.5; both vendored protos have them).

**(proposal, design)** — except what FN1–FN6 landed ([§ Build order](#build-order)).
FN1: [function-entry.schema.json](function-entry.schema.json), function
entries in bundles (index, build, layer merge, provenance; the loader
`buldoz_engine.function_entries`), recordings carrying `GetFunctions` and
the generated layer's function entries for plain providers, the fake's
declared functions ([fake-functions/](fake-functions/README.md)), with 11's
real text. FN2: the IR `fn` value (ir.schema.json, 01's real text), its
resolve validation and pinning ([§ IR: the call node](#ir-the-call-node)),
the built-in `buldoz` bundle and catalog in the engine minus
`templatefile@1` ([builtin-functions/](builtin-functions/README.md),
`buldoz_engine.builtin_functions`), the shared vectors
(`conformance/fixtures/functions/vectors.json`), and plan-time evaluation
with memoization (`buldoz_engine.functions`, 08's real text). FN3: `CallFunctions` and
`Describe.functions` in extension.proto, provider calls at plan batched per
wave (`buldoz_engine.functions`), the plain fallback over `CallFunction`
(v6 and v5), the hash check, the provider SDK serving both services'
function RPCs (`buldoz_provider.functions`) and the kit's function checks,
the fake's functions and controls ([§ Wire protocol](#wire-protocol),
[§ Purity contract](#purity-contract-and-kit-checks)). FN4: late binding
— the `fn` plan value and the embedded function entries in
plan.schema.json (`plan_fn`, `registry` keyed by function ref), the
executor's evaluation at apply and its errors, plan files applied with
their embedded entries ([§ Unknowns](#unknowns), [§ Errors](#errors), 08's
real text). FN5: the front-ends' surface — `ns.fn.*` and `buldoz.fn.*`
(`b.fn.*`) built from the bundles, the call node, `fe.sensitive_function_arg`,
inspection through the `fn:` lookup, `bdz sdk stubs` writing `fn` stubs
(Python `.pyi`, Deno `.d.ts`) — the `fn:` lock kind (lock.schema.json),
synth's evaluation of a miss, the built-in bundle in
`hello.registries.buldoz`, the fake's functions in the fake registry bundle,
the A8 cases ([§ Synth-time results](#synth-time-results), 12's and 06's
real text). FN6: `templatefile@1` — the renderer (`buldoz_engine.templates`),
its entry in the built-in bundle, its Terraform-rendered vectors, the
planner's rendering around unknowns (an `interp`), and the front-ends' file
sugar (`buldoz.fn.templatefile(path, **vars)`, `b.fn.templatefile(path,
vars)`) ([§ templatefile@1](#templatefile1), 12's real text). The other
deltas this design implies are pointer-level until FN7–FN8 land them. Open choices were marked ◆ and are
decided at the end (12-21).

## What it is, in one example

```python
# main.py — the program
from buldoz.providers import aws
import buldoz

parts = aws.fn.arn_parse(role.arn)                 # typed stub from the bundle
cidr  = buldoz.fn.cidrsubnet("10.0.0.0/16", 8, 3)  # built-in provider
subnet = aws.ec2.Subnet("a", vpc_id=vpc.vpc_id, cidr_block=cidr)
```

The calls emit IR expression nodes:

```jsonc
{ "$t": "fn", "fn": "aws::arn_parse", "args": [ { "$t": "ref", "address": "iam/role", "path": ["Arn"] } ] }
{ "$t": "fn", "fn": "buldoz::cidrsubnet@1", "args": ["10.0.0.0/16", 8, 3] }
```

The **planner** evaluates them: `cidrsubnet` in-engine (built-in),
`arn_parse` through the provider — batched, memoized by argument hash. A
known result is a concrete plan value; an unknown argument gives an unknown
result, late-bound at apply like a `cel` expression
([08 § Unknowns](08-plan.md#unknowns)).

## What it is not

- **Not a lookup or data source.** A lookup reads the world (an AMI, an HTTP
  body) and is pinned in the lock because the world changes
  ([06 § Lock file](06-synth-rpc.md#lock-file)). A function computes; its
  result follows from its arguments. Pulumi invokes and Terraform data
  sources stay lookups ([§ Migration](#migration)).
- **Not a generator.** Anything with randomness, a clock, or key material is
  a generator or the plan's clock (utilities U3/U5), never a function.
- **Not CEL.** `cel` stays the engine's expression escape hatch; a function
  is provider code (or the engine's catalog) with a declared signature.
  U1's plan to extend the CEL environment with hashes and encoders is
  dropped: the `fn` node is the late-binding vehicle, and may appear in a
  `cel` value's `env` like any value.
- **Not synth code.** Function bodies run in the provider process (or the
  engine), never in the sandboxed program. The program only builds the node.

## Vocabulary

| Term | Meaning |
|---|---|
| function ref | `<ns>::<name>[@<v>]` — namespace (the provider kind), `::`, snake_case name, optional version. Distinct from type refs (one `:`). |
| function entry | The compiled signature in a registry bundle: params, return, behaviour pointers. Content-addressed like a type entry. |
| call node | The IR value `{"$t": "fn", …}`. |
| argument hash | `sha256(JCS([<pinned fn ref>, args]))` — the memoization and batching key. |
| built-in provider | The `buldoz` functions provider served inside the engine: no process, instant, versioned per function. |
| the line | The five rules a function must all pass to be built in ([§ The line](#the-line)). |

## Function references and signatures

### Reference grammar

```
fn-ref  = ns "::" name [ "@" version ]
ns      = [a-z][a-z0-9]{0,15}        ; the provider kind, as in type refs and the lock
name    = [a-z][a-z0-9_]*            ; snake_case; what tfplugin GetFunctions returns
version = 1*DIGIT                    ; behaviour version (built-ins only, decided)
```

- After resolve, a ref is **fully pinned**, by the type-ref rule
  ([01 § Type ref](01-ir.md#type-ref)): a ref that is an index key pins to
  itself; an unversioned ref pins to its only versioned key, or to
  `manifest.defaults`; ambiguity is `ir.fn_version_ambiguous`, an unknown
  name `ir.unknown_function`.
- **Versioning — per function, built-ins only (decided 12-21).** The
  built-in catalog versions each function (`buldoz::cidrsubnet@1`), exactly
  like normalizers and `autoname`: a behaviour change is `@2`, opted into,
  and the vectors pin each version forever. **Provider** functions
  (installed, plain, project) carry **no** `@v`: their behaviour is already
  pinned by the provider binary hash (lock `providers`, plan
  `inputs.providers`) or the project fingerprint, and tfplugin function
  names have no version slot — inventing one would desynchronize from what
  `GetFunctions` serves. Alternative: `@v` everywhere, bumped by curation;
  rejected as proposed because two pins for one behaviour drift apart.
  **For Antoine**: accept the split, or force `@v` on every function.

### Function entry (registry)

A bundle ([11 § Build output](11-registry-format.md#build-output-bundle))
may carry function entries next to type entries:

- `index.json` gains the function refs as keys (`aws::arn_parse`,
  `buldoz::cidrsubnet@1`), each mapping to an entry hash; the **root hash
  covers them** (it is still the hash of `index.json`). A key whose
  namespace is followed by `::` is a function (a type ref has one `:` there,
  even when its name holds `::`, as `aws:AWS::S3::Bucket`). Loaders that
  predate functions load type entries lazily by type ref and are
  unaffected — except where they **list** a bundle's types from its index:
  those leave function refs out ([11 § Build output](11-registry-format.md#build-output-bundle)).
- One compiled entry per function in `functions/<hex>.json`, stored as its
  JCS bytes, `<hex>` = entry hash. Shape (machine-checked by a new
  `function-entry.schema.json`, validated in CF-01):

```jsonc
{
  "function": "buldoz::cidrsubnet@1",
  "summary": "Calculates a subnet address within a CIDR prefix.",
  "params": [
    { "name": "prefix",  "schema": { "type": "string" } },
    { "name": "newbits", "schema": { "type": "integer" } },
    { "name": "netnum",  "schema": { "type": "integer" }, "variadic": false }
  ],
  "return": { "schema": { "type": "string" } }
}
```

- `params` are **positional and named**: the order is the call order, the
  names are what stubs and diagnostics use. At most the last param may be
  `variadic: true` (zero or more values of its schema). Schemas use the same
  JSON-Schema subset as type properties. No param is optional in v1 (a
  provider wanting defaults declares them in its docs and requires the
  argument); tfplugin's `allow_null_value` maps to `{"type": ["…", "null"]}`.
- Entries carry **no** normalizers, defaults, identity or ownership: a
  function has no object.
- Layer merge, overrides and provenance work as for type entries
  ([11 § Overlay files](11-registry-format.md#overlay-files)); authoring key
  is the function ref (an overlay keyed `function` instead of `type`).
- Entries also carry `description` and `deprecated` (tfplugin's
  `description`, `deprecation_message`) and a parameter's `description`;
  the schema is [function-entry.schema.json](function-entry.schema.json),
  whose semantic rules the build and the loader enforce (variadic last,
  unique parameter names, the bundle's namespace, `@v` on built-ins only).

### Where entries come from

| Provider | Source of the generated layer |
|---|---|
| Buldoz providers (native aws, fake) | curated/declared in the provider's registry layers, like its types; the provider's `Describe` names the entry hash it implements ([§ Hash check](#hash-check)). |
| Plain Terraform providers | the recording ([11 § Generated layer from tfplugin schemas](11-registry-format.md#generated-layer-from-tfplugin-schemas)) gains the proto3-JSON `GetFunctions` answer; `bdz-registry record` records it, the importer maps each tfplugin `FunctionSignature` (parameters, variadic parameter, return type) to an entry. Refs are `<kind>::<name>` (`tfaws::arn_parse`). |
| Project providers ([19](19-project-providers.md)) | the SDK compiles declared functions into the generated bundle at resolve, fingerprint-pinned like its types ([§ Project providers](#project-providers)). |
| Built-in `buldoz` | a bundle shipped with (and embedded in) the engine ([§ The built-in provider](#the-built-in-buldoz-functions-provider)). |

Because signatures live **in the bundle**, front-ends build `ns.fn.*` stubs
exactly as they build resource classes — from `hello.registries`, no
provider process ([12 § A10](12-frontend.md#a10-function-calls)); `bdz
sdk stubs` emits a typed `fn` module per namespace the same way.

**(FN5)** A bundle index key is a function ref when its namespace is
followed by `::` (`fake::split`); every loader leaves those keys out of its
type list (buldoz-core `Bundle.types()`, buldoz-javascript's namespace
loader). The callable's name is the function's (`fake.fn.parse_port`, a
Python keyword with a trailing `_`), camelCase under Deno
(`providers.fake.fn.parsePort`); a namespace with a service named `fn`
keeps it, and gets no `fn` member. The ref the call records is pinned by the
type-ref rule: an unversioned key is itself; a name with versioned keys
pins to its only one, else to the manifest's `defaults` — a name with
neither is not callable unversioned. `bdz sdk stubs` adds the engine's
built-in bundle to the project's registries: Python gets `buldoz/fn.pyi`
and `buldoz/providers/<ns>/fn.pyi` (the namespace stub imports it), Deno
gets `buldoz.d.ts` (augmenting `BuiltinFunctions`, the type of `b.fn`) and
a `readonly fn: { … }` member in each namespace's `.d.ts`; one typed
function per entry, its summary and ref as the doc line, a variadic last
parameter as a rest parameter. No provider is started (FN-01).

**(decided 12-23, FN4)** buldoz-core validates the function entries it
reads like the engine: it vendors `function-entry.schema.json` (its
`vendor/SOURCES.json`, next to the IR, plan and registry-entry schemas)
and `Bundle.function_entry(ref)` checks the entry's hash, the schema, that
its `function` is its index key (`registry.entry_type_mismatch`) and the
schema's semantic rules (`registry.entry_invalid`), once per entry. So a
broken bundle fails the same way in `buldoz.testing`, the stubs and the
engine.

## IR: the call node

New value tag ([01 § Values](01-ir.md#values)):

```jsonc
{ "$t": "fn",
  "fn": "aws::arn_parse",                  // function ref, pinned at resolve
  "args": [ <Value>, … ],                  // positional, per the signature
  "origin": { "file": "main.py", "line": 12, "column": 9 }   // optional: the call site
}
```

- `args` are ordinary IR values: literals, `ref`, `interp`, `cel`,
  `autoname`, nested `fn` — anything but a `secret` ref or a
  sensitive-marked value ([§ Sensitivity](#sensitivity)). A variadic
  signature takes the extra trailing args.
- `origin` is the program's call site, carried so a function error names it.
  Like every origin it is **stripped from the semantic hash**
  ([01 § Document envelope](01-ir.md#document-envelope)); an `origin` key
  inside a `lit` is data and stays.
- Validation (Registry layer, [01 § Validation layers](01-ir.md#validation-layers)):
  the ref pins in the pinned bundle (`ir.unknown_function`,
  `ir.fn_version_ambiguous`), the arity matches (`ir.fn_arity`), each
  **literal** argument validates against its param schema
  (`ir.fn_arg_type`; non-literal values are checked at evaluation), no
  sensitive argument (`ir.fn_sensitive_arg`). Refs inside `args` are
  checked and cycle-checked like any ref.
- A `fn` node may sit anywhere a value may: a property, an `interp` part, a
  `cel` env binding, `lifecycle.replace_on`, an export, another `fn`'s args.
- **(FN2)** Resolve (`buldoz_engine.resolve`, step 5) walks properties,
  lifecycle and outputs once for refs and calls together. A call's
  namespace bundle is the run's (`[registries]`), or the engine's own for
  `buldoz` — whose root the IR pins in `registries.buldoz` like any other
  (`ir.registry_root_mismatch` otherwise; `ir.registry_missing` for a
  namespace with no bundle). A sensitive argument is, statically, a
  `secret` ref at any depth (outside `nonsensitive`, `lit` and nested calls,
  which are checked as calls of their own) or a ref to a path the registry
  marks `sensitive` or the target's `sensitive_paths` cover; the planner
  refuses an argument that resolves to an HMAC as well. Each ref is
  rewritten to its pinned form in the resolved IR; diagnostics carry the
  call's `origin`, else the node's, and the call's path (`…, "args", i` for
  an argument). `[providers]` and `[registries]` refuse the key `buldoz`.

### Sensitivity

A function argument MUST NOT be sensitive: not a `secret` ref, not a value
whose sensitivity mark propagated to it ([15 § Sensitivity](15-secrets.md#sensitivity)).
The result would be a plan-visible derivative of a secret. Refused at synth
(`fe.sensitive_function_arg`, with the origin) and again at resolve
(`ir.fn_sensitive_arg`). **(FN5)** The front-end refuses the marks it
carries — a secret ref, a secret config value, a value made sensitive or
derived from one, at any depth of an argument; a ref to an attribute the
registry marks `sensitive` is the engine's to refuse, at resolve, where the
registry is authoritative (conservative: one source of truth for registry
sensitivity). The ways out are the existing ones: the engine's
own HMACs (15), generators (utilities U3), or `cel` over the value at apply
(whose result is HMAC'd when a binding is sensitive). Consequence: `hmac@1`
is for non-secret keys; keyed derivation from secrets stays engine-owned.

## Evaluation at plan time

Evaluation belongs to the planner's partial evaluation
(`buldoz_engine.plan`), between resolve and diff:

1. **Bottom-up.** A node's args are resolved first (refs to existing rows,
   autonames, nested `fn`…). The observable result MUST equal sequential
   bottom-up evaluation; batching is an optimization.
2. **Known args → call.** Built-ins are evaluated in-engine. Provider
   functions are grouped per provider kind and sent **batched**
   (`CallFunctions`, [§ Wire protocol](#wire-protocol)); one provider
   process serves every call of its kind, whatever the backend instances —
   functions take no backend config and no credentials
   ([§ No credentials](#no-credentials-no-phase)).
3. **Memoized by argument hash.** Within a run, each distinct
   `sha256(JCS([<pinned fn ref>, args]))` is evaluated once; every
   occurrence shares the result, a refusal included. (A cross-run cache is
   a valid implementation choice — purity makes it safe — but not a
   contract.)
4. **The result is a plan value.** It validates against the return schema
   (else the call fails as below) and is inlined where the node stood —
   concrete in the plan like an autoname or a derived ARN.

The planner stays a pure function of its inputs: IR, rows, observations,
registries, **and the pinned function implementations** — the built-in
catalog version (the engine's, vectors-pinned) and the provider binaries
pinned in the lock and in plan `inputs.providers`. Same pins → same values.

**(FN2)** Implementation: the planner's `Knowledge` (`buldoz_engine.knowledge`)
resolves a call's arguments first — refs, autonames, nested calls, as for
any value — then hands the pinned ref and the plain arguments (`lit`
unwrapped) to one `buldoz_engine.functions.Functions` per plan, which holds
the memo: it checks the arity, that each argument is I-JSON and validates
against its parameter schema (non-literal arguments are checked here, not
at resolve), runs the implementation and validates the result against the
return schema. A result holding a `$t` key (`jsondecode` of such a text) is
wrapped in `lit`. An IR without calls costs nothing: no walk beyond the
resolve walk that already looks for refs, and one scan for the semantic
hash. Built-ins need no batching.

**(FN3)** Provider functions go to the run's process of their kind
(`Functions.providers`: the run's started clients), batched: before
planning each dependency level, the planner resolves the level's values
holding calls in a probing mode where a provider call not yet memoized is
recorded instead of sent (its value unknown for the probe, the probe's
effects discarded); the recorded calls go out as one `call_functions`
request per kind, their results fill the memo, and the probe repeats until
no call is new — so a level costs one batch per nesting depth (`f(g(x))`:
two). The level is then planned from the memo. A call met outside a
prefetch (an export read, a value resolved late) is sent alone; an IR
without provider functions skips the probing.

### Unknowns

An argument containing an unknown (at any depth) makes the call's result
`{"$t": "unknown", …}` with `certain: false` — even when the unknown it
came from was certain: a new ARN is certainly new, its parsed `region` need
not differ. The plan value **stays the expression**, exactly the `cel` rule
of [08 § Unknowns](08-plan.md#unknowns): `{"$t": "fn", "fn": …, "args":
[plan values]}`, its args resolved as far as the plan could, listed in the
plan's `unknowns` with where it flows.

**Late binding.** At apply, once the args are concrete, the executor
evaluates the node: built-ins in-engine, provider functions through the
provider — which the apply has anyway (every kind in `inputs.providers` is
pinned and started on first use; a kind used **only** by late-bound
functions is started for them, its binary checked like any other). Then the
envelope rule judges the concrete value as for any late-bound value. The
plan artifact embeds the function entries of its remaining `fn` values in
its `registry` section, like type entries, so apply validates the call
against the same signature with nothing on disk.

**(FN4)** What landed:

- **The plan value** (plan.schema.json `plan_fn`): `{"$t": "fn", "fn":
  <pinned ref>, "args": [plan values], "origin"?}` — `origin` is the
  program's call site, kept so an error at apply names it as one at plan
  would. It may stand wherever a plan value does: a property in `after`
  (and the diff entries showing it), an `interp` part (the known parts stay
  text around it), a `cel` env binding, another call's argument (nested
  calls are kept bottom-up), a node's `replace_on`. A call whose unknown is
  filled later in the same planning (a dependency planned first) is
  evaluated at plan as usual: only what is still unknown in the artifact is
  late-bound.
- **Certainty**: an unknown met only under a call is `certain: false` in
  `unknowns.flows_into`, and on a create-only path (or in `replace_on`) it
  makes a *possible* replace — the action stays an `update` whose
  `envelope` is `replace` — where the bare unknown would have made a
  certain one. Implementation: `buldoz_engine.knowledge.certainty` (the
  first unknown outside any call decides; one only under calls never
  certainly changes the value), used by the diff, `replace_on` and the
  plain-provider replace rule.
- **Sensitivity**: an argument holding an HMAC, or an unknown standing for
  a secret or a sensitive literal a plan without secrets could not read,
  is refused at plan (`plan.function`, "argument N is sensitive"), the
  arguments known or not; at apply, an argument filled from a sensitive
  attribute (another row's sensitive property, a generated secret) fails
  the action the same way ([§ Errors](#errors)).
- **Embedded entries** (08 § Artifact `registry`): the planner adds, under
  its function ref, the entry and entry hash of every function a remaining
  `fn` value calls (actions' `after`, nodes' `replace_on`) — built-ins
  included (`buldoz::…@v`, the namespace pinned in `inputs.registries`
  like any other). plan.schema.json shape-checks these (`function`,
  `params`, `return`; its `$ref`s stay the IR, registry-entry and
  permissions schemas); the engine loading a plan file
  (`planfile.EmbeddedRegistry`) checks each against its hash,
  function-entry.schema.json and the schema's semantic rules, and serves
  them to the evaluator (`embedded_function`): `planfile.registry`
  otherwise, before anything starts.
- **Evaluation** (`buldoz_engine.execute.Executor._late_call`): when an
  action's values are filled (before its journal intent, so a failing call
  sends and journals nothing; a node's `replace_on` calls too), each `fn`
  is evaluated over its filled arguments through the run's
  `functions.Functions` — the planner's in-process (its memo: a call made
  at plan is not made again), else one over the plan's embedded entries —
  one call at a time, memoized for the run: each distinct call once,
  whatever the number of sites. Built-ins run in the engine; provider
  functions go to the run's process of their kind, one request per call
  (no batching at apply: values arrive action by action). The result,
  `lit`-wrapped when it holds `$t` keys as at plan, is both what is sent
  and what `applied_inputs` stores; then the envelope rule re-diffs the
  action with it ([08 § Envelope rule](08-plan.md#envelope-rule-the-answer-to-q1)).
- **Providers at apply**: in-process, the run's providers (all pinned in
  `inputs.providers`). A plan file's apply starts the providers of its
  backends' kinds **and** of the namespaces of its embedded provider
  functions (a kind used only by late-bound calls), each binary checked
  against `inputs.providers` before it starts; then the hash check
  ([§ Hash check](#hash-check)) for those functions. A built-in version
  the engine does not implement refuses the plan file before anything
  starts (`planfile.registry`, naming the function and the versions the
  engine has).

### Errors

A function call that fails — a diagnostic from `CallFunction`, a catalog
error (bad CIDR, invalid template), a return value failing the return
schema — is **deterministic**: retrying is pointless.

- **At plan**: the plan is refused, `plan.function` (no artifact), naming
  the node's address and property path, the fn ref, the provider's message
  and the call-site `origin`:
  `plan.function: buldoz::cidrsubnet@1 at main.py:12 (network/subnet:a CidrBlock): netnum 300 does not fit in 8 new bits`.
  **(FN2)** Also an argument or result failing its schema, an argument
  that is not I-JSON or is sensitive, a built-in version this engine does
  not implement. **(FN3)** A provider function whose kind has no provider in
  the run, or whose request fails as a whole (the process dies, the RPC
  errors), is `plan.function` too, the message naming the provider; the
  plan is not retried.
  A refusal of the Registry layer at resolve stays `plan.registry`.
- **At apply** (late-bound): the action fails (`Invalid` class, no retry),
  dependents are blocked, independent branches continue; the journal entry
  closes as for any failed action. The error carries the same naming.
  **(FN4)** The outcome's error is class `Invalid`, code `function`, its
  message `plan.function`'s (`<ref> at <file>:<line> (<address> <path>):
  <message>`). The call is made before the action's journal intent, so no
  entry is opened and nothing is sent; the refusal is memoized, so another
  site of the same call fails without a second call. Every failure is this
  one: a refusal, a result failing the return schema, a sensitive
  argument, no provider of the namespace, a provider request that fails as
  a whole.

## Synth-time results

A program that **branches on** a function result (truth value, comparison,
slicing — anything [12 § A4](12-frontend.md#a4-deferred-functions-apply)
calls inspection) needs the value during synth. That goes through the
existing synchronous lookup channel, pinned in the lock:

- The front-end sends `lookup` ([06 § Methods](06-synth-rpc.md#methods-synth--engine))
  with kind `fn:<pinned fn ref>`, `backend: null` and `args: {"args": [ … ]}`
  (positional array wrapped in the lock's args object); every argument must
  be a literal at synth (`fe.unknown_at_synth` otherwise, naming the
  argument); a nested call is inspected first, its own lookup. A front-end
  asks once per distinct call and synth, and the answer counts in
  `lock_hash` like any consumed entry.
- Lock entry ([06 § Lock file](06-synth-rpc.md#lock-file)): kind
  `fn:aws::arn_parse`, **no** `backend` key (functions are
  instance-independent), key `sha256(JCS([kind, null, args, null]))`;
  the kind pattern of lock.schema.json has `fn:<ns>::<name>(@<v>)?`, and
  such an entry's `args` is exactly `{"args": [ … ]}` (FN5).
- **(FN5)** The engine refuses (`InvalidArgs`) a malformed ref, a backend,
  other `args`, a built-in ref without its version or a provider ref with
  one (one lock key per call: the ref as the IR pins it).
- **resolve mode**: hit → answer; miss → the engine evaluates the call once
  — built-ins in-engine, a provider function through the run's provider of
  its namespace (started on first use, its entry hash checked before the
  first call, [§ Hash check](#hash-check)) — and writes the entry. A failing
  call is `LookupFailed` naming the ref; a result holding a `"$t"` key
  cannot be locked (`LookupFailed`; inspect it with `cel()` at apply).
- **strict mode** (`--locked`): miss → `LockMiss` with the call's origin,
  **nothing evaluated, no provider started** — the synth-cost and
  reviewed-code properties hold: a pull request cannot make `bdz synth
  --locked` start anything new, and the lock diff is the review.
  **(decided 12-23, FN5)** Under `--locked`, `bdz plan` (and every command
  that runs synth: `apply` without a plan file, `destroy`, `refresh` with
  the program) starts the project's configured providers only **after**
  synth has passed the lock check: a lock miss starts no provider process
  at all. Without `--locked`, providers still start in parallel with synth
  (as for inventories: the start overlaps the program's run). One
  exception: a store whose KEK is a KMS key starts its provider for the
  keys before synth, `--locked` or not.
- `bdz lock refresh --kind fn:…` re-resolves — the escape hatch after a
  provider upgrade that changed a function's behaviour (the diff is the
  review; the pure contract makes it rare).
- **Built-ins in the lock too (decided 12-21, [Decisions](#decisions-antoine-2026-12-21) 2).** A
  `fn:buldoz::…@1` result can never change under its version, so its lock
  entry is noise — but it is the one rule that keeps synth determinism
  defined by "sources + lock + hello + recorded answers"
  ([06 § Determinism rules](06-synth-rpc.md#determinism-rules-checked-in-conformance))
  with no "engine version" term, and strict mode stays miss-or-hit with no
  special class.

A result **not** inspected stays lazy (the node), costs nothing at synth
and no lock entry. `apply(fn)` over a function result follows A4 unchanged:
args known (literals, values the engine answers through `known`) → the
front-end evaluates through the same `fn:` lookup and runs the function for
real; args unknown → traced. The Output stays the call node in the IR either
way: the engine computes the same value at plan (purity).

**(FN5)** What inspects, per language ([12 § A10](12-frontend.md#a10-function-calls)):
Python — truth value, `==`/`!=`, `int()`, `float()`, `len()`, iteration,
`in`, indexing, a format spec; JavaScript — `Number()`, iteration,
`.length`, indexing (it cannot intercept truthiness or `==`). Function
calls met while reading another stack's exports
([16](16-remote-values.md)) or answering `known` are evaluated with the
same run's functions — provider functions through the run's providers.

## Wire protocol

### Semantic operation

[05 § Operations](05-backend.md#operations) gains one row:

| Op | Req | Purpose |
|---|---|---|
| `call_function` | with declared functions | Evaluate pure declared functions; plan time and late binding. |

### No credentials, no phase

Function calls are served **before and without** `ConfigureProvider` /
`UpdateCredentials`, as Terraform serves provider functions: a function may
not depend on provider configuration, credentials, or anything but its
arguments. The extension request carries no `Phase` (the one operation that
is phase-less); `whoami` is never checked for it. A provider whose function
touches configuration or I/O fails the kit ([§ Purity contract](#purity-contract-and-kit-checks)).

### buldoz.v1 delta (additive)

```proto
service Extension {
  // 20 § Evaluation. Batch of pure function calls; JSON values, taxonomy
  // errors. Served when DescribeResponse.functions is non-empty. No phase,
  // no credentials: functions depend on their arguments only.
  rpc CallFunctions(CallFunctionsRequest) returns (CallFunctionsResponse);
}

message DescribeResponse {
  // function ref ("aws::arn_parse") → info; absent/empty = no functions.
  map<string, FunctionInfo> functions = 10;
}

message FunctionInfo {
  string registry_entry_hash = 1;  // "sha256:…" of the function entry implemented (11)
}

message CallFunctionsRequest {
  repeated Call calls = 1;
  message Call {
    uint32 call_id = 1;      // echoed; unique within the batch
    string function = 2;     // bare name, as tfplugin: the kind is the process
    repeated JsonValue args = 3;
  }
}

message CallFunctionsResponse {
  repeated Result results = 1;
  message Result {
    uint32 call_id = 1;
    oneof result {
      JsonValue value = 2;
      Error error = 3;       // INVALID for a bad argument; deterministic, never retried
    }
  }
}
```

### Plain mapping row

[05 § Operation mapping](05-backend.md#operation-mapping) gains:

| Semantic op | Extension (Buldoz providers) | tfplugin6 fallback (plain Terraform providers) | Lost in fallback |
|---|---|---|---|
| `call_function` | `CallFunctions` (batch, JSON values, taxonomy errors) | `GetFunctions` at recording time (the generated layer); `CallFunction` per call, arguments and result as cty `DynamicValue`s (msgpack) typed by the signature; `FunctionError` / diagnostics → `Invalid` | batching (one RPC per call); typed errors |

tfplugin5.10 carries the same two RPCs, so protocol-5 providers
(hashicorp/aws, time…) serve their functions through the existing v5
fallback layer.

### Hash check

`DescribeResponse.functions[f].registry_entry_hash` is compared, for every
function the run evaluates (plan or late binding), with the engine's entry
hash, under the rule of [05 § describe](05-backend.md#describe--description)
`types[t].registry`: a mismatch refuses the run before any call for those
functions. Plain providers list nothing (the engine built the entries
itself); the engine never compares what is not listed. **(FN4)** A plan
file's apply compares the embedded entries of the provider functions it
left for apply (`apply` refused, `RegistryMismatch`, before any call).

**(FN3)** Implementation: `buldoz_engine.backend.check_function_entries`,
run with the registry check after `describe`
(`RegistryMismatch` → the run is `refused`), over the provider functions
the IR calls (`buldoz_engine.functions.provider_function_refs`: resources'
properties and lifecycle, outputs). Extension calls go through
`BackendClient.call_functions` (one `CallFunctions` request per batch,
bare names, a request error → every call of the batch fails); plain ones
through `PlainBackend.call_functions`: one `CallFunction` per call on a
process launched for functions and never configured (the schema process
when still unused), arguments encoded and results decoded by
`buldoz_provider.functions` from the entry's signature (`{}` = dynamic and
nullable, a `["…", "null"]` type = `allow_null_value`). The SDK serves
both: `Extension(registry, index, functions=Functions({...}))` answers
`Describe.functions` (each entry's `digest`) and `CallFunctions` (arity,
null and schema checks → `INVALID`, a `FunctionError` → `INVALID`, a result
failing the return schema → `FATAL`), `plain.Provider(registry,
functions=…)` answers `GetFunctions` / `CallFunction` and lists the
functions in `GetProviderSchema` / `GetMetadata`;
`buldoz_provider.tfplugin5.v5_servicer` serves a provider's plain surface
over tfplugin5. Bundle loaders (buldoz-core `Bundle.types()`,
`Bundle.functions()`) leave function refs out of type lists.

## The built-in `buldoz` functions provider

Served **inside the engine**: no process, instant, namespace `buldoz`,
reserved — a `[providers]` entry with key `buldoz` is a configuration
error. Its bundle ships with the engine, is pinned like any other (IR
`registries.buldoz`, lock `registries.buldoz`, entries embedded in plans),
and its root changes only when the catalog does. Front-end surface:
`buldoz.fn.<name>` (`b.fn.<camelName>` under Deno), stubs from the bundle.
**(FN5)** The engine names the bundle in every synth's
`hello.registries.buldoz` (`{root, path}`, like a project registry); the IR
pins its root in `registries.buldoz` when the program calls a built-in.
buldoz-python ships a copy for `buldoz.testing` (its `vendor/SOURCES.json`).
An engine asked to evaluate a built-in version it does not implement (a
plan file from a newer engine) refuses before any call, naming the function
and both versions.

### The line

A function is built in only if **all five** hold (D5):

1. pure and deterministic — no I/O, clock or randomness;
2. cloud- and OS-neutral;
3. its exact output matters across languages (byte-identical whatever the
   front-end: the reason to centralize it);
4. stable — defined by an RFC or a standard format;
5. small.

**Confirmed out**: gzip (zlib-version-dependent bytes, fails 4); cloudinit
(Linux-image-specific, evolving format, fails 2 — a separate opt-in
function provider later, D9); uuid/random (derived values, D1/U2); TLS and
passwords (generators, U3); `http`/`external` (lookups, U7); archives
(assets, U8); cloud helpers like `arn_parse` (the cloud provider's own
functions). SDKs keep what is native to the language (D4): f-strings, the
language's JSON, its templating.

### Catalog

Every function: UTF-8 strings in, I-JSON values throughout
([01 § Values](01-ir.md#values): numbers within ±(2^53−1)); every error
deterministic with a message naming the argument. Byte-exactness is pinned
by shared vectors, `conformance/fixtures/functions/vectors.json`
(`{vectors_version, functions: {ref: [{args, result | error}]}}`), run by
the Python prototype, the Rust engine and every front-end's eager path —
the JCS / autoname / U8 discipline.

| Function | Signature | Normative behaviour |
|---|---|---|
| `buldoz::base64encode@1` | `(s: string) → string` | RFC 4648 § 4 with padding, over the UTF-8 bytes of `s`. |
| `buldoz::base64decode@1` | `(s: string) → string` | Strict RFC 4648 § 4 (padding required, no whitespace); the decoded bytes MUST be valid UTF-8, else error. |
| `buldoz::jsonencode@1` | `(v: any) → string` | **RFC 8785 (JCS)** — canonical: sorted keys, shortest number spelling. Deliberately not Terraform's spelling ([§ Migration](#migration)). |
| `buldoz::jsondecode@1` | `(s: string) → any` | RFC 8259 parse with I-JSON constraints: duplicate keys refused, numbers within the IR range. |
| `buldoz::yamlencode@1` | `(v: any) → string` | Deterministic YAML 1.2: block style, 2-space indent, keys in JCS order, numbers/booleans/null as JCS spells them, strings quoted only where YAML requires, trailing newline. The exact style is fixed by the vectors. |
| `buldoz::yamldecode@1` | `(s: string) → any` | YAML 1.2 **core schema**, exactly one document; aliases allowed, cycles refused; map keys MUST be strings; numbers within the IR range. |
| `buldoz::sha256@1` / `sha1@1` / `md5@1` | `(s: string) → string` | Lowercase hex digest of the UTF-8 bytes of `s`. |
| `buldoz::hmac@1` | `(algorithm: "sha256"\|"sha1"\|"md5", key: string, message: string) → string` | RFC 2104 over UTF-8 bytes, lowercase hex. For non-secret keys only ([§ Sensitivity](#sensitivity)). |
| `buldoz::cidrsubnet@1` | `(prefix: string, newbits: int, netnum: int) → string` | Terraform semantics, IPv4 and IPv6: extend the prefix length by `newbits`, select subnet `netnum` (`0 ≤ netnum < 2^newbits`, `prefixlen + newbits` within the family). The input MUST be canonical (host bits zero — `10.0.0.1/24` is an error; stricter than Terraform on purpose, `cidr@1`'s canonical form). Output canonical, IPv6 per RFC 5952. |
| `buldoz::cidrhost@1` | `(prefix: string, hostnum: int) → string` | Terraform semantics: host `hostnum` within the prefix; negative counts from the end (`-1` = last). Canonical input required; bare address out. |
| `buldoz::cidrnetmask@1` | `(prefix: string) → string` | Dotted-decimal mask; IPv4 only (IPv6 is an error, as in Terraform). |
| `buldoz::templatefile@1` | `(template: string, vars: object) → string` | Full Terraform template syntax over the **text** given ([§ templatefile@1](#templatefile1)). |
| `buldoz::timeadd@1` | `(timestamp: string, duration: string) → string` | RFC 3339 timestamp plus a duration: ISO 8601 (`PT1H30M`, `-PT20M`) or Go-style (`1h30m`, `-20m`; the D4 migration aid, fixed by vectors). Calendar units (`P1M`, `P1Y`) refused: no fixed length. Output RFC 3339, the input's UTC offset and fractional seconds kept. Never "now": the plan's clock is U5's, not a function. |
| `buldoz::formatdate@1` | `(spec: string, timestamp: string) → string` | Terraform's `formatdate` specification (`YYYY`, `MM`, `DD`, `hh`, `mm`, `ss`, `ZZZ`, quoted literals…), English names, reproduced by the vectors. RFC 3339 input, its offset honoured. |

**(FN2)** What the implementation settled (`buldoz_engine.builtin_functions`;
the signatures are [builtin-functions/](builtin-functions/README.md), the
behaviour the vectors):

- **Arguments**: every argument is checked against its parameter schema and
  for I-JSON (integers within ±(2^53−1), finite numbers, valid Unicode)
  before the function runs; an integer parameter accepts an integral number
  (`3.0`). Errors name the parameter (`netnum: 300 does not fit in 8 new
  bits (0 to 255)`); decoders return integral numbers within the IR range as
  integers (`1.0` → `1`), as JCS spells them anyway.
- **base64decode**: the canonical encoding only — padding bits must be zero
  (`Zh==` is refused), so decode then encode gives the input back.
- **jsondecode**: `NaN`/`Infinity`, duplicate keys, lone surrogates and
  integers beyond ±(2^53−1) refused.
- **yamlencode**: sequences under a key are indented two spaces; a
  collection inside a sequence is compact (`- k: v`, `- - x`); empty
  collections are `{}` / `[]`. A string is plain unless it is empty, has
  leading or trailing spaces, starts with an indicator
  (`` -?:,[]{}#&*!|>'"%@` ``) or `...`, holds `: ` or ` #`, ends with `:`,
  holds a character outside YAML's printable set (tab, line breaks, C0/C1
  controls, U+2028/9, BOM), or would be read as another type by a **YAML
  1.2 core-schema or a YAML 1.1** reader (`true`, `yes`, `on`, `y`, `~`,
  `10`, `010`, `0x1F`, `1e3`, `.5`, `1:20`, `2001-12-14`, `<<`, `=`…): then
  double-quoted with YAML escapes (`\n`, `\t`, `\"`, `\\`, `\xNN`,
  `\uNNNN`, `\UNNNNNNNN`). A key longer than 1024 characters is written as
  an explicit key (`? k` / `: v`).
- **yamldecode**: the 1.2 core schema's resolution only (`yes` is a string,
  `010` is 10, `0o10` is 8, dates are strings, `<<` is an ordinary key);
  tags outside the core schema (`!!binary`, `!!timestamp`, `!!set`…) and
  unknown tags refused; a document expanding to more than 100,000 values
  (aliases) refused.
- **CIDR**: the three functions take the canonical prefix only
  (`address/length`, decimal length, no netmask, no leading zero, host bits
  zero; `cidrnetmask` too, for one parser); `newbits` and `netnum` below
  zero refused. IPv6 output per RFC 5952, IPv4-mapped addresses in their
  mixed form (`::ffff:10.3.0.0/112`).
- **timeadd**: RFC 3339 with an uppercase `T` and `Z` or `±hh:mm`, seconds
  `00`–`59`, up to 9 fraction digits, years 0001–9999 (input and result).
  ISO 8601 durations take weeks and days as fixed 7×86,400 s and 86,400 s
  (the offset is fixed, so a day has no DST) and a fraction on seconds
  only; Go-style ones take `ns us µs μs ms s m h` and fractions on any
  unit, computed exactly and truncated to the nanosecond; `0` alone is
  zero. The output keeps the offset as written (`Z`, `+00:00`) and at least
  the input's fraction digits (`.500` stays `.500`; a sum needing more
  shows them, trailing zeros beyond the input's dropped).
- **formatdate**: runs of one ASCII letter are sequences (an unknown run,
  `YYY` or `x`, is an error naming it); `'…'` is literal text, `''` a quote
  (inside or outside); any other character is copied. `ZZZ` is `UTC` and
  `Z` is `Z` for a zero offset (`Z`, `+00:00`, `-00:00`).

### templatefile@1

The engine-side function takes the **template text**: the front-end stub
`buldoz.fn.templatefile(path, **vars)` reads the file at synth (reads are
allowed, [06 § Sandbox](06-synth-rpc.md#sandbox)) and emits the node over
its content — paths never leave synth, so no absolute path can reach the
IR, the plan or state (the template provider's issue #19, solved by shape).

Scope, normative:

- **Syntax**: the full Terraform template language — `${…}` interpolation,
  `%{ if }` / `%{ else }` / `%{ endif }`, `%{ for x in … }` / `%{ endfor }`,
  strip markers (`~`), escapes (`$${`, `%%{`).
- **Expressions** inside `${}` / `%{}`: the full HCL expression grammar
  over the given `vars` — literals, attribute and index access, operators,
  conditionals, `for` expressions and splats.
- **Function calls** inside a template resolve to the built-in catalog
  only, by their **Terraform names** (`jsonencode`, `jsondecode`,
  `yamlencode`, `yamldecode`, `base64encode`, `base64decode`, `sha256`,
  `sha1`, `md5`, `cidrsubnet`, `cidrhost`, `cidrnetmask`, `timeadd`,
  `formatdate`); any other name is an error naming the function and this
  rule. No recursion into `templatefile`.
- **Unknowns**: a `vars` value that is unknown and is interpolated **as a
  whole** (`${var}`, `${var.attr}` where the path resolves to the unknown)
  renders to an `interp` part, so the plan shows the surrounding text with
  only the unknown named — better than a blob "known after apply". An
  unknown reached by a directive or inside a computing expression makes the
  whole result unknown, late-bound at apply ([§ Unknowns](#unknowns)).
- The rendering is **versioned**: `@1`'s behaviour (escaping included) is
  frozen by the vectors; a change is `@2` (the template provider's 2.0
  escaping break, solved by versioning).

**(FN6)** What the implementation settled (`buldoz_engine.templates`; the
vectors are `buldoz::templatefile@1`'s cases of
`conformance/fixtures/functions/vectors.json`, rendered by Terraform 1.17.3's
`templatefile` and matched byte for byte, refusals included):

- **Terraform's renderer, reproduced** where a `.tftpl` file can see it:
  HCL's scanner (literal tokens up to a newline; `~` trims the adjacent
  token only; one leading byte order mark skipped; from a carriage return
  not followed by a newline the rest of the template is literal text, an
  invalid character inside an expression or a heredoc), cty's values
  (512-bit binary floats rounded to nearest even, written in positional
  notation — `${1/3}` has Terraform's 154 digits, a computed `-0` is
  `-0`; strings NFC-normalized; unsafe conversions: `"5" + 1` is 6,
  `"true"` is a bool where one is needed, `1 == "1"` is false; objects
  iterate in key order), HCL's evaluation (a conditional's two results
  unified as cty does — `c ? 1 : "s"` is `"1"`, `c ? [1] : ["a", 2]` is
  `["1"]`, a number and a bool refused; `&&`/`||` decided by a controlling
  operand whatever the other's errors; a splat of null is `[]`), and
  `templatefile`'s checks before rendering (every `vars` key an
  identifier, every variable the template references — in any branch — a
  key of `vars`).
- **The result is a string.** Terraform's `templatefile` passes a template
  that is a lone `${x}` through unconverted (a list stays a list); `@1`
  converts it as `templatestring` does: a number or a bool gives its text,
  a null or a collection is an error.
- **Where buldoz differs on purpose** (each a vector with a `note` or a
  refusal's `reason`): catalog calls are the catalog's (`jsonencode` is JCS,
  `yamlencode` its own style, `cidrsubnet` wants the canonical prefix);
  other Terraform functions (`upper`, `join`, `length`…) are refused naming
  the rule; `vars` are I-JSON (no integer beyond ±(2^53−1), no `-0`: JCS
  writes it `0`); a division by zero is refused (Terraform's `+Inf` has no
  I-JSON spelling). As in Terraform, `core::md5(…)` names the same function.
- **Errors** name the argument and the position:
  `template:<line>:<column>: …` (syntax, evaluation, a catalog refusal
  wrapped with the call) or `vars: …` (a name, a missing key).
- **Unknowns at plan** (the planner, `knowledge`): the call's `vars` are
  rendered as plan values. An interpolation whose value is exactly a value
  known only at apply (an `unknown`, an `interp` — its parts spliced —, a
  late-bound `fn` or `cel`) becomes a part of the result's `interp`; any
  other use (a directive, an operator, a call, a traversal into it, a
  nested string, a conditional's result) makes the call late-bound, its
  entry embedded. A template that uses no such value is text. A refusal
  found at plan (syntax, a missing variable, an error over known values)
  is `plan.function` then: the values known at apply cannot change it.
  The `interp` part is written at apply by the interp rules (01 § Values),
  so a value that turns out not to be a string is spelled as an `interp`
  spells it (a number with an exponent, `null`, a list as JSON) where
  Terraform would write positional digits or refuse.
- **The front-end sugar** (12 § A10): `buldoz.fn.templatefile(path,
  vars=None, /, **vars)` (Python) and `b.fn.templatefile(path, vars?)`
  (Deno; `path` a string or a `URL`) read the file at synth — a relative
  path from the program root, the bytes as UTF-8 with their line ends,
  `fe.invalid_value` when it cannot be read or is not UTF-8 — and emit the
  call over its text; the stubs (`fn.pyi`, `buldoz.d.ts`) type that
  signature, not the entry's. Synth reads only what it is given: no
  template directory is scanned, and the IR holds no path (the A8 case
  `fn-templatefile`).

## Purity contract and kit checks

The contract, normative for every declared function (providers, project
providers, the catalog):

1. Same arguments → **byte-identical** result (JCS-compared), across calls,
   processes, machines and — for the catalog — languages and engines.
2. No I/O: no network, filesystem, environment, credentials.
3. No clock, no randomness.
4. The result depends on the arguments only: not on provider config, not on
   call order, not on other calls.
5. Errors are results too: same arguments → the same refusal.

The **contract kit** (CF-02) grows function checks, run against any
provider that declares functions (the fake declares a covering set,
including a control `impure` that must make the kit fail):

- `GetFunctions` / `Describe.functions` agree with the bundle's entries
  (names, arity, types, entry hashes);
- each function called twice with the same vectors → byte-identical
  results; once on a **fresh process** → identical again;
- calls served **before** `ConfigureProvider` / `UpdateCredentials` (the
  kit configures nothing first);
- an out-of-range argument → a deterministic `Invalid`-class error (plain:
  a diagnostic), identical when repeated;
- no sensitivity marks on results (a function result is plain by
  construction; a provider wanting a sensitive result has a resource or a
  lookup, not a function).

The engine's memoization means an impure function is also masked within a
run — the kit, not production, is where impurity must surface.

**(FN3)** Implementation: `check_functions` (in the kit's `CHECKS`, over
`Describe.functions` and `CallFunctions`) and `plain_check_functions` (in
`PLAIN_CHECKS`, over `GetFunctions` and `CallFunction`). They run when the
driver has `function_entries()` (the bundle's entries by ref) or the
provider declares functions; the driver gives `function_vectors()` (ref →
argument lists, at least one per function), optionally
`function_refusals()` (ref → arguments the provider must refuse) and
`fresh_channel()` (a context manager yielding a channel to a new process,
asked nothing yet). Each vector is called twice in one batch, again in a
second batch and once on the fresh process, results JCS-compared; a wrong
arity must be refused too. The kit configures nothing first, so every call
is served before `ConfigureProvider`. The fake's controls:
`control.functions(impure=[name…])` (each call's result differs) and
`control.functions(hashes={ref: hash})` (another `Describe` entry hash,
FN-11) ([PROTOCOL.md](../../../packages/buldoz-fake/src/buldoz_fake/PROTOCOL.md)).

## Project providers

Spec 19's machinery extends unchanged:

- the SDK adds a declaration (final spelling at implementation, FN7):

  ```python
  @project.function
  def normalize_slug(s: str) -> str: ...
  ```

- the compiled entry lands in the provider's generated bundle at resolve;
  the ref is `<kind>::<name>`; the **fingerprint** pins the code
  ([19 § Fingerprint and lock](19-project-providers.md#fingerprint-and-lock)),
  so plan-time evaluation runs exactly the reviewed code, and `--locked`
  refuses a fingerprint mismatch **before the worker starts** — also for a
  synth-time `fn:` lookup miss (strict mode never spawns);
- calls run in the provider's worker under its allowances (default: no
  net, no run, no reads outside the boundary — which is also what purity
  demands); the function checks of the kit run against the suite's sample
  project provider;
- function results from project code are engine-evaluated at plan and
  memoized like any other; the plan pins the fingerprint, and apply
  recomputes and refuses a mismatch before late binding anything.

## Migration

| From | To | Notes |
|---|---|---|
| Terraform `provider::aws::arn_parse(...)` and every provider function | `<kind>.fn.<name>(...)` | free through the plain path: the recording's `GetFunctions` generates the entries, `CallFunction` evaluates. |
| Terraform core built-ins (`jsonencode`, `base64encode`, `cidrsubnet`, `timeadd`, `formatdate`…) | `buldoz.fn.*`, or the language (D4) | `buldoz::jsonencode@1` is canonical (JCS) where Terraform's is not: an existing value built with Terraform's spelling may show a **one-time diff**, equal under `json_semantic@1` where the property binds it; the importer says so. |
| `templatefile(path, vars)` / `data "template_file"` | `buldoz.fn.templatefile(path, **vars)` | same `.tftpl` files; full syntax (`@1`). |
| **Pulumi invokes** (`aws.ec2.get_ami`, `getCallerIdentity`…) and Terraform **data sources** | **not functions** — lookups ([06](06-synth-rpc.md#lock-file)) | they read the world; they stay lock-pinned lookups and data sources, unchanged by this spec. |
| hashicorp/time functions (`rfc3339_parse`, `duration_parse`…) | free via the plain path (`tftime::…`), or Python's `datetime` (D4) | nothing to build. |
| cloudinit | a separate opt-in function provider later (D5/D9), or the language's MIME library | **not** built in. |
| gzip anywhere | nothing | refused by the line (rule 4); U1's "no compression" rule stands. |

## Conformance (`FN-`)

The fake provider declares functions (echo/concat-style, a typed-error one,
the `impure` control); the suite's sample project provider
declares one. Catalog vectors run on both engines and every front-end.

| ID | Test |
|---|---|
| FN-01 | Bundle: function entries validate against `function-entry.schema.json`, index keys with `::` map to them, the root hash covers them (changing one changes the root); the front-end builds `ns.fn.*` stubs (and `bdz sdk stubs` emits them) from the bundle with **no provider process started** (marker file absent); building twice gives the same root. **(FN5)** The fake registry bundle carries the fake's functions; stubs: the engine's golden `fake.d.ts`/`buldoz.d.ts`, buldoz-python's `.pyi` tests, `bdz sdk stubs` in `conformance/cli/test_cli.py`, buldoz-javascript's typed sample (`tests/stubs_test.ts`). |
| FN-02 | IR: the `fn` tag validates (ir.schema.json); unknown function, ambiguous version, wrong arity, a literal arg failing its schema, a sensitive arg → `ir.unknown_function` / `ir.fn_version_ambiguous` / `ir.fn_arity` / `ir.fn_arg_type` / `ir.fn_sensitive_arg`, each with the node's origin and the property path; an unversioned ref is pinned at resolve; `origin` on the value is stripped from the semantic hash. **(FN5, front-end half)** The A8 cases `fn-builtin`, `fn-provider` (the call node, pinned refs, `registries`), `err-fn-sensitive-arg` (`fe.sensitive_function_arg`), `err-fn-arity` (`fe.invalid_value`), `err-fn-unknown-arg` (`fe.unknown_at_synth`). |
| FN-03 | Plan evaluation: known args → the concrete value in the plan (an `fn` over a literal, over a ref to an existing row, nested `fn`, inside an `interp` and a `cel` env); the same call twice in one IR → one provider call (memoized by argument hash); N calls of one kind → one `CallFunctions` batch per dependency wave (call count); built-ins make no process. |
| FN-04 | Unknowns: an `fn` over an attribute created in the same plan stays `{"$t":"fn",…}` in the artifact (listed in `unknowns`, `certain: false`), the executor evaluates it at apply, the cloud and the row hold the computed value, the next plan is empty — in-process and through a plan file (the function entry embedded, bundle deleted from disk). |
| FN-05 | Errors: a failing call at plan → `plan.function` naming the fn ref, the address, the property path and the call-site origin, no artifact; late-bound at apply → the action `failed` (`Invalid`, no retry, one call), dependents blocked, independent branches done. |
| FN-06 | Synth inspection: branching on a provider-function result sends one `fn:` lookup; resolve mode writes the lock entry (kind `fn:<ns>::<name>`, no backend) and a second synth makes no call; strict mode miss → `LockMiss` with the call's origin and **no provider process spawned**; `bdz lock refresh --kind fn:…` re-resolves; built-in calls are locked the same way (decided 12-21). **(FN5)** `conformance/functions/test_fn06_synth.py` (the synth host, raw RPCs: entries, key, strict, `InvalidArgs`), `conformance/cli/test_cli.py` (`bdz` with a spawn-marker provider), the A8 cases `fn-inspect` and `err-fn-lock-miss` in every front-end. |
| FN-07 | Catalog vectors: every `buldoz::*@1` function passes `conformance/fixtures/functions/vectors.json` (results and errors, byte-compared) on the Python engine, the Rust engine and each front-end's eager path; `jsonencode` output is JCS; `base64decode` of non-UTF-8 and `cidrsubnet` of a non-canonical prefix are the vectors' errors. |
| FN-08 | `templatefile@1`: the syntax vectors (directives, strips, escapes, catalog calls by Terraform names) render byte-identically; an unknown interpolated whole → `interp` with the text around it in the plan; an unknown under a directive → the result late-bound, applied correctly; an unknown function name → error naming it; a path never reaches the IR (grep). **(FN6)** `conformance/functions/test_fn08_templatefile.py` (vector coverage, plan values, the apply through `fixtures/engine/functions.py` case `template`), the vectors through FN-07, the A8 cases `fn-templatefile` and `err-fn-template-file`, the engine host's IR grep in `conformance/frontend/test_cases.py`. |
| FN-09 | Purity kit (CF-02): the fake's functions pass the checks of [§ Purity contract](#purity-contract-and-kit-checks); with the `impure` control on a function the kit fails naming it; calls are served before any `ConfigureProvider` (call log). |
| FN-10 | Plain mode (`extension(off)`): the same program evaluates through per-call `CallFunction` (msgpack `DynamicValue`s typed by the signature), same plan values; the recording carries `GetFunctions` and the generated layer builds the same entries (RG-12 extension); a tfplugin5 provider's functions work through the v5 channel. |
| FN-11 | Hash check: the fake serving another `registry_entry_hash` for a function the run evaluates → plan and apply refused before any call, naming both hashes (the EN-54 rule for functions); a function the run does not use may differ. |
| FN-12 | Project provider: a declared function lands in the generated bundle, evaluates at plan in the worker, memoizes; editing the function's file changes the fingerprint → `--locked` refuses before spawn (PP-04 rule), a plan file applies only at the pinned fingerprint. |
| FN-13 | Real providers (`BULDOZ_TEST_REAL_PROVIDERS=1`): a pinned Terraform provider with functions (hashicorp/time) — recording, generated entries, one `CallFunction` through the plain path equals the vector. |

## Build order

Each step is usable on its own. The 01/05/06/07/08/11/12 deltas and the
schema changes land with the step that implements them.

| # | Step | Repos | Closes |
|---|---|---|---|
| FN1 | Registry: `function-entry.schema.json`, entries in bundles (index, build, layers, provenance), recordings gain `GetFunctions`, generated layer for plain providers **(done)** | buldoz | FN-01 (bundle half), FN-10 (layer half) |
| FN2 | IR `fn` tag (ir.schema.json), resolve validation, pinning; built-in `buldoz` provider in-engine with the catalog (minus templatefile) + vectors; plan-time evaluation and memoization **(done)** | buldoz | FN-02, FN-03 (built-ins), FN-07 (minus templatefile) |
| FN3 | Wire: `CallFunctions` in extension.proto, fake functions + controls, provider SDK serves both services' function RPCs, plain fallback (v6 and v5), hash check, kit checks **(done)** | buldoz, buldoz-python | FN-03, FN-05 (plan half), FN-09, FN-10, FN-11 |
| FN4 | Unknowns and late binding: `fn` plan values (plan.schema.json), embedded function entries, executor evaluation, apply-side errors **(done)** | buldoz | FN-04, FN-05 |
| FN5 | Front-ends: `ns.fn.*` stubs from the bundle, `bdz sdk stubs`, the `fn:` lookup path and lock kind (lock.schema.json), `fe.sensitive_function_arg`, A8 cases **(done)** | buldoz-python, buldoz, buldoz-javascript | FN-06, FN-01 (stub half), FN-02 (front-end half) |
| FN6 | `templatefile@1`: renderer, vectors, front-end file sugar **(done)** | buldoz, buldoz-python, buldoz-javascript | FN-08, FN-07 (rest) |
| FN7 | Project-provider functions: SDK declaration, generated-bundle entries, worker evaluation | buldoz-python, buldoz | FN-12 |
| FN8 | Real-provider check (hashicorp/time recording + plain call) | buldoz | FN-13 |

## Decisions (Antoine, 2026-12-21)

1. **Versioning: `@v` per function, built-ins only.** Provider functions are
   pinned by the provider's version or fingerprint; Terraform function names
   have no version slot.
2. **Built-ins write lock entries like any `fn:`.** One rule for every
   synth-time call: a catalog change shows up as a reviewable lock diff.
3. **(12-23) FN4: buldoz-core validates function entries** against its
   vendored `function-entry.schema.json` and the schema's rules when it
   reads a bundle ([§ Function references and signatures](#function-references-and-signatures)).
4. **(12-23) FN5: `--locked` starts providers after synth.** A strict
   plan starts the project's providers only once synth has passed the lock
   check; a normal plan keeps the parallel start
   ([§ Synth-time results](#synth-time-results)).
