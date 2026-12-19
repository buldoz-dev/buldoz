"""WP-14, WP-15 (07 § Plain-provider mode; tf-aws step 6, found driving
hashicorp/aws): what a plain provider keeps in its own state.

- WP-14: a provider-planned no-change (``record``, step 5) on a rebuilt row
  makes what is applied known: the next plan is empty, not the same record.
- WP-15: a refresh of a row's object sends ``ReadResource`` the row's last
  provider state and private, as Terraform does — an SDKv2 attribute no API
  holds (the fake's ``config_only:<Attr>``) reads back as set, not null, so a
  program setting it gets no revert on later runs; everything else still
  reads from the cloud (drift is found)."""

from __future__ import annotations

import base64
import shutil
from pathlib import Path

from backend.conftest import REGISTRY
from engine.conftest import CONFIG, PROGRAMS, SECRETS, STACK, Engine

import adapter

from .conftest import BACKEND, INSTANCE, MARKERS, plain_providers
from .test_plain import assert_done, calls_since, last_seq
from .test_tf_provider import quirks, start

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
    assert_done(engine.run(PROGRAM, single="no"))
    assert engine.state()["late"]["data"]["observed"]["Description"] == "spelled"  # the provider's spelling
    store_id = adapter.store_meta(engine.store_path)["store_id"]
    for suffix in ("", "-wal", "-shm"):
        Path(engine.store_path + suffix).unlink(missing_ok=True)
    report = adapter.rebuild(str(engine.program_dir / PROGRAM), stack=STACK, store_path=engine.store_path,
                             providers=engine.providers, registries={"fake": str(REGISTRY)},
                             config={**CONFIG, "single": "no"}, secrets=SECRETS,
                             answers={"secrets": list(SECRETS)}, store_id=store_id)
    assert report["status"] == "rebuilt", report["message"]
    assert engine.state()["late"]["data"]["applied_unknown"] is True

    since = last_seq(control)
    first = engine.run(PROGRAM, single="no")
    assert_done(first)
    assert kinds(first) == {"late": "record"}
    assert calls_since(control, since, op="update") == []  # nothing sent
    assert "applied_unknown" not in engine.state()["late"]["data"]
    assert engine.run(PROGRAM, single="no")["actions"] == []
    assert full_plan(engine, single="no")["actions"] == []


# --------------------------------------------------------------------------- WP-15


def test_wp15_read_sends_the_prior_state_and_private(plain_cloud, control):
    """``BackendClient.observe`` (engine-only ``prior_of``): an attribute only
    the provider's state holds reads back from the prior; without one (a
    state built from the identity: rebuild, import, owner search) it is
    null. The prior never replaces what the cloud answers."""
    client = start(plain_cloud, env=quirks(fake_single=["config_only:Value"]))
    try:
        done = client.apply(BACKEND, INSTANCE, op="create", type_name="fake:Single",
                            desired={"Name": "wp15-1", "Value": "Keep"}, ownership_tags=MARKERS)
        assert done.properties["Value"] == "Keep"  # an apply answers it as planned
        [bare] = client.observe(BACKEND, INSTANCE, [{"type": "fake:Single", "by_ids": [done.identifier]}])
        assert "Value" not in bare["observations"][0]["properties"]

        asked = []

        def prior_of(identifier):
            asked.append(identifier)
            return {"observed": {**done.properties, "Tags": [{"Key": "stale", "Value": "x"}]}, "private": b"p"}

        [slot] = client.observe(BACKEND, INSTANCE, [{"type": "fake:Single", "by_ids": [done.identifier],
                                                     "prior_of": prior_of}])
        props = slot["observations"][0]["properties"]
        assert props["Value"] == "Keep" and asked == [done.identifier]
        assert {t["Key"] for t in props["Tags"]} == set(MARKERS)  # the cloud's tags, not the prior's
        # a prior the schema cannot encode is dropped: the identity alone
        [odd] = client.observe(BACKEND, INSTANCE, [{"type": "fake:Single", "by_ids": [done.identifier],
                                                    "prior_of": lambda _i: {"observed": {"Value": ["a", "list"]}}}])
        assert "Value" not in odd["observations"][0]["properties"]
    finally:
        client.close()


