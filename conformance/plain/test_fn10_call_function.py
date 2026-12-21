"""FN-10, evaluation half (20 § Plain mapping row, step FN3): a plain
provider's functions are called through tfplugin ``CallFunction``, one RPC
per call, arguments and result as msgpack ``DynamicValue``s typed by the
entry's signature, on a process never configured — over tfplugin6 and
tfplugin5 (the fake serves its plain surface on v5 with
``BULDOZ_FAKE_PLAIN_PROTOCOL=5``). A ``FunctionError`` is the call's
refusal; the values are those the extension gives (the extension's batch is
compared on the same calls)."""

from __future__ import annotations

import sys

import pytest

from buldoz_engine.backend import BackendClient
from buldoz_fake.functions import declared_functions
from buldoz_fake.provider import PLAIN_PROTOCOL_ENV

from .conftest import OVERLAY, provider_env

ENTRIES = declared_functions()
CALLS = [
    ("fake::concat", ["-", "a", "b"]),
    ("fake::concat", [","]),
    ("fake::coalesce", [None, "fallback"]),
    ("fake::echo", [{"k": [1, "x", None, True], "n": 2.5}]),
    ("fake::echo", [None]),
    ("fake::parse_port", ["443"]),
    ("fake::split", [",", "a,b,,c"]),
    ("fake::parse_port", ["http"]),  # refused by the provider (FunctionError)
]
EXPECTED = [
    (True, "a-b"), (True, ""), (True, "fallback"), (True, {"k": [1, "x", None, True], "n": 2.5}), (True, None),
    (True, 443), (True, ["a", "b", "", "c"]),
    (False, "text: 'http' is not a port number (1 to 65535)"),
]


def batch():
    return [(ref, ENTRIES[ref], args) for ref, args in CALLS]


@pytest.mark.parametrize("protocol", ["6", "5"])
def test_fn10_call_function_per_call_on_an_unconfigured_process(plain_cloud, protocol):
    env = {**provider_env(plain_cloud), PLAIN_PROTOCOL_ENV: protocol}
    client = BackendClient("fake", [sys.executable, "-m", "buldoz_fake.provider"], env=env,
                           plain_overlay=OVERLAY).start()
    try:
        assert client.plain and client.description["protocol_version"] == int(protocol)
        assert client.description["functions"] == {}  # nothing for the hash check (a plain provider lists none)
        assert client.call_functions(batch()) == EXPECTED
        log = client.rpc_log
        assert log.count("CallFunction") == len(CALLS), log
        assert not {"ConfigureProvider", "Configure"} & set(log), log  # 20 § No credentials, no phase
    finally:
        client.close()


def test_fn10_the_extension_gives_the_same_values(fake_cloud):  # noqa: F811 - fixture
    env = provider_env(fake_cloud)
    client = BackendClient("fake", [sys.executable, "-m", "buldoz_fake.provider"], env=env).start()
    try:
        assert not client.plain
        assert client.call_functions(batch()) == EXPECTED
    finally:
        client.close()
