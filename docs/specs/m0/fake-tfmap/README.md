# Terraform map of the fake's plain twin (sources)

The per-type files the fake bundle's `tfmap.json` is compiled from
([11 § Terraform map](../11-registry-format.md#terraform-map),
[tfmap.schema.json](../tfmap.schema.json)): the converter's engine-side
tests run on the fake alone (docs/plan/tf-convert.md, build step C1).

The Terraform provider is the fake's **plain twin**, `buldoz/fake`: the fake
provider over tfplugin6, one Terraform type per fake type (`fake_tagged` for
`fake:Tagged`), its schema recorded in [fake-plain/](../fake-plain/README.md).
The twin serves the registry's own property names and shapes, so the map is
the identity on names:

- `<tf type>.yaml` — a `generated:` part only: the **identity draft** of the
  recording and the fake bundle (07 RG-16 recomputes it and compares):
  - `target`: the twin's native type;
  - `attrs`: every settable attribute → the property of the same name;
  - `ignore`: the computed-only attributes;
  - `refs`: every attribute → the attribute of the same name;
  - `import`: the plain path's import id, the primary identifier
    (`"$Id"`), or for a composite one (`fake_member`) a JSON object of its
    properties.
- `_provider.yaml` — the provider-level `account_from` rule (tf-import ◆6):
  every fake object's `Arn` is `arn:<partition>:fake:<region>:<account>:…`.
- `data/fake_caller_identity.yaml` — curated: the twin's identity data source,
  `account` and `partition` are backend facts; `principal` has none
  (unmapped).

No entry renames an attribute, so the map generates no `classic_aliases`
and the bundle's root is the one it has without the map. Transforms,
splits, extra nodes, property targets and alias generation are exercised
by the build's own cases (07 RG-15), and the converter's cases on the
twin's types and data source.

Rebuild: see [fake-registry/README.md § Changing the fixture](../fake-registry/README.md#changing-the-fixture).
