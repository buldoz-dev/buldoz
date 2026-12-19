"""The status line (13 § Status line): the frame function with a fake
clock, the enable rules, the terminal driver on a fake terminal."""

from __future__ import annotations

import io
import re
import sys

import pytest

from buldoz_engine import progress as P
from buldoz_engine.progress import OFF, Progress, StatusLine, fmt_elapsed, line_settings, progress_of, render

_SGR = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
WIDTH = 80  # a full track: TRACK_MAX columns
SPAN = P.TRACK_MAX - 1 - P.DOZER - 1  # the dozer's run before the first dump (pile column 1)
BLOCKS = "▁▂▃▄▅▆▇█"


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def make(total: int | None = None, what: str = "applying") -> tuple[Progress, Clock]:
    clock = Clock()
    progress = Progress(clock=clock)
    progress.phase(what, total=total)
    return progress, clock


def frame(progress: Progress, clock: Clock, width: int = WIDTH, **kw) -> str:
    return render(progress, clock.now, width, **kw)


def track(text: str) -> str:
    return text[:P.TRACK_MAX]


def column(text: str) -> int:
    return text.index("Bdz")


def frames(progress: Progress, clock: Clock, seconds: float, step: float = 0.01, **kw) -> list[str]:
    out = []
    end = clock.now + seconds
    while clock.now < end:
        out.append(frame(progress, clock, **kw))
        clock.now += step
    return out


def dots(char: str) -> set[int]:
    bits = ord(char) - 0x2800
    return {d for d in range(1, 9) if bits & (1 << (d - 1))}


# --------------------------------------------------------------------------- text


@pytest.mark.parametrize("seconds, text", [
    (0, "0.0s"), (0.44, "0.4s"), (9.99, "9.9s"), (10, "10s"), (14.7, "14s"), (59.9, "59s"),
    (60, "1m00s"), (125, "2m05s"), (3599, "59m59s"), (3720, "1h02m"), (-1, "0.0s"),
])
def test_elapsed(seconds, text):
    assert fmt_elapsed(seconds) == text


def test_counter_what_and_elapsed():
    progress, clock = make(8)
    for key, verb, label in ((1, "creating", "lambda:api"), (2, "creating", "kms:key"), (3, "updating", "sqs:jobs")):
        progress.begin(key, label, verb)
    for key in range(10, 15):
        progress.end(key)
    clock.now += 6.2
    text = frame(progress, clock, width=120)
    assert text[P.TRACK_MAX:].startswith(" " * P.GAP + "5/8 · creating lambda:api, kms:key, updating sqs:jobs · 6.2s")


def test_waits_latest_first_countdown_and_more():
    progress, clock = make(8)
    progress.begin(1, "lambda:api", "creating")
    with progress.waiting("a", "settling", label="lambda:api"):
        assert "0/8 · waiting lambda:api (settling) · " in frame(progress, clock)
        with progress.waiting("b", "throttled, retrying", seconds=2.0, warning=True):
            clock.now += 0.3
            assert "0/8 · ⚠ throttled, retrying in 2s, +1 more · 0.3s" in frame(progress, clock)
            clock.now += 1.0
            assert "retrying in 1s" in frame(progress, clock)
        assert "waiting lambda:api (settling) · " in frame(progress, clock)
    assert "creating lambda:api" in frame(progress, clock)


def test_running_list_is_capped():
    progress, clock = make(20)
    for i in range(10):
        progress.begin(i, f"r{i}", "creating")
    assert "creating r0, r1, r2, r3, r4, r5, r6, r7, +2 more" in frame(progress, clock, width=200)


def test_failed_count_and_end_count():
    progress, clock = make(10)
    progress.end(1, failed=True)
    progress.end(2, count=3)
    assert " 4/10 · ✖ 1 failed · applying · " in frame(progress, clock)
    progress.phase("next", total=2)  # a phase counts its own items
    assert " 0/2 · next · " in frame(progress, clock)


