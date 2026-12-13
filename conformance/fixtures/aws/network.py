"""M2 (docs/plan/m2-aws.md): the seven AWS types of the slice in one program.
The `case` config key selects the variant: base | update | empty. Names carry
the `run` config key so runs against one shared Floci never collide."""
from buldoz import Config
from buldoz.providers import aws

config = Config()
case = config.get("case") or "base"
run = config.require("run")
# Declared explicitly (same as the implicit default from aws:region/aws:account) so the
# backend stays in the IR when `empty` declares no resource: the engine then deletes them.
aws_config = Config("aws")
aws.Provider("default", region=aws_config.require("region"), account=aws_config.require("account"))

if case != "empty":
    vpc = aws.ec2.VPC("vpc", cidr_block="10.42.0.0/16", enable_dns_hostnames=(case == "update"),
                      tags={"team": "net"})
    aws.ec2.Subnet("subnet", vpc_id=vpc.vpc_id, cidr_block="10.42.1.0/24")
    sg = aws.ec2.SecurityGroup("web", group_name=f"web-{run}", group_description="web tier", vpc_id=vpc.vpc_id)
    aws.ec2.SecurityGroupIngress("https", group_id=sg.group_id, ip_protocol="tcp", from_port=443, to_port=443,
                                 cidr_ip="10.0.0.0/8")
    if case == "update":
        aws.ec2.SecurityGroupIngress("ssh", group_id=sg.group_id, ip_protocol="tcp", from_port=22, to_port=22,
                                     cidr_ip="10.1.0.0/16")
    aws.sqs.Queue("jobs", queue_name=f"jobs-{run}", visibility_timeout=60 if case == "update" else 30)
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                                                      "Principal": {"Service": "lambda.amazonaws.com"}}]}
    aws.iam.Role("worker", role_name=f"worker-{run}", assume_role_policy_document=trust,
                 description="worker v2" if case == "update" else "worker")
    versioning = {"versioning_configuration": {"status": "Enabled"}} if case == "update" else {}
    aws.s3.Bucket("data", bucket_name=f"data-{run}", **versioning)
