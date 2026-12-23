"""19 § The worker, PP4 open question 2 (decided 12-23): a project worker's
lines captured per action (``ActionLines``) and folded under the action in
the apply output (``render.output_tail``)."""

from __future__ import annotations

import threading

from buldoz_engine.project_providers import ActionLines
from buldoz_engine.render import output_line, output_tail, render_outcome

A = "a" * 32
B = "b" * 32


def test_tagged_lines_go_to_their_action_even_interleaved():
    lines = ActionLines()
    ta, tb = lines.open(A), lines.open(B)
    assert (ta, tb) == ("a" * 16, "b" * 16)
    assert lines.feed(f"[bdz:{ta}] INFO buldoz.project.cmd: one") == "INFO buldoz.project.cmd: one"
    assert lines.feed(f"[bdz:{tb}] INFO buldoz.project.cmd: two") == "INFO buldoz.project.cmd: two"
    assert lines.feed("untagged while two run") == "untagged while two run"  # ambiguous: logged only
    assert lines.feed(f"[bdz:{ta}]") is None  # the end line
    assert lines.close(ta, answered=True) == ["INFO buldoz.project.cmd: one"]
    assert lines.feed(f"[bdz:{tb}]") is None
    assert lines.close(tb, answered=True) == ["INFO buldoz.project.cmd: two"]
    assert lines.tags


def test_close_waits_for_the_end_line_that_races_the_answer():
    lines = ActionLines()
    tag = lines.open(A)

    def late() -> None:
        lines.feed(f"[bdz:{tag}] late line")
        lines.feed(f"[bdz:{tag}]")

    timer = threading.Timer(0.1, late)
    timer.start()
    assert lines.close(tag, answered=True) == ["late line"]
    timer.join()


def test_a_host_without_end_lines_is_waited_for_once():
    lines = ActionLines()
    lines.END_WAIT = 0.05
    tag = lines.open(A)
    assert lines.feed("an old host's line") == "an old host's line"  # one action in flight: its line
    assert lines.close(tag, answered=True) == ["an old host's line"]
    assert lines.tags is False  # never waited for again
    tag = lines.open(B)
    assert lines.close(tag, answered=True) == []
    assert lines.close(None, answered=True) == []


def test_output_tail_folds_and_cleans_worker_lines():
    raw = [f"INFO buldoz.project.cmd: create `x` stdout: line-{i}" for i in range(1, 8)]
    raw.append("WARNING buldoz.project.cmd: careful")
    assert output_line(raw[0]) == "create `x` stdout: line-1"
    assert output_line(raw[-1]) == "warning: careful"
    assert output_line("plain text") == "plain text"
    tail = output_tail(raw)
    assert tail[0].strip() == "… 3 earlier lines (-v shows them all)"
    assert [t.strip() for t in tail[1:]] == [f"create `x` stdout: line-{i}" for i in range(4, 8)] + ["warning: careful"]
    assert output_tail(raw[:2]) == ["              create `x` stdout: line-1", "              create `x` stdout: line-2"]
    assert output_tail([]) == []
    text = render_outcome({"status": "done", "kind": "create", "address": "c", "seconds": 1.2}, output=raw[:1])
    assert text.splitlines() == ["  done      create c (1.2 s)", "              create `x` stdout: line-1"]
