"""EN-01: one resource of each fake type, wired by references."""
from buldoz import Config
from buldoz.providers import fake

config = Config()

tagged = fake.Tagged("tagged", size=2, tags={"team": "core"})
fake.TaggedLate("late", description="created then tagged")
fake.Named("named", target=tagged.endpoint, policy={"Version": "1", "Allow": ["read"]})
fake.Composite("comp", name="comp-bucket", versioning="Enabled", encryption={"Algorithm": "AES256"},
               tags={"team": "core"})
parent = fake.Parent("parent", name="parent-1")
fake.Rule("rule", parent_id=parent.id, port=443, cidr="10.0.0.0/8")
group = fake.Additive("group", name="group-1")
fake.Member("member", group_id=group.id, member_name="member-1")
fake.Opaque("opaque", payload="opaque payload")
fake.Slow("slow", name="slow-1", capacity=2)
fake.Single("single", name="single-1", value="v1")
fake.Secretive("secret", owner="owner-1", password=config.require_secret("db_password"))
