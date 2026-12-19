"""PM-02: v=1 a composite and an opaque object; v=2 the composite's
versioning changes, the opaque object goes, a tagged object comes."""
from buldoz import Config
from buldoz.providers import fake

config = Config()
v = config.get("v") or "1"

fake.Composite("comp", name="pm-bucket", versioning="Enabled" if v == "1" else "Suspended",
               encryption={"Algorithm": "AES256"})
if v == "1":
    fake.Opaque("opaque", payload="opaque payload")
else:
    fake.Tagged("tagged", size=1)