def test_a_total_of_zero_is_no_total():
    progress, clock = make(0, "observing 0 resources")
    assert "0/0" not in frame(progress, clock) and "observing 0 resources" in frame(progress, clock)


# --------------------------------------------------------------------------- progress mode


def test_the_dozer_slides_to_the_real_progress_one_column_at_a_time():
    progress, clock = make(4)
    assert column(frame(progress, clock)) == 0
    progress.end(1)
    progress.end(2)  # half done
    seen = [column(f) for f in frames(progress, clock, 1.9)]  # before wait mode (IDLE)
    assert all(0 <= b - a <= 1 for a, b in zip(seen, seen[1:], strict=False)), seen
    assert seen[-1] == round(0.5 * SPAN)
    assert all("Bdz(" in f for f in frames(progress, clock, 0.05))


def test_moving_left_shows_the_blade_tilted_back():
    progress, clock = make(2)
    progress.end(1)
    progress.end(2)
    clock.now += 1.9
    right = column(frame(progress, clock))
    progress.phase("next", total=5)  # starts again at the left
    clock.now += P.SLIDE * 1.5
    text = frame(progress, clock)
    assert "Bdz╰" in text and column(text) == right - 1


def test_every_forward_column_changes_the_load_and_it_never_floats():
    """The load is braille dots in two stacks, each filled from the bottom
    (left 7,3,2,1; right 8,6,5,4): no dot without the dots under it; it
    starts with one dot, grows to LOAD_MAX and rolls at every column."""
    loads = [P._grains(moved, SPAN) for moved in range(1, SPAN + 1)]
    assert loads[0] == "⢀"
    for load in loads:
        present = dots(load)
        for stack in (P._LEFT, P._RIGHT):
            heights = [d in present for d in stack]
            assert heights == sorted(heights, reverse=True), (load, stack)
        assert 1 <= len(present) <= P.LOAD_MAX
    assert all(a != b for a, b in zip(loads, loads[1:], strict=False)), loads
    sizes = [len(dots(load)) for load in loads]
    assert sizes == sorted(sizes) and sizes[-1] == P.LOAD_MAX


def test_the_load_is_drawn_in_front_of_the_blade_and_kept_while_stopped():
    progress, clock = make(4)
    progress.end(1)
    clock.now += 1.0
    text = track(frame(progress, clock))
    at = column(text) + P.DOZER
    assert text[at] == P._grains(column(text), SPAN)
    clock.now += 0.5  # stopped (before wait mode): the load stays
    assert track(frame(progress, clock)) == text


# --------------------------------------------------------------------------- wait mode


def piles(seq: list[str]) -> list[str]:
    out: list[str] = []
    for text in seq:
        pile = "".join(c for c in track(text) if c in BLOCKS)
        if not out or out[-1] != pile:
            out.append(pile)
    return out


def test_wait_mode_starts_after_idle_and_runs_passes():
    progress, clock = make(4)
    progress.end(1)
    clock.now += 1.9
    parked = frame(progress, clock)
    clock.now += 0.05
    assert track(frame(progress, clock)) == track(parked)
    seen = frames(progress, clock, 3 * P.PASS)
    assert any("Bdz╰" in f for f in seen) and any(c in BLOCKS for c in track(seen[-1]))
    cols = [column(f) for f in seen]
    assert all(abs(b - a) <= 1 for a, b in zip(cols, cols[1:], strict=False))


def test_a_phase_without_total_waits_at_once():
    progress, clock = make(None, "synthesizing")
    seen = frames(progress, clock, 1.0)
    assert column(seen[-1]) > 0 and " synthesizing · " in seen[-1]
    assert "/" not in seen[-1][P.TRACK_MAX:]


def test_phases_without_total_do_not_restart_the_wait():
    progress, clock = make(None, "synthesizing")
    clock.now += 0.7
    before = track(frame(progress, clock))
    progress.phase("starting providers")
    assert track(frame(progress, clock)) == before
    assert "starting providers" in frame(progress, clock)


