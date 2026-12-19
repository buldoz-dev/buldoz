"""Plain Terraform providers are installed against their buldoz.lock pin
(13 § Providers, 06 § Lock file): strict mode refuses what the lock does
not pin, resolve mode records it. The installer itself (hashes, signature,
cache) is tested in buldoz-python; here it is replaced by a fake."""

import json

import pytest

import buldoz_provider.install as installer
from buldoz_engine.config import ConfigError, load_project

SOURCE = "registry.opentofu.org/hashicorp/random"
ZIP = "sha256:" + "a" * 64
EXE = "sha256:" + "b" * 64
OTHER = "sha256:" + "c" * 64


@pytest.fixture
def calls(monkeypatch, tmp_path):
    seen: list[dict] = []
    binary = tmp_path / "terraform-provider-random"
    binary.write_text("")

    def fake_install(source, version, *, expected=None, signing_keys=(), **kwargs):
        seen.append({"source": source, "version": version, "expected": expected, "signing_keys": list(signing_keys)})
        if version == "9.9.9":
            raise installer.InstallError("the registry serves sha256:…, buldoz.lock pins sha256:…")
        return binary, {"source": source, "version": version, "hashes": {"linux_amd64": ZIP, "openbsd_386": OTHER},
                        "executables": {"linux_amd64": EXE}, "protocols": ["5.0"]}

    monkeypatch.setattr(installer, "install", fake_install)
    monkeypatch.setattr(installer, "current_platform", lambda: ("linux", "amd64"))
    return seen


def _project(root, *, version="3.6.3", locked=False, extra=""):
    (root / "buldoz.toml").write_text(
        f'[project]\nstack = "demo"\n[providers]\ntfrandom = {{ source = "{SOURCE}", version = "{version}"{extra} }}\n')
    return load_project(root, environ={}, locked=locked)


def _lock(root):
    return json.loads((root / "buldoz.lock").read_text())


def test_resolve_mode_pins_the_installed_provider(tmp_path, calls):
    providers = _project(tmp_path).providers()
    assert providers["tfrandom"]["binary"].endswith("terraform-provider-random")
    assert providers["tfrandom"]["schema_key"] == ZIP  # this platform's zip names the cached schemas
    assert providers["tfrandom"]["pin"] == ZIP  # and is what a plan pins (no hash of the executable)
    assert calls[0]["expected"] is None
    assert _lock(tmp_path)["providers"] == {"tfrandom": {
        "source": SOURCE, "version": "3.6.3", "protocols": ["5.0"], "hashes": {"linux_amd64": ZIP, "openbsd_386": OTHER},
        "executables": {"linux_amd64": EXE}}}
    _project(tmp_path).providers()
    assert calls[1]["expected"]["hashes"] == {"linux_amd64": ZIP, "openbsd_386": OTHER}  # what the installer checks


def test_strict_mode_refuses_an_unpinned_provider(tmp_path, calls):
    with pytest.raises(ConfigError, match="not pinned in buldoz.lock"):
        _project(tmp_path, locked=True).providers()
    assert calls == [] and not (tmp_path / "buldoz.lock").exists()


def test_strict_mode_installs_against_the_pin_and_writes_nothing(tmp_path, calls):
    _project(tmp_path).providers()
    before = (tmp_path / "buldoz.lock").read_text()
    _project(tmp_path, locked=True).providers()
    assert calls[-1]["expected"]["executables"] == {"linux_amd64": EXE}
    assert (tmp_path / "buldoz.lock").read_text() == before


def test_strict_mode_refuses_a_pin_for_another_version_or_platform(tmp_path, calls, monkeypatch):
    _project(tmp_path).providers()
    with pytest.raises(ConfigError, match="pins .* 3.6.3"):
        _project(tmp_path, version="3.7.0", locked=True).providers()
    monkeypatch.setattr(installer, "current_platform", lambda: ("linux", "arm64"))
    with pytest.raises(ConfigError, match="no linux_arm64 hash"):
        _project(tmp_path, locked=True).providers()


def test_resolve_mode_repins_a_version_change(tmp_path, calls):
    _project(tmp_path).providers()
    _project(tmp_path, version="3.7.0").providers()
    assert calls[-1]["expected"] is None
    assert _lock(tmp_path)["providers"]["tfrandom"]["version"] == "3.7.0"


def test_installer_refusal_and_signing_keys(tmp_path, calls):
    with pytest.raises(ConfigError, match="buldoz.lock pins"):
        _project(tmp_path, version="9.9.9").providers()
    _project(tmp_path, extra=', signing_keys = ["E3E6E43D84CB852EADB0051D0C0AF313E5FD9F80"]').providers()
    assert calls[-1]["signing_keys"] == ["E3E6E43D84CB852EADB0051D0C0AF313E5FD9F80"]
    with pytest.raises(ConfigError, match="signing_keys"):
        _project(tmp_path, extra=', signing_keys = "x"')


def test_a_pinned_client_is_not_hashed(tmp_path):
    """08 § Artifact: an installed provider's plan pin is its lock hash; the
    executable (815 MB for hashicorp/aws) is not read for it."""
    from buldoz_engine.apply import _check_pins
    from buldoz_engine.backend import BackendClient
    from buldoz_engine.planfile import PlanFileError

    missing = str(tmp_path / "not-there")
    assert BackendClient("tfrandom", [missing], pin=ZIP).binary_hash == ZIP
    artifact = {"inputs": {"providers": {"tfrandom": ZIP}}}
    _check_pins(artifact, {"tfrandom": {"command": [missing], "pin": ZIP}}, {"tfrandom"})
    with pytest.raises(PlanFileError, match="the plan was made with"):
        _check_pins(artifact, {"tfrandom": {"command": [missing], "pin": EXE}}, {"tfrandom"})
