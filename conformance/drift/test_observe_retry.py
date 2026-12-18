"""EN-55 (07 § Observation, proposal, real AWS 12-18): a read answered
``Transient`` / ``Throttled`` is read again (05 § observe ◆) before the
observation counts as incomplete: one flaky read must not make ``--strict``
refuse. Runs with the extension and in the extension-off run (the plain
provider's per-item partials)."""

from __future__ import annotations

import pytest

from buldoz_engine.backend import BackendClient
from drift.conftest import INSTANCE, assert_done

# short pauses: a plain provider gives no retry_after, the backoff is the engine's
FAST = {"retry_base": 0.001, "retry_cap": 0.01}
THROTTLED = {"class": "Throttled", "code": "ThrottlingException", "retry_after": 0.01}


def incomplete(plan: dict) -> list[str]:
    return [w["message"] for w in plan["summary"]["warnings"] if "incomplete" in w["message"]]


def test_en55_a_transient_read_is_read_again_and_strict_plans(drift):
    assert_done(drift.run())
    drift.control.control("fail", op="read", type="fake:Single", error="Transient")
    seq = drift.seq()
    plan = drift.plan(strict=True, refresh="full", settings=FAST)
    assert plan["status"] == "planned", plan.get("message")
    assert plan["actions"] == [] and incomplete(plan) == []
    assert [c["op"] for c in drift.calls(seq, {"read"}, "fake:Single")] == ["read", "read"]

    # a throttled owner listing too: listed again, complete
    drift.control.control("fail", op="list", type="fake:Tagged", error=THROTTLED)
    plan = drift.plan(strict=True, refresh="full", settings=FAST)
    assert plan["status"] == "planned", plan.get("message")
    assert incomplete(plan) == []


def test_en55_throttled_past_max_attempts_is_incomplete_and_strict_refuses(drift):
    assert_done(drift.run())
    drift.control.control("fail", op="read", type="fake:Single", times=3, error=THROTTLED)
    seq = drift.seq()
    refused = drift.plan(strict=True, refresh="full", settings={**FAST, "max_attempts": 3})
    assert refused["status"] == "refused"
    # the message names the read and why it stayed incomplete
    assert "incomplete observation" in refused["message"]
    assert "fake:Single by_ids: Throttled ThrottlingException after 3 attempts" in refused["message"], \
        refused["message"]
    assert len(drift.calls(seq, {"read"}, "fake:Single")) == 3

    # without --strict: planned, the warning says the same, no absence concluded
    drift.control.control("fail", op="read", type="fake:Single", times=3, error=THROTTLED)
    plan = drift.plan(refresh="full", settings={**FAST, "max_attempts": 3})
    assert plan["actions"] == []
    [warning] = incomplete(plan)
    assert "fake:Single" in warning and "after 3 attempts" in warning

    # the rules are spent: the next strict plan is complete
    assert drift.plan(strict=True, refresh="full", settings=FAST)["status"] == "planned"


@pytest.fixture
def client(drift):
    spec = drift.providers["fake"]
    c = BackendClient("fake", spec["command"], env=spec["env"]).start()
    yield c
    c.close()


def test_en55_only_the_failed_items_are_read_again(drift, client):
    names = ["s0", "s1", "s2", "s3"]
    for name in names:
        drift.control.control("create", instance=INSTANCE, type="fake:Single", properties={
            "Name": name, "Value": "v", "Tags": [{"Key": "buldoz:address", "Value": name}]})
    ids = [{"Name": name} for name in names]
    for failing in ("s0", "s2", "s3"):
        drift.control.control("fail", op="read", type="fake:Single", address=failing, error="Transient")
        seq = drift.seq()
        [slot] = client.observe("fake.main", INSTANCE, [{"type": "fake:Single", "by_ids": ids}])
        assert slot["partial"] == [] and slot["done"], slot
        assert sorted(o["identifier"]["Name"] for o in slot["observations"]) == names
        # one read per item, plus the failed one again: a provider that stops at
        # the failed item (the SDK reads them in order) leaves the rest
        # unanswered, read again with it — never one already answered
        assert len(drift.calls(seq, {"read"}, "fake:Single")) == len(names) + 1, failing
