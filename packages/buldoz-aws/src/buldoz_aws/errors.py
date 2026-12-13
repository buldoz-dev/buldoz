"""botocore failures → the 05 error taxonomy.

Every AWS error code the provider can meet is classified here, once, by exact
code first, then by suffix/pattern, then by HTTP status. Codes not listed fall
back on the status: 5xx → ``Transient``, anything else → ``Fatal`` (never
guessed as retryable). The raw code and message travel with the class
(``CloudError.code`` / ``message``), so the engine and the user always see what
AWS said.
"""

from __future__ import annotations

import re
from typing import Any

from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    NoCredentialsError,
    ReadTimeoutError,
)

from buldoz_fake.client import CloudError

# Exact AWS error codes → class. Several services spell the same thing differently.
EXACT: dict[str, str] = {
    # throttling
    "Throttling": "Throttled", "ThrottlingException": "Throttled", "RequestLimitExceeded": "Throttled",
    "TooManyRequestsException": "Throttled", "SlowDown": "Throttled", "RequestThrottled": "Throttled",
    "RequestThrottledException": "Throttled", "ProvisionedThroughputExceededException": "Throttled",
    # not found
    "NoSuchEntity": "NotFound", "NoSuchBucket": "NotFound", "NotFound": "NotFound", "404": "NotFound",
    "AWS.SimpleQueueService.NonExistentQueue": "NotFound", "QueueDoesNotExist": "NotFound",
    "ParameterNotFound": "NotFound", "ResourceNotFoundException": "NotFound",
    # already exists
    "EntityAlreadyExists": "AlreadyExists", "BucketAlreadyOwnedByYou": "AlreadyExists",
    "BucketAlreadyExists": "AlreadyExists", "QueueAlreadyExists": "AlreadyExists",
    "QueueNameExists": "AlreadyExists", "InvalidGroup.Duplicate": "AlreadyExists",
    "InvalidPermission.Duplicate": "AlreadyExists", "ParameterAlreadyExists": "AlreadyExists",
    "ResourceAlreadyExistsException": "AlreadyExists",
    # dependencies
    "DependencyViolation": "DependencyViolation", "DeleteConflict": "DependencyViolation",
    "BucketNotEmpty": "DependencyViolation", "InvalidGroup.InUse": "DependencyViolation",
    # operation in progress
    "OperationAborted": "OperationInProgress", "IncorrectState": "OperationInProgress",
    "ConcurrentModification": "OperationInProgress", "ConcurrentModificationException": "OperationInProgress",
    "AWS.SimpleQueueService.QueueDeletedRecently": "OperationInProgress", "QueueDeletedRecently": "OperationInProgress",
    # forbidden (credentials, permissions)
    "AccessDenied": "Forbidden", "AccessDeniedException": "Forbidden", "UnauthorizedOperation": "Forbidden",
    "InvalidClientTokenId": "Forbidden", "SignatureDoesNotMatch": "Forbidden", "AuthFailure": "Forbidden",
    "UnrecognizedClientException": "Forbidden", "InvalidAccessKeyId": "Forbidden",
    "ExpiredToken": "Forbidden", "ExpiredTokenException": "Forbidden", "RequestExpired": "Forbidden",
    "AllAccessDisabled": "Forbidden", "OptInRequired": "Forbidden",
    # quotas
    "LimitExceeded": "QuotaExceeded", "LimitExceededException": "QuotaExceeded",
    "TooManyBuckets": "QuotaExceeded", "ServiceQuotaExceededException": "QuotaExceeded",
    # invalid input
    "ValidationError": "Invalid", "ValidationException": "Invalid", "InvalidParameterValue": "Invalid",
    "InvalidParameterCombination": "Invalid", "InvalidParameter": "Invalid", "MissingParameter": "Invalid",
    "MalformedPolicyDocument": "Invalid", "InvalidAttributeName": "Invalid", "InvalidAttributeValue": "Invalid",
    "InvalidInput": "Invalid", "InvalidBucketName": "Invalid", "InvalidArgument": "Invalid",
    "InvalidRequest": "Invalid", "MalformedXML": "Invalid", "IllegalLocationConstraintException": "Invalid",
    "InvalidLocationConstraint": "Invalid", "AWS.SimpleQueueService.InvalidAttributeName": "Invalid",
    "InvalidVpcRange": "Invalid", "InvalidSubnet.Range": "Invalid", "InvalidSubnet.Conflict": "Invalid",
    "InvalidCidrBlock": "Invalid", "UnsupportedOperation": "Invalid", "DryRunOperation": "Invalid",
    "IdempotentParameterMismatch": "Invalid",
    # transient service-side failures
    "InternalError": "Transient", "InternalFailure": "Transient", "ServiceUnavailable": "Transient",
    "ServiceFailure": "Transient", "Unavailable": "Transient", "RequestTimeout": "Transient",
    "RequestTimeoutException": "Transient", "InternalServerError": "Transient",
    # Cloud Control API (M3); failures of the operation itself come as ProgressEvent.ErrorCode (cloudcontrol.py)
    "UnsupportedActionException": "Invalid", "TypeNotFoundException": "Invalid", "PrivateTypeException": "Invalid",
    "InvalidRequestException": "Invalid", "ClientTokenConflictException": "Invalid",
    "ConcurrentOperationException": "OperationInProgress", "ResourceConflictException": "OperationInProgress",
    "RequestTokenNotFoundException": "NotFound", "HandlerInternalFailureException": "Transient",
    "NetworkFailureException": "Transient", "ServiceInternalErrorException": "Transient",
    "NotStabilizedException": "Transient", "GeneralServiceException": "Fatal",
    "InvalidCredentialsException": "Forbidden",
}

