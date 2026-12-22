# Built-in functions (`buldoz` namespace)

The signatures of the engine's built-in functions provider
([20 § The built-in provider](../20-provider-functions.md#the-built-in-buldoz-functions-provider),
[§ Catalog](../20-provider-functions.md#catalog)): a `curated` layer of
function entries, one file per function, in the compiled shape of
[function-entry.schema.json](../function-entry.schema.json) (CF-01 validates
them). Every ref carries its behaviour version (`@1`); a behaviour change is
a new file (`@2`), never an edit of a published one.

The engine ships this layer built, as its `buldoz` bundle
(`packages/buldoz-engine/src/buldoz_engine/builtin_registry/`): an IR pins
its root in `registries.buldoz`, so it changes only when the catalog does.
After editing the layer, rebuild it (a test checks the two agree):

```
python -m buldoz_registry build --ns buldoz --version 2026.12.0 \
  --out packages/buldoz-engine/src/buldoz_engine/builtin_registry curated:docs/specs/m0/builtin-functions
```

The behaviour is pinned by the shared vectors,
`conformance/fixtures/functions/vectors.json` (FN-07), which every engine and
every front-end's eager path runs.

| Function | Signature |
|---|---|
| `buldoz::base64encode@1` | `(s: string) → string` |
| `buldoz::base64decode@1` | `(s: string) → string` |
| `buldoz::jsonencode@1` | `(v: any) → string` |
| `buldoz::jsondecode@1` | `(s: string) → any` |
| `buldoz::yamlencode@1` | `(v: any) → string` |
| `buldoz::yamldecode@1` | `(s: string) → any` |
| `buldoz::sha256@1`, `sha1@1`, `md5@1` | `(s: string) → string` |
| `buldoz::hmac@1` | `(algorithm: "sha256" \| "sha1" \| "md5", key: string, message: string) → string` |
| `buldoz::cidrsubnet@1` | `(prefix: string, newbits: integer, netnum: integer) → string` |
| `buldoz::cidrhost@1` | `(prefix: string, hostnum: integer) → string` |
| `buldoz::cidrnetmask@1` | `(prefix: string) → string` |
| `buldoz::timeadd@1` | `(timestamp: string, duration: string) → string` |
| `buldoz::formatdate@1` | `(spec: string, timestamp: string) → string` |
| `buldoz::templatefile@1` | `(template: string, vars: object) → string` (the front-ends' `templatefile(path, …)` reads the file and passes its text, [20 § templatefile@1](../20-provider-functions.md#templatefile1)) |
