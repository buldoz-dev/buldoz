# Terraform state migration: `bdz import terraform` (design, decided)

`bdz convert` writes a program and `tf-address-map.json`
([tf-convert.md](tf-convert.md)). `bdz import terraform` is the other half:
it reads the Terraform state and that map, and makes the converted program
**adopt every existing object under its new address**, so that the first
`bdz plan --strict` holds only adopts whose diff is empty ("the object
matches the program") and no strict finding. After `bdz apply`, a second plan
is empty. That is tf-convert's zero-diff migration, checked by its round-trip
test (§ Testing 4).

Branch `plan/tf-import`. Status: **design, decided** (Antoine, 12-31:
every ◆ as recommended, § [Decisions](#decisions-antoine-12-31)). Built
through I4 (§ [Build order](#build-order)): the core (#72,
`buldoz_engine.tfimport`), the contracts (#73), the command and the
adoption file read by plan (`buldoz_engine.tfimport_cli`, `adopt_file`),
and the converter's map `state` and `accounts` (buldoz-convert).

Context: [tf-convert.md](tf-convert.md) (§ Addresses and the address map,
§ Providers, backends and credentials, § The tfmap artifact `import`,
§ Testing), [utilities.md](utilities.md) D13 (keep values by default, warn
about plaintext secrets read from tfstate, offer rotation) and its
§ Migration from Terraform state, [01 § Adopt](../specs/m0/01-ir.md#adopt)
(and the #40 adopt diff, `adopt_differs`, built), [08](../specs/m0/08-plan.md),
[10](../specs/m0/10-credentials.md), [13](../specs/m0/13-cli-config.md),
[tf-address-map.schema.json](../specs/m0/tf-address-map.schema.json),
[tfmap.schema.json](../specs/m0/tfmap.schema.json).

## Summary

- **Read only, everywhere but the project.** The importer reads the
  Terraform state (a local file, or the S3 object the configuration's
  backend names) and never writes it, never takes its lock, never calls a
  cloud API other than that one `GetObject`, and never writes the Buldoz
  store. It writes two things into the project: an **adoption file** and
  the empty **account keys** of `buldoz.toml`.
- **Adoption stays a reviewed plan change.** Adoption is the existing
  `adopt` (01): the importer computes each object's primary identifier and
  records `address → identifier`; the engine adds those `adopt`s to the IR
  (◆1). `bdz plan --strict` is the zero-diff check; `bdz apply` imports,
  writes the ownership markers and creates the rows. Nothing is adopted
  without a plan the user reads.
- **Identity.** Plain path (`tf<name>:` types): the registry's primary
  identifier, read from the state attributes of the same names (the plain
  bundle's identity is `id`, or the identity schema's import attributes:
  [step17-plain.md](step17-plain.md)). Native types: the tfmap `import`
  rule of the node's part (main, `extra:<suffix>`, `split:<attr>`), which
  C4/C5 fill per Terraform type.
- **The address map is the whole contract** with the converter; two
  optional fields are added to it (◆4 `state`, ◆6 `accounts`).
- **Secrets** (D13): values marked sensitive in the state are listed (paths,
  never values) with what to rotate; an identifier that would carry one is
  refused. Values are kept: the importer copies no attribute value except
  identifiers and accounts.
- **Terraform's state after**: Buldoz never touches it. The report tells the
  user to freeze Terraform from import to the first Buldoz apply, then
  `terraform state rm` (or archive and delete the state, its object versions
  included, since they hold the secrets listed).

## Scope

In scope:

- Terraform state format 4 (Terraform ≥ 0.12, OpenTofu), unencrypted.
- State from a local file (`--state PATH`), from the `s3` backend
  (`--state s3://…`, or the backend the address map records, ◆4), and
  every other backend through `terraform state pull > state.json` (read
  only on Terraform's side too).
- Workspaces (`--workspace`): one Terraform workspace is one Buldoz stack.
- Managed resources of every provider the converter handled: plain path now,
  native types as the tfmap's `import` entries arrive.
- `count` / `for_each` instances, module instances, `moved` addresses,
  `removed` skips, folded resources (`property_of`), `extra` nodes.

Non-goals:

- Writing or locking Terraform state; moving state between Terraform
  backends.
- Running Terraform. The user's precondition is a Terraform state in sync
  with the cloud (`terraform plan` showing no changes); otherwise the
  first Buldoz plan shows those changes as adopt diffs, which is the right
  answer but not a zero-diff migration.
- Copying values into the program (the converter wrote the values from the
  configuration; the plan's adopt diff shows any difference).
- Utility-provider state (`random_*`, `time_*`, `tls_*`): their mechanisms
  (utilities U2/U3/U5) are not built. Until then they are plain types and
  adopt like any plain type, unless their identifier is sensitive (refused,
  § [Secrets](#secrets-d13)).
- Encrypted OpenTofu state: refused with "decrypt it first (`tofu state
  pull`)".

## CLI

```
bdz import terraform [--state PATH|s3://bucket/key?region=…] [--workspace NAME]
                     [--map FILE] [--registries NS=PATH]... [--dry-run]
                     [--report FILE] [--fail-on-secrets] [--json]
                     [-e ENV] [-s STACK] [-C DIR]
```

- Runs in the converted project (`-C`, `-e`, `-s` as every command: 13).
  The stack is the project's resolved stack; the adoption file and the
  account keys are that stack's.
- `--map` defaults to `tf-address-map.json` next to `buldoz.toml`. The map
  is validated against its schema and its semantic rules (schema
  description (1)–(4)); its `tfmaps` hashes are compared with the pinned
  bundles' `tfmap.json` (a mismatch warns: identifiers then come from the
  pinned map's rules).
- `--state` defaults to the backend the map records (◆4); without one, the
  command asks for `--state`. A local path is read as is; `s3://` through
  the S3 client the store already uses, with the credentials of ◆5.
- `--workspace` (default `default`): S3 key
  `<workspace_key_prefix, default "env:">/<NAME>/<key>`; local
  `terraform.tfstate.d/<NAME>/terraform.tfstate`.
- `--registries NS=PATH` gives a bundle whose tfmap the project does not
  pin (a converted plain program pins only `tf<name>`: the native bundle's
  tfmap, for `account_from` and the caller-identity facts, is otherwise
  taken from the installed `buldoz_<ns>` package when there is one).
- `--fail-on-secrets` exits 3 when the state holds plaintext secrets (◆7).
- `--dry-run` writes nothing: the report, and the adoption file it would
  write (`--json`: in the `import.report` event).
- Exit status: 0 written (or could be, with `--dry-run`); 1 error (state
  unreadable or encrypted, map invalid, a tainted or deposed instance ◆9,
  an account conflict ◆6); 3 written but something needs a human (◆10).
- The command never plans. Its last line is the next step:
  `bdz plan --strict` (exit 0 and only adopts with "the object matches the
  program" = zero diff).

## Reading the state

Format 4 is a JSON document: `version` (must be 4), `terraform_version`,
`serial`, `lineage`, `outputs`, `resources[]`. Each resource has `module`
(absent at the root, else `module.a["x"].module.b`), `mode`
(`managed` | `data`), `type`, `name`, `provider`
(`provider["registry.terraform.io/hashicorp/aws"].ops`, module-scoped
`module.x.provider[…]`), and `instances[]` with `index_key` (absent, a
number for `count`, a string for `for_each`), `attributes`,
`sensitive_attributes` (paths of values marked sensitive), `status`
(`tainted`), `deposed` (a deposed object's key), `identity`.

- The Terraform address of an instance is rebuilt as Terraform prints it:
  `module.a["x"].aws_subnet.private[0]`, keys JSON-quoted.
- `data` instances are never adopted. They are read for one thing: the
  backend facts (account) of their provider (◆6).
- `tainted`: Terraform would replace the object on its next apply; deposed:
  a leftover of a failed create-before-destroy. Both are listed (◆9).
- `outputs`: unused (the converter turned outputs into exports).
- `attributes_flat` (format-3 leftovers inside a v4 file, rare) is
  refused: run `terraform apply -refresh-only` once to rewrite it.

## Matching state instances through the map

For each managed instance, in this order:

1. **Explicit entry** with the same `tf` (an instance address, keys
   included).
2. **Pattern**: an entry whose `tf` holds placeholders (`[<i>]`, `[<k>]`, in
   module indexes too) matching the instance; the placeholders take the
   instance's keys (a `<i…>` matches only a number, `<k…>` only a string).
   An explicit entry wins over a pattern. Two patterns matching one
   instance are an error of the map.
3. **`moved_to`**: the instance is handled as the address it moved to
   (Terraform may still hold the old address when no apply ran since the
   `moved` block); a module move rewrites the module prefix. The target's
   entry applies, so the target must not also be in the state (error).
4. **`skip`**: left alone, listed with the reason.
5. **No entry**: listed as "not covered" (needs a human): the object is in
   Terraform's state and nobody will manage it after the migration.

Node addresses replace the placeholders: `<i>` the decimal index, `<k>` the
key verbatim or, with `key: slug`, by 01's key charset rule (other
characters → `-`, `-<8 hex of sha256(key)>` when two keys of the same entry
slug alike in the state). The address is not checked against the program
here: the engine checks it at plan (◆2), where the program is.

## Identity: what each node is adopted by

For each node of the matched entry:

- **Plain path** (node type in a plain namespace: the registry entry has
  no tfmap target, the type name is the Terraform type): the type's
  `identity.primary` from the pinned bundle; each primary property is the
  state attribute of the same name. A missing or null attribute is an
  error for that instance (needs a human).
- **Native type**: the tfmap entry of the instance's Terraform type, in the
  bundle pinned for the node's namespace; the rule is `target.import` for
  the main node, `target.extra[suffix].import` for `extra:<suffix>`, the
  split's for `split:<attr>` (◆8). `import.identifier` is evaluated over
  the instance's attributes (tfmap templates: `$attr`, `$tf.attr`, literal
  text). An attribute absent from the state is taken from parsing the
  import id: `import.id` (a template, default `$id`) parsed back against the
  state's `id` attribute (literal text separates the references), or
  `{json: [...]}` (a JSON object of those attributes). No `import` rule, or
  an unparsable id: needs a human (the tfmap is incomplete for that type,
  reported for C5's curation).
- **Folded** (`property_of`): no adoption of its own. The importer checks
  the parent address is adopted by the same import, evaluates `item` over
  the instance's attributes and lists it under its parent in the report.
  The authority is the plan: the parent's adopt diff compares the object
  read with the program's property (an exclusive list that misses an item,
  or holds one Terraform did not manage, is an `adopt_differs` finding).
- An identifier value taken from a path the state marks sensitive is
  refused (§ [Secrets](#secrets-d13)).
- Every node's `backend` and `type` go into the adoption entry with the
  identifier, so the engine can refuse an entry that no longer matches
  the program's node.

## What it writes

### The adoption file (◆1, ◆2)

```jsonc
// tf-import/demo-prod.json  (sorted keys, one file per stack)
{
  "adopt_file_version": 1,
  "stack": "demo-prod",
  "source": { "kind": "terraform", "state": "s3://example-state/env:/prod/app",
              "lineage": "8c1f…", "serial": 412, "terraform_version": "1.9.8",
              "address_map": "sha256:…" },          // the map's hash: re-running on another map is visible
  "adopt": {
    "jobs":        { "type": "aws:AWS::SQS::Queue", "backend": "aws.default",
                     "identifier": { "QueueUrl": "https://sqs.eu-west-3.amazonaws.com/…/jobs-prod" },
                     "tf": "aws_sqs_queue.jobs" },
    "sized:small": { "type": "tffake:fake_tagged", "backend": "tffake.default",
                     "identifier": { "id": "t-0001" }, "tf": "fake_tagged.sized[\"small\"]" }
  }
}
```

- Identifiers only: no attribute value, never a sensitive one. Committed
  and reviewed with the program.
- The engine (◆1) adds `adopt: {identifier}` to each IR node the file
  names, after synth and before planning; the plan shows these adopts as
  any other, their origin the file's entry. A node the program already
  adopts keeps the program's `adopt` (a different identifier is a plan
  error). An entry whose address the IR lacks, or whose `type` or `backend`
  differs from the node's, is a plan error (`plan.adopt_file_mismatch`):
  the program and the map diverged.
- Once the stack holds a live row at an address, its entry is inert (01:
  "checked against state, not re-run"). When every entry is inert, `bdz
  plan` says the file is spent and can be deleted.

### The account keys (◆6)

The converter leaves `<alias>_account = ""` in `[config]` when Terraform
does not state a provider's account. The importer fills each from the
state: the provider configuration a backend came from is the `provider`
of the state resources matched to that backend's nodes; its account comes
from the backend-fact data sources of that provider in the state
(`aws_caller_identity.account_id`, the tfmap's `data_sources` backend
facts), else from the account field of the resources' own ARNs (◆6;
the rule's `exclude` lists the types whose attribute names another
account's object, proposal 12-31). All
sources must agree. The key is written where the stack reads it: in
`[env.<e>] config` when the command runs with `-e <e>`, else in `[config]`,
by a text edit that keeps comments (as `bdz registry upgrade` does); a key
already set to another account is an error ("this state belongs to account
…: wrong workspace or backend?"), never overwritten. No 12-digit value is
printed outside the file it is written to; the report says "filled".

### The report

Human text on the terminal; `--report FILE` / `--json` (`import.report`
event): one JSON document.

- **Summary**: state (where, serial, lineage, Terraform version), instances
  by outcome: adopted (nodes), folded, skipped (with reasons), not covered,
  needs a human; accounts filled.
- **Per instance**: Terraform address, node addresses, identifier source
  (plain identity, tfmap rule, parsed id).
- **Needs a human**: not covered instances; instances without an import
  rule or with a missing identity attribute; tainted and deposed (◆9);
  split nodes without an identifier (◆8); an account no source gives.
- **Secrets read from plaintext state** (§ [Secrets](#secrets-d13)).
- **Next steps**: `bdz plan --strict`; freeze Terraform; after the first
  apply, `terraform state rm` / archive, purge state versions.

## Secrets (D13)

D13: keep existing values by default, warn about plaintext secrets read
from the state, offer rotation.

- **Detection**: every path an instance's `sensitive_attributes` lists (the
  provider schema's sensitive attributes and values the configuration
  marked sensitive), plus sensitive outputs. Listed by Terraform address
  and attribute path, never with values. They lived in plaintext in the
  state file and in every past version of its S3 object.
- **Kept**: the importer copies no value, so nothing changes: the program
  holds the secret refs the converter wrote (sensitive variables → secret
  refs to create, tf-convert § The report), the objects keep their
  secrets.
- **Rotation offered** (◆7): per item, the advice: rotate at the source
  (an access key, a database password), then purge the state's object
  versions. The form of the offer is ◆7.
- **An identifier never carries a secret**: a node whose identifier would
  come from a sensitive path (the plain path of `random_password`, whose
  import id is the value) is refused, needs a human (utilities: the
  `bdz:Password` adoption through a sink, when U3 lands).
- The importer's own output is redacted like every engine output (15).

## After the import

1. `bdz plan --strict`: only adopts, each "the object matches the
   program"; exit 0. A difference is `adopt_differs` (exit 3): fix the
   program (or the tfmap entry, for C5), re-plan. Re-running the importer
   is idempotent (same state, same map → same file).
2. **Terraform frozen** from here: a `terraform apply` after the Buldoz
   apply would fight the ownership markers (`tags_all` drift) and may
   replace objects. The report says so; Buldoz cannot enforce it.
3. `bdz apply`: imports each object, writes its markers (one update per
   adopt, 01), creates the rows. A second plan is empty.
4. **Terraform's state is the user's**: `terraform state rm` of every
   address (or archive the state and delete the Terraform configuration),
   and purge the state object's versions (secrets above). Buldoz never
   reads it again.
5. Delete the adoption file once `bdz plan` says it is spent (◆2).

## Feasibility on a real stack (checked locally, nothing fetched)

The first real port's Terraform configurations (buldoz#40; private, read
locally, the state not fetched) use an `s3` backend with a DynamoDB lock table and no
workspace, the default provider and an alias assuming a role whose ARN is
built from an `aws_organizations_account` of the same configuration, and a
provider without `assume_role` (ambient credentials). So: one `GetObject`
with the caller's ambient credentials (◆5), no lock read (never taken), and
accounts that only the state gives (the role's account is the
organizations account's `id`; the ambient provider's is in its resources'
ARNs or a caller-identity data source): ◆6 is needed for that stack.

## Decisions (Antoine, 12-31)

Every point was decided as recommended. The text of each is kept below,
with the decision first.

- **◆1 How adoption is recorded.** **Decided: an adoption file the engine adds to the IR as adopts; 13's wording becomes "declared in the program or in the project's adoption file".**
  (a) **Recommended**: the adoption file
  above, added to the IR by the engine at plan (01 and 13 deltas: 13's "Adoption
  and moves have no command: they are declared in the program" becomes
  "…in the program or the project's adoption file", still reviewed in a
  plan). Language-neutral, works for loops and components, leaves the
  converted code clean, per stack. (b) The converter emits
  `import_=_tf.adopt("<address>")` on every declaration, a `_tf` helper
  reading the same file: no engine change, but noise in every declaration
  and a helper per language (C7). (c) Rewriting the program with literal
  `import_=Adopt(…)`: breaks on loops and components, and on several stacks
  sharing one program. (d) Writing store rows directly: skips the adopt's
  read, diff and markers (rebuild could not find the objects): rejected.
- **◆2 The adoption file's place and life.** **Decided: `tf-import/<stack>.json`, found through `[project] adopt`; a mismatch is `plan.adopt_file_mismatch`; a spent file is a plan notice.**
  Recommended:
  `tf-import/<stack>.json` next to `buldoz.toml`, found through
  `[project] adopt = "tf-import/{stack}.json"` (templated like `stack`;
  the importer adds the line), committed. Entry mismatches are plan errors
  (`plan.adopt_file_mismatch`); a spent file is a plan notice, deleted by
  the user. Alternative: an implicit path with no `buldoz.toml` key.
- **◆3 Where the importer lives.** **Decided: the engine, `bdz import terraform`.**
  Recommended: **the engine**
  (`bdz import terraform`, a core command with an `import` group for later
  sources): it needs the pinned bundles and their tfmaps, the store's S3
  client and credentials model, the project and `buldoz.toml` editing, and
  the engine consumes its file. No HCL is needed if ◆4 is taken.
  Alternative: buldoz-convert, served lazily like `bdz convert` (it has
  the HCL parser for `--backend-from`).
- **◆4 Where the state is.** **Decided: the address map's `state` field (the converter writes it), `--state` overrides; no `--backend-from`.**
  Recommended: the converter records the
  `terraform { backend }` it parsed in the address map, as an optional
  `state` field (`{backend: "s3", bucket, key, region,
  workspace_key_prefix?, endpoint?}` or `{backend: "local", path}`; literal
  values only, credentials never), a schema addition within version 1 (only
  the importer reads it). `--state` overrides it; any other backend goes
  through `terraform state pull`. The asked `--backend-from DIR` would need
  the HCL parser in the engine: dropped, or served through buldoz-convert
  when installed.
- **◆5 Credentials for reading S3 state.** **Decided: ambient now; `[credentials.tfstate.*]` (phase `state_read`) later.**
  Recommended: 10's model under a
  pseudo backend `tfstate`, phase `state_read`
  (`[credentials.tfstate.default]`, default `ambient`), the converter
  writing it from the backend block's `profile` / `role_arn` /
  `assume_role` as it does for providers. Until the `profile` and
  `assume_role` sources exist for non-provider reads, ambient only (the
  store's own S3 client is ambient today). Alternative: always ambient,
  plus `?profile=` in the URL.
- **◆6 Account keys.** **Decided: the address map's `accounts` field; caller-identity facts in the state, then the tfmap's `account_from` rule; never overwrite a key already set.**
  Recommended: an optional `accounts` field in the
  address map (`{backend: config key}`; keys are shared between providers
  with the same `role_arn` text, so the `<alias>_account` convention alone
  cannot be read back), written by the converter. Sources in order: the
  tfmap's backend-fact data sources in the state (exists today), then the
  account field of the provider's resources' own ARN attribute, through a
  provider-level tfmap rule (`account_from: {attr: "arn", template:
  "arn:$partition:$service:$region:$account:$rest"}`, a tfmap addition for
  C5; the engine stays provider-free). All sources must agree; conflicts
  and unset keys are errors; never overwrite.
- **◆7 The rotation offer (D13).** **Decided: secrets by path with rotation advice; `--fail-on-secrets`.**
  Recommended for now: the report's list
  with per-item advice, and no interactive prompt (the importer is
  scriptable); `--fail-on-secrets` (exit 3) for teams that want to stop.
  Rotation by Buldoz (a `bdz:Password` adopted through a sink, then
  `lifecycle.rotate`) comes with utilities U3/U5.
- **◆8 Split nodes whose identifier is not in the state.** **Decided: needs a human.**
  (inline
  `aws_security_group` `ingress` blocks become `SecurityGroupIngress`
  nodes; the rule ids are not in Terraform's state). Recommended: needs a
  human in the first version; later the adopt finds the object by its
  properties through the provider's `identify` (05), an 01 delta
  (`adopt.match` instead of `identifier`). Coordinate with C4, which fixes
  how split nodes appear in the map.
- **◆9 Tainted and deposed instances.** **Decided: refused, exit 1.**
  Recommended: refuse the import
  (exit 1) naming them: `terraform apply` first (or `terraform untaint`
  when the object is fine). Alternative: adopt a tainted object and plan its
  replacement (an adopt + taint the engine does not have).
- **◆10 Exit status when something needs a human.** **Decided: exit 3, the file still written.**
  Recommended: 3 by
  default, the file still written (an object left out will be unmanaged
  once Terraform is retired), unlike `bdz convert`'s 0 +
  `--fail-on-todo`. Alternative: 0 + `--fail-on-todo`, as convert.

## Testing

- **Engine (synthetic, the fake only)**: state fixtures written by the tests
  (format 4, the fake's plain twin types and the fake tfmap's types), the
  plain case's address map shape, a `tffake` bundle built from the twin's
  recording (as buldoz-convert's tests do). Matching (explicit, patterns,
  module keys, slugs and their collisions, moved, skip, folded, not
  covered), identities (plain primary, tfmap identifier, parsed `$a:$b`
  ids, `{json}` ids, missing attributes), secrets (sensitive paths listed,
  sensitive identifier refused), tainted and deposed listed.
- **CLI (after ◆1–◆3)**: objects created in the fake cloud, a state fixture
  naming them, `bdz import terraform`, then `bdz plan --strict` exit 0 with
  only adopts, `bdz apply`, empty plan; a program differing from the
  object → exit 3 `adopt_differs`; a mismatched adoption file → plan
  error.
- **Round trip** (tf-convert § Testing 4, buldoz-aws C10): `tofu apply` on
  Floci → convert → import → `plan --strict` empty.

## Build order

| # | Step | Repo | Needs |
|---|---|---|---|
| I0 ✅ | This plan (decided 12-31) | buldoz | — |
| I1 ✅ | **Core, ◆-free** (done 12-31: #72; 40 synthetic tests in `packages/buldoz-engine/tests/test_tfimport.py`, a stub bundle for the tfmap rules the fake's identity map lacks; the result also carries `backends_by_provider`, ◆6's input): read a local state (format 4); match instances through the map (explicit, patterns, slugs, moved, skip, folded); plain-path identities from the pinned bundle; native identities through the tfmap `import` rule when the entry has one; tainted, deposed and sensitive paths reported; a pure library (`buldoz_engine.tfimport`) returning adoptions and the report, no CLI, no file written | buldoz | — |
| I2 ✅ | **Adoption file + engine merge** (01, 13 deltas, `adopt-file.schema.json`, `plan.adopt_file_mismatch`, spent notice) and **`bdz import terraform`** (local `--state`, `--dry-run`, report, exit codes) | buldoz | ◆1, ◆2, ◆3, ◆9, ◆10 |
| I3 ✅ | **Account keys**: map `accounts` (converter writes it), state facts, `buldoz.toml` edit | buldoz, buldoz-convert | ◆6 (and the tfmap `account_from` in C5) |
| I4 ✅ | **S3 state**: the map's `state` (converter writes it), `--workspace`, credentials | buldoz, buldoz-convert | ◆4, ◆5 |
| I5 | **Secrets offer** beyond the report | buldoz | ◆7, utilities U3 |
| I6 | **Split nodes by properties** | buldoz, buldoz-aws | ◆8, C4 |
| — | Round trip on Floci | buldoz-aws (C10) | I2–I4, C4/C5 |
