"""EC2 networking: VPC, Subnet, SecurityGroup, SecurityGroupIngress.

VPC/Subnet/SecurityGroup: provider-assigned ids, tags on create
(``TagSpecifications``), server-side tag filters for ``by_owner``, tags changed
with ``CreateTags``/``DeleteTags`` (``tag_api: separate``). These EC2 create calls
take no ``ClientToken``: a create lost between the call and the state row is
found again through its ownership tags (``idempotency: natural_key``/tags,
03 § recover).

SecurityGroupIngress: tagless in the registry (``parent_exclusive``): one rule
of its group's exclusive ``ingress`` collection, found by ``children_of``.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from ..errors import cloud_error
from .base import Ctx, Driver, Found, Identifier, Props, default_of, paginate, tag_list


def _tags(item: dict[str, Any]) -> list[dict[str, str]]:
    return tag_list({t["Key"]: t["Value"] for t in item.get("Tags") or []})


def _tag_spec(resource_type: str, tags: dict[str, str] | None) -> list[dict[str, Any]]:
    return [{"ResourceType": resource_type, "Tags": tag_list(tags)}] if tags else []


def _filters(tags: dict[str, str]) -> list[dict[str, Any]]:
    return [{"Name": f"tag:{k}", "Values": [v]} for k, v in sorted(tags.items())]


class _Tagged(Driver):
    """EC2 types with ``CreateTags``/``DeleteTags`` and an ``<id>`` primary."""

    service = "ec2"
    id_key = ""

    def tag(self, ctx: Ctx, identifier: Identifier, tags: dict[str, str]) -> None:
        ctx.client("ec2").create_tags(Resources=[identifier[self.id_key]], Tags=tag_list(tags))

    def untag(self, ctx: Ctx, identifier: Identifier, keys: list[str]) -> None:
        ctx.client("ec2").delete_tags(Resources=[identifier[self.id_key]], Tags=[{"Key": k} for k in keys])

    # Subclasses: describe(ctx, ids=None, filters=None) -> list[Found]
    def describe(self, ctx: Ctx, ids: list[str] | None = None,
                 filters: list[dict[str, Any]] | None = None) -> list[Found]:
        raise NotImplementedError

    def read(self, ctx: Ctx, identifier: Identifier) -> Found:
        found = self.describe(ctx, ids=[identifier[self.id_key]])
        if not found:  # some EC2 describes return an empty list rather than <Thing>.NotFound
            raise cloud_error("NotFound", f"{self.type_name}.NotFound", f"{identifier} not found")
        return found[0]

    def read_many(self, ctx: Ctx, identifiers: list[Identifier]) -> tuple[list[Found], list[Identifier]]:
        # One describe with a filter on the ids: absent ids simply don't come back
        # (a VpcIds=[...] list fails as a whole when one id is missing).
        if not identifiers:
            return [], []
        wanted = [i[self.id_key] for i in identifiers]
        found = self.describe(ctx, filters=[{"Name": self.id_filter, "Values": wanted}])
        seen = {f.identifier[self.id_key] for f in found}
        return found, [i for i in identifiers if i[self.id_key] not in seen]

    id_filter = ""

    def list_all(self, ctx: Ctx) -> Iterator[Found]:
        yield from self.describe(ctx)

    def list_tagged(self, ctx: Ctx, tags: dict[str, str]) -> Iterator[Found]:
        yield from self.describe(ctx, filters=_filters(tags))  # observe.tag_filter: server


class Vpc(_Tagged):
    type_name = "aws:AWS::EC2::VPC"
    id_key = "VpcId"
    id_filter = "vpc-id"

    def create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None, client_token: str | None) -> Identifier:
        ec2 = ctx.client("ec2")
        params: dict[str, Any] = {"CidrBlock": props["CidrBlock"],
                                  "TagSpecifications": _tag_spec("vpc", tags)}
        if props.get("InstanceTenancy"):
            params["InstanceTenancy"] = props["InstanceTenancy"]
        vpc_id = ec2.create_vpc(**params)["Vpc"]["VpcId"]
        # DNS attributes are set after create, inside the same Apply (one attribute per call).
        for key in ("EnableDnsSupport", "EnableDnsHostnames"):
            if props.get(key) is not None and props[key] != default_of(ctx, key):
                ec2.modify_vpc_attribute(VpcId=vpc_id, **{key: {"Value": bool(props[key])}})
        return {"VpcId": vpc_id}

    def describe(self, ctx: Ctx, ids: list[str] | None = None,
                 filters: list[dict[str, Any]] | None = None) -> list[Found]:
        ec2 = ctx.client("ec2")
        params: dict[str, Any] = {}
        if ids:
            params["VpcIds"] = ids
        if filters:
            params["Filters"] = filters
        out = []
        for vpc in paginate(ec2, "describe_vpcs", "Vpcs", **params):
            if vpc.get("IsDefault"):
                continue  # the default VPC is never ours
            vpc_id = vpc["VpcId"]
            attrs = {}
            for key, attr in (("EnableDnsSupport", "enableDnsSupport"), ("EnableDnsHostnames", "enableDnsHostnames")):
                attrs[key] = ec2.describe_vpc_attribute(VpcId=vpc_id, Attribute=attr)[key]["Value"]
            props = {"VpcId": vpc_id, "CidrBlock": vpc["CidrBlock"],
                     "InstanceTenancy": vpc.get("InstanceTenancy", "default"), **attrs, "Tags": _tags(vpc)}
            out.append(Found({"VpcId": vpc_id}, props))
        return out

    def update(self, ctx: Ctx, identifier: Identifier, patch: Props, current: Found) -> None:
        ec2 = ctx.client("ec2")
        for key, value in patch.items():
            value = value if value is not None else default_of(ctx, key)
            ec2.modify_vpc_attribute(VpcId=identifier["VpcId"], **{key: {"Value": bool(value)}})

    def delete(self, ctx: Ctx, identifier: Identifier) -> None:
        ctx.client("ec2").delete_vpc(VpcId=identifier["VpcId"])


class Subnet(_Tagged):
    type_name = "aws:AWS::EC2::Subnet"
    id_key = "SubnetId"
    id_filter = "subnet-id"

    def create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None, client_token: str | None) -> Identifier:
        ec2 = ctx.client("ec2")
        params: dict[str, Any] = {"VpcId": props["VpcId"], "CidrBlock": props["CidrBlock"],
                                  "TagSpecifications": _tag_spec("subnet", tags)}
        if props.get("AvailabilityZone"):
            params["AvailabilityZone"] = props["AvailabilityZone"]
        subnet_id = ec2.create_subnet(**params)["Subnet"]["SubnetId"]
        if props.get("MapPublicIpOnLaunch"):
            ec2.modify_subnet_attribute(SubnetId=subnet_id, MapPublicIpOnLaunch={"Value": True})
        return {"SubnetId": subnet_id}

    def describe(self, ctx: Ctx, ids: list[str] | None = None,
                 filters: list[dict[str, Any]] | None = None) -> list[Found]:
        params: dict[str, Any] = {}
        if ids:
            params["SubnetIds"] = ids
        if filters:
            params["Filters"] = filters
        out = []
        for sn in paginate(ctx.client("ec2"), "describe_subnets", "Subnets", **params):
            if sn.get("DefaultForAz"):
                continue
            props = {"SubnetId": sn["SubnetId"], "VpcId": sn["VpcId"], "CidrBlock": sn["CidrBlock"],
                     "AvailabilityZone": sn["AvailabilityZone"],
                     "MapPublicIpOnLaunch": bool(sn.get("MapPublicIpOnLaunch")), "Tags": _tags(sn)}
            out.append(Found({"SubnetId": sn["SubnetId"]}, props))
        return out

    def update(self, ctx: Ctx, identifier: Identifier, patch: Props, current: Found) -> None:
        for key, value in patch.items():  # only MapPublicIpOnLaunch is updatable
            value = value if value is not None else default_of(ctx, key)
            ctx.client("ec2").modify_subnet_attribute(SubnetId=identifier["SubnetId"], **{key: {"Value": bool(value)}})

    def delete(self, ctx: Ctx, identifier: Identifier) -> None:
        ctx.client("ec2").delete_subnet(SubnetId=identifier["SubnetId"])


class SecurityGroup(_Tagged):
    type_name = "aws:AWS::EC2::SecurityGroup"
    id_key = "Id"
    id_filter = "group-id"

    def create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None, client_token: str | None) -> Identifier:
        params: dict[str, Any] = {"GroupName": props["GroupName"], "Description": props["GroupDescription"],
                                  "TagSpecifications": _tag_spec("security-group", tags)}
        if props.get("VpcId"):
            params["VpcId"] = props["VpcId"]
        group_id = ctx.client("ec2").create_security_group(**params)["GroupId"]
        return {"Id": group_id}

    def describe(self, ctx: Ctx, ids: list[str] | None = None,
                 filters: list[dict[str, Any]] | None = None) -> list[Found]:
        params: dict[str, Any] = {}
        if ids:
            params["GroupIds"] = ids
        if filters:
            params["Filters"] = filters
        out = []
        for sg in paginate(ctx.client("ec2"), "describe_security_groups", "SecurityGroups", **params):
            if sg.get("GroupName") == "default":
                continue  # every VPC's default group is AWS's
            props = {"Id": sg["GroupId"], "GroupId": sg["GroupId"], "GroupName": sg["GroupName"],
                     "GroupDescription": sg.get("Description", ""), "Tags": _tags(sg)}
            if sg.get("VpcId"):
                props["VpcId"] = sg["VpcId"]
            out.append(Found({"Id": sg["GroupId"]}, props))
        return out

    def tag(self, ctx: Ctx, identifier: Identifier, tags: dict[str, str]) -> None:
        ctx.client("ec2").create_tags(Resources=[identifier["Id"]], Tags=tag_list(tags))

    def untag(self, ctx: Ctx, identifier: Identifier, keys: list[str]) -> None:
        ctx.client("ec2").delete_tags(Resources=[identifier["Id"]], Tags=[{"Key": k} for k in keys])

    def delete(self, ctx: Ctx, identifier: Identifier) -> None:
        ctx.client("ec2").delete_security_group(GroupId=identifier["Id"])


# --------------------------------------------------------------------------- ingress rules

_PERM_KEYS = ("IpProtocol", "FromPort", "ToPort", "CidrIp", "CidrIpv6", "SourceSecurityGroupId",
              "SourcePrefixListId")


def _permission(props: Props) -> dict[str, Any]:
    """CloudFormation SecurityGroupIngress → one EC2 IpPermission."""
    perm: dict[str, Any] = {"IpProtocol": str(props["IpProtocol"])}
    if props.get("FromPort") is not None:
        perm["FromPort"] = int(props["FromPort"])
    if props.get("ToPort") is not None:
        perm["ToPort"] = int(props["ToPort"])
    desc = {"Description": props["Description"]} if props.get("Description") else {}
    if props.get("CidrIp"):
        perm["IpRanges"] = [{"CidrIp": props["CidrIp"], **desc}]
    if props.get("CidrIpv6"):
        perm["Ipv6Ranges"] = [{"CidrIpv6": props["CidrIpv6"], **desc}]
    if props.get("SourceSecurityGroupId"):
        perm["UserIdGroupPairs"] = [{"GroupId": props["SourceSecurityGroupId"], **desc}]
    if props.get("SourcePrefixListId"):
        perm["PrefixListIds"] = [{"PrefixListId": props["SourcePrefixListId"], **desc}]
    return perm


def _rule_props(rule: dict[str, Any]) -> Props:
    """EC2 SecurityGroupRule → CloudFormation SecurityGroupIngress properties."""
    props: Props = {"Id": rule["SecurityGroupRuleId"], "GroupId": rule["GroupId"], "IpProtocol": rule["IpProtocol"]}
    if rule["IpProtocol"] != "-1":  # all-traffic rules carry ports -1/-1: CloudFormation omits them
        for key in ("FromPort", "ToPort"):
            if key in rule:
                props[key] = rule[key]
    for src, dst in (("CidrIpv4", "CidrIp"), ("CidrIpv6", "CidrIpv6"), ("PrefixListId", "SourcePrefixListId")):
        if rule.get(src):
            props[dst] = rule[src]
    if (rule.get("ReferencedGroupInfo") or {}).get("GroupId"):
        props["SourceSecurityGroupId"] = rule["ReferencedGroupInfo"]["GroupId"]
    if rule.get("Description"):
        props["Description"] = rule["Description"]
    return props


class SecurityGroupIngress(Driver):
    type_name = "aws:AWS::EC2::SecurityGroupIngress"
    service = "ec2"

    def create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None, client_token: str | None) -> Identifier:
        out = ctx.client("ec2").authorize_security_group_ingress(GroupId=props["GroupId"],
                                                                 IpPermissions=[_permission(props)])
        rules = out.get("SecurityGroupRules") or []
        if len(rules) != 1:
            raise cloud_error("Fatal", "UnexpectedRules", f"authorize returned {len(rules)} rules, expected 1")
        return {"Id": rules[0]["SecurityGroupRuleId"]}

    def _rules(self, ctx: Ctx, **params: Any) -> list[Found]:
        out = []
        for rule in paginate(ctx.client("ec2"), "describe_security_group_rules", "SecurityGroupRules", **params):
            if rule.get("IsEgress"):
                continue
            out.append(Found({"Id": rule["SecurityGroupRuleId"]}, _rule_props(rule)))
        return out

    def read(self, ctx: Ctx, identifier: Identifier) -> Found:
        found = self._rules(ctx, SecurityGroupRuleIds=[identifier["Id"]])
        if not found:
            raise cloud_error("NotFound", "InvalidSecurityGroupRuleId.NotFound", f"{identifier} not found")
        return found[0]

    def read_many(self, ctx: Ctx, identifiers: list[Identifier]) -> tuple[list[Found], list[Identifier]]:
        if not identifiers:
            return [], []
        found = self._rules(ctx, Filters=[{"Name": "security-group-rule-id", "Values": [i["Id"] for i in identifiers]}])
        seen = {f.identifier["Id"] for f in found}
        return found, [i for i in identifiers if i["Id"] not in seen]

    def children(self, ctx: Ctx, parent_id: str) -> Iterator[Found]:
        yield from self._rules(ctx, Filters=[{"Name": "group-id", "Values": [parent_id]}])

    def list_all(self, ctx: Ctx) -> Iterator[Found]:
        yield from self._rules(ctx)

    def update(self, ctx: Ctx, identifier: Identifier, patch: Props, current: Found) -> None:
        # Only Description changes in place; every other field is create-only.
        props = {**current.properties, **{k: v for k, v in patch.items()}}
        rule: dict[str, Any] = {k: props[k] for k in ("IpProtocol", "FromPort", "ToPort") if props.get(k) is not None}
        for src, dst in (("CidrIp", "CidrIpv4"), ("CidrIpv6", "CidrIpv6"), ("SourcePrefixListId", "PrefixListId")):
            if props.get(src):
                rule[dst] = props[src]
        if props.get("SourceSecurityGroupId"):
            rule["ReferencedGroupId"] = props["SourceSecurityGroupId"]
        rule["Description"] = props.get("Description") or ""
        ctx.client("ec2").modify_security_group_rules(
            GroupId=current.properties["GroupId"],
            SecurityGroupRules=[{"SecurityGroupRuleId": identifier["Id"], "SecurityGroupRule": rule}])

    def delete(self, ctx: Ctx, identifier: Identifier) -> None:
        current = self.read(ctx, identifier)
        ctx.client("ec2").revoke_security_group_ingress(GroupId=current.properties["GroupId"],
                                                        SecurityGroupRuleIds=[identifier["Id"]])
