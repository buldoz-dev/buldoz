"""Regression programs of the simulation's findings (docs/plan/simulation.md
§ Findings): the `case` config key selects the variant, `v` a value that
changes from one apply to the next."""
from buldoz import Config, ResourceOptions
from buldoz.providers import fake

config = Config()
case = config.get("case") or "tagged"
v = int(config.get("v") or "1")

# Always declared: a program declaring nothing does not emit (12 § No explicit emit).
fake.Single("keeper", name="sf-keeper", value="k")

if case == "tagged":  # F3: an update whose answer is lost
    fake.Tagged("tagged", name="sf-tagged", size=v)

if case == "move":  # F3: a move (tags-only update) whose tag call fails once; F11: of an object deleted outside
    if v == 1:
        fake.Tagged("res", name="sf-mover", size=1)
    else:
        fake.Tagged("moved", name="sf-mover", size=1, opts=ResourceOptions(aliases=["res"]))

if case == "composite":  # F4: a create-then-tag composite whose create answer is lost; F8: its tags (`v`)
    fake.Composite("comp", name="sf-comp", versioning="Enabled", encryption={"Algorithm": "AES256"},
                   tags={"team": "core"} if v == 1 else {"env": "prod"})

if case == "sink":  # F9: a generated secret with a sink, the create answer lost once
    fake.Secretive("secret", owner="sf-owner", password=config.require_secret("db_password"),
                   sinks={"secret": "ssm:fake.default@/sim-findings/secret"})

if case == "autonamed":  # F10: an autonamed natural-key type replaced after a recreate
    fake.Named("named", target=config.get("target") or "t1")

if case == "retained":  # F12: a retained object deleted outside, then removed from the program
    if v == 1:
        fake.Tagged("kept", name="sf-kept", size=1, opts=ResourceOptions(retain_on_delete=True))

if case == "single":  # F15: a type without a list API (cached observations), an update whose answer is lost
    fake.Single("single", name="sf-single", value=f"v{v}")
