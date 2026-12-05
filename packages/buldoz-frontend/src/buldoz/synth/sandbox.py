"""Synth sandbox: a PEP 578 audit hook (docs/specs/m0/06-synth-rpc.md § Sandbox).

**This is a determinism guard, not a security boundary.** It turns the usual
accidental side effects of a program (network calls, subprocesses, writes to
the project tree) into an immediate ``PermissionError`` that names the
Buldoz way of doing it. Audit hooks cannot stop a determined program:
native extensions bypass them, and so does anything that reaches the C API
without going through an audited call. Running untrusted programs needs OS
isolation (Landlock + seccomp, or a microVM), a later milestone.

What it blocks once ``install()`` has run:

- network: ``socket.*`` (creation, connect, bind, name resolution, sendto,
  sendmsg), ``urllib.Request``, ``http.client.connect``, ``ftplib``, ``smtplib``
- processes: ``subprocess.Popen``, ``os.system``, ``os.exec*``, ``os.spawn*``,
  ``os.posix_spawn*``, ``os.fork``, ``os.forkpty``, ``os.kill``, ``pty.spawn``
- filesystem writes outside ``BULDOZ_SYNTH_TMP``: ``open`` with a writing
  mode or flags, ``os.remove``/``unlink``/``rename``/``replace``/``mkdir``/
  ``rmdir``/``truncate``/``chmod``/``chown``/``link``/``symlink``/``utime``,
  ``shutil`` copy/move/rmtree/archive operations
- native code: ``ctypes.dlopen`` (except the one ``ctypes`` itself performs
  while being imported), ``ctypes.dlsym``, ``ctypes.call_function``,
  ``ctypes.addressof``, ``ctypes.string_at``/``wstring_at``, ``ctypes.cdata``
- tracing: ``sys.settrace``, ``sys.setprofile``
- ``webbrowser.open``

Reads stay allowed (programs read templates and files next to them), and so
does importing any module: only audited *actions* are refused.

The synth RPC channel uses ``os.read``/``os.write`` on an already-open file
descriptor, which raise no audit event, so it keeps working.
"""

from __future__ import annotations

import os
import sys
from typing import Any

__all__ = ["SANDBOX_MESSAGE_PREFIX", "install", "installed"]

SANDBOX_MESSAGE_PREFIX = "buldoz synth sandbox"

_NETWORK_HINT = (
    "network access is not allowed during synth. Use a lookup (lock-file backed) or a "
    "@data_source function, which the engine runs outside synth, so the result is pinned "
    "in buldoz.lock (06 § Sandbox)"
)
_PROCESS_HINT = (
    "starting processes is not allowed during synth. Compute in Python, or use a "
    "@data_source function, which the engine runs outside synth (06 § Sandbox)"
)
_WRITE_HINT = (
    "writing files outside the synth temp dir (BULDOZ_SYNTH_TMP) is not allowed during synth: "
    "a program must not change the project or the machine it runs on (06 § Sandbox)"
)
_NATIVE_HINT = "calling native code through ctypes is not allowed during synth (06 § Sandbox)"
_TRACE_HINT = "installing trace or profile functions is not allowed during synth (06 § Sandbox)"

_BLOCKED_ALWAYS: dict[str, str] = {
    "socket.__new__": _NETWORK_HINT,
    "socket.connect": _NETWORK_HINT,
    "socket.bind": _NETWORK_HINT,
    "socket.getaddrinfo": _NETWORK_HINT,
    "socket.gethostbyname": _NETWORK_HINT,
    "socket.gethostbyaddr": _NETWORK_HINT,
    "socket.getnameinfo": _NETWORK_HINT,
    "socket.sendto": _NETWORK_HINT,
    "socket.sendmsg": _NETWORK_HINT,
    "socket.sethostname": _NETWORK_HINT,
    "urllib.Request": _NETWORK_HINT,
    "http.client.connect": _NETWORK_HINT,
    "ftplib.connect": _NETWORK_HINT,
    "smtplib.connect": _NETWORK_HINT,
    "subprocess.Popen": _PROCESS_HINT,
    "os.system": _PROCESS_HINT,
    "os.exec": _PROCESS_HINT,
    "os.spawn": _PROCESS_HINT,
    "os.posix_spawn": _PROCESS_HINT,
    "os.fork": _PROCESS_HINT,
    "os.forkpty": _PROCESS_HINT,
    "os.kill": _PROCESS_HINT,
    "os.killpg": _PROCESS_HINT,
    "pty.spawn": _PROCESS_HINT,
    "webbrowser.open": _PROCESS_HINT,
    "ctypes.dlsym": _NATIVE_HINT,
    "ctypes.dlsym/handle": _NATIVE_HINT,
    "ctypes.call_function": _NATIVE_HINT,
    "ctypes.addressof": _NATIVE_HINT,
    "ctypes.string_at": _NATIVE_HINT,
    "ctypes.wstring_at": _NATIVE_HINT,
    "ctypes.cdata": _NATIVE_HINT,
    "ctypes.cdata/buffer": _NATIVE_HINT,
    "sys.settrace": _TRACE_HINT,
    "sys.setprofile": _TRACE_HINT,
}

