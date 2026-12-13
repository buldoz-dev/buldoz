"""AWS::IAM::Role — global, identity derived from RoleName (``assigned: derived``).

Policy documents come back from IAM URL-encoded; botocore decodes them to
objects. The registry normalizes them with ``iam_policy@1`` for comparison
(the provider sends what the program wrote, 11 § Normalization). Inline
policies and managed-policy attachments are out of this slice
(docs/plan/m2-aws.md § Not yet).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from urllib.parse import unquote

from buldoz_fake.client import CloudError

from .base import Ctx, Driver, Found, Identifier, Props, default_of, paginate, tag_list


def _doc(value: Any) -> Any:
    if isinstance(value, str):  # some endpoints answer the raw URL-encoded JSON
        return json.loads(unquote(value))
    return value


def _update_role(iam: Any, params: dict[str, Any]) -> None:
    """``UpdateRole``. Floci 2.6.0 answers without the empty ``<UpdateRoleResult/>``
    element and botocore's query parser fails on that with ``KeyError`` after the
    change was applied (docs/plan/m2-aws.md § Floci findings). That one parse error
    is tolerated; the read-back that follows every update verifies the effect."""
    try:
        iam.update_role(**params)
    except CloudError as exc:
        if exc.code != "KeyError" or "UpdateRoleResult" not in (exc.message or ""):
            raise


class Role(Driver):
    type_name = "aws:AWS::IAM::Role"
    service = "iam"

    def create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None, client_token: str | None) -> Identifier:
        params: dict[str, Any] = {"RoleName": props["RoleName"],
                                  "AssumeRolePolicyDocument": json.dumps(props["AssumeRolePolicyDocument"])}
        for key in ("Description", "MaxSessionDuration", "Path"):
            if props.get(key) is not None:
                params[key] = props[key]
        if tags:
            params["Tags"] = tag_list(tags)
        ctx.client("iam").create_role(**params)
        return {"RoleName": props["RoleName"]}

    def _found(self, ctx: Ctx, role: dict[str, Any], tags: list[dict[str, str]]) -> Found:
        props = {"RoleName": role["RoleName"], "Arn": role["Arn"], "RoleId": role["RoleId"],
                 "Path": role.get("Path", "/"), "AssumeRolePolicyDocument": _doc(role["AssumeRolePolicyDocument"]),
                 "MaxSessionDuration": role.get("MaxSessionDuration", 3600), "Tags": tag_list(
                     {t["Key"]: t["Value"] for t in tags})}
        if role.get("Description"):
            props["Description"] = role["Description"]
        created = role.get("CreateDate")
        return Found({"RoleName": role["RoleName"]}, props, created.timestamp() if created else None)

    def read(self, ctx: Ctx, identifier: Identifier) -> Found:
        iam = ctx.client("iam")
        role = iam.get_role(RoleName=identifier["RoleName"])["Role"]
        tags = list(paginate(iam, "list_role_tags", "Tags", RoleName=identifier["RoleName"]))
        return self._found(ctx, role, tags)

    def update(self, ctx: Ctx, identifier: Identifier, patch: Props, current: Found) -> None:
        iam = ctx.client("iam")
        name = identifier["RoleName"]
        if "AssumeRolePolicyDocument" in patch:
            iam.update_assume_role_policy(RoleName=name, PolicyDocument=json.dumps(patch["AssumeRolePolicyDocument"]))
        rest = {k: patch[k] for k in ("Description", "MaxSessionDuration") if k in patch}
        if rest:
            params: dict[str, Any] = {"RoleName": name}
            if "Description" in rest:
                params["Description"] = rest["Description"] or ""  # "" clears
            if "MaxSessionDuration" in rest:
                value = rest["MaxSessionDuration"]
                params["MaxSessionDuration"] = value if value is not None else default_of(ctx, "MaxSessionDuration")
            _update_role(iam, params)

    def delete(self, ctx: Ctx, identifier: Identifier) -> None:
        ctx.client("iam").delete_role(RoleName=identifier["RoleName"])

    def tag(self, ctx: Ctx, identifier: Identifier, tags: dict[str, str]) -> None:
        ctx.client("iam").tag_role(RoleName=identifier["RoleName"], Tags=tag_list(tags))

    def untag(self, ctx: Ctx, identifier: Identifier, keys: list[str]) -> None:
        ctx.client("iam").untag_role(RoleName=identifier["RoleName"], TagKeys=keys)

    def list_all(self, ctx: Ctx) -> Iterator[Found]:
        iam = ctx.client("iam")
        for role in paginate(iam, "list_roles", "Roles"):
            if role.get("Path", "/").startswith("/aws-service-role/"):
                continue  # service-linked roles belong to AWS
            tags = list(paginate(iam, "list_role_tags", "Tags", RoleName=role["RoleName"]))
            yield self._found(ctx, role, tags)
