"""WP-12, PL-17 (07): plain Terraform providers acquired from a registry,
offline (tf-aws.md build order step 2).

The registry is served in memory, in the provider registry protocol's
format (service discovery, download metadata, ``SHA256SUMS`` and its
detached signature, as recorded from registry.opentofu.org in buldoz-python's
installer tests), signed by a throw-away OpenPGP key made at test time and
trusted through the entry's ``signing_keys``. The "provider" it serves is the
fake, zipped as ``terraform-provider-fake_v<version>``. The installer runs in
this process (its fetch replaced); every ``bdz`` subprocess then runs with
the lock pinned and the copy cached: it makes no registry call (the test
host does not resolve), so a command that needed one would fail."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from backend.conftest import REGISTRY

import buldoz_provider.install as installer
from buldoz_engine.config import ConfigError, load_project

pytestmark = pytest.mark.skipif(shutil.which("gpg") is None, reason="GnuPG not installed")

HOST, SOURCE = "registry.buldoz.test", "registry.buldoz.test/buldoz/fake"
OTHERS = {"darwin_arm64": "a" * 64, "openbsd_386": "b" * 64}  # other platforms SHA256SUMS lists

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
fake = {{ path = "{registry}" }}

[providers.fake]
source = "{source}"
version = "{version}"
signing_keys = ["{fingerprint}"]
env = {{ BULDOZ_FAKE_SOCKET = "{socket}", BULDOZ_FAKE_REGISTRY = "{registry}" }}
"""


class Signer:
    """A throw-away OpenPGP key (ed25519, no passphrase) in its own home."""

    def __init__(self, home: Path):
        home.mkdir(mode=0o700)
        self.base = ["gpg", "--batch", "--no-tty", "--homedir", str(home), "--passphrase", "",
                     "--pinentry-mode", "loopback"]
        subprocess.run([*self.base, "--quick-gen-key", "Buldoz test <wp12@example.test>", "ed25519", "sign",
                        "never"], check=True, capture_output=True, timeout=120)
        out = subprocess.run([*self.base, "--with-colons", "--fingerprint"], check=True, capture_output=True,
                             text=True).stdout
        self.fingerprint = next(line.split(":")[9] for line in out.splitlines() if line.startswith("fpr:"))
        self.armor = subprocess.run([*self.base, "--armor", "--export", self.fingerprint], check=True,
                                    capture_output=True, text=True).stdout

    def sign(self, data: bytes) -> bytes:
        return subprocess.run([*self.base, "--detach-sign", "-o", "-"], input=data, check=True,
                              capture_output=True).stdout


@pytest.fixture(scope="module")
def signer(tmp_path_factory) -> Signer:
    return Signer(tmp_path_factory.mktemp("gpg") / "home")


class Registry:
    """registry.buldoz.test, in memory."""

    def __init__(self, signer: Signer):
        self.signer = signer
        self.files: dict[str, bytes] = {}
        self.fetched: list[str] = []
        self.os_arch = "_".join(installer.current_platform())

    def publish(self, version: str, note: str = "") -> str:
        """Publish the fake as ``version``; returns its zip's sha256."""
        script = (f"#!{sys.executable}\nimport runpy\n"
                  f"runpy.run_module('buldoz_fake.provider', run_name='__main__')\n# {version} {note}\n")
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as zf:
            zf.writestr(f"terraform-provider-fake_v{version}", script)
            zf.writestr("LICENSE", "test fixture\n")
        archive = buffer.getvalue()
        digest = hashlib.sha256(archive).hexdigest()
        release = f"https://dl.buldoz.test/fake/{version}"
        filename = f"terraform-provider-fake_{version}_{self.os_arch}.zip"
        listed = {self.os_arch: digest, **OTHERS}
        sums = "".join(f"{h}  terraform-provider-fake_{version}_{p}.zip\n" for p, h in sorted(listed.items()))
        meta = {
            "protocols": ["5.0"], "os": self.os_arch.split("_")[0], "arch": self.os_arch.split("_")[1],
            "filename": filename, "download_url": f"{release}/{filename}",
            "shasums_url": f"{release}/SHA256SUMS", "shasums_signature_url": f"{release}/SHA256SUMS.sig",
            "shasum": digest,
            "signing_keys": {"gpg_public_keys": [{"key_id": self.signer.fingerprint[-16:],
                                                  "ascii_armor": self.signer.armor}]},
            "packages": {p: {"hashes": [f"zh:{h}"]} for p, h in listed.items()},
        }
        system, arch = self.os_arch.split("_")
        self.files.update({
            f"https://{HOST}/.well-known/terraform.json": json.dumps({"providers.v1": "/v1/providers/"}).encode(),
            f"https://{HOST}/v1/providers/buldoz/fake/{version}/download/{system}/{arch}": json.dumps(meta).encode(),
            f"{release}/{filename}": archive,
            f"{release}/SHA256SUMS": sums.encode(),
            f"{release}/SHA256SUMS.sig": self.signer.sign(sums.encode()),
        })
        return digest

    def fetch(self, url: str) -> bytes:
        self.fetched.append(url)
        if url not in self.files:
            raise OSError(f"offline: {url}")
        return self.files[url]


