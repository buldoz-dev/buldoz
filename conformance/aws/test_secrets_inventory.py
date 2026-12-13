"""Step-12 provider operations on AWS (Floci): `GetSecret` in the secrets
phase (SSM SecureString, Secrets Manager) and the resolve-phase `inventory`
selector (06: existing resources managed by no stack)."""

from __future__ import annotations

import json
import uuid

from buldoz_plugin.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_plugin.gen.buldoz.v1 import extension_pb2_grpc as pb_grpc

from .conftest import INSTANCE, botocore_client

BACKEND = pb.BackendConfig(backend_id="aws.paris", config=pb.JsonValue(json=json.dumps(INSTANCE).encode()))


def test_get_secret_ssm_and_secretsmanager(provider):
    stub = pb_grpc.ExtensionStub(provider.channel)
    u = uuid.uuid4().hex[:8]
    botocore_client("ssm").put_parameter(Name=f"/m2/{u}/db", Value="s3cret", Type="SecureString")
    botocore_client("secretsmanager").create_secret(Name=f"m2-{u}", SecretString="other")
    got = stub.GetSecret(pb.GetSecretRequest(phase=pb.PHASE_SECRETS, backend=BACKEND, uri=f"ssm:/m2/{u}/db"))
    assert (got.value, got.version) == (b"s3cret", "1")
    got = stub.GetSecret(pb.GetSecretRequest(phase=pb.PHASE_SECRETS, backend=BACKEND, uri=f"secretsmanager:m2-{u}"))
    assert got.value == b"other" and got.version
    missing = stub.GetSecret(pb.GetSecretRequest(phase=pb.PHASE_SECRETS, backend=BACKEND, uri=f"ssm:/m2/{u}/none"))
    assert pb.Error.Class.Name(getattr(missing.error, "class")) == "NOT_FOUND"


def test_inventory_lists_only_unmanaged_objects(provider):
    stub = pb_grpc.ExtensionStub(provider.channel)
    u = uuid.uuid4().hex[:8]
    sqs = botocore_client("sqs")
    sqs.create_queue(QueueName=f"inv-free-{u}", tags={"team": u})
    sqs.create_queue(QueueName=f"inv-owned-{u}", tags={"team": u, "buldoz:stack": "other"})
    request = pb.ObserveRequest(request_id=1, type="aws:AWS::SQS::Queue",
                                inventory=pb.Inventory(filter=pb.JsonValue(json=json.dumps({"tags": {"team": u}}).encode())))
    names = []
    for res in stub.ObserveBatch(pb.ObserveBatchRequest(phase=pb.PHASE_RESOLVE, backend=BACKEND, requests=[request])):
        if res.WhichOneof("result") == "observation":
            names.append(json.loads(res.observation.properties.value.json)["QueueName"])
    assert names == [f"inv-free-{u}"], names
