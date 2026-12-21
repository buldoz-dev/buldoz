"""PP-09 (19 § Conformance): secrets.

A ``secret`` ref input reaches the worker only in the apply call (call log:
the sample records whether the value was among each call's arguments), the
row holds the HMAC; a sensitive declared output lands as an ``enc`` field
(sink variant: ``put_secret`` through the sink's backend — the fake — not
the worker); an SC-05-style grep over store, journal, plan files, lock,
logs **and the worker's captured stdout/stderr** (the engine's ``-v`` log
lines: the sample prints and logs the token) finds no plaintext."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from backend.conftest import REGISTRY, control, fake_cloud  # noqa: F401 - fixtures

import adapter

TOKEN = "pp09-token-plaintext-0123456789"
GENERATED = re.compile(rb"sk-[0-9a-f]{32}")  # the sample's generated ApiKey secrets
PASSPHRASE = "pp09-passphrase-0123456789"  # the store keys' KEK: generated outputs are enc fields (15)
ENV = {"PP_TOKEN": TOKEN, "PP_SECRET_SHA": hashlib.sha256(TOKEN.encode()).hexdigest(),
       "BULDOZ_PASSPHRASE": PASSPHRASE}

PROGRAM = ('from buldoz import secret_ref\n'
           'hooks.Webhook("deploy", url="https://{host}", token=secret_ref("env:PP_TOKEN"))\n'
           'hooks.ApiKey("key", name="ci")\n')


def _events(result) -> list[dict]:
    return [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]


def _is(value, tag: str) -> bool:
    return isinstance(value, dict) and value.get("$t") == tag


def _raw_row(project, address: str) -> dict:
    """The stored row (``bdz state show`` renders sensitive values as text)."""
    return adapter.state(str(project.root / ".buldoz" / "state.db"), "demo")[address]["data"]


def _store_bytes(project) -> bytes:
    db = project.root / ".buldoz" / "state.db"
    return b"".join(p.read_bytes() for p in sorted(db.parent.glob(db.name + "*")))


def test_pp09_secret_input_reaches_the_worker_only_at_apply_and_leaks_nowhere(project):
    project.write_toml(extra=', pass_env = ["PP_SECRET_SHA"]')
    project.program(PROGRAM.format(host="a"))
    project.ok("state", "init", "--kek", "passphrase", env=ENV)
    outputs = []

    plan = project.plan("-v", env=ENV)
    outputs.append(json.dumps(plan))
    applied = project.bdz("apply", "--yes", "--json", "-v", plan["plan_path"], env=ENV)
    assert applied.code == 0, applied.stdout + applied.stderr
    outputs += [applied.stdout, applied.stderr]
    project.program(PROGRAM.format(host="b"))  # an update: the token is sent again with it
    second = project.bdz("apply", "--yes", "--json", "-v", env=ENV)
    assert second.code == 0, second.stdout + second.stderr
    outputs += [second.stdout, second.stderr]
    again = project.bdz("plan", "--json", "-v", env=ENV)  # reads only
    outputs += [again.stdout, again.stderr]

    # the call log: the secret only in apply-phase create/update calls of the Webhook
    calls = project.calls()
    carrying = {(c["op"], c["phase"], c["type"]) for c in calls if c.get("secret")}
    assert carrying == {("create", "apply", "hooks:Webhook"), ("update", "apply", "hooks:Webhook")}, calls
    assert any(c["op"] in ("read", "list") and c["phase"] == "observe" and not c["secret"] for c in calls)

    # the rows: the input as its HMAC, the generated output as an enc field
    deploy = _raw_row(project, "deploy")
    assert _is(deploy["applied_inputs"]["token"], "hmac"), deploy["applied_inputs"]
    key = _raw_row(project, "key")
    assert _is(key["observed"]["secret"], "enc"), key["observed"]

    # the worker's output was captured as log lines, redacted
    logs = [e["message"] for out in (applied.stdout, second.stdout) for e in _events_of(out)
            if e.get("event") == "log" and "project provider hooks:" in e.get("message", "")]
    assert any("webhook token <redacted>" in m for m in logs), logs
    assert any("creating a webhook with token <redacted>" in m for m in logs), logs

    # SC-05-style grep: no plaintext token nor generated secret anywhere
    run_ids = [e["run_id"] for out in (applied.stdout, second.stdout) for e in _events_of(out) if e.get("run_id")]
    places = {
        "store": _store_bytes(project),
        "journal": json.dumps([adapter.journal(str(project.root / ".buldoz" / "state.db"), r)
                               for r in sorted(set(run_ids))]).encode(),
        "plans": b"".join(p.read_bytes() for p in (project.root / ".buldoz").rglob("*.json")),
        "lock": (project.root / "buldoz.lock").read_bytes(),
        "output": "".join(outputs).encode(),
    }
    leaks = {name: bool(TOKEN.encode() in blob or PASSPHRASE.encode() in blob or GENERATED.search(blob))
             for name, blob in places.items()}
    assert not any(leaks.values()), leaks


def _events_of(stdout: str) -> list[dict]:
    return [json.loads(line) for line in stdout.splitlines() if line.startswith("{")]


SINK_TOML = """\
[project]
name = "shop"
entry = "main.py"
stack = "demo"

[config]
"fake:region" = "eu-west-3"
"fake:account" = "000000000001"

[store]
url = "sqlite:.buldoz/state.db"

[registries]
fake = {{ path = "{registry}" }}

[providers]
fake = {{ command = ["python", "-m", "buldoz_fake.provider"], env = {{ BULDOZ_FAKE_SOCKET = "{socket}", BULDOZ_FAKE_REGISTRY = "{registry}" }} }}
{hooks}
"""


def test_pp09_sink_goes_through_the_sinks_backend_not_the_worker(project, fake_cloud, control):  # noqa: F811
    from project.conftest import PROVIDER

    hooks = PROVIDER.format(ran=project.ran, store=project.store, calls=project.calls_file, extra="")
    (project.root / "buldoz.toml").write_text(SINK_TOML.format(registry=REGISTRY, socket=fake_cloud, hooks=hooks),
                                              "utf-8")
    (project.root / "main.py").write_text(
        "from buldoz.providers import fake, hooks\n"
        'fake.Single("anchor", name="pp09-anchor", value="v")\n'
        'hooks.ApiKey("key", name="ci", sinks={"secret": "ssm:fake.default@/pp09/key"})\n', "utf-8")
    applied = project.bdz("apply", "--yes", "--json", "-v")
    assert applied.code == 0, applied.stdout + applied.stderr

    row = _raw_row(project, "key")
    value = row["observed"]["secret"]
    assert _is(value, "hmac") and value.get("ref") == "ssm:fake.default@/pp09/key", value
    # put_secret went through the fake (the sink's backend); the worker saw only its own create
    assert "put_secret" in [c["op"] for c in control.control("calls")]
    stored = json.dumps(control.cloud("get_secret", uri="ssm:/pp09/key"))
    assert GENERATED.search(stored.encode())
    assert {c["op"] for c in project.calls()} <= {"create", "read", "list"}
    # and the generated value is nowhere but in the sink
    blob = _store_bytes(project) + applied.stdout.encode() + applied.stderr.encode() + Path(
        project.root / "buldoz.lock").read_bytes()
    assert not GENERATED.search(blob)
