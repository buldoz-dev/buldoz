"""05 § observe ◆: ``BackendClient.observe`` reads again what a retryable
class left incomplete (the provider's answers stubbed; end to end: EN-55)."""

from __future__ import annotations

import logging
import time

import pytest

from buldoz_engine.backend import BackendClient, ReadRetry

NO_PAUSE = ReadRetry(max_attempts=4, base=0.0, cap=0.0)


def err(cls: str, **extra) -> dict:
    return {"class": cls, "message": "m", "raw": {"code": f"Injected{cls}", "message": "m", "http_status": 0},
            **extra}


def obs(name: str) -> dict:
    return {"pid": f"p/{name}", "identifier": {"Name": name}, "properties": {}}


def slot(observations=(), absent=(), partial=(), done=True) -> dict:
    return {"observations": list(observations), "absent": list(absent), "partial": list(partial), "done": done}


class Scripted(BackendClient):
    """Answers each read from a script; records what was asked."""

    def __init__(self, *answers: list[dict], retry: ReadRetry = NO_PAUSE):
        super().__init__("fake", ["unused"])
        self.read_retry = retry
        self.answers = list(answers)
        self.asked: list[list[dict]] = []

    def _observe_once(self, backend_id, config, requests, phase):
        self.asked.append([dict(r) for r in requests])
        return self.answers.pop(0)


def ids(*names: str) -> list[dict]:
    return [{"Name": n} for n in names]


def test_by_ids_reads_again_only_the_unanswered_identifiers():
    client = Scripted(
        [slot([obs("a")], partial=[err("Transient")])],     # stopped at b: b and c unanswered
        [slot([obs("b")], absent=[{"Name": "c"}])],
    )
    [out] = client.observe("b1", {}, [{"type": "fake:Single", "by_ids": ids("a", "b", "c")}])
    assert client.asked[1] == [{"type": "fake:Single", "by_ids": ids("b", "c")}]
    assert [o["identifier"]["Name"] for o in out["observations"]] == ["a", "b"]
    assert out["absent"] == [{"Name": "c"}] and out["partial"] == [] and out["done"]


def test_by_ids_reads_again_the_items_an_error_names():
    """A provider naming the failed item (the plain fallback's parallel reads)."""
    client = Scripted(
        [slot([obs("a"), obs("c")], partial=[err("Throttled", identifier={"Name": "b"})])],
        [slot([obs("b")])],
    )
    [out] = client.observe("b1", {}, [{"type": "fake:Single", "by_ids": ids("a", "b", "c")}])
    assert client.asked[1] == [{"type": "fake:Single", "by_ids": ids("b")}]
    assert sorted(o["identifier"]["Name"] for o in out["observations"]) == ["a", "b", "c"]


def test_a_listing_is_read_again_whole_and_only_the_failed_requests():
    owner = {"type": "fake:Tagged", "by_owner": {"store": "s", "stack": "k"}}
    fine = {"type": "fake:Single", "by_ids": ids("x")}
    client = Scripted(
        [slot([obs("stale")], partial=[err("Throttled", retry_after=0.0)]), slot([obs("x")])],
        [slot([obs("t1"), obs("t2")])],
    )
    owned, single = client.observe("b1", {}, [owner, fine])
    assert client.asked[1] == [owner]  # the complete request is not sent again
    assert [o["identifier"]["Name"] for o in owned["observations"]] == ["t1", "t2"]  # replaced, not merged
    assert single["observations"] == [obs("x")]


@pytest.mark.parametrize("cls", ["Forbidden", "Fatal", "NotFound", "Invalid"])
def test_other_classes_are_not_read_again(cls):
    client = Scripted([slot(partial=[err(cls)])])
    [out] = client.observe("b1", {}, [{"type": "fake:Single", "by_ids": ids("a")}])
    assert len(client.asked) == 1 and out["partial"][0]["class"] == cls and "attempts" not in out["partial"][0]


def test_mixed_or_expired_credentials_are_not_read_again():
    client = Scripted([slot(partial=[err("Transient"), err("Forbidden")])],
                      [slot(partial=[err("Transient", refresh_credentials=True)])])
    client.observe("b1", {}, [{"type": "fake:Single", "by_ids": ids("a")}])
    client.observe("b1", {}, [{"type": "fake:Single", "by_ids": ids("a")}])
    assert len(client.asked) == 2


