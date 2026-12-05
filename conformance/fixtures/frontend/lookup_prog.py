"""FE-12: a lock-backed lookup through the API; lock_hash filled automatically."""
from buldoz import lookup
from buldoz.providers import fake

cfg = lookup("fake.get_config", {"env": "dev"})
fake.Tagged("sized", name="sized", size=cfg["size"])
