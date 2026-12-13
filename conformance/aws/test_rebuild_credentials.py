"""M2 on Floci, with the M1 steps that landed beside it: `state rebuild`
from ownership tags (step 13, RB-01/02/06) and credentials per phase with
the `whoami` account check (step 12, CR-01/02)."""

from __future__ import annotations

import os

import adapter
from aws.conftest import ACCOUNT

ADDRESSES = {"vpc", "subnet", "web", "https", "jobs", "worker", "data"}


def static(key: str) -> dict:
    # Floci maps a 12-digit access key id to that account (multi-account), any secret.
    return {"source": "static", "credentials": {"access_key_id": key, "secret_access_key": "floci"}}


def test_rebuild_from_tags_after_losing_the_store(aws_engine):
    """RB-01/02 on AWS: every object found again through its ownership tags
    (the tagless ingress rule through its group, RB-06); the next plan is empty."""
    assert aws_engine.run()["status"] == "finished"
    before = {a: r["pid"] for a, r in aws_engine.state().items()}
    store_id = adapter.store_meta(aws_engine.store_path)["store_id"]
    try:
        os.remove(aws_engine.store_path)
        report = aws_engine.rebuild(store_id=store_id)
        assert report["status"] == "rebuilt", report
        assert {r["address"] for r in report["rows"]} == ADDRESSES, report
        assert not report["conflicts"] and not report["vanished"], report
        assert {a: r["pid"] for a, r in aws_engine.state().items()} == before
        assert aws_engine.run(strict=True)["status"] == "finished"  # unverified differences are not drift
        assert aws_engine.run()["actions"] == []
    finally:
        assert aws_engine.run(case="empty")["status"] == "finished"


def test_identity_of_another_account_refuses_the_run(aws_engine):
    """CR-02 on AWS: observe credentials of account 111111111111 for a backend
    configured on 000000000000 → refused before the first call of the phase."""
    out = aws_engine.run(settings={"credentials": {"aws.default": {"observe": static("111111111111")}}})
    assert out["status"] == "refused", out
    assert "111111111111" in out["message"] and ACCOUNT in out["message"]
    assert aws_engine.state() == {}


def test_one_identity_per_phase(aws_engine):
    """CR-01 on AWS: explicit credentials for observe and apply (same account,
    different key sets) are each checked by `whoami` and used; the run applies."""
    settings = {"credentials": {"aws.default": {"observe": static(ACCOUNT), "apply": static(ACCOUNT)}}}
    try:
        out = aws_engine.run(settings=settings)
        assert out["status"] == "finished", out["message"]
        assert set(aws_engine.state()) == ADDRESSES
        assert aws_engine.run(settings=settings)["actions"] == []
    finally:
        assert aws_engine.run(case="empty", settings=settings)["status"] == "finished"
