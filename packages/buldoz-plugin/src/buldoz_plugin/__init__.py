"""Buldoz provider wire protocol (docs/specs/m0/05-backend.md § Wire protocol).

- ``goplugin``: the go-plugin handshake, server side (providers) and client
  side (engine), with AutoMTLS.
- ``gen``: gRPC stubs for tfplugin6 (OpenTofu 6.10, MPL-2.0), the go-plugin
  internal services (MPL-2.0) and buldoz.v1.Extension.
"""

from .goplugin import PluginClient, PluginError, launch, serve

__all__ = ["PluginClient", "PluginError", "launch", "serve"]
