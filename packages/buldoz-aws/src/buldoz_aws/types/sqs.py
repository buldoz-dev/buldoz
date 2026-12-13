"""AWS::SQS::Queue — primary QueueUrl (provider-assigned), natural key QueueName.

SQS attributes travel as strings; the driver converts to the registry types
(integers, booleans, RedrivePolicy as an object) on read so observations match
the schema (plain tfplugin6 state is typed). ``CreateQueue`` with the same name
and attributes returns the existing queue (natural-key idempotency); with other
attributes it fails ``QueueAlreadyExists`` → AlreadyExists.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

from buldoz_fake.client import CloudError

from ..errors import cloud_error
from .base import Ctx, Driver, Found, Identifier, Props, default_of, paginate, tag_list

INT_ATTRS = ("DelaySeconds", "MaximumMessageSize", "MessageRetentionPeriod", "ReceiveMessageWaitTimeSeconds",
             "VisibilityTimeout")
BOOL_ATTRS = ("FifoQueue", "ContentBasedDeduplication")
STR_ATTRS = ("KmsMasterKeyId",)
JSON_ATTRS = ("RedrivePolicy",)
ATTRS = INT_ATTRS + BOOL_ATTRS + STR_ATTRS + JSON_ATTRS


def _to_wire(name: str, value: Any) -> str:
    if name in BOOL_ATTRS:
        return "true" if value else "false"
    if name in JSON_ATTRS:
        return json.dumps(value, separators=(",", ":"), sort_keys=True)
    return str(value)


def _from_wire(name: str, value: str) -> Any:
    if name in INT_ATTRS:
        return int(value)
    if name in BOOL_ATTRS:
        return value.lower() == "true"
    if name in JSON_ATTRS:
        return json.loads(value) if value else None
    return value


class Queue(Driver):
    type_name = "aws:AWS::SQS::Queue"
    service = "sqs"

    def create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None, client_token: str | None) -> Identifier:
        name = props["QueueName"]
        attributes = {k: _to_wire(k, props[k]) for k in ATTRS if props.get(k) is not None}
        if not props.get("FifoQueue"):
            attributes.pop("FifoQueue", None)  # SQS rejects FifoQueue=false on standard queues
            attributes.pop("ContentBasedDeduplication", None)
        params: dict[str, Any] = {"QueueName": name, "Attributes": attributes}
        if tags:
            params["tags"] = dict(tags)
        sqs = ctx.client("sqs")
        url = sqs.create_queue(**params)["QueueUrl"]
        # CreateQueue on an existing name with identical attributes returns that queue
        # instead of failing, tags or not. Only a retry of our own create may land on an
        # existing queue: its ownership markers then match. Anything else is a foreign
        # queue, which must surface as AlreadyExists (adopt is explicit), never be claimed.
        wanted = {k: v for k, v in (tags or {}).items() if k.startswith("buldoz:")}
        if wanted:
            existing = sqs.list_queue_tags(QueueUrl=url).get("Tags") or {}
            if any(existing.get(k) != v for k, v in wanted.items()):
                raise cloud_error("AlreadyExists", "QueueAlreadyExists",
                                  f"queue {name} already exists and is not owned by this address")
        return {"QueueUrl": url}

    def cc_desired(self, ctx: Ctx, props: Props, tags: dict[str, str] | None) -> Props:
        desired = super().cc_desired(ctx, props, tags)
        if not desired.get("FifoQueue"):
            desired.pop("FifoQueue", None)  # as CreateQueue: standard queues reject FifoQueue=false
            desired.pop("ContentBasedDeduplication", None)
        return desired

    def read(self, ctx: Ctx, identifier: Identifier) -> Found:
        sqs = ctx.client("sqs")
        url = identifier["QueueUrl"]
        raw = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["All"])["Attributes"]
        tags = sqs.list_queue_tags(QueueUrl=url).get("Tags") or {}
        props: Props = {k: _from_wire(k, raw[k]) for k in ATTRS if k in raw}
        props.setdefault("FifoQueue", False)
        props.setdefault("ContentBasedDeduplication", False)
        props.update(QueueName=url.rstrip("/").rsplit("/", 1)[1], QueueUrl=url, Arn=raw.get("QueueArn"),
                     Tags=tag_list(tags))
        created = float(raw["CreatedTimestamp"]) if raw.get("CreatedTimestamp") else None
        return Found({"QueueUrl": url}, props, created)

    def update(self, ctx: Ctx, identifier: Identifier, patch: Props, current: Found) -> None:
        attributes = {}
        for key, value in patch.items():
            value = value if value is not None else default_of(ctx, key)
            attributes[key] = "" if value is None else _to_wire(key, value)  # "" clears (RedrivePolicy, KMS)
        ctx.client("sqs").set_queue_attributes(QueueUrl=identifier["QueueUrl"], Attributes=attributes)

    def delete(self, ctx: Ctx, identifier: Identifier) -> None:
        ctx.client("sqs").delete_queue(QueueUrl=identifier["QueueUrl"])

    def tag(self, ctx: Ctx, identifier: Identifier, tags: dict[str, str]) -> None:
        ctx.client("sqs").tag_queue(QueueUrl=identifier["QueueUrl"], Tags=tags)

    def untag(self, ctx: Ctx, identifier: Identifier, keys: list[str]) -> None:
        ctx.client("sqs").untag_queue(QueueUrl=identifier["QueueUrl"], TagKeys=keys)

    def list_all(self, ctx: Ctx) -> Iterator[Found]:
        # No bulk describe in SQS: one list, then attributes + tags per queue (tag_filter: client).
        for url in paginate(ctx.client("sqs"), "list_queues", "QueueUrls", PaginationConfig={"PageSize": 1000}):
            try:
                yield self.read(ctx, {"QueueUrl": url})
            except CloudError as exc:  # deleted between list and read
                if exc.error_class != "NotFound":
                    raise
