"""CL-08 (07 § CLI): a `source = "buldoz/<name>"` provider runs the copy of
its package the engine found, also through the engine's own `PYTHONPATH`
(not passed to providers, 13 § Provider environment): the M4 case of a
checkout on `PYTHONPATH` over a stale install, where the engine planned
with the checkout's bundle and the provider process ran the install (its
code; its bundle is now the engine's anyway, `BULDOZ_FAKE_REGISTRY`)."""

from __future__ import annotations

import shutil
from pathlib import Path

from engine.conftest import project_registry, timeouts_overlay

import buldoz_fake

TOML = """\
[project]
name = "shop"
entry = "main.py"
stack = "demo-{{stage}}"

[config]
stage = "dev"
"fake:region" = "eu-west-3"
"fake:account" = "000000000001"

[store]
url = "sqlite:.buldoz/state.db"

[registries]
fake = "{version}"

[providers]
fake = {{ source = "buldoz/fake", env = {{ BULDOZ_FAKE_SOCKET = "{socket}" }} }}
"""


def checkout(tmp: Path) -> tuple[Path, str]:
    """A copy of ``buldoz_fake`` (a checkout, ``<root>/packages/fake/src``)
    shipping another bundle than the installed one: the fake bundle with a
    project layer on fake:Tagged, as its ``bundle/`` (what ``[registries]``
    resolves a version to) and as its default registry."""
    bundle = project_registry(tmp, "cl08", [timeouts_overlay("fake:Tagged")])
    root = tmp / "checkout"
    src = root / "packages" / "fake" / "src"
    package = src / "buldoz_fake"
    shutil.copytree(Path(buldoz_fake.__file__).parent, package, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(bundle, package / "bundle")
    shutil.copytree(bundle, root / "docs" / "specs" / "m0" / "fake-registry")  # the copy's DEFAULT_REGISTRY
    # the copy says when a provider process runs it
    provider = package / "provider.py"
    main = 'if __name__ == "__main__":\n'
    source = provider.read_text("utf-8")
    assert source.count(main) == 1
    provider.write_text(source.replace(main, main + f"    Path({str(tmp / 'ran')!r}).touch()\n"), "utf-8")
    return src, "2026.12.0-cl08"


def test_cl08_provider_package_found_through_pythonpath_runs_that_package(project, tmp_path):
    src, version = checkout(tmp_path)
    (project.root / "buldoz.toml").write_text(TOML.format(version=version, socket=project.socket), "utf-8")
    applied = project.bdz("apply", "--yes", env={"PYTHONPATH": str(src)})
    assert applied.code == 0, applied.stderr + applied.stdout
    assert (tmp_path / "ran").exists()  # the provider process imported the checkout
    assert set(project.state()) == {"base", "net/named", "net/other"}
    plan = project.bdz("plan", "--detailed-exitcode", env={"PYTHONPATH": str(src)})
    assert plan.code == 0, plan.stderr + plan.stdout
