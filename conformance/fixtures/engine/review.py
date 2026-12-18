"""Findings of the engine review of 12-18 (tags, composites, deletes): the
`case` config key selects the variant."""
from buldoz import Config
from buldoz.providers import fake

config = Config()
case = config.get("case") or "tags"

if case == "tags":  # user tags from the `tags` config key: "k=v,k2=v2"
    pairs = [p.split("=", 1) for p in (config.get("tags") or "team=core").split(",") if p]
    fake.Tagged("tagged", name="tagged-1", tags=dict(pairs))
