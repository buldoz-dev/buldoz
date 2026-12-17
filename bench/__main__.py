"""Benchmark harness: ``uv run python -m bench [options]`` (not shipped).

Each repetition starts a fresh fake cloud daemon and a fresh store, writes a
generated program of N resources (``bench/program.py``) and runs the real
``bdz`` through a lifecycle, one subprocess per scenario::

    synth → plan (first) → apply (first) → plan (no-op, refresh auto)
    → plan (no-op, --refresh none) → plan (1 change) → apply (1 change)
    → destroy (apply --destroy)

plus ``bdz --help`` (startup). Per run: wall time, CPU and max RSS of the
whole process tree (``wait4``), and the engine's own split from
``BULDOZ_PERF`` (``buldoz_engine.perf``: phases, store calls, provider RPCs).
The median over repetitions goes to ``<out>/results.json`` and
``<out>/results.md``; raw runs to ``<out>/runs.jsonl``.

The fake provider declares 50 mutations/s and 200 reads/s (AIMD token
buckets in the executor): with that, a first apply of 1000 resources takes
20 s whatever the engine does. ``--rates off`` (the default) removes the
declared rates, keeping the in-flight cap (32), so engine overhead shows;
``--rates declared`` keeps them.

``--latency`` adds a variant where the fake cloud answers every call after
20 ms (lists 50 ms): the engine's concurrency shows against a slow API.
``--store s3`` uses VersityGW (``BULDOZ_BENCH_S3_ENDPOINT``, default
``http://127.0.0.1:19200``, bucket ``buldoz-bench``).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .program import REGISTRY, write_project

ROOT = Path(__file__).resolve().parents[1]
BIN = Path(sys.executable).parent
BDZ = BIN / "bdz"

# name -> (bdz arguments, exit codes that count as success)
LIFECYCLE: list[tuple[str, list[str]]] = [
    ("synth", ["synth", "--out", "ir.json"]),
    ("plan_first", ["plan"]),
    ("apply_first", ["apply", "--yes"]),
    ("plan_noop", ["plan"]),
    ("plan_noop_cached", ["plan", "--refresh", "none"]),
    ("plan_one", ["plan", "-c", "bump=1"]),
    ("apply_one", ["apply", "--yes", "-c", "bump=1"]),
    ("destroy", ["apply", "--destroy", "--yes", "-c", "bump=1"]),
]
SCENARIOS = ["help", *(name for name, _ in LIFECYCLE)]

# fake cloud ops (daemon CLOUD_METHODS) slowed down by --latency
LATENCY = {"list": 0.05, **{op: 0.02 for op in ("create", "read", "update", "delete", "tag", "untag", "poll",
                                                "whoami", "events", "owned_types", "find_by_token")}}

NO_RATES = json.dumps({"rates_per_second": {}})

S3_ENDPOINT = os.environ.get("BULDOZ_BENCH_S3_ENDPOINT", "http://127.0.0.1:19200")
S3_BUCKET = os.environ.get("BULDOZ_BENCH_S3_BUCKET", "buldoz-bench")
S3_CREDENTIALS = {"AWS_ACCESS_KEY_ID": os.environ.get("BULDOZ_BENCH_S3_ACCESS_KEY", "buldoz"),
                  "AWS_SECRET_ACCESS_KEY": os.environ.get("BULDOZ_BENCH_S3_SECRET_KEY", "buldoz-secret")}


# --------------------------------------------------------------------------- processes


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith("BULDOZ_")}
    return {**base, **(extra or {})}


@contextlib.contextmanager
def fake_cloud(latency: bool) -> Iterator[str]:
    """A fresh fake cloud daemon on a private socket (as conformance/backend/conftest.py)."""
    from buldoz_fake.client import FakeCloudClient

    sock_dir = Path(tempfile.mkdtemp(prefix="bzb-", dir="/tmp"))
    sock = sock_dir / "cloud.sock"
    proc = subprocess.Popen([sys.executable, "-m", "buldoz_fake.daemon", "--socket", str(sock),
                             "--registry", str(REGISTRY)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 10
        while True:
            if proc.poll() is not None:
                raise RuntimeError("fake cloud daemon exited")
            if time.monotonic() > deadline:
                raise RuntimeError("fake cloud daemon did not start")
            try:
                FakeCloudClient(str(sock), timeout=5).close()
                break
            except (FileNotFoundError, ConnectionRefusedError):
                time.sleep(0.02)
        if latency:
            with FakeCloudClient(str(sock)) as control:
                for op, seconds in LATENCY.items():
                    control.control("latency", op=op, seconds=seconds)
        yield str(sock)
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        shutil.rmtree(sock_dir, ignore_errors=True)


def run_bdz(args: list[str], cwd: Path, env: dict[str, str], timeout: float) -> dict[str, Any]:
    """One ``bdz`` run: wall, CPU and max RSS of the process tree, the perf report."""
    perf_file = cwd / f".perf-{uuid.uuid4().hex[:8]}.json"
    log = cwd / ".bdz.log"
    with open(log, "w") as out:
        start = time.perf_counter()
        proc = subprocess.Popen([str(BDZ), *args], cwd=cwd, env={**env, "BULDOZ_PERF": str(perf_file)},
                                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
        deadline = start + timeout
        while True:  # wait4: the rusage of bdz and every descendant it waited for
            pid, status, usage = os.wait4(proc.pid, os.WNOHANG)
            if pid:
                break
            if time.perf_counter() > deadline:
                proc.kill()
                pid, status, usage = os.wait4(proc.pid, 0)
                break
            time.sleep(0.002)
        wall = time.perf_counter() - start
    proc.returncode = os.waitstatus_to_exitcode(status)
    perf = None
    if perf_file.exists():
        perf = json.loads(perf_file.read_text())
        perf_file.unlink()
    result = {"code": proc.returncode, "wall_s": wall, "cpu_s": usage.ru_utime + usage.ru_stime,
              "maxrss_kb": usage.ru_maxrss, "perf": perf}
    if proc.returncode not in (0, 2):
        result["log_tail"] = log.read_text()[-2000:]
    return result


# --------------------------------------------------------------------------- one repetition


def _store_url(kind: str) -> str:
    if kind == "sqlite":
        return "sqlite:.buldoz/state.db"
    return f"s3://{S3_BUCKET}/bench-{uuid.uuid4().hex[:12]}?endpoint={S3_ENDPOINT}&region=us-east-1"


def _s3_bucket() -> None:
    import boto3
    from botocore.exceptions import ClientError

    client = boto3.client("s3", endpoint_url=S3_ENDPOINT, region_name="us-east-1",
                          aws_access_key_id=S3_CREDENTIALS["AWS_ACCESS_KEY_ID"],
                          aws_secret_access_key=S3_CREDENTIALS["AWS_SECRET_ACCESS_KEY"])
    try:
        client.create_bucket(Bucket=S3_BUCKET)
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
            raise


def lifecycle(n: int, store: str, latency: bool, scenarios: list[str], timeout: float,
              keep: Path | None, concurrency: str | None, workdir: Path) -> list[dict[str, Any]]:
    runs = []
    work = Path(tempfile.mkdtemp(prefix=f"bzb-{n}-", dir=workdir))
    env = _env(S3_CREDENTIALS if store == "s3" else None)
    try:
        with fake_cloud(latency) as sock:
            url = _store_url(store)
            write_project(work, n=n, socket=sock, store=url, python=sys.executable, concurrency=concurrency)
            if store == "s3":  # `bdz state init` wants bucket default encryption, which VersityGW lacks
                from buldoz_store.s3 import S3Store

                S3Store.init(url, test_mode=True).close()
            for name, args in LIFECYCLE:
                if name not in scenarios and not _needed(name, scenarios):
                    continue
                result = run_bdz(args, work, env, timeout)
                result.update(scenario=name, n=n, store=store, latency=latency, measured=name in scenarios)
                runs.append(result)
                status = "ok" if result["code"] in (0, 2) else f"FAILED (exit {result['code']})"
                print(f"  {name:<17} N={n:<5} {result['wall_s']:8.3f} s  {status}", file=sys.stderr, flush=True)
                if result["code"] not in (0, 2):
                    print(result.get("log_tail", ""), file=sys.stderr)
                    break
    finally:
        if keep is not None:
            shutil.copytree(work, keep / f"{store}-{n}-{'lat' if latency else 'nolat'}", dirs_exist_ok=True)
        shutil.rmtree(work, ignore_errors=True)
    return runs


def _needed(name: str, scenarios: list[str]) -> bool:
    """A state-changing step runs (unmeasured) when a later measured one needs its state."""
    order = [s for s, _ in LIFECYCLE]
    later = order[order.index(name) + 1:]
    return name in ("apply_first", "apply_one") and any(s in scenarios for s in later)


def run_help(repeat: int, timeout: float) -> list[dict[str, Any]]:
    runs = []
    for _ in range(repeat):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_bdz(["--help"], Path(tmp), _env(), timeout)
        result.update(scenario="help", n=0, store="-", latency=False, measured=True)
        runs.append(result)
    return runs


# --------------------------------------------------------------------------- summary


def _median(values: list[float]) -> float:
    return statistics.median(values) if values else 0.0


def summarise(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for run in runs:
        if run.get("measured") and run["code"] in (0, 2):
            groups.setdefault((run["store"], run["latency"], run["n"], run["scenario"]), []).append(run)
    rows = []
    for (store, latency, n, scenario), group in groups.items():
        perfs = [r["perf"] for r in group if r.get("perf")]

        def med(path: tuple[str, ...], key: str = "s", perfs=perfs) -> float:
            values = []
            for p in perfs:
                node: Any = p
                for part in path:
                    node = node.get(part, {}) if isinstance(node, dict) else {}
                values.append(node.get(key, 0) if isinstance(node, dict) else node or 0)
            return _median(values)

        def totals(section: str, perfs=perfs) -> tuple[float, float]:
            return (_median([sum(v["s"] for v in p[section].values()) for p in perfs]),
                    _median([sum(v["n"] for v in p[section].values()) for p in perfs]))

        phase_names = sorted({k for p in perfs for k in p["phases"]})
        store_s, store_n = totals("store") if perfs else (0.0, 0.0)
        rpc_s, rpc_n = totals("rpc") if perfs else (0.0, 0.0)
        rows.append({
            "store": store, "latency": latency, "n": n, "scenario": scenario, "runs": len(group),
            "wall_s": _median([r["wall_s"] for r in group]),
            "wall_min_s": min(r["wall_s"] for r in group),
            "cpu_s": _median([r["cpu_s"] for r in group]),
            "engine_cpu_s": _median([p["cpu_s"] for p in perfs]),
            "maxrss_mb": _median([r["maxrss_kb"] for r in group]) / 1024,
            "engine_maxrss_mb": _median([p["maxrss_kb"] for p in perfs]) / 1024,
            # interpreter start + first imports + exit, outside the perf clock
            "outside_s": _median([r["wall_s"] - p["since_import_s"] for r, p in zip(group, perfs, strict=False)]),
            "imports_s": _median([p.get("marks", {}).get("main", 0.0) for p in perfs]),
            "phases": {name: med(("phases", name)) for name in phase_names},
            "store_calls": store_n, "store_s": store_s,
            "store_by_call": {k: {"n": med(("store", k), "n"), "s": med(("store", k))}
                              for k in sorted({k for p in perfs for k in p["store"]})},
            "rpc_calls": rpc_n, "rpc_s": rpc_s,
            "rpc_by_call": {k: {"n": med(("rpc", k), "n"), "s": med(("rpc", k))}
                            for k in sorted({k for p in perfs for k in p["rpc"]})},
        })
    order = {s: i for i, s in enumerate(SCENARIOS)}
    rows.sort(key=lambda r: (r["store"] != "-", r["store"], r["latency"], order[r["scenario"]], r["n"]))
    return rows


KEY_PHASES = ["provider.start", "synth", "validate_ir", "observe", "plan", "apply", "recover", "provider.stop"]


def markdown(rows: list[dict[str, Any]], meta: dict[str, Any]) -> str:
    lines = [f"Benchmark — {meta['date']} · {meta['host']} · Python {meta['python']} · "
             f"median of {meta['repeat']} · commit {meta['commit']} · provider rates {meta['rates']}", ""]
    header = ("| store | lat | scenario | N | wall s | CPU s (tree) | engine CPU s | RSS MB (engine) | start s | "
              + " | ".join(KEY_PHASES) + " | store n / s | RPC n / s |")
    lines += [header, "|" + "---|" * (header.count("|") - 1)]
    for r in rows:
        phases = " | ".join(f"{r['phases'][p]:.3f}" if p in r["phases"] else "" for p in KEY_PHASES)
        lines.append(
            f"| {r['store']} | {'20ms' if r['latency'] else '-'} | {r['scenario']} | {r['n']} | {r['wall_s']:.3f} "
            f"| {r['cpu_s']:.2f} | {r['engine_cpu_s']:.2f} | {r['engine_maxrss_mb']:.0f} "
            f"| {r['outside_s'] + r['imports_s']:.3f} | {phases} "
            f"| {r['store_calls']:.0f} / {r['store_s']:.3f} | {r['rpc_calls']:.0f} / {r['rpc_s']:.3f} |")
    return "\n".join(lines) + "\n"


def _meta(args: argparse.Namespace) -> dict[str, Any]:
    commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                            text=True).stdout.strip()
    return {"date": time.strftime("%Y-%m-%d %H:%M"), "host": os.uname().nodename, "cpus": os.cpu_count(),
            "python": sys.version.split()[0], "repeat": args.repeat, "commit": commit,
            "sizes": args.sizes, "stores": args.store, "latency": args.latency, "rates": args.rates,
            "workdir": str(args.workdir)}


# --------------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bench", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sizes", default="10,100,1000,5000",
                        type=lambda s: [int(x) for x in s.split(",")])
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--store", default="sqlite", type=lambda s: s.split(","), help="sqlite,s3")
    parser.add_argument("--latency", choices=["off", "on", "both"], default="off",
                        help="fake cloud API latency (20 ms per call, 50 ms per list)")
    parser.add_argument("--latency-sizes", type=lambda s: [int(x) for x in s.split(",")],
                        help="sizes for the latency variant (default: --sizes)")
    parser.add_argument("--rates", choices=["off", "declared"], default="off",
                        help="fake provider rate limits (declared: 50 mutations/s, 200 reads/s)")
    parser.add_argument("--scenarios", default=",".join(SCENARIOS), type=lambda s: s.split(","))
    parser.add_argument("--timeout", type=float, default=1800)
    parser.add_argument("--out", type=Path, default=ROOT / "bench" / "results")
    parser.add_argument("--workdir", type=Path, default=ROOT / "bench" / "results" / "work",
                        help="where the projects (and SQLite stores) live: a real disk, not tmpfs, "
                             "so commits pay their fsync")
    parser.add_argument("--keep", action="store_true", help="copy each project directory to <out>/projects")
    parser.add_argument("--report", type=Path, nargs="+", metavar="DIR",
                        help="only print the table of earlier runs (<DIR>/runs.jsonl, several merged)")
    args = parser.parse_args(argv)
    if args.report:
        runs = [json.loads(line) for d in args.report for line in (d / "runs.jsonl").read_text().splitlines()]
        metas = [json.loads((d / "results.json").read_text())["meta"] for d in args.report]
        print(markdown(summarise(runs), {**metas[0], "rates": "/".join(sorted({m.get("rates", "?")
                                                                                for m in metas}))}))
        return 0
    unknown = set(args.scenarios) - set(SCENARIOS)
    if unknown:
        parser.error(f"unknown scenarios: {sorted(unknown)} (known: {SCENARIOS})")
    args.out.mkdir(parents=True, exist_ok=True)
    args.workdir.mkdir(parents=True, exist_ok=True)
    keep = args.out / "projects" if args.keep else None
    if "s3" in args.store:
        os.environ.update(S3_CREDENTIALS)  # for the bucket and the store init made here
        _s3_bucket()

    runs: list[dict[str, Any]] = []
    if "help" in args.scenarios:
        runs += run_help(args.repeat, args.timeout)
    variants = {"off": [False], "on": [True], "both": [False, True]}[args.latency]
    lifecycle_scenarios = [s for s in args.scenarios if s != "help"]
    for store in args.store:
        for latency in variants:
            sizes = args.latency_sizes if latency and args.latency_sizes else args.sizes
            for n in sizes:
                for i in range(args.repeat):
                    print(f"[{store}{' +latency' if latency else ''}] N={n} repetition {i + 1}/{args.repeat}",
                          file=sys.stderr, flush=True)
                    if lifecycle_scenarios:
                        runs += lifecycle(n, store, latency, lifecycle_scenarios, args.timeout, keep,
                                          None if args.rates == "declared" else NO_RATES, args.workdir)

    meta = _meta(args)
    rows = summarise(runs)
    with open(args.out / "runs.jsonl", "w") as fh:
        for run in runs:
            fh.write(json.dumps(run) + "\n")
    (args.out / "results.json").write_text(json.dumps({"meta": meta, "rows": rows}, indent=1))
    table = markdown(rows, meta)
    (args.out / "results.md").write_text(table)
    print(table)
    failed = [r for r in runs if r["code"] not in (0, 2)]
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
