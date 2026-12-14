"""CL-*: a stack with a resource outside `net` that `net` depends on."""
from buldoz import Config, export, group
from buldoz.providers import fake

config = Config()
v = int(config.get("v") or "1")

base = fake.Tagged("base", size=v)
with group("net"):
    fake.Named("named", name="named-1", target=base.id, policy={"Version": "1", "Allow": [f"read{v}"]})
    fake.Tagged("other", size=v)
export("base_id", base.id)
export("stage", config.get("stage") or "none")
