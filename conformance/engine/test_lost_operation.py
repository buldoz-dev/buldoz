"""EN-51 (proposal, review of 12-18 follow-up): a long-running operation the
provider lost — its token answers a retryable error on every poll (a provider
restarted and forgot the request; Cloud Control's FAILED status with a
retryable ErrorCode). The engine sends the operation again with a new client
token (05 § poll), within the action's deadline and retry budget, and never
makes a second object: a create whose identifier is known is read, not sent
again; one without is sent again only after a lookup found nothing, and only
for a type whose objects prove they are this address's."""

from __future__ import annotations

PROGRAM = "outcome.py"
FAST = {"max_attempts": 2, "retry_base": 0.01}


def by_address(result) -> dict[str, dict]:
    return {o["address"]: o for o in result["outcomes"].values()}


def objects(control, type_name: str) -> list[dict]:
    return control.control("objects", type=type_name)


def calls(control, op: str, type_name: str) -> list[dict]:
    return [c for c in control.control("calls") if c["op"] == op and c["type"] == type_name]


def assert_done(result):
    failed = {o["address"]: (o["status"], o.get("error")) for o in result["outcomes"].values()
              if o["status"] != "done"}
    assert not failed, failed
    assert result["status"] == "finished"


def entry_of(engine, result, address: str, op: str) -> dict:
    [entry] = [e for e in engine.journal(result["run_id"]) if e["address"] == address and e["op"] == op]
    return entry


def assert_converged(engine, control, type_name: str, address: str, **config) -> None:
    [obj] = objects(control, type_name)
    row = engine.state()[address]["data"]
    assert (row["pid"], row["status"]) == (obj["pid"], "live")
    assert engine.info()["open_journal"] == []
    assert engine.plan(PROGRAM, **config)["actions"] == []


# --------------------------------------------------------------------------- create


def test_en51_lost_create_without_identifier_is_sent_again_with_a_new_token(engine, control):
    """The lost create left nothing and its Pending named no object: the
    lookup finds nothing, the create is sent again with another client token,
    journaled before the call."""
    control.control("lose_operation", op="create", type="fake:Slow", outcome="fails", anonymous=True)
    result = engine.run(PROGRAM, case="slow", settings=FAST)
    assert_done(result)
    sent = calls(control, "create", "fake:Slow")
    assert len(sent) == 2 and sent[0]["client_token"] != sent[1]["client_token"]
    entry = entry_of(engine, result, "slow", "create")
    assert entry["status"] == "done"
    assert [r["client_token"] for r in entry["resends"]] == [sent[1]["client_token"]]
    assert entry["resends"][0]["after"]["class"] == "Transient"
    assert entry["intent"]["client_token"] == sent[0]["client_token"]
    assert result["stats"]["resends"] == 1
    assert_converged(engine, control, "fake:Slow", "slow", case="slow")


def test_en51_lost_create_whose_object_exists_is_found_never_duplicated(engine, control):
    """The lost create went on in the cloud (the provider only forgot it) and
    its Pending named no object: the lookup before a re-send finds it by its
    markers; the create is not sent again — one object."""
    control.control("lose_operation", op="create", type="fake:Slow", outcome="completes", anonymous=True)
    result = engine.run(PROGRAM, case="slow", settings=FAST)
    assert_done(result)
    assert len(calls(control, "create", "fake:Slow")) == 1
    assert result["stats"]["resends"] == 0
    assert_converged(engine, control, "fake:Slow", "slow", case="slow")


def test_en51_lost_create_with_its_identifier_is_read_not_sent_again(engine, control):
    """The Pending named the object: the create is never sent again. Read by
    its identifier: present, it is the result (the same run records it) —
    even while searches miss it (its lists lag), which would leave a lost
    create's lookup empty-handed."""
    control.control("list_lag", type="fake:Slow", lists=5)
    control.control("lose_operation", op="create", type="fake:Slow", outcome="completes")
    result = engine.run(PROGRAM, case="slow", settings=FAST)
    assert_done(result)
    assert len(calls(control, "create", "fake:Slow")) == 1
    assert result["stats"]["resends"] == 0
    assert_converged(engine, control, "fake:Slow", "slow", case="slow")


