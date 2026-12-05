"""Synth runtime against a tiny fake engine speaking the 06 framing."""

from __future__ import annotations

import json
import os
import socket
import struct
import subprocess
import sys
import textwrap
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

HELLO = {"stack": "demo", "project": "demo", "backends": {}, "mode": "resolve", "config": {"stage": "dev"}}


@dataclass
class Run:
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""

    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]

    def params(self, method: str) -> list[dict[str, Any]]:
        return [p for m, p in self.calls if m == method]


def _read_exactly(sock: socket.socket, n: int) -> bytes | None:
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            return None
        data += chunk
    return data


def run_synth(
    tmp_path: Path,
    program: str,
    handler: Callable[[str, dict[str, Any]], Any] | None = None,
    *,
    files: dict[str, str] | None = None,
    real_fd3: bool = False,
    close_after: int | None = None,
) -> Run:
    """Run ``program`` as main.py under ``python -I -m buldoz.synth``.

    ``handler(method, params)`` returns the result, or ``{"$error": {...}}``
    for an error answer. ``hello``, ``emit`` and ``log`` have defaults."""
    root = tmp_path / "prog"
    root.mkdir(exist_ok=True)
    (root / "main.py").write_text(textwrap.dedent(program))
    for name, text in (files or {}).items():
        (root / name).write_text(textwrap.dedent(text))
    synth_tmp = tmp_path / "synth-tmp"
    synth_tmp.mkdir(exist_ok=True)

    engine_end, child_end = socket.socketpair()
    env = {"PATH": os.environ.get("PATH", ""), "BULDOZ_SYNTH_TMP": str(synth_tmp), "PYTHONHASHSEED": "0"}
    if real_fd3:
        shim = (
            "import os, sys; os.dup2(int(sys.argv[1]), 3); os.set_inheritable(3, True); "
            "os.execv(sys.executable, [sys.executable, '-I', '-m', 'buldoz.synth', sys.argv[2]])"
        )
        cmd = [sys.executable, "-I", "-c", shim, str(child_end.fileno()), str(root / "main.py")]
    else:
        env["BULDOZ_SYNTH_FD"] = str(child_end.fileno())
        cmd = [sys.executable, "-I", "-m", "buldoz.synth", str(root / "main.py")]
    proc = subprocess.Popen(
        cmd, env=env, pass_fds=(child_end.fileno(),), stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=root
    )
    child_end.close()
    run = Run()
    engine_end.settimeout(30)
    try:
        while True:
            header = _read_exactly(engine_end, 4)
            if header is None:
                break
            (length,) = struct.unpack(">I", header)
            request = json.loads(_read_exactly(engine_end, length))
            method, params = request["method"], request.get("params", {})
            run.calls.append((method, params))
            if close_after is not None and len(run.calls) >= close_after:
                break
            if method == "hello":
                result: Any = HELLO
            elif method == "emit":
                result = {"ir_hash": "sha256:" + "0" * 64}
            elif method == "log":
                result = None
            else:
                result = handler(method, params) if handler else None
            if handler and method in ("emit",):
                custom = handler(method, params)
                if custom is not None:
                    result = custom
            if isinstance(result, dict) and "$error" in result:
                reply = {"id": request["id"], "error": result["$error"]}
            else:
                reply = {"id": request["id"], "result": result}
            payload = json.dumps(reply).encode()
            engine_end.sendall(struct.pack(">I", len(payload)) + payload)
    finally:
        engine_end.close()
    out, err = proc.communicate(timeout=30)
    run.returncode, run.stdout, run.stderr = proc.returncode, out.decode(), err.decode()
    return run


# --------------------------------------------------------------------------- protocol


def test_hello_first_then_calls_and_emit(tmp_path):
    def handler(method, params):
        if method == "lookup":
            return {"value": {"id": "ami-123"}}
        return None

    run = run_synth(
        tmp_path,
        """
        import buldoz.synth as s
        h = s.hello()
        v = s.call("lookup", {"kind": "lookup:aws.ec2.get_ami", "backend": None, "args": {}})
        print("hash:", s.emit({"stack": h["stack"], "ami": v["value"]["id"]}))
        """,
        handler,
    )
    assert run.returncode == 0, run.stderr
    assert run.methods() == ["hello", "lookup", "emit"]
    assert run.params("hello") == [{"synth_version": "0.1.0", "ir_versions": ["0.1"]}]
    assert run.params("emit") == [{"ir": {"stack": "demo", "ami": "ami-123"}}]
    assert "hash: sha256:" in run.stdout


