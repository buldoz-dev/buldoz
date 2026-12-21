"""RG-07 (post-apply perpetual-diff check), RG-08 (registry pin change
banner, strict mode with an unpinned registry) and RG-10 (nested defaults)
against the fake cloud (07-conformance.md § Registry, 11 § Finding missing
normalizers, § Pinning). Programs: conformance/fixtures/registry/."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
from backend.conftest import REGISTRY, control, fake_cloud  # noqa: F401 - fixtures
from engine.conftest import CONFIG, SECRETS, STACK

import adapter
from buldoz_core import digest
from conftest import FIXTURES, load_json


class Prog:
    def __init__(self, tmp: Path, cloud_socket: str, control):  # noqa: F811
        self.tmp, self.control = tmp, control
        self.store_path = str(tmp / "state.db")
        self.dir = tmp / "prog"
        shutil.copytree(FIXTURES / "registry", self.dir, ignore=shutil.ignore_patterns("__pycache__"))
        self.providers = {"fake": {
            "command": [sys.executable, "-m", "buldoz_fake.provider"],
            "env": {**os.environ, "BULDOZ_FAKE_SOCKET": cloud_socket},  # the engine hands it its bundle
        }}

    def run(self, registry: Path = REGISTRY, program: str = "perpetual.py", **kwargs: Any) -> dict[str, Any]:
        return adapter.run(str(self.dir / program), stack=STACK, store_path=self.store_path,
                           providers=self.providers, registries={"fake": str(registry)}, config=dict(CONFIG),
                           secrets=SECRETS, **kwargs)


@pytest.fixture
def prog(tmp_path, fake_cloud, control) -> Prog:  # noqa: F811
    return Prog(tmp_path, fake_cloud, control)


def _bundle_without_mode_normalizer(tmp: Path) -> Path:
    """The fake bundle + a project layer dropping `case_insensitive@1` on
    fake:Tagged /Mode (built with the registry build tool)."""
    curated = tmp / "curated"
    shutil.copytree(REGISTRY / "types", curated)
    (curated / "normalizers").mkdir()
    shutil.copy(REGISTRY / "normalizers" / "vectors.json", curated / "normalizers" / "vectors.json")
    tagged = load_json(REGISTRY / "types" / (load_json(REGISTRY / "index.json")["fake:Tagged"].split(":")[1] + ".json"))
    project = tmp / "project"
    project.mkdir()
    (project / "Tagged.json").write_text(json.dumps({"type": "fake:Tagged", "properties": {"/Mode": {
        "default": "safe",
        "override": {"base": digest(tagged["properties"]["/Mode"]), "reason": "RG-07: no normalizer bound"}}}}))
    out = tmp / "bundle-no-normalizer"
    adapter.registry_build([("curated", str(curated)), ("project", str(project))], ns="fake",
                           version="2026.12.0-rg07", out_dir=str(out),
                           backend_defaults=adapter.fake_backend_defaults())
    return out


def test_rg07_equivalent_value_without_normalizer_is_a_suspect(prog, tmp_path):
    prog.control.control("respell", type="fake:Tagged", property="Mode", how="upper")
    result = prog.run(registry=_bundle_without_mode_normalizer(tmp_path))
    assert result["status"] == "finished", result["message"]
    [suspect] = result["suspects"]
    assert suspect == {"address": "app", "type": "fake:Tagged", "path": ["Mode"], "sent": "fast",
                       "returned": "FAST"}
    run = adapter.store_info(prog.store_path, STACK, result["run_id"])["run"]
    assert run["summary"]["perpetual_diff_suspects"] == [suspect]


def test_rg07_with_the_normalizer_nothing_is_reported_and_the_next_plan_is_empty(prog):
    prog.control.control("respell", type="fake:Tagged", property="Mode", how="upper")
    result = prog.run()
    assert result["status"] == "finished", result["message"]
    assert result["suspects"] == []
    assert prog.run(plan_only=True)["actions"] == []


def test_rg07_markers_and_unchanged_values_are_not_suspects(prog):
    """Tags (ownership markers included) and plain values the fake returns as
    sent produce no suspect: the check only flags real spelling differences."""
    result = prog.run()
    assert result["suspects"] == []


def test_rg08_registry_change_since_last_apply_shows_a_banner(prog, tmp_path):
    first = prog.run()
    assert first["status"] == "finished" and first["summary"]["warnings"] == []
    rows = adapter.state(prog.store_path, STACK, include_gone=False)
    assert rows["app"]["data"]["registry"] == load_json(REGISTRY / "manifest.json")["root"]

    other = _bundle_without_mode_normalizer(tmp_path)
    plan = prog.run(registry=other, plan_only=True)
    [banner] = plan["summary"]["warnings"]
    assert "registry fake changed since the last apply" in banner["message"]
    assert load_json(REGISTRY / "manifest.json")["root"] in banner["message"]
    assert load_json(other / "manifest.json")["root"] in banner["message"]


def test_rg08_strict_mode_refuses_an_unpinned_registry_and_resolve_pins_it(prog):
    lock = prog.dir / "buldoz.lock"
    refused = prog.run(plan_only=True, mode="strict", lock_path=str(lock))
    assert refused["status"] == "refused"
    assert "registry fake" in refused["message"] and "not pinned" in refused["message"]

    resolved = prog.run(plan_only=True, lock_path=str(lock))
    assert resolved["status"] == "planned"
    pins = json.loads(lock.read_text())["registries"]
    manifest = load_json(REGISTRY / "manifest.json")
    assert pins == {"fake": {"version": manifest["version"], "root": manifest["root"]}}
    assert prog.run(plan_only=True, mode="strict", lock_path=str(lock))["status"] == "planned"


def test_rg08_strict_mode_refuses_a_registry_pinned_to_another_root(prog, tmp_path):
    lock = prog.dir / "buldoz.lock"
    prog.run(plan_only=True, lock_path=str(lock))  # pins the fixture bundle
    refused = prog.run(registry=_bundle_without_mode_normalizer(tmp_path), plan_only=True, mode="strict",
                       lock_path=str(lock))
    assert refused["status"] == "refused" and "is pinned to" in refused["message"]


# --------------------------------------------------------------------------- RG-10


def _bundle_with_nested_default(tmp: Path) -> Path:
    """The fake bundle + a project layer declaring ``/Encryption/Algorithm``'s
    default (a pointer below a top-level property, 02 § properties)."""
    from engine.conftest import project_registry

    return project_registry(tmp, "rg10", [{"type": "fake:Composite", "properties": {
        "/Encryption/Algorithm": {"default": "AES256"}}}])


def test_rg10_a_nested_default_left_out_by_the_cloud_without_the_default_is_a_perpetual_diff(prog):
    """The cloud leaves out a nested key holding its default (AWS Budgets:
    ``ThresholdType: PERCENTAGE``, M4 night of 12-16): without the registry
    default the post-apply check reports it and every plan reverts it as drift."""
    prog.control.control("respell", type="fake:Composite", property="Encryption", how="omit:Algorithm=AES256")
    result = prog.run(program="nested.py")
    assert result["status"] == "finished", result["message"]
    [suspect] = result["suspects"]
    assert suspect["path"] == ["Encryption"] and suspect["sent"] == {"Algorithm": "AES256"}
    assert suspect["returned"] == {}
    assert [(a["kind"], a.get("steps")) for a in prog.run(program="nested.py", plan_only=True)["actions"]] \
        == [("revert", ["encryption"])]


def test_rg10_with_the_nested_default_nothing_is_reported_and_the_next_plan_is_empty(prog, tmp_path):
    prog.control.control("respell", type="fake:Composite", property="Encryption", how="omit:Algorithm=AES256")
    registry = _bundle_with_nested_default(tmp_path)
    result = prog.run(registry=registry, program="nested.py")
    assert result["status"] == "finished", result["message"]
    assert result["suspects"] == []
    assert prog.run(registry=registry, program="nested.py", plan_only=True)["actions"] == []
