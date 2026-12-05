import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "conformance" / "fixtures"
SPECS = ROOT / "docs" / "specs" / "m0"

# Make `adapter` importable from test modules without packaging the suite.
sys.path.insert(0, str(Path(__file__).resolve().parent))


def load_json(path: Path):
    return json.loads(path.read_text("utf-8"))


@pytest.fixture(scope="session")
def specs_dir() -> Path:
    return SPECS
