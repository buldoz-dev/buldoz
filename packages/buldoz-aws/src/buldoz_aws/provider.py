"""The native AWS provider: a go-plugin process serving ``buldoz.v1.Extension``
and the plain tfplugin6 surface (05 § Wire protocol), on botocore.

    AWS_ENDPOINT_URL=http://127.0.0.1:4566 python -m buldoz_aws.provider    # Floci
    python -m buldoz_aws.provider                                             # AWS, ambient credentials

Both surfaces are buldoz_fake's registry-driven implementations, unchanged:
the AWS provider supplies ``AwsCloud`` (the fake daemon's operation API over
botocore, cloud.py), its own Describe, AWS pids and Terraform type names. All
type knowledge comes from the registry bundle (buldoz_aws/bundle) plus one
driver per type (types/). See docs/plan/m2-aws.md.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import grpc

from buldoz_fake.client import CloudError
from buldoz_fake.plain import Provider as PlainProvider
from buldoz_fake.provider import PHASE_NAMES, _Cloud, error_pb, from_jv, instance_of, jv
from buldoz_fake.provider import Extension as FakeExtension
from buldoz_fake.registry import FakeRegistry
from buldoz_plugin.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_plugin.gen.buldoz.v1 import extension_pb2_grpc as pb_grpc
from buldoz_plugin.gen.tfplugin6 import tfplugin6_pb2_grpc
from buldoz_plugin.goplugin import serve

from .cloud import AwsCloud, identifier_from_pid, pid_for
from .types import DRIVERS

BUNDLE = Path(__file__).resolve().parent / "bundle"
REGISTRY_ENV = "BULDOZ_AWS_REGISTRY"

# Starting rates per op family (requests/s); the engine's AIMD limiter adapts
# on Throttled (05 § concurrency). Conservative against default account quotas.
RATES = {"ec2:mutate": 20.0, "ec2:read": 50.0, "iam:mutate": 10.0, "iam:read": 20.0,
         "sqs:mutate": 50.0, "sqs:read": 100.0, "s3:mutate": 20.0, "s3:read": 50.0}


def tf_name(type_name: str) -> str:
    """``aws:AWS::SQS::Queue`` → ``aws_sqs_queue``; ``aws:AWS::EC2::SecurityGroupIngress``
    → ``aws_ec2_security_group_ingress`` (provider local name ``aws``)."""
    parts = type_name.split(":", 1)[1].split("::")[1:]
    snake = []
    for part in parts:
        word = ""
        for i, c in enumerate(part):
            prev_lower = i > 0 and (part[i - 1].islower() or part[i - 1].isdigit())
            next_lower = i + 1 < len(part) and part[i + 1].islower()
            if c.isupper() and i > 0 and (prev_lower or (next_lower and part[i - 1].isupper())):
                word += "_"
            word += c.lower()
        snake.append(word)
    return "aws_" + "_".join(snake)


class Extension(FakeExtension):
    """buldoz_fake's Extension over ``AwsCloud``, with AWS's Describe, pids and children."""

    def __init__(self, registry: FakeRegistry, index: dict[str, str], cloud: AwsCloud):
        super().__init__("", registry, index)
        self._aws = cloud

    def _cloud(self, request: Any = None) -> _Cloud:  # type: ignore[override]
        """``AwsCloud`` acting with the credentials of ``request``'s (backend,
        phase) when given (10: one identity per phase, step 12)."""
        if request is None:
            return _Cloud(self._aws)
        with self._lock:
            credentials = self._credentials.get((request.backend.backend_id, request.phase))
        return _Cloud(self._aws, {"phase": PHASE_NAMES.get(request.phase), "credentials": credentials})

    def Describe(self, request, context):  # noqa: N802
        families = {}
        for name in self._index:
            service = DRIVERS[name].service if name in DRIVERS else "aws"
            families[name] = pb.OpFamilies(by_op={"create": f"{service}:mutate", "update": f"{service}:mutate",
                                                  "delete": f"{service}:mutate", "observe": f"{service}:read"})
        return pb.DescribeResponse(
            kind="aws",
            contract=1,
            config_schema=jv({
                "type": "object", "required": ["account", "region"], "additionalProperties": False,
                "properties": {"partition": {"type": "string", "enum": ["aws", "aws-cn", "aws-us-gov"]},
                               "account": {"type": "string", "pattern": "^[0-9]{12}$"},
                               "region": {"type": "string"},
                               # M3 (proposal): which API serves a type's create/delete; "*" = every
                               # type Cloud Control supports in this provider (cloudcontrol.SUPPORTED).
                               "api": {"type": "object",
                                       "additionalProperties": {"enum": ["native", "cloudcontrol"]}}},
            }),
            identity_config=["partition", "account", "region"],
            types={name: pb.TypeInfo(registry_entry_hash=h) for name, h in sorted(self._index.items())},
            capabilities=pb.Capabilities(events=False, lro=True, unowned_since=True, put_secret=True,
                                         sink_schemes=["ssm"]),
            ownership_codec=self._codec(None),
            pid_format="aws/<partition>/<account>/<region|->/<type>/<url-encoded primary values, keys sorted, joined by |>",
            concurrency=pb.Concurrency(max_inflight=16, rates_per_second=RATES, op_family=families),
        )

    def Apply(self, request, context):  # noqa: N802
        """As buldoz_fake's, with the backend's ``api`` choice (M3) in the instance
        handed to create/delete (buldoz_fake's ``instance_of`` keeps the identity keys only)."""
        self._gate(context, request.backend)
        spec = self._spec(request.type, context)
        instance = instance_of(request.backend)
        api = (from_jv(request.backend.config) or {}).get("api")
        if api:
            instance["api"] = api
        try:
            return self._apply(spec, instance, request, self._cloud(request))
        except CloudError as exc:
            return pb.OperationResult(error=error_pb(exc))

    def identifier_from_pid(self, spec, pid: str) -> dict[str, Any]:
        return identifier_from_pid(spec, pid)

    def Identify(self, request, context):  # noqa: N802
        if request.mode != pb.IdentifyRequest.PLAN:
            return super().Identify(request, context)
        spec = self._spec(request.type, context)
        desired = from_jv(request.desired) or {}
        if spec.assigned != "derived" or not all(k in desired for k in spec.primary):
            return pb.IdentifyResponse(unknown_until_create=pb.IdentifyResponse.UnknownUntilCreate())
        identifier = {k: desired[k] for k in spec.primary}
        return pb.IdentifyResponse(found=pb.IdentifyResponse.Found(
            pid=pid_for(spec, instance_of(request.backend), identifier), identifier=jv(identifier)))

    def _observe_one(self, rid: int, spec, instance: dict[str, Any], req, cloud=None) -> Iterator:
        cloud = cloud or self._cloud()
        if req.WhichOneof("selector") != "children_of":
            yield from super()._observe_one(rid, spec, instance, req, cloud)
            return
        parent_pid = req.children_of.parent_pid
        parent_spec = self._registry.get("aws:" + parent_pid.split("/")[4])
        parent_id = next(iter(identifier_from_pid(parent_spec, parent_pid).values()))
        found = cloud.cloud("list", instance=instance, type=spec.name,
                                selector={"children_of": {"parent_id": parent_id, "parent_type": parent_spec.name}})
        for view in found["items"]:
            yield pb.ObserveBatchResponse(request_id=rid,
                                          observation=self._observation(spec, view, pb.Observation.BULK))

    def Events(self, request, context):  # noqa: N802
        context.abort(grpc.StatusCode.UNIMPLEMENTED, "change events are not served yet (capabilities.events=false)")

    def PutSecret(self, request, context):  # noqa: N802
        tags = {**dict(request.ownership_tags), "buldoz:pid": request.pid,
                "buldoz:generation": str(request.generation)}
        try:
            out = self._cloud(request).cloud("put_secret", uri=request.uri, value=request.value.decode("utf-8"), tags=tags,
                                  instance=instance_of(request.backend))
        except CloudError as exc:
            return pb.PutSecretResponse(error=error_pb(exc))
        return pb.PutSecretResponse(version=str(out["version"]))

    def SecretMeta(self, request, context):  # noqa: N802
        try:
            out = self._cloud(request).cloud("secret_meta", uri=request.uri, instance=instance_of(request.backend))
        except CloudError as exc:
            return pb.SecretMetaResponse(error=error_pb(exc))
        if not out.get("exists"):
            return pb.SecretMetaResponse(exists=False)
        tags = out.get("tags") or {}
        return pb.SecretMetaResponse(exists=True, pid=tags.get("buldoz:pid", ""),
                                     generation=int(tags.get("buldoz:generation") or 0),
                                     version=str(out.get("version", "")))

    def GetSecret(self, request, context):  # noqa: N802
        """10 § Phases (`secrets`): read with the backend's region and the secrets-phase credentials."""
        try:
            out = self._cloud(request).cloud("get_secret", uri=request.uri, instance=instance_of(request.backend))
        except CloudError as exc:
            return pb.GetSecretResponse(error=error_pb(exc))
        return pb.GetSecretResponse(value=str(out["value"]).encode("utf-8"), version=str(out.get("version", "")))


class Plain(PlainProvider):
    """buldoz_fake's tfplugin6 surface over ``AwsCloud`` (OpenTofu/Terraform can drive it)."""

    identity_data_source = "aws_caller_identity"
    default_partition = "aws"
    tf_name = staticmethod(tf_name)

    def __init__(self, registry: FakeRegistry, cloud: AwsCloud):
        self._aws = cloud
        super().__init__(registry, None)

    def _cloud(self) -> AwsCloud:  # type: ignore[override]
        return self._aws


def main() -> int:
    bundle = Path(os.environ.get(REGISTRY_ENV) or BUNDLE)
    registry = FakeRegistry(bundle)
    index = json.loads((bundle / "index.json").read_text("utf-8"))
    index = index.get("types", index)
    cloud = AwsCloud(registry)

    def register(server: grpc.Server) -> None:
        pb_grpc.add_ExtensionServicer_to_server(Extension(registry, index, cloud), server)
        tfplugin6_pb2_grpc.add_ProviderServicer_to_server(Plain(registry, cloud), server)

    return serve(register)


if __name__ == "__main__":
    sys.exit(main())
