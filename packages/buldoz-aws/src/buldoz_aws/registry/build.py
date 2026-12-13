"""Build the AWS registry bundle with the registry build tool (11, step 16).

    uv run python -m buldoz_aws.registry.build      # rewrites src/buldoz_aws/bundle

Layers, in order (11 § Layers):

- ``generated``: the CloudFormation resource provider schemas vendored
  unmodified in ``registry/upstream/cloudformation`` (step 16 importer);
- ``curated``: ``registry/aws/curated`` — one overlay per type
  (``AWS/<Service>/<Name>.yaml``) plus ``normalizers/vectors.yaml``.

Every curated value that replaces a generated one carries ``override: {base,
reason}``; when the vendored schemas are refreshed, each override whose
upstream value moved fails the build with ``stale_override`` (look again).
The bundle is checked in and a test fails when it is stale.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

from buldoz_registry.build import BuildResult, cfn_layer, load_layer
from buldoz_registry.build import build as build_layers

HERE = Path(__file__).resolve().parent
BUNDLE = HERE.parent / "bundle"
REPO = HERE.parents[4]  # packages/buldoz-aws/src/buldoz_aws/registry → repository root
UPSTREAM = REPO / "registry" / "upstream" / "cloudformation"
CURATED = REPO / "registry" / "aws" / "curated"
VERSION = "2026.12.1"


def result(out: Path | None = None) -> BuildResult:
    if not UPSTREAM.is_dir() or not CURATED.is_dir():
        raise FileNotFoundError(f"registry sources not found under {REPO}: the bundle is built from a checkout")
    layers = [cfn_layer(UPSTREAM), load_layer("curated", CURATED)]
    for layer, directory in zip(layers, (UPSTREAM, CURATED), strict=True):
        layer.source = directory.relative_to(REPO).as_posix()  # manifest: same bytes in every checkout
    return build_layers(layers, ns="aws", version=VERSION, out_dir=out)


def build(out: Path = BUNDLE) -> str:
    if out.exists():
        shutil.rmtree(out)
    return result(out).root


def main() -> int:
    print(build(Path(sys.argv[1]) if len(sys.argv) > 1 else BUNDLE))
    return 0


if __name__ == "__main__":
    sys.exit(main())
