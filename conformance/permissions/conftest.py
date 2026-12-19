"""PM-* (07 § PM, 18): `bdz permissions show` run as a subprocess in a CLI
project (cli/conftest.py) against the fake cloud daemon."""

from __future__ import annotations

import shutil

import pytest
from backend.conftest import REGISTRY, control, fake_cloud  # noqa: F401 - fixtures
from cli.conftest import Project

from conftest import FIXTURES

PROGRAMS = FIXTURES / "permissions"


@pytest.fixture
def project(tmp_path, fake_cloud) -> Project:  # noqa: F811 - fixture
    root = tmp_path / "shop"
    root.mkdir()
    proj = Project(root, fake_cloud)
    for program in PROGRAMS.glob("*.py"):
        shutil.copy(program, root / program.name)
    return proj
