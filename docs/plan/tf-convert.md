# Terraform conversion: `bdz convert` (design, decided)

`bdz convert` reads a Terraform configuration once and writes a Buldoz
program in Python or TypeScript that the user then owns, as `pulumi convert`
and `cdktf convert` do. Paired with `bdz import terraform` (state migration,
its own design: [tf-import.md](tf-import.md)), converted code plus imported state gives a **zero-diff
migration**: the first plan adopts every object and changes nothing.

Branch `plan/tf-convert`. Status: **design, decided** (Antoine, 12-22). No
converter code exists; C1's contracts are in (12-22: `tfmap.schema.json`,
`tf-address-map.schema.json`, [11 § Terraform map](../specs/m0/11-registry-format.md#terraform-map),
the fake bundle's tfmap). The choices are gathered in
[§ Decisions](#decisions-antoine-12-22).

Context: [01](../specs/m0/01-ir.md) (addresses, adopt, aliases),
[12](../specs/m0/12-frontend.md) (the front-ends the output targets; § A9
already states the principle for Terraform's split S3 resources),
[20](../specs/m0/20-provider-functions.md) (built-in functions,
`templatefile@1`), [19](../specs/m0/19-project-providers.md) (`bdz.Command`),
[utilities.md](utilities.md) (what replaces random/null/time/tls/…, D1–D14),
[tf-aws.md](tf-aws.md) and [step17-plain.md](step17-plain.md) (the plain
path), [multicloud-probe.md](multicloud-probe.md) (D1: natural identity +
`read_id`), buldoz#40 (gaps found porting a real stack), and in buldoz-aws
`docs/plan/aws-coverage.md` with its ranking
(`docs/plan/aws-coverage/ranking.csv`).

## Summary

- **One-shot, not a front-end.** No HCL front-end, now or later. The output
  is ordinary, idiomatic Buldoz code with comments pointing at the Terraform
  origin (`main.tf:12`). After conversion the Terraform files can be deleted.
- **Native types first.** A Terraform AWS resource becomes the
  CloudFormation-typed `aws:` resource (served natively or by the Cloud
  Control tier; the provider picks per resource). If the type has no
  equivalent, it becomes a Buldoz mechanism (asset, Settle, adopt, exclusive
  collection, `bdz.Command`) or falls back to `tfaws:` (the plain path). A
  `TODO` comes last. Non-AWS providers use the generic plain path
  (`tf<name>:` types).
- **The type and attribute knowledge is a provider artifact.** buldoz-aws
  generates and curates a **tfmap**, one file per Terraform type
  (attribute → property path, value transforms, ignored and behaviour-only
  attributes, structural relations, import-id format), next to its
  mappings. It ships compiled in the `aws` bundle and is **verified
  mechanically**: the same object read through tfaws and through the native
  provider must agree once the map is applied. The converter reads it the
  way synth reads bundles. The engine defines the format and the fake bundle
  carries a small tfmap, so the engine never depends on a provider repository.
- **Modules.** A local module becomes one component class in its own file.
  A registry or git module is fetched at its pinned version and converted
  **specialized** to its call's input values. Curated components replace the
  most-used modules later. A `TODO` stub is written only when fetching or
  converting fails.
- **Address map.** For every Terraform address (or instance pattern) the
  converter records its Buldoz address, or the parent property it was folded
  into. `bdz import terraform` reads that map and adopts each object under its
  new name.
- **Measured reach** (ranking of 785 searched Terraform AWS types, weighted
  by GitHub usage): 84.6 % are `same` types (83.9 % served by the `aws`
  bundle today, 30.8 % natively); 13.3 % are `property` relations (folded
  into a parent); 2.1 % are `none` (mechanisms or `tfaws`).
- **Tested by round trip.** Every golden case is converted, synthesized in
  both languages to the same IR, and on Floci: `tofu apply` → `bdz convert` →
  `bdz import terraform` → `bdz plan --strict` must show no changes.

## Decided (Antoine, 2026-12-22)

The framing this plan follows; not reopened here.

1. **No live HCL front-end.** A one-shot converter reads `.tf` files, plus
   `.tfvars`, `.terraform.lock.hcl` and `.terraform/modules` when present. It
   writes a Python or TypeScript program the user owns.
2. **Native types as the target**, through the coverage ranking's
   Terraform → CloudFormation type map plus an attribute-level mapping that
   providers publish. Types with no native or Cloud Control tier fall back to
   `tfaws:` and are flagged. Group-3 types (not resources in Buldoz's model)
   map to the matching mechanism. Non-AWS providers use the plain path.
3. **Paired with `bdz import terraform`** (utilities D13: keep values by
   default, warn about plaintext secrets read from tfstate, offer rotation).
   The first real port (an organization member account stack, buldoz#40)
   reached zero diff with 27 adopts on native types.
4. **Modules**:
   - local modules become components;
   - registry and git modules are converted specialized to their call;
   - curated components come later;
   - `TODO` only on failure;
   - an address map is written for the importer.

## Scope

In scope:

- The Terraform and OpenTofu configuration language of their current
  releases: resources, data sources, variables, locals, outputs,
  providers, modules, meta-arguments, `moved`/`import`/`removed`/`check`
  blocks, provisioners, and the built-in functions.
- The AWS provider (`hashicorp/aws` 5.x and 6.x) on native types. Every
  other provider on the plain path.
- Python and TypeScript output. Python comes first; both share one pipeline
  and differ only in the printer.

Non-goals:

- **Reading or writing state.** That is `bdz import terraform`. The converter
  never opens a tfstate. Its only link to the importer is the address map.
- **Running anything.** No `terraform init`, no plan, no provider calls
  except recording a provider's schema (§ [Inputs](#inputs)), and no data
  source evaluation. HCL is data here.
- **Round-tripping back to HCL**, or keeping the two in sync.
- **Terragrunt**, CDKTF and Terraform JSON syntax (`*.tf.json`). JSON syntax
  is cheap to add later because it shares the configuration model.
- **Equivalence of behaviour Terraform has and Buldoz deliberately does
  not.** For example: replacement order defaults (12 § A6), state-only
  values (utilities), and exclusive lists where Terraform attached items one
  by one. The report names every such difference
  (§ [The report](#the-report)).

## Inputs

| Input | Used for |
|---|---|
| `*.tf` in the directory, and in each module directory reached | the configuration |
| `terraform.tfvars`, `*.auto.tfvars` | base values: `[config]` in `buldoz.toml`, and values for partial evaluation |
| `--env <name>=<file>.tfvars` (repeatable) | `[env.<name>] config` overlays (13): one per Terraform var file |
| `.terraform.lock.hcl` | exact provider versions (which schema to read; `[providers]` versions of plain providers) |
| `.terraform/modules/modules.json` | the module versions actually installed (exact pins for registry modules with a range constraint) |
| provider schemas | which names are blocks or attributes, list/set/map nesting, computed attributes, data source shapes. AWS: the `tfaws` generated bundle (buldoz-aws, MPL package). Other providers, or another AWS version: a recording (`bdz-registry record`, tf-aws step 4), cached by zip hash. Recording starts the provider binary once, after the signature check of 13 § Providers. `--offline` uses the cache or fails. |
| registry bundles (found installed, or `--registries ns=path`) | the target types: class and property names (`names`), `methods` (12 § A9), read-only and required properties, autoname facts, and the **tfmap**. Without `--registries`, each provider's bundles are found the way the engine resolves a `[registries] <ns> = "<version>"` pin for `bdz plan` (13; buldoz-convert#5): the `bundle/` the installed package `buldoz_<ns>` ships (located, never imported) when its version is the one the lock file pins, else the registry cache `~/.cache/buldoz/registries/<ns>/<version>`, else the shipped bundle of another version (reported). This applies to the plain kind (`tfaws` for `hashicorp/aws`, from buldoz-tfaws) and the native candidate (`aws`, kept only when its tfmap maps the provider). `--registries` overrides what is found. The program pins a found bundle by version and a given one by path. A provider without a bundle is a "needs a human" item (`registry_bundle`): without the bundle, attribute types are unknown and values stay as written, so a module's string default `"3600"` for a number attribute fails synth. |

## CLI

```
bdz convert <dir> [--lang python|typescript] [--out <dir>] [--dry-run]
                  [--env <name>=<file.tfvars>]… [--stack <name>] [--project <name>]
                  [--registries <ns>=<path>]… [--kind <provider>=<key>]… [--offline]
                  [--fail-on-todo] [--report <file>] [--json]
```

- `<dir>` is the root module. `--out` defaults to `<dir>/buldoz`. The
  converter refuses to write into a non-empty directory unless it holds an
  earlier conversion's `tf-address-map.json` (a re-run overwrites only
  generated files).
- `--dry-run` writes nothing. It prints the report (human text, or one
  `convert.report` event with `--json`) and exits.
- `--registries` is only needed to override a bundle: the installed
  providers' bundles are found (§ [Inputs](#inputs)).
- A resource that sets an attribute its native type does not serve yet
  stays native: the attribute becomes a `TODO` and the report lists it for
  aws-coverage's property track (◆3, [§ Unmappable attributes](#unmappable-attributes)).
- Exit status: 0 when the program was written (or, with `--dry-run`, could
  be), even with `TODO`s; 1 on an error (unparsable file, a module the
  configuration cannot load); 3 with `--fail-on-todo` when anything needs a
  human.
- `bdz convert` is a lazy subcommand of the engine CLI, served by the
  optional `buldoz-convert` package when installed (◆5; without it the
  command says how to install it). The `--help` and `--version` budget (13)
  stays untouched.

## Pipeline

```
parse (HCL → syntax tree with positions and comments)
  → load (root + local modules + fetched modules → configuration model)
  → evaluate (partial evaluation: known / unknown / symbolic values)
  → classify (tfmap: each resource and data source → target, each attribute → path + transform)
  → lower (language-neutral program model: statements, expressions, components, comments)
  → print (Python | TypeScript)  +  address map  +  report
```

- The **configuration model** is Terraform's (blocks, references,
  meta-arguments), with source ranges on every node.
- The **program model** is the converter's own small AST. It holds
  declarations, loops, conditionals, calls, literals, references, f-string
  parts and comments. It is language-neutral: the two printers are its only
  language-specific code. It is not the IR; the IR comes from running the
  generated program.
- Repository: **`buldoz-dev/buldoz-convert`** (◆5), Python, with no
  dependency on any provider package. Provider-specific data (the tfmap) comes
  from the providers' bundles (◆2). It reads bundles through
  `buldoz_core.registry` and records schemas through `buldoz-registry`.

## HCL parsing

The parser must give a full expression tree (templates with `%{ }`
directives, heredocs, for-expressions, splats), source positions for the
origin comments, and preferably comments, so the user's own comments carry
over.

| Candidate | Licence | Fidelity | Positions, comments | Cost |
|---|---|---|---|---|
| **tree-sitter-hcl** (PyPI `tree-sitter-hcl` 1.2.0 + `tree-sitter` 0.27) | Apache-2.0 grammar, MIT bindings | concrete syntax tree of the whole language (templates, heredocs, for, splats); error-tolerant, so a broken file still yields a partial tree and a precise error | yes, both | compiled wheels; the same grammar has Rust bindings for a Rust engine later |
| **python-hcl2** (8.3.0) | MIT | its dict API turns expressions back into `"${…}"` strings that would need parsing again; its Lark tree has structure. Template directive coverage to be checked. | positions on the Lark tree; comments dropped by the lexer | pure Python |
| **Go helper over hashicorp/hcl v2** (+ `terraform-config-inspect`) | MPL-2.0 (unmodified library; notices shipped) | the reference implementation | yes; comments need hclwrite | a Go toolchain in CI and a binary per platform to ship, beside a Python prototype and a planned Rust engine |

**Decided (◆1):** tree-sitter-hcl. Add a **dev-only fidelity oracle**: a CI
job parses the golden corpus with hashicorp/hcl (`go run` of a 50-line
dumper, not shipped) and compares the expression trees, so grammar gaps
surface as test failures. python-hcl2 is the fallback if the wheels prove a
problem on some platform.

## Partial evaluation

The evaluator gives every expression one of three statuses:

- **known**: a value, computed at convert time;
- **config-dependent**: known at synth through `Config` (a variable);
- **unknown**: depends on a resource attribute or a data source.

It implements Terraform's type conversions (cty) and the built-in functions
over known values: Python versions of the Terraform functions, tested
against vectors recorded from `tofu console`.

Where it is used:

- **Classification.** It finds which resources a `count`/`for_each` can
  create, which branch of a conditional is live, and which attributes are
  set to what. This is needed to pick a target type.
- **Registry-module specialization**
  (§ [Registry and git modules](#registry-and-git-modules)).
- **Folding when it reads better**: a literal `jsonencode({...})` into an
  object property, `toset([...])` of literals, `"${"a"}b"`. It does not
  fold away variables. Converted root and local modules stay generic and
  read config, so the program keeps its parameters.

**Binding-time analysis** (for specialization) marks each module input:

- **structural** if it reaches a `count`, a `for_each`, a conditional that
  selects resources, blocks or `dynamic` content, or a nested module call's
  structural input;
- **data** otherwise (it only flows into property values).

## Expressions

| HCL | Python | TypeScript | Notes |
|---|---|---|---|
| `aws_s3_bucket.logs.arn` | `logs.arn` | `logs.arn` | the attribute through the tfmap's `refs` (`id` is per type: a name, an ARN, a URL, a composite) |
| `aws_subnet.private[*].id` | `[s.subnet_id for s in private]` | `private.map((s) => s.subnetId)` | also legacy `.*` |
| `[for s in var.subnets : s.cidr if s.public]` | list comprehension | `.filter().map()` | `{for …}` → dict comprehension; grouping `...` → a `_tf.group_by` helper |
| `"${var.name}-logs"` | `f"{name}-logs"` | `` `${name}-logs` `` | tokens carry unknowns (12 § A3) |
| `%{ if … }` / `%{ for … }` in strings | an expression when the condition or collection is known at synth; otherwise `buldoz.fn.templatefile` over the inline text | same | |
| `cond ? a : b`, `cond` known at synth | `a if cond else b` | `cond ? a : b` | |
| `cond ? a : b`, `cond` unknown | `cel("cond ? a : b", …)` | `b.cel(…)` | lazy, evaluated by the engine (12 § B3) |
| `count.index`, `each.key`, `each.value` | the loop variables | same | |
| `local.x` | a module-level variable (or a local in a component's `__init__`) | `const` | topologically sorted, source order otherwise |
| `var.x` (root) | `config.require("x")` / `.get("x", default)`, typed (`require_int`, `get_bool`, `get_object`) | `config.require*` | `sensitive = true` → `require_secret` (the value becomes `{ secret = "…" }` in `buldoz.toml`; never copied from tfvars, flagged); `validation` blocks → a synth-time check raising with the error message |
| `var.x` (module) | a typed keyword parameter, with the default | same | |
| `path.module`, `path.root` | `Path(__file__).parent` / the project root | `new URL(".", import.meta.url)` | `path.cwd` flagged |
| `terraform.workspace` | `config.get("workspace", "default")`, one `[env.<ws>]` per workspace given | same | |
| `output` (root) | `export(name, value)` | `b.export(…)` | `sensitive = true` → `Output.secret` |
| `output` (module) | a component attribute | same | |

**Functions** follow a ladder; the first rung that fits wins:

1. **Known at synth: the language.** String and collection functions
   (`format`, `join`, `split`, `replace`, `lower`, `merge`, `concat`,
   `flatten`, `lookup`, `element`, `keys`, `zipmap`, `coalesce`, `try`,
   `can`, `tolist`/`toset`/`tomap`, …) become Python/TS expressions or small
   helpers in the generated `_tf` module (`flatten`, `setproduct`,
   `chunklist`, Terraform's `merge` precedence). Pure functions with an
   unambiguous stdlib equivalent (`uuidv5`, `urlencode`, `filesha256` over a
   file read at synth) go here too.
2. **String building over unknowns** (`format`, `join` of a known-length
   list): an f-string or template literal, which gives an `interp`.
3. **A built-in catalog function** (`buldoz.fn.*`: base64, JSON/YAML,
   hashes, CIDR, `templatefile`, `timeadd`, `formatdate`) evaluated by the
   engine, so unknown arguments are fine. Two known differences are fixed or
   flagged:
   - `jsonencode` is JCS. Where the target property is an object, it
     disappears altogether (the tfmap's `json_string` codec).
   - `cidrsubnet` needs a canonical prefix: a literal is canonicalized, an
     unknown is flagged.
4. **A provider function**: `provider::aws::arn_parse` becomes
   `aws.fn.arn_parse` if the native bundle declares it, else
   `tfaws.fn.arn_parse` (free through the plain path, 20).
5. **Inspection of unknowns** (`split`, `element`, `length`, `regex`,
   `substr`, comparisons over a resource attribute): `cel(…)` with the
   operands in `env` (CEL's string extension covers most of these).
6. **No equivalent by design**:
   - `timestamp()`, `plantimestamp()` → `bdz:Timestamp` (U5);
   - `uuid()` → `buldoz.unique` (U2);
   - `bcrypt` → a generator (U3);
   - `file()`, `fileset()`, `filebase64()` → reads at synth (allowed, 06);
   - `base64gzip` → refused by the line (gzip, 20); kept only when the
     input is known, with a perpetual-diff warning;
   - `sensitive()` / `nonsensitive()` → `Output.secret` / `Output.unsecret`.

   A target that is not built yet becomes a `TODO` carrying the expression.
7. **`TODO`**: the original expression kept in a comment, and the property
   set to `None` (Python) or `undefined` (TS) so the program still runs.

## Blocks and meta-arguments

| Terraform | Buldoz | Notes |
|---|---|---|
| `count = n` | `for i in range(n): X(name, key=str(i), …)` | address `name:i` |
| `count = cond ? 1 : 0` (an on/off toggle; also `count = 1`) | `if cond:` (or unconditional), **no key** | address `name`; the map turns `name[0]` into it |
| `for_each = set/map` | `for k, v in …: X(name, key=slug(k), …)` | keys outside 01's key charset are slugged (§ [Addresses](#addresses-and-the-address-map)) |
| `depends_on = [aws_x.y]` | `depends_on=[y]` | |
| `depends_on = [module.m]` | `depends_on=[m]` | needs the front-end delta "a component in `depends_on` stands for its resources" (Pulumi's semantics); until then `[*m.resources]` |
| `provider = aws.use1` | `provider=use1` | |
| `lifecycle.prevent_destroy` | `protect=True` | |
| `lifecycle.ignore_changes = [a, b.c]` / `all` | `ignore_changes=[mapped paths]` / `"all"` | paths through the tfmap; an attribute with no target path is dropped with a note |
| `lifecycle.replace_triggered_by` | `replacement_trigger` / `replace_on` | a whole resource → its primary identifier; an attribute → that ref |
| `lifecycle.create_before_destroy` | nothing, or `delete_before_replace` | Buldoz's default (12 § A6) is kept. `true` on a literal natural key is refused by the planner (01), so it is dropped and flagged. `false` where Buldoz would create first → `delete_before_replace=True`. |
| `precondition` / `postcondition` | a synth-time check when its operands are known at synth; otherwise a `TODO` (CEL policies come later) | |
| `timeouts { create = "30m" }` | `custom_timeouts=CustomTimeouts(create="30m")` | |
| `dynamic "rule" { for_each … content {…} }` | a comprehension building the list property (or a loop of `add_<item>` calls on a folded parent) | |
| `provisioner "local-exec"` | `bdz.Command` (19 § Migration: `command` → `create`, `when = destroy` → `delete`, `environment`, `working_dir` → `dir`) | the `[providers]` line for `buldoz:command` is added |
| `provisioner "remote-exec"` / `"file"` / `connection` | `TODO` with the commands; suggests `bdz.Command` over ssh or a project provider | |
| `moved { from, to }` | address-map entries for **both** addresses (tfstate may still hold the old one) | no alias in code: the program is new |
| `import { to, id }` | `import_=Adopt(identifier)` on the target, the id translated by the tfmap's `import` rule | the user declared the adoption, so it stays visible in the code |
| `removed { from; lifecycle { destroy = false } }` | address-map `skip` entry | the importer leaves the object alone |
| `check` blocks | report only | |
| `terraform { required_providers }` | `[providers]` (plain providers with their exact version from the lock file) | |
| `terraform { backend }` | report: where the state is, for `bdz import terraform`; a suggested `[store]` | |

## Providers, backends and credentials

- **Default provider.** The unaliased `provider "aws"` becomes config keys
  `aws:region`, `aws:account`, `aws:default_tags` when its settings are known
  at convert time (the front-end builds `aws.default` from them, 12 § B6).
  Otherwise it becomes an explicit `aws.Provider("default", …)`.
- **Aliased providers.** Each becomes `aws.Provider("<alias>", …)`, and each
  resource gets `provider=`.
- **Account.** It is required (01: part of every pid) and Terraform does not
  state it. The converter takes it from `allowed_account_ids`, else from a
  literal `assume_role.role_arn`, else writes a config key
  (`<alias>_account`) left empty for `bdz import terraform` to fill from the
  ARNs in state.
- **Per-resource region** (provider v6 `region` argument): one extra backend
  per (account, region) pair seen (tf-aws ◆7: one backend, one region).
- **Credentials never go into the program** (12 § B6). `assume_role`,
  `profile` and `web_identity` become a `[credentials."aws.<alias>".*]` block
  in `buldoz.toml` (10). Static keys are refused and flagged, never copied.
  A `role_arn` computed from a resource (`arn:aws:iam::${aws_organizations_account.this.id}:role/…`)
  becomes a config-built ARN, flagged.
  - Dependency: the `assume_role` and `profile` credential sources are not
    built yet (buldoz#40, first gap).
- **`default_tags`** go into the provider's `default_tags`. **`ignore_tags`**
  is partial ownership of foreign tags: flagged.
- **Module `providers = { aws.x = aws.y }`** passes providers to the
  component (`opts=ResourceOptions(providers={"x": y})`), and the module's
  `configuration_aliases` become those names inside the component.

## Types: the mapping and the fallback ladder

### The ladder

For each Terraform resource:

| Rung | Target | When | In code |
|---|---|---|---|
| 1 | `aws:` CloudFormation type, native tier | tfmap relation `same` (an attribute the type does not serve yet becomes a `TODO`, ◆3) | `aws.<svc>.<Type>(…)` |
| 2 | same `aws:` type, Cloud Control tier | same, the type or a property is not native | identical code: the provider falls back per resource (aws-coverage ◆1); the report names the tier and its caveats (`cc_update = N`: every change replaces) |
| 3 | a parent's property | relation `property`, the parent declared in the program | constructor argument or `set_<prop>`/`add_<item>` on the parent (12 § A9) |
| 4 | a Buldoz mechanism | group 3 | [§ Group 3](#group-3-not-resources-in-buldozs-model) |
| 5 | `tfaws:<tf_type>` | no CloudFormation equivalent and no mechanism; a `property` whose parent the program does not declare; a mechanism not built yet | `tfaws.aws_x(…)` with Terraform's attribute names, as-is (the form the first real port used); the `[providers] tfaws` line added |
| 6 | `TODO` stub | nothing above applies (a provider schema that cannot be had offline, a parse failure) | a comment with the original block and a `raise NotImplementedError` guard behind a flag |

Native and Cloud Control give the same code. The tier is the provider's
choice per resource and can change as types are promoted, without touching
the converted program.

### The tfmap artifact

**What exists today, and why it is not enough.** buldoz-aws maps Terraform
to CloudFormation at the **type level only**: the ranking's `cfn_type`,
`relation` and `mapped_by` columns. At the property level there are
`classic_aliases` in curated files: `AWS/EC2/SecurityGroup.yaml` gives
`/GroupName: [name, name_prefix]` and `/GroupDescription: [description]`.
Spec 11 § Per-property metadata reserves them for "did you mean" errors,
though, and only 15 curated files carry any. They name the property a
Terraform attribute resembles. They do not say how to translate the value,
where a nested block goes, which attributes to ignore, or how to turn a
Terraform import id into a CloudFormation identifier. A converter needs a
full Terraform section per Terraform type.

**Where.**

- **Authoring:** one YAML file per Terraform type in buldoz-aws,
  `registry/aws/terraform/<tf_type>.yaml`. The file is keyed by the
  Terraform type, not the CloudFormation one, because:
  - several Terraform types meet on one CloudFormation type (the 92
    `property` rows: `aws_s3_bucket_versioning` and others on `S3::Bucket`);
  - some Terraform types have no CloudFormation type at all (group 3);
  - one Terraform type can give several nodes (`aws_internet_gateway`).

  Each file holds a `generated:` part, rewritten by the generator, and a
  `curated:` part, written by hand and winning per key. That is the same
  split as the generated and curated registry layers, so a regeneration
  never loses curation.
- **Published:** the bundle build compiles every file into one `tfmap.json`
  in the `aws` bundle. The converter reads that artifact the way synth reads
  bundles. The engine and the converter never read the buldoz-aws
  repository.
  - It is listed in the manifest's `files` with its hash, like
    `vectors.json` and `provenance.json`.
  - It is **not** covered by the root hash. It is convert-time knowledge, so
    editing it must not move every program's registry pin or raise the
    plan's registry banner.
- **Contract:** the engine owns the compiled format
  (`docs/specs/m0/tfmap.schema.json`, plus an 11 delta). The fake bundle
  carries a tfmap for the fake's plain twin, and the converter's engine
  tests run on it.

**What a per-type file holds:**

| Part | Content | Example |
|---|---|---|
| `target` | the CloudFormation type; or `property` of a parent (path, how the parent is named, item, exclusivity, and which compound method to emit, 12 § A9); or a group-3 `mechanism` | `aws_s3_bucket_versioning` → `S3::Bucket` `/VersioningConfiguration`, emitted as `b.set_versioning(…)` (decided 12-19) |
| `attrs` | Terraform attribute path → CloudFormation property path: renames, and nesting (blocks become objects or lists of objects) | `visibility_timeout_seconds` → `/VisibilityTimeout`; `versioning { enabled }` → `/VersioningConfiguration/Status` |
| value transforms | `tags` (map ↔ `[{Key, Value}]`); `json_string` (jsonencode'd policy strings ↔ objects); `value` (enum, bool or case remaps); `number_string` (a number Terraform holds as a string, or the reverse); `unit` (seconds ↔ minutes, MiB ↔ GiB) | `enabled = true` → `Status: "Enabled"` |
| naming | `name_prefix` → autoname with that prefix (12 § A5) | `aws_sqs_queue.name_prefix` |
| `ignore` | computed-only or derived attributes, which are never inputs: `id`, `arn`, `tags_all` (`default_tags` folded in), `owner_id`… | |
| `drop` | behaviour-only attributes, each with its reason: `force_destroy`, `skip_destroy`, `apply_immediately`, `wait_for_*` | |
| `state_only` | cloud state with no CloudFormation path | § [Unmappable attributes](#unmappable-attributes) |
| structure | `split`: an inline attribute or block managed as its own node. `extra`: one Terraform resource giving several nodes. `inline_of`: the two Terraform forms of one collection. | `aws_security_group` `ingress {…}` blocks → `aws.ec2.SecurityGroupIngress` nodes: the curated `SecurityGroup` removes the inline lists and manages rules as an exclusive collection. `aws_security_group_rule` → the same type. `aws_internet_gateway.vpc_id` → an extra `VPCGatewayAttachment`. |
| `refs` | Terraform attribute → CloudFormation attribute, for references; `id` per type | `id` → `QueueUrl`, `arn` → `Arn` |
| `import` | the Terraform **import-ID format** → the CloudFormation primary identifier, for each node the type gives; used by the address map and `bdz import terraform` | `aws_iam_role_policy` `role:policy` → `{RoleName, PolicyName}` |
| `verified` | the provider versions and environment (Floci, real AWS) on which the entry passed the read oracle below | |

Compiled form, one entry per Terraform type:

```jsonc
{
  "tfmap_version": 1,
  "provider": "hashicorp/aws",                 // registry namespace/name; host-independent
  "types": {
    "aws_sqs_queue": {
      "target": { "type": "aws:AWS::SQS::Queue" },
      "attrs": {
        "name":                       { "path": ["QueueName"] },
        "name_prefix":                { "autoname_prefix": true },          // name omitted → autoname with this prefix (12 § A5)
        "visibility_timeout_seconds": { "path": ["VisibilityTimeout"] },
        "redrive_policy":             { "path": ["RedrivePolicy"], "codec": "json_string" },
        "tags":                       { "tags": true },                    // map form (12 § B6)
        "policy":                     { "split": { "tf": "aws_sqs_queue_policy",              // inline attr → its own node
                                        "args": { "queue_url": "$self.QueueUrl", "policy": "$item" } } }
      },
      "ignore": ["id", "arn", "url", "tags_all"],
      "refs":   { "id": ["QueueUrl"], "url": ["QueueUrl"], "arn": ["Arn"], "name": ["QueueName"] },
      "import": { "identifier": { "QueueUrl": "$id" } },                   // TF import id → primary identifier
      "verified": { "floci": "6.75.0", "aws": "6.75.0" },
      "origin": "curated"                                                  // or "generated"
    },
    "aws_iam_role_policy_attachment": {
      "target": { "property": ["ManagedPolicyArns"], "parent": "aws_iam_role",
                  "parent_by": { "role": "name" }, "item": "$policy_arn", "exclusive": true }
    },
    "aws_s3_bucket_versioning": {
      "target": { "property": ["VersioningConfiguration"], "parent": "aws_s3_bucket",
                  "parent_by": { "bucket": "id" }, "method": "set_versioning" },
      "attrs": { "versioning_configuration.status": { "path": ["Status"] } }
    },
    "aws_security_group": {
      "target": { "type": "aws:AWS::EC2::SecurityGroup" },
      "attrs": { "ingress": { "split": { "type": "aws:AWS::EC2::SecurityGroupIngress", "props": { "GroupId": "$self.GroupId" },
                                         "attrs": { "from_port": { "path": ["FromPort"] } }, "exclusive": true } } }
    },
    "aws_internet_gateway": {
      "target": { "type": "aws:AWS::EC2::InternetGateway",
                  "extra": [{ "suffix": "attachment", "type": "aws:AWS::EC2::VPCGatewayAttachment",
                              "when": "vpc_id", "props": { "VpcId": "$vpc_id", "InternetGatewayId": "$self.InternetGatewayId" } }] }
    },
    "aws_s3_object":                  { "target": { "mechanism": "asset" } },
    "aws_acm_certificate_validation": { "target": { "mechanism": "settle", "of": "certificate_arn" } },
    "aws_default_vpc":                { "target": { "mechanism": "adopt_default", "type": "aws:AWS::EC2::VPC" } }
  }
}
```

The transform vocabulary is closed and versioned with `tfmap_version`; a
transform the converter does not know makes that entry unusable (falling
back to `tfaws`), never guessed.

**C1 made the format precise** ([tfmap.schema.json](../specs/m0/tfmap.schema.json),
[11 § Terraform map](../specs/m0/11-registry-format.md#terraform-map), the
full example [examples/tfmap.example.json](../specs/m0/examples/tfmap.example.json);
`origin` is in every entry, the example above elides it). What the table
above left open, and the choice made:

- **Templates.** `$<attr>` (or `$tf.<attr>`) is the Terraform resource's
  attribute, `$self.<Attr>` an attribute of the node (the parent's for a
  `property` target), `$item` the element a split or an item handles;
  `${…}` and `$$` as usual.
- **`split` has two forms**: `{tf, args}` turns each element into a
  resource of another mapped Terraform type (`policy` → `aws_sqs_queue_policy`,
  whose entry then maps it); `{type, props, attrs, exclusive}` into a node of
  a native type, `attrs` mapping the element's own attributes (the table's
  flat form had no place for them).
- **`import`**: `id` is the import-ID format as a template parsed back into
  attributes (`"$role:$name"`), or `{json: [...]}` (the plain path's
  composite ids, the fake's `fake_member`); `identifier` builds the primary
  identifier from the instance's attributes. `extra` nodes carry their own
  `import`.
- **Data sources** have their own key space (`data_sources`, a data source
  may share its name with a resource type): backend facts
  (`aws_caller_identity`), a native type read by identifier (`Type.get`), the
  `policy_document` mechanism, or `plain`.
- **`plain` target**: a type decided to stay on the plain path, with its
  reason (`aws_ec2_tag`: partial ownership), so coverage tells "decided"
  from "not looked at".
- **`value`** is `{map: [[tf, native], …]}` or `{case}`; **`unit`** names
  both units (`{tf: s, native: min}`), one dimension; `drop` holds reasons.
- **Versioning**: a reader validates a map of a higher `tfmap_version`
  entry by entry; a failing entry is unusable, the rest is read.
- **The curated part needs no `override.base`** (registry layers do): it
  wins per key, per attribute in `attrs`, `refs` and `drop`.
- **Aliases move the root.** The generated `classic_aliases` are in the
  entries (the front-end reads them there), so a rename edit in the map
  moves the root; every other map edit does not.
- **The fake's twin is the identity on names** (it serves the registry's
  names), so the fake's map covers targets, refs, ignore, import ids and
  backend facts; the build's cases (07 RG-15) cover the rest. Construct
  cases needing a rename, a transform, a split or a fold (C4) need a
  Terraform-shaped twin type: a quirk of the fake's plain surface, added
  with C4.
- **The address map** records `part` (`extra:<suffix>`, `split:<attr>`) on
  nodes, so the importer knows which import rule applies, and `tfmaps`
  (namespace → `tfmap.json` hash): the map is outside the root, so the lock
  alone does not fix which import rules the converter used. An attribute missing from an entry counts
as unmapped. An entry whose `verified` versions do not cover the
configuration's provider version is used with a warning.

**How it is made** (buldoz-aws, like the mapping drafts of aws-coverage):

- **Drafted automatically.**
  - The type level comes from the ranking (`tf_type → cfn_type`, `relation`,
    `mapped_by`: hand 662, heuristic 64, over 785 types).
  - The attribute level comes from a generator that matches the tfaws
    generated bundle's attribute tree (names, nesting, list/set/single
    blocks, computed flags) against the CloudFormation schema:
    - snake ↔ Pascal names and the `names` table;
    - the existing `classic_aliases`, read as seeds;
    - units in names (`_seconds`, `_in_days`);
    - nesting by shape.
  - Computed-only attributes go to `ignore` automatically.
  - What the generator cannot place is left unmapped in the draft, never
    guessed.
- **Curated** where the draft is wrong or incomplete, in the file's
  `curated:` part.
- **Verified mechanically: the same object observed by both providers is
  the oracle.** The verifier:
  1. creates an object from the type's samples (the native matrix's
     `conformance/aws/samples`);
  2. reads it through **tfaws** (the plain path's `ReadResource`) and
     through the **native** provider;
  3. applies the map to the Terraform read: attributes → properties, values
     transformed, `ignore` and `drop` removed.

  The result must equal the native read after the registry's normalizers.
  A second pass creates the object through tfaws from a Terraform-shaped
  sample and checks the native read again, which covers directions a read
  alone misses (defaults, `name_prefix`). The `import` rule is checked by
  importing the object through both providers. Floci per push for the types
  a PR touches, real AWS in the nightly. A curated entry becomes
  `verified` only through this check.
- **Coverage is a column of the ranking.** `tfmap` takes one of `-`,
  `generated`, `curated` or `verified`; plus the share of attributes mapped,
  usage-weighted where Terraform usage per attribute is known. The weekly
  input refresh (aws-coverage step 3) flags entries a new provider version
  invalidated (an attribute added, renamed or removed).
- **Order**: by usage, like the native batches. Ranks 1–50 first, the
  `property` rows with them (attachments, the S3 splits, which add up to
  more uses than `aws_s3_bucket` itself), then by batch. A type with only a
  generated entry still converts, flagged `generated` in the report.

**`classic_aliases` are subsumed.** Their Terraform half becomes
**generated from the tfmap** at bundle build: every top-level `attrs`
rename gives the target property a Terraform alias. The hand-written
`classic_aliases` keep only names no tfmap entry produces (Pulumi-classic
spellings that differ from Terraform's). A build check fails when a hand
alias contradicts the tfmap, and the 15 existing curated entries move into
the per-type files as seeds. Spec 11's row changes to say so; the "did you
mean" behaviour is unchanged.

**Place, format and licence (◆2, decided).** The tfmap holds Terraform type
and attribute names and their structure, and none of the schema's
descriptions. Each provider publishes its own; the converter only reads
bundles (no dependency on provider code). For AWS:

- one YAML file per Terraform type under `registry/aws/terraform/`;
- compiled into the Apache-2.0 `aws` bundle, outside the root hash.

The map is versioned with the types it targets: when a native type gains a
property, the same buldoz-aws PR updates the map, and the read oracle runs
in buldoz-aws CI. GCP and Azure follow the same pattern in their repos.

Licence (aws-coverage ◆10, decided 12-22): Terraform's attribute names,
types and nesting are schema facts and may ship in the Apache-2.0 bundle; no
MPL text (descriptions) or code is ever copied.

### Relation `property`: folding into the parent

- **Parent in the program.** The parent is found through the reference that
  names it, in the tfmap's `parent_by` (`role = aws_iam_role.worker.name`).
  The child becomes:
  - a constructor argument when the child is unconditional and in the same
    module;
  - otherwise a `set_<prop>` / `add_<item>` call (12 § A9). These may come
    from anywhere before synth ends, including inside a loop or a module
    given the parent.

  References through module outputs are followed to the resource. A module
  component exposes the resource objects its outputs name, so a root-level
  `aws_s3_bucket_versioning` on `module.s3.bucket_id` becomes
  `s3.bucket.set_versioning(…)`.
- **Constructor or call** (as built in C4, proposal). The child is a constructor
  argument when it has a single parent in its own module, its items are
  known at convert time (no `for_each` over an unknown collection), the
  parent does not set the property itself, and folding forms no cycle; every
  other fold is an `add_<item>` / `set_<prop>` call, inside the `if` or
  `for` its `count`/`for_each` makes. The child's dependencies move to the
  parent.
- **Fold cycles** (proposal). A child whose value references its own parent
  (a policy named after the group it is attached to) would make the parent
  depend on itself; the converter writes the parent's input (its `name`
  expression) instead of the parent's attribute, and the report notes it.
- **Exclusive lists.** Folding `aws_iam_role_policy_attachment` into
  `ManagedPolicyArns` makes the list exclusive, so a policy attached by hand
  is detached. The report says so per parent. The `*_exclusive` types say it
  outright and need nothing more.
- **Parent not in the program.** This covers another stack, a data source,
  and a parent that falls back itself. Partial ownership is not designed
  (12 § A9), so the child goes to `tfaws:` (rung 5), flagged.

### Group 3: not resources in Buldoz's model

| Terraform | Mechanism | Built today? | Until it is |
|---|---|---|---|
| `aws_s3_object`, `aws_s3_bucket_object`, `aws_dynamodb_table_item` (data) | assets (U8) for files; items: `TODO` | no | `tfaws:` |
| `aws_acm_certificate_validation`, `aws_ses_domain_identity_verification` (waits) | no node: dependents get `depends_on=[Settle(cert, …)]` (D7); refs to the wait's outputs become the certificate's | no | `tfaws:` |
| `aws_default_vpc`/`_subnet`/`_security_group`/`_route_table`/`_network_acl` | the CloudFormation type with `import_=Adopt(…)` and `retain_on_delete=True` (Terraform never deletes them); the identifier comes from the importer | adopt: yes | — |
| `aws_ec2_tag`, `aws_autoscaling_group_tag`, provider `ignore_tags` (foreign tags) | partial ownership (not designed) | no | `tfaws:` |
| `*_exclusive` (`aws_iam_role_policy_attachments_exclusive`, …) | the parent's list property, exclusive by nature | yes | — |
| `aws_lambda_invocation` (an effect) | `bdz.Command`, or a data source when only the result is read (D6) | Command: yes (PP4) | — |
| accepters, account and organization settings (group 2: real objects CloudFormation does not model) | native types of the G2 batches (aws-coverage) | no | `tfaws:` |

### Unmappable attributes

Some attributes have no CloudFormation path. A `drop` attribute is pure
Terraform behaviour, and dropping it is always fine (`force_destroy` reads as
"the engine empties the bucket", a note). A `state_only` attribute holds
cloud state that CloudFormation does not model. If a resource sets one to a
non-default value, keeping it native would silently lose that state.
Decided (◆3): **the resource stays native and the attribute becomes a
`TODO`** (original value in the comment). The report lists it under "needs a
human" (applying without handling it changes the object, e.g. spot →
on-demand), and each one is input to aws-coverage's property track; once the
native type serves it, a re-run converts it. `--fail-on-todo` makes CI stop.

### Data sources

| Data source kind | Target |
|---|---|
| `aws_iam_policy_document` (pure) | **the document itself**, a dict in IAM's JSON shape rendered by the data source's own rules (hashicorp/aws `policy_document_data_source.go` / `policy_model.go`): default `Version` and `Effect`, the provider's statement key order, empty fields left out, sets deduplicated and reverse-sorted, single values as strings, principals grouped by type, conditions by test and variable, `&{…}` → `${…}`. The rules live once, in the program's `_tf.py` helpers (`policy_values`, `policy_principals`, `policy_conditions`, `policy_merge`, `policy_json`). The converter runs them at convert time on what it knows; where only the program can finish (a set of program values, a `dynamic` block over a collection, `source_policy_documents`/`override_policy_documents`), it writes a call to the same helper, so source and override documents **merge at synth** (`_tf.policy_merge`, with the provider's JSON round-trip semantics), including documents built from other documents or program values. `.json`/`.minified_json` → `_tf.policy_json(doc)`, Terraform's exact text (through `Output.json_dumps` when a value is known only at apply). A document that cannot be written whole (an argument known only at apply, an unknown argument, a `TODO` inside) stays a `TODO`, and so does every argument referencing it. **Empty `Sid`:** `"Sid": ""` is written only when the lock file pins hashicorp/aws < 5.0 (as 4.x did); later versions leave it out, and `iam_policy@2` treats an empty `Sid` as absent (buldoz#67; buldoz-aws's IAM bindings move to it in buldoz-aws#59), so objects 4.x created show no diff. **Order of merged `principals`:** identifiers of several `principals` blocks of the same type (and values of several `condition` blocks with the same test and variable) keep source or `for_each` order; Terraform concatenates them in its set-hash order, which the converter cannot know, and the normalizer ignores array order. Until the aws tfmap carries this entry (C5), the converter holds it as a default (`registries.DEFAULT_DATA_SOURCES`; a tfmap entry wins). Vectors recorded through the tfaws plain path (`ReadDataSource`) pin the rules in C5. |
| `aws_caller_identity`, `aws_region`, `aws_partition` | the backend's `account`, `region` and `partition` (known at plan, part of every pid). `aws_caller_identity.account_id` is the backend's `account` (the provider's, or the config key `bdz import terraform` fills), done with the converter's default until the aws tfmap carries it (C5); `arn` and `user_id` are not backend facts and stay `TODO`s. |
| a single object by id or filters that has a CloudFormation type (`aws_vpc`, `aws_subnet`, `aws_iam_role`, …) | `Type.get(name, id)` (inventory RPC, lock-pinned) when the id is known; a filter becomes `buldoz.inventory(type, filter)` |
| lookups that read the world (`aws_ami`, `aws_availability_zones`, `aws_ssm_parameter`, `aws_secretsmanager_secret_version` (→ a `secret` ref, never a value), …) | the provider's lookups (`aws.ec2.get_ami`, 12 § B7), lock-pinned |
| anything else | `tfaws` data source as a lookup (`ReadDataSource`, 05 operation mapping), lock-pinned |
| `terraform_remote_state` | in the same conversion run (several dirs) → `StackReference(stack).get_output(…)`. Otherwise (◆4, decided) a generated `@buldoz.data_source` reading the outputs from the S3 or local tfstate (lock-pinned, an interim bridge for staged migrations). |
| `external` | a generated `@buldoz.data_source` running the program (D6) |

Dependency: lookups served **through providers** are not built. The engine's
`ProviderResolver` serves only `inventory` today; the native AWS lookups and
the plain `ReadDataSource` path are both needed
(§ [Dependencies](#dependencies-on-other-work)).

### Utility providers

These follow utilities.md's migration table:

- random → `buldoz.unique` (U2) or `bdz:Password`/`bdz:Bytes` (U3);
- `null_resource`/`terraform_data` → the consumers' `replace_on`, or
  `bdz.Command` when a provisioner is attached;
- `time_*` → `bdz:Timestamp` and `lifecycle.rotate`;
- `local_file` → an export plus `[outputs] files`;
- `template_file` → `buldoz.fn.templatefile`;
- `tls_*` → `bdz:` generators;
- `archive_file` → an asset;
- `http`, `dns` → `bdz.*` lookups;
- `cloudinit` → the opt-in function provider.

The converter checks the pinned bundles for each target (the built-in `bdz`
bundle, the `buldoz` functions bundle). When a target is missing, it falls
back to the plain provider (`tfrandom:`, `tftls:`, …), which is utilities'
own interim answer, and flags it.

### Other providers

The generic plain path works for any provider:

- kind `tf<local name>` (`google` → `tfgoogle`), or the `[providers]` key
  the user passes with `--kind google=gcp`;
- classes and attributes as-is (`tfgoogle.google_compute_network(…)`), with
  the identity mapping: no tfmap needed;
- `[providers]` with the source and the exact version from
  `.terraform.lock.hcl`.

A provider with native Buldoz types (GCP and Azure later, multicloud D3)
publishes its own tfmap, and its types climb the same ladder.

## Modules

### Local modules

`source = "./modules/x"` (or `../`) becomes one file:

- `modules/x.py` (`modules/x.ts`), holding a component class, `X`;
- variables become typed keyword parameters with their defaults;
- outputs become attributes;
- resources become children (`parent=self`);
- nested modules become nested components;
- `count`/`for_each` on the call becomes a loop of components with keys;
- `providers = {…}` becomes the component's providers.

A module that declares **no resource** (only locals and outputs: a
conventions module) becomes a plain function returning a small dataclass.
It contributes no address segment. A module called from several places is
converted once.

### Registry and git modules

1. **Pin.**
   - The exact version comes from `.terraform/modules/modules.json`, else
     the highest version matching `version =` (registry protocol, recorded
     in the report).
   - A git source needs a `ref` (tag or commit); its commit is recorded.
     An unpinned ref is converted with a warning.
2. **Fetch** into a cache keyed by source and version. The download is
   untrusted data: archive path checks, a size cap, no symlinks out, nothing
   run, only parsed.
3. **Specialize** to the call, with binding-time analysis (§ [Partial evaluation](#partial-evaluation)):
   - structural inputs are bound to the call's values: resources with a
     statically zero or empty `count`/`for_each` are dropped, known
     conditionals and `dynamic` blocks folded, unused variables and outputs
     removed;
   - data inputs stay parameters.

   Calls with the same structural values share one specialized component. A
   structural input that is not known at convert time (it depends on a
   resource) is kept generic, flagged.
4. **Write** `modules/<registry ns>_<name>.py` (`terraform_aws_modules_vpc.py`).
   Its header names the source, version, commit or archive hash, and the
   calls it was specialized for. The result is the user's code, not a copy
   of upstream: their licence notice (Apache-2.0 for terraform-aws-modules
   and cloudposse) is kept in the header.
5. **Failure** (no network with `--offline` and no cache, an unparsable
   module, an unknown provider): a `TODO` stub component with the same
   parameters and outputs (from the module's `variables`/`outputs` if
   readable), raising at synth. The report lists it.

### Curated components (later)

A curated Buldoz component replaces a module call whose source and version
range it declares (for example terraform-aws-modules/vpc). Its inputs map to
the component's arguments, and it ships its own address map from module
internals to its resources, so the import still adopts everything. Which
modules to curate first needs **module popularity**. `module-usage.json`
lists the 202 module repositories surveyed (59 terraform-aws-modules, 143
cloudposse) and the resource types they use, not how often each module is
called. Adding the registry's download counts to the ranking script gives
the order.

## Addresses and the address map

### Deriving addresses

- **Name.** The Terraform resource name, if it fits 01's name grammar;
  a leading `_` is dropped.
- **Name collisions.** Terraform names are unique per type, Buldoz addresses
  per stack. The very common `this`, from registry modules, is the usual
  case. Two nodes with the same name in one scope become
  `<name>-<type stem>`, the stem being the CloudFormation type's last
  segment in kebab case (`this-role`, `this-managed-policy`). A tie on that
  takes the Terraform type.
- **Modules.** A module call's name is the component's segment:
  `module.vpc.aws_subnet.private` → `vpc/private`.
- **Keys.** `count` gives `:<index>`. `for_each` gives `:<key>` when the key
  fits the key charset (`[A-Za-z0-9_.@+=-]`). Otherwise the key is slugged:
  other characters become `-`, with an 8-hex digest of the original key
  when slugs collide (`arn:aws:iam::aws:policy/ReadOnlyAccess` →
  `arn-aws-iam--aws-policy-ReadOnlyAccess`). The front-end refuses an
  invalid key instead of mangling it (01), so the generated code calls the
  `_tf.key()` helper and the map records the rule.
- **Python and TS identifiers** come from the same names (snake_case,
  keyword suffix), and are unique per scope.

### Format

`tf-address-map.json`, written next to the program. JSON with sorted keys,
schema `docs/specs/m0/tf-address-map.schema.json`, owned by the engine as a
contract shared with the importer.

```jsonc
{
  "address_map_version": 1,
  "source": { "root": ".", "sources_hash": "sha256:…" },        // the .tf files converted
  "stack": "demo",
  "entries": [
    { "tf": "aws_sqs_queue.jobs",
      "nodes": [{ "address": "jobs", "type": "aws:AWS::SQS::Queue", "backend": "aws.default" }] },
    { "tf": "module.alarms[0].aws_cloudwatch_metric_alarm.depth",
      "nodes": [{ "address": "alarms/depth", "type": "aws:AWS::CloudWatch::Alarm", "backend": "aws.default" }] },
    { "tf": "aws_subnet.private[<i>]",                            // instance pattern, expanded against the state
      "nodes": [{ "address": "private:<i>", "type": "aws:AWS::EC2::Subnet", "backend": "aws.default" }] },
    { "tf": "aws_iam_role_policy.inline[<k>]", "key": "slug",
      "nodes": [{ "address": "inline:<k>", "type": "aws:AWS::IAM::RolePolicy", "backend": "aws.default" }] },
    { "tf": "aws_internet_gateway.main",
      "nodes": [{ "address": "main", "type": "aws:AWS::EC2::InternetGateway", "backend": "aws.default" },
                { "address": "main-attachment", "type": "aws:AWS::EC2::VPCGatewayAttachment", "backend": "aws.default",
                  "part": "extra:attachment" }] },
    { "tf": "aws_iam_role_policy_attachment.worker[<k>]",
      "property_of": { "address": "worker", "path": ["ManagedPolicyArns"], "item": "$policy_arn" } },
    { "tf": "aws_iam_role.legacy_name", "moved_to": "aws_iam_role.worker" },
    { "tf": "aws_s3_bucket.scratch", "skip": "removed block" },
    { "tf": "data.aws_caller_identity.current", "skip": "data source" }
  ]
}
```

- **Patterns.** `<i>` and `<k>` stand for the instance key in the state. A
  pattern is used when the instances are not enumerable at convert time:
  keys from a variable without a value, from a lookup. Explicit entries win
  over patterns.
- **What the importer does with it**:
  - for each state instance, find its entry and target nodes;
  - compute each node's identifier from the instance's attributes by the
    tfmap's `import` rules;
  - adopt it under the new address;
  - for `property_of`, check that the item is in the parent object it
    adopted, which keeps the plan zero-diff;

  The converter writes one `property_of` entry per child instance, its
  `address` the parent instance's; when that instance is not known at
  convert time the entry is a `skip` naming the parent (C4).
  - report every state instance no entry covers.

  How adoption is recorded (rows written into the store, or adopt
  declarations) is the importer's design. This map is the whole contract.
- **Stable across re-runs.** The same input gives a byte-identical map and
  program, which makes re-conversion after a Terraform edit a reviewable
  diff.

## Output layout and code style

```
buldoz/
  buldoz.toml            project, [config] from tfvars, [env.*] from --env files, [providers], [registries],
                         [credentials.*] from provider assume_role/profile, a commented [store] suggestion
  main.py                the root module (or one module per .tf file, below)
  network.py, iam.py     one per root .tf file when the files' references form no cycle; files in a cycle merge
  modules/
    queue_alarms.py      a local module: component class
    terraform_aws_modules_vpc.py   a registry module, specialized; header names source, version, hash, calls
  _tf.py                 small helpers the code uses (key slug, merge, flatten, group_by), owned by the user
  tf-address-map.json    for bdz import terraform
  CONVERSION.md          the report's checklist (what needs a human), to delete when done
```

TypeScript gives the same tree with `.ts` files and a `deno.json`.

Style rules:

- **Idiomatic first.** Snake_case properties from the bundle's `names` in
  Python, camelCase in TS (12 § C2). Map-form tags. Nested constructor
  arguments over `set_` calls when both work. Literals folded where that
  reads better. Loops stay loops: no unrolling.
- **Origin comments.** Each declaration is preceded by
  `# main.tf:12 aws_s3_bucket.logs`. The user's own HCL comments are carried
  to the same place.
- **Deterministic printer**, in the formatting `ruff format` and
  `deno fmt` leave unchanged, so goldens compare bytes.
- **The generated program must synth** with zero `fe.*` errors under
  `buldoz.testing.synth` and Deno's `testing.synth`, and pass `ruff check`
  and `deno check` with `bdz sdk stubs`.

**Example.** Input:

```hcl
# main.tf
variable "stage" { type = string }

data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "worker" {
  name               = "worker-${var.stage}"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

resource "aws_iam_role_policy_attachment" "worker" {
  for_each   = toset(["arn:aws:iam::aws:policy/AWSLambdaExecute"])
  role       = aws_iam_role.worker.name
  policy_arn = each.key
}

resource "aws_sqs_queue" "jobs" {
  name                       = "jobs-${var.stage}"
  visibility_timeout_seconds = 60
}

module "alarms" {
  source     = "./modules/queue_alarms"
  count      = var.stage == "prod" ? 1 : 0
  queue_name = aws_sqs_queue.jobs.name
}

output "queue_url" { value = aws_sqs_queue.jobs.url }
```

Output (Python):

```python
"""Converted from Terraform by bdz convert (source: ., see tf-address-map.json)."""
from buldoz import Config, export
from buldoz.providers import aws

from modules.queue_alarms import QueueAlarms

config = Config()
stage = config.require("stage")  # main.tf:2 variable "stage"

# main.tf:4 data "aws_iam_policy_document" "assume"
assume = {
    "Version": "2012-10-17",
    "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                   "Principal": {"Service": "lambda.amazonaws.com"}}],
}

# main.tf:14 aws_iam_role.worker
# main.tf:19 aws_iam_role_policy_attachment.worker → managed_policy_arns (exclusive: see CONVERSION.md)
worker = aws.iam.Role(
    "worker",
    role_name=f"worker-{stage}",
    assume_role_policy_document=assume,
    managed_policy_arns=["arn:aws:iam::aws:policy/AWSLambdaExecute"],
)

# main.tf:25 aws_sqs_queue.jobs
jobs = aws.sqs.Queue("jobs", queue_name=f"jobs-{stage}", visibility_timeout=60)

# main.tf:30 module "alarms"
if stage == "prod":
    alarms = QueueAlarms("alarms", queue_name=jobs.queue_name)

export("queue_url", jobs.queue_url)  # main.tf:37 output "queue_url"
```

The account and region come from `buldoz.toml` (`aws:region`, and
`aws:account` left for the importer to fill). The address map sends
`module.alarms[0].…` to `alarms/…` and `aws_iam_role_policy_attachment.worker[<k>]`
into `worker`'s `ManagedPolicyArns`.

## The report

One JSON document (`--report`, or the `convert.report` event), rendered as
text on the terminal and as `CONVERSION.md`'s checklist:

- **Summary**:
  - counts per rung: native, Cloud Control, folded, mechanism, `tfaws`,
    plain non-AWS, `TODO`;
  - modules: local, specialized (source, version, hash), stubbed;
  - functions by ladder rung.
- **Per resource and data source**: Terraform address, origin `file:line`,
  target (type, tier, address or parent path), and the reason for any
  fallback (`no CloudFormation equivalent`, `parent not in the program`, `assets not built`,
  `tfmap entry generated, not curated`).
- **Needs a human**, the checklist:
  - `TODO`s, including `state_only` attributes the native type does not
    serve yet (◆3);
  - unknown-dependent expressions turned into `cel()`;
  - credentials to set up (`assume_role` → `[credentials]`), and empty
    config keys the importer fills;
  - sensitive variables (secret refs to create);
  - provisioners left as `TODO`;
  - `terraform_remote_state` bridges;
  - `precondition`s not converted.
- **Behaviour differences**, each once, with the resources concerned:
  - lists that became exclusive;
  - `jsonencode` canonical spelling (a one-time diff only where no semantic
    normalizer binds the property, 20 § Migration);
  - replacement order defaults;
  - `force_destroy`-style drops;
  - adopt writes the three ownership markers on taggable objects (watch tag
    quotas and tag policies).

## Testing

**1. Construct cases** (`conformance/fixtures/convert/<case>/`, engine
repo). Each case holds a small Terraform input, the expected IR and the
expected address map, against the fake bundle and its tfmap. Each
case is converted to Python **and** TypeScript; both programs are
synthesized, and both IRs must equal the expected IR. That is the A8
discipline: the IR is the language-neutral check, and the printed code is
golden-compared per language besides. Cases cover:

- every expression and meta-argument row above;
- the function ladder;
- the address rules (collisions, slugs, patterns);
- folding;
- local modules, specialization and its dedupe.

**2. Parser fidelity.** The golden corpus parsed by tree-sitter-hcl and,
in the dev-only oracle job, by hashicorp/hcl, with the trees compared. The
evaluator's Terraform functions are checked against vectors recorded with
`tofu console`.

**3. Real public stacks** (buldoz-aws, which has the AWS bundle and Floci):

- terraform-aws-modules examples and cloudposse modules (Apache-2.0),
  pinned by commit and fetched into a CI cache, never vendored;
- the conversion of every example must produce a program that synths, with
  its report snapshotted (rung counts) so coverage regressions show;
- private stacks (the first real port included) are acceptance runs on a
  laptop only, never committed.

**4. Round trip on Floci** (buldoz-aws, per push for a small set, weekly for
the corpus):

1. `tofu apply` the stack against Floci (OpenTofu, MPL, run as a tool);
2. `bdz convert`;
3. `bdz import terraform` with the address map;
4. `bdz plan --strict`.

The plan must hold only adopts, and no `adopt_differs` finding
(01 § Adopt, #40); then `bdz apply` and a second plan must be empty. This
checks the tfmap's paths, transforms and import rules together, which is
how curated entries are accepted.

**5. The tfmap read oracle** (buldoz-aws; [§ The tfmap artifact](#the-tfmap-artifact)):
per type, one object read through tfaws and through the native provider;
the mapped Terraform read must equal the native read. It needs neither the
converter nor the importer, so tfmap curation can start before either.

**6. Real AWS**: the read oracle in the nightly for verified types, and one
round-trip stack on cheap types once import exists.

## Dependencies on other work

| Needed by conversion | State | Without it |
|---|---|---|
| `bdz import terraform` (own design, D13) | designed, decided 12-31: [tf-import.md](tf-import.md) | the program is written; adoption is by hand (`import_=` per resource), as in the first port |
| `assume_role` / `profile` credential sources (#40) | not built | a wrapper script hands sessions through `source = "file"` (#40's workaround) |
| adopt diff in the plan, `adopt_differs` (#40, 01 ◆) | proposal | zero diff is checked by script against the state |
| lookups served by providers (06 `lookup`: native AWS lookups, plain `ReadDataSource`) | not built (`ProviderResolver` serves `inventory` only) | data sources other than inventory reads become `TODO`s |
| `depends_on` a component (front-end delta, both languages) | not built | `depends_on=[*m.resources]` |
| U2 `unique`, U3 generators, U5 timestamp, U7 `bdz.*` lookups, U8 assets, D7 `Settle` | not built | the plain utility providers and `tfaws:` (utilities' interim answer) |
| `templatefile@1` (FN6) | done | none: an unknown interpolated whole is an `interp` part, one under a directive late-binds the call |
| tfmap in the `aws` bundle (buldoz-aws) | this plan | every AWS resource converts to `tfaws:` (rung 5) |

## Build order

Each step is one PR and usable alone. Converter steps test on the fake's
bundle only; AWS content (the tfmap) and Floci round trips are in buldoz-aws.
C1's contracts stay in the engine repo (canonical specs).

| # | Step | Repos | Done when |
|---|---|---|---|
| C0 | This plan | buldoz | merged with ◆ decided |
| C1 ✅ | **Contracts** (done 12-22, branch `convert/c1-contracts`: 07 CF-01, RG-15, RG-16; buldoz-python's loader reads it, `Bundle.tfmap`): `tfmap.schema.json`, the 11 delta (`tfmap.json` in bundles, listed in `files`, outside the root; `classic_aliases`' Terraform half generated from it), `tf-address-map.schema.json`; the fake bundle's tfmap and a recorded schema of the fake's plain twin | buldoz (copies in buldoz-python where its loader reads bundles) | CF-01 validates both schemas; the fake bundle builds with its tfmap |
| C2 ✅ | **Parse, load, evaluate** (done 12-23: buldoz-convert#1; engine hook `bdz convert` → `buldoz.commands`: #55. Gaps noted there: tree-sitter-hcl rejects `1e3` (a corpus gap, hint in the error) and chains `?:` left-associative (re-associated); provider schemas only from `--schema <recording>` until C3; `--env` overlays listed, evaluated from the base tfvars; one `BULDOZ_REV` pin as buldoz-aws, buldoz-python at the engine's pin): tree-sitter-hcl front, configuration model (root + local modules), partial evaluator with the Terraform function subset and its `tofu console` vectors, classification through the tfmap, `bdz convert --dry-run` (report only) | buldoz-convert | parser corpus + oracle job; evaluator vectors; report snapshot on the fake |
| C3 ✅ | **Python printer, plain targets** (done 12-28, with C6: buldoz-convert#2. Noted there: a `TODO` value is `_tf.todo(…)` = `None`, so a `TODO` in a required argument stops synth (`fe.missing_required`) until filled; data sources other than the tfmap's backend facts stay `TODO`s until C9; construct cases (goldens + expected IR, synthesized with `buldoz.testing.synth` on a `tffake` bundle generated from the twin's recording) live in buldoz-convert `tests/cases/`; one `main.py`, no per-file split yet): every resource on its plain `tf<name>:` type (identity mapping), expressions, meta-arguments, variables/tfvars → config, outputs → exports, providers → backends and `buldoz.toml`, address map | buldoz-convert | construct cases (Python half) synth to the expected IR; any provider converts end to end on the plain path |
| C4 ✅ | **Native targeting** (done 12-31: buldoz-convert#6. Noted there: the targets are decided once per module (native, folded, plain) and followed through module outputs and variables; a fold through a module variable adds a `<var>_parent` component parameter (proposal); a provider used by native and plain types becomes one variable per namespace, the plain one suffixed `_plain`, and an unaliased provider variable whose name is a namespace becomes `<name>_default` (proposal); a scalar written where the native path holds a list (`*`) becomes a one-element list (proposal); `--plain PROVIDER` keeps a provider's types on their plain targets (proposal; the construct cases pass `--plain buldoz/fake` for the plain path); the native namespace goes in `buldoz.toml` as `{ source = "buldoz/<ns>" }`, unversioned like the plain ones (proposal); the construct case `native` runs on a test-local Terraform-shaped twin of the fake (`example/shaped`, its tfmap compiled into a copy of the fake bundle) rather than a change to the engine fake (proposal); IR goldens leave out `program.sources_hash`. `split`/`extra`, mechanisms other than `adopt_default`, and folds into an indexed parent whose keys are unknown at convert time (skipped in the map) remain): from the tfmap: rungs 1–3 (types, attribute transforms, `split`/`extra`, folding into parents, exclusivity flags), `TODO`s for attributes not served yet, the report's tiers | buldoz-convert | construct cases on the fake's tfmap |
| C5 (part, in review) | **IAM and Organizations entries** (buldoz-aws#62, 12-31): the generator `python -m buldoz_aws.registry.tfmap [--check]` (tfaws bundle × native bundle × curated per-type files, hashed into the build's `--verify`), curated entries for `aws_organizations_account`, `aws_iam_role`, `aws_iam_policy`, `aws_iam_group`, `aws_iam_role_policy` (→ the role's `Policies`), `aws_iam_role_policy_attachment` and `aws_iam_group_policy_attachment` (→ `ManagedPolicyArns`, exclusive), `aws_iam_account_alias` (rung 5: an account setting with no CloudFormation type), `aws_iam_policy_document` (mechanism) and the caller identity / partition / region facts. A `property` entry's `import` rule gives the **parent's** identifier, from the child's state (proposal), so the importer can check the item in the object it adopted. Not yet: the read oracle, `verified`, the ranking's `tfmap` column, other ranks, `account_from` (tf-import ◆6) | buldoz-aws | the IAM construct of a real stack converts and synths (checked locally) |
| C5 | **AWS tfmap**: per-type files `registry/aws/terraform/`, generator (tfaws bundle × CloudFormation schemas × ranking × `classic_aliases` seeds), the read oracle (tfaws read vs native read, Floci per push, real AWS nightly), curated and verified entries for ranks 1–50 and their `property` rows, `aws_iam_policy_document` vectors, `tfmap.json` in the `aws` bundle, `classic_aliases` generated from it, the ranking's `tfmap` column | buldoz-aws | public example corpus converts and synths; ranks 1–50 `verified` |
| C6 ✅ | **Local modules** → components (done 12-28, with C3: buldoz-convert#2. Configuration aliases become component parameters (`aws_x=`), `ResourceOptions(providers=…)` holding one provider per namespace; keyed components, `depends_on` a module and a component's default provider go through interim `_tf` helpers over private SDK APIs, until the front-end deltas); nested modules, loops of modules, provider passing, references through outputs to resources | buldoz-convert | construct cases |
| C7 | **TypeScript printer** | buldoz-convert (Deno in CI) | every construct case: Python and TS synth to the same IR |
| C8 | **Registry and git modules**: pinning, fetch cache, binding-time specialization, dedupe, stubs on failure | buldoz-convert | specialization cases; terraform-aws-modules/vpc and /iam examples convert in buldoz-aws |
| C9 (part) ✅ | **Policy documents and the caller identity's account**, ahead of the rest of C9 (done 12-28: buldoz-convert#4) so a real stack built on IAM policy documents converts and synthesizes end to end. `aws_iam_policy_document` → the document, with the `_tf.policy_*` helpers (merges at synth); `aws_caller_identity.account_id` → backend facts, `arn`/`user_id` stay `TODO`s (§ [Data sources](#data-sources)); construct cases `policy` (IR golden) and `aws_facts`. Then (buldoz-convert#5) the installed providers' bundles are found without `--registries` (§ [Inputs](#inputs)) | buldoz-convert | construct cases |
| C9 | **Data sources and group 3**: other backend facts, `Type.get`/inventory, lookups (after provider lookups land), `terraform_remote_state` (◆4), group-3 mechanisms as each lands (assets, Settle, unique, generators), `bdz.Command` for provisioners | buldoz-convert, buldoz-aws | construct cases; mechanism rows move from `tfaws` to their target in the snapshot |
| C10 | **Round trip**: Floci job (`tofu apply` → convert → import → `plan --strict` empty) per push on a small set, weekly on the corpus; one nightly stack on real AWS | buldoz-aws | needs `bdz import terraform` |
| C11 | **Curated components** for the top modules (popularity from registry downloads added to the ranking), each with its address map | buldoz-aws (or a components package, decided then) | first component replaces terraform-aws-modules/vpc calls with a zero-diff round trip |

C3 comes before C4 on purpose. The plain path needs no mapping, so the
printer, the address map and the report are proven on the simplest target,
and it is already the right answer for every non-AWS provider. Native
targeting is then a classification change, not a rewrite.

## Decisions (Antoine, 12-22)

1. **HCL parser**: tree-sitter-hcl, plus a dev-only hashicorp/hcl oracle in
   CI.
2. **tfmap**: each provider publishes its own in its repo and bundle; for
   AWS, one YAML file per Terraform type in buldoz-aws
   `registry/aws/terraform/`, compiled into the `aws` bundle outside the root
   hash (names and shapes only, no descriptions or code: allowed under
   Apache-2.0, aws-coverage ◆10 decided 12-22). The converter reads
   bundles only.
3. **An attribute the native type does not serve yet**: the resource stays
   native, the attribute becomes a `TODO` listed in the report and fed to
   the property track (no `tfaws` fallback, no `--prefer-native` flag).
4. **`terraform_remote_state` of a stack not migrated in the same run**: a
   generated, lock-pinned `@buldoz.data_source` reading its outputs from the
   tfstate.
5. **Where the converter lives**: its own repository,
   `buldoz-dev/buldoz-convert`, depending on buldoz-core and
   buldoz-registry; `bdz convert` uses it when installed.
