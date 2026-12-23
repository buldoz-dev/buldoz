"""PP-10 (19 § Conformance), Deno half: allowances as Deno's permission flags
(PP5), and PP-02 for the Deno worker.

A ``runtime = "deno"`` project provider's worker is ``deno run <flags>
@buldoz-dev/buldoz/provider-host <declaration> <worker dir>`` (19 § The
worker): the provider process itself, which the engine launches and talks to
like any provider (go-plugin, AutoMTLS, ``buldoz.v1`` and tfplugin6). With a
stand-in for ``deno`` (``BULDOZ_DENO``: a script recording its command line,
then serving a one-type provider through the Python SDK's host, so this runs
where Deno is not installed — CI):

- default (deny-all, 19 § Decisions 2): the command line denies run, ffi and
  sys; the only network access is the worker's own socket; reads only the
  socket, the worker's temp dir, the declaration and the boundary; writes
  only the socket and the temp dir; reads only the go-plugin variables and
  ``TMPDIR``; the environment carries no ``BULDOZ_PASSPHRASE``; each launch
  has its own worker directory;
- declared allowances appear in the flags (``run``, ``net`` hosts or
  ``true``, ``read``/``write`` paths, ``env`` names), and every variable the
  engine passes (``pass_env`` matches, ``env`` keys) is readable without
  ``allow.env``;
- the lock pins ``runtime = "deno <version>"``, ``sdk = "@buldoz-dev/buldoz
  <version>"`` and ``deps`` = ``deno.lock``.

With a real Deno and a buldoz-javascript checkout (``BULDOZ_JAVASCRIPT``, else
a sibling ``buldoz-javascript``; skipped otherwise), the sample provider
(fixtures/project/deno/notes) runs through the engine on the native host: a
full lifecycle; each refusal (run, net, write, read, env) fails the apply
``Fatal`` naming the ``allow`` key, and the declared allowance lets it pass;
passed variables are readable, the host's own are not; a project file
outside the boundary is refused at load (``ProviderImportOutsideBoundary``)
until its directory is listed in ``code``; the TypeScript class compiles to
the entry buldoz-python compiles from the same declaration; and the
contract kit (CF-02) passes against the TypeScript twin of the hooks sample
(fixtures/project/deno/hooks), as PP-02 runs it against the Python host.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import tempfile
from pathlib import Path

import pytest

from conftest import FIXTURES, ROOT

from .conftest import Project

STAND_IN = '''#!{python}
"""A stand-in for ``deno run … @buldoz-dev/buldoz/provider-host <declaration>
<worker>``: records its command line and environment, then serves a Probe
type through the Python SDK's host (the wire protocol the engine speaks)."""
import json, os, sys

if sys.argv[1:] == ["--version"]:
    print("deno 2.9.9 (stand-in)")
    sys.exit(0)

record = {{"argv": sys.argv[1:], "env": dict(os.environ), "cwd": os.getcwd(),
          "worker_tmp": os.path.isdir(os.path.join(sys.argv[-1], "tmp"))}}
with open(os.path.join({records!r}, f"run-{{os.getpid()}}.json"), "w") as f:
    json.dump(record, f)

from buldoz_provider import project
from buldoz_provider.goplugin import serve
from buldoz_provider.host import ProjectHost


class Probe(project.Resource):
    action: project.Input[str]
    probe_id: project.Output[str] = project.output(identifier=True)

    def create(self, desired, ctx):
        return {{"probe_id": "p-" + desired["action"]}}

    def delete(self, identifier, prior, ctx):
        pass


