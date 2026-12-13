"""AWS::S3::Bucket — composite (02 § Composite apply), identity derived from BucketName.

Steps (registry ``composite.steps``): ``create`` (BucketName, ObjectLockEnabled,
tags on create through ``CreateBucketConfiguration.Tags``), ``tags``,
``ownership_controls``, ``public_access_block``, ``encryption``, ``versioning``.
Each step is one family of S3 bucket sub-resource calls; a step whose property
is absent from the configuration is *reset* (``Delete*`` call), except
versioning, which S3 can only suspend once enabled.

Configuration shapes are CloudFormation's; S3's API shapes differ only for
encryption (``ServerSideEncryptionConfiguration`` list vs ``Rules``), mapped here.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from buldoz_fake.client import CloudError

from ..errors import cloud_error
from .base import Ctx, Driver, Found, Identifier, Props, tag_list


def _absent(call: Any, *codes: str) -> Any:
    """The call's result, or ``None`` when S3 answers that the sub-resource is not configured."""
    try:
        return call()
    except CloudError as exc:
        if exc.code in codes or (exc.error_class == "NotFound" and exc.code not in ("NoSuchBucket", "404")):
            return None
        raise


def _encryption_to_api(cfn: dict[str, Any]) -> dict[str, Any]:
    rules = []
    for rule in cfn.get("ServerSideEncryptionConfiguration") or []:
        out: dict[str, Any] = {}
        default = rule.get("ServerSideEncryptionByDefault")
        if default:
            out["ApplyServerSideEncryptionByDefault"] = {k: v for k, v in default.items() if v is not None}
        if rule.get("BucketKeyEnabled") is not None:
            out["BucketKeyEnabled"] = bool(rule["BucketKeyEnabled"])
        rules.append(out)
    return {"Rules": rules}


def _encryption_from_api(api: dict[str, Any]) -> dict[str, Any]:
    rules = []
    for rule in api.get("Rules") or []:
        out: dict[str, Any] = {}
        default = rule.get("ApplyServerSideEncryptionByDefault")
        if default:
            out["ServerSideEncryptionByDefault"] = {k: default[k] for k in ("SSEAlgorithm", "KMSMasterKeyID")
                                                    if k in default}
        if "BucketKeyEnabled" in rule:
            out["BucketKeyEnabled"] = rule["BucketKeyEnabled"]
        rules.append(out)
    return {"ServerSideEncryptionConfiguration": rules}


