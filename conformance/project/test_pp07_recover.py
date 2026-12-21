"""Recover of not-observable resources (19 § Not observable resources; the
PP-13 rules, here on the sample's ``Marker``): the engine dies at a crash
point of the write protocol (07 § Fault hooks, ``SIGKILL``), then ``bdz
recover`` — which reads nothing of the type and re-runs nothing (call
log) — and the next plan and apply:

- create or update interrupted → entry ``abandoned``, row ``tainted``
  (``action interrupted``); the next plan shows the replace, delete first
  (the cleanup, its ``prior`` the inputs last sent), then create;
- delete interrupted → entry ``abandoned``, row back to its status; the next
  plan deletes again (deletes are idempotent).

The crashed run is the engine's own process (``adapter.engine_process``,
a short lease TTL so recover takes it over); the rest goes through ``bdz``."""

from __future__ import annotations

import os
import signal

import pytest

import adapter

MARKER = 'hooks.Marker("seed", note="{note}")\n'


def _crashed_apply(project, fault: str) -> None:
    """One apply of the current program, killed at ``fault``."""
    from buldoz_engine.config import load_project

    env = {"XDG_CACHE_HOME": str(project.cache)}
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        loaded = load_project(project.root, environ={})
        providers = loaded.providers()
        job = {"program": str(project.root / "main.py"), "stack": "demo", "project": "shop",
               "store": f"sqlite:{project.root / '.buldoz' / 'state.db'}", "providers": providers,
               "registries": {k: str(v) for k, v in loaded.registries.items()}, "lock_path": str(loaded.lock_path),
               "settings": {"lease_ttl": 1.5}}
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    proc = adapter.engine_process("run", job, str(project.root / "job.json"), fault=fault, env=env)
    try:
        _, stderr = proc.communicate(timeout=180)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # the worker it started dies with it (a host crash)
        except ProcessLookupError:
            pass
    assert proc.returncode == -signal.SIGKILL, stderr.decode()[-2000:]


def _recover(project) -> None:
    project.calls()
    project.ok("recover")
    assert [c for c in project.calls() if c["type"] == "hooks:Marker"] == []  # nothing read, nothing re-run


def _replace_after_interruption(project) -> None:
    plan = project.plan()
    kinds = {a["kind"]: a for a in plan["actions"]}
    assert set(kinds) == {"replace.delete", "replace.create"}, plan["actions"]
    assert kinds["replace.create"]["reason"] == "action interrupted"
    assert kinds["replace.create"]["not_observable"] is True
    assert "action interrupted" in project.ok("plan").stdout


@pytest.mark.parametrize("fault", ["C1", "C4"])
def test_interrupted_create_taints_and_replaces_delete_first(project, fault):
    project.program(MARKER.format(note="one"))
    _crashed_apply(project, fault)
    _recover(project)
    row = project.row("seed")
    assert (row["status"], row["taint_reason"]) == ("tainted", "action interrupted")
    assert row["applied_inputs"] == {"note": "one"}  # what the cleanup's prior carries
    assert "tainted: action interrupted" in project.ok("state", "show", "seed").stdout
    _replace_after_interruption(project)

    made = [h["op"] for h in project.marker_history()]
    assert made == (["create"] if fault == "C4" else [])  # C1: nothing was sent (nobody can tell)
    project.ok("apply", "--yes")
    history = project.marker_history()[len(made):]
    assert [h["op"] for h in history] == ["delete", "create"]  # delete first (the cleanup), then create
    assert history[0] == {"op": "delete", "marker_id": None, "note": "one"}  # no identifier: the answer was lost
    assert project.plan()["actions"] == []
    assert project.row("seed")["status"] == "live" and "taint_reason" not in project.row("seed")


def test_interrupted_update_taints_and_replaces(project):
    project.program(MARKER.format(note="one"))
    project.ok("apply", "--yes")
    [first] = project.objects("Marker")
    project.program(MARKER.format(note="two"))
    _crashed_apply(project, "C4")
    assert project.marker_history()[-1]["op"] == "update"  # it ran; its answer was lost
    _recover(project)
    row = project.row("seed")
    assert (row["status"], row["taint_reason"]) == ("tainted", "action interrupted")
    assert row["applied_inputs"] == {"note": "one"}  # the row keeps what it knew
    _replace_after_interruption(project)
    project.ok("apply", "--yes")
    tail = project.marker_history()[-2:]
    assert [(h["op"], h.get("marker_id") == first) for h in tail] == [("delete", True), ("create", False)]
    assert project.plan()["actions"] == []


def test_interrupted_delete_is_planned_again(project):
    project.program(MARKER.format(note="one"))
    project.ok("apply", "--yes")
    project.program('export("nothing", "declared")\n')
    _crashed_apply(project, "C4")
    assert project.marker_history()[-1]["op"] == "delete" and project.objects("Marker") == {}
    _recover(project)
    assert project.row("seed")["status"] == "live"  # nothing proves it gone: back to its status
    plan = project.plan()
    assert [(a["kind"], a["address"]) for a in plan["actions"]] == [("delete", "seed")]
    project.ok("apply", "--yes")
    assert [h["op"] for h in project.marker_history()] == ["create", "delete", "delete"]  # idempotent, twice
    assert project.plan()["actions"] == []
