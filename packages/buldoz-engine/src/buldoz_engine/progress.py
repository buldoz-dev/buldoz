"""The live status line of long commands (13 § Status line).

One line at the bottom of the terminal, on stderr, redrawn ~10 times a
second while ``bdz plan`` / ``apply`` / ``destroy`` … run, erased when the
command ends: the output printed meanwhile is exactly what it would be
without it. Three parts, kept apart:

- ``Progress``: what the engine reports, through a narrow thread-safe API
  (``phase``, ``begin``, ``end``, ``waiting``); no I/O. The engine holds
  ``OFF`` (every method a no-op) unless the CLI shows the line.
- ``render(state, now, width, ascii, color)``: the frame, a pure function
  of the state and the clock (unit-tested with a fake clock).
- ``StatusLine``: the TTY driver, a daemon thread drawing frames; other
  output (``sys.stdout`` / ``sys.stderr`` while it runs) erases the line
  first, prompts pause it, and it is always erased and the cursor shown
  again at the end (also ``atexit``, and on ``SIGTERM`` / ``SIGHUP``, which
  then end the process as they would have).

The picture: a dozer ``Bdz(`` (the blade ``(`` amber) on a track whose end
is implied by the counter column. **Progress mode**: its position is the
real progress (done/total), reached by sliding one column at a time;
failed items are counted in the text (``5/8 · ✖ 1 failed · …``, red).
Every forward move scrapes a load in front of the blade, one character
growing with the distance pushed (rolling braille dots, ``Bdz(⣤``).
**Wait mode** (nothing finished for ``IDLE`` seconds, or a phase without a
total): it pushes to the end of the track, dumps the load on a pile there
(``DUMP`` eighths of a cell a dump: a column fills up to ``█``, the overflow
goes to the next column left, up to ``PILE_COLUMNS``), backs up with its
blade tilted (``Bdz╰``) and starts again; the pile stays for the rest of
the command.
"""

from __future__ import annotations

import math
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, TextIO

__all__ = ["OFF", "Progress", "StatusLine", "fmt_elapsed", "line_settings", "progress_of", "render"]

SHOW_AFTER = 0.3  # seconds before the line first appears: fast commands never flicker
INTERVAL = 0.07  # seconds between frames
IDLE = 2.0  # seconds without anything finishing before wait mode
# The dozer moves at most one column per frame, never jumps: SLIDE seconds per
# column (1/SPAN of the track, SPAN its run on a full track) when it slides to
# its real position and on its passes (each leg crosses the track). SLIDE is
# a little longer than a frame: a frame drawn late does not skip a column.
SLIDE = 0.09
SPAN = 16
FORWARD = SPAN * SLIDE  # seconds of a forward (pushing) leg over the whole track
BACK = SPAN * SLIDE  # seconds of a back leg
DWELL = 0.15  # seconds at the wall with the load before each dump (> 2 frames: always drawn)
PASS = BACK + FORWARD + DWELL  # one pass: 3.03 s
TRACK_MAX = 21  # track columns (the counter starts GAP columns after it)
TRACK_MIN = 12  # narrower than this: the text alone
GAP = 3
TEXT_MIN = 28  # columns kept for the text when the track shrinks
LEVELS = 8  # pile steps per column
PILE_COLUMNS = 4
PILE_MAX = LEVELS * PILE_COLUMNS  # the pile, in eighths of a cell
LOAD_MAX = 6  # the load pushed: 1..LOAD_MAX braille dots
DUMP = 2  # eighths of a cell each dump adds to the pile, whatever the load: it grows evenly
DOZER = 4  # "Bdz(" columns

AMBER_256 = "\x1b[38;5;214m"
AMBER_TRUE = "\x1b[38;2;255;184;0m"
RED = "\x1b[31m"  # errors: standard red, follows the terminal theme
YELLOW = "\x1b[33m"  # warnings: standard yellow
FG_DEFAULT = "\x1b[39m"
ERASE = "\r\x1b[K"
HIDE_CURSOR = "\x1b[?25l"
SHOW_CURSOR = "\x1b[?25h"


