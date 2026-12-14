"""AWS smoke program: one SQS queue. `case`: base | update | empty."""
from buldoz import Config
from buldoz.providers import aws

config = Config()
case = config.get("case") or "base"
run = config.require("run")
aws_config = Config("aws")
aws.Provider("default", region=aws_config.require("region"), account=aws_config.require("account"))

if case != "empty":
    aws.sqs.Queue("jobs", queue_name=f"smoke-{run}", visibility_timeout=60 if case == "update" else 30)
