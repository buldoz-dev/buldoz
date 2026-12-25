"""EN-44, EN-45 (07 § D): a type whose reads and lists lag behind its writes
(registry ``observe.lag``, 02 § observe) — what the M4 real-AWS night of
12-16 found on SQS (ListQueues missing a new queue; GetQueueAttributes
reading an old VisibilityTimeout) and KMS (a disabled key read enabled).
The fake models it with ``control.list_lag`` and ``control.lag results``.

EN-57: the same reads trail the write into the next run (S3 lifecycle rules,
real AWS 12-19): observe reads a row again within its type's lag of the
row's ``applied_at``."""

from __future__ import annotations

import time

import adapter
from engine.conftest import CONFIG, SECRETS, observe_lag_overlay, project_registry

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


# --------------------------------------------------------------------------- EN-57

LAG_PROGRAM = "lag.py"


def rereads(control, type_name: str = "fake:Tagged", since: int = 0) -> int:
    """Reads by identifier of ``type_name`` after call ``since`` (the owner
    list reads first): ``by_ids`` lists, a plain provider's ``read``s."""
    return sum(1 for c in control.control("calls")[since:] if c["type"] == type_name and (
        (c["op"] == "list" and c["selector"] == "by_ids") or c["op"] == "read"))


def updates(control, type_name: str = "fake:Tagged", since: int = 0) -> list[dict]:
    return [c for c in control.control("calls")[since:] if c["op"] == "update" and c["type"] == type_name]


def stale_after_update(engine, control, tmp_path, lag: str, reads: int) -> None:
    """``lagging`` created (Size 1, no Labels), then updated (Size 2, Labels
    a): the next ``reads`` reads show it as before the update — Size 1 (the
    old value) and no Labels (absent), what a stale replica answers. The
    fake provider's own read after the update takes the first of them."""
    engine.registry = lagging(tmp_path, "fake:Tagged", lag)
    assert by_address(engine.run(LAG_PROGRAM, size="1"))["lagging"]["status"] == "done"
    control.control("lag", type="fake:Tagged", reads=reads)
    result = engine.run(LAG_PROGRAM, size="2", labels="a")
    assert by_address(result)["lagging"]["status"] == "done"
    assert result["suspects"] == []  # the write's own result was current


def test_en57_a_stale_read_right_after_the_apply_is_read_again(engine, control, tmp_path):
    """The run right after an update reads a stale replica (the owner list,
    then a read by identifier: the old Size, no Labels). Within the type's
    lag of the row's ``applied_at`` the engine reads the object again until it
    agrees: nothing planned, nothing sent (real AWS 12-19: a no-op run right
    after an S3 lifecycle update re-sent the lifecycle step)."""
    stale_after_update(engine, control, tmp_path, "PT30S", reads=3)
    since = len(control.control("calls"))
    result = engine.run(LAG_PROGRAM, size="2", labels="a")
    assert result["status"] == "finished" and result["actions"] == []
    assert updates(control, since=since) == []
    # the provider's read-back and the owner list stale, one stale read by identifier, then the agreeing one
    assert rereads(control, since=since) == 2
    assert engine.plan(LAG_PROGRAM, size="2", labels="a")["actions"] == []


def test_en57_a_plan_reads_again_too(engine, control, tmp_path):
    """``bdz plan`` observes the same way: the stale read is read again and
    the plan is empty (no revert shown, no plan file to apply)."""
    stale_after_update(engine, control, tmp_path, "PT30S", reads=2)
    since = len(control.control("calls"))
    assert engine.plan(LAG_PROGRAM, size="2", labels="a")["actions"] == []
    assert rereads(control, since=since) == 1  # the owner list stale, the first read by identifier agrees


def test_en57_an_object_missing_right_after_its_create_is_read_again(engine, control, tmp_path):
    """A create read back NotFound by the next run (a replica that has not
    seen it yet): within the window it is read again, not planned as
    `deleted outside` and created a second time."""
    engine.registry = lagging(tmp_path, "fake:Tagged")
    control.control("lag", type="fake:Tagged", reads=3)
    assert by_address(engine.run(LAG_PROGRAM, size="1"))["lagging"]["status"] == "done"
    since = len(control.control("calls"))
    assert engine.plan(LAG_PROGRAM, size="1")["actions"] == []
    assert rereads(control, since=since) >= 2
    assert len(creates(control, "fake:Tagged")) == 1


def test_en57_outside_the_window_the_stale_read_is_drift(engine, control, tmp_path):
    """Counter-case: the same stale read once ``applied_at`` + lag has passed
    is drift (the row's write is no longer recent enough to explain it): the
    plan reverts it, with no read again."""
    stale_after_update(engine, control, tmp_path, "PT2S", reads=50)
    time.sleep(2.2)  # applied_at is truncated to the second: the window has closed
    since = len(control.control("calls"))
    [action] = engine.plan(LAG_PROGRAM, size="2", labels="a")["actions"]
    assert action["address"] == "lagging" and action["kind"] == "revert"
    assert rereads(control, since=since) == 0


def test_en57_without_the_declaration_the_stale_read_is_drift(engine, control):
    """Counter-case: a type without ``observe.lag`` reads current by
    declaration, so the stale read is drift at once (what the S3 bucket
    showed before its registry entry declared the lag)."""
    assert by_address(engine.run(LAG_PROGRAM, size="1"))["lagging"]["status"] == "done"
    control.control("lag", type="fake:Tagged", reads=5)
    assert by_address(engine.run(LAG_PROGRAM, size="2", labels="a"))["lagging"]["status"] == "done"
    since = len(control.control("calls"))
    [action] = engine.plan(LAG_PROGRAM, size="2", labels="a")["actions"]
    assert action["kind"] == "revert"
    assert rereads(control, since=since) == 0


