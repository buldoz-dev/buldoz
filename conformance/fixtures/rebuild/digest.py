"""RB-07: addresses that a gcp codec digests (upper case, nested `:` keys),
one that stays verbatim; config `drop` removes the digested ones from the IR."""
from buldoz import Config, group
from buldoz.providers import fake

config = Config()
fake.Tagged("plain", name="digest-plain")
if not config.get("drop"):
    with group("region", key="eu-west-3"):
        fake.Tagged("bucket", name="digest-bucket")
    fake.Tagged("Upper", name="digest-upper")
