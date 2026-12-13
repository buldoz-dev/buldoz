"""Error classification table (05 § Error taxonomy) — no endpoint needed."""

from __future__ import annotations

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from buldoz_aws.errors import classify, from_botocore


@pytest.mark.parametrize(("code", "status", "expected"), [
    ("Throttling", 400, "Throttled"),
    ("RequestLimitExceeded", 503, "Throttled"),
    ("InvalidVpcID.NotFound", 400, "NotFound"),
    ("InvalidSecurityGroupRuleId.NotFound", 400, "NotFound"),
    ("NoSuchEntity", 404, "NotFound"),
    ("AWS.SimpleQueueService.NonExistentQueue", 400, "NotFound"),
    ("NoSuchPublicAccessBlockConfiguration", 404, "NotFound"),
    ("EntityAlreadyExists", 409, "AlreadyExists"),
    ("InvalidPermission.Duplicate", 400, "AlreadyExists"),
    ("BucketAlreadyOwnedByYou", 409, "AlreadyExists"),
    ("DependencyViolation", 400, "DependencyViolation"),
    ("DeleteConflict", 409, "DependencyViolation"),
    ("BucketNotEmpty", 409, "DependencyViolation"),
    ("OperationAborted", 409, "OperationInProgress"),
    ("AWS.SimpleQueueService.QueueDeletedRecently", 400, "OperationInProgress"),
    ("UnauthorizedOperation", 403, "Forbidden"),
    ("ExpiredToken", 400, "Forbidden"),
    ("InvalidClientTokenId", 403, "Forbidden"),
    ("VpcLimitExceeded", 400, "QuotaExceeded"),
    ("MalformedPolicyDocument", 400, "Invalid"),
    ("InvalidParameterValue", 400, "Invalid"),
    ("InvalidVpcRange", 400, "Invalid"),
    ("InternalError", 500, "Transient"),
    ("SomethingNew", 503, "Transient"),
    ("SomethingNew", 429, "Throttled"),
    ("SomethingNew", 400, "Fatal"),
])
def test_classify(code, status, expected):
    assert classify(code, status) == expected


def test_client_error_keeps_raw_code_and_retry_after():
    exc = ClientError({"Error": {"Code": "AWS.SimpleQueueService.QueueDeletedRecently", "Message": "wait"},
                       "ResponseMetadata": {"HTTPStatusCode": 400, "RequestId": "r-1"}}, "CreateQueue")
    err = from_botocore(exc)
    assert (err.error_class, err.code, err.message) == ("OperationInProgress",
                                                         "AWS.SimpleQueueService.QueueDeletedRecently", "wait")
    assert err.retry_after == 60.0 and err.raw["request_id"] == "r-1"


def test_connection_errors_are_transient():
    assert from_botocore(EndpointConnectionError(endpoint_url="http://x")).error_class == "Transient"
