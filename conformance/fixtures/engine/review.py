"""Findings of the engine review of 12-18 (tags, composites, deletes): the
`case` config key selects the variant."""
from buldoz import Config
from buldoz.providers import fake

config = Config()
case = config.get("case") or "tags"

# Always declared: a program declaring nothing does not emit (12 § No explicit emit).
fake.Single("keeper", name="review-keeper", value="k")

if case == "tags":  # user tags from the `tags` config key: "k=v,k2=v2"
    pairs = [p.split("=", 1) for p in (config.get("tags") or "team=core").split(",") if p]
    fake.Tagged("tagged", name="tagged-1", tags=dict(pairs))

if case == "composite":  # a composite whose `team` tag comes from the config
    fake.Composite("comp", name="review-comp", versioning="Enabled", tags={"team": config.get("team") or "core"})

if case == "abort":  # a long-running create next to a quick one
    fake.Slow("slow", name="review-slow")
    fake.Tagged("tagged", name="review-tagged")
