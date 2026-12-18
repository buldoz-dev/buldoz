"""Creates whose outcome is uncertain, and failures after a create succeeded
(review of 12-18, 03 § Write protocol, 05 § apply): never a lost object, a
duplicate, or an object deleted while the row tracks it."""

from __future__ import annotations

import pytest

from conftest import EXTENSION_OFF
from engine.conftest import INSTANCE

PROGRAM = "outcome.py"


def by_address(result) -> dict[str, dict]:
    return {o["address"]: o for o in result["outcomes"].values() if o["kind"] != "replace.delete"}


def objects(control, type_name: str) -> list[dict]:
    return control.control("objects", type=type_name)


def creates(control, type_name: str) -> list[dict]:
    return [c for c in control.control("calls") if c["op"] == "create" and c["type"] == type_name]


def assert_done(result):
    failed = {o["id"]: (o["address"], o["status"], o.get("error")) for o in result["outcomes"].values()
              if o["status"] != "done"}
    assert not failed, failed
    assert result["status"] == "finished"


# --------------------------------------------------------------------------- create-before-destroy


def test_cbd_create_retried_after_a_transient_never_takes_the_old_object(engine, control):
    """The lookups after a failed create (identify, a type with no client
    token) must not return the old object, which carries the same address
    markers: it would become the "new" object and be deleted as the old one
    (finding 1). ◆ (simulation finding F5) On this type nothing finds what a
    failed attempt made: the create is not sent again, its entry stays open;
    the next apply's recover abandons it (never the old object), then
    replaces."""
    assert_done(engine.run(PROGRAM, case="cbd"))
    [old] = objects(control, "fake:TaggedLate")
    control.control("fail", op="create", type="fake:TaggedLate", error="Transient", times=1)
    first = engine.run(PROGRAM, case="cbd", trig="b")
    [late] = [o for o in first["outcomes"].values() if o["kind"] == "replace.create"]
    assert late["status"] == "failed" and "stays open" in late["error"]["message"], late
    assert engine.state()["late"]["data"]["pid"] == old["pid"]
    result = engine.run(PROGRAM, case="cbd", trig="b")
    assert result["recovery"]["entries"][0]["resolution"] == "abandoned"
    assert_done(result)
    [new] = objects(control, "fake:TaggedLate")
    assert new["pid"] != old["pid"]
    row = engine.state()["late"]["data"]
    assert (row["pid"], row["status"], row.get("deposed") or []) == (new["pid"], "live", [])
    assert engine.plan(PROGRAM, case="cbd", trig="b")["actions"] == []


def test_cbd_create_with_ambiguous_candidates_is_not_sent_again(engine, control):
    """Two objects besides the old one carry the address's markers: the
    lookup cannot tell which one the first attempt made. The create is not
    sent again (a third candidate) and its entry stays open: recover reports
    it ambiguous and the stack stays blocked."""
    assert_done(engine.run(PROGRAM, case="cbd"))
    [old] = objects(control, "fake:TaggedLate")
    for _ in range(2):
        control.control("create", instance=INSTANCE, type="fake:TaggedLate",
                        properties={"Description": "late-1", "Tags": old["properties"]["Tags"]})
    sent = len(creates(control, "fake:TaggedLate"))
    control.control("fail", op="create", type="fake:TaggedLate", error="Transient", times=1)
    result = engine.run(PROGRAM, case="cbd", trig="b")
    [late] = [o for o in result["outcomes"].values() if o["kind"] == "replace.create"]
    assert late["status"] == "failed" and "stays open" in late["error"]["message"], late
    assert len(creates(control, "fake:TaggedLate")) == sent + 1  # the failed attempt only
    assert len(objects(control, "fake:TaggedLate")) == 3
    [entry] = engine.info()["open_journal"]
    assert (entry["address"], entry["op"]) == ("late", "create")
    row = engine.state()["late"]["data"]
    assert row["pid"] == old["pid"] and row.get("replacing")
    with pytest.raises(RuntimeError, match="recover is blocked"):
        engine.run(PROGRAM, case="cbd", trig="b")
    assert old["pid"] in {o["pid"] for o in objects(control, "fake:TaggedLate")}


# --------------------------------------------------------------------------- after Done


def test_a_sink_write_failing_after_the_create_never_orphans_the_object(engine, control):
    """The create returned Done, then the sink write was refused: the entry
    stays open over the transitional row (never closed `failed`, which
    recover would read as "nothing was made" and the next apply would create
    a duplicate, finding 2). The next apply's recover records the object —
    `tainted`, no sink holds its secret — and the plan replaces it."""
    control.control("fail", op="put_secret", error="Forbidden", times=1)
    result = engine.run(PROGRAM, case="sink")
    res = by_address(result)["res"]
    assert res["status"] == "failed" and "stays open" in res["error"]["message"], res
    [first] = objects(control, "fake:Secretive")
    assert [(e["address"], e["op"]) for e in engine.info()["open_journal"]] == [("res", "create")]
    result = engine.run(PROGRAM, case="sink")
    [entry] = [e for e in result["recovery"]["entries"] if e["op"] == "create"]
    assert entry["resolution"] == "done" and "tainted" in entry["detail"], entry
    assert {a["kind"] for a in result["actions"]} == {"replace.create", "replace.delete"}
    assert result["status"] == "finished", result["outcomes"]
    [now] = objects(control, "fake:Secretive")
    assert now["pid"] != first["pid"]
    row = engine.state()["res"]["data"]
    assert (row["pid"], row["status"]) == (now["pid"], "live")
    assert engine.info()["open_journal"] == []
    assert engine.plan(PROGRAM, case="sink")["actions"] == []


# --------------------------------------------------------------------------- outcome unknown


