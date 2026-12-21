"""FN5 engine pieces behind the front-ends' function calls (20 § Synth-time
results): the built-in bundle in ``hello``, the synth resolver layer, and the
entry-hash check run before a provider's first call."""

from __future__ import annotations

from pathlib import Path

import pytest

from buldoz_core.registry import Bundle
from buldoz_engine.functions import (
    FunctionFailed,
    FunctionResolver,
    Functions,
    builtin_bundle,
    builtin_hello,
)
from buldoz_engine.resolver import Resolved, ResolveFailed, StaticResolver

FAKE = Path(__file__).resolve().parents[3] / "docs" / "specs" / "m0" / "fake-registry"


class Provider:
    """A provider client answering ``CallFunctions`` (20 § Wire protocol) from a table."""

    def __init__(self, answers):
        self.answers, self.batches = answers, []

    def call_functions(self, batch):
        self.batches.append([(ref, args) for ref, _, args in batch])
        return [self.answers[(ref, tuple(args))] for ref, _, args in batch]


def test_builtin_hello_names_the_engine_bundle():
    hello = builtin_hello()
    assert hello["root"] == builtin_bundle().root
    assert Bundle.open(hello["path"]).root == hello["root"]


def test_function_resolver_evaluates_and_delegates_the_rest():
    base = StaticResolver(answers={"secrets": ["ssm:/x"]})
    resolver = FunctionResolver(base, Functions())
    assert resolver.call_function("buldoz::cidrhost@1", ["10.0.0.0/24", 5]) == Resolved("10.0.0.5")
    with pytest.raises(ResolveFailed, match="buldoz::cidrhost@1"):
        resolver.call_function("buldoz::cidrhost@1", ["10.0.0.0/24", 500])
    with pytest.raises(ResolveFailed, match="no provider of namespace 'fake'"):
        FunctionResolver(base, Functions({"fake": Bundle.open(str(FAKE))})).call_function("fake::echo", [1])
    assert resolver.identity_config("fake") == base.identity_config("fake")  # delegated
    assert base.calls == []  # a function call never reaches the base resolver


def test_provider_functions_are_verified_once_before_their_first_call():
    provider = Provider({("fake::echo", (1,)): (True, 1), ("fake::echo", (2,)): (True, 2)})
    verified = []
    functions = Functions({"fake": Bundle.open(str(FAKE))}, providers={"fake": provider}, verify=verified.append)
    assert functions.call("fake::echo", [1]) == 1
    assert functions.call("fake::echo", [2]) == 2
    assert verified == [["fake::echo"]] and provider.batches == [[("fake::echo", [1])], [("fake::echo", [2])]]


def test_a_failed_verification_sends_nothing():
    provider = Provider({})

    def mismatch(refs):
        raise RuntimeError(f"registry mismatch: {refs}")

    functions = Functions({"fake": Bundle.open(str(FAKE))}, providers={"fake": provider}, verify=mismatch)
    with pytest.raises(FunctionFailed, match="registry mismatch"):
        functions.call("fake::echo", [1])
    assert provider.batches == []
