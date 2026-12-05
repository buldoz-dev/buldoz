"""FE-19: components, nested components, group(), providers propagation."""
from buldoz import ComponentResource, Config, ResourceOptions, group
from buldoz.providers import fake

case = Config().get("case") or "ok"


class Network(ComponentResource):
    def __init__(self, name, opts=None):
        super().__init__("acme:index:Network", name, None, opts)
        self.vpc = fake.Tagged(f"{name}-vpc", name=f"{name}-vpc", opts=ResourceOptions(parent=self))
        self.inner = Subnets("subnets", opts=ResourceOptions(parent=self))
        self.register_outputs({"vpc_id": self.vpc.id})


class Subnets(ComponentResource):
    def __init__(self, name, opts=None):
        super().__init__("acme:index:Subnets", name, None, opts)
        fake.Tagged("a", name="subnet-a", opts=ResourceOptions(parent=self))


second = fake.Provider("second", region="us-east-1", account="000000000002")
Network("prod")
Network("dr", opts=ResourceOptions(providers=[second]))
with group("region", key="eu"):
    fake.Tagged("bucket", name="eu-bucket")
    with group("inner"):
        fake.Tagged("deep", name="deep-one")

if case == "duplicate":
    Network("prod")
