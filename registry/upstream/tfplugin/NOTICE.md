# Terraform provider schema recordings — provider content, provider licence

Input of the registry's `generated` layer for plain Terraform providers
(`bdz-registry build … generated:tfplugin:<recording>`,
[11 § Layers](../../../docs/specs/m0/11-registry-format.md#layers)). Each file
is a provider's `GetProviderSchema`, `GetMetadata`,
`GetResourceIdentitySchemas` and `GetFunctions` answers as recorded by
`bdz-registry record` (proto3 JSON, `type` fields as cty type JSON values).
The schema — attribute and function names, types and descriptions — is the
provider's content and keeps the
provider's licence; it is not covered by this repository's Apache-2.0
licence. Bundles generated from these files carry the same notice
(`NOTICE.md` in the bundle) and ship apart from Apache-2.0 content.

## `hashicorp-random-3.6.3.json`

- Provider: `registry.opentofu.org/hashicorp/random` 3.6.3, linux_amd64 zip
  `sha256:21a15ac74adb8ba499aab989a4248321b51946e5431219b56fc827e565776714`
  (OpenTofu's signed `SHA256SUMS`, the pin of WP-01).
- Recorded: 2026-12-19, protocol 5, from the installed executable:
  `bdz-registry record --source registry.opentofu.org/hashicorp/random
  --version 3.6.3 --licence MPL-2.0 --out hashicorp-random-3.6.3.json --
  ~/.cache/buldoz/providers/21a15ac7…6714/terraform-provider-random`.
- File sha256 `1fc4ddcfc1528bcbcc80ef880eda7ff22a418a4d0103dc159f8e978a310b5a67`; its `GetFunctions` answer (`{}`: no functions)
  added 2026-12-21 from the same executable (FN1).
- Licence: **MPL-2.0** (Copyright (c) 2017 HashiCorp, Inc.).

  This Source Code Form is subject to the terms of the Mozilla Public
  License, v. 2.0. If a copy of the MPL was not distributed with this file,
  You can obtain one at https://mozilla.org/MPL/2.0/.

Re-record (same command) when the pinned version changes; RG-13
(`BULDOZ_TEST_REAL_PROVIDERS=1`) checks the file still equals the live
answers.