@dataclass(frozen=True)
class Glyphs:
    body: str
    blade: str
    reverse: str  # the blade tilted back (reversing)
    dirt: tuple[str, ...]  # the load by dots (1..LOAD_MAX); empty: braille grains (``_grains``)
    levels: str  # pile heights 1..LEVELS
    sep: str
    more: str  # truncated text
    warning: str  # sign of a warning in the text (yellow)
    error: str  # sign of the failed count (red)


# ⚠ (U+26A0) and ✖ (U+2716) without VS16: text presentation, one column.
# The Unicode load is drawn by ``_grains`` (braille); ASCII has no rolling.
UNICODE = Glyphs("Bdz", "(", "╰", (), "▁▂▃▄▅▆▇█", " · ", "…", "\u26a0", "\u2716")
ASCII = Glyphs("Bdz", "(", "\\", (".", ".", ":", ":", "#", "#"), "..:::###", " - ", "...", "!", "x")


def fmt_elapsed(seconds: float) -> str:
    """``0.4s`` below 10 s, then ``14s``, ``2m05s``, ``1h02m``."""
    seconds = max(0.0, seconds)
    if seconds < 10:
        return f"{math.floor(seconds * 10 + 1e-6) / 10:.1f}s"  # 100.3 - 100.0 is 0.2999…
    whole = int(seconds)
    if whole < 60:
        return f"{whole}s"
    if whole < 3600:
        return f"{whole // 60}m{whole % 60:02d}s"
    return f"{whole // 3600}h{whole % 3600 // 60:02d}m"


# --------------------------------------------------------------------------- state


@dataclass(frozen=True)
class Snapshot:
    """What a frame is drawn from (``Progress.snapshot``)."""

    started: float
    what: str
    total: int | None
    done: int
    failed: int  # items of the phase that failed
    running: tuple[tuple[str, str], ...]  # (verb, label), in start order
    waits: tuple[tuple[str | None, str, float | None, bool], ...]  # (label, reason, until, warning), latest first
    since: float  # last finish or phase start
    position: float  # the real progress: where the dozer slides to, fraction of the track
    anchor: tuple[float, float]  # (fraction, time): where the dozer was when ``position`` last changed
    push: float | None  # at the anchor: where its load began (None: an empty blade)
    pile: int  # eighths dumped by the wait episodes already over
    track: int = TRACK_MAX  # track columns (``Progress.use_width``): loads and dumps are counted on it


class _Null:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: Any) -> None:
        return None


_NULL = _Null()


class _Off:
    """No status line: every report is a no-op (the engine's default)."""

    enabled = False

    def phase(self, what: str, total: int | None = None) -> None:
        pass

    def begin(self, key: Any, label: str, verb: str = "") -> None:
        pass

    def end(self, key: Any = None, *, failed: bool = False, count: int = 1) -> None:
        pass

    def waiting(self, key: Any, reason: str, *, label: str | None = None,
                seconds: float | None = None, warning: bool = False) -> _Null:
        return _NULL


OFF = _Off()


def progress_of(settings: Mapping[str, Any] | None) -> Any:
    """The run's progress reporter: ``settings["_progress"]`` (the CLI's
    status line), else ``OFF``."""
    return (settings or {}).get("_progress") or OFF


class _Waiting:
    def __init__(self, progress: Progress, key: Any, entry: tuple[str | None, str, float | None, bool]):
        self._progress, self._key, self._entry = progress, key, entry

    def __enter__(self) -> None:
        with self._progress._lock:
            self._progress._waits[self._key] = self._entry

    def __exit__(self, *exc: Any) -> None:
        with self._progress._lock:
            self._progress._waits.pop(self._key, None)


