"""Runs a simulation scenario (model.Scenario) against one fake cloud and one
SQLite store, step by step, and checks the invariants after each step and
at the end (docs/plan/simulation.md).

The engine is driven through ``adapter`` like the rest of the suite: in
process for ordinary runs, as its own process (``adapter.engine_process``,
killed by ``SIGKILL``) for crash steps. The fake cloud daemon is shared by
the seeds a worker runs (``control.reset`` between them).
"""

from __future__ import annotations

import functools
import json
import os
import random
import shutil
import signal
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any

from backend.conftest import REGISTRY
from engine.conftest import CONFIG, INSTANCE, observe_lag_overlay, project_registry

import adapter
from conftest import FIXTURES

from .invariants import Checker, Violation
from .model import KINDS, LAG_TYPES, Scenario

STACK = "sim"
PROGRAM = FIXTURES / "sim" / "program.py"
MUTATING = {"create", "update", "delete", "tag", "untag", "put_secret"}
TYPE_KIND = {v["type"]: k for k, v in KINDS.items()}
# The registry's observe.lag on the types that get lag faults (02 § observe): the
# engine waits that long for a lagging search; the fake's lags last 1–2 searches.
OBSERVE_LAG = "PT2S"
# Run settings: short backoffs (the fake answers at once), serial or 4 in flight.
BASE_SETTINGS = {"retry_base": 0.01, "retry_cap": 0.1, "consistency_cap": 0.2, "recover_poll_timeout": 10.0,
                 "recover_read_pause": 0.01, "lease_ttl": 60.0, "orphan_window_slack": 5.0}
SECRET_REF = "env:DB_PASSWORD"


def secret_value(version: int) -> str:
    return f"sim-secret-password-{version:04d}"


@functools.cache
def sim_registry() -> Path:
    """The fake bundle with ``observe.lag`` declared on LAG_TYPES (one build per process)."""
    root = Path(tempfile.mkdtemp(prefix="bzsim-reg-"))
    return project_registry(root, "sim", [observe_lag_overlay(t, OBSERVE_LAG, "simulation: lag faults")
                                          for t in LAG_TYPES])


def store_id_for(seed: int) -> str:
    """A fixed store id per seed (base32 lowercase, 26 characters), so autonames repeat."""
    import base64
    import hashlib

    raw = hashlib.sha256(f"buldoz-sim-{seed}".encode()).digest()
    return base64.b32encode(raw).decode().lower()[:26]


