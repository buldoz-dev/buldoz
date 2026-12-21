"""#40: `bdz plan` shows what an adopt changes; the adopted object's values are known at plan."""
from buldoz import Adopt, Config, ResourceOptions, export
from buldoz.providers import fake

config = Config()

legacy = fake.Tagged("legacy", name="legacy-t", size=int(config.get("size") or "2"),
                     opts=ResourceOptions(import_=Adopt(config.get("legacy_id"))))
export("legacy_arn", legacy.arn)
