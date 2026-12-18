"""EN-43 (proposal): ownership tags in the ``map`` format (02
``ownership.tag_format``), end to end through the fake provider.

The AWS provider serves ~130 CloudFormation types whose tag property is a
``{key: value}`` map (``AWS::SSM::Parameter``, ``AWS::Lambda::*``…) through
the buldoz_fake surfaces it reuses (buldoz-aws
docs/plan/m2-cloudcontrol-generic.md). Here ``fake:Tagged`` is rebuilt with
``Tags`` as a map (separate tag API, server-side tag filter) and the engine:
tags on create, plans nothing afterwards, keeps a foreign tag, restores a
removed marker, changes a user tag, rebuilds the row from the markers, and
destroys.
"""

from __future__ import annotations

import copy
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from backend.conftest import REGISTRY, fake_overlay

import adapter
from buldoz_core.registry import Bundle
from buldoz_fake.client import FakeCloudClient
from buldoz_registry import build, layer_from_docs
from engine.conftest import CONFIG, SECRETS, STACK

PROGRAM = '''from buldoz import Config
from buldoz.providers import fake

config = Config()
if config.get("case") != "none":
    fake.Tagged("app", name="map-1", tags={"team": config.get("team") or "core"})
else:
    fake.Provider("default", region="eu-west-3", account="000000000001")
'''


def _map_bundle(out: Path) -> Path:
    """The fake bundle with fake:Tagged's Tags as {key: value}."""
    fixture = Bundle.open(REGISTRY)
    entries = {t: copy.deepcopy(fixture.entry(t)) for t in fixture.types()}
    tagged = entries["fake:Tagged"]
    tagged["schema"]["properties"]["Tags"] = {"type": "object", "additionalProperties": {"type": "string"}}
    tagged["ownership"]["tag_format"] = "map"
    tagged["properties"].pop("/Tags")  # set@1 over [{Key, Value}] does not apply to a map
    tagged["names"] = {k: v for k, v in tagged["names"].items() if not k.startswith("/Tags/")}
    vectors = fixture.side_file("normalizers/vectors.json")
    layer = layer_from_docs("curated", [(e, f"{t}.json") for t, e in entries.items()], vectors)
    build([layer], ns="fake", version="map", out_dir=out)
    return out


@pytest.fixture
def map_engine(tmp_path):
    bundle = _map_bundle(tmp_path / "bundle")
    sock_dir = Path(tempfile.mkdtemp(prefix="tfm-", dir="/tmp"))
    sock = sock_dir / "cloud.sock"
    daemon = subprocess.Popen([sys.executable, "-m", "buldoz_fake.daemon", "--socket", str(sock),
                               "--registry", str(bundle)], stderr=subprocess.PIPE)
    deadline = time.monotonic() + 10
    while True:
        assert daemon.poll() is None, daemon.stderr.read().decode()
        assert time.monotonic() < deadline, "fake cloud daemon did not start"
        try:
            FakeCloudClient(str(sock), timeout=5).close()
            break
        except (FileNotFoundError, ConnectionRefusedError):
            time.sleep(0.02)
    (tmp_path / "prog").mkdir()
    (tmp_path / "prog" / "main.py").write_text(PROGRAM)
    providers = {"fake": {"command": [sys.executable, "-m", "buldoz_fake.provider"],
                          "env": {**os.environ, "BULDOZ_FAKE_SOCKET": str(sock),
                                  "BULDOZ_FAKE_REGISTRY": str(bundle)},
                          "plain_overlay": str(fake_overlay(bundle, tmp_path / "overlay.json"))}}
    common = {"stack": STACK, "providers": providers, "registries": {"fake": str(bundle)}, "secrets": SECRETS,
              "answers": {"secrets": list(SECRETS)}}

    def run(store: str = "state.db", plan_only: bool = False, **config):
        return adapter.run(str(tmp_path / "prog" / "main.py"), store_path=str(tmp_path / store),
                           config={**CONFIG, **config}, plan_only=plan_only, **common)

    def rebuild(store: str, store_id: str):
        return adapter.rebuild(str(tmp_path / "prog" / "main.py"), store_path=str(tmp_path / store),
                               config=dict(CONFIG), store_id=store_id, **common)

    with FakeCloudClient(str(sock)) as control:
        yield run, rebuild, control, tmp_path
    daemon.terminate()
    daemon.wait(timeout=10)
    shutil.rmtree(sock_dir, ignore_errors=True)


def _app(control):
    [obj] = [o for o in control.control("objects") if o["type"] == "fake:Tagged"]
    return obj


def _done(result):
    failed = {o["address"]: (o["status"], o.get("error")) for o in result["outcomes"].values() if o["status"] != "done"}
    assert not failed, failed
    assert result["status"] == "finished"


def test_en43_map_format_ownership_tags(map_engine):
    run, rebuild, control, tmp_path = map_engine
    _done(run())
    tags = _app(control)["properties"]["Tags"]
    assert isinstance(tags, dict)
    assert tags["team"] == "core" and tags["buldoz:address"] == "app" and tags["buldoz:stack"] == STACK
    assert run(plan_only=True)["actions"] == []

    # a foreign tag survives; a removed marker is restored by the next apply
    foreign = {**{k: v for k, v in tags.items() if k != "buldoz:address"}, "owner": "ops"}
    control.control("mutate", pid=_app(control)["pid"], patch={"Tags": foreign})
    _done(run())
    tags = _app(control)["properties"]["Tags"]
    assert tags["buldoz:address"] == "app" and tags["owner"] == "ops"
    assert run(plan_only=True)["actions"] == []

    # a user tag changes through the separate tag API
    result = run(team="platform")
    assert [(a["address"], a["kind"]) for a in result["actions"]] == [("app", "update")]
    _done(result)
    assert _app(control)["properties"]["Tags"]["team"] == "platform"
    calls = {c["op"] for c in control.control("calls")}
    assert "tag" in calls

    # rebuild: a new store finds the object through its map-format markers (by_owner)
    store_id = adapter.store_info(str(tmp_path / "state.db"), STACK)["store_id"]
    report = rebuild("rebuilt.db", store_id)
    assert [r["address"] for r in report["rows"]] == ["app"], report
    assert run(store="rebuilt.db", plan_only=True, team="platform")["actions"] == []

    _done(run(case="none"))
    assert [o for o in control.control("objects") if o["type"] == "fake:Tagged"] == []