class World:
    """One stack on one store and the fake cloud, plus what the simulation did
    to the cloud itself (the ground truth the invariants need)."""

    def __init__(self, workdir: Path, socket: str, control: Any, scenario: Scenario, log=None):
        self.workdir = workdir
        self.control = control
        self.scenario = scenario
        self.log = log or (lambda line: None)
        self.store_path = str(workdir / "state.db")
        self.store_id = store_id_for(scenario.seed)
        adapter.init_store(self.store_path, self.store_id)
        (workdir / "prog").mkdir(exist_ok=True)
        self.program_path = str(workdir / "prog" / "program.py")
        shutil.copy(PROGRAM, self.program_path)
        self.providers = {"fake": {
            "command": [sys.executable, "-m", "buldoz_fake.provider"],
            "env": {**os.environ, "BULDOZ_FAKE_SOCKET": socket, "BULDOZ_FAKE_REGISTRY": str(REGISTRY)},
        }}
        self.registry = str(sim_registry())
        self.settings = {**BASE_SETTINGS, "max_inflight": {"fake": 4 if scenario.settings.get("parallel") else 1}}
        self.jobs = 0
        # --- what the simulation itself did (never the engine)
        self.foreign: dict[str, str] = {}  # pid -> why: objects the simulation made out of band
        self.sim_deleted: set[str] = set()  # pids deleted out of band
        # (pid, created_at) -> tag keys added out of band (a derived identity's pid outlives its object)
        self.foreign_tags: dict[tuple[str, float], set[str]] = {}
        # --- what the engine reported
        self.suspects: set[str] = set()  # orphan-suspect pids recover reported
        self.released: set[str] = set()  # pids of rows released (retain_on_delete)
        self.ever_dbr: set[str] = set()  # addresses that were delete-before-replace at some point
        self.history: dict[str, dict[str, Any]] = {}  # pid -> last view seen
        self.checker = Checker(self)
        self.violations: list[Violation] = []
        self.current_program: dict[str, Any] = {"resources": [], "secret_v": 1}
        self.protect_lifted = False  # the final phase lifted `protect` (a user's way out of plan.protected)

    # ------------------------------------------------------------------ engine runs

    def _config(self, program: dict[str, Any]) -> dict[str, Any]:
        return {**CONFIG, "sim": json.dumps(program, sort_keys=True)}

    def _secrets(self, program: dict[str, Any]) -> dict[str, Any]:
        return {SECRET_REF: secret_value(int(program.get("secret_v", 1)))}

    def run(self, program: dict[str, Any], *, plan_only: bool = False, recover_only: bool = False) -> dict[str, Any]:
        """One in-process engine run; an exception becomes ``{"status": "error", …}``."""
        try:
            return adapter.run(self.program_path, stack=STACK, store_path=self.store_path, providers=self.providers,
                               registries={"fake": self.registry}, config=self._config(program),
                               secrets=self._secrets(program), answers={"secrets": [SECRET_REF]},
                               plan_only=plan_only, recover_only=recover_only, settings=dict(self.settings))
        except Exception as exc:  # noqa: BLE001 - the step records it; invariants judge it
            codes = sorted({d.code for d in getattr(exc, "diagnostics", []) or []})
            logs = " | ".join(str(entry.get("message", ""))[-600:] for entry in getattr(exc, "logs", None) or []
                              if isinstance(entry, dict) and entry.get("level") == "error")
            return {"status": "error", "error": f"{type(exc).__name__}: {exc}{' | ' + logs if logs else ''}",
                    "codes": codes,
                    "traceback": traceback.format_exc()[-3000:]}

    def job(self, program: dict[str, Any]) -> dict[str, Any]:
        return {"program": self.program_path, "stack": STACK, "store": f"sqlite:{self.store_path}",
                "providers": self.providers, "registries": {"fake": self.registry},
                "config": self._config(program), "secrets": self._secrets(program),
                "answers": {"secrets": [SECRET_REF]}, "settings": dict(self.settings)}

    def crash(self, program: dict[str, Any], crash: dict[str, Any]) -> dict[str, Any]:
        """A run that dies: engine-side points by ``BULDOZ_FAULT`` (the engine
        SIGKILLs itself), C2/C3 held by the fake and killed by the harness.
        Returns ``{reached, exit, result?}``."""
        self.jobs += 1
        path = str(self.workdir / f"job{self.jobs}.json")
        point = crash["point"]
        if point in ("C2", "C3"):
            self.control.control("crash_at", point=point, op=crash.get("op"), type=crash.get("type"))
            proc = adapter.engine_process("run", self.job(program), path)
            event = None
            try:
                while event is None and proc.poll() is None:
                    event = self.control.control("wait_event", timeout=0.5)
            finally:
                _kill_group(proc)
                out, err = proc.communicate(timeout=60)
            if event is not None:
                self.control.control("abandon", event_id=event["id"])
            reached = event is not None
        else:
            proc = adapter.engine_process("run", self.job(program), path, fault=point)
            try:
                out, err = proc.communicate(timeout=300)
            finally:
                _kill_group(proc)
            reached = proc.returncode == -signal.SIGKILL or point.startswith("store:")
        result = _last_json(out)
        return {"reached": reached, "exit": proc.returncode, "result": result,
                "stderr": err.decode(errors="replace")[-3000:] if proc.returncode not in (0, 6, -9) else ""}

    # ------------------------------------------------------------------ inspection

    def snapshot(self) -> dict[str, Any]:
        objects = self.control.control("objects")
        rows = {a: w["data"] for a, w in adapter.state(self.store_path, STACK, include_gone=True).items()}
        open_entries = adapter.store_info(self.store_path, STACK)["open_journal"]
        for obj in objects:
            self.history[obj["pid"]] = obj
        for row in rows.values():
            if row.get("status") == "gone" and (row.get("tombstone") or {}).get("reason") == "released" \
                    and row.get("pid"):
                self.released.add(row["pid"])
        return {"objects": {o["pid"]: o for o in objects}, "rows": rows, "open": open_entries}

    def last_call(self) -> int:
        calls = self.control.control("calls", since=0)
        return calls[-1]["seq"] if calls else 0

    def mutating_calls(self, since: int) -> list[dict[str, Any]]:
        return [c for c in self.control.control("calls", since=since) if c["op"] in MUTATING]

    def note_report(self, result: dict[str, Any] | None) -> None:
        """Orphan suspects of a recover report (an apply's or a `recover`'s)."""
        report = (result or {}).get("recovery") or {}
        for suspect in report.get("orphan_suspects") or []:
            for candidate in suspect.get("candidates") or []:
                self.suspects.add(candidate["pid"])

    def note_program(self, program: dict[str, Any]) -> None:
        self.current_program = program
        for res in program["resources"]:
            if res["opts"].get("dbr") or (res["kind"] in ("Named",) and "name" in res["props"]) or \
                    res["kind"] in ("Composite", "Single", "Member", "Rule"):
                # explicit delete_before_replace, or a literal natural key (a replace deletes first)
                self.ever_dbr.add(_address(res))

    # ------------------------------------------------------------------ faults

    def arm(self, faults: list[dict[str, Any]]) -> None:
        self.control.control("calm")
        for fault in faults:
            (name, params), = fault.items()
            self.control.control(name, **params)

    def settle(self) -> None:
        """Time passes between two steps: lags catch up, operations in flight end."""
        self.control.control("settle")


