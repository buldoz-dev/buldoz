# Fake provider functions (`fake` namespace)

The provider functions the fake declares
([20 § Where entries come from](../20-provider-functions.md#where-entries-come-from)):
a `curated` layer of function overlays, one file per function, in the
compiled shape of [function-entry.schema.json](../function-entry.schema.json)
(they validate as entries; CF-01). Build them into a bundle with the
registry tool, alone or next to the fake's types:

```
python -m buldoz_registry build --ns fake --version <v> --out <dir> curated:docs/specs/m0/fake-functions
```

The fake's plain tfplugin6 surface serves them as its `GetFunctions` answer
(`buldoz_fake.plain`), so a recording of the fake carries them and the
generated layer rebuilds the same entries (FN-10). The fake evaluates them
(`buldoz_fake.functions`, FN3): `CallFunctions` with its extension on and
`Describe.functions` naming each entry's hash, `CallFunction` with it off
(tfplugin6, or tfplugin5 with `BULDOZ_FAKE_PLAIN_PROTOCOL=5`). Its
`control.functions` makes functions impure (FN-09) or changes the hash
`Describe` names (FN-11).

| Function | Signature | Exercises |
|---|---|---|
| `fake::concat` | `(separator: string, parts...: string) → string` | a variadic last parameter |
| `fake::coalesce` | `(value: string \| null, fallback: string) → string` | a nullable parameter (`allow_null_value`) |
| `fake::echo` | `(value: any) → any` | dynamic values (`{}`) |
| `fake::parse_port` | `(text: string) → number` | the deterministic, typed error of an out-of-range argument (FN3) |
| `fake::split` | `(separator: string, text: string) → list(string)` | a collection result |

These are not in [fake-registry/](../fake-registry/README.md) yet: that
bundle is copied into the language repositories, whose loaders listed every
index key as a type. The Python ones leave function refs out since FN3
(buldoz-core `Bundle.types()`); the bundle gains the function entries once
the JavaScript loader does too. Tests build the fake's types and these
entries into one bundle (`conformance/functions/conftest.py`) ([11 § Build output](../11-registry-format.md#build-output-bundle)).