class Progress:
    """What the engine reports, read by the frames. Thread-safe; every call
    is a few dictionary operations under a lock."""

    enabled = True

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        now = clock()
        self.started = now
        self._what = "starting"
        self._total: int | None = None
        self._done = 0
        self._failed = 0
        self._running: dict[Any, tuple[str, str]] = {}
        self._waits: dict[Any, tuple[str | None, str, float | None, bool]] = {}
        self._since = now
        self._position = 0.0
        self._anchor = (0.0, now)
        self._push: float | None = None
        self._pile = 0
        self._track = TRACK_MAX

    # ---- the engine's API

    def phase(self, what: str, total: int | None = None) -> None:
        """A new phase: ``what`` it does, ``total`` items to finish (None:
        no total, wait mode at once). The pile stays; the dozer starts again
        at the left of the track when the phase has a total. From a phase
        without a total to another, only the text changes: the wait goes on
        (a run's short steps do not each turn the dozer back)."""
        total = total or None  # nothing to count: as no total
        with self._lock:
            if total is None and self._total is None and not self._running:
                self._what = what
                return
            now = self._clock()
            self._fold(now)
            self._what = what
            self._total = total
            self._done = 0
            self._failed = 0
            self._running.clear()
            if total is not None:
                self._position = 0.0
            self._aim()

    def begin(self, key: Any, label: str, verb: str = "") -> None:
        """An item started: ``creating lambda:api`` (``verb`` ``creating``)."""
        with self._lock:
            self._running[key] = (verb, label)

    def end(self, key: Any = None, *, failed: bool = False, count: int = 1) -> None:
        """``count`` items finished (``failed``: counted in the text)."""
        with self._lock:
            now = self._clock()
            self._fold(now)
            self._running.pop(key, None)
            self._done += count
            self._failed += count if failed else 0
            if self._total:
                self._position = min(1.0, self._done / self._total)
            self._aim()

    def waiting(self, key: Any, reason: str, *, label: str | None = None,
                seconds: float | None = None, warning: bool = False) -> _Waiting:
        """``with progress.waiting(key, "settling", label="lambda:api"):`` —
        shown as ``waiting lambda:api (settling)``; with ``seconds``, a
        countdown; ``warning`` (throttling, retries): signed ``⚠``, yellow
        (``⚠ throttled, retrying in 2s``)."""
        until = None if seconds is None else self._clock() + seconds
        return _Waiting(self, key, (label, reason, until, warning))

    # ---- frames

    def _fold(self, now: float) -> None:
        """Something finished or a phase began: the wait episode in course
        (if any) ends, its dumps stay on the pile; the dozer slides on from
        where it is now."""
        pose = _where(self._snap(), now)
        self._pile = min(PILE_MAX, self._pile + pose.dumped)
        self._anchor = (pose.x, now)
        self._push = pose.push
        self._since = now

    def shown(self) -> None:
        """The line appears (the driver's first frame): the pile starts
        empty there, it records the waits the line showed, not the short
        steps before it."""
        with self._lock:
            self._fold(self._clock())
            self._pile = 0

    def use_width(self, width: int) -> None:
        """The terminal's width (the driver, every frame): the dozer's run,
        hence the dots of its loads and the volume of its dumps."""
        track = _track_width(width)
        if track >= TRACK_MIN:
            with self._lock:
                self._track = track

    def _aim(self) -> None:
        """The target changed: turning left, the dozer dumps its load where
        it is (onto the pile: what was seen is what lands); going right with
        an empty blade, a new load begins here."""
        x = self._anchor[0]
        if self._position < x and self._push is not None:
            self._pile = min(PILE_MAX, self._pile + _volume(x, self._push, _span(self._track, self._pile)))
            self._push = None
        elif self._position > x and self._push is None:
            self._push = x

    def _snap(self) -> Snapshot:
        return Snapshot(self.started, self._what, self._total, self._done, self._failed,
                        tuple(self._running.values()), tuple(reversed(self._waits.values())),
                        self._since, self._position, self._anchor, self._push, self._pile, self._track)

    def snapshot(self) -> Snapshot:
        with self._lock:
            return self._snap()


# --------------------------------------------------------------------------- frames


