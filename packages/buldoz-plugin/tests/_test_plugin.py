"""A minimal tfplugin6 provider used by test_goplugin.py (run as a subprocess).

argv[1] (optional): "6" (default) or a comma-separated list of versions it speaks.
"""

import sys

from buldoz_plugin.gen.tfplugin6 import tfplugin6_pb2, tfplugin6_pb2_grpc
from buldoz_plugin.goplugin import serve


class Provider(tfplugin6_pb2_grpc.ProviderServicer):
    def GetMetadata(self, request, context):  # noqa: N802
        return tfplugin6_pb2.GetMetadata.Response(
            server_capabilities=tfplugin6_pb2.ServerCapabilities(get_provider_schema_optional=True),
            resources=[tfplugin6_pb2.GetMetadata.ResourceMetadata(type_name="test_thing")],
        )

    def GetProviderSchema(self, request, context):  # noqa: N802
        return tfplugin6_pb2.GetProviderSchema.Response(
            provider=tfplugin6_pb2.Schema(version=1, block=tfplugin6_pb2.Schema.Block())
        )


def main() -> int:
    versions = tuple(int(v) for v in (sys.argv[1] if len(sys.argv) > 1 else "6").split(","))
    print("plugin starting", file=sys.stderr)
    return serve(lambda server: tfplugin6_pb2_grpc.add_ProviderServicer_to_server(Provider(), server), versions=versions)


if __name__ == "__main__":
    sys.exit(main())