# Pattern classes, tried in order after EXACT: EC2's `<Thing>.NotFound` /
# `<Thing>.Malformed` families, `*LimitExceeded`, `*NotFound*` S3 configuration codes.
PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\.NotFound$|^NoSuch|NotFound(Error|Exception)?$"), "NotFound"),
    (re.compile(r"\.Duplicate$|AlreadyExists"), "AlreadyExists"),
    (re.compile(r"LimitExceeded$"), "QuotaExceeded"),
    (re.compile(r"\.Malformed$|^Invalid"), "Invalid"),
]

# Retry-after hints where AWS documents a fixed wait (SQS forbids reusing a
# deleted queue's name for 60 s).
RETRY_AFTER: dict[str, float] = {
    "AWS.SimpleQueueService.QueueDeletedRecently": 60.0, "QueueDeletedRecently": 60.0,
}


def classify(code: str, http_status: int = 0) -> str:
    """The 05 class of an AWS error code (``http_status`` breaks ties for unknown codes)."""
    if code in EXACT:
        return EXACT[code]
    for pattern, error_class in PATTERNS:
        if pattern.search(code):
            return error_class
    if http_status == 429:
        return "Throttled"
    if http_status >= 500:
        return "Transient"
    if http_status == 404:
        return "NotFound"
    if http_status == 403:
        return "Forbidden"
    return "Fatal"


def cloud_error(error_class: str, code: str, message: str, **extra: Any) -> CloudError:
    return CloudError({"class": error_class, "code": code, "message": message, **extra})


def from_botocore(exc: BaseException) -> CloudError:
    """Translate any botocore exception into a ``CloudError`` with its 05 class."""
    if isinstance(exc, CloudError):
        return exc
    if isinstance(exc, ClientError):
        err = exc.response.get("Error", {}) or {}
        code = str(err.get("Code") or "")
        status = int(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0)
        message = str(err.get("Message") or exc)
        extra = {"retry_after": RETRY_AFTER[code]} if code in RETRY_AFTER else {}
        return cloud_error(classify(code, status), code or str(status), message, http_status=status,
                           request_id=exc.response.get("ResponseMetadata", {}).get("RequestId", ""), **extra)
    if isinstance(exc, (EndpointConnectionError, ConnectTimeoutError, ReadTimeoutError, ConnectionClosedError)):
        return cloud_error("Transient", type(exc).__name__, str(exc))
    if isinstance(exc, NoCredentialsError):
        return cloud_error("Forbidden", "NoCredentials", str(exc))
    return cloud_error("Fatal", type(exc).__name__, str(exc))