def test_the_pile_grows_two_eighths_a_dump_then_widens_to_four_columns():
    progress, clock = make(None, "waiting")
    seq = piles(frames(progress, clock, 20 * P.PASS, step=0.03))
    expected = [""]
    for eighths in range(P.DUMP, P.PILE_MAX + 1, P.DUMP):
        full, part = divmod(eighths, P.LEVELS)
        expected.append((BLOCKS[part - 1] if part else "") + "█" * full)
    assert seq == expected


def test_the_load_waits_at_the_wall_before_each_dump():
    progress, clock = make(None, "waiting")
    step = 0.005
    seen = frames(progress, clock, 2 * P.PASS + P.FORWARD, step=step)
    at_wall = 0
    for text in seen:
        t = track(text)
        pile_at = min((i for i, c in enumerate(t) if c in BLOCKS), default=P.TRACK_MAX - 1)
        if "Bdz(" in t and t[pile_at - 1] not in " " + BLOCKS and pile_at - 1 == column(t) + P.DOZER:
            at_wall += 1
    assert at_wall * step >= 2 * (P.DWELL - step)  # two dwells at least


def test_the_pile_stays_when_work_finishes():
    progress, clock = make(4)
    clock.now += 2 + 2 * P.PASS
    pile = "".join(c for c in track(frame(progress, clock)) if c in BLOCKS)
    assert pile
    progress.end(1)
    clock.now += 1.0
    assert "".join(c for c in track(frame(progress, clock)) if c in BLOCKS).endswith(pile[-1])
    assert "1/4" in frame(progress, clock)


def test_the_pile_starts_when_the_line_is_shown():
    progress, clock = make(None, "synthesizing")
    clock.now += 2 * P.PASS
    assert any(c in BLOCKS for c in track(frame(progress, clock)))
    progress.shown()
    assert not any(c in BLOCKS for c in track(frame(progress, clock)))


# --------------------------------------------------------------------------- styles, ascii, widths


def test_colours():
    progress, clock = make(4)
    progress.end(1, failed=True)
    with progress.waiting("t", "throttled, retrying", seconds=2.0, warning=True):
        text = frame(progress, clock, color="256")
        assert "Bdz\x1b[38;5;214m(\x1b[39m" in text
        assert "\x1b[31m✖ 1 failed\x1b[39m" in text and "\x1b[33m⚠ throttled, retrying in 2s\x1b[39m" in text
        assert "Bdz\x1b[38;2;255;184;0m(" in frame(progress, clock, color="truecolor")
        plain = frame(progress, clock)
        assert "\x1b" not in plain and "✖ 1 failed" in plain and "⚠ throttled" in plain


def test_ascii():
    progress, clock = make(4)
    progress.end(1, failed=True)
    clock.now += 1.0
    text = frame(progress, clock, ascii=True)
    assert text.isascii() and "Bdz(" in text and " - x 1 failed - " in text
    assert track(text)[column(text) + P.DOZER] in ".:#"
    seen = frames(progress, clock, 4 * P.PASS, step=0.02, ascii=True)
    assert any("Bdz\\" in f for f in seen) and all(f.isascii() for f in seen)
    assert set("".join(track(f)[-4:] for f in seen)) - set(" Bdz(\\") <= set(".:#")
    with progress.waiting("t", "throttled, retrying", warning=True):
        assert " - ! throttled, retrying - " in frame(progress, clock, ascii=True)


