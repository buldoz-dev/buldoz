"""Units of 6c: autoname prefixes, and apply/StackReference through
buldoz.testing.synth (in-process, no engine)."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from buldoz.resource import autoname_value
from buldoz.testing import synth

BUNDLE = Path(__file__).resolve().parents[3] / "docs" / "specs" / "m0" / "fake-registry"
CONFIG = {"fake:region": "eu-west-3", "fake:account": "000000000001"}
LOWER = {"case": "lower", "charset": "[a-z0-9-]", "max_len": 63, "suffix_len": 7}


@pytest.mark.parametrize(
    ("name", "spec", "prefix"),
    [
        ("Orders_Queue.v2", LOWER, "orders-queue-v2"),
        ("a--b", LOWER, "a-b"),
        ("x" * 80, LOWER, "x" * 55),
        ("Role.Main", {"case": "any", "charset": "[A-Za-z0-9_-]", "max_len": 64}, "Role-Main"),
        ("orders", {**LOWER, "max_len": 80, "ending": {"text": ".fifo", "when": {"cel": "props.FifoQueue"}}}, "orders"),
        ("y" * 90, {**LOWER, "max_len": 80, "ending": {"text": ".fifo", "when": {"cel": "props.FifoQueue"}}},
         "y" * (80 - 7 - 1 - 5)),
        ("a.b", {"case": "lower", "charset": "[a-z]", "max_len": 20}, "ab"),
    ],
)
def test_autoname_prefix(name, spec, prefix):
    value = autoname_value(name, spec, None)
    assert value == {"$t": "autoname", "prefix": prefix, "suffix_len": spec.get("suffix_len", 7)}


def test_autoname_nothing_left_is_an_error():
    from buldoz import BuldozError

    with pytest.raises(BuldozError, match="cannot autoname"):
        autoname_value("___", {"case": "lower", "charset": "[a-z]", "max_len": 20}, None)


def _program(tmp_path: Path, body: str) -> Path:
    entry = tmp_path / "main.py"
    entry.write_text(textwrap.dedent(body))
    return entry


def test_testing_synth_known_values_drive_apply(tmp_path):
    entry = _program(tmp_path, """
        from buldoz.providers import fake
        src = fake.Tagged("src")
        fake.Tagged("dst", name=src.id.apply(lambda i: i.replace("tg", "copy")))
    """)
    ir = synth(entry, config=CONFIG, registries={"fake": BUNDLE}, known={"src#Id": "tg-1"})
    names = {r["address"]: r["properties"]["Name"] for r in ir["resources"]}
    assert names["dst"] == "copy-1"
    assert names["src"]["$t"] == "autoname"
    assert ir["known_reads"][0]["address"] == "src"


def test_testing_synth_traces_when_nothing_is_known(tmp_path):
    entry = _program(tmp_path, """
        from buldoz.providers import fake
        src = fake.Tagged("src", name="s")
        fake.Tagged("dst", name=src.id.apply(lambda i: "copy-" + i))
    """)
    ir = synth(entry, config=CONFIG, registries={"fake": BUNDLE})
    dst = next(r for r in ir["resources"] if r["address"] == "dst")
    assert dst["properties"]["Name"] == {"$t": "interp", "parts": ["copy-", {"$t": "ref", "address": "src",
                                                                             "path": ["Id"]}]}


def test_testing_synth_stack_reference(tmp_path):
    entry = _program(tmp_path, """
        from buldoz import StackReference
        from buldoz.providers import fake
        net = StackReference("net")
        fake.Tagged("app", name=net.get_output("prefix").apply(lambda p: p + "-app"))
    """)
    ir = synth(entry, config=CONFIG, registries={"fake": BUNDLE}, stacks={"net": {"exports": {"prefix": "eu"}}})
    assert ir["resources"][0]["properties"]["Name"] == "eu-app"
    assert ir["stack_reads"][0] == {"stack": "net", "export": "prefix",
                                    "value_hash": ir["stack_reads"][0]["value_hash"]}
