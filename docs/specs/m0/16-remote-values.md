# 16 — Values from other stacks

How a program uses values owned by another stack (the VPC ID from `net` in
`app`). **Decided:** B + C.

- **B — same store**: producers publish **exports as pointers** (never
  values); consumers read them **live** from the store at synth.
- **C — across stores or tools**: the producer publishes a value as a cloud
  resource (SSM parameter); consumers read it with a lookup.

No output **value** is stored anywhere: nothing can go stale, nothing
sensitive is copied.

**(proposal)** for the details below.

## B. Exports (producer side)

```python
export("vpc_id", vpc.vpc_id)
export("private_subnets", [s.subnet_id for s in privates])
export("db_url", cel("'postgres://' + h + ':5432/app'", h=db.endpoint_address))
```

(Names of the Python front-end, [12](12-frontend.md): `export`,
`StackReference`.)

- At apply, each output's **definition** is stored in the `exports` table:
  the IR `Value` with its refs unresolved ([03](03-state.md#exports--authoritative)).
  Never the resolved value. The export set is one versioned object per
  stack, written only by an apply holding the **whole-stack** lease (an
  apply with `--target` leaves exports untouched and says so).
- A consumer plan pins the export set's version in `foreign_exports`
  ([08](08-plan.md#preconditions)), so redefining an export between a
  consumer's plan and apply makes the consumer's plan stale.
- An export is evaluated **at read time** against the producer's current
  rows: refs resolve to `observed` values for read-only attributes, else to
  `applied` values; `interp` and `cel` are evaluated by the engine.
- Exports are the producer's public interface: the producer can rename
  `net/vpc` (alias move) and keep the export name; consumers don't change.
- An output that is sensitive (by propagation, [15](15-secrets.md#sensitivity))
  is flagged `sensitive` in `exports`; its definition still holds only refs.
- **(proposal, step 14b)** An export of a sensitive *literal*
  (`export("t", Output.secret("…"))`) is refused by the front-end: the
  definition would hold the plaintext. Export a `secret_ref(…)` or the
  resource attribute instead.
- **(proposal, step 14b)** The export set is rewritten only when the plan
  changes it (additions, removals, definition or sensitivity changes), so its
  version means "the definitions changed". Re-applies that only change rows
  are caught by the rows pinned in the consumer's `foreign_rows` (every row
  behind an export is pinned, not only direct address reads).
- Removing an `export` from the program removes the export at the next apply.
  The plan shows export additions/removals/definition changes in their own
  section, and warns when a removed export is read by another stack
  ([§ Readers](#readers)).
- **(proposal)** Export changes are changes: a plan whose only changes are
  exports is not "No changes" — the summary counts them, `plan
  --detailed-exitcode` exits 2, and the apply reports what it wrote
  ([13](13-cli-config.md#commands)). Under `--target` they are listed as not
  written and not counted.
- **(proposal)** `bdz state rebuild` does not restore exports, even with the
  program: rebuild only records what the cloud shows (rows `applied_unknown`,
  no desired value written), while the export set is the stack's reviewed
  public interface — written by an apply from a plan that showed it, its
  version pinned by consumers. Restoring it from the program at hand would
  publish definitions no plan showed (the program may have changed since the
  last apply). Rebuild reports the program's export changes instead; the next
  plan shows them and its apply writes them.

## B. Reading (consumer side)

```python
net = StackReference("net")                  # another stack, same store
vpc_id = net.get_output("vpc_id")            # preferred: stable interface
sub_a = net.resource("network/subnet:a")     # direct: couples to an address
ec2.SecurityGroup("app", vpc_id=vpc_id, …)
```

- Served at synth through the RPC method `stack_read`
  ([06](06-synth-rpc.md#methods-synth--engine)) from the **same store**, with
  the `state_read` phase ([10](10-credentials.md)). No cloud call.
- Results are **literals** in the program (usable in `if`, loops), except
  sensitive ones, which come back as a secret handle:
  `buldoz:net/db#["Password"]`, resolved at the consumer's
  **apply** ([§ Sensitive values](#sensitive-values)).
- **(proposal, step 14b)** A read with `path: []` (`resource(address)`)
  returns the row's attribute map (applied inputs overlaid by observed
  values); its sensitive members are handles. A stack reading itself is an
  error (use references).
- **Not in the lock file.** The lock file pins external, non-deterministic
  sources; upstream values change with every upstream apply, and pinning
  them would mean constant lock churn and silently stale values.
- Instead the IR records what was read, in the envelope field `stack_reads`
  ([01](01-ir.md#document-envelope)):

  ```json
  "stack_reads": [
    { "stack": "net", "export": "vpc_id", "value_hash": "sha256:…" },
    { "stack": "net", "address": "net/subnet:a", "path": [], "value_hash": "sha256:…" }
  ]
  ```

  It is part of the semantic hash: an upstream change changes the IR.
- The plan pins the producer rows behind each read in `foreign_rows`
  ([08](08-plan.md#preconditions)): an upstream apply between plan and apply
  makes the plan stale (exit 4), exactly like any other row change.

| Situation at synth | Result |
|---|---|
| Stack or export absent | synth error: "stack net has no export vpc_id (apply net first?)" |
| Row absent, or `creating`/`partial` | synth error naming the producer address and its status |
| Row `gone`, moved ([14](14-stack-moves.md)) | follows the tombstone, reads the destination, warning "update the reference to <stack>/<address>" |
| Attribute unknown in the producer (never observed) | synth error; `bdz refresh -s net` fixes it |
| Stack in another store | not possible: error pointing to C |

The handle's `<path>` **(proposal, step 14b)** is the JSON array of path
segments (`buldoz:net/db#["Secret"]`, `buldoz:net/cfg#["Tags",0]`): it is
unambiguous for any key and fits 01's `json-path` (`.+#.+`).

## Sensitive values

- A sensitive export or attribute is never returned as a value to the
  consumer's program. The handle `buldoz:<stack>/<address>#<path>`
  (or `buldoz-export:<stack>/<name>`, grammar in [01](01-ir.md#values)) is resolved at the consumer's apply,
  in its `secrets` phase:
  - a **given** secret in the producer (stored as HMAC with its `ref`,
    [15](15-secrets.md#storage-classes)) resolves to that original `ref`
    (`ssm:/…`), fetched with the consumer's credentials;
  - a **generated** secret stored encrypted needs `kms:Decrypt` on the
    producer stack's key: sharing a secret across stacks is an explicit IAM
    grant.
- In the consumer, the value is a given secret like any other (HMAC, never
  stored).
- **(proposal, step 14b)** A sensitive value *derived* from secrets in the
  producer (an HMAC with `refs` only, e.g. a connection string built from a
  password) cannot be re-created in another stack: resolving it fails with a
  message to export the source secret instead.
- A handle that cannot be resolved (no decrypt rights, missing secret) stops
  the consumer's plan or apply with that message (`refused`), before any
  mutation; it is not planned as an absent value.

## Readers

Every consumer apply (**(proposal, step 14b)** also one without actions:
the executor then runs for this bookkeeping only) replaces its own entries
in the `readers` table
([03](03-state.md#readers--cache)): one row per (producer stack, export or
address) it read, pointing back to the consumer stack and run. Pointers
only, no values.

The producer's plan uses it:

- a `delete`, `replace` or `move` of a row read by another stack, or the
  removal or redefinition of an export read by another stack → warning
  "net/vpc is read by stack app (run R)";
- with `--strict` → failure (exit 3), like drift: a CI gate against
  breaking consumers.

Readers entries of a consumer stack that no longer reads something vanish at
its next apply; `bdz state readers --prune` removes entries of stacks that
no longer exist. This replaces "cross-stack dependencies are not tracked" in
[14](14-stack-moves.md#references-left-in-the-source-program).

## C. Across stores and tools

When producer and consumer use different stores (other team, other
installation), or the consumer is not Buldoz (CloudFormation, a script):
publish in the cloud.

```python
# producer
ssm.Parameter("export", key="vpc-id", name="/exports/net/vpc-id",
              type="String", value=vpc.vpc_id)

# consumer (another store)
vpc_id = aws.lookup.ssm_parameter("/exports/net/vpc-id")       # literal, lock-pinned
db_pw  = secret_ref("ssm:/exports/net/db-password")                # SecureString: given secret
```

- The parameter is an ordinary owned resource of the producer: diffed,
  drift-checked, deleted with the stack.
- The consumer's lookup is lock-pinned like every external lookup
  ([06](06-synth-rpc.md#lock-file)); `bdz lock refresh` picks up changes.
- No reader tracking across stores; a naming convention (`/exports/<stack>/…`)
  and the SSM parameter's own tags make producers discoverable.
- CloudFormation stack exports can be read the same way
  (`aws.lookup.cfn_export(name)`), which helps migrating from CloudFormation.