kind = json.load(open(sys.argv[-2]))["kind"]
host = ProjectHost(kind, project.compile_entries([Probe], kind), {{f"{{kind}}:Probe": Probe}})
sys.exit(serve(host.register, versions=(6,)))
'''

HOST = "@buldoz-dev/buldoz/provider-host"
HOST_VARIABLES = ["TF_PLUGIN_MAGIC_COOKIE", "PLUGIN_PROTOCOL_VERSIONS", "PLUGIN_CLIENT_CERT"]


def _deno_project(project: Project, sdk: Path | None = None) -> None:
    """The sample's tree for a Deno provider: a boundary with a ``mod.ts``
    and the project's ``deno.json`` mapping the SDK (``sdk``: a checkout of
    buldoz-javascript; else a stand-in package directory)."""
    boundary = project.root / "providers" / "probe"
    boundary.mkdir(parents=True)
    (boundary / "mod.ts").write_text("// the stand-in does not read it\n", "utf-8")
    if sdk is None:
        sdk = project.root / "sdk"
        (sdk / "src").mkdir(parents=True)
        (sdk / "deno.json").write_text(json.dumps({"name": "@buldoz-dev/buldoz", "version": "9.9.9"}), "utf-8")
        (sdk / "src" / "provider_host.ts").write_text("", "utf-8")
    (project.root / "deno.json").write_text(json.dumps({"imports": {
        "@buldoz-dev/buldoz/provider": str(sdk / "src" / "provider.ts"),
        HOST: str(sdk / "src" / "provider_host.ts"),
    }}), "utf-8")
    (project.root / "main.py").write_text("from buldoz.providers import probe\nprobe.Probe('p', action='none')\n",
                                          "utf-8")


@pytest.fixture
def stand_in(project, tmp_path) -> dict:
    records = tmp_path / "deno-runs"
    records.mkdir()
    script = tmp_path / "bin" / "deno"
    script.parent.mkdir()
    script.write_text(STAND_IN.format(python=sys.executable, records=str(records)), "utf-8")
    script.chmod(0o755)
    _deno_project(project)
    return {"env": {"BULDOZ_DENO": str(script), "BULDOZ_PASSPHRASE": "pp10-never-passed-0123456789"},
            "records": records}


def _runs(records: Path) -> list[dict]:
    return [json.loads(p.read_text("utf-8")) for p in sorted(records.glob("run-*.json"))]


def _flag(argv: list[str], name: str) -> list[str] | None:
    found = [a.split("=", 1)[1].split(",") for a in argv if a.startswith(f"{name}=")]
    return found[0] if found else None


def test_pp10_deno_default_flags_deny_everything(project, stand_in):
    project.write_toml('probe = { project = "providers/probe", runtime = "deno" }')
    (project.root / "deno.lock").write_text('{"version": "5"}\n', "utf-8")
    applied = project.bdz("apply", "--yes", env=stand_in["env"])
    assert applied.code == 0, applied.stdout + applied.stderr

    runs = _runs(stand_in["records"])
    assert len(runs) >= 2, "the stand-in never ran (resolve's Describe, then the run)"
    boundary = str(project.root / "providers" / "probe")
    declaration = str(project.root / ".buldoz" / "providers" / "probe.json")
    workers = set()
    for run in runs:
        argv = run["argv"]
        assert argv[0] == "run" and argv[-3:-1] == [HOST, declaration]
        worker = argv[-1]
        workers.add(worker)
        assert run["worker_tmp"] and Path(worker).parent.name.startswith("trb-")
        for flag in ("--quiet", "--no-prompt", "--cached-only", f"--lock={project.root / 'deno.lock'}", "--frozen",
                     "--deny-run", "--deny-ffi", "--deny-sys", f"--config={project.root / 'deno.json'}"):
            assert flag in argv, flag
        assert not any(a.startswith(("--allow-run", "--allow-ffi", "--allow-sys", "--allow-all", "--allow-import"))
                       or a in ("-A", "--no-lock") for a in argv), argv
        socket_path, tmp = f"{worker}/plugin.sock", f"{worker}/tmp"
        assert _flag(argv, "--allow-net") == [f"unix:{socket_path}"]  # its own socket only
        assert _flag(argv, "--allow-read") == [socket_path, tmp, declaration, boundary]
        assert _flag(argv, "--allow-write") == [socket_path, tmp]
        assert _flag(argv, "--allow-env") == [*HOST_VARIABLES, "TMPDIR"]
        env = run["env"]
        assert env["TMPDIR"] == tmp and env["PLUGIN_CLIENT_CERT"].startswith("-----BEGIN")  # AutoMTLS
        names = set(env)
        assert not {"BULDOZ_PASSPHRASE", "BULDOZ_DENO"} & names
        assert not [n for n in names if n.startswith("PYTHON")]
        assert {"DENO_DIR", "DENO_NO_UPDATE_CHECK", "NO_COLOR"} <= names
    assert len(workers) == len(runs)  # a directory per launch

    lock = json.loads((project.root / "buldoz.lock").read_text("utf-8"))
    pin = lock["providers"]["probe"]
    assert pin["runtime"] == "deno 2.9.9" and pin["sdk"] == "@buldoz-dev/buldoz 9.9.9"
    assert pin["deps"] is not None  # deno.lock
    assert lock["registries"]["probe"]["version"] == pin["fingerprint"]
    rows = project.ok("state", "list", "--json", env=stand_in["env"]).stdout
    assert '"p"' in rows


@pytest.mark.parametrize("declared, expected", [
    ("run = true", "--allow-run"),
    ('net = ["hooks.internal:443", "api.example.com"]', "--allow-net=unix:{socket},hooks.internal:443,api.example.com"),
    ("net = true", "--allow-net"),
])
def test_pp10_deno_declared_run_and_net(project, stand_in, declared, expected):
    project.write_toml(f'probe = {{ project = "providers/probe", runtime = "deno", allow = {{ {declared} }} }}')
    project.ok("apply", "--yes", env=stand_in["env"])
    argv = _runs(stand_in["records"])[-1]["argv"]
    assert expected.format(socket=f"{argv[-1]}/plugin.sock") in argv, argv
    if "run" in declared:
        assert "--deny-run" not in argv
    else:
        assert "--deny-run" in argv
    assert "--deny-ffi" in argv and "--deny-sys" in argv


def test_pp10_deno_declared_paths_and_env(project, stand_in):
    """``allow`` paths and names become flags; a variable the engine passes
    (``pass_env`` match, ``env`` key) is readable without ``allow.env``."""
    project.write_toml('probe = { project = "providers/probe", runtime = "deno", code = ["ops"], '
                       'pass_env = ["PP10_TOKEN", "PP10_UNSET"], env = { PP10_REGION = "eu" }, '
                       'allow = { read = ["data", "/etc/ssl"], write = ["out"], env = ["PP_*", "HOOKS_TOKEN"] } }')
    (project.root / "ops").mkdir()
    project.ok("apply", "--yes", env={**stand_in["env"], "PP10_TOKEN": "t-0123"})
    run = _runs(stand_in["records"])[-1]
    argv = run["argv"]
    reads, writes, envs = (_flag(argv, f) for f in ("--allow-read", "--allow-write", "--allow-env"))
    root = project.root
    assert reads[3:5] == [str(root / "providers" / "probe"), str(root / "ops")]  # the boundary, the code dirs
    assert reads[-2:] == [str(root / "data"), "/etc/ssl"]
    assert writes[-1] == str(root / "out")
    assert envs == [*HOST_VARIABLES, "TMPDIR", "PP10_REGION", "PP10_TOKEN", "PP_*", "HOOKS_TOKEN"]
    assert run["env"]["PP10_TOKEN"] == "t-0123" and run["env"]["PP10_REGION"] == "eu"


def test_pp10_deno_configuration_errors(project, stand_in):
    project.write_toml('probe = { project = "providers/probe", runtime = "deno" }')
    (project.root / "deno.json").unlink()
    refused = project.bdz("plan", env=stand_in["env"])
    assert refused.code != 0 and "needs the project's deno.json" in refused.stderr + refused.stdout

    (project.root / "deno.json").write_text('{"imports": {}}', "utf-8")
    refused = project.bdz("plan", env=stand_in["env"])
    assert refused.code != 0 and "does not map @buldoz-dev/buldoz" in refused.stderr + refused.stdout

    missing = {**stand_in["env"], "BULDOZ_DENO": str(project.root / "no-such-deno")}
    refused = project.bdz("plan", env=missing)
    assert refused.code != 0 and "BULDOZ_DENO" in refused.stderr + refused.stdout
    assert not _runs(stand_in["records"])  # no worker started


# ---------------------------------------------------------------------------- real Deno + buldoz-javascript


def _javascript_repo() -> Path | None:
    for candidate in (os.environ.get("BULDOZ_JAVASCRIPT"), ROOT.parent / "buldoz-javascript"):
        if candidate and (Path(candidate) / "src" / "provider_host.ts").is_file():
            return Path(candidate).resolve()
    return None


def _deno() -> str | None:
    return os.environ.get("BULDOZ_DENO") or shutil.which("deno") or next(
        (str(p) for p in [Path.home() / ".deno" / "bin" / "deno"] if p.is_file()), None)


JS_REPO = _javascript_repo()
DENO = _deno()
needs_deno = pytest.mark.skipif(JS_REPO is None or DENO is None,
                                reason="needs Deno and a buldoz-javascript checkout with provider_host.ts "
                                       "(BULDOZ_JAVASCRIPT)")


class DenoProject:
    """The sample Deno provider (fixtures/project/deno/notes) as ``[providers] notes``."""

    def __init__(self, project: Project):
        self.project = project
        root = project.root
        shutil.copytree(FIXTURES / "project" / "deno" / "notes", root / "providers" / "notes")
        (root / "deno.json").write_text(json.dumps({"imports": {
            "@buldoz-dev/buldoz/provider": str(JS_REPO / "src" / "provider.ts"),
            HOST: str(JS_REPO / "src" / "provider_host.ts"),
        }}), "utf-8")
        self.env = {"BULDOZ_DENO": DENO}
        self.toml()

    def toml(self, allow: str = "", extra: str = "") -> None:
        p = self.project
        line = (f'notes = {{ project = "providers/notes", runtime = "deno", '
                f'env = {{ PP_STORE = "{p.store}", PP_CALLS = "{p.calls_file}" }}, '
                f'allow = {{ env = ["PP_*"], read = ["{p.store}"], write = ["{p.store}", "{p.calls_file}"]'
                f'{", " + allow if allow else ""} }}{extra} }}')
        p.write_toml(line)

    def program(self, body: str) -> None:
        (self.project.root / "main.py").write_text("from buldoz.providers import notes\n" + body, "utf-8")

    def bdz(self, *args: str):
        return self.project.bdz(*args, env=self.env)

    def ok(self, *args: str):
        return self.project.ok(*args, env=self.env)

    def notes(self) -> dict:
        file = self.project.store / "notes.json"
        return json.loads(file.read_text("utf-8")) if file.is_file() else {}


@pytest.fixture
def deno_project(project) -> DenoProject:
    return DenoProject(project)


@needs_deno
def test_pp10_deno_lifecycle(deno_project):
    d = deno_project
    d.program('notes.Note("a", text="hello")\n')
    applied = d.ok("apply", "--yes", "-v")
    assert "project provider notes: INFO buldoz.project.notes: created n-1" in applied.stderr + applied.stdout
    assert d.notes()["n-1"]["text"] == "hello"
    lock = json.loads((d.project.root / "buldoz.lock").read_text("utf-8"))
    assert lock["providers"]["notes"]["runtime"].startswith("deno ")
    assert lock["providers"]["notes"]["sdk"].startswith("@buldoz-dev/buldoz ")
    # the sensitive output is sealed: no plaintext in the store
    digest = d.notes()["n-1"]["digest"]
    assert digest.encode() not in (d.project.root / ".buldoz" / "state.db").read_bytes()

    plan = d.project.plan("--locked", env=d.env)
    assert plan["_code"] == 0 and plan["actions"] == [], plan

    d.program('notes.Note("a", text="bye")\n')
    d.ok("apply", "--yes")
    assert d.notes()["n-1"]["text"] == "bye"

    d.project.edit("notes", "n-1", text="out of band")  # drift, in the provider's own store
    # (a state_only type's fresh rows are served from the cache by the default refresh: read them)
    strict = d.bdz("plan", "--strict", "--refresh", "full")
    assert strict.code == 3 and "drift" in strict.stdout, strict.stdout + strict.stderr
    d.ok("apply", "--yes", "--refresh", "full")
    assert d.notes()["n-1"]["text"] == "bye"

    d.ok("destroy", "--yes")
    assert d.notes() == {}
    phases = {(c["op"], c["phase"]) for c in d.project.calls()}
    assert ("create", "apply") in phases and ("read", "observe") in phases and ("delete", "apply") in phases


REFUSALS = {
    # action: (target, allow key named, declared allowance)
    "run": ("", "allow = { run = true }", "run = true"),
    "net": ("http://127.0.0.1:{port}/", "`allow.net`", 'net = ["127.0.0.1:{port}"]'),
    "write": ("{root}/out/file.txt", "`allow.write`", 'write = ["{store}", "{calls}", "out"]'),
    "read": ("{root}/data/in.txt", "`allow.read`", 'read = ["{store}", "data"]'),
    "env": ("HOOKS_TOKEN", "`allow.env`", 'env = ["PP_*", "HOOKS_TOKEN"]'),
}


@needs_deno
@pytest.mark.parametrize("action", sorted(REFUSALS))
def test_pp10_deno_refusals_name_the_allow_key(deno_project, action):
    d = deno_project
    root = d.project.root
    (root / "out").mkdir()
    (root / "data").mkdir()
    (root / "data" / "in.txt").write_text("x", "utf-8")
    target, named, declared = REFUSALS[action]
    with socket.socket() as probe:  # a free port: connecting is refused (Deno's fetch blocks the low ones)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    fill = {"root": root, "store": d.project.store, "calls": d.project.calls_file, "port": port}
    d.program(f"notes.Probe('p', action={action!r}, target={target.format(**fill)!r})\n")

    refused = d.bdz("apply", "--yes")
    assert refused.code != 0
    message = refused.stdout + refused.stderr
    assert "PermissionError" in message and named in message and "[providers] notes" in message, message
    assert '"p"' not in d.ok("state", "list", "--json").stdout

    # declared: Deno allows it (net: the connection is refused, not the permission)
    key, _, value = declared.partition(" = ")
    base = {"env": '["PP_*"]', "read": f'["{d.project.store}"]', "write": f'["{d.project.store}", "{d.project.calls_file}"]'}
    allow = {**base, key: value.format(**fill)}
    d.project.write_toml(
        f'notes = {{ project = "providers/notes", runtime = "deno", '
        f'env = {{ PP_STORE = "{d.project.store}", PP_CALLS = "{d.project.calls_file}" }}, '
        f'allow = {{ {", ".join(f"{k} = {v}" for k, v in allow.items())} }} }}')
    applied = d.bdz("apply", "--yes")
    message = applied.stdout + applied.stderr
    if action == "net":
        assert "PermissionError" not in message and "raised TypeError: fetch failed" in message, message
    else:
        assert applied.code == 0, message
    if action == "write":
        assert (root / "out" / "file.txt").read_text("utf-8") == "x"


@needs_deno
def test_pp10_deno_errors_keep_their_class_and_secrets_are_redacted(deno_project):
    d = deno_project
    d.program("notes.Probe('p', action='throttled')\n")
    failed = d.bdz("apply", "--yes")
    assert failed.code != 0 and "slow down" in failed.stdout + failed.stderr
    d.program("notes.Probe('s', action='secret')\n")
    d.ok("apply", "--yes", "-v")
    assert b"s3cr3t-value-pp10" not in (d.project.root / ".buldoz" / "state.db").read_bytes()


@needs_deno
def test_pp10_deno_import_boundary(deno_project):
    d = deno_project
    root = d.project.root
    (root / "shared").mkdir()
    (root / "shared" / "colors.ts").write_text('export const DEFAULT = "blue";\n', "utf-8")
    mod = root / "providers" / "notes" / "mod.ts"
    mod.write_text('import { DEFAULT } from "../../shared/colors.ts";\nconsole.error(DEFAULT);\n'
                   + mod.read_text("utf-8"), "utf-8")
    d.program('notes.Note("a", text="hello")\n')
    refused = d.bdz("plan")
    message = refused.stdout + refused.stderr
    assert refused.code != 0
    assert "ProviderImportOutsideBoundary" in message and "shared/colors.ts" in message, message
    assert "providers/notes/mod.ts" in message
    assert "Move it into providers/notes" in message and 'code = ["shared"]' in message

    d.toml(extra=', code = ["shared"]')
    d.ok("plan")


REMOTE = "https://deno.land/x/bdz_pp10_fake@1.0.0/mod.ts"
REMOTE_SOURCE = 'export const COLOR = "green";\n'


@needs_deno
def test_pp10_deno_remote_modules_are_checked_against_deno_lock(deno_project):
    """19 § Import boundary (PP5 open question 4, decided 12-23): the worker
    runs with `--lock=<root>/deno.lock --frozen` — a remote module (here a
    `https://deno.land/x/…` one, put in the run's Deno cache as Deno writes
    it: no network) loads only as the project's deno.lock pins it: refused
    without a deno.lock (local modules need none), loaded with the right
    hash, refused again once the cached copy is tampered with."""
    import hashlib
    from urllib.parse import urlparse

    d = deno_project
    root = d.project.root
    url = urlparse(REMOTE)
    cached = d.project.cache / "deno" / "remote" / "https" / url.netloc / hashlib.sha256(url.path.encode()).hexdigest()
    cached.parent.mkdir(parents=True)
    footer = json.dumps({"headers": {"content-type": "application/typescript"}, "url": REMOTE, "time": 1798000000})

    def cache(source: str) -> None:
        cached.write_text(f"{source}\n// denoCacheMetadata={footer}", "utf-8")

    cache(REMOTE_SOURCE)
    mod = root / "providers" / "notes" / "mod.ts"
    mod.write_text(f'import {{ COLOR }} from "{REMOTE}";\nconsole.error(`remote ${{COLOR}}`);\n'
                   + mod.read_text("utf-8"), "utf-8")
    d.program('notes.Note("a", text="hello")\n')
    refused = d.bdz("plan")
    message = refused.stdout + refused.stderr
    assert refused.code != 0 and "lockfile is out of date" in message, message
    assert "only as the project's deno.lock pins it" in message and "deno install" in message
    assert not (root / "deno.lock").exists()  # --frozen: never written by the worker

    # the project pins it the way a user does: Deno writes deno.lock (from the cache: no network)
    import subprocess

    subprocess.run([DENO, "install", "--quiet", "--cached-only", f"--config={root / 'deno.json'}", "--entrypoint",
                    str(mod)], cwd=root,
                   env={**os.environ, "DENO_DIR": str(d.project.cache / "deno")}, check=True, timeout=120)
    pinned = json.loads((root / "deno.lock").read_text("utf-8"))["remote"]
    assert pinned == {REMOTE: hashlib.sha256(REMOTE_SOURCE.encode()).hexdigest()}
    planned = d.ok("plan", "-v")
    assert "remote green" in planned.stdout + planned.stderr  # loaded, as pinned

    cache(REMOTE_SOURCE.replace("green", "evil"))
    tampered = d.bdz("plan")
    message = tampered.stdout + tampered.stderr
    assert tampered.code != 0 and "Integrity check failed" in message, message
    assert "does not match the project's deno.lock" in message
    assert "remote evil" not in message


PY_TWIN = '''
from buldoz_provider import project


