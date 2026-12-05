"""FE-17: ResourceOptions -> IR, one row of 12 § A6 per resource."""
from buldoz import Alias, CustomTimeouts, ResourceOptions
from buldoz.providers import fake

paris = fake.Provider("paris", region="eu-west-3", allowed_account_ids=["000000000001"],
                      default_tags={"tags": {"stage": "dev", "team": "infra"}})
P = dict(provider=paris)
base = fake.Tagged("base", name="base", opts=ResourceOptions(**P))
fake.Tagged("protect", name="protect", opts=ResourceOptions(protect=True, **P))
fake.Tagged("retain", name="retain", opts=ResourceOptions(retain_on_delete=True, **P))
fake.Tagged("ignore", name="ignore", opts=ResourceOptions(ignore_changes=["size", "tags.0.value"], **P))
fake.Tagged("roc", name="roc", opts=ResourceOptions(replace_on_changes=["name"], **P))
fake.Tagged("trigger", name="trigger", opts=ResourceOptions(replacement_trigger=base.arn, **P))
fake.Tagged("dbr", name="dbr", opts=ResourceOptions(delete_before_replace=True, **P))
fake.Tagged("deps", name="deps", opts=ResourceOptions(depends_on=[base], **P))
fake.Tagged("timeouts", name="timeouts",
            opts=ResourceOptions(custom_timeouts=CustomTimeouts(create="30m", delete="1h"), **P))
fake.Tagged("aliased", name="aliased",
            opts=ResourceOptions(aliases=[Alias(name="old"), Alias(name="aliased", stack="legacy"), "raw/addr"], **P))
fake.Composite("imported", name="imported-bucket", opts=ResourceOptions(import_="imported-bucket", **P))
fake.Tagged("secretout", name="secretout", opts=ResourceOptions(additional_secret_outputs=["endpoint"], **P))
fake.Tagged("tagged", name="tagged", tags={"team": "app"}, opts=ResourceOptions(**P))
fake.Tagged("keyed", key="eu-west-3a", name="keyed", opts=ResourceOptions(**P))
