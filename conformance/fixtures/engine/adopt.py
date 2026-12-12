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
