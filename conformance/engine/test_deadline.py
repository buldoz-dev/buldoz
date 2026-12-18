"""EN-46 (07 § D, proposal): an ``Apply`` lasting longer than an ordinary
provider call. Found on the AWS provider (review of 12-17): a mapping's
``wait`` (a Lambda function settling) keeps the call open for minutes while
the engine gave up after its 30 s gRPC timeout and journaled the create
``failed``: the provider then finished the create, an orphan. The fake models
the slow provider with ``control.latency``; the engine's call timeout is
lowered so the tests stay short."""

from __future__ import annotations

import pytest

from buldoz_engine.backend import BackendClient

PROGRAM = "errors.py"
CALL_TIMEOUT = 1.0  # the engine's ordinary call timeout in these tests (30 s by default)


def by_address(result) -> dict[str, dict]:
    return {o["address"]: o for o in result["outcomes"].values()}


def objects(control, type_name: str, **props) -> list[dict]:
    return [o for o in control.control("objects", type=type_name)
            if all(o["properties"].get(k) == v for k, v in props.items())]


@pytest.fixture
def short_calls(engine):
    """The engine talks to the fake provider with a 1 s call timeout."""
    spec = engine.providers["fake"]
    client = BackendClient("fake", spec["command"], env=spec["env"]).start()
    client._timeout = CALL_TIMEOUT  # after the launch, which needs longer
    engine.providers = {"fake": client}
    yield client
    client.close()


def test_en46_an_apply_slower_than_the_call_timeout_is_waited_for(engine, control, short_calls):
    """No ``lifecycle.timeouts``: the create's deadline is the default one, and
    the call lasts as long as the provider needs within it (plus a margin),
    not the ordinary call timeout."""
    control.control("latency", op="create", seconds=2 * CALL_TIMEOUT)
    result = engine.run(PROGRAM)
    failed = {a: o.get("error") for a, o in by_address(result).items() if o["status"] != "done"}
    assert not failed, failed
    assert len(objects(control, "fake:Named", Name="nk-1")) == 1
    assert result["stats"]["identified_existing"] == 0


def test_en46_a_create_outliving_its_deadline_is_found_not_orphaned(engine, control, short_calls):
    """``timeouts.create`` 1 s, the provider takes 3 s: the call's RPC deadline
    (1 s + one call timeout) passes first. The outcome is unknown, never a
    terminal ``failed``: the executor looks for the object (identify), finds
    the one the provider created, and the row tracks it."""
    control.control("latency", op="create", seconds=3 * CALL_TIMEOUT)
    result = engine.run(PROGRAM, case="slow-create", create_timeout="1s")
    nk = by_address(result)["nk"]
    assert nk["status"] == "done", nk
    assert result["stats"]["identified_existing"] == 1
    [obj] = objects(control, "fake:Named", Name="nk-1")
    assert engine.state()["nk"]["data"]["pid"] == obj["pid"]
    assert engine.info()["open_journal"] == []
    control.control("latency", op="create", seconds=None)
    assert engine.plan(PROGRAM, case="slow-create", create_timeout="1s")["actions"] == []
