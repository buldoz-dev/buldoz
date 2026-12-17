"""Performance guard (docs/plan/perf.md § CI perf guard): marker ``perf``,
excluded from the default run, run serially in its own CI job
(``pytest -m perf conformance/perf``, no ``-n``).

The benchmark's lifecycle (``bench/``: the real ``bdz`` against the fake
cloud, SQLite store, provider rates off) at N=100 and N=1,000, and checks:

- exact counts from ``BULDOZ_PERF`` (machine independent): one
  ``validate_ir`` per run, store calls and provider RPCs per created
  resource, one ``ObserveBatch`` per observed type;
- scaling: the engine's own phases at N=1,000 against N=100 (linear is
  10, see ``MAX_RATIO``);
- budgets: generous wall times (a slow CI runner must pass, a regression
  to the old orders of magnitude must not).
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bench.__main__ import BDZ, NO_RATES, _env, fake_cloud, run_bdz  # noqa: E402
from bench.program import write_project  # noqa: E402

pytestmark = pytest.mark.perf

SIZES = (100, 1000)
# lifecycles per size: counts come from the first, timings (ratio, budget) from the
# fastest, so one slow moment on a shared CI runner does not fail the guard
REPEATS = 3
# wall-time budgets, seconds (laptop, 12-2026: help 0.04, N=1000 plan 0.85, apply 2.5, destroy 2.0)
BUDGET = {"help": 0.25, "plan_noop": 5.0, "apply_first": 15.0, "destroy": 15.0}
# phase time N=1000 / N=100: linear is 10; measured 12-2026: apply 10.7, destroy 12.7, plan 6.8,
# observe 5.1; the O(N^2) scheduler of ac2a76f gave 19.7 for the first apply (266 s at N=5,000)
MAX_RATIO = {"apply": 18.0, "plan": 15.0, "observe": 15.0}


@pytest.fixture(scope="module")
def runs():
    """{N: [{scenario: run}, ...]}: REPEATS lifecycles at each size."""
    out = {n: [] for n in SIZES}
    work_root = Path(tempfile.mkdtemp(prefix="bzperf-"))
    try:
        for n in SIZES:
            for i in range(REPEATS):
                out[n].append(_lifecycle(work_root / f"{n}-{i}", n))
    finally:
        shutil.rmtree(work_root, ignore_errors=True)
    return out


def _lifecycle(work, n):
    """apply, no-op plan, destroy of a fresh N-resource project: {scenario: run}."""
    with fake_cloud(False) as sock:
        write_project(work, n=n, socket=sock, store="sqlite:.buldoz/state.db", python=sys.executable,
                      concurrency=NO_RATES)
        runs_n = {}
        for name, args in (("apply_first", ["apply", "--yes"]), ("plan_noop", ["plan"]),
                           ("destroy", ["apply", "--destroy", "--yes"])):
            result = run_bdz(args, work, _env(), timeout=600)
            assert result["code"] in (0, 2), result.get("log_tail")
            assert result["perf"] is not None, f"{name}: no BULDOZ_PERF report"
            runs_n[name] = result
        return runs_n


def _calls(run, section):
    return {k: v["n"] for k, v in run["perf"][section].items()}


def _phase(run, name):
    return run["perf"]["phases"].get(name, {"s": 0.0, "n": 0})


def _fastest_phase(runs, n, scenario, phase):
    return min(_phase(r[scenario], phase)["s"] for r in runs[n])


@pytest.mark.parametrize("n", SIZES)
def test_counts_per_created_resource(runs, n):
    """Mix of bench/program.py per 20 resources: 9 provider-assigned Tagged,
    10 derived Named, 1 Composite (derived, one more step journaled)."""
    apply = runs[n][0]["apply_first"]
    store, rpc = _calls(apply, "store"), _calls(apply, "rpc")
    composites = n // 20
    entries = n + composites  # one entry per create, plus the composite's step
    assert _phase(apply, "validate_ir")["n"] == 1  # synth's emit only (07: the planner trusts it)
    assert store.get("get_journal", 0) == 0  # the executor knows its entries' versions
    assert store["append_journal"] == entries and store["update_journal"] == entries
    assert store["put_resource"] == 2 * n + composites  # transitional + final row, one per step
    assert rpc["Apply"] == n + composites
    assert rpc["Identify"] == n - n * 9 // 20  # never for provider-assigned identities (05)
    assert rpc["ObserveBatch"] <= 2 * 3  # by_owner / by_ids per (backend, type)


@pytest.mark.parametrize("n", SIZES)
def test_noop_plan_reads_once_and_writes_nothing(runs, n):
    plan = runs[n][0]["plan_noop"]
    store, rpc = _calls(plan, "store"), _calls(plan, "rpc")
    assert _phase(plan, "validate_ir")["n"] == 1
    assert rpc["ObserveBatch"] == 3  # one per type: owner lists, no reads
    assert not {"put_resource", "append_journal", "update_journal", "acquire"} & set(store)
    assert store["list_resources"] == 1


@pytest.mark.parametrize(("scenario", "phase"), [("apply_first", "apply"), ("destroy", "apply"),
                                                  ("plan_noop", "plan"), ("plan_noop", "observe")])
def test_engine_phases_scale_linearly(runs, scenario, phase):
    small, large = _fastest_phase(runs, 100, scenario, phase), _fastest_phase(runs, 1000, scenario, phase)
    ratio = large / max(small, 0.005)
    assert ratio <= MAX_RATIO[phase], f"{scenario}/{phase}: {small:.3f} s -> {large:.3f} s (x{ratio:.1f})"


@pytest.mark.parametrize("scenario", ["plan_noop", "apply_first", "destroy"])
def test_wall_time_budget(runs, scenario):
    wall = min(r[scenario]["wall_s"] for r in runs[1000])
    assert wall <= BUDGET[scenario], f"{scenario} N=1000: {wall:.2f} s > {BUDGET[scenario]} s"


def test_help_budget():
    walls = []
    for _ in range(3):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_bdz(["--help"], Path(tmp), _env(), timeout=30)
        assert result["code"] == 0
        walls.append(result["wall_s"])
    assert min(walls) <= BUDGET["help"], walls
    assert BDZ.exists()
