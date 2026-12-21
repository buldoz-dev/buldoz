"""PP-03 (19 § Conformance): editing one byte of one file in the boundary
(content, not mtime) changes ``code`` and the fingerprint; the same tree at
another path — and on another machine: only relative paths, exec bits and
content hashes enter the manifest — gives the same fingerprint;
``__pycache__`` and ``.pyc`` do not count; editing the project lockfile
changes ``deps``; a runtime or SDK version change changes the fingerprint."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from buldoz_engine import project_providers

SPEC = {"project": "providers/hooks", "code": []}


def tree(root: Path) -> Path:
    boundary = root / "providers" / "hooks"
    boundary.mkdir(parents=True)
    (boundary / "__init__.py").write_text("name = 'one'\n", "utf-8")
    (boundary / "api.py").write_text("def call(): ...\n", "utf-8")
    return boundary


def entry(root: Path) -> dict:
    return project_providers.lock_entry("hooks", SPEC, root)


def test_pp03_one_byte_changes_code_and_fingerprint_mtime_does_not(tmp_path):
    boundary = tree(tmp_path)
    before = entry(tmp_path)
    os.utime(boundary / "api.py", (0, 0))  # mtime plays no part
    assert entry(tmp_path) == before
    (boundary / "api.py").write_text("def call(): ...!\n".replace("!", " "), "utf-8")  # one byte: a space
    after = entry(tmp_path)
    assert after["code"] != before["code"]
    assert after["fingerprint"] != before["fingerprint"]
    assert {k: v for k, v in after.items() if k not in ("code", "fingerprint")} == \
           {k: v for k, v in before.items() if k not in ("code", "fingerprint")}


def test_pp03_same_tree_at_another_path_gives_the_same_fingerprint(tmp_path):
    tree(tmp_path / "one")
    shutil.copytree(tmp_path / "one", tmp_path / "two" / "nested" / "checkout")
    assert entry(tmp_path / "one") == entry(tmp_path / "two" / "nested" / "checkout")


def test_pp03_pycache_and_pyc_do_not_count(tmp_path):
    boundary = tree(tmp_path)
    before = entry(tmp_path)
    cache = boundary / "__pycache__"
    cache.mkdir()
    (cache / "api.cpython-313.pyc").write_bytes(b"\x00bytecode")
    (boundary / "api.pyc").write_bytes(b"\x00stale")
    (boundary / ".hidden" / "sub").mkdir(parents=True)
    (boundary / ".hidden" / "sub" / "junk.py").write_text("x = 1\n", "utf-8")
    assert entry(tmp_path) == before


def test_pp03_the_exec_bit_counts(tmp_path):
    boundary = tree(tmp_path)
    before = entry(tmp_path)
    os.chmod(boundary / "api.py", 0o755)
    assert entry(tmp_path)["code"] != before["code"]


def test_pp03_editing_the_project_lockfile_changes_deps(tmp_path):
    tree(tmp_path)
    assert entry(tmp_path)["deps"] is None
    (tmp_path / "uv.lock").write_text("version = 1\n", "utf-8")
    with_lock = entry(tmp_path)
    assert with_lock["deps"] is not None
    (tmp_path / "uv.lock").write_text("version = 2\n", "utf-8")
    edited = entry(tmp_path)
    assert edited["deps"] != with_lock["deps"]
    assert edited["fingerprint"] != with_lock["fingerprint"]
    assert edited["code"] == with_lock["code"]  # the lockfile is deps, not code


def test_pp03_a_runtime_or_sdk_change_changes_the_fingerprint(tmp_path, monkeypatch):
    tree(tmp_path)
    before = entry(tmp_path)
    monkeypatch.setattr(project_providers, "_runtime_label", lambda: "python 9.9.9")
    runtime_changed = entry(tmp_path)
    assert runtime_changed["fingerprint"] != before["fingerprint"]
    assert runtime_changed["code"] == before["code"]
    monkeypatch.setattr(project_providers, "_sdk_label", lambda: "buldoz-provider 9.9.9")
    sdk_changed = entry(tmp_path)
    assert sdk_changed["fingerprint"] != runtime_changed["fingerprint"]
