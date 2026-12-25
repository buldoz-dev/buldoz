"""EN-58: a composite of a type whose reads lag (registry ``observe.lag``, set
by the test's project overlay): ``v=2`` changes two of its steps, ``encryption``
and then ``config`` (registry order), as an S3 bucket's lifecycle and cors."""
from buldoz import Config
from buldoz.providers import fake

config = Config()
v = config.get("v") or "1"
fake.Composite("lagcomp", name="lagcomp-1", encryption={"algorithm": "AES256" if v == "1" else "KMS"},
               public_access_block_configuration={"block_public_acls": v == "1"})
