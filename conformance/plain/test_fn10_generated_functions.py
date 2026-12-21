"""FN-10, layer half (20 § Conformance, build-order step FN1; the RG-12
extension): a recording of a plain provider carries its ``GetFunctions``
answer and the generated layer builds the same function entries as the
provider's declarations — through tfplugin6 (the fake's plain surface, in
process and launched as ``bdz-registry record`` launches it) and tfplugin5
(the same signatures in the v5 messages, as hashicorp/aws serves them).
Evaluation through ``CallFunction`` is FN3."""

from __future__ import annotations

import sys

from buldoz_engine.function_entries import function_refs
from buldoz_engine.plain import ProviderSchemas
from buldoz_fake.functions import declared_functions, tf_function
from buldoz_fake.plain import Provider as FakePlainProvider
from buldoz_fake.registry import FakeRegistry
from buldoz_provider.gen.tfplugin5 import tfplugin5_pb2 as tf5
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf6
from buldoz_registry import build, tfplugin_layer
from buldoz_registry.tfplugin import fetch, load_recording, record, write_recording

from .conftest import REGISTRY, provider_env

DECLARED = declared_functions()


def _built(tmp_path, schemas: ProviderSchemas, name: str) -> dict:
    """recording → file → generated layer → build: the function entries."""
    path = tmp_path / name
    write_recording(path, record(schemas, provider="buldoz.dev/fake", version="0", licence="Apache-2.0"))
    assert load_recording(path)["GetFunctions"]["functions"]
    layer = tfplugin_layer(path, ns="fake")
    assert function_refs(layer.skipped) == []
    return build([layer], ns="fake", version="0", out_dir=tmp_path / f"{name}.bundle").functions


def test_fn10_v6_recording_generates_the_declared_entries(tmp_path):
    provider = FakePlainProvider(FakeRegistry(REGISTRY))
    schemas = ProviderSchemas(
        6, provider.GetProviderSchema(tf6.GetProviderSchema.Request(), None).SerializeToString(),
        functions=provider.GetFunctions(tf6.GetFunctions.Request(), None).SerializeToString())
    assert _built(tmp_path, schemas, "fake6.json") == DECLARED


def test_fn10_v5_recording_generates_the_same_entries(tmp_path):
    provider = FakePlainProvider(FakeRegistry(REGISTRY))
    schema6 = provider.GetProviderSchema(tf6.GetProviderSchema.Request(), None)
    schema5 = tf5.GetProviderSchema.Response.FromString(schema6.SerializeToString())  # same field numbers
    functions = tf5.GetFunctions.Response(functions={ref.split("::", 1)[1]: tf_function(entry, tf5)
                                                     for ref, entry in DECLARED.items()})
    schemas = ProviderSchemas(5, schema5.SerializeToString(), functions=functions.SerializeToString())
    assert _built(tmp_path, schemas, "fake5.json.gz") == DECLARED


def test_fn10_record_asks_getfunctions_of_the_launched_provider(tmp_path, plain_cloud):
    env = {k: v for k, v in provider_env(plain_cloud).items() if k.startswith("BULDOZ_FAKE_")}
    schemas = fetch([sys.executable, "-m", "buldoz_fake.provider"], env=env, auto_mtls=True)
    assert schemas.protocol == 6
    assert _built(tmp_path, schemas, "launched.json") == DECLARED
