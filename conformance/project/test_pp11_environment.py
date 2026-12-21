"""PP-11 (19 § Conformance): worker environment and identity.

The worker's environment is the allowlist (+ the declared ``pass_env`` /
``env``), never ``BULDOZ_PASSPHRASE`` nor another provider's credentials;
``UpdateCredentials`` is never sent (a ``[credentials.default]`` source
covering every backend leaves the project backend alone — the host would
answer it ``UNIMPLEMENTED``); ``whoami`` answers the static principal
``project:hooks`` and the identity check passes; calls are recorded with
their phase."""

from __future__ import annotations

import fnmatch
import json

from buldoz_engine.environment import PROVIDER_ALLOWLIST

PROGRAM = 'hooks.Webhook("deploy", url="https://a")\n'

# The engine-side secrets of this run: none may reach the worker.
ENGINE_ENV = {
    "AWS_ACCESS_KEY_ID": "AKIAPP11FAKEFAKEFAKE",
    "AWS_SECRET_ACCESS_KEY": "pp11-fake-secret-access-key",
    "BULDOZ_PASSPHRASE": "pp11-fake-passphrase-0123456789",
    "GITHUB_TOKEN": "ghp_pp11fakefakefake",
    "PP_PASSED": "declared",
    "PP_NOT_PASSED": "undeclared",
}

CREDENTIALS = """
[credentials.default]
default = { source = "static", credentials = { access_key_id = "AKIAPP11STATICFAKE", secret_access_key = "pp11-static" } }
"""


def _worker_env(project) -> list[list[str]]:
    return [json.loads(p.read_text("utf-8")) for p in sorted(project.store.glob("env-*.json"))]


def test_pp11_environment_identity_and_phases(project):
    project.write_toml(extra=', pass_env = ["PP_PASSED"]')
    (project.root / "buldoz.toml").write_text((project.root / "buldoz.toml").read_text("utf-8") + CREDENTIALS,
                                              "utf-8")
    project.program(PROGRAM)
    applied = project.bdz("apply", "--yes", "--json", env=ENGINE_ENV)
    assert applied.code == 0, applied.stdout + applied.stderr

    # the environment: the allowlist, the declared pass_env/env, the plugin handshake — nothing else
    seen = _worker_env(project)
    assert seen, "no worker recorded its environment"
    allowed = [*PROVIDER_ALLOWLIST, "PP_PASSED", "PP_RAN_DIR", "PP_STORE", "PP_CALLS", "BULDOZ_HOOKS_REGISTRY",
               "PLUGIN_*", "TF_PLUGIN_MAGIC_COOKIE"]
    for names in seen:
        assert "PP_PASSED" in names
        extra = [n for n in names if not any(fnmatch.fnmatchcase(n, p) for p in allowed)]
        assert extra == [], extra
        assert not {"BULDOZ_PASSPHRASE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN",
                    "PP_NOT_PASSED"} & set(names)
    # (nor their values, anywhere the worker wrote)
    written = b"".join(p.read_bytes() for p in project.store.rglob("*") if p.is_file())
    assert not any(v.encode() in written for k, v in ENGINE_ENV.items() if k != "PP_PASSED")

    # whoami: the static principal, recorded as the run's actor; the identity check passed (the run applied)
    run_id = next(json.loads(line)["run_id"] for line in applied.stdout.splitlines()
                  if line.startswith("{") and json.loads(line).get("run_id"))
    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(str(project.root / ".buldoz" / "state.db"))
    try:
        run = store.get_run(run_id)
    finally:
        store.close()
    assert "project:hooks" in json.dumps(run), run

    # calls carry their phase: the create is an apply call, a later plan's reads observe calls
    calls = project.calls()
    assert {(c["op"], c["phase"]) for c in calls if c["op"] == "create"} == {("create", "apply")}
    project.ok("plan", env=ENGINE_ENV)
    reads = [c for c in project.calls() if c["op"] in ("read", "list")]
    assert reads and {c["phase"] for c in reads} == {"observe"}
