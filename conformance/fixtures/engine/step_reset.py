"""Composite step reset (02 § Composite, 03 § Three-way diff): Encryption's
step declares a reset call; removing it from the program resets it."""
from buldoz import Config
from buldoz.providers import fake

config = Config()
props = {"encryption": {"Algorithm": "AES256"}} if config.get("encryption") != "off" else {}
fake.Composite("comp", name="reset-1", versioning="Enabled", **props)