# The load is loose dirt: braille dots in two column stacks, each filled from
# the bottom (every dot rests on the cell's bottom or on another dot): left
# column dots 7, 3, 2, 1, right column 8, 6, 5, 4 (bottom to top).
_LEFT, _RIGHT = (7, 3, 2, 1), (8, 6, 5, 4)


def _braille(left: int, right: int) -> str:
    """The cell with ``left`` and ``right`` dots stacked from the bottom:
    U+2800 + bit ``dot - 1`` per dot."""
    return chr(0x2800 + sum(1 << (dot - 1) for dot in (*_LEFT[:left], *_RIGHT[:right])))


def _load_dots(moved: int, span: int) -> int:
    """The dots of the load drawn after pushing ``moved`` columns (> 0) of a
    ``span``-column run."""
    return max(1, _dots(moved / max(1, span)))


def _span(track: int, pile: int) -> int:
    """The dozer's run in columns on a ``track``-column track whose pile
    holds ``pile`` eighths: its leftmost column runs over 0..span, its load
    stops against the pile (or the column the first dump lands in)."""
    return track - max(1, min(PILE_COLUMNS, math.ceil(pile / LEVELS))) - DOZER - 1


def _volume(x: float, push: float, span: int) -> int:
    """Eighths a dump adds: DUMP whatever the load (the pile grows by the
    same step each time); 0 when the load has not moved a column yet
    (nothing drawn, nothing dumped)."""
    return DUMP if round(x * span) - round(push * span) > 0 else 0


def _track_width(width: int) -> int:
    """Track columns on a ``width``-column terminal (< TRACK_MIN: no track)."""
    return min(TRACK_MAX, max(0, width - 1) - GAP - TEXT_MIN)


def _grains(moved: int, span: int) -> str:
    """The load after the dozer pushed ``moved`` columns (of a ``span``-column
    run), a function of the columns alone (each frame extends the previous
    one): it starts as one dot on the right; at each column a new dot goes
    on the shorter stack (ties: right), else one dot rolls over to the other
    stack, ping-ponging between the extremes ((3,0) (2,1) (1,2) (0,3) (1,2) …
    for three dots): every column moved changes it."""
    left, right, leftwards = 0, 0, True
    for step in range(1, moved + 1):
        want = _load_dots(step, span)
        if left + right >= want and step > 1:
            if leftwards and (right == 0 or left == 4):
                leftwards = False
            elif not leftwards and (left == 0 or right == 4):
                leftwards = True
            if leftwards and right > 0 and left < 4:
                left, right = left + 1, right - 1
            elif not leftwards and left > 0 and right < 4:
                left, right = left - 1, right + 1
        while left + right < want:
            if (left < right or right == 4) and left < 4:
                left += 1
            else:
                right += 1
    return _braille(left, right)


def _dots(pushed: float) -> int:
    """The load's dots after pushing ``pushed`` of the track (1: a whole
    leg): none before half a column, then ``⢀``, growing to LOAD_MAX (``⣶``) over the whole track."""
    if pushed < 0.5 / SPAN:
        return 0
    return min(LOAD_MAX, math.ceil(pushed * LOAD_MAX))


@dataclass(frozen=True)
class _Pose:
    waiting: bool  # wait mode
    forward: bool  # blade ahead (``Bdz(``), else reversing (``Bdz╰``)
    x: float  # fraction of the track
    push: float | None  # where the load in front of the blade began (None: an empty blade)
    dumped: int  # eighths dumped since the state's anchor (not in its pile yet)


def _sliding(snap: Snapshot, now: float) -> _Pose:
    """Progress mode: from the anchor to the real progress at one column
    (1/SPAN of the track) per SLIDE seconds — never a jump, never past it.
    Forward, the blade scrapes (its load grows); at the wall it dwells, then
    dumps; leftwards it reverses with an empty blade (its load was dumped
    when it turned, ``Progress._aim``)."""
    x0, t0 = snap.anchor
    run = max(0.0, now - t0) / (SLIDE * SPAN)
    if snap.position < x0:
        x = max(snap.position, x0 - run)
        return _Pose(False, x <= snap.position, x, None, 0)
    x = min(snap.position, x0 + run)
    if snap.push is not None and x >= 1.0 and now >= t0 + (1.0 - x0) * SLIDE * SPAN + DWELL:
        return _Pose(False, True, x, None, _volume(1.0, snap.push, _span(snap.track, snap.pile)))
    return _Pose(False, True, x, snap.push, 0)


