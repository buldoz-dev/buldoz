# tfplugin5.10.proto — vendored, unmodified

- Source: <https://raw.githubusercontent.com/opentofu/opentofu/main/docs/plugin-protocol/tfplugin5.10.proto>
- Last upstream change: opentofu/opentofu commit `4ccf87ebee373aee842b5e75b4bd379556fc6ed9` (2026-04-01)
- Vendored: 2026-12-05, sha256 `aa7ec5dabf6eacbf2c56ad4422e3a7af8eb2e9ef9fd992681a456fd6c78a31db`
- Licence: MPL-2.0 (see the file's SPDX header). The file is kept byte for byte
  identical to upstream; code generated from it is covered by the same
  file-level licence.

Why protocol 5 too: almost every Terraform provider still serves only
protocol 5 (aws, google, azurerm, awscc, kubernetes, helm, github, random,
null, … checked on registry.opentofu.org on 2026-12-05), so the engine's
plain-provider client speaks 5 and 6 (docs/specs/m0/05-backend.md § Wire
protocol). Buldoz's own providers serve 6.

To update: replace the file verbatim, update this notice, then regenerate
the stubs built from it (language repositories: from their copy of it,
the contracts decision in docs/specs/m0/README.md).
