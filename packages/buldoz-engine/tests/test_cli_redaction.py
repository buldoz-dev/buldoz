"""15 § Redaction at the CLI: everything printed goes through the run's
redactor, also what is printed before the run returns (correctness review
2026-12-18): an engine exception's message, the plan shown for confirmation."""

import json

import pytest

from buldoz_engine import cli

SECRET = "hunter2-very-secret-value"


@pytest.fixture
def project(tmp_path):
    assert cli.main(["-C", str(tmp_path), "init"]) == 0
    return tmp_path


def _failing_run(program, **kwargs):
    kwargs["settings"]["_redactor"].add(SECRET)  # the run read it (a secret ref)
    raise RuntimeError(f"provider said: bad password {SECRET!r}")


@pytest.mark.parametrize("as_json", [False, True])
def test_an_engine_exception_is_printed_redacted(project, monkeypatch, capsys, as_json):
    import buldoz_engine.run

    monkeypatch.setattr(buldoz_engine.run, "run", _failing_run)
    code = cli.main(["-C", str(project), "plan", *(["--json"] if as_json else [])])
    printed = capsys.readouterr()
    assert code == 1
    assert SECRET not in printed.out + printed.err
    assert "(sensitive)" in printed.out + printed.err
    if as_json:
        assert json.loads(printed.out.splitlines()[-1]) == {"event": "exit", "code": 1}
