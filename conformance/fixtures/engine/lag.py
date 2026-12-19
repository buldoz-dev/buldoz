"""EN-57: one resource of a type whose reads may lag behind its writes
(registry ``observe.lag``, set by the test's project overlay)."""
from buldoz import Config
from buldoz.providers import fake

config = Config()
labels = config.get("labels")
fake.Tagged("lagging", name="lag-1", size=int(config.get("size") or "1"),
            labels=labels.split(",") if labels else None)
