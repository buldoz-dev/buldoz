# Protocol files

- `buldoz/v1/extension.proto` — the `buldoz.v1.Extension` gRPC service
  every Buldoz provider serves next to `tfplugin6.Provider`, in the same
  go-plugin process ([05 § Wire protocol](../05-backend.md#wire-protocol)).
  Apache-2.0.
- **Versioning**: `buldoz.v1` only grows (new fields, messages, RPCs, enum
  values). Any breaking change goes to a new package `buldoz.v2`, served
  side by side during a transition.
- **Capability negotiation**: the engine calls `Extension.Describe` first.
  `UNIMPLEMENTED` means a plain Terraform provider; every operation then uses
  its tfplugin6 fallback ([05 § Operation mapping](../05-backend.md#operation-mapping)).
- **Values** are `JsonValue` (JSON bytes), not tfplugin6's schema-typed
  msgpack: the extension never needs a cty schema to decode, and the same
  encoding works for the fake and every Buldoz provider.
- **tfplugin6** is not here: `tfplugin6.10.proto` is taken from
  `opentofu/opentofu` (`docs/plugin-protocol/`), MPL-2.0, vendored unmodified
  in `packages/buldoz-plugin/proto/` ([05 § Proto sources](../05-backend.md#proto-sources)).
  `extension.proto` does not import it.