def _passes(start: _Pose, t: float, track: int, pile: int) -> _Pose:
    """Wait mode, ``t`` seconds into the episode that began at ``start``
    (``pile``: eighths before it): it pushes on to the wall with its load,
    dwells, dumps; then passes, each a back leg to the left (empty blade)
    and a forward leg scraping a full load to the wall, a dwell and a dump.
    Each dump adds DUMP eighths (``_volume``) until the pile is full."""
    x0, push, dumped = start.x, start.push, start.dumped
    if push is None and x0 < 1.0:
        push = x0
    if push is not None:
        first = FORWARD * (1.0 - x0) + DWELL
        if t < first:
            return _Pose(True, True, min(1.0, x0 + t / FORWARD), push, dumped)
        dumped += _volume(1.0, push, _span(track, pile + dumped))
        t -= first
    legs, r = divmod(t, PASS)
    for _ in range(int(legs)):  # until the pile is full: a few dozen at most
        if pile + dumped >= PILE_MAX:
            break
        dumped += _volume(1.0, 0.0, _span(track, pile + dumped))
    if r < BACK:
        return _Pose(True, False, 1.0 - r / BACK, None, dumped)
    return _Pose(True, True, min(1.0, (r - BACK) / FORWARD), 0.0, dumped)


def _where(snap: Snapshot, now: float) -> _Pose:
    """The dozer at ``now``: sliding to the real progress, or (nothing
    finished for IDLE seconds, or a phase without a total) on its passes,
    which start where the slide had brought it, with its load."""
    episode = snap.since if snap.total is None else snap.since + IDLE
    if now >= episode:
        start = _sliding(snap, episode)
        return _passes(start, now - episode, snap.track, snap.pile)
    return _sliding(snap, now)


def _verbs(running: tuple[tuple[str, str], ...], limit: int = 8) -> str:
    """``creating lambda:api, kms:key, updating sqs:jobs``."""
    groups: dict[str, list[str]] = {}
    for verb, label in running[:limit]:
        groups.setdefault(verb, []).append(label)
    text = ", ".join(f"{verb} {', '.join(labels)}".strip() for verb, labels in groups.items())
    return text + (f", +{len(running) - limit} more" if len(running) > limit else "")


def _what(snap: Snapshot, now: float) -> tuple[str, bool]:
    """What is happening, and whether it is a warning (the wait shown is)."""
    if snap.waits:
        label, reason, until, warning = snap.waits[0]
        if until is not None:
            reason += f" in {max(1, math.ceil(until - now))}s"
        text = f"waiting {label} ({reason})" if label else reason
        return text + (f", +{len(snap.waits) - 1} more" if len(snap.waits) > 1 else ""), warning
    if snap.running:
        return _verbs(snap.running), False
    return snap.what, False


def _segments(snap: Snapshot, now: float, glyphs: Glyphs) -> list[tuple[str, str | None]]:
    """The text: ``(part, style)``, style ``warning``, ``error`` or None,
    separators included: ``5/8 · ✖ 1 failed · ⚠ throttled, retrying in 2s · 14s``."""
    parts: list[tuple[str, str | None]] = []
    if snap.total is not None:
        parts.append((f"{min(snap.done, snap.total)}/{snap.total}", None))
    if snap.failed:
        parts.append((f"{glyphs.error} {snap.failed} failed", "error"))
    what, warning = _what(snap, now)
    parts.append((f"{glyphs.warning} {what}", "warning") if warning else (what, None))
    parts.append((fmt_elapsed(now - snap.started), None))
    out: list[tuple[str, str | None]] = []
    for i, part in enumerate(parts):
        if i:
            out.append((glyphs.sep, None))
        out.append(part)
    return out


