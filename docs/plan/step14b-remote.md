# Step 14b — values from other stacks (exports, `StackReference`, readers)

Build-order step 14b: [16-remote-values.md](../specs/m0/16-remote-values.md)
(decided B + C), with the pieces of 03 (`exports`, `readers`), 06
(`stack_read`), 08 (`foreign_rows`, `foreign_exports`), 15 (sensitive values
as handles) and 13 (`bdz output`, `bdz state readers`). Tests RV-01…RV-10.

## Already there before this step

- Store: `get_exports`/`put_exports` (versioned, whole-stack fence) and
  `put_readers`/`list_readers` on SQLite and S3 (step 2/3); `SealedStore`
  seals the export set in `full` mode (step 14).
- Synth host: the `stack_read` RPC, `stack_reads` cross-check (step 6a).
- Front-end: `export()`, `StackReference` (`get_output`,
  `get_output_details`, `resource`) recording `stack_reads` (step 6b/6c).
- Planner: `exports` section (`_export_changes`), reader warnings as strict
  findings, `foreign_rows` / `foreign_exports` preconditions; plan-file
  apply checks them (step 10).

Nothing served `stack_read` from the store, nothing wrote exports or
readers, and nothing resolved the `buldoz:` / `buldoz-export:` handles.

## Design

New module `buldoz_engine/remote.py`:

- **`StackReader`** — a synth resolver layer answering `stack_read` from the
  same store (`state_read`: a read-only view in plans). Export reads
  evaluate the stored definition against the producer's rows (RV-09:
  `observed` for `read_only` attributes, `applied_inputs` otherwise, with
  the other as fallback; `interp`/`cel` evaluated by the engine). Address
  reads return the attribute (or the whole attribute map for `path: []`).
  Any sensitive leaf (`hmac`, `enc`, `secret`) makes the answer a handle
  (`buldoz-export:<stack>/<name>`, `buldoz:<stack>/<address>#<path>`).
  Moved tombstones are followed (also across stacks) with a warning. It
  records every producer row it read (and each export set version) for the
  plan's `foreign_rows` / `foreign_exports`.
- **`RemoteSecrets`** — resolves those handles at the consumer's plan and
  apply (`secrets` phase), plugged into `SecretValues` (`remote=`): a given
  secret (`hmac` with `ref`) resolves through its original ref with the
  consumer's credentials; a generated one (`enc`) is decrypted with the
  producer stack's data key (KEK unwrap with `stack = <producer>`: needs
  decrypt rights on the producer key, RV-06).
- **`publish`** — called by the executor at the end of an apply, under its
  leases: writes the export set when the plan changes it and the lease is
  whole-stack; replaces this stack's `readers` entries with the plan's
  `stack_reads` targets (and drops entries for producers no longer read).
- `output_value`, `readers_of`, `prune_readers` — the functions behind
  `bdz output`, `bdz state readers [--prune]` (CLI wiring is step 18;
  exposed as `python -m buldoz_engine output|readers` and in the adapter).

Planner: export changes carry the **new** definition's sensitivity; every
row the reader used is pinned in `foreign_rows` (not only direct address
reads: an export's referenced rows too); the artifact carries
`stack_reads` targets (for readers on plan-file applies).

Run: `do_synth` wraps the resolver with a `StackReader`; plans get
`foreign_rows`, `foreign_exports`, the stack's current exports and its
readers. A plan with only export or readers changes still runs the executor
(lease + run record) so they are written.

## Decisions (proposals)

1. **Handle path syntax**: `buldoz:<stack>/<address>#<path>` where `<path>`
   is the JSON (JCS) array of path segments, e.g.
   `buldoz:net/db#["Secret"]` — unambiguous for any key, and matches the IR
   schema pattern `.+#.+` (01 grammar `json-path`).
2. **Exports are rewritten only when the plan changes them**: the
   version then means "definition set changed". Producer re-applies that
   only change rows are caught by the rows pinned in `foreign_rows`
   (every row behind an export is pinned, 08).
3. **Readers are written at the end of every consumer apply that reaches
   execution** (also when it has no action), with the run id; entries of
   producers the stack no longer reads are deleted. Found by scanning
   `list_stacks()` (O(stacks)); fine for the prototype.
4. **A sensitive value derived from secrets** (an `hmac` with `refs` only,
   e.g. a connection string built from a password) cannot be re-created in
   another stack: resolving such a handle fails with a message to export the
   source secret instead.
5. **Reading your own stack** through `StackReference` is an error (use
   references).
6. 16's examples use the Pulumi-style names of 12 (`export`,
   `StackReference(...).get_output`).

7. **A sensitive literal export** (`export("t", Output.secret("…"))`) is
   refused by the front-end: the stored definition would hold the plaintext.
8. **`nonsensitive()` in an export** is evaluated in plaintext at the
   consumer's synth, which then needs its secrets phase.
9. (Later, [fix-engine-followups](fix-engine-followups.md) § 1.) **Export
   changes are changes**: counted in the plan summary, `--detailed-exitcode`
   2, reported by the apply that writes them. Readers bookkeeping alone is
   still not a change (the table is a cache).

## Status — done (2026-12-13)

- `buldoz_engine/remote.py` (new): `StackReader`, `RemoteSecrets`,
  `publish`, `needs_bookkeeping`, `output_values`, `readers_of`,
  `prune_readers`, `output_sensitive`.
- Engine edits kept small (step 15 edits the same files):
  - `run.py`: reader layer in `do_synth`, foreign rows / exports / readers
    passed to the planner, reader warnings, bookkeeping-only executions,
    `RemoteSecretError` → `refused`;
  - `plan.py`: export sensitivity from the new definition, every used
    foreign row in `foreign_rows`, `stack_reads` in the artifact;
  - `execute.py`: `publish()` call after the DAG, `ExecutionResult.warnings`;
  - `apply.py`, `credentials.py`: the `SecretValues.remote` hook;
  - `__main__.py`: `lock_path` from the job.
- Front-end: `export()` refuses sensitive literals.
- Schemas: `stack_reads` (optional) in both plan schema copies.
- Tests: `conformance/remote` (RV-01…RV-10, 13 tests), fixture
  `conformance/fixtures/remote`.

Not done:

- The `bdz output` / `bdz state readers` CLI surface (step 18): the
  functions exist, no `python -m buldoz_engine` subcommand.
- RV-10's `ssm.Parameter` + lock-pinned lookup variant needs a real
  parameter type (M2); the fake covers the sink + `secret_ref` path.
- In-process apply (plan and apply in one run) does not re-read foreign rows
  before mutating (08 already skips steps 4–6 there, proposal); plan-file
  applies check them.
- Readers maintenance scans `list_stacks()` at each consumer apply
  (O(stacks)); an index can come with the Rust engine.

