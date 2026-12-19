"""WhoAmI is a read: sent again on Transient / Throttled (05 § observe ◆).

Real AWS 12-19: one WhoAmI answered ``Transient`` (connect timeout to STS) and
failed a whole run, while every other read is retried."""

from __future__ import annotations

import pytest

from buldoz_engine.backend import BackendClient, ProviderError, ReadRetry


def _client(attempts: int = 3) -> BackendClient:
    client = BackendClient.__new__(BackendClient)  # no provider: only the retry is under test
    client.read_retry = ReadRetry(max_attempts=attempts, base=0.0, cap=0.0)
    return client


def _answers(*answers):
    sent = []
    it = iter(answers)

    def call():
        sent.append(1)
        answer = next(it)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return call, sent


@pytest.mark.parametrize("error_class", ["Transient", "Throttled"])
def test_whoami_is_sent_again_on_a_retryable_class(error_class):
    call, sent = _answers(ProviderError(error_class, "connect timeout"), {"principal": "p", "identity": {}})
    assert _client()._whoami_retried(call) == {"principal": "p", "identity": {}}
    assert len(sent) == 2


def test_whoami_gives_up_after_the_attempts():
    call, sent = _answers(*[ProviderError("Transient", "down")] * 3)
    with pytest.raises(ProviderError, match="Transient"):
        _client(attempts=3)._whoami_retried(call)
    assert len(sent) == 3


@pytest.mark.parametrize("error_class", ["Forbidden", "Invalid", "Fatal"])
def test_whoami_is_not_sent_again_on_other_classes(error_class):
    call, sent = _answers(ProviderError(error_class, "no"), {"principal": "p", "identity": {}})
    with pytest.raises(ProviderError, match=error_class):
        _client()._whoami_retried(call)
    assert len(sent) == 1
