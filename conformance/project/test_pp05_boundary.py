"""PP-05 (19 § Conformance): import boundary.

A provider module importing a project file outside the boundary → refused
at load, naming the file and both ways out; stdlib and installed
third-party imports pass (the sample imports ``json``, ``fcntl``, ``uuid``
and the SDK; here also ``grpc``); a ``code`` dir makes its modules
importable and fingerprinted."""

from __future__ import annotations

import json


def _import_shared(project) -> None:
    shared = project.root / "pp_shared"
    shared.mkdir()
    (shared / "naming.py").write_text("def prefix():\n    return 'wh-'\n", "utf-8")
    init = project.root / "providers" / "hooks" / "__init__.py"
    init.write_text("import grpc  # noqa: F401 - installed third-party: fine\n"
                    "from pp_shared import naming  # noqa: F401 - a project file\n" + init.read_text("utf-8"),
                    "utf-8")


def test_pp05_import_outside_the_boundary_is_refused_at_load(project):
    _import_shared(project)
    result = project.bdz("synth", "--out", "/dev/null")
    assert result.code != 0
    message = result.stderr
    assert "ProviderImportOutsideBoundary" in message, message
    assert "providers/hooks/__init__.py imports pp_shared.naming (pp_shared/naming.py)" in message  # the file
    assert "Move it into providers/hooks" in message and 'code = ["pp_shared"]' in message  # both ways out
    assert not (project.root / "buldoz.lock").exists() or "hooks" not in json.loads(
        (project.root / "buldoz.lock").read_text("utf-8")).get("registries", {})


def test_pp05_a_code_dir_is_importable_and_fingerprinted(project):
    _import_shared(project)
    project.write_toml(extra=', code = ["pp_shared"]')
    project.ok("synth", "--out", "/dev/null")
    pin = json.loads((project.root / "buldoz.lock").read_text("utf-8"))["providers"]["hooks"]
    assert pin["code_dirs"] == ["pp_shared"]

    # the code dir is fingerprinted with the boundary
    (project.root / "pp_shared" / "naming.py").write_text("def prefix():\n    return 'hook-'\n", "utf-8")
    refused = project.bdz("synth", "--out", "/dev/null", "--locked")
    assert refused.code != 0 and "changed: code, fingerprint" in refused.stderr
    project.ok("synth", "--out", "/dev/null")
    again = json.loads((project.root / "buldoz.lock").read_text("utf-8"))["providers"]["hooks"]
    assert again["code"] != pin["code"] and again["fingerprint"] != pin["fingerprint"]