def _address(res: dict[str, Any]) -> str:
    return f"{res['group']}/{res['name']}" if res.get("group") else res["name"]


def _kill_group(proc) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _last_json(out: bytes) -> dict[str, Any] | None:
    lines = out.decode(errors="replace").strip().splitlines()
    if not lines:
        return None
    try:
        return json.loads(lines[-1])
    except ValueError:
        return None


# --------------------------------------------------------------------------- steps


def _summary(result: dict[str, Any] | None) -> str:
    if not result:
        return "no result"
    if result.get("status") == "error":
        return f"error {result.get('codes') or ''} {result['error'][:200]}"
    counts: dict[str, int] = {}
    for outcome in (result.get("outcomes") or {}).values():
        counts[outcome["status"]] = counts.get(outcome["status"], 0) + 1
    rec = result.get("recovery") or {}
    entries = rec.get("entries") or []
    bits = [result.get("status", "?")]
    if counts:
        bits.append(" ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    if entries:
        bits.append("recovered " + ",".join(f"{e.get('op')}:{e.get('resolution')}" for e in entries))
    if rec.get("orphan_suspects"):
        bits.append(f"suspects={sum(len(s.get('candidates') or []) for s in rec['orphan_suspects'])}")
    failed = [o for o in (result.get("outcomes") or {}).values() if o["status"] == "failed"]
    if failed:
        bits.append("failed: " + "; ".join(
            f"{o['address']} {o['kind']} {(o.get('error') or {}).get('class', '')}"
            f"/{(o.get('error') or {}).get('code', '')}" for o in failed[:4]))
    return " ".join(bits)


def _fault_text(faults: list[dict[str, Any]]) -> str:
    out = []
    for fault in faults:
        (name, p), = fault.items()
        what = p.get("error")
        what = what.get("class") if isinstance(what, dict) else what
        out.append(f"{name}({p.get('op', '')} {p.get('type') or '*'} {what or ''}"
                   f"{' x' + str(p['times']) if p.get('times', 1) != 1 else ''}"
                   f"{' created' if p.get('created') else ''}{' step=' + p['step'] if p.get('step') else ''}"
                   f"{' polls=' + str(p['polls']) if 'polls' in p else ''}"
                   f"{' reads=' + str(p['reads']) if 'reads' in p else ''}"
                   f"{' lists=' + str(p['lists']) if 'lists' in p else ''}"
                   f"{' rate=' + str(p['rate']) if 'rate' in p else ''})".replace("( ", "("))
    return " ".join(out)


def run_scenario(scenario: Scenario, socket: str, control: Any, *, verbose: bool = False,
                 workdir: Path | None = None) -> tuple[list[Violation], list[str]]:
    """Runs every step, then the final phase. Returns (violations, trace)."""
    trace: list[str] = []

    def log(line: str) -> None:
        trace.append(line)
        if verbose:
            print(line, flush=True)

    control.control("reset")
    own_dir = workdir is None
    workdir = workdir or Path(tempfile.mkdtemp(prefix="bzsim-"))
    try:
        world = World(workdir, socket, control, scenario, log)
        log(f"seed {scenario.seed} settings {json.dumps(scenario.settings, sort_keys=True)} "
            f"store_id {world.store_id}")
        for index, step in enumerate(scenario.steps):
            world.settle()
            before = world.snapshot()
            line = _do_step(world, step)
            log(f"#{index} {line}")
            after = world.snapshot()
            found = world.checker.after_step(step, before, after)
            for v in found:
                v.step = index
                log(f"   !! {v}")
            world.violations += found
            if any(v.fatal for v in found):
                break
        else:
            found = _final(world, log)
            for v in found:
                v.step = "final"
                log(f"   !! {v}")
            world.violations += found
        return world.violations, trace
    finally:
        try:
            control.control("calm")
        except Exception:  # noqa: BLE001 - the daemon may be gone
            pass
        if own_dir:
            shutil.rmtree(workdir, ignore_errors=True)


def _refused_retained(result: dict[str, Any] | None) -> bool:
    """A program the planner refuses because a retained child of a collection
    would outlive its deleted parent (plan.retained_child, F6):
    what a user does is keep the parent, so it never becomes the program."""
    return "plan.retained_child" in ((result or {}).get("codes") or [])


def _do_step(world: World, step: dict[str, Any]) -> str:
    do = step["do"]
    previous = world.current_program
    if "program" in step and do != "protected":  # the protected step's program is refused, never the program
        world.note_program(step["program"])
    try:
        return _run_step(world, step)
    finally:
        crash = step.get("_crash") or {}
        if _refused_retained(step.get("_result")) or "plan.retained_child" in (crash.get("stderr") or ""):
            world.current_program = previous  # (a crash step's run dies of the PlanError: exit 1, stderr)


def _run_step(world: World, step: dict[str, Any]) -> str:
    do = step["do"]
    changes = " ".join(step.get("changes") or []) or "-"
    if do == "apply":
        world.arm(step.get("faults") or [])
        result = world.run(step["program"])
        world.note_report(result)
        step["_result"] = result
        faults = _fault_text(step.get("faults") or [])
        return f"apply [{changes}]{' faults: ' + faults if faults else ''} -> {_summary(result)}"
    if do == "crash":
        world.arm(step.get("faults") or [])
        crash = world.crash(step["program"], step["crash"])
        world.note_report(crash.get("result"))
        world.control.control("calm")  # no crash rule may outlive its step (an in-process run would hang on it)
        world.settle()
        adapter.expire_leases(world.store_path, STACK)  # the dead run's lease runs out
        where = " ".join(str(v) for v in step["crash"].values() if v)
        text = (f"crash [{changes}] at {where}{' faults: ' + _fault_text(step['faults']) if step.get('faults') else ''}"
                f" -> {'killed' if crash['reached'] and crash['exit'] == -9 else 'exit ' + str(crash['exit'])}"
                f"{'' if crash['reached'] else ' (point not reached: ' + _summary(crash.get('result')) + ')'}")
        step["_crash"] = crash
        if step.get("recover"):
            since = world.last_call()
            result = world.run(step["program"], recover_only=True)
            world.note_report(result)
            step["_recover"] = result
            step["_recover_calls"] = world.mutating_calls(since)
            text += f"; recover -> {_summary(result)}"
        return text
    if do == "plan":
        since = world.last_call()
        result = world.run(step["program"], plan_only=True)
        step["_result"] = result
        step["_calls"] = world.mutating_calls(since)
        kinds: dict[str, int] = {}
        for action in result.get("actions") or []:
            kinds[action["kind"]] = kinds.get(action["kind"], 0) + 1
        return f"plan -> {result.get('status')} {' '.join(f'{k}={v}' for k, v in sorted(kinds.items()))}" + (
            f" {result['error'][:200]}" if result.get("status") == "error" else "")
    if do == "protected":
        # refused when a removed resource's row says protected (its create may have failed: no row)
        kept = {_address(r) for r in step["program"]["resources"]}
        rows = adapter.state(world.store_path, STACK, include_gone=False)
        step["_expect_refusal"] = any(
            ((w["data"].get("lifecycle") or {}).get("protect") and w["data"].get("status") in ("live", "partial",
                                                                                             "tainted"))
            for a, w in rows.items() if a not in kept and a in {_address(r) for r in world.current_program["resources"]})
        result = world.run(step["program"])
        world.note_report(result)
        step["_result"] = result
        if not step["_expect_refusal"] and not _refused_retained(result):
            world.note_program(step["program"])  # nothing protected to keep: applied, it is the program now
        return f"apply without protected {step['target']} -> {_summary(result)}"
    if do == "oob":
        return "oob " + _oob(world, step)
    raise AssertionError(do)


def _oob(world: World, step: dict[str, Any]) -> str:
    """Out-of-band changes: what another tool or a person does to the cloud."""
    rng = random.Random(step["value_seed"])
    rows = {a: d for a, d in adapter.state(world.store_path, STACK, include_gone=False).items()}
    objects = {o["pid"]: o for o in world.control.control("objects")}
    tracked = sorted((a, w["data"]) for a, w in rows.items()
                     if w["data"].get("pid") in objects and w["data"].get("status") in ("live", "partial", "tainted"))
    what = step["what"]
    if what in ("foreign_object", "other_store"):
        n = step["pick"]
        if what == "foreign_object":
            kind = rng.choice(["Tagged", "TaggedLate", "Opaque"])
            props = {"Tagged": {"Name": f"foreign-{n}", "Tags": [{"Key": "owner", "Value": "someone"}]},
                     "TaggedLate": {"Description": f"foreign {n}"}, "Opaque": {"Payload": f"foreign {n}"}}[kind]
        else:  # another installation (other store id) using this stack and one of its addresses
            names = [_address(r) for r in world.current_program["resources"]] or ["r1"]
            kind, address = "Tagged", names[n % len(names)]
            props = {"Name": f"other-{n}", "Tags": [{"Key": "buldoz:managed-by", "Value": "otherstore0000000000000000"},
                                                    {"Key": "buldoz:stack", "Value": STACK},
                                                    {"Key": "buldoz:address", "Value": address}]}
        made = world.control.control("create", instance=INSTANCE, type=KINDS[kind]["type"], properties=props)
        world.foreign[made["pid"]] = what
        return f"{what} {kind} {made['pid'].rsplit('/', 1)[-1]}"
    if what == "delete":
        candidates = tracked
    elif what == "drift":
        from .model import DRIFT

        candidates = [(a, d) for a, d in tracked if TYPE_KIND.get(d.get("type", "").split("@")[0]) in DRIFT]
    else:
        candidates = [(a, d) for a, d in tracked if "Tags" in (objects[d["pid"]].get("properties") or {})]
    if not candidates:
        return f"{what}: nothing to act on"
    address, row = candidates[step["pick"] % len(candidates)]
    pid = row["pid"]
    if what == "delete":
        world.control.control("delete", pid=pid)
        world.sim_deleted.add(pid)
        return f"delete {address}"
    if what == "drift":
        from .model import DRIFT

        prop, make = DRIFT[TYPE_KIND[row["type"].split("@")[0]]]
        world.control.control("mutate", pid=pid, patch={prop: make(rng)})
        return f"drift {address}.{prop}"
    tags = list(objects[pid]["properties"].get("Tags") or [])
    if what == "foreign_tag":
        key = f"ext-{step['pick'] % 97}"
        tags = [t for t in tags if t["Key"] != key] + [{"Key": key, "Value": "theirs"}]
        world.foreign_tags.setdefault((pid, objects[pid].get("created_at")), set()).add(key)
        world.control.control("mutate", pid=pid, patch={"Tags": tags})
        return f"foreign tag {key} on {address}"
    tags = [t for t in tags if t["Key"] != "buldoz:address"]
    world.control.control("mutate", pid=pid, patch={"Tags": tags})
    return f"strip address marker of {address}"


# --------------------------------------------------------------------------- final phase


def _unwind_renames(program: dict[str, Any]) -> dict[str, Any]:
    """The program with every rename undone (the last alias is the old name)."""
    program = json.loads(json.dumps(program))
    renamed = {}
    for res in program["resources"]:
        aliases = res["opts"].pop("aliases", None)
        if aliases:
            renamed[res["name"]] = aliases[-1]
            res["name"] = aliases[-1]
    for res in program["resources"]:
        for key, value in res["props"].items():
            if isinstance(value, dict) and value.get("ref") in renamed:
                res["props"][key] = {**value, "ref": renamed[value["ref"]]}
    return program


def _final(world: World, log) -> list[Violation]:
    """The faults stop; recover; apply the last program until a plan is empty
    (at most 4 applies: a possible replace resolving to a replace is stopped
    `exceeded` and needs the next plan, 08); then every invariant, strictly."""
    found: list[Violation] = []
    program = world.current_program
    world.control.control("calm")
    adapter.expire_leases(world.store_path, STACK)
    before = world.snapshot()
    result = world.run(program, recover_only=True)
    world.note_report(result)
    log(f"final recover -> {_summary(result)}")
    after = world.snapshot()
    found += world.checker.after_recover(result, before, after)
    unprotected = False
    for attempt in range(4):
        before = world.snapshot()
        result = world.run(program)
        world.note_report(result)
        log(f"final apply {attempt + 1} -> {_summary(result)}")
        if result.get("status") == "error" and "plan.protected" in (result.get("codes") or []) and not unprotected:
            # what a user does: lift the protection the needed replace or delete runs into
            program = json.loads(json.dumps(program))
            for res in program["resources"]:
                res["opts"].pop("protect", None)
            world.note_program(program)
            unprotected = world.protect_lifted = True
            log("final: protect lifted (a replace of a protected resource is refused, plan.protected)")
            continue
        if result.get("status") == "error" and "plan.move_refused" in (result.get("codes") or []) and attempt < 3:
            # what a user does with a rename refused because its source must be
            # finished first (14: a `partial` source): finish it under its old
            # name, then rename
            unwound = _unwind_renames(program)
            log("final: renames undone for one apply (plan.move_refused)")
            log(f"final apply (old names) -> {_summary(world.run(unwound))}")
            continue
        after = world.snapshot()
        found += world.checker.after_step({"do": "apply", "program": program, "_result": result},
                                          before, after)
        found += world.checker.final_apply(result)
        # what `plan` asks for when an entry is open: `bdz recover` first
        world.note_report(world.run(program, recover_only=True))
        planned = world.run(program, plan_only=True)
        if planned.get("status") == "error":
            found.append(Violation("final-plan-error", planned["error"][:500]))
            break
        if not planned.get("actions"):
            log(f"final plan empty after {attempt + 1} apply(ies)")
            break
        log("final plan: " + ", ".join(f"{a['kind']} {a['address']}" for a in planned["actions"][:8]))
    else:
        found.append(Violation("no-convergence", "4 applies of the last program in a calm cloud and the plan "
                                                 "still has actions: " + ", ".join(
                                                     f"{a['kind']} {a['address']} ({a.get('reason', '')})"
                                                     for a in planned.get("actions", [])[:6])))
    found += world.checker.converged(program, world.snapshot())
    return found