# Events whose listed arguments are paths being written (index into args).
_WRITE_PATH_ARGS: dict[str, tuple[int, ...]] = {
    "os.remove": (0,),
    "os.rename": (0, 1),  # also os.replace
    "os.mkdir": (0,),
    "os.rmdir": (0,),
    "os.truncate": (0,),
    "os.chmod": (0,),
    "os.chown": (0,),
    "os.chflags": (0,),
    "os.lchflags": (0,),
    "os.link": (0, 1),
    "os.symlink": (1,),
    "os.utime": (0,),
    "os.setxattr": (0,),
    "os.removexattr": (0,),
    "shutil.copyfile": (1,),
    "shutil.copymode": (1,),
    "shutil.copystat": (1,),
    "shutil.copytree": (1,),
    "shutil.move": (0, 1),
    "shutil.rmtree": (0,),
    "shutil.chown": (0,),
    "shutil.make_archive": (0,),
    "shutil.unpack_archive": (1,),
}

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

_state: dict[str, Any] = {"installed": False, "tmp": None}


def installed() -> bool:
    return bool(_state["installed"])


def _deny(event: str, hint: str) -> PermissionError:
    return PermissionError(f"{SANDBOX_MESSAGE_PREFIX}: {event} refused: {hint}")


def _inside_tmp(path: Any) -> bool:
    tmp = _state["tmp"]
    if tmp is None:
        return False
    if isinstance(path, int):
        # An already-open descriptor (stdout, stderr, the RPC channel): the
        # write was decided when it was opened.
        return True
    try:
        real = os.path.realpath(os.fsdecode(path))
    except (TypeError, ValueError):
        return False
    return real == tmp or real.startswith(tmp + os.sep)


def _is_write_open(mode: Any, flags: Any) -> bool:
    if isinstance(mode, str):
        return any(c in mode for c in "wax+")
    if isinstance(flags, int):
        return bool(flags & _WRITE_FLAGS)
    return False


def _hook(event: str, args: tuple) -> None:
    hint = _BLOCKED_ALWAYS.get(event)
    if hint is not None:
        raise _deny(event, hint)
    if event == "open":
        path, mode, flags = (tuple(args) + (None, None, None))[:3]
        if _is_write_open(mode, flags) and not _inside_tmp(path):
            raise _deny(f"open({path!r}, {mode or flags!r})", _WRITE_HINT)
        return
    indices = _WRITE_PATH_ARGS.get(event)
    if indices is not None:
        for i in indices:
            if i < len(args) and not _inside_tmp(args[i]):
                raise _deny(f"{event}({args[i]!r})", _WRITE_HINT)
        return
    if event == "ctypes.dlopen":
        # `import ctypes` itself opens the running process (name None) to
        # build ctypes.pythonapi; the spec allows importing escape modules,
        # so that one call is let through. Anything later is refused.
        ctypes_module = sys.modules.get("ctypes")
        importing_ctypes = ctypes_module is not None and getattr(ctypes_module, "pythonapi", None) is None
        if not (args and args[0] is None and importing_ctypes):
            raise _deny(event, _NATIVE_HINT)


def install(tmp_dir: str | None = None) -> None:
    """Install the audit hook (irreversible for the life of the process).

    ``tmp_dir`` (default: ``BULDOZ_SYNTH_TMP``) is the only place where
    writes are allowed. Bytecode caching is turned off so importing the
    user's modules writes nothing into the project tree.
    """
    if _state["installed"]:
        return
    tmp = tmp_dir if tmp_dir is not None else os.environ.get("BULDOZ_SYNTH_TMP")
    _state["tmp"] = os.path.realpath(tmp) if tmp else None
    sys.dont_write_bytecode = True
    sys.addaudithook(_hook)
    _state["installed"] = True
