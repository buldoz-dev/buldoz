"""PP-01 (19 § Conformance): a Python project provider declared with
``project =`` resolves — worker started once for the bundle generation,
entries validated, bundle written and cached, root pinned in IR and lock,
fingerprint in ``providers.<kind>`` — and the front-end builds its classes
from the bundle; building twice from the same code gives the same root, bit
for bit; ``project`` outside the root, or next to ``source``, refused."""

from __future__ import annotations

import json
import shutil
from pathlib import Path


def test_pp01_declaration_resolves_bundles_and_pins(project):
    synth = project.bdz("synth", "--out", "ir.json")
    assert synth.code == 0, synth.stderr + synth.stdout
    first_starts = project.worker_starts
    assert first_starts >= 1

    # The lock pins the project shape and the generated bundle's root (19 § Fingerprint and lock).
    lock = json.loads((project.root / "buldoz.lock").read_text("utf-8"))
    pin = lock["providers"]["hooks"]
    assert pin["project"] == "providers/hooks"
    assert pin["code_dirs"] == [] and pin["deps"] is None
    assert pin["code"].startswith("sha256:") and pin["fingerprint"].startswith("sha256:")
    assert pin["runtime"].startswith("python ") and pin["sdk"].startswith("buldoz-provider ")
    registry = lock["registries"]["hooks"]
    assert registry["version"] == pin["fingerprint"]  # the bundle's version is the fingerprint (11)

    # The bundle is cached by root (11 § Pinning) and pinned in the IR; the
    # front-end built hooks.Webhook / hooks.Marker from it, with the default
    # backend {"kind": "hooks", "config": {}} (19 § Types and the registry).
    (bundle,) = project.bundles()
    assert bundle.name == registry["root"]
    ir = json.loads((project.root / "ir.json").read_text("utf-8"))
    assert ir["registries"]["hooks"] == registry["root"]
    assert ir["backends"] == {"hooks.default": {"kind": "hooks", "config": {}}}
    assert sorted(r["type"] for r in ir["resources"]) == ["hooks:Marker", "hooks:Webhook"]
    index = json.loads((bundle / "index.json").read_text("utf-8"))
    assert sorted(index) == ["hooks:ApiKey", "hooks:Marker", "hooks:Webhook"]

    # Cache hit: the second resolve starts exactly one worker fewer (the
    # bundle generation's one — "worker started once"), and changes nothing.
    again = project.bdz("synth", "--out", "ir2.json")
    assert again.code == 0, again.stderr
    assert project.worker_starts - first_starts == first_starts - 1
    assert json.loads((project.root / "buldoz.lock").read_text("utf-8")) == lock


def test_pp01_same_code_gives_the_same_root_bit_for_bit(project):
    def build(name: str) -> Path:
        project.cache = project.root / name  # fresh cache: force a rebuild
        (project.root / "buldoz.lock").unlink(missing_ok=True)
        result = project.bdz("synth", "--out", "/dev/null")
        assert result.code == 0, result.stderr
        (bundle,) = project.bundles()
        return bundle

    one, two = build("cache-one"), build("cache-two")
    assert one.name == two.name  # same root
    for file in sorted(p.relative_to(one) for p in one.rglob("*") if p.is_file()):
        assert (one / file).read_bytes() == (two / file).read_bytes(), file  # bit for bit


def test_pp01_project_outside_the_root_is_refused(project):
    outside = project.root.parent / "elsewhere"
    shutil.copytree(project.root / "providers" / "hooks", outside, dirs_exist_ok=True)
    project.write_toml('hooks = { project = "../elsewhere" }')
    result = project.bdz("synth", "--out", "/dev/null")
    assert result.code == 1
    assert "outside the project root" in result.stderr
    assert project.worker_starts == 0  # refused before anything ran


def test_pp01_project_next_to_source_is_refused(project):
    project.write_toml('hooks = { project = "providers/hooks", source = "buldoz/hooks" }')
    result = project.bdz("synth", "--out", "/dev/null")
    assert result.code == 1
    assert "exactly one of `source`, `command` or `project`" in result.stderr
    assert project.worker_starts == 0
