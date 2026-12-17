"""EN-44, EN-45 (07 § D): a type whose reads and lists lag behind its writes
(registry ``observe.lag``, 02 § observe) — what the M4 real-AWS night of
12-16 found on SQS (ListQueues missing a new queue; GetQueueAttributes
reading an old VisibilityTimeout) and KMS (a disabled key read enabled).
The fake models it with ``control.list_lag`` and ``control.lag results``."""

from __future__ import annotations

import time

from engine.conftest import observe_lag_overlay, project_registry

PROGRAM = "errors.py"


def by_address(result) -> dict[str, dict]:
    return {o["address"]: o for o in result["outcomes"].values()}


def objects(control, type_name: str, **props) -> list[dict]:
    return [o for o in control.control("objects", type=type_name)
            if all(o["properties"].get(k) == v for k, v in props.items())]


def creates(control, type_name: str) -> list[dict]:
    return [c for c in control.control("calls") if c["op"] == "create" and c["type"] == type_name]


def lagging(tmp_path, type_name: str, lag: str = "PT30S"):
    return project_registry(tmp_path, f"lag-{type_name.split(':')[1].lower()}",
                            [observe_lag_overlay(type_name, lag, "EN-44/EN-45: its lists and reads lag")])


# --------------------------------------------------------------------------- EN-44


def test_en44_lost_create_response_waits_for_the_lagging_list(engine, control, tmp_path):
    """A create whose response is lost, on a type found by searches only
    (natural key, ownership tags): the search misses the new object for a
    while. With ``observe.lag`` the executor asks again until it shows (well
    before the window ends): the object is ours, nothing is sent twice."""
    engine.registry = lagging(tmp_path, "fake:Named")
    control.control("list_lag", type="fake:Named", lists=6)
    control.control("lose_response", op="create", type="fake:Named", times=1)
    result = engine.run(PROGRAM)
    outcomes = by_address(result)
    assert outcomes["nk"]["status"] == "done", outcomes["nk"]
    assert len(creates(control, "fake:Named")) == 1
    assert len(objects(control, "fake:Named", Name="nk-1")) == 1
    assert result["stats"]["identified_existing"] == 1 and result["stats"]["lag_waits"] >= 1
    assert engine.state()["nk"]["data"]["status"] == "live"
    assert engine.plan(PROGRAM)["actions"] == []


def test_en44_without_the_declaration_the_lagging_list_reads_as_foreign(engine, control):
    """Counter-case (why the registry says it): without ``observe.lag`` the
    executor sends the create again, gets AlreadyExists, still finds nothing it
    owns and fails the action as a foreign object — its own object."""
    control.control("list_lag", type="fake:Named", lists=6)
    control.control("lose_response", op="create", type="fake:Named", times=1)
    result = engine.run(PROGRAM)
    nk = by_address(result)["nk"]
    assert nk["status"] == "failed" and nk["error"]["class"] == "AlreadyExists"
    assert result["stats"]["lag_waits"] == 0


# --------------------------------------------------------------------------- EN-45


def test_en45_stale_read_back_is_read_again_and_the_fresh_value_kept(engine, control, tmp_path):
    """The provider reads a write back from a stale replica (the write's result
    is the old value). With ``observe.lag`` the post-apply check reads again
    instead of reporting a perpetual-diff suspect, and the row keeps the fresh
    observation (the stale one would be a false drift for whatever reads the
    state before the next refresh)."""
    engine.registry = lagging(tmp_path, "fake:Tagged")
    assert by_address(engine.run(PROGRAM, size="1"))["indep"]["status"] == "done"
    control.control("lag", type="fake:Tagged", reads=3, results=True)
    result = engine.run(PROGRAM, size="2")
    assert by_address(result)["indep"]["status"] == "done"
    assert result["suspects"] == []
    assert result["stats"]["lag_waits"] >= 1
    assert engine.state()["indep"]["data"]["observed"]["Size"] == 2
    assert engine.plan(PROGRAM, size="2")["actions"] == []


def test_en45_without_the_declaration_the_stale_read_back_is_a_suspect(engine, control):
    """Counter-case: the same stale read-back without ``observe.lag`` is reported
    as a perpetual-diff suspect (what the provider's log showed on the night of
    12-16 before the read was understood as lag); the next plan, reading the
    caught-up cloud, is empty."""
    assert by_address(engine.run(PROGRAM, size="1"))["indep"]["status"] == "done"
    control.control("lag", type="fake:Tagged", reads=1, results=True)
    result = engine.run(PROGRAM, size="2")
    assert by_address(result)["indep"]["status"] == "done"
    [suspect] = result["suspects"]
    assert suspect["address"] == "indep" and suspect["path"] == ["Size"]
    assert suspect["sent"] == 2 and suspect["returned"] == 1
    assert engine.plan(PROGRAM, size="2")["actions"] == []


def test_en45_a_normalizer_gap_on_a_lagging_type_is_reported_at_once(engine, control, tmp_path):
    """The write changed the value and it reads back changed, spelled another
    way (no normalizer for it): not a stale replica, so the executor does not
    wait the type's lag (30 s here) before reporting it (review of 12-17)."""
    engine.registry = lagging(tmp_path, "fake:Tagged")
    control.control("respell", type="fake:Tagged", property="Name", how="upper")
    started = time.monotonic()
    result = engine.run(PROGRAM)
    assert by_address(result)["indep"]["status"] == "done"
    assert time.monotonic() - started < 20
    [suspect] = [s for s in result["suspects"] if s["address"] == "indep"]
    assert suspect["path"] == ["Name"] and suspect["returned"] == "INDEP-1"
    assert result["stats"]["lag_waits"] == 0
