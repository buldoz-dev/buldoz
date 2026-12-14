"""CL redaction: a write-only secret from an env: ref (never printed)."""
from buldoz import Config
from buldoz.providers import fake

config = Config()
fake.Secretive("secret", owner="owner-1", password=config.require_secret("db_password"))
