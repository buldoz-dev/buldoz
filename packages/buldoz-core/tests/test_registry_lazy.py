"""RG-03: opening a large bundle reads only manifest + index; type entries
are read on first use, once."""

from __future__ import annotations

import json
from pathlib import Path

from buldoz_core.registry import Bundle, write_bundle

FAKE = Path(__file__).resolve().parents[3] / "docs" / "specs" / "m0" / "fake-registry"


def _template() -> dict:
    index = json.loads((FAKE / "index.json").read_text())
    return json.loads((FAKE / "types" / (index["fake:Opaque"].split(":", 1)[1] + ".json")).read_text())


def test_rg03_only_used_entries_are_read(tmp_path):
    template = _template()
    entries = [{**template, "type": f"fake:Generated{i:04d}"} for i in range(1300)]
    write_bundle(tmp_path, ns="fake", version="big", entries=entries)
    reads: list[Path] = []
    bundle = Bundle.open(tmp_path, on_read=reads.append)
    assert [p.name for p in reads] == ["manifest.json", "index.json"]
    assert len(bundle.types()) == 1300
    for name in ("fake:Generated0001", "fake:Generated0500", "fake:Generated1299", "fake:Generated0001"):
        bundle.entry(name)
    entry_reads = [p for p in reads if p.parent.name == "types"]
    assert len(entry_reads) == 3  # three distinct types, the repeated one is cached


def test_side_files_checked_against_manifest():
    bundle = Bundle.open(FAKE)
    vectors = bundle.side_file("normalizers/vectors.json")
    assert "normalizers" in vectors
