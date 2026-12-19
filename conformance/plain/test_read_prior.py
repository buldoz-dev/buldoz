"""WP-14 (07 § Plain-provider mode; tf-aws step 6, found driving
hashicorp/aws): a provider-planned no-change (``record``, step 5) on a
rebuilt row makes what is applied known: the next plan is empty, not the
same record."""

from __future__ import annotations

import shutil
from pathlib import Path

from backend.conftest import REGISTRY
from engine.conftest import CONFIG, PROGRAMS, SECRETS, STACK, Engine

import adapter

from .conftest import plain_providers
from .test_plain import assert_done, calls_since, last_seq
from .test_tf_provider import quirks

PROGRAM = "plain_prior.py"


def kinds(result: dict) -> dict[str, str]:
    return {a["address"]: a["kind"] for a in result["actions"]}


def make_engine(tmp_path: Path, plain_cloud: str, **by_type: list[str]) -> Engine:
    program_dir = tmp_path / "prog"
    shutil.copytree(PROGRAMS, program_dir, ignore=shutil.ignore_patterns("__pycache__"))
    engine = Engine(program_dir, tmp_path / "state.db", plain_cloud)
    engine.providers = plain_providers(plain_cloud)
    engine.providers["fake"]["env"] = {**engine.providers["fake"]["env"], **quirks(**by_type)}
    return engine


def full_plan(engine: Engine, **config: str) -> dict:
    """A plan reading every object (``refresh=full``)."""
    return adapter.run(str(engine.program_dir / PROGRAM), stack=engine.stack, store_path=engine.store_path,
                       providers=engine.providers, registries={"fake": str(engine.registry)},
                       config={**CONFIG, **config}, secrets=SECRETS, answers={"secrets": list(SECRETS)},
                       plan_only=True, refresh="full")


# --------------------------------------------------------------------------- WP-14


def test_wp14_a_record_after_a_rebuild_settles(tmp_path, plain_cloud, control):
    """A rebuilt row (``applied_unknown``) whose observation keeps the
    provider's spelling (StateFunc): the first plan diffs desired against
    observed and the provider plans no change (``record``); the record makes
    what is applied known, so the next plan is empty."""
    engine = make_engine(tmp_path, plain_cloud, fake_tagged_late=["state_func:Description"])
    assert_done(engine.run(PROGRAM))
    assert engine.state()["late"]["data"]["observed"]["Description"] == "spelled"  # the provider's spelling
    store_id = adapter.store_meta(engine.store_path)["store_id"]
    for suffix in ("", "-wal", "-shm"):
        Path(engine.store_path + suffix).unlink(missing_ok=True)
    report = adapter.rebuild(str(engine.program_dir / PROGRAM), stack=STACK, store_path=engine.store_path,
                             providers=engine.providers, registries={"fake": str(REGISTRY)},
                             config=CONFIG, secrets=SECRETS,
                             answers={"secrets": list(SECRETS)}, store_id=store_id)
    assert report["status"] == "rebuilt", report["message"]
    assert engine.state()["late"]["data"]["applied_unknown"] is True

    since = last_seq(control)
    first = engine.run(PROGRAM)
    assert_done(first)
    assert kinds(first) == {"late": "record"}
    assert calls_since(control, since, op="update") == []  # nothing sent
    assert "applied_unknown" not in engine.state()["late"]["data"]
    assert engine.run(PROGRAM)["actions"] == []
    assert full_plan(engine)["actions"] == []