def test_en57_a_real_change_within_the_window_waits_it_out(engine, control, tmp_path):
    """A change made out of band seconds after the apply reads exactly like a
    stale replica: the engine reads it again until the window closes, then
    plans from the last read — the drift is reverted, at most a lag late."""
    engine.registry = lagging(tmp_path, "fake:Tagged", "PT3S")
    assert by_address(engine.run(LAG_PROGRAM, size="1"))["lagging"]["status"] == "done"
    assert by_address(engine.run(LAG_PROGRAM, size="2"))["lagging"]["status"] == "done"
    control.control("mutate", pid=engine.state()["lagging"]["data"]["pid"], patch={"Size": 7})
    since = len(control.control("calls"))
    started = time.monotonic()
    [action] = engine.plan(LAG_PROGRAM, size="2")["actions"]
    assert action["kind"] == "revert"
    assert rereads(control, since=since) >= 1
    assert time.monotonic() - started < 10


def test_en57_a_settled_row_costs_no_read_again(engine, control, tmp_path):
    """Within the window, a read that agrees with the row (the replica caught
    up, or no lag at all) is not read again: zero cost in the common case."""
    engine.registry = lagging(tmp_path, "fake:Tagged")
    assert by_address(engine.run(LAG_PROGRAM, size="1"))["lagging"]["status"] == "done"
    assert by_address(engine.run(LAG_PROGRAM, size="2", labels="a"))["lagging"]["status"] == "done"
    since = len(control.control("calls"))
    assert engine.plan(LAG_PROGRAM, size="2", labels="a")["actions"] == []
    assert rereads(control, since=since) == 0


def test_en57_refresh_writes_the_settled_observation(engine, control, tmp_path):
    """``bdz refresh`` observes the same way: the row's observation it writes
    is the agreeing read, not the stale one a later ``--refresh=none`` plan
    or a fresh-row cache would take as drift."""
    stale_after_update(engine, control, tmp_path, "PT30S", reads=3)
    result = adapter.run(str(engine.program_dir / LAG_PROGRAM), stack=engine.stack, store_path=engine.store_path,
                         providers=engine.providers, registries={"fake": str(engine.registry)},
                         config={**CONFIG, "size": "2", "labels": "a"}, secrets=SECRETS,
                         answers={"secrets": list(SECRETS)}, refresh_only=True)
    assert result["status"] == "refreshed"
    observed = engine.state()["lagging"]["data"]["observed"]
    assert observed["Size"] == 2 and observed["Labels"] == ["a"]


# --------------------------------------------------------------------------- EN-58

COMPOSITE_PROGRAM = "lag_composite.py"


def composite_read_back_missing(engine, control, reads: int) -> dict:
    """``lagcomp`` created, then updated in two steps (``encryption``, then
    ``config``) whose ``config`` result lacks ``Encryption``: the provider read
    the object back from a replica that has not got it (the S3 bucket of the
    buldoz-aws nightly of 12-24: its lifecycle rules read none by the cors
    step's read-back), and so do the next ``reads`` reads."""
    assert by_address(engine.run(COMPOSITE_PROGRAM))["lagcomp"]["status"] == "done"
    control.control("missing", type="fake:Composite", property="Encryption", step="config", reads=reads)
    result = engine.run(COMPOSITE_PROGRAM, v="2")
    [action] = result["actions"]
    assert (action["kind"], sorted(action["steps"])) == ("update", ["config", "encryption"])
    assert by_address(result)["lagcomp"]["status"] == "done"
    return result


def test_en58_a_later_step_read_back_keeps_the_earlier_step_values(engine, control, tmp_path):
    """On a lagging type the ``config`` step's read-back answers for what its
    step covers: ``Encryption`` keeps the ``encryption`` step's read-back. No
    suspect, and the row's observation holds what was sent, so the next run,
    reading ``Encryption`` absent within the window, reads again (EN-57)
    instead of taking the absent value as the row's own observation and
    reverting it (the nightly's revert of the lifecycle step)."""
    engine.registry = lagging(tmp_path, "fake:Composite")
    result = composite_read_back_missing(engine, control, reads=2)
    assert result["suspects"] == []
    assert engine.state()["lagcomp"]["data"]["observed"]["Encryption"] == {"Algorithm": "KMS"}
    since = len(control.control("calls"))
    again = engine.run(COMPOSITE_PROGRAM, v="2")
    assert again["status"] == "finished" and again["actions"] == []
    assert updates(control, "fake:Composite", since=since) == []
    assert rereads(control, "fake:Composite", since=since) >= 1
    assert engine.plan(COMPOSITE_PROGRAM, v="2")["actions"] == []


def test_en58_without_the_declaration_the_later_read_back_stands(engine, control):
    """Counter-case: a type without ``observe.lag`` reads current by
    declaration, so the last step's read-back is the row's observation: the
    missing ``Encryption`` is a perpetual-diff suspect, and the next plan,
    reading it absent, reverts it."""
    result = composite_read_back_missing(engine, control, reads=1)
    [suspect] = result["suspects"]
    assert suspect["path"] == ["Encryption"] and suspect["returned"] is None
    assert "Encryption" not in engine.state()["lagcomp"]["data"]["observed"]
    [action] = engine.plan(COMPOSITE_PROGRAM, v="2")["actions"]
    assert (action["kind"], action["steps"]) == ("revert", ["encryption"])
