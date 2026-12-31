"""`bdz import terraform`'s edits of buldoz.toml and the adoption file's
contract (docs/plan/tf-import.md); the command end to end is
conformance/cli/test_tf_import.py."""

from __future__ import annotations

import tomllib
from importlib import resources
from pathlib import Path

import pytest

from buldoz_engine.config import load_project
from buldoz_engine.tfimport_cli import set_config_key, set_project_adopt

SPECS = Path(__file__).resolve().parents[3] / "docs" / "specs" / "m0"

TOML = '''# a converted project
[project]
name = "app"
stack = "app-{stage}"

[config]
stage = "dev"
default_account = ""  # TODO(bdz convert): the account of provider aws
"aws:region" = "eu-west-1"

[env.prod.config]
stage = "prod"
'''


def test_the_packaged_schema_is_the_spec():
    packaged = resources.files("buldoz_engine").joinpath("schemas/adopt-file.schema.json").read_bytes()
    assert packaged == (SPECS / "adopt-file.schema.json").read_bytes()


def test_config_keys_are_filled_where_the_stack_reads_them():
    base = set_config_key(TOML, "default_account", "000000000001", None)
    assert 'default_account = "000000000001"  # filled by bdz import terraform' in base
    assert "# a converted project" in base and "TODO(bdz convert)" not in base
    assert tomllib.loads(base)["config"]["default_account"] == "000000000001"
    prod = set_config_key(TOML, "default_account", "000000000002", "prod")
    doc = tomllib.loads(prod)
    assert doc["config"]["default_account"] == "" and doc["env"]["prod"]["config"]["default_account"] == "000000000002"
    fresh = set_config_key(TOML, "ops:account", "000000000003", "staging")
    assert tomllib.loads(fresh)["env"]["staging"]["config"]["ops:account"] == "000000000003"
    inline = TOML.replace("[env.prod.config]\nstage = \"prod\"\n", "[env.prod]\nconfig = { stage = \"prod\" }\n")
    with pytest.raises(ValueError):
        set_config_key(inline, "default_account", "000000000002", "prod")


def test_project_adopt_and_its_template(tmp_path):
    text = set_project_adopt(TOML)
    assert tomllib.loads(text)["project"]["adopt"] == "tf-import/{stack}.json"
    (tmp_path / "buldoz.toml").write_text(text)
    project = load_project(tmp_path, env="prod")
    assert project.adopt_file == tmp_path / "tf-import" / "app-prod.json"
    assert project.settings()["adopt_file"] == str(tmp_path / "tf-import" / "app-prod.json")
    (tmp_path / "buldoz.toml").write_text(TOML)
    assert load_project(tmp_path).adopt_file is None
