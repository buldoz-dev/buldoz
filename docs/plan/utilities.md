# Utility providers: what Buldoz does instead (design study, proposal)

Terraform's most downloaded providers are not clouds: `hashicorp/random`,
`null` (+ the built-in `terraform_data`), `time`, `local`, `external`,
`template`, `tls`, `archive`, `http`, `cloudinit`. Each papers over a gap in
Terraform's model: no memory outside the state, no build step, nothing
deterministic at plan time, plaintext state, no ordering knobs. This study
goes through them one at a time and asks what each one is *for*, then gives
the Buldoz answer. Most answers come from Buldoz's own model (01 IR, 06
synth/lock, 08 plan, 12 front-end, 15 secrets) rather than from porting the
provider.

Branch `plan/utilities`. Status: **proposal**; open decisions marked ◆ for
Antoine. Issue counts (+N = thumbs-up) were read on 2026-12-19 with `gh issue
list --search "sort:reactions-+1-desc"`. Provider facts come from the docs in
each provider's repository (the registry pages render client-side):
[§ Sources](#sources).

**Baseline: what works today.** Plain-provider mode
([05 § Wire protocol](../specs/m0/05-backend.md#wire-protocol),
[tf-aws](tf-aws.md)) already runs these providers unchanged. RG-13 creates a
`tfrandom:random_password` and reads it back. Their sensitive attributes
land as `enc` fields ([15](../specs/m0/15-secrets.md#storage-classes): the
provider needs them back), so the plaintext-state complaint is already gone.
That is the stop-gap and the migration vehicle. It is not the answer,
because it keeps every other footgun below: values unknown until apply,
`state_only` rows a rebuild cannot restore, rotation detected as "resource
vanished" during refresh, and HTTP fetches and programs run on every plan.

## Verdicts at a glance

| Provider | Verdict | Buldoz construct |
|---|---|---|
| random (non-secret: id, pet, integer, shuffle, uuid, string-as-name) | **redesigned** as derived values | `{"$t":"unique"}` resolved at plan, like autonames ([U2](#u2-derived-unique-values)) |
| random (secret: password, bytes, string-as-secret) | **redesigned** as generators | `bdz:Password` / `bdz:Bytes`: sealed or written to a sink ([U3](#u3-generated-secrets)) |
| null, `terraform_data` | **disappears** (triggers); provisioners → project providers | `lifecycle.replace_on` (exists); `bdz.Command`, a ready-made project provider ([D3 amended](#decided-antoine-2026-12-19)) |
| time: sleep | **disappears** | registry `consistency` pairs, provider `wait`, `observe.lag` (exist) |
| time: static, rotating, offset | **redesigned** | the plan's clock ([U5](#u5-the-plans-clock-timestamp-and-rotation)): `bdz:Timestamp`, `lifecycle.rotate`, CEL timestamps |
| local | **dropped** as resources | reading files at synth (allowed); `bdz output --raw` writes files ([U9](#u9-output-files)) |
| external | **disappears** (data sources exist; no command lookup, D6) | `@buldoz.data_source`, lock-pinned ([U7](#u7-engine-lookups-pinned-in-the-lock)) |
| template | **disappears** | native templating (D4); `templatefile@1` from the built-in functions provider as migration aid ([D5](#decided-antoine-2026-12-19)) |
| tls: keys and certs | **redesigned** as generators | `bdz:PrivateKey`, `bdz:SelfSignedCert`, `bdz:CertRequest`, `bdz:LocallySignedCert` ([U3](#u3-generated-secrets)) |
| tls: `tls_certificate` data source | **kept** as a lookup | `lookup:bdz.tls.certificate`, lock-pinned |
| archive | **redesigned** as a build artifact | `{"$t":"asset"}`, content-addressed by source manifest ([U8](#u8-content-addressed-assets)) |
| http | **kept** as a lookup | `lookup:bdz.http.get`, lock-pinned, never re-fetched by a plan |
| cloudinit | **becomes a function, outside the built-in set** | a separate opt-in function provider (e.g. `buldoz-cloudinit`), byte-compatible with hashicorp/cloudinit; or the language's MIME library ([D5](#decided-antoine-2026-12-19)) |

---

## 1. random

**Offers.** Resources `random_password`, `random_string`, `random_id`,
`random_integer`, `random_shuffle`, `random_pet`, `random_uuid` (+
`random_uuid4`, `random_uuid7` in 3.8.0) and `random_bytes`. Ephemeral
`random_password` (3.7.0) and `random_bytes` (3.9.0). Every resource takes
`keepers`, a map whose change forces a new value. Other attributes:
`length`/`special`/`override_special`/`min_*`, `numeric` (replaces the
deprecated `number`), and `bcrypt_hash` on passwords; `byte_length`/`prefix`
with `hex`/`b64_url`/`b64_std`/`dec` on ids; `seed` on integer and shuffle.

**Why people use it.** In the docs' words it is "managed randomness":
generate once, then "hold those values steady until the inputs are changed".
Terraform has no per-resource memory outside its state, and
`uuid()`/`timestamp()` change on every plan. Typical uses are unique name
suffixes (buckets), database passwords, AZ shuffles and pet names for
environments.

**Pain points.**
- Values are unknown until apply. A `random_id` used in a `for_each` key or
  a name makes the plan show "known after apply"
  ([random#121](https://github.com/hashicorp/terraform-provider-random/issues/121)).
- Secrets sit in state in clear; `keepers` "are *not* treated as sensitive".
- Provider upgrades replaced values: 3.4.x schema and plan-modifier changes
  regenerated passwords
  ([#302](https://github.com/hashicorp/terraform-provider-random/issues/302),
  [#306](https://github.com/hashicorp/terraform-provider-random/issues/306),
  [#324](https://github.com/hashicorp/terraform-provider-random/issues/324)).
  Even with a `seed`, the docs do not guarantee the same shuffle across
  versions.
- Import ignores the configuration, so the next apply replaces the value.
- Only password, string, id and bytes use a cryptographic RNG. The docs say
  the rest is "**not** sufficiently random for cryptographic use".

**What users ask for / what breaks.**

| Issue | +N | State | Buldoz |
|---|---|---|---|
| [#106](https://github.com/hashicorp/terraform-provider-random/issues/106) import of string always forces replacement | 54 | closed 2022 (docs narrowed) | solved by design: nothing to import for derived values; a secret is adopted from a ref (§ Migration) |
| [#62](https://github.com/hashicorp/terraform-provider-random/issues/62), [#70](https://github.com/hashicorp/terraform-provider-random/issues/70), [#184](https://github.com/hashicorp/terraform-provider-random/issues/184) import string / shuffle / pet | 44 / 17 / 15 | closed / open / open | solved by design: `unique(..., pinned=)` |
| [#121](https://github.com/hashicorp/terraform-provider-random/issues/121) generate at plan time | 35 | open | solved by design: U2 values are known at plan |
| [#306](https://github.com/hashicorp/terraform-provider-random/issues/306), [#324](https://github.com/hashicorp/terraform-provider-random/issues/324), [#302](https://github.com/hashicorp/terraform-provider-random/issues/302) upgrade forces replacement | 22 / 11 / 10 | closed / open / closed | solved by design: derivations are versioned (`unique@1`) with conformance vectors; generator rows never re-plan their output |
| [#102](https://github.com/hashicorp/terraform-provider-random/issues/102) bcrypt attribute | 20 | done (`bcrypt_hash`) | planned: `bcrypt` output on `bdz:Password`, sealed like the password |
| [#17](https://github.com/hashicorp/terraform-provider-random/issues/17) random_string printed to the console | 11 | closed | solved by design: secrets are generators, redacted (15) |

**Buldoz answer: split by purpose.**
- *Non-secret uniqueness* (id, pet, integer, shuffle, uuid, a string used as
  a name) becomes a **derived value** ([U2](#u2-derived-unique-values)).
  It is a pure function of `(store_id, stack, name, keepers)`, resolved by
  the engine at plan exactly like an autoname
  ([12 § A5](../specs/m0/12-frontend.md#a5-autonaming)). It is known at
  plan time, stored nowhere, survives `state rebuild` untouched, and
  `apply()` can inspect it. `keepers` keep their meaning: they are inputs
  of the derivation.
- *Secrets* (password, bytes, a string used as a credential) become
  **generators** ([U3](#u3-generated-secrets)). The engine's CSPRNG runs at
  apply; the value is sealed as an `enc` field or written to a sink and is
  never in clear anywhere. `keepers` map to `lifecycle.replace_on` and
  rotation to `lifecycle.rotate`.
- Dropped: `seed` (a derivation is already deterministic), `random_uuid7`
  time ordering (no meaning for a stored constant) and `number`. Kept:
  charset options, `min_*`, `prefix`.

**Migration.**
- `random_id`/`pet`/`integer`/`shuffle`/`uuid`/non-secret `random_string` →
  `buldoz.unique.*(name, ..., keepers=..., pinned={"value": <tfstate
  result>, "keepers": <tfstate keepers>})`. The pinned value is used while
  the keepers digest matches; a keepers change switches to the derived
  value. Names built from it do not change at migration.
- `random_password` / secret `random_string` → `bdz:Password(...,
  import_=secret_ref("ssm:/..."))`. The importer writes the tfstate value
  into the sink, and the first apply *adopts* it (reads the ref, stores its
  HMAC, no generation). Without a secret store it adopts the value into an
  `enc` field. It is never printed. ◆ The importer warns that the value
  lived in plaintext state and offers `rotate`.
- Heuristic for `random_string` with no `special`/`length` hint: secret if
  any consumer property is `sensitive`/`write_only` in the registry, else
  unique. The importer shows its choice.

## 2. null and `terraform_data`

**Offers.** `null_resource` with `triggers` (a map of strings; a change
forces replacement and re-runs provisioners) and the deprecated
`null_data_source`. The null docs now say "use the `terraform_data`
resource type instead" (Terraform ≥ 1.4). `terraform_data` takes `input`
and `triggers_replace` and exports `output`. Terraform 1.16 adds a `store`
block with a write-only input and a sensitive output.

**Why people use it.**
1. An anchor for **provisioners** (`local-exec`/`remote-exec`): run a script
   after or before something, re-run when triggers change.
2. **`replace_triggered_by` accepts only managed resources**, and plain
   values "do not have planned actions of their own". Users wrap a variable
   in `terraform_data` so that its change can replace another resource.
3. Ordering anchors and value passing (`null_data_source` was a pre-0.12
   `locals`).

**Pain points.** Provisioners are outside the plan: what they do is not
diffed, not idempotent, and lost when they fail halfway. Triggers show in
plan and state in clear. Destroy-time provisioners did not run when the
resource left the configuration
([terraform#13549](https://github.com/hashicorp/terraform/issues/13549),
+100). `replace_triggered_by` cannot sit in a cycle
([terraform#31707](https://github.com/hashicorp/terraform/issues/31707),
+19).

**What users ask for / what breaks.**

| Issue | +N | State | Buldoz |
|---|---|---|---|
| [null#38](https://github.com/hashicorp/terraform-provider-null/issues/38) sensitive triggers | 23 | closed | solved by design: `replace_on` keeps digests (`replace_on_hashes`, one per trigger, HMAC for sensitive values), never a value |
| [terraform#32789](https://github.com/hashicorp/terraform/issues/32789) `terraform_data` sensitive flag | 36 | closed 2026 (`store` block) | solved by design: same |
| [null#86](https://github.com/hashicorp/terraform-provider-null/issues/86) `null_data_source` deprecated | 11 | refused (not planned) | not needed: Python variables |
| [null#50](https://github.com/hashicorp/terraform-provider-null/issues/50) updatable attribute | 6 | refused | out of scope: no anchor resource |
| [terraform#13549](https://github.com/hashicorp/terraform/issues/13549) on-destroy provisioners not run | 100 | closed | planned if U6 is accepted: the delete command is kept in the row (as `lifecycle` is) and runs once the node leaves the IR |
| [terraform#35825](https://github.com/hashicorp/terraform/issues/35825) provisioner `when = update` | 17 | open | planned if U6: `update` command |

**Buldoz answer.**
- **Triggers disappear.** `lifecycle.replace_on` ([01 § Lifecycle](../specs/m0/01-ir.md#lifecycle))
  already takes *any* value: a ref, a config value, a hash of a file
  (`ResourceOptions(replacement_trigger=...)`). No wrapper resource is
  needed, and the plan shows the trigger's change as the reason.
- **Value passing disappears** (Python variables). **Ordering**:
  `depends_on`.
- **Provisioners**: Buldoz has none today, and the synth sandbox refuses
  subprocesses. ◆ Either refuse them for good (hint: build before synth, a
  real resource type, or a reconciler step) or ship
  [U6](#u6-command-) `bdz:Command`, a journaled local resource with
  create/update/delete argv shown in the plan. Recommendation: U6 last,
  after the rest proves out.

**Migration.** `null_resource`/`terraform_data` with `triggers` only: the
node is dropped and its triggers become the consumers' `replace_on`. The
importer sets each consumer's `replace_on_hashes` from the current trigger
values, so the first plan replaces nothing. With provisioners: reported
(U6, or a manual step). `null_data_source` → variables.

## 3. time

**Offers.** `time_sleep` (`create_duration`, `destroy_duration`,
`triggers`), `time_rotating` (`rotation_minutes|hours|days|months|years`,
`rotation_rfc3339`, base `rfc3339`), `time_static` and `time_offset` (both
store a timestamp at create). Functions `rfc3339_parse`, `duration_parse`
and `unix_timestamp_parse`.

**Why people use it.**
- `time_sleep`: **eventual consistency**. An IAM role is not usable right
  away; an API needs seconds after a create. The docs call it "a workaround
  for issues that should be reported and handled in downstream Terraform
  Provider logic".
- `time_rotating`: periodic replacement (keys, passwords, certs) without
  `timestamp()`'s perpetual diff.
- `time_static`: a frozen creation timestamp for tags and expiries.

**Pain points.**
- Sleeps are guesses: too short in a slow region, wasted time everywhere
  else.
- Changing a duration alone does not delay anything.
- Rotation "only occurs when Terraform is executed". It is detected during
  refresh as the resource vanishing, so it fights `replace_triggered_by` and
  recreates forever after the first period.

**What users ask for / what breaks.**

| Issue | +N | State | Buldoz |
|---|---|---|---|
| [#118](https://github.com/hashicorp/terraform-provider-time/issues/118) `time_rotating` doesn't work with `replace_triggered_by` | 87 | open; maintainers: "requires a significant rewrite … breaking change", no timeline | solved by design: rotation is a planned replace of the resource itself, and dependents' `replace_on` see the new generation in the same plan |
| [#44](https://github.com/hashicorp/terraform-provider-time/issues/44) constantly re-creates after the first period | 25 | open | solved by design: the next due date comes from the row's `rotated_at`, not from the configured base |
| [#163](https://github.com/hashicorp/terraform-provider-time/issues/163) time zone for `time_static` | 18 | open | out of scope: RFC 3339 UTC everywhere (M0 conventions); formatting is a front-end function |
| [#57](https://github.com/hashicorp/terraform-provider-time/issues/57) inconsistent result after apply | 13 | refused | solved by design: the value is the plan's clock, known at plan |
| [#81](https://github.com/hashicorp/terraform-provider-time/issues/81), [#224](https://github.com/hashicorp/terraform-provider-time/issues/224) `time_sleep` ignores `depends_on` / `for_each` | 6 / 3 | open | not needed: no sleep primitive |
| [#195](https://github.com/hashicorp/terraform-provider-time/issues/195) rotation drift makes periodic applies unusable | 2 | open | solved by design: a rotation is a planned change, never drift; `--strict` does not fail on it |
| [#492](https://github.com/hashicorp/terraform-provider-time/issues/492) rotation counter | 2 | open | solved by design: the row's `generation` |
| [#91](https://github.com/hashicorp/terraform-provider-time/issues/91) `time_static` known at plan | 1 | closed, no change | solved by design |

**Buldoz answer.**
- **`time_sleep` disappears.** Consistency is the engine's and the
  registry's job, and fixing it there benefits every user:
  - registry `consistency` pairs: `{after, retry, for}`, retried as
    transient for the window (EN-32, [11](../specs/m0/11-registry-format.md#per-property-metadata-additions-to-02));
  - `observe.lag` for stale reads (EN-45);
  - provider-side `wait` until a resource settles (buldoz-aws Lambda);
  - `DependencyViolation` retried on delete (05).

  The program-side escape hatch for a pair the registry lacks is retry-based,
  not sleep-based: ◆ `depends_on=[Settle(role, retry="Invalid",
  for_="PT2M")]` adds a consistency pair on one edge. It is reported as a
  registry gap (`-v`) so it gets upstreamed.
- **Rotation, static timestamps, offsets** use the plan's clock
  ([U5](#u5-the-plans-clock-timestamp-and-rotation)):
  - `bdz:Timestamp` holds the plan's `created_at`, frozen in its row.
  - `lifecycle.rotate: {every: "P90D", early: "P7D"}` works on *any* node,
    generators included. The planner plans `replace` (reason `rotation
    due`) once `rotated_at + every − early ≤ now`.
  - `time_offset` is CEL arithmetic (`timestamp + duration` is native CEL)
    or Python on known values.
- Unattended rotation needs runs. The reconciler's `resync` schedule
  ([17](../specs/m0/17-reconciler.md#triggers)) provides them, so rotation
  is no longer "only when someone applies".

**Migration.** `time_sleep` → dropped. The importer lists the edges it
covered and checks the registry for a `consistency` pair (missing: a
`Settle(...)` edge, flagged). `time_rotating` → `lifecycle.rotate` on its
consumers (or on the generator it fed), with `rotated_at` = tfstate
`rfc3339` so the schedule carries over. `time_static` → `bdz:Timestamp`
adopted with its tfstate value. `time_offset` → an expression.

## 4. local

**Offers.** Resources `local_file` and `local_sensitive_file` (`content` /
`content_base64` / `source`, `file_permission`, `directory_permission`).
Data sources `local_file`, `local_sensitive_file` and `local_command`
(2.6.0, Nov 2025). Ephemeral resource and action `local_command`, and the
function `direxists`.

**Why people use it.** To hand results to other tools: kubeconfig, Ansible
inventory, an SSH key, generated config for a next step. Also to read files
into the configuration.

**Pain points.** The docs say local resources "can sometimes violate"
Terraform's assumptions. The file is recreated "each time a configuration
is applied on a new machine where the file is not present", which is noise
in every CI run. File contents go into state (big files hit gRPC limits;
sensitive content is in clear).

**What users ask for / what breaks.**

| Issue | +N | State | Buldoz |
|---|---|---|---|
| [#28](https://github.com/hashicorp/terraform-provider-local/issues/28) gRPC message larger than max | 23 | closed | solved by design: file contents are never in state |
| [#262](https://github.com/hashicorp/terraform-provider-local/issues/262) overwrites the file, ignores `ignore_changes` | 21 | open | not needed: no file resource |
| [#373](https://github.com/hashicorp/terraform-provider-local/issues/373) ephemeral `local_file` | 20 | open | solved by design: `bdz output --raw` writes on demand and persists nothing |
| [#17](https://github.com/hashicorp/terraform-provider-local/issues/17), [#36](https://github.com/hashicorp/terraform-provider-local/issues/36) sensitive content shown / data source sensitivity | 14 / 10 | closed | solved by design: sensitive exports print `(sensitive)` unless `--reveal` (`secrets` phase) |
| [#19](https://github.com/hashicorp/terraform-provider-local/issues/19) file modes | 13 | closed 2025 | `bdz output` writes 0600 for sensitive values ◆ |
| [#63](https://github.com/hashicorp/terraform-provider-local/issues/63) a `local_exec` data source | 10 | done (`local_command`) | see external |

(The three most-voted local issues, #408, #410 and #111, are release
incidents, not features.)

**Buldoz answer.**
- **Writing files is dropped.** Synth cannot write (06 sandbox), and an apply
  that writes on one machine breaks "the plan is self-sufficient"
  ([08](../specs/m0/08-plan.md#principles)). Results leave through
  **exports** ([16](../specs/m0/16-remote-values.md)), and the CLI writes
  them where the user asks ([U9](#u9-output-files)): `bdz output kubeconfig
  --raw > kubeconfig`. This is an explicit step, never state.
- **Reading files**: plain `open()` at synth. Reads are allowed, and the
  content lands in the IR as literals, so the plan shows it and the
  semantic hash covers it. Large binary content belongs in
  [U8](#u8-content-addressed-assets).
- `local_command` → [§ 5 external](#5-external). `direxists` → `os.path`.

**Migration.** `local_file` → an export plus a line in the user's script
(the importer prints it). Data `local_file` → `open()`. Nothing to adopt.

## 5. external

**Offers.** Data source `external`. `program` is an argv (no shell),
`query` a map of strings sent as JSON on stdin; `result` is a JSON object
on stdout with **string values only**; `working_dir`. Since local 2.6,
`local_command` is the general form (any JSON, stdin, exit code).

**Why people use it.** It is the escape hatch: anything the providers lack.
Fetching a token, computing a value in a script, querying an internal API.
The docs say: "provided as an 'escape hatch' for exceptional situations".

**Pain points.** It runs on every refresh ("will re-run the program each
time the state is refreshed"), so plans are not reproducible and slow. It
runs arbitrary code wherever the plan runs: CI on a pull request runs the
PR's program. Only a map of strings comes back. Its query shows in the plan.

**What users ask for / what breaks.**

| Issue | +N | State | Buldoz |
|---|---|---|---|
| [#2](https://github.com/hashicorp/terraform-provider-external/issues/2), [#56](https://github.com/hashicorp/terraform-provider-external/issues/56) lists/arrays in query and result | 54 / 8 | refused 2025 (→ `local_command`) | solved by design: data sources return any JSON |
| [#4](https://github.com/hashicorp/terraform-provider-external/issues/4) "does not have attribute result.foo" | 25 | open | solved by design: the result is a Python value at synth; a missing key fails with the origin |
| [#13](https://github.com/hashicorp/terraform-provider-external/issues/13) invalid JSON | 11 | refused | the worker reports the program's stderr and the origin |
| [#44](https://github.com/hashicorp/terraform-provider-external/issues/44) hide sensitive query data | 11 | closed (upstream) | solved by design: a sensitive argument must be a `secret` ref; the lock keeps the ref only |
| [#5](https://github.com/hashicorp/terraform-provider-external/issues/5) external *resource* | 5 | open | U6 ◆ |
| [#457](https://github.com/hashicorp/terraform-provider-external/issues/457) ephemeral | 4 | done (local `command`) | a sensitive result must come back as a `secret` ref (15) |

**Buldoz answer: already there, and safer.** `@buldoz.data_source`
([06 § User data sources](../specs/m0/06-synth-rpc.md#user-data-sources))
runs in the engine's worker, not in synth. It has network access and the
`resolve` phase's short-lived credentials only. The value is any JSON
**pinned in the lock**; the key includes the module's source hash.
Consequences Terraform cannot offer:
- **A plan never re-runs it.** A change of value is a visible lock diff;
  `bdz lock refresh --kind data:...` re-runs it on purpose.
- **CI under `--locked` executes nothing.** A miss is `LockMiss`, so a
  pull request cannot make the planner run its code (when the lock is
  reviewed).
- ◆ **Non-Python programs:** `buldoz.command(argv, input=..., files=[...])`
  is a built-in lookup (`lookup:bdz.command.run`, [U7](#u7-engine-lookups-pinned-in-the-lock))
  that runs the argv in the worker. Its stdin/stdout follow external's JSON
  protocol, widened to any JSON. The key covers argv, input and the content
  hash of the executable and listed files, so editing the script misses the
  lock. Alternative: tell users to wrap it in a 5-line `@data_source`
  calling `subprocess` (the worker allows it). Recommendation: ship it;
  it is the migration target for `external` and `local_command`.

**Migration.** `data "external"` → a generated `@data_source` wrapper (D6: no
built-in `buldoz.command`). The first resolve writes the
lock entry.

## 6. template (archived) → `templatefile`

**Offers.** Data sources `template_file` and `template_cloudinit_config`,
and resource `template_dir`. The repository is archived. Its docs point to
the `templatefile` function, to `cloudinit_config` and to the
`hashicorp/dir/template` module. `templatefile` "can be used only with
files that already exist on disk at the beginning of a Terraform run".

**Why people use it.** User data, policies and config files with
`${var}` and `%{ for }` in separate files.

**Pain points.** The 2.0 escaping change broke templates
([#49](https://github.com/hashicorp/terraform-provider-template/issues/49),
[#53](https://github.com/hashicorp/terraform-provider-template/issues/53)).
Absolute paths ended up in state
([#19](https://github.com/hashicorp/terraform-provider-template/issues/19)).
The rendered output is unknown when any variable is, so the plan says
"known after apply" for a whole user-data blob.

**What users ask for / what breaks.**

| Issue | +N | State | Buldoz |
|---|---|---|---|
| [#4](https://github.com/hashicorp/terraform-provider-template/issues/4) let plan output rendered templates | 20 | open (archived) | solved by design: the rendered text is a literal or an `interp` in the IR; the plan shows it with only the unknown parts named |
| [#49](https://github.com/hashicorp/terraform-provider-template/issues/49)/[#53](https://github.com/hashicorp/terraform-provider-template/issues/53) breaking escape change | 13 / 11 | closed | solved by design: the renderer is versioned (`templatefile@1`) with vectors |
| [#19](https://github.com/hashicorp/terraform-provider-template/issues/19) absolute paths in state | 3 | open | solved by design: only rendered values reach the IR; origins are relative (01) |
| [#68](https://github.com/hashicorp/terraform-provider-template/issues/68)/[#10](https://github.com/hashicorp/terraform-provider-template/issues/10) `template_dir` hidden/foreign files | 5 / 3 | open | not needed: a loop over files in Python |

**Buldoz answer: a front-end function.** Python already templates
(f-strings, `str.format`, `string.Template`), and tokens turn unknown values
into `interp` ([12 § A3](../specs/m0/12-frontend.md#a3-tokens)).
`buldoz.fn.templatefile(path, **vars)` renders Terraform's template syntax
(`${expr}` over names, `%{ if }`/`%{ for }` over **known** values), so
`.tftpl` files migrate unchanged. An unknown value may appear in `${}`
(it becomes an `interp` part). A directive that inspects an unknown fails
with the origin: the [A4](../specs/m0/12-frontend.md#a4-deferred-functions-apply)
rule, with the same two ways out. ◆ How much of HCL's expression language
`${}` accepts: names, attribute and index access, and `jsonencode`/`yamlencode`
calls, but no arithmetic. Recommendation: that subset, with vectors; full
HCL is out of scope.

**Migration.** `data "template_file"` / `templatefile()` →
`buldoz.fn.templatefile`, same file. `template_dir` → a loop.
`template_cloudinit_config` → § 10.

## 7. tls

**Offers.** Resources `tls_private_key` (RSA / ECDSA / ED25519; PEM,
PKCS#8, OpenSSH, fingerprints), `tls_self_signed_cert`,
`tls_locally_signed_cert` and `tls_cert_request` (`validity_period_hours`,
`early_renewal_hours`, `ready_for_renewal`, `is_ca_certificate`,
`allowed_uses`). Data sources `tls_certificate` (`url` or `content`,
`verify_chain`) and `tls_public_key`. Ephemeral `tls_private_key` (4.1.0)
and `tls_public_key` (4.2.0). Write-only `*_private_key_pem_wo` with
`_wo_version` (4.4.0, Aug 2026). Provider-level `proxy`.

**Why people use it.**
- Bootstrap keys and certificates: SSH key pairs for instances, an internal
  CA, mTLS between services, Kubernetes/etcd certificates, test
  environments.
- `tls_certificate` reads the chain of a remote endpoint, mostly to get the
  thumbprint of an IAM OIDC provider.

**Pain points.** The docs say the key is "stored *unencrypted* in your
Terraform state file. **Use of this resource for production deployments is
*not* recommended**", and call it "intended for easily bootstrapping
throwaway development environments". Renewal works like rotation: the cert
is treated as deleted inside the early-renewal window, so it is reissued
only when someone applies. Terraform's state could not be encrypted
([terraform#9556](https://github.com/hashicorp/terraform/issues/9556), +166,
refused) and held secrets in clear
([terraform#516](https://github.com/hashicorp/terraform/issues/516), +534).

**What users ask for / what breaks.**

| Issue | +N | State | Buldoz |
|---|---|---|---|
| [#44](https://github.com/hashicorp/terraform-provider-tls/issues/44) import `tls_private_key` | 56 | open | solved by design: adopt from a secret ref (§ Migration) |
| [#52](https://github.com/hashicorp/terraform-provider-tls/issues/52) data source for a remote cert chain | 52 | done (`tls_certificate`) | kept as `lookup:bdz.tls.certificate` |
| [#205](https://github.com/hashicorp/terraform-provider-tls/issues/205) (+ [#36](https://github.com/hashicorp/terraform-provider-tls/issues/36), [#29](https://github.com/hashicorp/terraform-provider-tls/issues/29)) PKCS#12 | 48 (+51, +51) | open | planned: `pkcs12` output (sealed), password from a `secret` ref |
| [#26](https://github.com/hashicorp/terraform-provider-tls/issues/26) Ed25519 | 38 | done | planned (in the first algorithm set) |
| [#79](https://github.com/hashicorp/terraform-provider-tls/issues/79) consistent id across plans | 35 | closed | solved by design: pids are derived (store, stack, address, generation) |
| [#96](https://github.com/hashicorp/terraform-provider-tls/issues/96) HTTP proxy for `tls_certificate` | 34 | done | solved by design: the worker gets the proxy and CA variables (06) |
| [#645](https://github.com/hashicorp/terraform-provider-tls/issues/645) write-only attribute support | 31 | done (4.4.0) | solved by design: generated secrets are sealed or sunk; given keys are HMAC + ref (15) |
| [#20](https://github.com/hashicorp/terraform-provider-tls/issues/20) CRLs | 26 | open | out of scope (a real CA: ACM PCA, Vault) |
| [#735](https://github.com/hashicorp/terraform-provider-tls/issues/735) `max_path_length = -1` forces replacement | 26 | closed | covered by UT-08's no-op plan check |

**Buldoz answer.**
- **Generators** ([U3](#u3-generated-secrets)): `bdz:PrivateKey`,
  `bdz:CertRequest`, `bdz:SelfSignedCert` and `bdz:LocallySignedCert` run in
  the engine's local backend at apply.
  - Private material (PEM, PKCS#8, OpenSSH private, PKCS#12) is an `enc`
    field or goes to a sink (SSM SecureString, Secrets Manager).
  - Public material (public key, OpenSSH public, fingerprints, certificate
    PEM, `not_after`) is plain, readable by dependents, and known after the
    first apply.
  - A cert signed with a CA key reads the key through the row (same stack,
    `secrets` phase) or a `secret` ref, so no private key travels in the IR.
- **Renewal** = `lifecycle.rotate` driven by the certificate's own
  `not_after`: `rotate: {before_expiry: "P30D"}` (◆ one `rotate` shape with
  `every` or `before_expiry`). It is a visible planned replace with reason
  `certificate expires 2027-03-01`, done by the reconciler's resync when
  enrolled. `ready_for_renewal` becomes plan output, not an attribute.
- **Prefer the cloud's key custody.** Where a cloud can generate and keep
  the key, the program should use that type instead (KMS asymmetric keys,
  ACM, EC2 key pairs). The front-end's hint on `bdz:PrivateKey` says so
  ([12 § A7](../specs/m0/12-frontend.md#a7-errors)-style). Generators are
  for the rest.
- **`tls_certificate` → `lookup:bdz.tls.certificate(url)`**
  ([U7](#u7-engine-lookups-pinned-in-the-lock)): the chain is fetched in the
  worker and pinned in the lock. The `content=` form is a front-end function
  (`buldoz.fn.x509(pem)`) on known values. `tls_public_key` →
  `buldoz.fn.public_key(pem)` on a known (non-secret) PEM, or the generator's
  public outputs.
- Dropped: ECDSA P-224 as the default (Buldoz's default: ED25519, ◆), and
  ephemeral variants (generators already persist nothing in clear; a
  *never-persisted* key is unusable for later plans anyway).

**Migration.** Each `tls_*` resource maps to its `bdz:` generator with
`import_=` of a secret ref. The importer writes the tfstate private key to
the sink (or adopts it into an `enc` field). Public attributes and
`not_after` are copied, so no certificate is reissued at migration. ◆ It
warns that the key lived in clear state.

## 8. archive

**Offers.** Data source and resource `archive_file`: `type` zip (tar.gz
since 2.6.0), `source_dir`/`source_file`/`source_content`/`source{}`,
glob `excludes` (2.5.0), `exclude_symlink_directories`, `output_file_mode`,
and outputs `output_base64sha256`/`output_md5`/`output_sha*`/`output_size`.
The resource's deprecation was reversed in 2.7.0.

**Why people use it.** To zip Lambda/Cloud Functions code and similar
bundles, then feed `source_code_hash` so the function redeploys when the
code changes.

**Pain points.**
- The data source builds the archive **during plan**: "you must persist
  the archive through to the terraform apply". It fails in CI pipelines that
  apply in a separate job.
- The resource zips during plan anyway and ignores `depends_on`
  ([#78](https://github.com/hashicorp/terraform-provider-archive/issues/78)).
- Hashes vary across OSs: file modes, timestamps and line endings make
  every developer's plan show a code change
  ([#34](https://github.com/hashicorp/terraform-provider-archive/issues/34),
  [#48](https://github.com/hashicorp/terraform-provider-archive/issues/48)).
  `output_file_mode` exists so modes "will not vary".
- No build step: people chain `null_resource` + `local-exec` to run `pip
  install`/`go build` first.

**What users ask for / what breaks.**

| Issue | +N | State | Buldoz |
|---|---|---|---|
| [#62](https://github.com/hashicorp/terraform-provider-archive/issues/62) glob excludes | 95 | done (2.5.0) | planned: gitignore-style `exclude` |
| [#6](https://github.com/hashicorp/terraform-provider-archive/issues/6) symlinks | 94 | closed | planned: explicit policy, symlinks inside the root followed, outside refused ◆ |
| [#39](https://github.com/hashicorp/terraform-provider-archive/issues/39) archive not generated during apply | 82 | closed | solved by design: the archive is a plan output pinned by hash, and apply finds it by that hash |
| [#34](https://github.com/hashicorp/terraform-provider-archive/issues/34) different results on different OSs | 57 | closed, still reported ([#48](https://github.com/hashicorp/terraform-provider-archive/issues/48)) | solved by design: the identity is the source manifest hash (paths, exec bit, content), not the zip bytes |
| [#1](https://github.com/hashicorp/terraform-provider-archive/issues/1)/[#37](https://github.com/hashicorp/terraform-provider-archive/issues/37) several files and directories | 33 / 29 | open | planned: `asset.bundle({dest: src, ...})` |
| [#78](https://github.com/hashicorp/terraform-provider-archive/issues/78) zips during plan, ignores `depends_on` | 26 | open | solved by design: an asset depends on files, never on resources; build outputs come from a step before synth |
| [#161](https://github.com/hashicorp/terraform-provider-archive/issues/161) not re-created on content change | 13 | open | solved by design: content is the key |
| [#10](https://github.com/hashicorp/terraform-provider-archive/issues/10) changes file permissions | 12 | closed | solved by design: modes are normalized to 0644/0755 |

**Buldoz answer: content-addressed assets** ([U8](#u8-content-addressed-assets)),
the engine side of buldoz-aws `m2-lambda.md` ◆1.
- The front-end reads the files at synth (allowed) and emits `{"$t":
  "asset", "kind": "zip", "source_hash": ...}`, where `source_hash` is
  computed over a **canonical manifest**. The plan shows a code change only
  when content changes, on every OS.
- The planner builds the archive deterministically and pins its hash.
- The apply uploads it to the provider's asset store under
  `assets/<source_hash>.zip` (skipped when present) and resolves the value
  to the provider's form (`{S3Bucket, S3Key}`). With a plan-time hash the
  provider can compare `CodeSha256`, so code drift becomes visible
  (buldoz-aws ◆2).
- **Building stays outside.** Synth runs no subprocess, so `pip install` or
  `go build` run before `bdz plan` (Makefile, CI step), and the asset
  points at their output directory. ◆ A declared build step (`[build]` in
  `buldoz.toml`, run by the CLI before synth, outputs content-addressed) is
  possible later; not proposed now.

**Migration.** `archive_file` + `source_code_hash` → `asset.dir(...)`. The
first apply redeploys the code once: the archive bytes differ from
Terraform's zip even when the content is identical. This is harmless, and
the plan says why. ◆ Or skip it when the observed `CodeSha256` equals
Terraform's `output_base64sha256` recorded at import.

## 9. http

**Offers.** Data source `http`: `url`, `method` (GET/HEAD/POST, POST "only
intended for read-only URLs"), `request_headers`, `request_body`,
`request_timeout_ms`, CA and mTLS client certificates (3.5.0), `insecure`,
and a `retry{}` block. Outputs `response_body`, `response_body_base64`,
`response_headers` and `status_code`.

**Why people use it.** To fetch "my IP" for a security group, GitHub/cloud
IP ranges, a JSON or YAML document (policy, manifest), or OIDC discovery.
The docs warn: "Data retrieved from servers not under your control should
be treated as untrustworthy".

**Pain points.** It is read on every plan, so plans are not reproducible:
the same commit plans differently tomorrow, and a flaky endpoint fails the
plan. Users ask for caching
([#208](https://github.com/hashicorp/terraform-provider-http/issues/208),
[#450](https://github.com/hashicorp/terraform-provider-http/issues/450)).
Headers carrying tokens show in plan and state.

**What users ask for / what breaks.**

| Issue | +N | State | Buldoz |
|---|---|---|---|
| [#300](https://github.com/hashicorp/terraform-provider-http/issues/300), [#10](https://github.com/hashicorp/terraform-provider-http/issues/10), [#241](https://github.com/hashicorp/terraform-provider-http/issues/241) an HTTP *resource* (POST/PUT) | 34 / 13 / 9 | open / open / **refused by design**: "limited to operations that do not perform any mutation" | out of scope as a lookup; U6 ◆ or a provider type |
| [#11](https://github.com/hashicorp/terraform-provider-http/issues/11) remote archive types | 17 | closed | binary bodies as `body_base64` within the size cap |
| [#49](https://github.com/hashicorp/terraform-provider-http/issues/49) timeout and retry | 14 | done | planned: the worker retries transient failures (05 taxonomy) |
| [#170](https://github.com/hashicorp/terraform-provider-http/issues/170) don't follow redirects | 13 | open | planned: `follow_redirects` argument (in the key) |
| [#34](https://github.com/hashicorp/terraform-provider-http/issues/34) sensitive headers | 12 | open | solved by design: a header value may be a `secret` ref, resolved in the worker; the lock key holds the ref |
| [#508](https://github.com/hashicorp/terraform-provider-http/issues/508) ephemeral | 9 | open | sensitive responses refused (15): use a secret store |
| [#208](https://github.com/hashicorp/terraform-provider-http/issues/208), [#450](https://github.com/hashicorp/terraform-provider-http/issues/450) caching | n/a | open | solved by design: the lock *is* the cache, refreshed explicitly |

**Buldoz answer: a built-in lookup pinned in the lock**
([U7](#u7-engine-lookups-pinned-in-the-lock)).
`buldoz.http.get(url, headers=..., method="GET", accept_status=[200])`
becomes `lookup:bdz.http.get`, run in the worker with the proxy/CA
environment and no cloud credentials.
- The lock value is `{status, headers (allowlisted), body | body_base64,
  sha256}` with a size cap (◆ 1 MiB).
- A plan never fetches it again. `bdz lock refresh --kind
  lookup:bdz.http.get` re-fetches, and the lock diff is the review.
- POST is allowed only for read-only APIs, as in Terraform (method and body
  in the key).
- "My IP" pinned in the lock is the honest semantics: a changed IP is a
  visible diff, not a silent plan-to-plan change.

**Migration.** `data "http"` → `buldoz.http.get(...)`. The first resolve
writes the lock; under `--locked` the import must run `bdz lock refresh`
once.

## 10. cloudinit

**Offers.** Data source `cloudinit_config` (the resource is deprecated):
`gzip` (default true), `base64_encode` (default true, required with gzip),
`boundary` (default `MIMEBOUNDARY`), and `part{content, content_type,
filename, merge_type}`. Outputs `rendered` and a CRC-32 `id`. The docs say:
"not a generalized utility for producing multi-part MIME messages".

**Why people use it.** EC2/VM user data made of several parts (a cloud-config
plus scripts), compressed to fit the 16 KB limit.

**Pain points.** It is unknown at plan when any part is, so the plan shows a
blob "known after apply". Gzip bytes depend on the implementation. Changing
user data can stop or replace instances.

**What users ask for / what breaks.**

| Issue | +N | State | Buldoz |
|---|---|---|---|
| [#102](https://github.com/hashicorp/terraform-provider-cloudinit/issues/102) 2.3.0 broken | 14 | closed | solved by design: the renderer is versioned (`cloudinit@1`) with vectors |
| [#11](https://github.com/hashicorp/terraform-provider-cloudinit/issues/11) sensitive variables in content | 5 | closed | solved by design: sensitivity propagates through `interp`; the plan holds an HMAC |
| [#257](https://github.com/hashicorp/terraform-provider-cloudinit/issues/257) `#cloud-init` as the very first line | 2 | open | planned: header option, in the vectors |
| [#396](https://github.com/hashicorp/terraform-provider-cloudinit/issues/396) ephemeral | 2 | open | sensitive parts are HMAC'd, not stored |
| [#254](https://github.com/hashicorp/terraform-provider-cloudinit/issues/254) `templatefile` in a part causes spurious changes | 1 | open | solved by design: rendered at synth, a literal |

> **12-19, [D5](#decided-antoine-2026-12-19):** cloudinit is **not** a built-in
> function: it becomes a separate opt-in function provider (or the language's
> own MIME library). The design below still holds for that provider.

**Buldoz answer: a deterministic front-end function**
([U1](#u1-deterministic-function-library)):
`buldoz.fn.cloudinit(parts=[...], gzip=False, base64=True,
boundary="MIMEBOUNDARY")` builds the same MIME document as
hashicorp/cloudinit (byte-compatible vectors). Parts may carry unknown
values (tokens → `interp`), and then gzip is refused: no `interp` survives
compression.
- ◆ The default is `gzip=False`, unlike Terraform. Compression bytes differ
  between zlib implementations, so a Python upgrade could change user data.
  Gzip is opt-in, and the front-end raises it when the text exceeds the
  target property's size limit.
- ◆ A `gzip_base64@1` normalizer equates two values whose decompressed
  bytes are equal. This relaxes 11's "provider treats as identical" rule:
  EC2 stores different bytes, cloud-init sees the same document. It is
  needed for migration (below) and zlib upgrades.

**Migration.** `cloudinit_config` → `buldoz.fn.cloudinit(...)` with the
same parts. With `gzip = true`, the first plan would show a user-data change
unless the ◆ normalizer is accepted; without it, the importer pins
Terraform's `rendered` string as a literal (and says so).

---

## Cross-cutting: the primitives these answers need

Eight primitives plus one optional (U6). Each says where it lives and how it
fits the IR, state, plan and lock.

### U1. Deterministic function library

> **Superseded by [D5](#decided-antoine-2026-12-19)** (12-19): functions come
> from providers, with a small built-in `buldoz` functions provider; cloudinit
> is not part of it. **Designed (12-21):**
> [specs/m0/20-provider-functions.md](../specs/m0/20-provider-functions.md)
> (it also drops this table's CEL-extension column: the `fn` node is the
> late-binding vehicle). The table below is the original proposal.

`buldoz.fn.*` in the front-end, plus a small versioned CEL extension in the
engine.

| Function | Front-end (known values) | Engine CEL (unknown values, late-bound at apply, [08 § Unknowns](../specs/m0/08-plan.md#unknowns)) |
|---|---|---|
| `sha256` / `sha1` / `md5` (hex, base64) | ✓ | ✓ `bdz.sha256(bytes)`… |
| `base64.encode` / `decode` | ✓ | ✓ (cel-go's `encoders` extension names) |
| timestamps, durations, `rfc3339_parse` | Python `datetime` | native CEL `timestamp`/`duration` |
| `templatefile@1` | ✓ (unknowns → `interp`) | none (directives need known values) |
| `cloudinit@1` | ✓ (unknowns → `interp`, no gzip) | none |
| `x509`, `public_key` (parse PEM) | ✓ | none |

- **IR**: no change (literals, `interp`, `cel`). **Engine**: the CEL
  environment becomes std + `strings` + `encoders` + `bdz` hashes. The Rust
  engine reproduces it from shared vectors
  (`conformance/fixtures/functions/`).
- **Rule**: no compression and no randomness in either library: their
  output bytes are implementation-dependent.
- Front-end renderers are versioned (`@1`); a behaviour change is `@2`,
  opted into.

### U2. Derived unique values

```json
{ "$t": "unique", "name": "db/suffix", "format": "hex", "bytes": 4,
  "keepers": "sha256:…", "pinned": { "value": "a1b2c3d4", "keepers": "sha256:…" } }
```

- **Resolution** (engine, at plan, `buldoz_engine.unique`):
  `h = sha256(JCS(["unique@1", store_id, stack, name, keepers_digest]))`,
  formatted as `hex`, `b64url`, `int` in a range (rejection sampling over
  successive hash blocks), `uuid` (v8 from `h`), `pet` (versioned word
  list) or `shuffle` (Fisher-Yates driven by `h`). `keepers_digest` = digest
  of the resolved keepers (HMAC for sensitive ones). Keepers that are
  unknown at plan make the value an unknown with `certain: true`.
- **Known at plan**, like an autoname. `apply()` gets it through the `known`
  RPC (recorded in `known_reads`).
- **No state, no row.** `rebuild` has nothing to restore, and engine
  upgrades cannot change a value (the version is in the derivation).
- `name` is address-like and component-prefixed (12 § A2). A refactor that
  renames it passes `seed_name="old/name"`. `pinned` holds the value an
  import adopted, used while the keepers digest matches.
- ◆ **Public derivation (like autonames) vs keyed.** Public: anyone who
  knows the store id (it is in tags) can predict the value. That is fine
  for names, which is what non-secret random is used for. Keyed (HMAC under
  the store key): unpredictable, but plans need the `secrets` phase, and
  under `--no-secrets` every name built from it is unknown.
  Recommendation: public, documented "unique, not secret"; anything that
  must be unguessable is a U3 generator.
- **Contract change**: ir.schema.json (new tag), plan values (resolved like
  `autoname`), `known` RPC, vectors `conformance/fixtures/unique/`.

### U3. Generated secrets

Built-in types of the `bdz` local backend (U4): `bdz:Password`, `bdz:Bytes`,
`bdz:PrivateKey`, `bdz:CertRequest`, `bdz:SelfSignedCert`,
`bdz:LocallySignedCert`. Front-end: `buldoz.gen.Password`,
`buldoz.tls.PrivateKey`, … (◆ names).

- **Apply**: the engine's CSPRNG (or key generation) runs in the executor.
  Sensitive outputs are stored as the 15 **generated** class: an `enc`
  field (with its HMAC), or through a declared **sink** (`sinks=`,
  `put_secret` before the row write, 15 § Sinks), with the row keeping
  HMAC + ref. Non-sensitive outputs (public key, cert PEM, `not_after`,
  fingerprints) are plain attributes.
- **Plan**: on create, outputs are `unknown` (`certain: true`). Afterwards
  dependents see the row's HMAC, so plans stay no-op. A secret change
  between plan and apply stops dependents as for any secret (08).
- **Dependents** read it like a given secret: same stack by ref (resolved
  with the `secrets` phase), other stacks through 16, or anyone through the
  sink.
- **Adopt**: `import_=secret_ref(...)` reads an existing value instead of
  generating (migration, bring-your-own key).
- **Rebuild**: rows are `state_only` (02), except ◆ **sink-backed rows**,
  which a new rebuild path re-derives from the sink object's markers
  (`secret_meta`: pid, generation). The sink is a cloud object with our
  tags, so "state rebuildable from the cloud" holds for secrets kept there.
  Recommendation: a sink by default when the program has a backend serving
  `sink_schemes`; the plan warns on unsunk generators in shared stores.
- Rejected alternative: deriving secrets from a per-stack key (HKDF, no
  storage). Key loss or rotation would change every password at once, and
  the key itself lives only in `meta`.

### U4. The `bdz` local backend

- A backend kind served **inside the engine** (no provider process; the
  Rust engine implements it natively). It has its own registry bundle `bdz`,
  shipped with the engine, pinned in the IR's `registries` and embedded in
  plans like any other ([11](../specs/m0/11-registry-format.md)).
- The front-end adds the backend `bdz` (`{"kind":"bdz","config":{}}`) when a
  `bdz:` type is used.
- **Operations**: `apply` create/delete (no cloud call); `observe` returns
  the row (local values cannot drift), plus the sink's `secret_meta` for
  sink-backed rows (a deleted parameter is drift, so the next plan
  regenerates or re-puts ◆). Lookups (U7) go through its `lookup` op.
  Identity: `assigned: derived` from (store, stack, address, generation).
- **Credentials**: none of its own. Sink writes go through the backend
  owning the URI (`apply` phase); lookups use the worker's environment.
- Write protocol, journal, recover, moves (`enc` fields re-encrypted under
  the destination key, 15 § Keys), protect and `retain_on_delete`
  (meaningless, refused ◆) all work unchanged: the planner and executor see
  one more kind.

### U5. The plan's clock: timestamp and rotation

- The planner takes **`now`** as an explicit input: the artifact's
  `created_at`, already in the plan. 08's "pure function of IR, rows,
  observations, registries" gains "and `now`". Synth never sees it.
- `bdz:Timestamp` (value = `now` at create, frozen in the row, known at
  plan).
- `lifecycle.rotate: {every: P90D, early?: P7D}` or
  `{before_expiry: P30D}` (certs: read from the row's `not_after`). The row
  gains `rotated_at` (= `applied_at` of the create). When due, the planner
  plans `replace` with reason `rotation due` (or `certificate expires …`).
  `generation` increments, autonames and `unique` keepers built on it move,
  and dependents' `replace_on` see the change in the same plan.
- A plan applied late does what it says (08 principle 1). It never rotates
  "more" at apply, and the next plan decides again.
- `protect` + rotation due → `plan.protected`, as for any replace.
- Test hook: `BULDOZ_NOW` (test-only, like `BULDOZ_FAULT`) fixes the clock.

### U6. Command ◆

> **12-19:** back as `bdz.Command`, a ready-made project provider in the SDK
> ([D3 amended](#decided-antoine-2026-12-19)).

Only if provisioners are wanted. `bdz:Command(create=[argv], update=[argv]?,
delete=[argv]?, env={k: value | secret ref}, triggers via replace_on)`:
- Runs in the worker at apply, with no cloud credentials unless ◆ a phase
  is granted in `buldoz.toml`. The argv is shown in the plan and covered by
  its hash.
- stdout parsed as JSON → plain outputs (sensitive ones refused).
- The delete argv is kept in the row and runs when the node leaves the IR.
- Journaled like any action. A crash mid-command leaves the row `creating`;
  `recover` cannot know whether it ran, so it reports it and never re-runs.

This is the only primitive that breaks "every effect is diffed". Hence ◆:
ship last, or never.

### U7. Engine lookups pinned in the lock

`lookup:bdz.http.get`, `lookup:bdz.tls.certificate`, ◆
`lookup:bdz.command.run`. They join user `data:` entries
([06 § Lock file](../specs/m0/06-synth-rpc.md#lock-file)):
- they run in the worker (network, proxy/CA environment, no cloud
  credentials);
- the key is `[kind, null, args, null]`, and `args` holds `secret` refs,
  never values (the worker resolves them; 15);
- a size cap; sensitive results refused;
- resolve mode fetches on a miss, strict mode fails with `LockMiss`
  **without fetching or executing**;
- `bdz lock refresh --kind` re-resolves.

The lock schema's `kind` pattern already accepts `lookup:bdz.http.get`.

### U8. Content-addressed assets

```json
{ "$t": "asset", "kind": "zip", "source_hash": "sha256:…", "path": "src/",
  "exclude": ["**/__pycache__"], "symlinks": "follow_inside" }
```

- **Canonical manifest** (front-end at synth, engine re-checks at plan):
  sorted `(relative path, exec bit, sha256(content))` entries. Directories
  and other metadata are ignored, and symlinks follow the stated policy.
  `source_hash = sha256(JCS(manifest))`. mtime, umask, OS and checkout path
  play no part.
- **Archive** (planner): entries sorted, timestamps 1980-01-01, modes
  0644/0755, no extra fields, written to `.buldoz/assets/<source_hash>.zip`.
  The plan records `{source_hash, archive_sha256, size}` in a new `assets`
  section. ◆ Compression: deflate at a fixed level (archive bytes may differ
  between engines, which is harmless since identity is `source_hash`) or
  stored (byte-identical everywhere, bigger).
- **Apply**: needs the archive (the CI artifact next to the plan file) or
  finds `assets/<source_hash>.zip` already at the destination. Otherwise it
  refuses before any action. Upload goes through a ◆ backend capability
  `put_asset(source_hash, bytes) → value` (AWS: S3 key in a per-stack or
  per-store bucket, buldoz-aws ◆1, with its GC open question).
- **State**: `applied_inputs` hold the asset value (hashes), never bytes.
  **Lock**: unaffected.

### U9. Output files

`bdz output NAME --raw` prints one export's value unquoted, a string as-is
(`--reveal` for sensitive ones, `secrets` phase). ◆ Optionally `[outputs]
files = {kubeconfig = "out/kubeconfig"}` in `buldoz.toml`, written by
`bdz apply`/`bdz output --write` with mode 0600 for sensitive values. It is
never state and never a resource.

### How each fits

| Primitive | IR | State | Plan | Lock | Spec to amend |
|---|---|---|---|---|---|
| U1 functions | none (literals, `interp`, `cel`) | none | late-bound `cel` | none | 11 (CEL env), 12 (B3/B7) |
| U2 unique | new tag `unique` | none | resolved values | none | 01, 06 (`known`), 08, 12 |
| U3 generators | `bdz:` nodes, `sinks`, `import_` | `enc` / sink HMAC rows | unknown on create, HMAC after | none | 02 (sink-backed rebuild), 03, 15 |
| U4 local backend | backend `bdz` | ordinary rows | `bdz` registry entries embedded | `registries.bdz` | 05 (built-in backend), 11 |
| U5 clock | `lifecycle.rotate` | `rotated_at` | `now` input, `rotation due` reason | none | 01, 03, 08 |
| U6 command ◆ | `bdz:Command` nodes | row (+ delete argv) | argv in actions | none | 05, 08 |
| U7 lookups | literals | none | none | new `lookup:bdz.*` kinds | 06 |
| U8 assets | new tag `asset` | asset value | `assets` section | none | 01, 05 (`put_asset`), 08, plan.schema |
| U9 outputs | none | none | none | none | 13 |

## Migration from Terraform state, in one table

Buldoz has no Terraform state importer yet. ◆ `bdz import terraform
<tfstate|dir>` deserves its own design, of which this table is the utility
slice. Rule: **adopt existing values, never regenerate**, and never print a
secret read from tfstate.

| Terraform | Becomes | Existing value |
|---|---|---|
| `random_id`/`pet`/`integer`/`shuffle`/`uuid`/`string` (name) | `buldoz.unique.*` | `pinned` = result + keepers |
| `random_password`/`string` (secret)/`bytes` | `bdz:Password`/`bdz:Bytes` | written to the sink or `enc`; `import_=` ref |
| `null_resource`/`terraform_data` | consumers' `replace_on` | `replace_on_hashes` seeded, so no replace |
| `time_sleep` | nothing (registry pair or `Settle`) | none |
| `time_static`/`time_rotating`/`time_offset` | `bdz:Timestamp` / `lifecycle.rotate` / expression | timestamp / `rotated_at` = `rfc3339` |
| `local_file` | export + `bdz output --raw` | none |
| data `local_file` | `open()` | none |
| data `external` | a front-end `@data_source` (D6) | lock written at first resolve |
| `template_file`, `templatefile()` | `buldoz.fn.templatefile` | none |
| `tls_*` | `bdz:` generators | private parts to sink/`enc`; public parts and `not_after` copied |
| data `tls_certificate` | `lookup:bdz.tls.certificate` | lock |
| `archive_file` | `asset.dir` | one redeploy, or ◆ skipped on `CodeSha256` match |
| data `http` | `buldoz.http.get` | lock |
| `cloudinit_config` | `buldoz.fn.cloudinit` | ◆ normalizer, or pinned `rendered` |

Until the importer exists: run the hashicorp providers in plain-provider
mode (`tfrandom`, `tftls`, `tftime` in `[providers]`). Secrets are already
sealed there.

## Conformance tests to add (proposed ids, not in 07 yet)

| Id | Test |
|---|---|
| UT-01 | `unique@1` vectors (`hex`, `b64url`, `int`, `uuid`, `pet`, `shuffle`) from `conformance/fixtures/unique/vectors.json`; same IR → same values on SQLite and S3. |
| UT-02 | A `unique` value is concrete in the plan; `apply()` on it runs for real (`known_reads`); no `unknown` entry. |
| UT-03 | Changing a keeper changes the value and plans the consumer's update/replace; unchanged keepers keep it across runs and after `state rebuild`; an unknown keeper makes it a `certain` unknown. |
| UT-04 | `pinned`: used while the keepers digest matches; a keeper change switches to the derived value. |
| UT-05 | `bdz:Password` create: the row holds `enc` + HMAC; no plaintext in store, journal, plan file, logs or `--json` events (SC scan); second plan no-op; a dependent receives the value at apply. |
| UT-06 | Generator with a sink: `put_secret` before the row write; `BULDOZ_FAULT` crash in between → recover per 15 (`tainted` or kept); ◆ `state rebuild` restores the row from the sink's markers. |
| UT-07 | `import_=secret_ref(...)`: nothing generated, stored HMAC equals the ref's value's HMAC. |
| UT-08 | `bdz:PrivateKey` + `bdz:SelfSignedCert`: public attributes plain and stable across plans (no-op), private ones `(sensitive)` in `state show`, revealed only with `--reveal`; a move re-encrypts under the destination key. |
| UT-09 | `lifecycle.rotate` with `BULDOZ_NOW`: before due no-op; due → `replace` reason `rotation due`, `generation` + 1, a dependent with `replace_on` replaced in the same plan; `early` window; `before_expiry` from `not_after`; protected → `plan.protected`; a late apply does only what the plan says. |
| UT-10 | `bdz:Timestamp` equals the plan's `created_at`, is concrete in the plan, unchanged by later plans, renewed by `replace_on`. |
| UT-11 | `lookup:bdz.http.get` against a local test server: resolve mode fetches once and writes the entry; a second plan makes no request; strict mode miss → `LockMiss` with zero requests; size cap; a `secret` header: the ref is in the key, no value in the lock. |
| UT-12 | ◆ `lookup:bdz.command.run`: runs in the worker, not synth; editing the script misses the lock; strict mode never executes (marker file absent). |
| UT-13 | Function vectors (`conformance/fixtures/functions/`): `bdz.sha256`/`base64` give the same result at synth (known input) and at apply (late-bound `cel` over an input created in the plan). |
| UT-14 | `templatefile@1`: an unknown in `${}` becomes an `interp` part; a directive over an unknown fails with the origin; the rendered text shows in the plan. |
| UT-15 | `cloudinit@1`: byte-identical to hashicorp/cloudinit for the vectors (gzip off); gzip over an unknown part refused; ◆ `gzip_base64@1` equates two compressions of one document. |
| UT-16 | Assets: `source_hash` invariant under mtime, file order, umask and checkout path, changed by content and by the exec bit; the archive is byte-identical across runs; content change → diff on the asset value only; upload skipped when the key exists; apply without archive or key → refused before any action. |
| UT-17 | `replace_on` with a sensitive value: replaces on change; the plan and the row hold only its digest. |
| UT-18 | Sandbox hints: `open(..., "w")` names `bdz output`; `subprocess` names data sources and `buldoz.command`. |

## Build order

Each step is usable on its own; none blocks the M6/M7 work.

| # | Step | Repos | Closes |
|---|---|---|---|
| 1 | U1: `buldoz.fn` (hashes, base64, `templatefile@1`, `cloudinit@1`, `x509`) + CEL `encoders` and `bdz` hashes in the engine's environment | buldoz-python, buldoz | UT-13…15 |
| 2 | U2: `unique` tag, resolve at plan, `known` answers, vectors | buldoz, buldoz-python | UT-01…04 |
| 3 | U4 + U3 (secrets): `bdz` backend and bundle, `bdz:Password`/`bdz:Bytes`, sinks, `import_` from a ref | buldoz, buldoz-python | UT-05…07, UT-17 |
| 4 | U5: `now` input, `bdz:Timestamp`, `lifecycle.rotate`, `BULDOZ_NOW` | buldoz | UT-09, UT-10 |
| 5 | U3 (tls): key and certificate generators, `before_expiry` | buldoz | UT-08 |
| 6 | U7: `bdz.http.get`, `bdz.tls.certificate` (◆ `bdz.command.run`) | buldoz, buldoz-python | UT-11, UT-12, UT-18 |
| 7 | U8 + U9: assets (manifest, archive, plan `assets`, `put_asset`), `bdz output --raw` | buldoz, buldoz-python, buldoz-aws | UT-16 |
| 8 | ◆ U6 `bdz:Command`, if accepted | buldoz | (its own tests) |
| 9 | ◆ `bdz import terraform`, utility slice per the migration table | buldoz | (its own design: [tf-import.md](tf-import.md)) |

## Decided (Antoine, 2026-12-19)

- **D1 (was ◆1):** derived `unique` values are **public**, derived like
  autonames from (store, stack, address); nothing secret is ever derived.
- **D2 (was ◆2):** generated secrets live **encrypted in state** by default
  (sealed like other secret paths, 03); writing them to a secret store (sink)
  is opt-in per resource. The sink-backed rebuild path is only needed for
  resources that opt in.
- **D3 (was ◆3):** **no `bdz:Command`** (U6 dropped). The answer to
  provisioners and `null_resource` + `local-exec` is **project providers**:
  the provider SDK in a scripting language (Python now, TypeScript later)
  lets users write their own resource type next to their program, run by the
  engine like a provider (create/read/update/delete, diffable, journaled),
  instead of untracked commands. This reverses spec 12's "dynamic providers:
  not supported" (§ B9, FE-18) and needs its own design (worker lifecycle,
  sandbox, how the IR names a project provider type, rebuild/ownership).
  **Designed (12-21):** [specs/m0/19-project-providers.md](../specs/m0/19-project-providers.md).
- **D4 (was ◆7):** templates follow Pulumi. After looking at Pulumi: Pulumi
  ships no `templatefile` in its SDKs; programs use the language's own
  templating (f-strings, `string.Template`, Jinja2 in Python; template literals
  in TypeScript) with `Output` interpolation. Full HCL compatibility exists
  only in `pulumi-std` (`std.templatefile`), used by `pulumi convert` for
  migrated code. Buldoz would do the same: native templating by default
  (Buldoz's f-string tokens already carry unknowns through), and
  `buldoz.fn.templatefile@1` with full Terraform syntax as a migration aid.
  Agreed by Antoine.
- **D3 amended (Antoine, 12-19): `bdz.Command` ships as a ready-made project
  provider** in the provider SDK, not as an engine feature: one mechanism
  (D3's project providers) with the familiar entry point (Pulumi's
  `command.local.Command`, Terraform's `null_resource` + `local-exec`).
  - Inputs `create=`, `update=`, `delete=` (commands or Python/TS callables),
    `triggers=` (any change → replace), `environment=`, `dir=`; outputs
    `stdout` / `stderr`, hashed in state, sensitive on request.
  - The plan says what it is: **not observable** (no read, no drift, no
    rebuild from the cloud); created once, run again only when its inputs or
    triggers change.
  - It runs in the project-provider worker, the only place allowed to spawn
    processes; the synth sandbox stays strict. The lock pins the command text
    and the provider's code fingerprint, as for any project provider.
  - Its docs point to the next step: a script that manages something with
    state becomes a custom provider with a real read.
  - It is the first built-in example of the project-provider design (U6 comes
    back in that form).
  - **Built (PP4, 12-21):** [19 § bdz.Command](../specs/m0/19-project-providers.md#bdzcommand-the-first-built-in).
- **D5 (Antoine, 12-19): functions come from providers; a small built-in
  `buldoz` functions provider, behind a strict line.** Supersedes U1's
  per-SDK `buldoz.fn.*` library.
  - **Contract:** a provider declares **pure** functions in its schema (name,
    typed parameters, return type), as Terraform providers do since 1.8
    (`GetFunctions` / `CallFunction`; so Terraform providers' functions, e.g.
    `provider::aws::arn_parse`, come for free). The contract kit checks
    purity (same arguments, same result; no I/O).
  - **Front-ends** generate typed stubs (`aws.fn.arn_parse(...)`,
    `buldoz.fn.cidrsubnet(...)`); a call is an IR expression node
    `{fn: "aws::arn_parse", args: [...]}`, not a value. **The engine
    evaluates calls at plan time**, batched and cached by argument hash; an
    unknown argument gives an unknown result (the existing partial
    evaluation). No provider round-trip per call during synth, no heavy
    provider started just to compute a string.
  - A result needed **during synth** (to branch on) goes through the existing
    synchronous lookup channel, pinned in the lock like lookups.
  - **The line.** A function is built in only if all hold: (1) pure and
    deterministic (no I/O, clock or randomness); (2) cloud- and OS-neutral;
    (3) its exact output matters across languages (byte-identical whatever
    the front-end: the reason to centralize it); (4) stable, defined by an
    RFC or a standard format; (5) small.
  - **Built in:** base64; canonical JSON and YAML encode/decode; sha256 /
    sha1 / md5 and HMAC; CIDR math (`cidrsubnet`, `cidrhost`,
    `cidrnetmask`); `templatefile@1` (Terraform syntax, the D4 migration
    aid); date arithmetic on explicit inputs (`timeadd`, `formatdate`; never
    "now"). **Not gzip:** its bytes depend on the zlib version (fails rule 4,
    and U1's "no compression" rule stands).
  - **Outside:** cloudinit (tied to Linux images and the cloud-init format,
    which evolves: fails rule 2) becomes a separate opt-in function provider
    (e.g. `buldoz-cloudinit`), or users use their language's own libraries
    (Python's `email.mime` builds the multipart); cloud-specific helpers
    (`arn_parse`, GCP resource names) are functions of the cloud's provider;
    TLS keys and passwords are generators (U3), `http` / `external` lookups
    (U7), `archive` assets (U8); derived IDs stay engine-level (D1, U2).
  - SDKs keep only what is native to the language: f-strings, JSON, the
    language's templating (D4).
  - Specs to change: 05 (functions in the backend contract), 12 (stubs and
    the IR node), 01 (the node), 08 (evaluation at plan time).
  - **Designed (12-21):** [specs/m0/20-provider-functions.md](../specs/m0/20-provider-functions.md).

- **Name (Antoine, 12-19): "project providers"**, not "inline": a provider
  written in the project's own code, next to the program, pinned by its code
  fingerprint, as opposed to installed (registry) providers. "Inline" was
  ambiguous in IaC (inline IAM policies, Lambda inline code, Pulumi's inline
  Automation programs).
- **D6 (was ◆4): no built-in `buldoz.command` lookup.** Each front-end's
  data sources (`@data_source` in Python, the TypeScript equivalent) can run
  any script in a few lines (subprocess in the worker), pinned in the lock
  the same way; that is the migration target for `data "external"`.
- **D7 (was ◆5): the `Settle(...)` edge is allowed**:
  `depends_on=[Settle(role, retry="Invalid", for_="PT2M")]` adds a
  consistency pair on one edge, retry-based (never a sleep), reported with
  `-v` as a registry gap so it gets upstreamed.
- **D8 (was ◆6): one `lifecycle.rotate` shape on any node**: `{every, early}`
  or `{before_expiry}`; the planner plans a replace with reason `rotation due`
  from the plan's clock. Replaces `time_rotating`.
- **D9 (was ◆8): cloudinit** (the opt-in function provider, D5): `gzip=False`
  by default (opt-in, suggested above the 16 KB user-data limit), plus a
  `gzip_base64@1` normalizer equating values whose decompressed bytes are
  equal, so Terraform users migrate without replacing instances.
- **D10 (was ◆9, compression only): assets use deflate at a fixed level**;
  zip bytes may differ between engines, harmless since identity is the source
  manifest hash. Still open from ◆9: the `put_asset` backend capability,
  archive transport between plan and apply, and a `[build]` step.
- **D11 (was ◆10): names as proposed**: type refs `bdz:Password`,
  `bdz:PrivateKey`, `bdz:Timestamp`…; front-end modules `buldoz.gen`,
  `buldoz.tls`, `buldoz.unique`, `buldoz.fn`; `bdz:PrivateKey` defaults to
  ED25519.
- **D12 (was ◆11): lookup bodies capped at 1 MiB**, bigger responses refused
  with a clear error, so the lock stays reviewable.
- **D13 (was ◆12): `bdz import terraform` is its own design**; it keeps
  existing values by default, warns about secrets read from plaintext
  tfstate, and offers to rotate them.
- **D14 (was ◆13): `[outputs] files`** in `buldoz.toml`, written by
  `bdz apply` / `bdz output --write`, mode 0600 for sensitive values, never
  state and never a resource; `bdz output NAME --raw` stays.

## ◆ Decisions for Antoine (remaining)

All of ◆1–◆13 are decided (D1–D14 above), except three parts of ◆9: the
`put_asset` backend capability, archive transport between plan and apply,
and a declared `[build]` step (later or never). They are settled with the
assets implementation step.

## Addendum (12-19): the remaining utility providers

A short pass over the utility providers the study left out, to confirm none
needs a new primitive. Each lands in a bucket D1–D14 already defines; none
reopens a decision.

| Provider | What it does | Where it lands |
|---|---|---|
| hashicorp/**dns** | data sources: A/AAAA, CNAME, MX, NS, PTR, SRV, TXT lookups; resources: RFC 2136 dynamic DNS updates | **lookups** `lookup:bdz.dns.*`, lock-pinned like `http.get` ([U7](#u7-engine-lookups-pinned-in-the-lock), cap D12) — worth adding to the lookup catalog's build order (real user base); the dynamic-update resources are a real (tiny) provider, out of scope here |
| carlpett/**sops** | decrypt sops-encrypted files (age, KMS, PGP) into values | a **lookup returning secret handles** (U7 × U3): the ciphertext file is project data, the decrypted values enter the plan as sensitive and are HMAC'd, never printed; decryption keys come from the phase's credentials. Flagged for the lookup catalog (GitOps teams) |
| loafoe/**htpasswd** | bcrypt / apr1 password hashes, salted | **generator** ([U3](#u3-generated-secrets)): a salted hash is exactly the generated-secret case (`bdz:Password` with a `hash=` form, or a generator of its own); the salt makes it non-derivable, so never a D1 derived value |
| scottwinkler/**shell** | CRUD through shell scripts | answered by **D3**: `bdz.Command` / project providers; nothing to add |
| hashicorp/**assert**, testing providers | validation predicates on values | **policies (CEL)** and provider functions (D5); assertions on a plan belong to policy, not to a provider in the graph |
| ivoronin/macaddress, jq-style, b64-style | niche value generation or parsing | derived values (D1/U2) or the language itself (D4/D5); no action |

Conclusion: no new primitive. Actions kept: `bdz.dns.*` and a sops lookup go
on the lookup catalog's list when U7 is built; htpasswd-style hashes ride the
generator step (U3).

## Sources

Provider docs (registry pages:
`https://registry.terraform.io/providers/hashicorp/<name>/latest/docs`;
read from the repositories' `docs/` and `CHANGELOG.md`):

- random: <https://github.com/hashicorp/terraform-provider-random/tree/main/docs> (index, resources/password, string, id, integer, shuffle, pet, uuid, bytes; ephemeral-resources/password, bytes), CHANGELOG
- null: <https://github.com/hashicorp/terraform-provider-null/tree/main/docs>
- time: <https://github.com/hashicorp/terraform-provider-time/tree/main/docs> (resources/sleep, rotating, static, offset; functions)
- local: <https://github.com/hashicorp/terraform-provider-local/tree/main/docs> (resources/file, sensitive_file; data-sources/file, command; ephemeral-resources/command; actions/command)
- external: <https://github.com/hashicorp/terraform-provider-external/blob/main/docs/data-sources/external.md>
- template (archived): <https://github.com/hashicorp/terraform-provider-template> (README, website/docs)
- tls: <https://github.com/hashicorp/terraform-provider-tls/tree/main/docs> (resources/private_key, self_signed_cert, locally_signed_cert, cert_request; data-sources/certificate, public_key; ephemeral-resources), CHANGELOG (4.4.0 write-only)
- archive: <https://github.com/hashicorp/terraform-provider-archive/tree/main/docs> (data-sources/file, resources/file), CHANGELOG (2.7.0)
- http: <https://github.com/hashicorp/terraform-provider-http/blob/main/docs/data-sources/http.md>
- cloudinit: <https://github.com/hashicorp/terraform-provider-cloudinit/tree/main/docs> (data-sources/config, resources/config)

Terraform core:

- `terraform_data`: <https://developer.hashicorp.com/terraform/language/resources/terraform-data>
- `lifecycle` / `replace_triggered_by`: <https://developer.hashicorp.com/terraform/language/meta-arguments/lifecycle>
- `templatefile`: <https://developer.hashicorp.com/terraform/language/functions/templatefile>
- Ephemeral resources: <https://developer.hashicorp.com/terraform/language/manage-sensitive-data/ephemeral>
- Write-only arguments: <https://developer.hashicorp.com/terraform/language/manage-sensitive-data/write-only>

Issues: the links in each table (`hashicorp/terraform-provider-*`,
`hashicorp/terraform`), thumbs-up counts as of 2026-12-19.

Buldoz: specs [01](../specs/m0/01-ir.md), [02](../specs/m0/02-registry.md),
[03](../specs/m0/03-state.md), [05](../specs/m0/05-backend.md),
[06](../specs/m0/06-synth-rpc.md), [08](../specs/m0/08-plan.md),
[11](../specs/m0/11-registry-format.md), [12](../specs/m0/12-frontend.md),
[13](../specs/m0/13-cli-config.md), [15](../specs/m0/15-secrets.md),
[16](../specs/m0/16-remote-values.md), [17](../specs/m0/17-reconciler.md);
[tf-aws.md](tf-aws.md) (plain-provider mode, RG-13); buldoz-aws
`docs/plan/m2-lambda.md` (assets ◆1, code drift ◆2).