def test_en51_lost_create_whose_named_object_is_absent_stays_open(engine, control):
    """The Pending named an object that is not there (the operation failed,
    or it is not visible yet): the create is not sent again, its outcome is
    unknown — the entry stays open; the next apply's recover concludes, then
    the plan creates it once."""
    control.control("lose_operation", op="create", type="fake:Slow", outcome="fails")
    result = engine.run(PROGRAM, case="slow", settings=FAST)
    slow = by_address(result)["slow"]
    assert slow["status"] == "failed" and "stays open" in slow["error"]["message"], slow
    assert len(calls(control, "create", "fake:Slow")) == 1
    assert [(e["address"], e["op"]) for e in engine.info()["open_journal"]] == [("slow", "create")]
    result = engine.run(PROGRAM, case="slow")
    assert [e["resolution"] for e in result["recovery"]["entries"]] == ["abandoned"]
    assert_done(result)
    assert len(calls(control, "create", "fake:Slow")) == 2
    assert_converged(engine, control, "fake:Slow", "slow", case="slow")


def test_en51_lost_create_of_a_type_without_markers_is_not_sent_again(engine, control):
    """No identifier and nothing to tell a second object from the one the
    lost create may have made (a tagless client-token type): never sent
    again; the entry stays open for recover."""
    control.control("lro", type="fake:Opaque", polls=1, ops=["create"])
    control.control("lose_operation", op="create", type="fake:Opaque", outcome="fails", anonymous=True)
    result = engine.run(PROGRAM, case="opaque", settings=FAST)
    opaque = by_address(result)["opaque"]
    assert opaque["status"] == "failed" and "not sent again" in opaque["error"]["message"], opaque
    assert len(calls(control, "create", "fake:Opaque")) == 1
    assert [(e["address"], e["op"]) for e in engine.info()["open_journal"]] == [("opaque", "create")]


def test_en51_re_sends_are_bounded_by_the_retry_budget(engine, control):
    """Every send of the create is lost: at most ``max_attempts`` re-sends,
    then the create's outcome is unknown (entry open), no object left."""
    control.control("lose_operation", op="create", type="fake:Slow", outcome="fails", anonymous=True, times=99)
    result = engine.run(PROGRAM, case="slow", settings=FAST)
    slow = by_address(result)["slow"]
    assert slow["status"] == "failed" and "stays open" in slow["error"]["message"], slow
    assert len(calls(control, "create", "fake:Slow")) == FAST["max_attempts"] + 1
    assert result["stats"]["resends"] == FAST["max_attempts"]
    assert objects(control, "fake:Slow") == []


# --------------------------------------------------------------------------- update / delete


def test_en51_lost_update_is_sent_again(engine, control):
    control.control("lro", type="fake:Slow", polls=1, ops=["create", "update", "delete"])
    assert_done(engine.run(PROGRAM, case="slow"))
    control.control("lose_operation", op="update", type="fake:Slow")
    result = engine.run(PROGRAM, case="slow", capacity="3", settings=FAST)
    assert_done(result)
    sent = calls(control, "update", "fake:Slow")
    assert len(sent) == 2
    assert result["stats"]["resends"] == 1
    [obj] = objects(control, "fake:Slow")
    assert obj["properties"]["Capacity"] == 3
    assert_converged(engine, control, "fake:Slow", "slow", case="slow", capacity="3")


def test_en51_lost_delete_is_sent_again(engine, control):
    """The lost delete left the object: sent again, it goes."""
    assert_done(engine.run(PROGRAM, case="slow"))
    control.control("lose_operation", op="delete", type="fake:Slow", outcome="fails")
    result = engine.run(PROGRAM, case="tagged", settings=FAST)
    assert_done(result)
    assert len(calls(control, "delete", "fake:Slow")) == 2
    assert objects(control, "fake:Slow") == []
    assert engine.info()["open_journal"] == []
    assert engine.plan(PROGRAM, case="tagged")["actions"] == []


def test_en51_lost_delete_that_completed_is_done(engine, control):
    """The lost delete went on: sent again, the object is not found — a
    delete's success."""
    assert_done(engine.run(PROGRAM, case="slow"))
    control.control("lose_operation", op="delete", type="fake:Slow", outcome="completes")
    result = engine.run(PROGRAM, case="tagged", settings=FAST)
    assert_done(result)
    assert objects(control, "fake:Slow") == []
    assert engine.info()["open_journal"] == []
