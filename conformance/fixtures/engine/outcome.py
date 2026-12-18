"""Creates whose outcome is uncertain, and what follows a create (review of
12-18): the `case` config key selects the variant."""
from buldoz import Config, CustomTimeouts, ResourceOptions
from buldoz.providers import fake

config = Config()
case = config.get("case") or "cbd"

if case == "cbd":  # a create-before-destroy replace of a created-then-tagged type (`trig` changes it)
    fake.TaggedLate("late", description="late-1",
                    opts=ResourceOptions(replacement_trigger=config.get("trig") or "a"))

if case == "sink":  # a generated secret written to a sink
    fake.Secretive("res", owner="owner-1", password=config.require_secret("db_password"),
                   sinks={"secret": "ssm:fake.default@/outcome/secret"})

if case == "slow":  # a long-running create (`create_timeout`, a Go duration; `capacity`: an update)
    capacity = config.get("capacity")
    fake.Slow("slow", name="slow-x", **({"capacity": int(capacity)} if capacity else {}),
              opts=ResourceOptions(custom_timeouts=CustomTimeouts(create=config.get("create_timeout") or "30s")))

if case == "opaque":  # a client-token type without markers (state_only)
    fake.Opaque("opaque", payload="p-1")

if case == "tagged":  # a client-token type
    fake.Tagged("tagged", name="tagged-1")

if case == "parent":  # a tag-on-create type without client token
    fake.Parent("parent", name="parent-1")
