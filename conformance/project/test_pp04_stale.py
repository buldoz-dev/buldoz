"""PP-04 (19 § Conformance): stale code refused.

``--locked`` with a fingerprint differing from the lock → refused naming the
provider and the changed hash, **no worker process spawned** (marker file
absent); resolve mode re-resolves and the lock diff shows it. A plan file
applied after the boundary changed → refused before any call and before the
worker starts; restored → the same plan applies."""

from __future__ import annotations

import json
from pathlib import Path

PROGRAM = 'hooks.Webhook("deploy", url="https://a")\n'


def _lock(project) -> dict:
    return json.loads((project.root / "buldoz.lock").read_text("utf-8"))


def _edit_boundary(project) -> tuple[str, str]:
    """One byte more in the boundary's code; returns (before, after)."""
    file = project.root / "providers" / "hooks" / "__init__.py"
    before = file.read_text("utf-8")
    file.write_text(before + "#\n", "utf-8")
    return before, before + "#\n"


def test_pp04_locked_refuses_changed_code_before_any_worker_starts(project):
    project.program(PROGRAM)
    project.ok("plan")  # resolve mode: the lock pins the fingerprint
    pinned = _lock(project)
    starts = project.worker_starts

    _edit_boundary(project)
    refused = project.bdz("plan", "--locked")
    assert refused.code != 0
    message = refused.stderr + refused.stdout
    assert "[providers] hooks" in message and "changed since buldoz.lock pinned it" in message
    assert pinned["providers"]["hooks"]["fingerprint"] in message  # the pinned hash, and the computed one
    assert "changed: code, fingerprint" in message
    assert "no worker was started" in message
    assert project.worker_starts == starts  # no process spawned
    assert _lock(project) == pinned  # strict mode never writes the lock

    # resolve mode re-resolves (the worker generates the new bundle) and the lock diff shows it
    project.ok("plan")
    assert project.worker_starts > starts
    after = _lock(project)
    assert after["providers"]["hooks"]["code"] != pinned["providers"]["hooks"]["code"]
    assert after["providers"]["hooks"]["fingerprint"] != pinned["providers"]["hooks"]["fingerprint"]
    assert after["registries"]["hooks"]["version"] == after["providers"]["hooks"]["fingerprint"]
    # and --locked passes again with the new pin
    project.ok("plan", "--locked")


def test_pp04_plan_file_refused_after_the_boundary_changed_and_applies_once_restored(project):
    project.program(PROGRAM)
    plan = project.plan()
    assert [a["kind"] for a in plan["actions"]] == ["create"]
    artifact = json.loads(Path(plan["plan_path"]).read_text("utf-8"))
    pinned = artifact["inputs"]["providers"]["hooks"]  # the plan pins the fingerprint (08 § Artifact)
    assert pinned == _lock(project)["providers"]["hooks"]["fingerprint"]
    lock = _lock(project)

    before, _ = _edit_boundary(project)
    starts = project.worker_starts
    project.calls()
    refused = project.bdz("apply", "--yes", plan["plan_path"])
    assert refused.code != 0
    message = refused.stderr + refused.stdout
    assert "project provider 'hooks'" in message and "its code changed since the plan was made" in message
    assert pinned in message
    assert project.worker_starts == starts  # before the worker starts…
    assert project.calls() == [] and project.objects("Webhook") == {}  # …and before any call
    assert _lock(project) == lock  # the lock is not touched by a plan file's apply

    # restored: the same plan applies
    (project.root / "providers" / "hooks" / "__init__.py").write_text(before, "utf-8")
    project.ok("apply", "--yes", plan["plan_path"])
    assert len(project.objects("Webhook")) == 1