@pytest.fixture
def cache(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "xdg-cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(root))
    monkeypatch.delenv("BULDOZ_SCHEMA_CACHE", raising=False)
    return root


@pytest.fixture
def registry(signer, monkeypatch, cache) -> Registry:
    served = Registry(signer)
    monkeypatch.setattr(installer, "_get", served.fetch)
    return served


@pytest.fixture
def hashed(monkeypatch) -> list[str]:
    """The files the installer hashes, in order."""
    seen: list[str] = []
    real = installer._sha256_file

    def counting(path):
        seen.append(Path(path).name)
        return real(path)

    monkeypatch.setattr(installer, "_sha256_file", counting)
    return seen


def _use(project, registry: Registry, version: str) -> None:
    (project.root / "buldoz.toml").write_text(TOML.format(
        registry=REGISTRY, socket=project.socket, source=SOURCE, version=version,
        fingerprint=registry.signer.fingerprint), "utf-8")


def _lock(project) -> dict:
    return json.loads((project.root / "buldoz.lock").read_text())["providers"]["fake"]


def _bdz(project, cache: Path, *args: str):
    return project.bdz(*args, env={"XDG_CACHE_HOME": str(cache)})


# --------------------------------------------------------------------------- WP-12


def test_wp12_offline_install_lock_pins_verify_and_prune(project, registry, cache, hashed):
    digest = registry.publish("1.0.0")
    _use(project, registry, "1.0.0")
    with pytest.raises(ConfigError, match="not pinned in buldoz.lock"):
        load_project(project.root, environ={}, locked=True).providers()  # strict: nothing pinned yet

    providers = load_project(project.root, environ={}).providers()  # resolve mode: installs and pins
    key = registry.os_arch
    pin = _lock(project)
    assert pin["source"] == SOURCE and pin["version"] == "1.0.0" and pin["protocols"] == ["5.0"]
    # every platform of the signed SHA256SUMS (openbsd too), this one's executable
    assert pin["hashes"] == {key: f"sha256:{digest}", **{p: f"sha256:{h}" for p, h in OTHERS.items()}}
    assert set(pin["executables"]) == {key}
    assert providers["fake"]["pin"] == providers["fake"]["schema_key"] == f"sha256:{digest}"
    executable = Path(providers["fake"]["binary"])
    assert executable.parent == cache / "buldoz" / "providers" / digest

    # pinned and cached: strict mode makes no registry call and hashes nothing
    registry.fetched.clear()
    hashed.clear()
    again = load_project(project.root, environ={}, locked=True).providers()
    assert again["fake"]["pin"] == f"sha256:{digest}" and registry.fetched == [] and hashed == []

    # the fake, installed, runs a whole apply (resolve mode: pins the fake registry bundle too);
    # no registry call from the subprocess
    applied = _bdz(project, cache, "apply", "--yes")
    assert applied.code == 0, applied.stderr

    # bdz lock verify re-hashes the installed copy
    verified = _bdz(project, cache, "lock", "verify", "--json")
    assert verified.code == 0, verified.stderr
    assert verified.event("lock_verified")["providers"] == {"fake": "verified"}

    # bdz cache prune: keeps what the lock pins (any platform), drops the rest and its cached schema
    other = cache / "buldoz" / "providers" / ("e" * 64)
    other.mkdir()
    (other / "terraform-provider-old").write_bytes(b"old")
    schemas = cache / "buldoz" / "schemas"
    schemas.mkdir(parents=True, exist_ok=True)
    (schemas / f"{'e' * 64}.plain").write_bytes(b"x")
    (schemas / f"{digest}.plain").write_bytes(b"x")
    dry = _bdz(project, cache, "cache", "prune", "--dry-run", "--json")
    assert dry.code == 0 and [Path(p["path"]).name for p in dry.event("cache_pruned")["providers"]] == ["e" * 64]
    assert other.exists()
    pruned = _bdz(project, cache, "cache", "prune", "--json")
    assert pruned.code == 0, pruned.stderr
    assert [Path(s).name for s in pruned.event("cache_pruned")["schemas"]] == [f"{'e' * 64}.plain"]
    assert not other.exists() and executable.is_file() and (schemas / f"{digest}.plain").exists()

    # a modified executable: refused before it starts, by a plan and by lock verify
    executable.parent.chmod(0o755)
    executable.chmod(0o755)
    executable.write_text(executable.read_text() + "# modified\n")
    planned = _bdz(project, cache, "plan", "--locked")
    assert planned.code == 1 and "modified" in planned.stderr, planned.stderr
    assert _bdz(project, cache, "lock", "verify").code == 1


def test_wp12_cache_prune_needs_a_lock(project, cache):
    refused = _bdz(project, cache, "cache", "prune")
    assert refused.code == 1 and "nothing to keep" in refused.stderr


# --------------------------------------------------------------------------- PL-17


def test_pl17_plan_pins_the_lock_hash_of_an_installed_provider(project, registry, cache, control):
    """The plan pins this platform's zip hash from buldoz.lock, not a hash of
    the 815 MB executable; a provider re-pinned between plan and apply is
    refused before it starts."""
    digest = registry.publish("1.0.0")
    _use(project, registry, "1.0.0")
    load_project(project.root, environ={}).providers()
    assert _bdz(project, cache, "apply", "--yes").code == 0

    plan = _bdz(project, cache, "plan", "--json", "--locked", "-c", "v=2")
    assert plan.code == 0, plan.stderr  # changes planned (exit 2 only with --detailed-exitcode)
    path = plan.event("plan")["plan_path"]
    artifact = json.loads(Path(path).read_text())
    assert artifact["inputs"]["providers"]["fake"] == f"sha256:{digest}"
    assert _lock(project)["executables"][registry.os_arch] != f"sha256:{digest}"

    # same pin at apply: applied
    good = _bdz(project, cache, "plan", "--json", "--locked", "-c", "v=3").event("plan")["plan_path"]

    # another release installed and pinned between plan and apply: refused, no call
    newer = registry.publish("1.0.1")
    _use(project, registry, "1.0.1")
    load_project(project.root, environ={}).providers()
    assert _lock(project)["hashes"][registry.os_arch] == f"sha256:{newer}"
    calls = control.control("calls")
    since = calls[-1]["seq"] if calls else 0
    refused = _bdz(project, cache, "apply", good, "--locked")
    assert refused.code == 1 and "provider" in refused.stderr and digest in refused.stderr, refused.stderr
    assert control.control("calls", since=since) == []

    _use(project, registry, "1.0.0")
    load_project(project.root, environ={}).providers()  # pinned back: the cached 1.0.0, no download
    applied = _bdz(project, cache, "apply", good, "--locked")
    assert applied.code == 0, applied.stderr
