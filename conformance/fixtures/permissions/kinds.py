"""PM-03/04/06/19 (18, M7.2): every action kind between two configs.

stage dev, v=1: the base. ``partial=yes`` adds a composite the test leaves
partial (its versioning step fails) for a resume at v=2; ``auto=yes`` an
autonamed object, ``size`` the tagged object's size (PM-16).
stage dev, v=2: create (tag_on_create and create-then-tag), update of a
composite's step, update of a tagged object's size and tags, replace in both
orders, delete, adopt (an object made out of band), a move within the stack,
a move from stage prod, a release, the resume.
stage prod: the object moving to dev (``v`` ignored).
"""
from buldoz import Adopt, Alias, Config, ResourceOptions
from buldoz.providers import fake

config = Config()
v = config.get("v") or "1"

if config.get("stage") == "prod":
    fake.Tagged("mover", name="pm-mover", size=1)
else:
    fake.Tagged("upd", name="pm-upd", size=int(config.get("size") or (1 if v == "1" else 2)),
                tags={"team": "core", "old": "x"} if v == "1" else {"team": "ops"})
    fake.Composite("comp", name="pm-comp", versioning="Enabled" if v == "1" else "Suspended",
                   encryption={"Algorithm": "AES256"})
    fake.Tagged("cbd", name=f"pm-cbd-{v}")  # create-only Name, provider-assigned identity: create before delete
    fake.Named("dbr", name=f"pm-dbr-{v}", target="t1")  # literal natural key: delete before create
    if config.get("auto") == "yes":  # PM-16: an autonamed Named
        fake.Named("auto", target="t2")
    if config.get("partial") == "yes":
        fake.Composite("partial", name="pm-partial", versioning="Enabled", encryption={"Algorithm": "AES256"})
    if v == "1":
        fake.Opaque("gone", payload="going")
        fake.Tagged("old", name="pm-moved", size=1)
        fake.Tagged("kept", name="pm-kept", size=1, opts=ResourceOptions(retain_on_delete=True))
    else:
        fake.Tagged("fresh", name="pm-fresh", size=1)
        fake.TaggedLate("late", description="created then tagged")
        fake.Named("legacy", name="pm-legacy", target="t", opts=ResourceOptions(import_=Adopt("pm-legacy")))
        fake.Tagged("new", name="pm-moved", size=1, opts=ResourceOptions(aliases=[Alias("old")]))
    if v == "2" or config.get("mover") == "yes":  # from stage prod (``mover=yes``: that move alone, PM-19)
        fake.Tagged("mover", name="pm-mover", size=1, opts=ResourceOptions(aliases=[Alias("mover",
                                                                                      stack="demo-prod")]))