def test_out_of_attempts_the_errors_say_how_many(caplog):
    failing = [[slot(partial=[err("Throttled")])] for _ in range(4)]
    client = Scripted(*failing)
    with caplog.at_level(logging.INFO, logger="buldoz.engine.backend"):
        [out] = client.observe("b1", {}, [{"type": "fake:Single", "by_ids": ids("a")}])
    assert len(client.asked) == 4  # max_attempts reads in all
    assert out["partial"] == [err("Throttled", attempts=4)]
    lines = [r.getMessage() for r in caplog.records]
    assert sum("read again" in line for line in lines) == 3, lines
    assert "fake:Single by_ids: Throttled InjectedThrottled" in lines[0]
    assert "still Throttled InjectedThrottled after 4 attempts" in lines[-1]


def test_attempts_one_never_reads_again():
    client = Scripted([slot(partial=[err("Transient")])])
    client.observe("b1", {}, [{"type": "fake:Single", "by_ids": ids("a")}], attempts=1)
    assert len(client.asked) == 1


def test_no_pause_past_the_deadline():
    client = Scripted([slot(partial=[err("Throttled", retry_after=5.0)])])
    began = time.monotonic()
    [out] = client.observe("b1", {}, [{"type": "fake:Single", "by_ids": ids("a")}],
                           deadline=time.monotonic() + 1.0)
    assert len(client.asked) == 1 and time.monotonic() - began < 1.0
    assert out["partial"][0]["class"] == "Throttled"


def test_retry_after_wins_over_the_backoff():
    policy = ReadRetry(max_attempts=8, base=0.05, cap=2.0)
    assert policy.pause(3, 1.5) == 1.5
    assert all(0.0 <= policy.pause(attempt, 0.0) <= min(2.0, 0.05 * 2 ** attempt) for attempt in range(1, 9))
    assert ReadRetry.from_settings({"max_attempts": 0, "retry_base": 0.1, "retry_cap": 1}) == \
        ReadRetry(1, 0.1, 1.0)


def test_a_throttled_read_backs_off_on_the_throttle_scale(monkeypatch):
    """◆ (real AWS 12-28): Throttled without retry_after pauses as the plain kit
    does (0.25 s · 2^attempt, capped at 4 s), not on the connect-timeout scale;
    retry_after still wins."""
    policy = ReadRetry()
    monkeypatch.setattr("buldoz_engine.backend.random.uniform", lambda low, high: high)  # the longest pause
    assert [policy.pause(a, 0.0, throttled=True) for a in range(1, 8)] == [0.5, 1.0, 2.0, 4.0, 4.0, 4.0, 4.0]
    assert [policy.pause(a, 0.0) for a in range(1, 8)] == [0.1, 0.2, 0.4, 0.8, 1.6, 2.0, 2.0]
    assert policy.pause(2, 0.3, throttled=True) == 0.3
    assert ReadRetry.from_settings({"throttle_retry_base": 0.0, "throttle_retry_cap": 0}).pause(5, 0.0, True) == 0.0


def test_observe_pauses_a_throttled_listing_on_the_throttle_scale(monkeypatch):
    pauses: list[float] = []
    monkeypatch.setattr("buldoz_engine.backend.time.sleep", pauses.append)
    monkeypatch.setattr("buldoz_engine.backend.random.uniform", lambda low, high: high)
    owner = {"type": "fake:Tagged", "by_owner": {"store": "s", "stack": "k"}}
    client = Scripted([slot(partial=[err("Throttled")])], [slot(partial=[err("Transient")])],
                      [slot(partial=[err("Throttled")])], [slot([obs("t")])], retry=ReadRetry(max_attempts=4))
    [out] = client.observe("b1", {}, [owner])
    assert out["observations"] == [obs("t")] and not out["partial"]
    assert pauses == [0.5, 0.2, 2.0]  # throttled: 0.25 · 2^1; transient: 0.05 · 2^2; throttled: 0.25 · 2^3


def test_cli_verbose_shows_the_engine_log_lines(capsys):
    from buldoz_engine.cli import Output, _LogLines

    out = Output(False, 1)
    lines = _LogLines.attach(out)
    try:
        logging.getLogger("buldoz.engine.backend").info("observe %s: read again", "b1")
    finally:
        lines.detach()
    logging.getLogger("buldoz.engine.backend").info("not shown once detached")
    assert capsys.readouterr().err == "info: observe b1: read again\n"