@pytest.mark.parametrize("width", range(0, 130))
def test_never_wider_than_the_terminal_less_one(width):
    progress, clock = make(8)
    for i in range(6):
        progress.begin(i, f"aws:lambda:function/very-long-name-{i}", "creating")
    progress.end(99, failed=True)
    clock.now += 125
    text = _SGR.sub("", frame(progress, clock, width=width, color="256"))
    assert len(text) <= max(0, width - 1)
    track_width = min(P.TRACK_MAX, width - 1 - P.GAP - P.TEXT_MIN)
    if track_width < P.TRACK_MIN:
        assert "Bdz" not in text  # the text alone
    else:
        assert text.index(" ✖ ") > track_width
    if 2 < width < 200:
        assert text.endswith("…")


def test_the_track_shrinks_on_narrow_terminals():
    progress, clock = make(None, "synthesizing")
    text = frame(progress, clock, width=50)
    assert text[18:21] == "   " and text[21:].startswith("synthesizing")  # 50 - 1 - 3 - 28 = 18 columns


def test_redaction_and_unprintable_text():
    progress, clock = make(None, "reading s3cr3t\x07")
    text = frame(progress, clock, redact=lambda s: s.replace("s3cr3t", "***"))
    assert "reading ***? · " in text


# --------------------------------------------------------------------------- when it shows


@pytest.mark.parametrize("environ, tty, as_json, expected", [
    ({"TERM": "xterm"}, True, False, {"ascii": False, "color": "256"}),
    ({"TERM": "xterm", "COLORTERM": "truecolor"}, True, False, {"ascii": False, "color": "truecolor"}),
    ({"TERM": "xterm", "COLORTERM": "24bit"}, True, False, {"ascii": False, "color": "truecolor"}),
    ({"TERM": "xterm", "NO_COLOR": "1"}, True, False, {"ascii": False, "color": None}),
    ({"TERM": "xterm", "BULDOZ_PROGRESS": "ascii"}, True, False, {"ascii": True, "color": "256"}),
    ({"TERM": "xterm", "BULDOZ_NO_PROGRESS": "0"}, True, False, {"ascii": False, "color": "256"}),
    ({"TERM": "xterm"}, False, False, None),
    ({"TERM": "xterm"}, True, True, None),
    ({"TERM": "xterm", "CI": "true"}, True, False, None),
    ({"TERM": "xterm", "BULDOZ_NO_PROGRESS": "1"}, True, False, None),
    ({"TERM": "xterm", "BULDOZ_PROGRESS": "off"}, True, False, None),
    ({"TERM": "xterm", "BULDOZ_PROGRESS": "0"}, True, False, None),
    ({"TERM": "dumb"}, True, False, None),
])
def test_line_settings(environ, tty, as_json, expected):
    assert line_settings(environ, tty=tty, as_json=as_json) == expected


def test_off_is_a_no_op():
    assert progress_of({}) is OFF and progress_of(None) is OFF
    OFF.phase("x", total=3)
    OFF.begin(1, "a", "creating")
    OFF.end(1, failed=True, count=2)
    with OFF.waiting(1, "settling", label="a", seconds=1.0, warning=True):
        pass
    progress = Progress()
    assert progress_of({"_progress": progress}) is progress


# --------------------------------------------------------------------------- the driver


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_the_driver_waits_hides_the_cursor_pauses_and_erases(monkeypatch):
    monkeypatch.setenv("COLUMNS", "80")
    clock = Clock()
    progress = Progress(clock=clock)
    progress.phase("synthesizing")
    term = Terminal()
    line = StatusLine(progress, term, color=None, clock=clock)
    line.draw()
    clock.now += 0.2
    line.draw()
    assert term.getvalue() == ""  # not before SHOW_AFTER
    clock.now += 0.2
    line.draw()
    first = term.getvalue()
    assert first.startswith(P.HIDE_CURSOR + "\r") and first.endswith("\x1b[K") and "synthesizing" in first
    with line.paused():
        assert term.getvalue().endswith(P.ERASE + P.SHOW_CURSOR)
        clock.now += 1
        mark = len(term.getvalue())
        line.draw()
        assert len(term.getvalue()) == mark  # nothing drawn during a prompt
    line.draw()
    assert term.getvalue()[mark:].startswith(P.HIDE_CURSOR + "\r")
    line.stop()
    assert term.getvalue().endswith(P.ERASE + P.SHOW_CURSOR)
    line.stop()  # idempotent
    assert term.getvalue().endswith(P.ERASE + P.SHOW_CURSOR)


