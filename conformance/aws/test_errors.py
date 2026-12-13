"""05 § Error taxonomy from real AWS failures on Floci (no fault injection on a
real endpoint): each failure comes back with its class and the raw AWS code."""

from __future__ import annotations

import json
import uuid

from buldoz_plugin.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_plugin.gen.buldoz.v1 import extension_pb2_grpc as pb_grpc

from .conftest import INSTANCE


def _jv(value) -> pb.JsonValue:
    return pb.JsonValue(json=json.dumps(value).encode())


def _apply(stub, op, type_name, *, desired=None, identifier=None, tags=None):
    request = pb.ApplyRequest(phase=pb.PHASE_APPLY, backend=pb.BackendConfig(backend_id="aws.paris",
                                                                             config=_jv(INSTANCE)),
                              op=op, type=type_name, desired=_jv(desired or {}), client_token=uuid.uuid4().hex,
                              ownership_tags=tags or {})
    if identifier is not None:
        request.identifier.CopyFrom(_jv(identifier))
    return stub.Apply(request)


def _class(result) -> tuple[str, str]:
    assert result.WhichOneof("result") == "error", result
    return pb.Error.Class.Name(getattr(result.error, "class")), result.error.raw.code


def test_error_classes_from_real_failures(provider):
    stub = pb_grpc.ExtensionStub(provider.channel)
    u = uuid.uuid4().hex[:8]
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                                                      "Principal": {"Service": "lambda.amazonaws.com"}}]}
    role = {"RoleName": f"err-{u}", "AssumeRolePolicyDocument": trust}
    assert _apply(stub, pb.ApplyRequest.CREATE, "aws:AWS::IAM::Role", desired=role).WhichOneof("result") == "done"
    # AlreadyExists: same role name again
    assert _class(_apply(stub, pb.ApplyRequest.CREATE, "aws:AWS::IAM::Role", desired=role)) == (
        "ALREADY_EXISTS", "EntityAlreadyExists")
    # NotFound: delete of a queue that does not exist
    missing = {"QueueUrl": f"http://localhost:4566/000000000000/missing-{u}"}
    assert _class(_apply(stub, pb.ApplyRequest.DELETE, "aws:AWS::SQS::Queue", identifier=missing))[0] == "NOT_FOUND"
    # Invalid: a malformed trust policy (Floci 2.6.0 accepts a /99 VPC CIDR, so not that)
    bad = {"RoleName": f"err-bad-{u}", "AssumeRolePolicyDocument": {"Version": "2012-10-17",
                                                                      "Statement": [{"Effect": "Maybe"}]}}
    cls, code = _class(_apply(stub, pb.ApplyRequest.CREATE, "aws:AWS::IAM::Role", desired=bad))
    assert (cls, code) == ("INVALID", "MalformedPolicyDocument"), (cls, code)
    # DependencyViolation: a VPC that still has a subnet
    vpc = _apply(stub, pb.ApplyRequest.CREATE, "aws:AWS::EC2::VPC", desired={"CidrBlock": "10.77.0.0/16"}).done
    vpc_id = json.loads(vpc.identifier.json)
    subnet = _apply(stub, pb.ApplyRequest.CREATE, "aws:AWS::EC2::Subnet",
                    desired={"VpcId": vpc_id["VpcId"], "CidrBlock": "10.77.1.0/24"}).done
    assert _class(_apply(stub, pb.ApplyRequest.DELETE, "aws:AWS::EC2::VPC", identifier=vpc_id)) == (
        "DEPENDENCY_VIOLATION", "DependencyViolation")
    # cleanup
    _apply(stub, pb.ApplyRequest.DELETE, "aws:AWS::EC2::Subnet", identifier=json.loads(subnet.identifier.json))
    _apply(stub, pb.ApplyRequest.DELETE, "aws:AWS::EC2::VPC", identifier=vpc_id)
    _apply(stub, pb.ApplyRequest.DELETE, "aws:AWS::IAM::Role", identifier={"RoleName": role["RoleName"]})


def test_foreign_queue_with_same_name_is_not_claimed(provider):
    """SQS CreateQueue answers with the existing queue when name and attributes match.
    A create must not claim it: a retry of our own create (same markers) gets it back,
    any other owner gets AlreadyExists (adoption is explicit, 01 ``adopt``)."""
    stub = pb_grpc.ExtensionStub(provider.channel)
    u = uuid.uuid4().hex[:8]
    queue = {"QueueName": f"foreign-{u}", "VisibilityTimeout": 30}
    mine = {"buldoz:managed-by": "kitstore01", "buldoz:stack": "app", "buldoz:address": "jobs"}
    first = _apply(stub, pb.ApplyRequest.CREATE, "aws:AWS::SQS::Queue", desired=queue, tags=mine)
    assert first.WhichOneof("result") == "done", first
    # the same create retried (crash between call and row): the same queue, not an error
    again = _apply(stub, pb.ApplyRequest.CREATE, "aws:AWS::SQS::Queue", desired=queue, tags=mine)
    assert again.WhichOneof("result") == "done" and again.done.pid == first.done.pid, again
    # another address, or no markers at all on the existing queue's side: AlreadyExists
    other = {**mine, "buldoz:address": "other"}
    assert _class(_apply(stub, pb.ApplyRequest.CREATE, "aws:AWS::SQS::Queue", desired=queue, tags=other)) == (
        "ALREADY_EXISTS", "QueueAlreadyExists")
    _apply(stub, pb.ApplyRequest.DELETE, "aws:AWS::SQS::Queue", identifier=json.loads(first.done.identifier.json))
