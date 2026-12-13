"""Cloud Control API path (M3): long-running operations for the AWS provider.

A backend opts a type into Cloud Control with its config (proposal, 05 §
AWS backend config)::

    {"partition": "aws", "account": "…", "region": "…",
     "api": {"AWS::SQS::Queue": "cloudcontrol"}}      # "*" = every supported type

For those types ``create`` and ``delete`` go through ``CreateResource`` /
``DeleteResource``: an operation still running comes back to the engine as
``Pending`` with an LRO token, which the engine journals and polls
(``GetResourceRequestStatus``) — after a crash, ``recover`` polls the same
token. Updates, reads and lists stay on the native APIs: Floci has no Cloud
Control update, and ``GetResource``/``ListResources`` there carry no tags and
cover only part of the types (docs/plan/m3-cloudcontrol-faults.md).

The LRO token is self-contained (the engine's ``Poll`` carries no backend
instance to the operation): ``cc1:`` + base64url(JSON) of the instance
(partition, account, region), the operation, the type, the request token and,
for a delete, the identifier.
"""

from __future__ import annotations

import base64
import json
from typing import Any

from buldoz_fake.client import CloudError

from .errors import cloud_error

TOKEN_PREFIX = "cc1:"
# Types whose create and delete were measured through Cloud Control on Floci
# 2.6.0 (desired state honoured, identifier = the native primary identifier).
SUPPORTED = frozenset({"aws:AWS::SQS::Queue", "aws:AWS::EC2::VPC", "aws:AWS::IAM::Role"})
IN_PROGRESS = frozenset({"PENDING", "IN_PROGRESS", "CANCEL_IN_PROGRESS"})

# ProgressEvent.ErrorCode (HandlerErrorCode) → 05 class.
ERROR_CLASSES: dict[str, str] = {
    "AlreadyExists": "AlreadyExists",
    "NotFound": "NotFound",
    "Throttling": "Throttled",
    "ServiceLimitExceeded": "QuotaExceeded",
    "InvalidRequest": "Invalid",
    "InvalidCredentials": "Forbidden",
    "AccessDenied": "Forbidden",
    "NotUpdatable": "Invalid",
    "ResourceConflict": "OperationInProgress",
    "NotStabilized": "Transient",
    "NetworkFailure": "Transient",
    "ServiceInternalError": "Transient",
    "InternalFailure": "Transient",
    "ServiceTimeout": "Transient",
    "GeneralServiceException": "Fatal",
    "UnauthorizedTaggingOperation": "Forbidden",
    "NonCompliant": "Invalid",
    "Unknown": "Fatal",
}


def mode(instance: dict[str, Any], type_name: str) -> str:
    """``native`` or ``cloudcontrol`` for this backend instance and type."""
    api = instance.get("api") or {}
    local = type_name.split(":", 1)[1]
    chosen = api.get(local) or api.get("*") or "native"
    if chosen not in ("native", "cloudcontrol"):
        raise cloud_error("Invalid", "BadApiMode", f"api.{local}: native or cloudcontrol, got {chosen!r}")
    if chosen == "cloudcontrol" and type_name not in SUPPORTED:
        if local in api:  # named explicitly: refuse rather than silently go native
            raise cloud_error("Invalid", "CloudControlUnsupported",
                              f"{local} is not served through Cloud Control by this provider "
                              f"(supported: {', '.join(sorted(t.split(':', 1)[1] for t in SUPPORTED))})")
        return "native"
    return chosen


def encode_token(instance: dict[str, Any], op: str, type_name: str, request_token: str,
                 identifier: dict[str, Any] | None = None) -> str:
    body = {"p": instance.get("partition", "aws"), "a": instance["account"], "r": instance.get("region", ""),
            "op": op, "t": type_name, "rt": request_token}
    if identifier is not None:
        body["id"] = identifier
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    return TOKEN_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_token(token: str) -> dict[str, Any]:
    if not token.startswith(TOKEN_PREFIX):
        raise cloud_error("Invalid", "BadLroToken", "not a Cloud Control LRO token of this provider")
    data = token[len(TOKEN_PREFIX):]
    try:
        body = json.loads(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)))
        instance = {"partition": body["p"], "account": body["a"], "region": body["r"]}
        return {"instance": instance, "op": body["op"], "type": body["t"], "request_token": body["rt"],
                "identifier": body.get("id")}
    except (ValueError, KeyError, TypeError) as exc:
        raise cloud_error("Invalid", "BadLroToken", f"malformed Cloud Control LRO token: {exc}") from None


def failure(event: dict[str, Any]) -> CloudError:
    """A FAILED ProgressEvent as a 05 error. Without an ErrorCode (Floci) the
    class is ``Fatal``: never guessed retryable."""
    code = event.get("ErrorCode") or "Unknown"
    cls = ERROR_CLASSES.get(code, "Fatal")
    message = event.get("StatusMessage") or f"Cloud Control {event.get('Operation', '')} failed"
    return cloud_error(cls, code, f"{message} (request {event.get('RequestToken', '?')})")


def identifier_of(primary: list[str], cc_identifier: str) -> dict[str, Any]:
    """Cloud Control's identifier string → the registry's primary identifier
    (compound primaries are joined by ``|``)."""
    keys = list(primary)
    values = cc_identifier.split("|") if len(keys) > 1 else [cc_identifier]
    if len(values) != len(keys):
        raise cloud_error("Fatal", "BadIdentifier", f"identifier {cc_identifier!r} does not match {keys}")
    return dict(zip(keys, values, strict=True))


def cc_identifier(primary: list[str], identifier: dict[str, Any]) -> str:
    return "|".join(str(identifier[k]) for k in primary)
