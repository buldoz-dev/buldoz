"""EN-15/16: nested addresses with `:` keys, an address over 63 characters,
an address with upper case (verbatim on aws/azure, digest on gcp)."""
from buldoz import Config, group
from buldoz.providers import fake

size = int(Config().get("size") or "1")

with group("region", key="eu-west-3"):
    with group("tier", key="web"):
        fake.Tagged("bucket", name="codec-bucket", size=size)
fake.Tagged("a-very-long-resource-name-that-goes-well-over-sixty-three-characters", name="codec-long")
fake.Tagged("Upper", name="codec-upper")
fake.Tagged("plain", name="codec-plain")