def _track(snap: Snapshot, now: float, width: int, glyphs: Glyphs) -> list[tuple[str, str | None]]:
    """The track's cells: ``(glyph, style)``, style ``blade`` or None."""
    cells: list[tuple[str, str | None]] = [(" ", None)] * width
    pose = _where(snap, now)
    pile = min(PILE_MAX, snap.pile + pose.dumped)  # eighths
    columns = min(PILE_COLUMNS, math.ceil(pile / LEVELS))
    for i in range(columns):  # filled from the right up to █, the overflow in the next column left
        height = LEVELS if i < columns - 1 else pile - LEVELS * (columns - 1)
        cells[width - 1 - i] = (glyphs.levels[height - 1], None)
    stop = width - max(1, columns)  # the pile's leftmost column (or where the first dump lands): a wall
    span = stop - DOZER - 1  # the dozer's leftmost column runs over 0..span: its load stops against the wall
    start = round(pose.x * span)
    blade = glyphs.blade if pose.forward else glyphs.reverse
    for i, ch in enumerate(glyphs.body):
        cells[start + i] = (ch, None)
    cells[start + len(glyphs.body)] = (blade, "blade")
    moved = start - round(pose.push * span) if pose.push is not None else 0
    if moved > 0:  # the load scraped since the push began, always visible, up to the wall
        cells[start + DOZER] = (glyphs.dirt[_load_dots(moved, span) - 1] if glyphs.dirt else _grains(moved, span),
                                None)
    return cells


def render(state: Progress | Snapshot, now: float, width: int, ascii: bool = False, color: str | None = None,
           redact: Callable[[str], str] | None = None) -> str:
    """One frame, at most ``width - 1`` columns (never wraps). ``color``:
    None, ``"256"`` or ``"truecolor"``."""
    snap = state.snapshot() if isinstance(state, Progress) else state
    glyphs = ASCII if ascii else UNICODE
    segments = [("".join(ch if ch.isprintable() else "?" for ch in (redact(part) if redact else part)), style)
                for part, style in _segments(snap, now, glyphs)]
    room = max(0, width - 1)
    track = _track_width(width)
    if track < TRACK_MIN:
        return _styled(segments, room, glyphs, color)
    amber = AMBER_TRUE if color == "truecolor" else AMBER_256
    out = [ch if style is None or color is None else f"{amber}{ch}{FG_DEFAULT}"
           for ch, style in _track(snap, now, track, glyphs)]
    return "".join(out) + " " * GAP + _styled(segments, room - track - GAP, glyphs, color)


def _styled(segments: list[tuple[str, str | None]], room: int, glyphs: Glyphs, color: str | None) -> str:
    """The text cut to ``room`` columns (ending with ``…`` when cut), its
    warning part yellow and its error part red (standard ANSI colours) when ``color``."""
    total = sum(len(part) for part, _ in segments)
    more = ""
    if total > room:
        more = glyphs.more if room > len(glyphs.more) else ""
        room -= len(more)
    out = []
    for part, style in segments:
        part = part[:max(0, room)]
        room -= len(part)
        if part and style is not None and color is not None:
            on = RED if style == "error" else YELLOW
            part = f"{on}{part}{FG_DEFAULT}"
        out.append(part)
    return "".join(out) + more


# --------------------------------------------------------------------------- terminal


def line_settings(environ: Mapping[str, str], *, tty: bool, as_json: bool = False) -> dict[str, Any] | None:
    """Whether a command shows the line, and how: None (not a terminal on
    stderr, ``--json``, ``CI``, ``BULDOZ_NO_PROGRESS``, ``BULDOZ_PROGRESS=off``,
    ``TERM=dumb``), else ``{"ascii", "color"}`` (``BULDOZ_PROGRESS=ascii``;
    ``NO_COLOR`` drops the colour, ``COLORTERM=truecolor|24bit`` makes it
    24-bit)."""
    if as_json or not tty or environ.get("CI"):
        return None
    if environ.get("BULDOZ_NO_PROGRESS", "") not in ("", "0"):
        return None
    mode = environ.get("BULDOZ_PROGRESS", "").strip().lower()
    if mode in ("off", "0", "no", "false", "none") or environ.get("TERM") == "dumb":
        return None
    color = None if environ.get("NO_COLOR") else (
        "truecolor" if environ.get("COLORTERM", "").lower() in ("truecolor", "24bit") else "256")
    return {"ascii": mode == "ascii", "color": color}


