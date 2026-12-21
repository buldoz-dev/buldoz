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
generated layer rebuilds the same entries (FN-10). Evaluating them
(`CallFunctions`, `CallFunction`) is build-order step FN3.

| Function | Signature | Exercises |
|---|---|---|
| `fake::concat` | `(separator: string, parts...: string) → string` | a variadic last parameter |
| `fake::coalesce` | `(value: string \| null, fallback: string) → string` | a nullable parameter (`allow_null_value`) |
| `fake::echo` | `(value: any) → any` | dynamic values (`{}`) |
| `fake::parse_port` | `(text: string) → number` | the deterministic, typed error of an out-of-range argument (FN3) |
| `fake::split` | `(separator: string, text: string) → list(string)` | a collection result |

These are not in [fake-registry/](../fake-registry/README.md) yet: that
bundle is copied into the language repositories, whose loaders list every
index key as a type; it gains the function entries once they leave function
refs out of their type lists ([11 § Build output](../11-registry-format.md#build-output-bundle)).
