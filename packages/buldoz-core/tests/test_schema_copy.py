"""The package ships a copy of docs/specs/m0/ir.schema.json; they must not drift."""

from importlib import resources
from pathlib import Path

SPEC_COPY = Path(__file__).resolve().parents[3] / "docs" / "specs" / "m0" / "ir.schema.json"


def test_packaged_ir_schema_matches_the_spec():
    packaged = resources.files("buldoz_core").joinpath("schemas/ir.schema.json").read_bytes()
    assert packaged == SPEC_COPY.read_bytes(), (
        "copy docs/specs/m0/ir.schema.json to packages/buldoz-core/src/buldoz_core/schemas/"
    )
