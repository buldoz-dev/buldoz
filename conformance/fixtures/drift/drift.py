"""EN-40…42, DR-01…07: config keys `n` (bulk Tagged count), `size`, `value`."""
from buldoz import Config, ResourceOptions
from buldoz.providers import fake

config = Config()
n = int(config.get("n") or "1")

for i in range(n):  # EN-40: one owner list whatever n
    fake.Tagged("bulk", key=str(i), name=f"bulk-{i}", size=1)
fake.Tagged("app", name="app-1", size=int(config.get("size") or "1"), tags={"team": "core"})
fake.Tagged("ignored", name="ignored-1", size=1, opts=ResourceOptions(ignore_changes=["size"]))
fake.Single("single", name="single-1", value=config.get("value") or "v1")  # no bulk observe
fake.Opaque("opaque", payload="p1")  # no owner selector (state_only)
parent = fake.Parent("parent", name="parent-1")
fake.Rule("rule", parent_id=parent.id, port=22, cidr="10.1.0.0/16")  # exclusive collection
fake.Secretive("secret", owner="owner-1", password=config.require_secret("db_password"))  # write-only
