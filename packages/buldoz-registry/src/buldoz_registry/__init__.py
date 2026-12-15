"""Buldoz registry build tool (docs/specs/m0/11-registry-format.md).

``build(layers, ns=…, version=…, out_dir=…)`` merges the generated →
curated → extracted → project layers into a bundle that
``buldoz_core.registry.Bundle`` opens. CLI: ``python -m buldoz_registry``
(``bdz-registry``).
"""

from .build import (
    LAYER_ORDER,
    BuildError,
    BuildResult,
    Layer,
    Overlay,
    base_of,
    build,
    cfn_layer,
    layer_from_docs,
    load_layer,
    merge,
)
from .cfn import cfn_overlay, load_cfn_dir, load_cfn_sources, provisionable
from .paths import schema_paths, snake_case

__all__ = [
    "LAYER_ORDER",
    "BuildError",
    "BuildResult",
    "Layer",
    "Overlay",
    "base_of",
    "build",
    "cfn_layer",
    "cfn_overlay",
    "layer_from_docs",
    "load_cfn_dir",
    "load_cfn_sources",
    "load_layer",
    "merge",
    "provisionable",
    "schema_paths",
    "snake_case",
]
