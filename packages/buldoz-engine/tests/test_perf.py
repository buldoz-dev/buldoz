"""Opt-in run timings (perf.py, ``BULDOZ_PERF``): off costs nothing, on
writes one JSON report at exit."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

from buldoz_engine import perf


def _run(code: str, env: dict[str, str], cwd) -> subprocess.CompletedProcess:
    base = {k: v for k, v in os.environ.items() if not k.startswith("BULDOZ_")}
    return subprocess.run([sys.executable, "-c", textwrap.dedent(code)], env={**base, **env}, cwd=cwd,
                          capture_output=True, text=True, timeout=60)


def test_off_by_default_is_the_identity_and_a_shared_noop():
    assert "BULDOZ_PERF" not in os.environ  # the suite never turns it on
    assert perf.enabled is False
    store, stub = object(), object()
    assert perf.wrap_store(store) is store  # no proxy: store calls are not slowed down
    assert perf.wrap_stub(stub) is stub
    assert perf.phase("a") is perf.phase("b")  # one shared no-op context manager, nothing allocated
    with perf.phase("a"):
        perf.count("x")
        perf.mark("main")
    assert perf._phases == {} and perf._counts == {} and perf._marks == {}


def test_off_writes_nothing(tmp_path):
    result = _run("""
        from buldoz_engine import perf
        with perf.phase("x"):
            pass
    """, {}, tmp_path)
    assert result.returncode == 0, result.stderr
    assert list(tmp_path.iterdir()) == []


def test_on_writes_the_report_at_exit_and_hides_the_variable(tmp_path):
    result = _run("""
        import os
        from buldoz_engine import perf

        class Store:
            def get(self, key):
                return key * 2

        class Stub:
            def Describe(self, request):
                return "described"

            def ObserveBatch(self, request):
                yield from (1, 2, 3)

        assert perf.enabled and "BULDOZ_PERF" not in os.environ  # providers and synth never inherit it
        perf.mark("main")
        with perf.phase("outer"):
            with perf.phase("inner"):
                pass
        with perf.phase("inner"):
            pass
        store = perf.wrap_store(Store())
        assert store.get(2) == 4 and store.get(3) == 6
        stub = perf.wrap_stub(Stub())
        assert stub.Describe(None) == "described"
        assert list(stub.ObserveBatch(None)) == [1, 2, 3]  # a stream is timed while it is read
        perf.count("actions", 5)
        perf.count("actions")
        os.chdir("/")  # a relative BULDOZ_PERF still lands where it was given
    """, {"BULDOZ_PERF": "perf.json"}, tmp_path)
    assert result.returncode == 0, result.stderr
    report = json.loads((tmp_path / "perf.json").read_text())
    assert set(report) == {"since_import_s", "marks", "phases", "store", "rpc", "counts", "maxrss_kb", "cpu_s",
                           "children_cpu_s", "children_maxrss_kb"}
    assert set(report["marks"]) == {"main"}
    assert {k: v["n"] for k, v in report["phases"].items()} == {"outer": 1, "inner": 2}
    assert report["phases"]["outer"]["s"] >= 0 and report["phases"]["outer"]["s"] <= report["since_import_s"]
    assert {k: v["n"] for k, v in report["store"].items()} == {"get": 2}
    assert {k: v["n"] for k, v in report["rpc"].items()} == {"Describe": 1, "ObserveBatch": 1}
    assert report["counts"] == {"actions": 6}
    assert report["maxrss_kb"] > 0 and report["cpu_s"] > 0


def test_version_module_matches_the_distribution():
    from importlib.metadata import version

    from buldoz_engine.version import __version__

    assert __version__ == version("buldoz-engine")


def test_cli_import_stays_light():
    """`bdz --help` / `--version` (< 50 ms): importing the CLI loads neither the
    engine's subsystems nor the heavy libraries (commands import them)."""
    code = ("import sys, buldoz_engine.cli; "
            "print(sorted(m for m in ('grpc', 'cryptography', 'jsonschema', 'jsonschema_rs', 'buldoz_store', "
            "'buldoz_provider', 'buldoz_engine.run', 'buldoz_engine.config', 'buldoz_engine.synth', "
            "'buldoz_engine.progress') "
            "if m in sys.modules))")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "[]"


def test_bdz_version_prints_on_stdout():
    bdz = Path(sys.executable).parent / "bdz"
    result = subprocess.run([str(bdz), "--version"], capture_output=True, text=True)
    assert result.returncode == 0 and result.stdout.startswith("bdz 0.") and "buldoz-engine" in result.stdout
