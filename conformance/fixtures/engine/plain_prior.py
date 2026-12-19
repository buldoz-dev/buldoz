"""WP-14/WP-15 (tf-aws step 6): what a plain provider keeps in its own state.
``late``: a listed type (``description`` spelled the provider's way or not,
or held by its state only, per the test's quirks); ``kept``: a type read by
identifier (``value`` held by the provider's state only, ``team`` a tag);
``single``: ``no`` leaves ``kept`` out (it is not discoverable: rebuild)."""
from buldoz import Config
from buldoz.providers import fake

config = Config()

fake.TaggedLate("late", description=config.get("description") or "Spelled")
if config.get("single") != "no":
    fake.Single("kept", name="kept-1", value=config.get("value") or "Keep",
                tags={"team": config.get("team") or "core"})
