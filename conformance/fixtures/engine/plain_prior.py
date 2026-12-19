"""WP-14 (tf-aws step 6): ``late``, a listed type whose ``description`` the
provider spells its way (the test's ``state_func`` quirk)."""
from buldoz import Config
from buldoz.providers import fake

config = Config()

fake.TaggedLate("late", description=config.get("description") or "Spelled")
