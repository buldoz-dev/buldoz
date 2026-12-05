"""Synth runtime: the program's side of the synth channel (docs/specs/m0/06-synth-rpc.md).

The engine runs ``python -I -m buldoz.synth <entry.py>`` with one end of a
socketpair as **fd 3**. This module:

1. makes hash randomization deterministic (``-I`` ignores ``PYTHONHASHSEED``,
   so if randomization is on the runtime re-execs itself once with
   ``-P -s`` and ``PYTHONHASHSEED=0``, keeping fd 3);
2. sends ``hello`` and keeps the engine's answer;
3. installs the sandbox (sandbox.py), then runs the entry as ``__main__``
   with its directory first on ``sys.path``;
4. maps an uncaught exception to a structured ``log`` (level ``error``, with
   the origin of the innermost user frame) and exit code 1.

The channel is synchronous: one request at a time, each answered in order.
Framing: 4-byte big-endian length, then UTF-8 JSON (06 § Framing).

Exit codes: 0 the program returned (whether it called ``emit`` is for the
engine to judge), 1 the program raised, 2 bad invocation, 3 the engine
closed the channel.
"""

from __future__ import annotations

import json
import os
import struct
import sys
from typing import Any

__all__ = [
    "PROTOCOL_IR_VERSIONS",
    "SYNTH_VERSION",
    "NotInSynth",
    "RpcError",
    "call",
    "emit",
    "emitted",
    "hello",
    "log",
    "main",
    "add_finish_hook",
]

SYNTH_VERSION = "0.1.0"
PROTOCOL_IR_VERSIONS = ["0.1"]
DEFAULT_FD = 3
_REEXEC_GUARD = "BULDOZ_SYNTH_REEXEC"
_MAX_FRAME = 256 * 1024 * 1024


class RpcError(Exception):
    """An error answer from the engine (06: LockMiss, LookupFailed, InvalidIR, …)."""

    def __init__(self, code: str, message: str = "", data: Any = None):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message
        self.data = data


class NotInSynth(RuntimeError):
    """The synth API was used outside a synth subprocess (no channel)."""


class _ChannelClosed(Exception):
    pass


