# go-plugin protocol files — vendored, unmodified

`grpc_controller.proto`, `grpc_stdio.proto` and `grpc_broker.proto` are copied
byte for byte from hashicorp/go-plugin `internal/plugin/` (proto package
`plugin`), commit `415e29b9562b51ba63782ecbd719927b022c43eb` (2026-11-02),
vendored 2026-12-04. Licence: MPL-2.0 (SPDX headers in each file).

Every go-plugin gRPC server exposes these services next to the plugin's own
(go-plugin `grpc_server.go`): the client calls `GRPCController.Shutdown` to
stop the plugin, may stream stdio, and opens a broker stream.
