"""Committed stubs must be exactly what gen_protos.py produces now."""

import filecmp
import importlib.util
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1]
COMMITTED = PACKAGE / "src" / "buldoz_plugin" / "gen"


def _load_generator():
    spec = importlib.util.spec_from_file_location("gen_protos", PACKAGE / "scripts" / "gen_protos.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_generated_stubs_are_fresh(tmp_path):
    gen = _load_generator()
    out = tmp_path / "gen"
    gen.generate(out)
    fresh = sorted(p.relative_to(out) for p in out.rglob("*") if p.is_file())
    committed = sorted(
        p.relative_to(COMMITTED) for p in COMMITTED.rglob("*") if p.is_file() and "__pycache__" not in p.parts
    )
    assert fresh == committed, "run: uv run python packages/buldoz-plugin/scripts/gen_protos.py"
    stale = [str(p) for p in fresh if not filecmp.cmp(out / p, COMMITTED / p, shallow=False)]
    assert stale == [], f"stale stubs {stale}; run scripts/gen_protos.py"


def test_exactly_one_extension_proto_in_the_repo():
    repo = PACKAGE.parents[1]
    copies = [p for p in repo.rglob("extension.proto") if ".venv" not in p.parts and "node_modules" not in p.parts]
    assert [p.relative_to(repo).as_posix() for p in copies] == ["docs/specs/m0/proto/buldoz/v1/extension.proto"]
