"""EN-54 (07 § D): the provider implements the registry entries the run uses
(05 § describe, ``registry_entry_hash``). A provider process that loaded
another bundle than the engine (M4: a stale ``buldoz_aws`` install whose
Lambda::Permission entry called ``Id`` read-only, so the SDK dropped the
property the plan sent) is refused before any call. The engine hands every
provider the bundle it uses (``BULDOZ_<KIND>_REGISTRY``), so a project layer
just works; the refusals set the fake to the unlayered bundle explicitly (an
explicit setting wins), as a provider that ignores the engine's would be."""

from __future__ import annotations

from backend.conftest import REGISTRY

from engine.conftest import project_registry, timeouts_overlay

PROGRAM = "changes.py"  # fake:Tagged, fake:Named, fake:Composite


def provider_with_its_own_bundle(engine) -> None:
    spec = engine.providers["fake"]
    engine.providers = {"fake": {**spec, "env": {**spec["env"], "BULDOZ_FAKE_REGISTRY": str(REGISTRY)}}}


def test_en54_provider_serving_another_entry_is_refused_before_any_call(engine, control, tmp_path):
    engine.registry = project_registry(tmp_path, "en54", [timeouts_overlay("fake:Tagged")])
    provider_with_its_own_bundle(engine)
    for result in (engine.plan(PROGRAM), engine.run(PROGRAM)):
        assert result["status"] == "refused", result
        message = result["message"]
        assert message.startswith("provider fake serves registry entry sha256:"), message
        assert "for fake:Tagged, the plan uses sha256:" in message
        assert "the provider and the engine see different provider packages/bundles" in message
    assert control.control("calls") == []
    assert engine.state() == {}


def test_en54_only_the_types_the_run_uses_must_match(engine, control, tmp_path):
    """fake:Slow differs, the program does not use it: the run goes on."""
    engine.registry = project_registry(tmp_path, "en54-unused", [timeouts_overlay("fake:Slow")])
    provider_with_its_own_bundle(engine)
    result = engine.run(PROGRAM)
    assert result["status"] == "finished", result["message"]
    assert engine.plan(PROGRAM)["actions"] == []


def test_en54_rows_of_removed_resources_count(engine, control, tmp_path):
    """A type the program no longer declares but the stack's rows hold (its
    delete is planned) must match too."""
    assert engine.run(PROGRAM)["status"] == "finished"
    engine.program_dir.joinpath("only_named.py").write_text(
        "from buldoz.providers import fake\nfake.Named('dbr', name='dbr-1', target='t1')\n", "utf-8")
    engine.registry = project_registry(tmp_path, "en54-rows", [timeouts_overlay("fake:Composite")])
    provider_with_its_own_bundle(engine)
    result = engine.plan("only_named.py")
    assert result["status"] == "refused" and "for fake:Composite" in result["message"], result


def test_en54_project_layer_without_provider_setting_runs(engine, control, tmp_path):
    """No ``BULDOZ_FAKE_REGISTRY`` in the provider's env: the engine hands
    the provider its layered bundle, the hashes match, the run applies."""
    assert "BULDOZ_FAKE_REGISTRY" not in engine.providers["fake"]["env"]
    engine.registry = project_registry(tmp_path, "en54-layer", [timeouts_overlay("fake:Tagged")])
    assert engine.run(PROGRAM)["status"] == "finished"
    assert engine.plan(PROGRAM)["actions"] == []
