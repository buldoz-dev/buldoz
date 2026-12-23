"""PP-12, PP-13, PP-14 (19 § Conformance): ``bdz.Command``, the SDK built-in
project provider (``cmd = { project = "buldoz:command", code = ["ops"] }``)
through the pinned buldoz-python and the real ``bdz``.

The commands run ``ops/rec.py``, which appends one JSON line per run to the
run log (``RUNLOG``): its argv, working directory and a few variables — the
call log of these tests. ``ops/tasks.py`` holds a callable."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import sys
import textwrap

import pytest

import adapter

from .conftest import Project

PY = sys.executable
REC = textwrap.dedent("""\
    import json, os, sys
    with open(os.environ["RUNLOG"], "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "stage": os.environ.get("STAGE"),
                            "secret": os.environ.get("PP4_SECRET")}) + "\\n")
    print("out:" + " ".join(sys.argv[1:]))
    print("err:" + " ".join(sys.argv[1:]), file=sys.stderr)
""")
TASKS = textwrap.dedent("""\
    def seed(call):
        return f"seeded {call.op} {call.environment.get('STAGE')}"
""")
SECRET = "pp14-secret-plaintext-0123456789"
PASSPHRASE = "pp14-passphrase-0123456789"
ENV = {"PP4_SECRET": SECRET, "BULDOZ_PASSPHRASE": PASSPHRASE}


class CommandProject:
    def __init__(self, project: Project, extra: str = ""):
        self.p = project
        root = project.root
        (root / "ops").mkdir()
        (root / "ops" / "__init__.py").write_text("")
        (root / "ops" / "rec.py").write_text(REC)
        (root / "ops" / "tasks.py").write_text(TASKS)
        (root / "other.py").write_text(TASKS)
        (root / "work").mkdir()
        self.log = root / "runlog.jsonl"
        project.write_toml(f'cmd = {{ project = "buldoz:command", code = ["ops"]{extra} }}')

    def program(self, body: str) -> None:
        (self.p.root / "main.py").write_text(
            "import buldoz\nfrom buldoz import ResourceOptions, export, secret_ref\n"
            "from buldoz.command import Command\n"
            f"RUNLOG = {str(self.log)!r}\nPY = {PY!r}\n"
            "def rec(*args):\n    return [PY, 'ops/rec.py', *args]\n"
            + textwrap.dedent(body), "utf-8")

    def runs(self) -> list[dict]:
        """The runs so far (and truncate the log)."""
        if not self.log.is_file():
            return []
        lines = self.log.read_text("utf-8").splitlines()
        self.log.write_text("", "utf-8")
        return [json.loads(line) for line in lines if line]

    def argvs(self) -> list[list[str]]:
        return [r["argv"] for r in self.runs()]


@pytest.fixture
def cmd(project) -> CommandProject:
    return CommandProject(project)


def _actions(plan: dict) -> list[tuple[str, str]]:
    return sorted((a["kind"], a["address"]) for a in plan["actions"])


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _raw_row(project: Project, address: str) -> dict:
    return adapter.state(str(project.root / ".buldoz" / "state.db"), "demo")[address]["data"]


# --------------------------------------------------------------------------- PP-12


def test_pp12_create_runs_once_and_the_lock_pins_the_builtin(cmd):
    p = cmd.p
    cmd.program('Command("seed", create=rec("create", "$HOME"), environment={"RUNLOG": RUNLOG, "STAGE": "dev"})\n')
    plan = p.plan()
    [action] = plan["actions"]
    assert (action["kind"], action["type"], action["not_observable"]) == ("create", "cmd:Command", True)
    p.ok("apply", "--yes")
    [run] = cmd.runs()
    assert run["argv"] == ["create", "$HOME"]  # argv: no shell expanded it
    assert run["cwd"] == str(p.root) and run["stage"] == "dev"
    assert p.plan()["actions"] == []  # second plan empty
    assert cmd.runs() == []
    lock = json.loads((p.root / "buldoz.lock").read_text())
    pin = lock["providers"]["cmd"]
    assert pin["project"] == "buldoz:command" and pin["code_dirs"] == ["ops"]
    assert lock["registries"]["cmd"]["version"] == pin["fingerprint"]
    declaration = json.loads((p.root / ".buldoz" / "providers" / "cmd.json").read_text())
    assert declaration["project"] == "buldoz:command" and declaration["allow"] == {"run": True}  # implied
    # the code dirs are pinned: a byte in ops/ changes the fingerprint, --locked refuses before any spawn
    (p.root / "ops" / "tasks.py").write_text(TASKS + "# edited\n")
    refused = p.bdz("plan", "--locked")
    assert refused.code == 1 and "[providers] cmd" in refused.stderr and "changed: code, fingerprint" in refused.stderr


def test_pp12_string_form_goes_through_the_shell(cmd):
    p = cmd.p
    cmd.program('''
        Command("shell", create=f"{PY} ../ops/rec.py create $((40+2)) | cat", dir="work",
                environment={"RUNLOG": RUNLOG})
        Command("argv", create=rec("create", "$((40+2))", "|", "cat"), environment={"RUNLOG": RUNLOG})
    ''')
    p.ok("apply", "--yes")
    runs = {tuple(r["argv"]): r for r in cmd.runs()}
    assert set(runs) == {("create", "42"), ("create", "$((40+2))", "|", "cat")}
    assert runs[("create", "42")]["cwd"] == str(p.root / "work")  # dir= under the root


def test_pp12_triggers_replace_naming_the_trigger(cmd):
    p = cmd.p
    body = ('Command("seed", create=rec("create"), delete=rec("delete"), environment={{"RUNLOG": RUNLOG}}, '
            'triggers=["{v}"])\n')
    cmd.program(body.format(v="v1"))
    p.ok("apply", "--yes")
    assert cmd.argvs() == [["create"]]
    cmd.program(body.format(v="v2"))
    plan = p.plan()
    kinds = {a["kind"]: a for a in plan["actions"]}
    assert set(kinds) == {"replace.delete", "replace.create"}
    assert kinds["replace.create"]["reason"] == 'trigger 1 ("v2") changed'  # the trigger, named (19 PP4-3)
    p.ok("apply", "--yes")
    assert cmd.argvs() == [["delete"], ["create"]]  # not observable: delete first, then create
    assert p.plan()["actions"] == []
    assert len(p.row("seed")["replace_on_hashes"]) == 1  # one digest per trigger (03)


def test_pp12_update_command_runs_alone_on_an_input_change(cmd):
    p = cmd.p
    body = ('Command("seed", create=rec("create"), update=rec("update"), delete=rec("delete"), '
            'environment={{"RUNLOG": RUNLOG, "STAGE": "{stage}"}})\n')
    cmd.program(body.format(stage="a"))
    p.ok("apply", "--yes")
    assert cmd.argvs() == [["create"]]
    cmd.program(body.format(stage="b"))
    assert _actions(p.plan()) == [("update", "seed")]
    p.ok("apply", "--yes")
    [run] = cmd.runs()
    assert (run["argv"], run["stage"]) == (["update"], "b")
    assert p.plan()["actions"] == []


def test_pp12_without_update_any_change_replaces(cmd):
    p = cmd.p
    body = ('Command("seed", create=rec("create", "{v}"), delete=rec("delete", "{v}"), '
            'environment={{"RUNLOG": RUNLOG}})\n')
    cmd.program(body.format(v="1"))
    p.ok("apply", "--yes")
    cmd.runs()
    cmd.program(body.format(v="2"))
    assert _actions(p.plan()) == [("replace.create", "seed"), ("replace.delete", "seed")]
    p.ok("apply", "--yes")
    assert cmd.argvs() == [["delete", "1"], ["create", "2"]]  # the delete command the row kept


def test_pp12_node_removed_runs_the_delete_command_from_the_row(cmd):
    p = cmd.p
    cmd.program('Command("seed", create=rec("create"), delete=rec("delete"), environment={"RUNLOG": RUNLOG})\n')
    p.ok("apply", "--yes")
    cmd.runs()
    cmd.program('export("nothing", "left")\n')
    assert _actions(p.plan()) == [("delete", "seed")]
    p.ok("apply", "--yes")
    assert cmd.argvs() == [["delete"]]
    assert p.plan()["actions"] == []


def test_pp12_callables_from_code_dirs_only(cmd):
    p = cmd.p
    cmd.program('''
        from ops.tasks import seed
        Command("warm", create=seed, environment={"STAGE": "dev"})
    ''')
    p.ok("apply", "--yes")
    row = p.row("warm")
    assert row["applied_inputs"]["create"] == {"call": "ops.tasks:seed"}
    assert row["observed"]["stdout"] == sha(b"seeded create dev")
    # outside the code dirs: refused at synth (a function), and by the worker ({"call": …})
    cmd.program('''
        from other import seed
        Command("bad", create=seed)
    ''')
    refused = p.bdz("plan")
    assert refused.code != 0 and "is not under a `code` dir" in refused.stdout + refused.stderr
    cmd.program('Command("bad", create={"call": "other:seed"})\n')
    failed = p.bdz("apply", "--yes")
    assert failed.code != 0
    assert "ProviderImportOutsideBoundary" in failed.stdout + failed.stderr


def test_pp12_config_refuses_a_contrary_allowance_and_unknown_builtins(project):
    project.write_toml('cmd = { project = "buldoz:command", allow = { run = false } }')
    refused = project.bdz("plan")
    assert refused.code == 1 and "implies `allow.run = true`" in refused.stderr
    project.write_toml('cmd = { project = "buldoz:shell" }')
    refused = project.bdz("plan")
    assert refused.code == 1 and "names no SDK built-in" in refused.stderr and "buldoz:command" in refused.stderr


# --------------------------------------------------------------------------- PP-13


def test_pp13_worker_killed_mid_create_taints_and_recover_runs_nothing(cmd):
    p = cmd.p
    mark = p.root / "killed-once"
    kill = f"[ -e {shlex.quote(str(mark))} ] || {{ touch {shlex.quote(str(mark))}; kill -9 $PPID; }}"
    create = f"{PY} ops/rec.py create; {kill}"
    cmd.program(f'Command("seed", create={create!r}, delete=rec("delete"), environment={{"RUNLOG": RUNLOG}})\n')
    failed = p.bdz("apply", "--yes")
    assert failed.code != 0, failed.stdout + failed.stderr
    assert cmd.argvs() == [["create"]]  # it ran once; its answer was lost with the worker
    p.ok("recover")
    assert cmd.runs() == []  # recover re-runs nothing
    row = p.row("seed")
    assert (row["status"], row["taint_reason"]) == ("tainted", "action interrupted")
    plan = p.plan()
    kinds = {a["kind"]: a for a in plan["actions"]}
    assert set(kinds) == {"replace.delete", "replace.create"}
    assert kinds["replace.create"]["reason"] == "action interrupted"
    p.ok("apply", "--yes")
    assert cmd.argvs() == [["delete"], ["create"]]  # the delete command first, then create
    assert p.plan()["actions"] == []


def test_pp13_non_zero_exit_is_fatal_with_the_redacted_stderr_tail(cmd):
    p = cmd.p
    p.ok("state", "init", "--kek", "passphrase", env=ENV)
    cmd.program('''
        Command("fails", create="echo first >&2; echo leaked-$PP4_SECRET >&2; exit 4",
                environment={"PP4_SECRET": secret_ref("env:PP4_SECRET")})
    ''')
    failed = p.bdz("apply", "--yes", env=ENV)
    text = failed.stdout + failed.stderr
    assert failed.code != 0
    assert "exited with 4" in text and "first\nleaked-(sensitive)" in text  # the tail, redacted
    assert SECRET not in text
    failed_again = p.bdz("apply", "--yes", env=ENV)  # Fatal: not retried, nothing recorded
    assert "exited with 4" in failed_again.stdout + failed_again.stderr
    assert adapter.state(str(p.root / ".buldoz" / "state.db"), "demo").get("fails", {}).get(
        "data", {}).get("status") in (None, "gone")


def test_pp13_the_deadline_kills_a_hanging_command(cmd):
    p = cmd.p
    pidfile = p.root / "sleep.pid"
    cmd.program(f'''
        Command("hangs", create="sleep 120 & echo $! > {pidfile}; wait",
                opts=ResourceOptions(custom_timeouts={{"create": "2s"}}))
    ''')
    failed = p.bdz("apply", "--yes", timeout=90)
    text = failed.stdout + failed.stderr
    assert failed.code != 0 and "killed at the action's deadline" in text
    pid = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


# --------------------------------------------------------------------------- PP-14


def test_pp14_outputs_are_digests_shown_with_v_and_a_secret_env_leaks_nowhere(cmd):
    p = cmd.p
    p.ok("state", "init", "--kek", "passphrase", env=ENV)
    cmd.program('''
        Command("seed", create=rec("create", "visible-text"),
                environment={"RUNLOG": RUNLOG, "PP4_SECRET": secret_ref("env:PP4_SECRET")})
        Command("quiet", create="echo hidden-$((40+2))",
                opts=ResourceOptions(additional_secret_outputs=["stdout"]))
    ''')
    applied = p.bdz("apply", "--yes", "-v", env=ENV)
    assert applied.code == 0, applied.stdout + applied.stderr
    [run] = cmd.runs()
    assert run["secret"] == SECRET  # resolved at apply, in the worker's memory only
    shown = applied.stdout + applied.stderr
    assert "stdout: out:create visible-text" in shown and "stderr: err:create visible-text" in shown  # -v
    assert "hidden-42" not in shown and "<redacted>" in shown  # marked sensitive: not even shown

    seed = _raw_row(p, "seed")
    assert seed["observed"]["stdout"] == sha(b"out:create visible-text\n")
    assert seed["observed"]["stderr"] == sha(b"err:create visible-text\n")
    secret = seed["applied_inputs"]["environment"]["PP4_SECRET"]
    assert isinstance(secret, dict) and secret.get("$t") == "hmac"  # HMAC in applied_inputs
    quiet = _raw_row(p, "quiet")
    assert isinstance(quiet["observed"]["stdout"], dict) and quiet["observed"]["stdout"]["$t"] == "enc"

    second = p.plan("-v", env=ENV)
    assert second["actions"] == []
    db = p.root / ".buldoz" / "state.db"
    stored = b"".join(f.read_bytes() for f in sorted(db.parent.glob(db.name + "*")))
    for leaked in (b"out:create visible-text", b"err:create", b"hidden-42", SECRET.encode()):
        assert leaked not in stored  # never the text, never the secret
    assert SECRET not in shown + json.dumps(second)
    assert SECRET.encode() not in (p.root / "buldoz.lock").read_bytes()


def test_pp14_the_apply_output_folds_each_commands_output_under_its_action(cmd):
    """19 § bdz.Command (PP4 open question 2, decided 12-23): the default
    apply output shows the last lines of a command's output under its action
    (an engine-side capture of the worker's lines per action), `-v` all of
    them; a stream marked sensitive stays `<redacted> (N bytes, sensitive)`;
    `--json` gives them as `log` events naming the action."""
    p = cmd.p
    loop = "for i in 1 2 3 4 5 6 7 8; do echo line-$i; done"
    cmd.program(f'''
        Command("many", create={loop!r})
        Command("quiet", create="echo hidden-$((40+2))",
                opts=ResourceOptions(additional_secret_outputs=["stdout"]))
    ''')
    applied = p.ok("apply", "--yes")
    lines = applied.stdout.splitlines()
    many = next(i for i, line in enumerate(lines) if line.split()[:3] == ["done", "create", "many"])
    folded = lines[many + 1:many + 7]
    assert folded[0].strip() == "… 3 earlier lines (-v shows them all)"
    assert [line.strip().rsplit(" ", 1)[-1] for line in folded[1:]] == [f"line-{i}" for i in range(4, 9)]
    assert all(" stdout: line-" in line for line in folded[1:])
    quiet = next(i for i, line in enumerate(lines) if line.split()[:3] == ["done", "create", "quiet"])
    assert lines[quiet + 1].strip().endswith("stdout: <redacted> (10 bytes, sensitive)")
    assert "hidden-42" not in applied.stdout + applied.stderr

    cmd.program(f'Command("many", create={(loop + " # v2")!r})\n')
    verbose = p.ok("apply", "--yes", "-v")
    assert all(f"stdout: line-{i}" in verbose.stderr for i in range(1, 9))  # -v: every line, as it came
    assert "earlier line" not in verbose.stdout

    cmd.program(f'Command("many", create={(loop + " # v3")!r})\n')
    events = [json.loads(line) for line in p.ok("apply", "--yes", "--json").stdout.splitlines()]
    logs = [e for e in events if e["event"] == "log" and e.get("address") == "many"]
    assert [e["message"].rsplit(" ", 1)[-1] for e in logs if "stdout:" in e["message"]] == \
        [f"line-{i}" for i in range(1, 9)]
    apply_event = next(e for e in events if e["event"] == "apply")
    assert {e["action"] for e in logs} <= set(apply_event["outcomes"])


def test_pp14_a_delete_command_gets_its_secret_refs_back(cmd):
    """19 § Secrets (decided 12-23): the row keeps the HMAC (with its ref);
    the delete of a project provider resolves the ref again at delete time —
    the delete command sees the secret, nothing stores it. A ref that cannot
    be resolved then fails the delete before it runs, the row kept."""
    p = cmd.p
    p.ok("state", "init", "--kek", "passphrase", env=ENV)
    body = ('Command("seed", create=rec("create"), delete=rec("delete"), '
            'environment={"RUNLOG": RUNLOG, "PP4_SECRET": secret_ref("env:PP4_SECRET")})\n')
    cmd.program(body)
    p.ok("apply", "--yes", env=ENV)
    assert [r["secret"] for r in cmd.runs()] == [SECRET]
    cmd.program('export("nothing", "left")\n')
    # the secret gone from the environment: the delete is refused before any command runs
    refused = p.bdz("apply", "--yes", env={"BULDOZ_PASSPHRASE": PASSPHRASE})
    text = refused.stdout + refused.stderr
    assert refused.code != 0 and "secret env:PP4_SECRET" in text and "cannot be resolved for its delete" in text
    assert cmd.runs() == []
    assert _raw_row(p, "seed")["status"] == "live"
    deleted = p.bdz("apply", "--yes", "-v", env=ENV)
    assert deleted.code == 0, deleted.stdout + deleted.stderr
    [run] = cmd.runs()
    assert (run["argv"], run["secret"]) == (["delete"], SECRET)  # resolved again, at delete time
    assert SECRET not in deleted.stdout + deleted.stderr
    db = p.root / ".buldoz" / "state.db"
    assert SECRET.encode() not in b"".join(f.read_bytes() for f in sorted(db.parent.glob(db.name + "*")))


def test_pp14_a_ref_to_stdout_is_refused_at_synth(cmd):
    p = cmd.p
    cmd.program('''
        c = Command("c", create="date")
        export("out", c.stdout)
    ''')
    refused = p.bdz("plan")
    text = refused.stdout + refused.stderr
    assert refused.code != 0
    assert "cmd:Command.stdout is recorded, not referencable" in text
    assert "data source" in text and "project provider" in text