def test_other_output_erases_the_line_first(monkeypatch):
    monkeypatch.setenv("COLUMNS", "80")
    out, err = Terminal(), Terminal()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    clock = Clock()
    progress = Progress(clock=clock)
    progress.phase("synthesizing")
    line = StatusLine(progress, err, color=None, clock=clock, interval=3600).start()
    try:
        clock.now += 1
        line.draw()
        print("a line")  # stdout on the same terminal
        assert err.getvalue().endswith(P.ERASE) and out.getvalue() == "a line\n"
        print("partial", end="", file=sys.stderr)
        mark = len(err.getvalue())
        line.draw()  # not over a line being written
        assert len(err.getvalue()) == mark
        print(file=sys.stderr)
        line.draw()
        assert err.getvalue()[mark:].startswith("\n\r")
        with line.paused():
            assert sys.stdout is out and sys.stderr is err  # a prompt gets the real streams
        assert sys.stdout is not out and sys.stderr is not err
    finally:
        line.stop()
    assert sys.stdout is out and sys.stderr is err
    assert err.getvalue().endswith(P.ERASE + P.SHOW_CURSOR)


def test_sigterm_and_sighup_handlers_only_while_the_line_runs(monkeypatch):
    """13 § Status line: SIGTERM / SIGHUP would leave the cursor hidden (no
    atexit): handlers while the line runs, the previous ones back at stop;
    never over an ignored signal, never installed off the main thread."""
    import signal
    import threading

    monkeypatch.setenv("COLUMNS", "80")
    term = Terminal()
    monkeypatch.setattr(sys, "stdout", Terminal())
    monkeypatch.setattr(sys, "stderr", term)
    before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)}
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        line = StatusLine(Progress(), term, color=None, interval=3600).start()
        try:
            assert signal.getsignal(signal.SIGTERM) == line._on_signal
            assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN  # nohup: left ignored
        finally:
            line.stop()
        assert signal.getsignal(signal.SIGTERM) == before[signal.SIGTERM]

        started: list[StatusLine] = []
        thread = threading.Thread(target=lambda: started.append(
            StatusLine(Progress(), term, color=None, interval=3600).start()))
        thread.start()
        thread.join()
        try:
            assert signal.getsignal(signal.SIGTERM) == before[signal.SIGTERM]
        finally:
            started[0].stop()
    finally:
        for signum, handler in before.items():
            signal.signal(signum, handler)


def test_a_signal_erases_the_line_and_goes_to_the_replaced_handler(monkeypatch):
    import signal

    monkeypatch.setenv("COLUMNS", "80")
    term = Terminal()
    monkeypatch.setattr(sys, "stdout", Terminal())
    monkeypatch.setattr(sys, "stderr", term)
    got: list[int] = []
    before = signal.signal(signal.SIGTERM, lambda signum, frame: got.append(signum))
    try:
        clock = Clock()
        progress = Progress(clock=clock)
        line = StatusLine(progress, term, color=None, clock=clock, interval=3600).start()
        clock.now += 1
        line.draw()
        assert term.getvalue().startswith(P.HIDE_CURSOR)
        signal.raise_signal(signal.SIGTERM)
        assert got == [signal.SIGTERM]  # the replaced handler ran, once
        assert term.getvalue().endswith(P.ERASE + P.SHOW_CURSOR)
        assert sys.stderr is term and signal.getsignal(signal.SIGTERM) != line._on_signal
        mark = len(term.getvalue())
        line.draw()  # the line is over
        line.stop()
        assert term.getvalue()[mark:] == ""
    finally:
        signal.signal(signal.SIGTERM, before)
