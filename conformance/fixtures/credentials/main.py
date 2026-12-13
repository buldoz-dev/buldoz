"""CR-* (step 12): a program that needs every provider phase.

- resolve: an inventory read of unowned `fake:Tagged` objects tagged
  `legacy=yes` (06 `inventory`), feeding `a`'s labels;
- secrets: `db_password` is a store ref served by the fake provider
  (`ssm:fake.default@/app/db`), sent as `s`'s write-only password;
- observe / apply: the resources themselves.

Config keys: `size` (a), `rev` (a tag of s)."""
from buldoz import Config, inventory
from buldoz.providers import fake

config = Config()
legacy = inventory("fake:Tagged", {"tags": {"legacy": "yes"}})
fake.Tagged("a", name="cr-a", size=int(config.get("size") or "1"),
            labels=sorted(item["properties"]["Name"] for item in legacy))
fake.Secretive("s", owner="owner-1", password=config.require_secret("db_password"),
               tags={"rev": config.get("rev") or "1"})
