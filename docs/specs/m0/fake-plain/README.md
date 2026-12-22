# Recorded schema of the fake's plain twin

`recording.json` is what `bdz-registry record` writes
([11 § Generated layer from tfplugin schemas](../11-registry-format.md#generated-layer-from-tfplugin-schemas))
for the fake's plain twin, `buldoz/fake` at the fake bundle's version: its
`GetProviderSchema`, `GetMetadata`, `GetResourceIdentitySchemas` and
`GetFunctions` answers, without quirks
([07 § Plain-provider mode](../07-conformance.md#plain-provider-mode)). It is
the provider schema `bdz convert` reads for Terraform configurations of the
fake (which names are attributes or blocks, nesting, computed attributes,
data source shapes), as it reads a recording or the tfaws bundle for other
providers; [fake-tfmap/](../fake-tfmap/README.md) maps its types.

The fake is this repository's code (Apache-2.0); the recording holds no
description. 07 RG-16 checks it equals the twin's answers, made in process
(`conformance/registry/test_tfmap.py`, `twin_recording()`: the answers need
no daemon). Re-record when the fake's types change:

```
uv run python -c "import sys; sys.path[:0] = ['conformance', 'conformance/registry']; \
from buldoz_registry.tfplugin import write_recording; import test_tfmap as t; \
write_recording(t.RECORDING, t.twin_recording())"
```
