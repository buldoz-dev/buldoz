"""WP-13 (tf-aws step 5): a plain provider's own plan at plan time. ``size``
changes an attribute the provider forces a new object for (ForceNew, not in
the registry); ``value`` is spelled the way the provider normalizes it or not
(StateFunc); ``dep`` reads the sized object's endpoint."""
from buldoz import Config
from buldoz.providers import fake

config = Config()

sized = fake.Tagged("sized", name="sized-1", size=int(config.get("size") or "1"))
fake.Single("spelled", name="spelled-1", value=config.get("value") or "Hello")
fake.Single("dep", name="dep-1", value=sized.endpoint)
