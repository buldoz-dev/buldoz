"""PP-07 and PP-08 (19 § Conformance): what the engine reads of a project
provider's types.

PP-07 — the not-observable type (``Marker``: no ``read``) is never observed
(call log: no read from plans, refresh, the apply-time observation check of
a plan file), diffs desired vs applied, never drifts (an out-of-band change
in the provider's store is invisible, ``--strict`` passes), is skipped by
``bdz refresh``; adopt is refused (``plan.not_observable``); rebuild keeps
its rows; the plan marks its actions ``not observable``.

PP-08 — the observable type with ``tags`` ownership (``Webhook``): an
out-of-band change in the provider's own store is drift, reverted by
default, ``--strict`` exit 3; rebuild restores its lost rows from the
markers; the ``state_only`` observable type (``ApiKey``) is reported not
recoverable and its rows kept.
"""

from __future__ import annotations

import json

PROGRAM = ('hook = hooks.Webhook("deploy", url="https://a")\n'
           'hooks.Marker("seed", note="one")\n'
           'hooks.ApiKey("key", name="ci")\n')


def _reads(calls: list[dict], type_name: str) -> list[dict]:
    return [c for c in calls if c["type"] == type_name and c["op"] in ("read", "list")]


def _lose_rows(project, *addresses: str) -> None:
    """Delete rows of the store (test-only, no lease)."""
    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(str(project.root / ".buldoz" / "state.db"))
    try:
        for row in store.list_resources("demo"):
            if row.address in addresses:
                store.delete_resource("demo", row.address, row.row_version, 10**9)
    finally:
        store.close()


def test_pp07_not_observable_is_never_read_and_never_drifts(project):
    project.program(PROGRAM)
    project.ok("apply", "--yes")
    calls = project.calls()
    assert _reads(calls, "hooks:Marker") == []
    assert _reads(calls, "hooks:Webhook") != []  # the observable ones are read (by_owner)

    # out of band, in the provider's own store: nobody can see it — no drift, ever
    [ident] = project.objects("Marker")
    project.edit("Marker", ident, note="changed outside")
    for refresh in ("auto", "full"):
        plan = project.plan(f"--refresh={refresh}", "--strict")
        assert plan["_code"] == 0 and plan["actions"] == [], plan
        assert plan["summary"]["strict_findings"] == []
    assert _reads(project.calls(), "hooks:Marker") == []

    # a desired change: diffed against what was applied, marked not observable
    project.program(PROGRAM.replace('note="one"', 'note="two"'))
    plan = project.plan()
    [action] = plan["actions"]
    assert (action["kind"], action["address"], action.get("not_observable")) == ("update", "seed", True)
    text = project.ok("plan").stdout
    assert "update          seed  (hooks:Marker)  [not observable]" in text
    assert 'note: "one" → "two"' in text  # D vs A: the change outside never shows

    # the plan file's apply: no observation check reads it (08 § Apply step 5)
    project.calls()
    project.ok("apply", "--yes", plan["plan_path"])
    assert _reads(project.calls(), "hooks:Marker") == []
    assert project.marker_history()[-1]["op"] == "update"

    # bdz refresh skips it
    refreshed = project.ok("refresh", "--json")
    events = [json.loads(line) for line in refreshed.stdout.splitlines() if line.startswith("{")]
    assert any("seed" in json.dumps(e) for e in events)
    assert _reads(project.calls(), "hooks:Marker") == []


def test_pp07_adopt_is_refused_and_rebuild_keeps_the_rows(project):
    project.program('hooks.Marker("seed", note="one", opts=buldoz.ResourceOptions(import_="mk-1"))\n'
                    .replace("hooks.Marker", "import buldoz\nhooks.Marker", 1))
    refused = project.bdz("plan")
    assert refused.code != 0
    assert "plan.not_observable" in refused.stdout + refused.stderr

    project.program(PROGRAM)
    project.ok("apply", "--yes")
    result = project.ok("state", "rebuild", "--json")
    [report] = [json.loads(line) for line in result.stdout.splitlines() if '"event": "rebuild"' in line]
    kept = {k["address"]: k["reason"] for k in report["kept"]}
    assert kept.get("seed") == "state_only"  # not observable, state_only: the row is the proof
    assert project.row("seed")["status"] == "live"
    assert _reads(project.calls(), "hooks:Marker") == []


def test_pp08_observable_drift_is_reverted_and_strict_fails(project):
    project.program(PROGRAM)
    project.ok("apply", "--yes")
    [ident] = project.objects("Webhook")
    project.edit("Webhook", ident, url="https://changed-outside")
    strict = project.plan("--strict")
    assert strict["_code"] == 3
    assert [f["address"] for f in strict["summary"]["strict_findings"]] == ["deploy"]
    plan = project.plan()
    [action] = plan["actions"]
    assert (action["kind"], action["address"]) == ("revert", "deploy") and "not_observable" not in action
    project.ok("apply", "--yes")
    assert project.objects("Webhook")[ident]["url"] == "https://a"
    assert project.plan()["actions"] == []


def test_pp08_rebuild_restores_tagged_rows_and_keeps_state_only(project):
    project.program(PROGRAM)
    project.ok("apply", "--yes")
    hook_pid = project.row("deploy")["pid"]
    _lose_rows(project, "deploy")
    result = project.ok("state", "rebuild", "--json")
    [report] = [json.loads(line) for line in result.stdout.splitlines() if '"event": "rebuild"' in line]
    assert [r["address"] for r in report["rows"]] == ["deploy"]  # found by its markers (tags ownership)
    kept = {k["address"]: k["reason"] for k in report["kept"]}
    assert kept == {"key": "state_only", "seed": "state_only"}  # not recoverable, kept
    row = project.row("deploy")
    assert row["pid"] == hook_pid and row["applied_unknown"] is True
    assert project.plan()["actions"] == [] or all(a["kind"] == "record" for a in project.plan()["actions"])
