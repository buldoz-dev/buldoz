"""Fixtures for FE-* (07-conformance.md § B′): programs under
conformance/fixtures/frontend run through the real synth (adapter.synth)
with the fake registry bundle named in hello."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

import adapter
from conftest import FIXTURES, SPECS

FAKE_BUNDLE = (SPECS / "fake-registry").resolve()
PROGRAMS = FIXTURES / "frontend"
BASE_CONFIG = {"stage": "dev", "count": "41", "flag": "true", "fake:region": "eu-west-3",
               "fake:account": "000000000001", "db_password": {"secret": "env:DB_PASSWORD"}}


def hello_for(config=None, bundle: Path = FAKE_BUNDLE) -> dict:
    root = json.loads((bundle / "manifest.json").read_text())["root"]
    merged = {k: v for k, v in {**BASE_CONFIG, **(config or {})}.items() if v is not None}
    return {"stack": "demo", "project": "shop", "backends": {}, "config": merged,
            "registries": {"fake": {"root": root, "path": str(bundle)}}}


@pytest.fixture
def program_dir(tmp_path) -> Path:
    dest = tmp_path / "prog"
    shutil.copytree(PROGRAMS, dest, ignore=shutil.ignore_patterns("__pycache__", "golden"))
    return dest


@pytest.fixture
def run(program_dir):
    def _run(name: str, config=None, answers=None, bundle: Path = FAKE_BUNDLE, mode="resolve"):
        return adapter.synth(str(program_dir / name), hello=hello_for(config, bundle), answers=answers or {},
                             lock_path=str(program_dir / "buldoz.lock"), mode=mode)

    return _run


@pytest.fixture
def fails(run):
    """Run a program expected to fail; returns (last error log message, its origin)."""

    def _fails(name: str, config=None, bundle: Path = FAKE_BUNDLE):
        with pytest.raises(adapter.SynthFailed) as excinfo:
            run(name, config, bundle=bundle)
        errors = [log for log in excinfo.value.logs if log["level"] == "error"]
        assert errors, (excinfo.value.code, excinfo.value.data, excinfo.value.stderr)
        return errors[-1]["message"], errors[-1]["origin"]

    return _fails