def test_error_answers_raise_rpc_error(tmp_path):
    def handler(method, params):
        if method == "lookup":
            return {"$error": {"code": "LockMiss", "message": "not in buldoz.lock", "data": {"key": "sha256:abc"}}}
        return None

    run = run_synth(
        tmp_path,
        """
        import buldoz.synth as s
        try:
            s.call("lookup", {})
        except s.RpcError as e:
            s.emit({"code": e.code, "message": e.message, "data": e.data})
        """,
        handler,
    )
    assert run.returncode == 0, run.stderr
    assert run.params("emit") == [{"ir": {"code": "LockMiss", "message": "not in buldoz.lock", "data": {"key": "sha256:abc"}}}]


def test_rejected_emit_is_logged_with_origin_and_exits_1(tmp_path):
    def handler(method, params):
        if method == "emit":
            return {"$error": {"code": "InvalidIR", "message": "ir.schema at /stack", "data": [{"code": "ir.schema"}]}}
        return None

    run = run_synth(tmp_path, "import buldoz.synth as s\n\ns.emit({'nope': 1})\n", handler)
    assert run.returncode == 1
    [log] = run.params("log")
    assert log["level"] == "error" and "InvalidIR" in log["message"]
    assert log["origin"] == {"file": "main.py", "line": 3}


def test_user_exception_logs_innermost_user_frame(tmp_path):
    run = run_synth(
        tmp_path,
        """
        import helper
        helper.build()
        """,
        files={"helper.py": "def build():\n    x = 1\n    raise ValueError('bad cidr')\n"},
    )
    assert run.returncode == 1
    [log] = run.params("log")
    assert log["level"] == "error" and "ValueError: bad cidr" in log["message"]
    assert log["origin"] == {"file": "helper.py", "line": 3}
    assert "emit" not in run.methods()


def test_no_emit_just_exits_0(tmp_path):
    run = run_synth(tmp_path, "x = 1\n")
    assert run.returncode == 0 and run.methods() == ["hello"]


def test_emit_is_final(tmp_path):
    run = run_synth(
        tmp_path,
        """
        import buldoz.synth as s
        s.emit({})
        try:
            s.emit({})
        except s.RpcError as e:
            print("second:", e.code)
        """,
    )
    assert run.returncode == 0 and run.methods().count("emit") == 1
    assert "second: AlreadyEmitted" in run.stdout


def test_log_defaults_to_caller_origin(tmp_path):
    run = run_synth(tmp_path, "import buldoz.synth as s\ns.log('warning', 'careful')\ns.emit({})\n")
    assert run.params("log") == [{"level": "warning", "message": "careful", "origin": {"file": "main.py", "line": 2}}]


def test_real_fd3_channel(tmp_path):
    run = run_synth(tmp_path, "import buldoz.synth as s\ns.emit({'via': 'fd3'})\n", real_fd3=True)
    assert run.returncode == 0, run.stderr
    assert run.params("emit") == [{"ir": {"via": "fd3"}}]


def test_engine_closing_the_channel_exits_3(tmp_path):
    run = run_synth(tmp_path, "import buldoz.synth as s\ns.call('lookup', {})\n", close_after=2)
    assert run.returncode == 3


