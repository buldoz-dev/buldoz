"""tf-import: a converted program whose objects Terraform created (the
adoption file, not the program, adopts them)."""
from buldoz import Config
from buldoz.providers import fake

config = Config()
size = int(config.get("size") or "3")

for key in ("small", "large"):
    fake.Tagged("sized", key=key, name=f"legacy-{key}", size=size)
fake.Tagged("single", name="legacy-single", size=size)