class _Guarded:
    """``sys.stdout`` / ``sys.stderr`` while the line is shown: a write
    erases the line first (the next frame draws it again under the text)."""

    def __init__(self, line: StatusLine, stream: TextIO):
        self._line = line
        self._stream = stream

    def write(self, text: str) -> int:
        with self._line._lock:
            self._line._erase()
            written = self._stream.write(text)
            if text:
                self._line._mid_line[id(self)] = not text.endswith("\n")
            self._stream.flush()
        return written

    def writelines(self, lines: Any) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


class StatusLine:
    """The driver: draws ``render`` frames of ``progress`` on ``stream`` (a
    terminal) from a daemon thread, until ``stop()``."""

    def __init__(self, progress: Progress, stream: TextIO | None = None, *, ascii: bool = False,
                 color: str | None = "256", clock: Callable[[], float] = time.monotonic,
                 interval: float = INTERVAL, show_after: float = SHOW_AFTER,
                 redact: Callable[[str], str] | None = None):
        self.progress = progress
        self._stream = stream if stream is not None else sys.stderr
        self._ascii = ascii
        self._color = color
        self._clock = clock
        self._interval = interval
        self._show_after = show_after
        self.redact = redact
        self._lock = threading.RLock()
        self._visible = False
        self._drawn = False  # a first frame was drawn
        self._hidden_cursor = False
        self._paused = 0
        self._mid_line: dict[int, bool] = {}
        self._last = ""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._saved: tuple[Any, Any] | None = None
        self._handlers: dict[int, Any] = {}  # signal -> the handler ours replaced (_on_signal)

    # ---- lifecycle

    def start(self) -> StatusLine:
        import atexit

        self._guard()
        atexit.register(self.stop)
        self._trap()
        self._thread = threading.Thread(target=self._loop, name="buldoz-status-line", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        """Erase the line, show the cursor, give the streams back. Idempotent."""
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        with self._lock:
            self._erase()
            if self._hidden_cursor:
                self._raw(SHOW_CURSOR)
                self._hidden_cursor = False
            self._unguard()
        self._untrap()
        try:
            import atexit

            atexit.unregister(self.stop)
        except Exception:  # noqa: BLE001 - interpreter shutting down
            pass

    def _guard(self) -> None:
        if self._saved is not None:
            return
        self._saved = (sys.stdout, sys.stderr)
        if _isatty(sys.stdout):  # stdout on the same terminal: its lines must erase the status line too
            sys.stdout = _Guarded(self, sys.stdout)  # type: ignore[assignment]
        sys.stderr = _Guarded(self, sys.stderr)  # type: ignore[assignment]

    def _unguard(self) -> None:
        """The streams back as they were (only if still ours: someone else
        may have replaced them since)."""
        if self._saved is None:
            return
        if isinstance(sys.stdout, _Guarded) and sys.stdout._line is self:
            sys.stdout = self._saved[0]
        if isinstance(sys.stderr, _Guarded) and sys.stderr._line is self:
            sys.stderr = self._saved[1]
        self._saved = None

    # ---- signals

    def _trap(self) -> None:
        """``SIGTERM`` and ``SIGHUP`` kill the process without ``atexit``: the
        cursor would stay hidden. While the line runs, a handler erases it,
        shows the cursor and hands the signal back to the handler it replaced
        (``_on_signal``). Only from the main thread (where Python installs
        handlers), and never over a signal ignored (``nohup``) or one whose
        handler Python did not install (it could not be put back)."""
        if threading.current_thread() is not threading.main_thread():
            return
        for signum in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
            if signum is None or signum in self._handlers:
                continue
            try:
                previous = signal.getsignal(signum)
                if previous is None or previous == signal.SIG_IGN:
                    continue
                signal.signal(signum, self._on_signal)
            except (OSError, ValueError):
                continue
            self._handlers[signum] = previous

    def _untrap(self) -> None:
        """The replaced handlers back, where ours is still installed (someone
        may have replaced it since: theirs stays)."""
        if threading.current_thread() is not threading.main_thread():
            return  # signal.signal refuses; _on_signal hands the signal back then
        for signum, previous in list(self._handlers.items()):
            try:
                if signal.getsignal(signum) == self._on_signal:
                    signal.signal(signum, previous)
            except (OSError, ValueError):
                pass
            self._handlers.pop(signum, None)

    def _on_signal(self, signum: int, frame: Any) -> None:
        """Erase the line, show the cursor, put the replaced handler back and
        send the signal again: with the default one the process ends killed
        by it, as without the line (the shell's exit status 128 + signum);
        nothing else of the run changes (no cleanup the engine would not have
        had: its journal and leases are what ``recover`` reads). The drawing
        thread is not joined: it may wait for the lock this thread holds."""
        self._stop.set()
        with self._lock:
            self._erase()
            if self._hidden_cursor:
                self._raw(SHOW_CURSOR)
                self._hidden_cursor = False
            self._unguard()
        previous = self._handlers.pop(signum, signal.SIG_DFL)
        self._untrap()  # the other signal's handler back too: the line is over
        signal.signal(signum, previous)
        os.kill(os.getpid(), signum)  # a Python handler replaced runs once this one returns
        if previous == signal.SIG_DFL:  # pragma: no cover - the signal ended the process
            os._exit(128 + signum)

    def paused(self) -> _Paused:
        """``with line.paused():`` around a prompt: the line is erased, the
        cursor shown, nothing drawn until the block ends."""
        return _Paused(self)

    # ---- drawing

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self.draw()
            except Exception:  # noqa: BLE001 - a display never stops the command
                pass

    def draw(self) -> None:
        with self._lock:
            if self._paused or self._stop.is_set() or any(self._mid_line.values()):
                return
            now = self._clock()
            if now - self.progress.started < self._show_after:
                return
            width = _width(self._stream)
            self.progress.use_width(width)
            if not self._drawn:
                self._drawn = True
                self.progress.shown()
            frame = render(self.progress, now, width, self._ascii, self._color, self.redact)
            if self._visible and frame == self._last:
                return
            prefix = "" if self._hidden_cursor else HIDE_CURSOR
            self._hidden_cursor = True
            self._raw(f"{prefix}\r{frame}\x1b[K")
            self._visible = True
            self._last = frame

    def _erase(self) -> None:
        if self._visible:
            self._raw(ERASE)
            self._visible = False

    def _raw(self, text: str) -> None:
        try:
            self._stream.write(text)
            self._stream.flush()
        except (OSError, ValueError):  # the terminal went away
            pass


class _Paused:
    def __init__(self, line: StatusLine):
        self._line = line
        self._guarded = False

    def __enter__(self) -> None:
        line = self._line
        with line._lock:
            line._paused += 1
            line._erase()
            if line._hidden_cursor:
                line._raw(SHOW_CURSOR)
                line._hidden_cursor = False
            # the real streams during the prompt: input() keeps its line editing
            self._guarded = line._saved is not None
            line._unguard()

    def __exit__(self, *exc: Any) -> None:
        line = self._line
        with line._lock:
            line._paused -= 1
            line._mid_line.clear()  # the prompt's answer ended its line
            if self._guarded and not line._stop.is_set():
                line._guard()


def _isatty(stream: Any) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def _width(stream: Any) -> int:
    """The terminal's columns, read on every frame (a resize applies at once)."""
    try:
        columns = os.get_terminal_size(stream.fileno()).columns
    except (AttributeError, ValueError, OSError):
        columns = 0
    if columns <= 0:
        import shutil

        columns = shutil.get_terminal_size().columns
    return columns
