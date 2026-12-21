"""EN-12/13 (step 8c): the `case` config key selects the variant."""
from buldoz import Adopt, Config, ResourceOptions
from buldoz.providers import fake

config = Config()
case = config.get("case") or "base"

fake.Tagged("anchor", name="anchor-1")

if case == "adopt":
    fake.Named("legacy", name="legacy-1", target="t", opts=ResourceOptions(import_=Adopt(
        "legacy-1", if_missing=config.get("if_missing") or "fail", takeover=config.get("takeover") == "yes")))

if case == "shared":  # EN-12: the same program applied from two stores
    fake.Named("shared", name="shared-1", target="t")

if case == "tagged":  # #40: what an adopt changes, and the adopted object's values at plan time
    legacy = fake.Tagged("legacy_t", name="legacy-t", size=int(config.get("size") or "2"),
                         opts=ResourceOptions(import_=Adopt(config.get("legacy_id"))))
    fake.Named("consumer", name="consumer-1", target=legacy.arn)  # read-only: the adopt read's value
    fake.Tagged("follower", name="follower-1", labels=[legacy.endpoint])  # provider-computed: rewritten

if case == "single":  # #40, plain providers: the provider's plan of the adopt's update (its spelling)
    fake.Single("legacy_s", name="legacy-s", value=config.get("value") or "HELLO",
                opts=ResourceOptions(import_=Adopt("legacy-s")))
