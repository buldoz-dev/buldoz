"""Executor paths of step 8a: replace (CBD and DBR), composite step update,
record (converged outside)."""
from buldoz import Config
from buldoz.providers import fake

config = Config()
v = config.get("v") or "1"

fake.Tagged("cbd", name=f"cbd-{v}")  # create-only Name, provider-assigned identity → CBD
fake.Named("dbr", name=f"dbr-{v}", target="t1")  # literal natural key → DBR
fake.Composite("comp", name="comp-1", versioning="Enabled" if v == "1" else "Suspended",
               encryption={"Algorithm": "AES256"})
fake.Tagged("rec", name="rec-1", size=int(config.get("size") or "1"))
