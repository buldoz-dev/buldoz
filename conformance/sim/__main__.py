"""Simulation runner (docs/plan/simulation.md § How to run).

    uv run python conformance/sim --seed 17               one seed, its trace
    uv run python conformance/sim --seed 17 --shrink      drop steps while it still fails; prints the
                                                          smallest scenario and writes it as JSON
    uv run python conformance/sim --replay min.json       run a saved (shrunk) scenario
    uv run python conformance/sim --seeds 0:2000 -j 16    many seeds, one fake cloud per worker;
                                                          prints the failing ones (and --out FILE: JSONL)
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import json
import sys
import time
from pathlib import Path

CONFORMANCE = Path(__file__).resolve().parents[1]
if str(CONFORMANCE) not in sys.path:
    sys.path.insert(0, str(CONFORMANCE))

from sim.harness import run_scenario  # noqa: E402
from sim.known import classify_all  # noqa: E402
from sim.model import Scenario, generate  # noqa: E402

_DAEMON: dict = {}


def _cloud():
    """This process's fake cloud daemon and its control client (started once)."""
    if not _DAEMON:
        from backend.conftest import fake_daemon

        from buldoz_fake.client import FakeCloudClient

        stack = contextlib.ExitStack()
        socket = stack.enter_context(fake_daemon())
        control = stack.enter_context(FakeCloudClient(socket, timeout=600))
        atexit.register(stack.close)
        _DAEMON.update(socket=socket, control=control)
    return _DAEMON["socket"], _DAEMON["control"]


def run_one(scenario: Scenario, verbose: bool = False) -> tuple[list, list[str], float]:
    socket, control = _cloud()
    start = time.monotonic()
    violations, trace = run_scenario(scenario, socket, control, verbose=verbose)
    return violations, trace, time.monotonic() - start


def _codes(violations) -> set[str]:
    return {v.code for v in violations}


def shrink(scenario: Scenario, codes: set[str], tries: int = 2) -> Scenario:
    """Greedy: drop chunks of steps, then single steps (never the first apply),
    then faults and crash recovery flags, while a violation of the same codes
    remains. ``tries``: runs per candidate (concurrency makes some seeds flaky)."""
    def fails(candidate: Scenario) -> bool:
        for _ in range(tries):
            violations, _, _ = run_one(candidate)
            if _codes(violations) & codes:
                return True
        return False

    best = scenario
    chunk = max(1, len(best.steps) // 2)
    while chunk >= 1:
        i = 1
        changed = False
        while i < len(best.steps):
            candidate = Scenario(best.seed, best.settings, best.steps[:i] + best.steps[i + chunk:])
            if len(candidate.steps) < len(best.steps) and fails(candidate):
                best = candidate
                changed = True
                print(f"  shrink: {len(best.steps)} steps", flush=True)
            else:
                i += chunk
        if not changed:
            chunk //= 2
    for i, step in enumerate(best.steps):  # then the faults of each step, one by one
        for j in range(len(step.get("faults") or []) - 1, -1, -1):
            steps = json.loads(json.dumps(best.steps))
            del steps[i]["faults"][j]
            candidate = Scenario(best.seed, best.settings, steps)
            if fails(candidate):
                best = candidate
                print(f"  shrink: fault dropped at step {i}", flush=True)
    if best.settings.get("parallel"):
        candidate = Scenario(best.seed, {**best.settings, "parallel": False}, best.steps)
        if fails(candidate):
            best = candidate
            print("  shrink: serial executor", flush=True)
    return best


def _clean(scenario: Scenario) -> Scenario:
    """Drop what a previous run wrote into the steps (results)."""
    steps = [{k: v for k, v in step.items() if not k.startswith("_")} for step in scenario.steps]
    return Scenario(scenario.seed, scenario.settings, steps)


def _batch_one(seed: int) -> dict:
    scenario = generate(seed)
    try:
        violations, trace, took = run_one(scenario)
    except Exception as exc:  # noqa: BLE001 - a harness failure is reported, not fatal to the batch
        return {"seed": seed, "error": f"{type(exc).__name__}: {exc}", "seconds": 0}
    known = classify_all(violations)
    return {"seed": seed, "seconds": round(took, 2), "parallel": scenario.settings.get("parallel"),
            "violations": [{"code": v.code, "step": v.step, "message": v.message[:2000], "known": known[i]}
                           for i, v in enumerate(violations)],
            "trace": trace if violations else []}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python conformance/sim", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seed", type=int)
    parser.add_argument("--steps", type=int, help="number of steps after the first apply (default: 4–10 from the seed)")
    parser.add_argument("--replay", help="a scenario JSON written by --shrink")
    parser.add_argument("--shrink", action="store_true")
    parser.add_argument("--seeds", help="A:B — a batch of seeds")
    parser.add_argument("-j", "--jobs", type=int, default=8)
    parser.add_argument("--out", help="batch: JSONL of every seed's result")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    if args.seeds:
        from concurrent.futures import ProcessPoolExecutor, as_completed

        lo, _, hi = args.seeds.partition(":")
        seeds = range(int(lo), int(hi))
        failing, known_only, start, done = [], [], time.monotonic(), 0
        out = open(args.out, "w") if args.out else None  # noqa: SIM115
        with ProcessPoolExecutor(args.jobs) as pool:
            futures = [pool.submit(_batch_one, s) for s in seeds]
            for future in as_completed(futures):
                result = future.result()
                done += 1
                if out:
                    out.write(json.dumps(result) + "\n")
                    out.flush()
                if result.get("violations") or result.get("error"):
                    codes = sorted({v["code"] + (f" ({v['known']})" if v["known"] else "")
                                    for v in result.get("violations", [])}) or [result.get("error")]
                    if all(v["known"] for v in result.get("violations", [])) and not result.get("error"):
                        known_only.append(result)
                    else:
                        failing.append(result)
                    print(f"seed {result['seed']}: {', '.join(codes)}", flush=True)
                if done % 100 == 0:
                    print(f"... {done}/{len(seeds)} seeds, {len(failing)} failing, "
                          f"{time.monotonic() - start:.0f} s", flush=True)
        print(f"{len(seeds)} seeds, {len(failing)} failing, {len(known_only)} with known findings only, "
              f"{time.monotonic() - start:.0f} s")
        return 1 if failing else 0

    if args.replay:
        scenario = Scenario.from_json(json.loads(Path(args.replay).read_text()))
    elif args.seed is not None:
        scenario = generate(args.seed, args.steps)
    else:
        parser.error("--seed, --replay or --seeds")
    violations, trace, took = run_one(scenario, verbose=not args.quiet)
    print(f"{len(violations)} violation(s), {took:.1f} s")
    for v in violations:
        print(f"  step {v.step}: {v}")
    if violations and args.shrink:
        small = shrink(_clean(scenario), _codes(violations))
        path = Path(f"sim-seed{scenario.seed}-min.json")
        path.write_text(json.dumps(_clean(small).to_json(), indent=1))
        print(f"\nshrunk to {len(small.steps)} steps, written to {path} "
              f"(rerun: uv run python conformance/sim --replay {path}):")
        violations, trace, _ = run_one(_clean(small), verbose=False)
        print("\n".join(trace))
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
