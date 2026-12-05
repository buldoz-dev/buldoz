"""EN-06/07/08/11/14: the `case` config key selects the variant of the program."""
from buldoz import Config, ResourceOptions
from buldoz.providers import fake

config = Config()
case = config.get("case") or "base"
size = int(config.get("size") or "1")

# EN-06: removed with its dependent (the IR loses the edges; state keeps them)
if case != "removed":
    parent = fake.Parent("parent", name="parent-1")
    fake.Rule("rule", parent_id=parent.id, port=22, cidr="10.1.0.0/16")
    source = fake.Tagged("source", name="source-1")
    fake.Named("consumer", name="consumer-1", target=source.endpoint)

# EN-07: retain_on_delete, then removed from the program
if case not in ("removed", "released"):
    fake.Tagged("kept", name="kept-1", opts=ResourceOptions(retain_on_delete=True))

# EN-08: user tags; EN-11: additive collection
fake.Tagged("tags", name="tags-1", size=size, tags={"team": "core"})
group = fake.Additive("group", name="group-1")
fake.Member("member", group_id=group.id, member_name="member-1")

# EN-14: renamed within the stack, with an alias
if case in ("base", "removed", "released"):
    fake.Tagged("old-name", name="moving-1", size=3)
else:
    fake.Tagged("new-name", name="moving-1", size=3, opts=ResourceOptions(aliases=["old-name"]))
