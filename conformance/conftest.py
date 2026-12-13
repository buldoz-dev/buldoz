import json
import os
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


# --------------------------------------------------------------------------- extension-off run (step 17)
#
# BULDOZ_TEST_EXTENSION=off re-runs the engine suites against the fake as a
# plain Terraform provider: every fake daemon starts with its extension off,
# and the engine finds the fake's plain-provider overlay. Tests that need what
# only the extension gives are skipped with their reason (plain_skips.py,
# listed in docs/plan/step17-plain.md § Extension-only tests).

EXTENSION_OFF = os.environ.get("BULDOZ_TEST_EXTENSION", "on") == "off"
if EXTENSION_OFF:
    import buldoz_fake

    os.environ["BULDOZ_FAKE_EXTENSION"] = "off"
    os.environ["BULDOZ_PLAIN_OVERLAYS"] = str(Path(buldoz_fake.__file__).parent / "overlays")


def pytest_collection_modifyitems(config, items):
    if not EXTENSION_OFF:
        return
    from plain_skips import reason_for

    for item in items:
        reason = reason_for(item.nodeid)
        if reason:
            item.add_marker(pytest.mark.skip(reason=f"extension only: {reason}"))
