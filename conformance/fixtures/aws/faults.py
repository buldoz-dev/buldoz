"""M3 (docs/plan/m3-cloudcontrol-faults.md): one resource at a time, so each
fault scenario acts on the resource under test. Config keys:

- `what`: queue | vpc | role | bucket | none (default queue)
- `api`: native | cloudcontrol (default native): the backend's create/delete API
- `run`: suffix of every name (runs share one Floci)
"""
from buldoz import Config
from buldoz.providers import aws

config = Config()
run = config.require("run")
what = config.get("what") or "queue"
api = config.get("api") or "native"
aws_config = Config("aws")
extra = {"api": {"*": "cloudcontrol"}} if api == "cloudcontrol" else {}
aws.Provider("default", region=aws_config.require("region"), account=aws_config.require("account"), **extra)

if what == "queue":
    aws.sqs.Queue("jobs", queue_name=f"jobs-{run}", visibility_timeout=int(config.get("visibility") or 30))
elif what == "vpc":
    aws.ec2.VPC("vpc", cidr_block="10.43.0.0/16", tags={"team": "faults"})
elif what == "role":
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                                                      "Principal": {"Service": "lambda.amazonaws.com"}}]}
    aws.iam.Role("worker", role_name=f"worker-{run}", assume_role_policy_document=trust)
elif what == "bucket":
    aws.s3.Bucket("data", bucket_name=f"data-{run}")
