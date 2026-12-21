"""PP-06 (19 § State): an applied row of a project type records
``provider_fingerprint`` (the code that applied it: the lock's fingerprint)
and ``provider_schema`` (the type's declared ``schema_version``). Bumping
``schema_version`` with an ``upgrade`` → the next plan upgrades the row once
(the worker's ``UpgradeResourceState`` called with the recorded version),
shows it, and plans nothing; the apply writes the upgraded row and the plan
after it calls no upgrade. A row whose ``provider_schema`` is newer than the
declared version is refused ("provider code older than its state")."""

from __future__ import annotations

import json

UPGRADE = '''
    schema_version = 2
    api: project.Output[str] = project.output()  # v2 state: the API generation the hook was made with

    def upgrade(self, state, from_version):
        _log("upgrade", "hooks:Webhook", "upgrade", from_version=from_version)
        return {**state, "api": "v1"}  # every v1 hook was made through API v1
'''


def _bump(project, version_block: str = UPGRADE) -> None:
    source = project.root / "providers" / "hooks" / "__init__.py"
    text = source.read_text("utf-8")
    old = '    ID = "hook_id"\n    schema_version = 1\n'
    assert old in text
    source.write_text(text.replace(old, '    ID = "hook_id"' + version_block), "utf-8")


def test_pp06_rows_record_fingerprint_and_schema_and_upgrade_once(project):
    project.program('hooks.Webhook("deploy", url="https://a", labels={"team": "x"})\n'
                    'hooks.Marker("seed", note="n")\n')
    project.ok("apply", "--yes")
    lock = json.loads((project.root / "buldoz.lock").read_text("utf-8"))
    fingerprint = lock["providers"]["hooks"]["fingerprint"]
    for address in ("deploy", "seed"):
        row = project.row(address)
        assert row["provider_fingerprint"] == fingerprint and row["provider_schema"] == 1
    assert "provider: " + fingerprint in project.ok("state", "show", "deploy").stdout  # bdz state show prints it

    _bump(project)
    project.calls()
    plan = project.plan()
    assert plan["actions"] == []  # the upgraded row diffs equal: nothing to do
    assert any("state upgraded by its provider from schema_version 1 to 2" in w["message"]
               for w in plan["summary"]["warnings"])
    assert [c for c in project.calls() if c["op"] == "upgrade"] == [
        {"op": "upgrade", "type": "hooks:Webhook", "phase": "upgrade", "from_version": 1}]
    assert project.row("deploy")["provider_schema"] == 1  # a plan writes nothing

    project.ok("apply", "--yes")
    assert [c["from_version"] for c in project.calls() if c["op"] == "upgrade"] == [1]
    row = project.row("deploy")
    assert row["provider_schema"] == 2
    assert row["observed"]["api"] == "v1"  # the upgraded form written
    assert row["applied_inputs"]["url"] == "https://a"  # inputs kept
    assert project.row("seed")["provider_schema"] == 1  # Marker kept its version

    assert project.plan()["actions"] == []
    assert [c for c in project.calls() if c["op"] == "upgrade"] == []  # upgraded once

    # a row newer than the code: refused before planning
    source = project.root / "providers" / "hooks" / "__init__.py"
    source.write_text(source.read_text("utf-8").replace(UPGRADE, "\n    schema_version = 1\n"), "utf-8")
    refused = project.bdz("plan")
    assert refused.code != 0
    assert "provider code older than its state" in refused.stdout + refused.stderr
