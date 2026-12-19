"""CL-09, CL-10, CL-11 (07 § CLI): the status line (13 § Status line) of the real
`bdz`, on a pseudo-terminal: drawn on stderr while a command works, erased
at the end (the screen is the output of a run without a terminal), never
drawn where the rules disable it, the cursor shown again after SIGTERM / SIGHUP."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time

import pytest

from cli.conftest import BDZ, clean_env

HIDE, SHOW = "\x1b[?25l", "\x1b[?25h"
_ESCAPE = re.compile(r"\x1b\[(\??)([0-9;]*)([A-Za-z])")
_DURATION = re.compile(r"\d+(?:\.\d+)?\s?(?:ms|s)\b")
_HASH = re.compile(r"sha256:[0-9a-f]{64}|\b[0-9a-f]{8,}\b")  # plan hashes, plan file names


def _env(**extra: str) -> dict[str, str]:
    """A colour terminal without the switches of the test machine (``CI``,
    ``NO_COLOR``, ``TERM=dumb``), then ``extra``."""
    env = {k: v for k, v in clean_env().items() if k not in ("CI", "NO_COLOR", "TERM", "COLORTERM")}
    return {**env, "TERM": "xterm-256color", "PYTHONUNBUFFERED": "1", **extra}


def on_a_terminal(project, *args: str, env: dict[str, str], stdout_tty: bool = True,
                  columns: int = 100) -> tuple[int, str, str]:
    """``bdz`` with stderr (and stdout, unless ``stdout_tty`` is false) on a
    pseudo-terminal of ``columns``; stdin is not a terminal. Returns the exit
    code, what the terminal received (raw) and the piped stdout."""
    import fcntl
    import pty
    import struct
    import termios

    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, columns, 0, 0))
    proc = subprocess.Popen([str(BDZ), *args], cwd=project.root, env=env, stdin=subprocess.DEVNULL,
                            stdout=slave if stdout_tty else subprocess.PIPE, stderr=slave)
    os.close(slave)
    chunks: list[bytes] = []
    try:
        while True:
            try:
                chunk = os.read(master, 65536)
            except OSError:  # EIO: the last writer closed the terminal
                break
            if not chunk:
                break
            chunks.append(chunk)
        piped = proc.stdout.read().decode() if proc.stdout is not None else ""
        code = proc.wait(timeout=180)
    finally:
        os.close(master)
        if proc.stdout is not None:
            proc.stdout.close()
    return code, b"".join(chunks).decode(), piped


def screen(raw: str) -> tuple[str, bool]:
    """What a terminal shows once ``raw`` is written to it (carriage return,
    erase to the end of the line, colours ignored), and whether the cursor
    is shown at the end."""
    lines: list[list[str]] = [[]]
    column, shown, at = 0, True, 0
    for match in [*_ESCAPE.finditer(raw), None]:
        end = match.start() if match is not None else len(raw)
        for char in raw[at:end]:
            line = lines[-1]
            if char == "\r":
                column = 0
            elif char == "\n":
                lines.append([])
                column = 0
            else:
                line.extend(" " * (column - len(line)))
                if column < len(line):
                    line[column] = char
                else:
                    line.append(char)
                column += 1
        if match is None:
            break
        at = match.end()
        private, _, final = match.groups()
        if final == "K":
            del lines[-1][column:]
        elif private and final in "lh":
            shown = final == "h"
    text = "\n".join("".join(line).rstrip() for line in lines).rstrip("\n")
    return text, shown


def _same(text: str) -> list[str]:
    """The lines of an output, durations and hashes masked, sorted (actions
    run concurrently: their lines come in any order)."""
    text = _HASH.sub("H", _DURATION.sub("T", text.replace("\r\n", "\n")))
    text = re.sub(r"\d+", "N", text)  # the fake's ids count on (the same cloud for both runs)
    return sorted(text.rstrip("\n").split("\n"))


def test_cl09_the_status_line_is_drawn_then_erased(project, control):
    """CL-09: `bdz apply` on a terminal draws the line (hidden cursor,
    `Bdz(`, the counter) on stderr and erases it: the screen at the end is
    the output of the same apply without a terminal, the cursor shown."""
    control.control("latency", op="create", seconds=0.5)
    code, raw, _ = on_a_terminal(project, "apply", "--yes", env=_env())
    assert code == 0, raw
    assert HIDE in raw and "Bdz" in raw and "\x1b[38;5;214m(" in raw, raw
    assert re.search(r"\d/3 · (creating|applying)", raw), raw  # the counter of the actions
    shown, cursor = screen(raw)
    assert cursor and raw.rindex(SHOW) > raw.rindex(HIDE), raw
    assert "Bdz" not in shown, shown

    project.bdz("destroy", "--yes")  # the same apply again, without a terminal
    plain = subprocess.run([str(BDZ), "apply", "--yes"], cwd=project.root, env=_env(), stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=180)
    assert plain.returncode == 0, plain.stdout
    assert "\x1b" not in plain.stdout
    assert _same(shown) == _same(plain.stdout)


def test_cl09_stdout_stays_clean_and_colours_follow_the_terminal(project, control):
    """CL-09: the line is on stderr only (a piped stdout is the output of a
    run without a terminal); `NO_COLOR` drops the colours, not the line;
    `BULDOZ_PROGRESS=ascii` draws ASCII; `COLORTERM=truecolor` 24-bit."""
    assert project.bdz("apply", "--yes").code == 0
    control.control("latency", op="list", seconds=0.6)
    plain = project.bdz("plan", env=_env())
    code, raw, piped = on_a_terminal(project, "plan", env=_env(), stdout_tty=False)
    assert code == 0 and HIDE in raw and "Bdz(" in raw.replace("\x1b[38;5;214m", "").replace("\x1b[39m", "")
    assert "\x1b" not in piped
    assert _same(piped) == _same(plain.stdout)

    code, raw, _ = on_a_terminal(project, "plan", env=_env(NO_COLOR="1"))
    assert code == 0 and "Bdz(" in raw and "\x1b[38" not in raw and "\x1b[3" not in raw, raw
    code, raw, _ = on_a_terminal(project, "plan", env=_env(BULDOZ_PROGRESS="ascii"))
    drawn = [f for f in _ESCAPE.sub("", raw).split("\r") if f.startswith("Bdz") or f.startswith(" ")]
    assert code == 0 and any("Bdz(" in f and " - observing" in f for f in drawn), raw
    assert all(f.isascii() for f in drawn if "Bdz" in f), raw
    code, raw, _ = on_a_terminal(project, "plan", env=_env(COLORTERM="truecolor"))
    assert code == 0 and "\x1b[38;2;255;184;0m(" in raw, raw


@pytest.mark.parametrize("switch", [
    {"args": ["--json"]}, {"env": {"CI": "true"}}, {"env": {"BULDOZ_NO_PROGRESS": "1"}},
    {"env": {"BULDOZ_PROGRESS": "off"}}, {"env": {"TERM": "dumb"}}, {"tty": False},
], ids=["json", "CI", "BULDOZ_NO_PROGRESS", "BULDOZ_PROGRESS=off", "TERM=dumb", "not-a-terminal"])
def test_cl10_no_status_line_where_the_rules_say_so(project, control, switch):
    """CL-10: no line with `--json`, `CI`, `BULDOZ_NO_PROGRESS`,
    `BULDOZ_PROGRESS=off`, `TERM=dumb`, or stderr not a terminal: no
    escape sequence at all."""
    assert project.bdz("apply", "--yes").code == 0
    control.control("latency", op="list", seconds=0.6)  # long enough for the line to show
    args = ["plan", *switch.get("args", [])]
    env = _env(**switch.get("env", {}))
    if switch.get("tty", True):
        code, raw, _ = on_a_terminal(project, *args, env=env)
    else:
        proc = subprocess.run([str(BDZ), *args], cwd=project.root, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=180)
        code, raw = proc.returncode, proc.stdout + proc.stderr
    assert code == 0, raw
    assert "\x1b" not in raw and "Bdz" not in raw, raw


def signalled_on_a_terminal(project, *args: str, signum: int, env: dict[str, str]) -> tuple[int, str]:
    """``bdz`` on a pseudo-terminal, sent ``signum`` once it has hidden the
    cursor (the line drawn). Returns its exit code (negative: killed by a
    signal) and what the terminal received. Its own session: the providers it
    leaves behind when killed are killed with the group afterwards."""
    import fcntl
    import pty
    import select
    import struct
    import termios

    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 100, 0, 0))
    proc = subprocess.Popen([str(BDZ), *args], cwd=project.root, env=env, stdin=subprocess.DEVNULL,
                            stdout=slave, stderr=slave, start_new_session=True)
    os.close(slave)
    raw, sent, deadline = b"", False, time.monotonic() + 120
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.2)
            if ready:
                try:
                    chunk = os.read(master, 65536)
                except OSError:  # EIO: the last writer closed the terminal
                    break
                if not chunk:
                    break
                raw += chunk
            elif proc.poll() is not None:
                break
            if not sent and HIDE.encode() in raw:
                proc.send_signal(signum)
                sent = True
        code = proc.wait(timeout=60)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        os.close(master)
    assert sent, raw
    return code, raw.decode(errors="replace")


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP], ids=["SIGTERM", "SIGHUP"])
def test_cl11_a_signal_erases_the_line_and_shows_the_cursor(project, control, signum):
    """CL-11: `bdz apply` killed by SIGTERM or SIGHUP while the line is drawn
    erases it and shows the cursor, then ends killed by that signal (exit
    status 128 + signum in a shell), as without the line."""
    control.control("latency", op="create", seconds=3)
    code, raw = signalled_on_a_terminal(project, "apply", "--yes", signum=signum, env=_env())
    assert code == -signum, (code, raw)
    shown, cursor = screen(raw)
    assert cursor and raw.rindex(SHOW) > raw.rindex(HIDE), raw
    assert "Bdz" not in shown, shown
