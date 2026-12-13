"""M2 engine scenarios on Floci (docs/plan/m2-aws.md): the real engine — synth,
observe, planner, executor — drives the native AWS provider through the seven
types of conformance/fixtures/aws/network.py."""

from __future__ import annotations

from .conftest import ACCOUNT, botocore_client


def kinds(result) -> dict[str, str]:
    return {a["address"]: a["kind"] for a in result["actions"]}


def test_lifecycle_create_noop_update_destroy(aws_engine):
    created = aws_engine.run()
    assert created["status"] == "finished", created["message"]
    assert kinds(created) == dict.fromkeys(["vpc", "subnet", "web", "https", "jobs", "worker", "data"], "create")
    assert all(o["status"] == "done" for o in created["outcomes"].values())

    assert aws_engine.run()["actions"] == []  # nothing changed: empty plan

    updated = aws_engine.run(case="update")
    assert kinds(updated) == {"vpc": "update", "ssh": "create", "jobs": "update", "worker": "update",
                              "data": "update"}
    assert [a.get("steps") for a in updated["actions"] if a["address"] == "data"] == [["versioning"]]
    assert aws_engine.run(case="update")["actions"] == []

    state = aws_engine.state()
    queue_url = state["jobs"]["observed"]["QueueUrl"]
    attrs = botocore_client("sqs").get_queue_attributes(QueueUrl=queue_url, AttributeNames=["VisibilityTimeout"])
    assert attrs["Attributes"]["VisibilityTimeout"] == "60"
    role = botocore_client("iam").get_role(RoleName=f"worker-{aws_engine.run_id}")["Role"]
    assert role["Description"] == "worker v2"
    assert role["Arn"] == f"arn:aws:iam::{ACCOUNT}:role/worker-{aws_engine.run_id}"

    destroyed = aws_engine.run(case="empty")
    assert set(kinds(destroyed).values()) == {"delete"} and len(destroyed["actions"]) == 8
    assert aws_engine.run(case="empty")["actions"] == []
    assert aws_engine.state() == {}


def test_drift_reverted_and_strict(aws_engine):
    assert aws_engine.run()["status"] == "finished"
    state = aws_engine.state()
    sqs, ec2 = botocore_client("sqs"), botocore_client("ec2")
    queue_url = state["jobs"]["observed"]["QueueUrl"]
    vpc_id = state["vpc"]["observed"]["VpcId"]
    group_id = state["web"]["observed"]["GroupId"]

    sqs.set_queue_attributes(QueueUrl=queue_url, Attributes={"VisibilityTimeout": "99"})  # managed field
    ec2.create_tags(Resources=[vpc_id], Tags=[{"Key": "cost-center", "Value": "42"}])  # foreign tag
    ec2.delete_tags(Resources=[vpc_id], Tags=[{"Key": "buldoz:address"}])  # ownership marker removed
    ec2.authorize_security_group_ingress(GroupId=group_id, IpPermissions=[{  # extra rule, exclusive collection
        "IpProtocol": "tcp", "FromPort": 8080, "ToPort": 8080, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}])

    strict = aws_engine.run(strict=True)
    assert strict["status"] == "strict", strict
    assert strict["summary"]["strict_findings"]

    reverted = aws_engine.run()
    actions = kinds(reverted)
    assert actions.get("jobs") == "revert"
    assert actions.get("vpc") == "revert"  # ownership marker restored
    extra = [a for a in reverted["actions"] if a["kind"] == "delete"]
    assert len(extra) == 1, reverted["actions"]  # the out-of-band rule, nothing else
    assert all(o["status"] == "done" for o in reverted["outcomes"].values()), reverted["outcomes"]

    assert sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["VisibilityTimeout"])[
        "Attributes"]["VisibilityTimeout"] == "30"
    tags = {t["Key"]: t["Value"] for t in ec2.describe_vpcs(VpcIds=[vpc_id])["Vpcs"][0]["Tags"]}
    assert tags["cost-center"] == "42" and tags["buldoz:address"] == "vpc"
    rules = ec2.describe_security_group_rules(Filters=[{"Name": "group-id", "Values": [group_id]}])
    ports = sorted(r.get("FromPort") for r in rules["SecurityGroupRules"] if not r["IsEgress"])
    assert ports == [443]
    assert aws_engine.run()["actions"] == []
    aws_engine.run(case="empty")


def test_deleted_out_of_band_is_recreated(aws_engine):
    assert aws_engine.run()["status"] == "finished"
    queue_url = aws_engine.state()["jobs"]["observed"]["QueueUrl"]
    botocore_client("sqs").delete_queue(QueueUrl=queue_url)
    again = aws_engine.run()
    assert kinds(again) == {"jobs": "create"}
    assert again["outcomes"] and all(o["status"] == "done" for o in again["outcomes"].values())
    assert aws_engine.run()["actions"] == []
    aws_engine.run(case="empty")


def test_ownership_markers_ready_for_rebuild(aws_engine):
    """`state rebuild` (step 13) finds owned objects by their markers: every tagged
    type carries managed-by/stack/address; the tagless rule is its group's child."""
    assert aws_engine.run()["status"] == "finished"
    state = aws_engine.state()
    run = aws_engine.run_id
    ec2, sqs, iam, s3 = (botocore_client(s) for s in ("ec2", "sqs", "iam", "s3"))
    found = {
        "vpc": ec2.describe_vpcs(VpcIds=[state["vpc"]["observed"]["VpcId"]])["Vpcs"][0]["Tags"],
        "subnet": ec2.describe_subnets(SubnetIds=[state["subnet"]["observed"]["SubnetId"]])["Subnets"][0]["Tags"],
        "web": ec2.describe_security_groups(GroupIds=[state["web"]["observed"]["GroupId"]])[
            "SecurityGroups"][0]["Tags"],
        "jobs": [{"Key": k, "Value": v} for k, v in sqs.list_queue_tags(
            QueueUrl=state["jobs"]["observed"]["QueueUrl"])["Tags"].items()],
        "worker": iam.list_role_tags(RoleName=f"worker-{run}")["Tags"],
        "data": s3.get_bucket_tagging(Bucket=f"data-{run}")["TagSet"],
    }
    for address, tag_list in found.items():
        tags = {t["Key"]: t["Value"] for t in tag_list}
        assert tags.get("buldoz:stack") == "net" and tags.get("buldoz:address") == address, (address, tags)
        assert tags.get("buldoz:managed-by"), (address, tags)
    assert state["https"]["observed"]["GroupId"] == state["web"]["observed"]["GroupId"]
    aws_engine.run(case="empty")
