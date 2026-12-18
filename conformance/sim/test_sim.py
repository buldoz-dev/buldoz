"""Seeded simulation (docs/plan/simulation.md): random programs, edits,
out-of-band changes, faults and crashes against the fake cloud and a SQLite
store, invariants after every step, convergence at the end.

Fast tier (every push): ``SEEDS_FAST`` seeds. Long mode:
``BULDOZ_SIM_SEEDS=5000`` (seeds 0–4999) or ``BULDOZ_SIM_SEEDS=10000:15000``.
A failing seed reruns alone with ``uv run python conformance/sim --seed N``
(``--shrink`` to minimize it). A seed whose violations all match a known
finding (``known.py``) is an xfail naming it.
"""

from __future__ import annotations

import os
import signal

import pytest
from backend.conftest import fake_daemon

from buldoz_fake.client import FakeCloudClient

from .harness import run_scenario
from .known import classify_all
from .model import generate

SEEDS_FAST = 60
SEED_TIMEOUT = 300  # seconds: a seed that hangs fails instead of blocking the run


def _seeds() -> list[int]:
    raw = os.environ.get("BULDOZ_SIM_SEEDS", "")
    if not raw:
        return list(range(SEEDS_FAST))
    lo, sep, hi = raw.partition(":")
    return list(range(int(lo), int(hi))) if sep else list(range(int(lo)))


@pytest.fixture(scope="session")
def sim_cloud():
    """One fake cloud daemon per worker; every seed starts with ``control.reset``."""
    with fake_daemon() as sock, FakeCloudClient(sock, timeout=SEED_TIMEOUT) as control:
        yield sock, control


def _timeout(signum, frame):
    raise TimeoutError(f"seed did not finish within {SEED_TIMEOUT} s")


@pytest.mark.parametrize("seed", _seeds())
def test_seed(seed, sim_cloud):
    sock, control = sim_cloud
    previous = signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(SEED_TIMEOUT)
    try:
        violations, trace = run_scenario(generate(seed), sock, control)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    if not violations:
        return
    known = classify_all(violations)
    report = "\n".join(trace) + "\n\nviolations:\n" + "\n".join(
        f"  step {v.step}: {v}{'  (known: ' + known[i] + ')' if known[i] else ''}" for i, v in enumerate(violations))
    if all(known.values()) and os.environ.get("BULDOZ_SIM_STRICT") != "1":
        pytest.xfail("known finding(s) " + ", ".join(sorted(set(known.values()))) + "\n" + report)
    pytest.fail(f"seed {seed}: {len(violations)} invariant violation(s); rerun: "
                f"uv run python conformance/sim --seed {seed} [--shrink]\n\n{report}", pytrace=False)