class Bucket(Driver):
    type_name = "aws:AWS::S3::Bucket"
    service = "s3"

    def create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None, client_token: str | None) -> Identifier:
        name = props["BucketName"]
        params: dict[str, Any] = {"Bucket": name}
        config: dict[str, Any] = {}
        if ctx.instance.get("region") and ctx.instance["region"] != "us-east-1":
            config["LocationConstraint"] = ctx.instance["region"]
        if tags:
            config["Tags"] = tag_list(tags)
        if config:
            params["CreateBucketConfiguration"] = config
        if props.get("ObjectLockEnabled"):
            params["ObjectLockEnabledForBucket"] = True
        ctx.client("s3").create_bucket(**params)
        return {"BucketName": name}

    def read(self, ctx: Ctx, identifier: Identifier) -> Found:
        s3 = ctx.client("s3")
        name = identifier["BucketName"]
        s3.head_bucket(Bucket=name)  # NotFound (404) when the bucket is gone
        props: Props = {"BucketName": name}
        tagging = _absent(lambda: s3.get_bucket_tagging(Bucket=name), "NoSuchTagSet", "NoSuchTagSetError")
        props["Tags"] = tag_list({t["Key"]: t["Value"] for t in (tagging or {}).get("TagSet") or []})
        pab = _absent(lambda: s3.get_public_access_block(Bucket=name), "NoSuchPublicAccessBlockConfiguration")
        if pab:
            props["PublicAccessBlockConfiguration"] = pab["PublicAccessBlockConfiguration"]
        enc = _absent(lambda: s3.get_bucket_encryption(Bucket=name), "ServerSideEncryptionConfigurationNotFoundError")
        if enc:
            props["BucketEncryption"] = _encryption_from_api(enc["ServerSideEncryptionConfiguration"])
        ver = s3.get_bucket_versioning(Bucket=name)
        if ver.get("Status"):
            props["VersioningConfiguration"] = {"Status": ver["Status"]}
        own = _absent(lambda: s3.get_bucket_ownership_controls(Bucket=name), "OwnershipControlsNotFoundError")
        if own:
            props["OwnershipControls"] = own["OwnershipControls"]
        lock = _absent(lambda: s3.get_object_lock_configuration(Bucket=name),
                       "ObjectLockConfigurationNotFoundError")
        props["ObjectLockEnabled"] = bool(lock and lock.get("ObjectLockConfiguration", {}).get("ObjectLockEnabled"))
        partition = ctx.instance.get("partition", "aws")
        props["Arn"] = f"arn:{partition}:s3:::{name}"
        return Found({"BucketName": name}, props)

    def update_step(self, ctx: Ctx, identifier: Identifier, step: str, props: Props, current: Found) -> None:
        s3 = ctx.client("s3")
        name = identifier["BucketName"]
        if step == "tags":
            tags = props.get("Tags") or []
            if tags:
                s3.put_bucket_tagging(Bucket=name, Tagging={"TagSet": tag_list(
                    {t["Key"]: t["Value"] for t in tags})})
            else:
                s3.delete_bucket_tagging(Bucket=name)
        elif step == "public_access_block":
            value = props.get("PublicAccessBlockConfiguration")
            if value:
                s3.put_public_access_block(Bucket=name, PublicAccessBlockConfiguration=value)
            elif current.properties.get("PublicAccessBlockConfiguration"):
                s3.delete_public_access_block(Bucket=name)
        elif step == "encryption":
            value = props.get("BucketEncryption")
            if value:
                s3.put_bucket_encryption(Bucket=name, ServerSideEncryptionConfiguration=_encryption_to_api(value))
            elif current.properties.get("BucketEncryption"):
                s3.delete_bucket_encryption(Bucket=name)  # back to the account default (SSE-S3)
        elif step == "versioning":
            value = props.get("VersioningConfiguration")
            if value:
                s3.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": value["Status"]})
            elif (current.properties.get("VersioningConfiguration") or {}).get("Status") == "Enabled":
                s3.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Suspended"})
        elif step == "ownership_controls":
            value = props.get("OwnershipControls")
            if value:
                s3.put_bucket_ownership_controls(Bucket=name, OwnershipControls=value)
            elif current.properties.get("OwnershipControls"):
                s3.delete_bucket_ownership_controls(Bucket=name)
        elif step == "create":
            pass  # create-only properties: nothing to change in place
        else:
            raise cloud_error("Invalid", "UnknownStep", f"{self.type_name} has no step {step!r}")

    def delete_step(self, ctx: Ctx, identifier: Identifier, step: str) -> None:
        if step != "empty":
            raise cloud_error("Invalid", "UnknownStep", f"{self.type_name} has no delete step {step!r}")
        s3 = ctx.client("s3")
        name = identifier["BucketName"]
        for page in s3.get_paginator("list_object_versions").paginate(Bucket=name):
            objects = [{"Key": o["Key"], "VersionId": o["VersionId"]}
                       for o in (page.get("Versions") or []) + (page.get("DeleteMarkers") or [])]
            if objects:
                s3.delete_objects(Bucket=name, Delete={"Objects": objects, "Quiet": True})

    def delete(self, ctx: Ctx, identifier: Identifier) -> None:
        ctx.client("s3").delete_bucket(Bucket=identifier["BucketName"])

    def tag(self, ctx: Ctx, identifier: Identifier, tags: dict[str, str]) -> None:
        current = self.read(ctx, identifier)
        merged = {**{t["Key"]: t["Value"] for t in current.properties.get("Tags") or []}, **tags}
        ctx.client("s3").put_bucket_tagging(Bucket=identifier["BucketName"], Tagging={"TagSet": tag_list(merged)})

    def untag(self, ctx: Ctx, identifier: Identifier, keys: list[str]) -> None:
        current = self.read(ctx, identifier)
        kept = {t["Key"]: t["Value"] for t in current.properties.get("Tags") or [] if t["Key"] not in keys}
        if kept:
            ctx.client("s3").put_bucket_tagging(Bucket=identifier["BucketName"], Tagging={"TagSet": tag_list(kept)})
        else:
            ctx.client("s3").delete_bucket_tagging(Bucket=identifier["BucketName"])

    def list_all(self, ctx: Ctx) -> Iterator[Found]:
        # ListBuckets is account-wide: keep the instance's region (BucketRegion, when the endpoint reports it).
        s3 = ctx.client("s3")
        region = ctx.instance.get("region")
        for bucket in s3.get_paginator("list_buckets").paginate():
            for item in bucket.get("Buckets") or []:
                if item.get("BucketRegion") and region and item["BucketRegion"] != region:
                    continue
                try:
                    found = self.read(ctx, {"BucketName": item["Name"]})
                except CloudError as exc:
                    if exc.error_class == "NotFound":
                        continue
                    raise
                created = item.get("CreationDate")
                found.created_at = created.timestamp() if created else None
                yield found
