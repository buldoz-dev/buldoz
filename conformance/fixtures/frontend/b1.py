"""FE-01: the program of 12 § B1, on fake types (autonaming and apply() are 6c)."""
from buldoz import Config, Output, ResourceOptions, export
from buldoz.providers import fake

config = Config()
stage = config.require("stage")

dlq = fake.Tagged("orders-dlq", name=f"{stage}-orders-dlq")

orders = fake.Tagged(
    "orders",
    name=f"{stage}-orders",
    size=5,
    tags={"team": "core"},
    opts=ResourceOptions(protect=stage == "prod"),
)

policy = fake.Named(
    "orders-policy",
    name=f"{stage}-orders-policy",
    policy={"Version": "2012-10-17",
            "Statement": [{"Effect": "Allow", "Action": "queue:Send", "Resource": dlq.arn}]},
    target=Output.concat("https://", orders.endpoint, "/hook"),
)

export("orders_arn", orders.arn)