def test_wp15_attribute_only_in_the_provider_state_gets_no_revert(tmp_path, plain_cloud, control):
    """Read by identifier (``fake:Single``) and listed (``fake:TaggedLate``): a
    program setting an attribute no API holds plans nothing on later runs,
    ``refresh`` auto (stale rows) or full. A listed object lacking a value
    the row applied and holds is read again by identifier, with its prior;
    one that lacks nothing is not."""
    engine = make_engine(tmp_path, plain_cloud, fake_single=["config_only:Value"],
                         fake_tagged_late=["config_only:Description"])
    assert_done(engine.run(PROGRAM))
    state = engine.state()
    assert state["kept"]["data"]["observed"]["Value"] == "Keep"
    assert state["late"]["data"]["observed"]["Description"] == "Spelled"

    since = last_seq(control)
    assert full_plan(engine)["actions"] == []
    assert [c["op"] for c in calls_since(control, since, type_name="fake:TaggedLate")] == ["list", "read"]
    assert [c["op"] for c in calls_since(control, since, type_name="fake:Single")] == ["read"]
    assert engine.run(PROGRAM, settings={"refresh": {"max_age": 0}})["actions"] == []
    assert engine.run(PROGRAM)["actions"] == []

    # a value change still goes out, and settles
    assert kinds(engine.run(PROGRAM, plan_only=True, value="Other")) == {"kept": "update"}
    assert_done(engine.run(PROGRAM, value="Other"))
    assert full_plan(engine, value="Other")["actions"] == []

    # bdz refresh writes the observation with the attribute kept
    refreshed = adapter.run(str(engine.program_dir / PROGRAM), stack=engine.stack, store_path=engine.store_path,
                            providers=engine.providers, registries={"fake": str(engine.registry)},
                            config={**CONFIG, "value": "Other"}, secrets=SECRETS,
                            answers={"secrets": list(SECRETS)}, refresh_only=True)
    assert refreshed["status"] == "refreshed", refreshed
    assert engine.state()["kept"]["data"]["observed"]["Value"] == "Other"
    assert full_plan(engine, value="Other")["actions"] == []


def test_wp15_drift_is_still_found(tmp_path, plain_cloud, control):
    """The prior fills only what the provider does not read: a tag changed
    out of band on the object read by identifier is drift, reverted."""
    engine = make_engine(tmp_path, plain_cloud, fake_single=["config_only:Value"])
    assert_done(engine.run(PROGRAM))
    kept = engine.state()["kept"]["data"]
    tags = [t for t in kept["observed"]["Tags"] if t["Key"] != "team"] + [{"Key": "team", "Value": "ops"}]
    control.control("mutate", pid=kept["pid"], patch={"Tags": tags})
    assert kinds(full_plan(engine)) == {"kept": "revert"}
    assert_done(engine.run(PROGRAM, settings={"refresh": {"max_age": 0}}))
    assert full_plan(engine)["actions"] == []


def test_wp15_plan_file_apply_reads_as_the_plan_did(tmp_path, plain_cloud, control):
    """08 § Apply step 5 compares the plan's observation hash with a fresh
    read: both send the row's last provider state, so an acted object
    holding a provider-only attribute is not "changed since plan"."""
    from buldoz_engine.apply import apply_plan
    from buldoz_engine.run import run as engine_run
    from buldoz_store.sqlite import SQLiteStore

    engine = make_engine(tmp_path, plain_cloud, fake_single=["config_only:Value"])
    assert_done(engine.run(PROGRAM))
    store = SQLiteStore.open(engine.store_path)
    try:
        planned = engine_run(str(engine.program_dir / PROGRAM), stack=STACK, store=store, providers=engine.providers,
                             registries={"fake": str(engine.registry)}, project="shop",
                             config={**CONFIG, "team": "ops"}, secrets=SECRETS, answers={"secrets": list(SECRETS)},
                             plan_only=True, plan_dir=str(tmp_path / "plans"))
        assert [a["kind"] for a in planned.actions] == ["update"], planned.actions
        applied = apply_plan(planned.plan_path, store=store, providers=engine.providers, secrets=SECRETS)
    finally:
        store.close()
    assert applied.status == "finished", (applied.status, applied.message, applied.outcomes)
    assert engine.state()["kept"]["data"]["observed"]["Value"] == "Keep"


def test_wp15_refresh_prior_resolves_stored_secrets_as_sc12():
    """``refresh_prior``: an encrypted field decrypted (one that cannot be:
    null), an HMAC null (the identity-only read's value), ``private``
    decoded; no observation, no prior."""
    from buldoz_engine.provider_plan import refresh_prior

    enc = {"$t": "enc", "k": "dk1", "c": "x", "h": "h1", "hk": "k1"}
    row = {"observed": {"Name": "n", "Generated": enc, "Nested": {"Pw": {"$t": "hmac", "k": "k1", "v": "v1"}}},
           "private": base64.b64encode(b"blob").decode()}
    seen = []

    def decrypt(path, item):
        seen.append(tuple(path))
        return "plain"

    prior = refresh_prior(row, decrypt)
    assert prior == {"observed": {"Name": "n", "Generated": "plain", "Nested": {"Pw": None}}, "private": b"blob"}
    assert seen == [("observed", "Generated")]
    assert row["observed"]["Generated"] is enc  # the row is left as it is
    assert refresh_prior(row)["observed"]["Generated"] is None
    assert refresh_prior({"observed": {}}) is None and refresh_prior({}) is None

