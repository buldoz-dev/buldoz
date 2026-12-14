# Fix: lifecycle-only changes

Found by the step-15 agent; the bug dates from steps 7–8.

## Bug

The state row keeps `lifecycle` and `deps` so that the deletion of a
resource removed from the program can still be planned (03): `protect` →
`plan.protected`, `retain_on_delete` → `release`, `deps` → delete order.

A change touching only those fields planned nothing:

- the planner's pass 2 diffed properties only. With no property change it
  decided `noop` and never compared the row's `lifecycle`/`deps` with the
  node's;
- `_do_record` (the state-only action) kept the row's old `lifecycle`/`deps`;
- `_row_data` (create/update/…) fell back to the row's old lifecycle when the
  artifact's `nodes` entry had none, because 08 omits an empty lifecycle. So
  removing `protect` together with a property change kept `protect` in the
  row.

Result: a resource given `protect=True` (and nothing else), then removed from
the program, was deleted. The same went for `retain_on_delete` (deleted, not
released), and a `depends_on` edge added alone didn't order the deletes.

## Fix

- `plan.py`: `_lifecycle_changes(node, row)` compares `lifecycle.protect`,
  `lifecycle.retain_on_delete` (as booleans) and sorted `deps` against
  `_deps_of(node)`. Any difference makes the resource `existing`. With no
  other change the build loop emits `record`, reason `lifecycle change`, with
  diff entries of class `lifecycle` (`["lifecycle", "protect"]`, `["deps"]`,
  with before/after) and envelope `record`.
- `execute.py`: `_do_record` writes the node's `lifecycle` and `deps` from
  the plan's `nodes`, so it works from a plan file. `_row_data` uses the
  node's lifecycle even when it's empty.
- Moves: a moved resource gets no lifecycle `record` (its source row lists
  source-stack deps): the move writes the node's `lifecycle` and `deps` into
  the destination row, now also when the node's lifecycle is empty.
- Fields deliberately left out: `ignore_changes`, `create_before_destroy`,
  `replace_on` and `timeouts` are only read while the node is in the IR,
  where the node's own copy is used. Changing them alone would only add
  noise to plans.

## Spec changes (proposals)

- 08: the `record` row in the action table, a new planner rule "Lifecycle-only
  changes", and the new `diff[].class` value `lifecycle`.
- `plan.schema.json` (spec copy + `buldoz_core` copy): `lifecycle` added to
  the diff class enum.
- 03: the `lifecycle` column says which actions write it.
- 07: EN-36, EN-37, EN-38.

A lifecycle `record` is a planned change (`--detailed-exitcode` 2) and never
drift or a `--strict` finding.

## Tests

- `conformance/engine/test_lifecycle_only.py` (fixture
  `fixtures/engine/lifecycle_only.py`):
  - EN-36: protect added, then removal is refused; protect removed, then
    delete;
  - EN-37: retain_on_delete added, then removal releases;
  - EN-38: depends_on added, then delete order;
  - a lifecycle-only change isn't a strict finding.
- `conformance/planfile/test_planfile.py::test_lifecycle_only_record_applies_from_a_plan_file`
  (new `cprotect` key in the PL fixture).

## Not covered

When a removed resource is deleted, the executor doesn't use the row's
`lifecycle.timeouts.delete`: the artifact's `nodes` only cover nodes still in
the IR. That's a separate small gap, not fixed here — fixed by
[fix-engine-followups](fix-engine-followups.md) § 3 (and `timeouts.delete`
joined the lifecycle-only fields).
