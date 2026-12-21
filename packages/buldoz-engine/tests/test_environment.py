"""Child processes get an allowlisted environment, never the engine's whole
one (06 § Process, 13 § Provider environment)."""

import os

import pytest

from buldoz_engine import backend as backend_mod
from buldoz_engine import environment
from buldoz_engine.config import ConfigError, load_project
from buldoz_engine.synth import _scrubbed_env


@pytest.fixture
def engine_env(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("HOME", "/home/someone")
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:3128")
    monkeypatch.setenv("AWS_PROFILE", "dev")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_not-for-providers")
    monkeypatch.setenv("BULDOZ_STORE", "s3://bucket/state")
    monkeypatch.setenv("BULDOZ_CONFIG_DB", "x")
    monkeypatch.setenv("OTHER_TOKEN", "t")


def test_passphrase_is_taken_out_of_the_environment(monkeypatch):
    monkeypatch.setattr(environment, "_passphrase", [None])
    monkeypatch.setenv("BULDOZ_PASSPHRASE", "hunter2-hunter2")
    assert environment.passphrase() == "hunter2-hunter2"
    assert "BULDOZ_PASSPHRASE" not in os.environ
    assert environment.passphrase() == "hunter2-hunter2"  # kept for the rest of the process


def test_provider_env_is_the_allowlist_plus_its_own_env(engine_env, monkeypatch):
    monkeypatch.setenv("BULDOZ_PASSPHRASE", "hunter2-hunter2")
    env = environment.provider_env({"TF_LOG": "debug", "BULDOZ_PASSPHRASE": "leak"})
    assert env["PATH"] == "/usr/bin" and env["HOME"] == "/home/someone" and env["LC_ALL"] == "C.UTF-8"
    assert env["HTTPS_PROXY"] == "http://proxy:3128" and env["TF_LOG"] == "debug"
    for name in ("AWS_PROFILE", "GITHUB_TOKEN", "BULDOZ_STORE", "BULDOZ_CONFIG_DB", "OTHER_TOKEN",
                 "BULDOZ_PASSPHRASE"):
        assert name not in env, name


def test_backend_client_launches_with_the_provider_env(engine_env, monkeypatch):
    seen = {}

    class Stop(Exception):
        pass

    def fake_launch(command, *, env, **kwargs):
        seen.update(env)
        raise Stop

    monkeypatch.setattr(backend_mod, "launch", fake_launch)
    client = backend_mod.BackendClient("fake", ["provider"], env={"EXTRA": "1"})
    with pytest.raises(Stop):
        client.start()
    client.close()
    assert seen["EXTRA"] == "1" and seen["PATH"] == "/usr/bin"
    assert "GITHUB_TOKEN" not in seen and "AWS_PROFILE" not in seen and "BULDOZ_STORE" not in seen


def test_synth_env_has_no_buldoz_variable(engine_env, monkeypatch):
    monkeypatch.setenv("BULDOZ_PASSPHRASE", "hunter2-hunter2")
    env = _scrubbed_env("/tmp/synth", {"BULDOZ_SYNTH_FD": "3"})
    assert set(env) - {"LANG"} == {"PATH", "LC_ALL", "PYTHONHASHSEED", "BULDOZ_SYNTH_TMP", "BULDOZ_SYNTH_FD"}


def _project(tmp_path, providers: str):
    (tmp_path / "buldoz.toml").write_text(f'[project]\nstack = "demo"\n[providers]\n{providers}\n')
    return load_project(tmp_path, environ={})


def test_providers_pass_env_and_aws_default(engine_env, tmp_path):
    project = _project(tmp_path, 'fake = { command = ["prov"], pass_env = ["OTHER_*"], env = { A = "1" } }\n'
                                 'aws = { command = ["aws-prov"] }')
    specs = project.providers()
    assert specs["fake"]["env"] == {"OTHER_TOKEN": "t", "A": "1"}
    assert specs["aws"]["env"] == {}  # a command provider gets no default: list what it needs
    assert environment.default_pass_env("buldoz/aws") == ("AWS_*",)
    assert environment.default_pass_env("registry.opentofu.org/hashicorp/aws") == ("AWS_*",)
    assert environment.default_pass_env("registry.opentofu.org/hashicorp/random") == ()


def test_providers_keep_their_plain_overlay_relative_to_the_project(tmp_path):
    """#40 (multicloud probe G11): ``plain_overlay`` reaches the provider spec
    (it was dropped, so only ``BULDOZ_PLAIN_OVERLAYS`` could name an overlay)."""
    project = _project(tmp_path, 'fake = { command = ["prov"], plain_overlay = "overlays/fake.json" }')
    assert project.providers()["fake"]["plain_overlay"] == str((tmp_path / "overlays" / "fake.json").resolve())


@pytest.mark.parametrize("entry", ['fake = { command = ["p"], plain_overlay = 1 }',
                                   'fake = { command = ["p"], pass_env = "AWS_*" }',
                                   'fake = { command = ["p"], pass_env = [""] }',
                                   'fake = { command = ["p"], env = ["A=1"] }'])
def test_providers_env_settings_are_checked(tmp_path, entry):
    with pytest.raises(ConfigError):
        _project(tmp_path, entry)


def test_buldoz_source_imports_the_package_the_engine_found(engine_env, tmp_path, monkeypatch):
    """13 § Provider environment 4: ``PYTHONPATH`` = the ``sys.path`` entry
    the engine found ``buldoz_<name>`` under (its own PYTHONPATH is not passed)."""
    extra = tmp_path / "extra"
    (extra / "buldoz_zzz").mkdir(parents=True)
    (extra / "buldoz_zzz" / "__init__.py").write_text("")
    (extra / "buldoz_zzz" / "provider.py").write_text("")
    monkeypatch.syspath_prepend(str(extra))
    monkeypatch.setenv("PYTHONPATH", "/somewhere/else")
    root = tmp_path / "project"
    root.mkdir()
    specs = _project(root, 'zzz = { source = "buldoz/zzz" }\n'
                           'yyy = { source = "buldoz/zzz", env = { PYTHONPATH = "/mine" } }').providers()
    assert specs["zzz"]["command"][1:] == ["-m", "buldoz_zzz.provider"]
    assert specs["zzz"]["env"] == {"PYTHONPATH": str(extra.resolve())}
    assert specs["yyy"]["env"] == {"PYTHONPATH": "/mine"}  # the entry's own setting wins
    child = environment.provider_env(specs["zzz"]["env"])
    assert child["PYTHONPATH"] == str(extra.resolve())


def test_import_root_leaves_site_directories_out():
    """A package installed in a site directory: the process finds it there
    anyway, and site-packages on PYTHONPATH would come before the stdlib."""
    import importlib.util

    from buldoz_engine.config import _import_root

    assert _import_root(importlib.util.find_spec("grpc")) is None


def test_registry_env_names_the_engine_bundle_unless_set():
    """05 § describe: each provider gets the bundle the engine uses for its
    namespace; an explicit value in its env wins."""
    assert environment.registry_var("aws") == "BULDOZ_AWS_REGISTRY"
    assert environment.registry_var("tf-random") == "BULDOZ_TF_RANDOM_REGISTRY"
    assert environment.registry_env("fake", "/b", {"A": "1"}) == {"BULDOZ_FAKE_REGISTRY": "/b", "A": "1"}
    assert environment.registry_env("fake", "/b", {"BULDOZ_FAKE_REGISTRY": "/mine"}) == {
        "BULDOZ_FAKE_REGISTRY": "/mine"}