class Note(project.Resource):
    """A note in the provider's own store."""

    text: project.Input[str]
    color: project.Input[str] = project.input(default="blue")
    token: project.Input[str] = project.input(sensitive=True, required=False)
    note_id: project.Output[str] = project.output(identifier=True)
    digest: project.Output[str] = project.output(sensitive=True)

    def create(self, desired, ctx): ...
    def read(self, identifier, ctx): ...
    def update(self, identifier, desired, prior, ctx): ...
    def delete(self, identifier, prior, ctx): ...


class Probe(project.Resource):
    action: project.Input[str]
    target: project.Input[str] = project.input(required=False)
    probe_id: project.Output[str] = project.output(identifier=True)
    secret: project.Output[str] = project.output()

    def create(self, desired, ctx): ...
'''


@needs_deno
def test_pp10_deno_entries_equal_the_python_sdk_entries(deno_project, tmp_path):
    """The same declaration compiles to the same registry entry in both SDKs."""
    from buldoz_provider.project import compile_entries

    d = deno_project
    d.program('notes.Note("a", text="hello")\n')
    d.ok("plan")
    lock = json.loads((d.project.root / "buldoz.lock").read_text("utf-8"))
    bundle = d.project.cache / "buldoz" / "registry" / lock["registries"]["notes"]["root"]
    index = json.loads((bundle / "index.json").read_text("utf-8"))
    deno_entries = {name: json.loads((bundle / "types" / (h.split(":", 1)[1] + ".json")).read_text("utf-8"))
                    for name, h in index.items()}

    namespace: dict = {}
    module = tmp_path / "twin.py"
    module.write_text(PY_TWIN, "utf-8")
    exec(compile(PY_TWIN, str(module), "exec", dont_inherit=True), namespace)  # noqa: S102 - the test's own source
    python_entries = compile_entries([namespace["Note"], namespace["Probe"]], "notes")
    assert deno_entries == python_entries


@needs_deno
def test_pp10_deno_program_uses_a_deno_project_provider(deno_project):
    """``[project] runtime = "deno"``: the provider's runtime defaults to the
    program's, and the TypeScript front-end builds ``b.providers.notes`` from
    the generated bundle like any namespace (19 § Types and the registry)."""
    d = deno_project
    root = d.project.root
    config = json.loads((root / "deno.json").read_text("utf-8"))
    config["imports"].update({"@buldoz-dev/buldoz": str(JS_REPO / "src" / "mod.ts"),
                              "@buldoz-dev/buldoz/synth": str(JS_REPO / "src" / "synth.ts")})
    (root / "deno.json").write_text(json.dumps(config), "utf-8")
    (root / "main.py").unlink()
    (root / "main.ts").write_text('import * as b from "@buldoz-dev/buldoz";\n\n'
                                  'const note = new b.providers.notes.Note("a", { text: "from deno" });\n'
                                  'b.export("note_id", note.noteId);\n', "utf-8")
    d.toml()
    toml = (root / "buldoz.toml").read_text("utf-8")
    toml = toml.replace('entry = "main.py"', 'runtime = "deno"\nentry = "main.ts"').replace('runtime = "deno", ', "", 1)
    (root / "buldoz.toml").write_text(toml, "utf-8")
    assert 'project = "providers/notes", env' in toml  # no runtime key on the provider: the program's
    d.ok("apply", "--yes")
    assert d.notes()["n-1"]["text"] == "from deno"
    lock = json.loads((root / "buldoz.lock").read_text("utf-8"))
    assert lock["providers"]["notes"]["runtime"].startswith("deno ")


@needs_deno
def test_pp10_deno_passed_variables_are_readable_and_the_hosts_are_not(deno_project):
    """19 § Allowances (PP5): a variable the engine passes — a ``pass_env``
    match or an ``env`` key — is readable without ``allow.env``; one it passes
    anyway (its allowlist: ``HOME``) needs ``allow.env``; the go-plugin
    variables the host read are gone before any provider code runs."""
    d = deno_project
    p = d.project
    d.env = {**d.env, "PP10_TOKEN": "t-0123456789"}
    toml = ('notes = {{ project = "providers/notes", runtime = "deno", pass_env = ["PP10_TOKEN"], '
            'env = {{ PP10_REGION = "eu" }}{allow} }}')
    p.write_toml(toml.format(allow=""))
    d.program("notes.Probe('a', action='env', target='PP10_TOKEN')\n"
              "notes.Probe('b', action='env', target='PP10_REGION')\n")
    d.ok("apply", "--yes")

    for target in ("HOME", "PLUGIN_CLIENT_CERT", "TF_PLUGIN_MAGIC_COOKIE"):
        d.program(f"notes.Probe('c', action='env', target={target!r})\n")
        refused = d.bdz("apply", "--yes")
        message = refused.stdout + refused.stderr
        assert refused.code != 0 and f"env access to {target} refused" in message and "`allow.env`" in message, message

    p.write_toml(toml.format(allow=', allow = { env = ["HOME"] }'))
    d.program("notes.Probe('c', action='env', target='HOME')\n")
    d.ok("apply", "--yes")


# ---------------------------------------------------------------------------- PP-02 on the Deno worker


@pytest.fixture(scope="module")
def deno_worker(tmp_path_factory):
    """The TypeScript twin of the hooks sample (fixtures/project/deno/hooks),
    launched as the engine launches a Deno worker (``deno_command``,
    ``worker_launch``, go-plugin ``launch``)."""
    from buldoz_engine.environment import provider_env
    from buldoz_engine.project_providers import deno_command, worker_launch, write_declaration
    from buldoz_provider import launch

    root = tmp_path_factory.mktemp("pp02-deno")
    shutil.copytree(FIXTURES / "project" / "deno" / "hooks", root / "providers" / "hooks")
    (root / "deno.json").write_text(json.dumps({"imports": {
        "@buldoz-dev/buldoz/provider": str(JS_REPO / "src" / "provider.ts"),
        HOST: str(JS_REPO / "src" / "provider_host.ts"),
    }}), "utf-8")
    store = root / "store"
    spec = {"project": "providers/hooks", "runtime": "deno", "allow": {"read": [str(store)], "write": [str(store)]}}
    saved = os.environ.get("BULDOZ_DENO")
    os.environ["BULDOZ_DENO"] = str(DENO)
    socket_dir = tempfile.mkdtemp(prefix="trb-", dir="/tmp")
    try:
        declaration = write_declaration("hooks", spec, root)
        command, env = deno_command("hooks", spec, root, {"PP_STORE": str(store)}, declaration)  # passed: readable
        argv, child_env = worker_launch(command, provider_env(env), socket_dir)
        client = launch(argv, env=child_env, versions=(6,), socket_dir=socket_dir, timeout=60)
    finally:
        if saved is None:
            os.environ.pop("BULDOZ_DENO", None)
        else:
            os.environ["BULDOZ_DENO"] = saved
    try:
        yield client, store
    finally:
        assert client.shutdown() == 0
        shutil.rmtree(socket_dir, ignore_errors=True)


def _contract_checks():
    from buldoz_provider.contract_kit import CHECKS

    return CHECKS


@needs_deno
@pytest.mark.parametrize("check", _contract_checks(), ids=lambda c: c.__name__.removeprefix("check_"))
def test_pp02_deno_contract_kit(check, deno_worker):
    """The contract kit, as PP-02 runs it against the Python host (same
    driver, same sample declarations, same skips)."""
    from buldoz_provider.contract_kit import CheckSkipped, Kit

    from .test_pp02_contract import SampleDriver

    client, store = deno_worker
    try:
        check(Kit(client.channel, SampleDriver(store)))
    except CheckSkipped as exc:
        pytest.skip(f"PP-02 (Deno): {exc}")
    for type_name in ("Webhook", "ApiKey"):
        file = store / f"{type_name}.json"
        assert not file.is_file() or json.loads(file.read_text("utf-8")) == {}


@needs_deno
def test_pp02_deno_twin_declares_the_python_samples_entries(deno_worker):
    """The twin's Describe carries the entries (and hashes) the Python host
    declares for fixtures/project/hooks: the kit checks the same types."""
    from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
    from buldoz_provider.gen.buldoz.v1 import extension_pb2_grpc as pb_grpc
    from buldoz_provider.host import ProjectHost, collect_types, load_boundary
    from buldoz_provider.project import compile_entries

    client, _ = deno_worker
    deno = pb_grpc.ExtensionStub(client.channel).Describe(pb.DescribeRequest(), timeout=30)
    types = collect_types(load_boundary("hooks", FIXTURES / "project" / "hooks"))
    python = ProjectHost("hooks", compile_entries(types, "hooks")).describe()
    assert {n: json.loads(t.entry.json) for n, t in deno.types.items()} == \
        {n: json.loads(t.entry.json) for n, t in python.types.items()}
    assert {n: t.registry_entry_hash for n, t in deno.types.items()} == \
        {n: t.registry_entry_hash for n, t in python.types.items()}
    assert json.loads(deno.config_schema.json) == json.loads(python.config_schema.json)
    # the rest of Describe, field by field (the JSON values compared above: their spacing differs)
    for message in (deno, python):
        message.ClearField("types")
        message.ClearField("config_schema")
    assert deno == python