def test_without_channel_exits_2(tmp_path):
    entry = tmp_path / "main.py"
    entry.write_text("print('never')\n")
    proc = subprocess.run(
        [sys.executable, "-I", "-m", "buldoz.synth", str(entry)],
        env={"PATH": os.environ.get("PATH", ""), "BULDOZ_SYNTH_FD": "97"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 2 and "no channel" in proc.stderr and "never" not in proc.stdout


def test_hash_seed_is_fixed_even_under_dash_i(tmp_path):
    program = """
    import sys
    import buldoz.synth as s
    s.emit({"randomized": sys.flags.hash_randomization, "h": hash("buldoz"), "order": list({"a", "b", "c", "d"})})
    """
    first = run_synth(tmp_path, program)
    second = run_synth(tmp_path, program)
    assert first.returncode == second.returncode == 0
    assert first.params("emit")[0]["ir"]["randomized"] == 0
    assert first.params("emit") == second.params("emit")


# --------------------------------------------------------------------------- sandbox

PROBE = """
import buldoz.synth as s
try:
{snippet}
except PermissionError as e:
    s.call("probe", {{"blocked": True, "message": str(e)}})
else:
    s.call("probe", {{"blocked": False}})
s.emit({{}})
"""

BLOCKED = {
    "socket-connect": "import socket\n    socket.create_connection(('127.0.0.1', 9), timeout=1)",
    "socket-getaddrinfo": "import socket\n    socket.getaddrinfo('example.com', 80)",
    "socket-new": "import socket\n    socket.socket()",
    "urllib": "import urllib.request\n    urllib.request.urlopen('http://127.0.0.1:9')",
    "http-client": "import http.client\n    http.client.HTTPConnection('127.0.0.1', 9).connect()",
    "subprocess": "import subprocess\n    subprocess.run(['true'])",
    "os-system": "import os\n    os.system('true')",
    "os-exec": "import os\n    os.execv('/bin/true', ['true'])",
    "os-fork": "import os\n    os.fork()",
    "posix-spawn": "import os\n    os.posix_spawn('/bin/true', ['true'], {})",
    "write-project-file": "open('out.txt', 'w').write('x')",
    "append-project-file": "open('main.py', 'a')",
    "os-open-create": "import os\n    os.open('created.txt', os.O_CREAT | os.O_WRONLY)",
    "remove": "import os\n    os.remove('main.py')",
    "mkdir": "import os\n    os.mkdir('newdir')",
    "rename": "import os\n    os.rename('main.py', 'moved.py')",
    "shutil-copy": "import shutil\n    shutil.copyfile('main.py', 'copy.py')",
    "ctypes-dlopen": "import ctypes\n    ctypes.CDLL('libc.so.6')",
    "ctypes-call": "import ctypes\n    ctypes.pythonapi.Py_GetVersion()",
    "settrace": "import sys\n    sys.settrace(lambda *a: None)",
    "setprofile": "import sys\n    sys.setprofile(lambda *a: None)",
}


@pytest.mark.parametrize("name", sorted(BLOCKED))
def test_sandbox_blocks(tmp_path, name):
    run = run_synth(tmp_path, PROBE.format(snippet="    " + BLOCKED[name]))
    assert run.returncode == 0, run.stderr
    [probe] = run.params("probe")
    assert probe["blocked"] is True, name
    assert probe["message"].startswith("buldoz synth sandbox")
    assert not (tmp_path / "prog" / "out.txt").exists() and (tmp_path / "prog" / "main.py").exists()


ALLOWED = {
    "write-in-synth-tmp": "import os\n    open(os.path.join(os.environ['BULDOZ_SYNTH_TMP'], 'x.txt'), 'w').write('ok')",
    "mkdir-in-synth-tmp": "import os\n    os.mkdir(os.path.join(os.environ['BULDOZ_SYNTH_TMP'], 'd'))",
    "read-project-file": "open('main.py').read()",
    "import-ctypes": "import ctypes",
    "import-socket": "import socket",
    "print": "print('hello')",
}


@pytest.mark.parametrize("name", sorted(ALLOWED))
def test_sandbox_allows(tmp_path, name):
    run = run_synth(tmp_path, PROBE.format(snippet="    " + ALLOWED[name]))
    assert run.returncode == 0, run.stderr
    assert run.params("probe") == [{"blocked": False}], name


def test_no_bytecode_written_into_the_project(tmp_path):
    run = run_synth(tmp_path, "import helper\nimport buldoz.synth as s\ns.emit({})\n", files={"helper.py": "X = 1\n"})
    assert run.returncode == 0
    assert not (tmp_path / "prog" / "__pycache__").exists()


# --------------------------------------------------------------------------- cost


def test_runtime_import_cost():
    """The runtime is imported by every synth: keep it cheap (< 150 ms)."""
    code = (
        "import time; t = time.perf_counter(); import buldoz.synth.runtime, buldoz.synth.sandbox; "
        "print(time.perf_counter() - t)"
    )
    samples = []
    for _ in range(5):
        out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=30)
        samples.append(float(out.stdout))
    best = min(samples)
    print(f"runtime import: best {best * 1000:.1f} ms of {[round(s * 1000, 1) for s in samples]}")
    assert best < 0.150


def test_synth_api_outside_synth_raises():
    import buldoz.synth as s

    with pytest.raises(s.NotInSynth):
        s.call("lookup", {})
    with pytest.raises(s.NotInSynth):
        s.hello()
