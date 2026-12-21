"""``bdz sdk stubs`` for the Deno runtime (F2): the ``.d.ts`` renderer.

The golden file (``tests/golden/fake.d.ts``, the fake bundle rendered) is a
contract of sorts: buldoz-javascript vendors it (its typed sample program
type-checks against it), so a rendering change must land here first and be
synced there.
"""

from __future__ import annotations

from pathlib import Path

from buldoz_core.registry import Bundle
from buldoz_engine.ts_stubs import binding_of, js_name, render_ts_stub, write_ts_stubs

REPO = Path(__file__).resolve().parents[3]
FAKE_BUNDLE = REPO / "docs" / "specs" / "m0" / "fake-registry"
GOLDEN = Path(__file__).parent / "golden" / "fake.d.ts"


def test_js_name_mirrors_the_front_end():
    # jsName in buldoz-javascript's src/registry.ts (12 § C2)
    assert js_name("queue_name") == "queueName"
    assert js_name("key_") == "key"
    assert js_name("lambda_") == "lambda"
    assert js_name("max_age") == "maxAge"
    assert js_name("ipv6_cidr") == "ipv6Cidr"
    assert js_name("_") == "_"


def test_binding_of_mirrors_the_front_end():
    assert binding_of("fake:Tagged") == (None, "Tagged")
    assert binding_of("aws:AWS::S3::Bucket") == ("s3", "Bucket")
    assert binding_of("aws:AWS::Lambda::Function") == ("lambda", "Function")


def test_fake_bundle_matches_the_golden_file():
    rendered = render_ts_stub("fake", Bundle.open(str(FAKE_BUNDLE)))
    assert rendered == GOLDEN.read_text("utf-8")


def test_rendering_is_deterministic():
    first = render_ts_stub("fake", Bundle.open(str(FAKE_BUNDLE)))
    again = render_ts_stub("fake", Bundle.open(str(FAKE_BUNDLE)))
    assert first == again


def test_shape_of_the_declarations():
    text = GOLDEN.read_text("utf-8")
    # the registry augmentation types providers.fake for any program that loads the file
    assert 'declare module "@buldoz-dev/buldoz"' in text
    assert "readonly fake: FakeProviders;" in text
    # camelCase properties, Output attributes, methods from the entry's `methods`
    assert "readonly lifecycleConfiguration: Output<Record<string, unknown>>;" in text
    assert "expirationInDays?: Input<number>;" in text
    assert "addLifecycleRule(item?: Input<CompositeLifecycleRuleArgs> | Record<string, unknown>)" in text
    assert "addLabel(item: Input<string>): PropertyHandle;" in text  # a list of scalars: the item itself
    # enums as literal unions; the tag property accepts the Pulumi map form
    assert 'Input<"fast" | "safe" | "FAST" | "SAFE">' in text
    assert "tags?: Input<Record<string, Input<string>>> | Input<Input<TaggedTagArgs>[]>;" in text
    # required args (fake:Member, fake:Rule) make the args parameter required
    assert "args: MemberArgs | Record<string, unknown>" in text
    assert "args?: TaggedArgs | Record<string, unknown>" in text
    # no Pulumi-case class alias: the runtime namespace takes the registry name only
    assert "TaggedLate" in text and " = " not in text.split("declare module")[0].split("//", 1)[1]


def test_write_ts_stubs_one_file_per_namespace(tmp_path):
    written = write_ts_stubs({"fake": str(FAKE_BUNDLE)}, tmp_path / "typings")
    assert [p.name for p in written] == ["fake.d.ts"]
    assert written[0].read_text("utf-8") == GOLDEN.read_text("utf-8")