class _Channel:
    def __init__(self, fd: int):
        self.fd = fd
        self.next_id = 1

    def _read_exactly(self, n: int) -> bytes:
        chunks = []
        while n:
            chunk = os.read(self.fd, n)
            if not chunk:
                raise _ChannelClosed()
            chunks.append(chunk)
            n -= len(chunk)
        return b"".join(chunks)

    def _write_all(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            written = os.write(self.fd, view)
            view = view[written:]

    def request(self, method: str, params: dict[str, Any]) -> Any:
        request_id = self.next_id
        self.next_id += 1
        payload = json.dumps(
            {"id": request_id, "method": method, "params": params}, ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
        self._write_all(struct.pack(">I", len(payload)) + payload)
        (length,) = struct.unpack(">I", self._read_exactly(4))
        if length > _MAX_FRAME:
            raise RpcError("ProtocolError", f"frame of {length} bytes")
        reply = json.loads(self._read_exactly(length))
        if reply.get("id") != request_id:
            raise RpcError("ProtocolError", f"answer id {reply.get('id')!r} for request {request_id}")
        if "error" in reply:
            error = reply["error"] or {}
            raise RpcError(error.get("code", "Error"), error.get("message", ""), error.get("data"))
        return reply.get("result")


_state: dict[str, Any] = {"channel": None, "hello": None, "emitted": None, "root": None, "finish": []}


def add_finish_hook(hook: Any) -> None:
    """Run ``hook()`` when the program returns normally (before the runtime
    exits). The front-end uses it to emit the IR automatically (12 § B1)."""
    _state["finish"].append(hook)


def run_finish_hooks() -> None:
    hooks, _state["finish"] = list(_state["finish"]), []
    for hook in hooks:
        hook()


def _channel() -> _Channel:
    channel = _state["channel"]
    if channel is None:
        raise NotInSynth("not running inside `python -m buldoz.synth` (no synth channel)")
    return channel


# ----------------------------------------------------------------------------- public API


def call(method: str, params: dict[str, Any] | None = None) -> Any:
    """Send one request to the engine and return its result (raises ``RpcError``)."""
    try:
        return _channel().request(method, params or {})
    except _ChannelClosed:
        raise RpcError("ChannelClosed", "the engine closed the synth channel") from None


def hello() -> dict[str, Any]:
    """The engine's answer to ``hello``: ``{stack, project, backends, mode, config}``."""
    answer = _state["hello"]
    if answer is None:
        raise NotInSynth("no hello answer (not running inside buldoz synth)")
    return answer


def emit(ir: dict[str, Any]) -> str:
    """Send the IR; the engine validates it and answers its hash.

    Raises ``RpcError`` (code ``InvalidIR`` with the diagnostics in ``data``)
    when the engine rejects it. ``emit`` is final: a second call is refused."""
    if _state["emitted"] is not None:
        raise RpcError("AlreadyEmitted", "emit() was already called; the IR is final")
    result = call("emit", {"ir": ir})
    ir_hash = (result or {}).get("ir_hash")
    _state["emitted"] = ir_hash
    return ir_hash


def emitted() -> str | None:
    """The hash of the emitted IR, or None if ``emit`` was not called (yet)."""
    return _state["emitted"]


def log(level: str, message: str, origin: dict[str, Any] | None = None) -> None:
    """A diagnostic or console line for the engine (06 ``log``). ``origin``
    defaults to the caller's file and line, relative to the program root."""
    if origin is None:
        origin = _caller_origin()
    call("log", {"level": level, "message": message, "origin": origin})


# ----------------------------------------------------------------------------- origins


def _relative(path: str) -> str:
    root = _state["root"]
    if root:
        try:
            relative = os.path.relpath(path, root)
        except ValueError:
            return path
        if not relative.startswith(".."):
            return relative
    return path


def _runtime_file(filename: str) -> bool:
    here = os.path.dirname(os.path.abspath(__file__))
    package_root = os.path.dirname(here)  # .../buldoz
    return os.path.abspath(filename).startswith(package_root + os.sep)


def _caller_origin() -> dict[str, Any] | None:
    frame = sys._getframe(1)
    while frame is not None and _runtime_file(frame.f_code.co_filename):
        frame = frame.f_back
    if frame is None:
        return None
    return {"file": _relative(frame.f_code.co_filename), "line": frame.f_lineno}


def _user_origin(tb: Any) -> dict[str, Any] | None:
    """Innermost traceback frame inside the program root (else the innermost frame)."""
    root = _state["root"]
    best = None
    last = None
    while tb is not None:
        filename = tb.tb_frame.f_code.co_filename
        last = (filename, tb.tb_lineno)
        if root and os.path.abspath(filename).startswith(root + os.sep):
            best = last
        tb = tb.tb_next
    chosen = best or last
    if chosen is None:
        return None
    return {"file": _relative(chosen[0]), "line": chosen[1]}


# ----------------------------------------------------------------------------- entry point


def _reexec_if_hash_randomized(argv: list[str]) -> None:
    """``-I`` (and ``-E``) make Python ignore PYTHONHASHSEED, so a synth run
    with ``python -I`` has randomized hashing: set iteration order would vary
    between runs. Re-exec once with ``-P -s`` (isolation without ``-E``) and
    PYTHONHASHSEED=0; fd 3 survives exec."""
    if not sys.flags.hash_randomization or os.environ.get(_REEXEC_GUARD):
        return
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env["PYTHONHASHSEED"] = "0"
    env[_REEXEC_GUARD] = "1"
    os.execve(sys.executable, [sys.executable, "-P", "-s", "-m", "buldoz.synth", *argv], env)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1:
        print("usage: python -P -s -m buldoz.synth <entry.py>", file=sys.stderr)
        return 2
    entry = os.path.abspath(argv[0])

    fd = int(os.environ.get("BULDOZ_SYNTH_FD", DEFAULT_FD))
    try:
        os.fstat(fd)
    except OSError:
        print(f"buldoz synth: no channel on fd {fd} (run by the engine, not directly)", file=sys.stderr)
        return 2

    _reexec_if_hash_randomized(argv)

    _state["channel"] = _Channel(fd)
    _state["root"] = os.path.dirname(entry)
    try:
        _state["hello"] = call("hello", {"synth_version": SYNTH_VERSION, "ir_versions": PROTOCOL_IR_VERSIONS})
        if sys.flags.hash_randomization:
            log("warning", "hash randomization is on (PYTHONHASHSEED=0 not honoured): IR order may vary", None)
    except RpcError as exc:
        print(f"buldoz synth: hello failed: {exc}", file=sys.stderr)
        return 3 if exc.code == "ChannelClosed" else 1

    from . import sandbox

    sandbox.install()

    import runpy

    sys.path.insert(0, _state["root"])
    sys.argv = [entry]
    try:
        runpy.run_path(entry, run_name="__main__")
        run_finish_hooks()
    except SystemExit as exc:
        code = exc.code
        code = code if isinstance(code, int) else (0 if code is None else 1)
        if code == 0:
            try:
                run_finish_hooks()
            except BaseException as hook_exc:  # noqa: BLE001
                return _report(hook_exc)
        return code
    except RpcError as exc:
        if exc.code == "ChannelClosed":
            return 3
        return _report(exc)
    except BaseException as exc:  # noqa: BLE001 - every user failure is reported, then exit 1
        return _report(exc)
    return 0


def _report(exc: BaseException) -> int:
    import traceback

    text = "".join(traceback.format_exception(exc))
    try:
        log("error", text, _user_origin(exc.__traceback__))
    except RpcError:
        print(text, file=sys.stderr)
    return 1
