"""EN-30…34 (step 8b): the `case` config key selects the variant."""
from buldoz import Config, CustomTimeouts, ResourceOptions
from buldoz.providers import fake

config = Config()
case = config.get("case") or "base"
size = int(config.get("size") or "1")

fake.Tagged("indep", name="indep-1", size=size)

if case in ("base", "changed"):
    parent = fake.Parent("parent", name="parent-e")
    fake.Rule("rule", parent_id=parent.id, port=80, cidr="10.2.0.0/16")
    fake.Named("nk", name="nk-1", target="t1" if case == "base" else "t2")
    fake.Opaque("op", payload="p")

if case in ("parent", "rule-only"):  # EN-32 counter-case: the parent comes from an earlier run
    parent = fake.Parent("parent", name="parent-e")
    if case == "rule-only":
        fake.Rule("rule", parent_id=parent.id, port=80, cidr="10.2.0.0/16")

if case == "many":
    for i in range(int(config.get("count") or "12")):
        fake.Tagged("many", key=str(i), name=f"many-{i}")

if case == "late":  # step 10 carry-over: a create whose every attempt failed retryably
    fake.TaggedLate("late", description="late-1")

if case == "slow-create":  # EN-46: a create outliving its deadline (`create_timeout`, a Go duration)
    fake.Named("nk", name="nk-1", target="t1",
               opts=ResourceOptions(custom_timeouts=CustomTimeouts(create=config.get("create_timeout") or "1s")))