def test_a_create_whose_polls_fail_stays_open_and_is_recovered(engine, control):
    """The long-running create was accepted (Pending), then every poll
    failed until the create's deadline: whether the operation completes is
    unknown, whatever the type's idempotency (finding 3: a client-token type
    was undone and closed `failed`; the object, made anyway, was created again
    by the next run). The lookup misses it (its lists lag), so the entry stays
    open; the next apply's recover finds it by the journaled identifier. (Polls
    failing before the deadline, with retries spent: the operation is lost and
    the object is read by its identifier, EN-51.)"""
    control.control("lro", type="fake:Slow", polls=3)
    control.control("list_lag", type="fake:Slow", lists=2)
    control.control("fail", op="poll", error="Transient", times=10_000)
    result = engine.run(PROGRAM, case="slow", create_timeout="1s",
                        settings={"max_attempts": 10_000, "retry_base": 0.05, "retry_cap": 0.2})
    slow = by_address(result)["slow"]
    assert slow["status"] == "failed" and "stays open" in slow["error"]["message"], slow
    assert [(e["address"], e["op"]) for e in engine.info()["open_journal"]] == [("slow", "create")]
    [made] = objects(control, "fake:Slow")
    result = engine.run(PROGRAM, case="slow")
    assert [e["resolution"] for e in result["recovery"]["entries"]] == ["done"]
    assert result["status"] == "finished"
    assert [o["pid"] for o in objects(control, "fake:Slow")] == [made["pid"]]
    assert engine.state()["slow"]["data"]["pid"] == made["pid"]


def _drop_row(store_path: str, stack: str, address: str) -> None:
    """The row of ``address`` disappears (a create entry recover abandoned
    while the object was not visible yet), the object stays."""
    import os
    import socket

    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(store_path)
    try:
        lease = store.acquire(stack, "", "exclusive", {"run_id": "test-seed", "host": socket.gethostname(),
                                                       "pid": os.getpid()}, 30.0)
        try:
            row = store.get_resource(stack, address)
            store.delete_resource(stack, address, row.row_version, lease.fence)
        finally:
            store.release(lease)
    finally:
        store.close()


def test_an_object_carrying_the_address_markers_without_a_row_is_adopted_not_duplicated(engine, control):
    """An object made by a create whose outcome was lost carries this
    store's, stack's and address's markers but has no row: the plan adopts it
    (finding 3) instead of creating a second one."""
    assert_done(engine.run(PROGRAM, case="tagged"))
    [made] = objects(control, "fake:Tagged")
    _drop_row(engine.store_path, engine.stack, "tagged")
    plan = engine.plan(PROGRAM, case="tagged")
    assert [(a["kind"], a["address"]) for a in plan["actions"]] == [("adopt", "tagged")]
    assert_done(engine.run(PROGRAM, case="tagged"))
    assert [o["pid"] for o in objects(control, "fake:Tagged")] == [made["pid"]]
    row = engine.state()["tagged"]["data"]
    assert (row["pid"], row["status"]) == (made["pid"], "live")
    assert engine.plan(PROGRAM, case="tagged")["actions"] == []


# --------------------------------------------------------------------------- an error naming the object made


def _create_fails_after_making_its_object(monkeypatch, control, type_name: str, error: str) -> None:
    """The next create of ``type_name`` makes its object, then answers
    ``error`` naming it (``Error.identifier``, 05 § apply). Plain mode: the
    provider's read-back after the create fails, so ``ApplyResourceChange``
    answers the error with the new state (identifier only; simulation, plain
    mode, seed 40: a lagging read-back). The extension has no such path on a
    tag-on-create type (only a create-then-tag type's tag call names its
    object): the engine's client turns the create's answer into the error."""
    if EXTENSION_OFF:
        control.control("fail", op="read", type=type_name, error=error, times=1)
        return
    from buldoz_engine.backend import BackendClient, ProviderError

    apply, left = BackendClient.apply, [1]

    def failing(self, *args, **kwargs):
        done = apply(self, *args, **kwargs)
        if kwargs.get("op") == "create" and kwargs.get("type_name") == type_name and left[0]:
            left[0] -= 1
            raise ProviderError(error, f"injected {error} after the create", code=f"Injected{error}",
                                identifier=done.identifier)
        return done

    monkeypatch.setattr(BackendClient, "apply", failing)


@pytest.mark.parametrize("error", ["NotFound", "Transient"])
def test_a_create_error_naming_its_object_keeps_it_on_a_tag_on_create_type(engine, control, monkeypatch, error):
    """Simulation, plain mode, seed 40: the create of a tag-on-create type
    made its object, then failed naming it (05 § apply, ``identifier``). The
    error's identifier counts for every type, not only a create-then-tag one:
    the row keeps the object (it was dropped, the object orphaned). A
    definite error fails the action with the row ``live``; a retryable one
    has the next attempt update the named object, in the same run. Never
    created again."""
    _create_fails_after_making_its_object(monkeypatch, control, "fake:Parent", error)
    result = engine.run(PROGRAM, case="parent")
    [obj] = objects(control, "fake:Parent")
    row = engine.state()["parent"]["data"]
    assert (row["pid"], row["status"]) == (obj["pid"], "live")
    assert engine.info()["open_journal"] == []
    if error == "NotFound":
        [parent] = by_address(result).values()
        assert parent["status"] == "failed" and parent["error"]["class"] == "NotFound", parent
        assert_done(engine.run(PROGRAM, case="parent"))
    else:
        assert_done(result)
    assert [o["pid"] for o in objects(control, "fake:Parent")] == [obj["pid"]]
    assert len(creates(control, "fake:Parent")) == 1
    assert engine.plan(PROGRAM, case="parent")["actions"] == []
