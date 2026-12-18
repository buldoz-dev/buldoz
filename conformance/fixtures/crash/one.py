"""Crash tests (EN-20…29, PL-11): one resource whose kind, presence and
version come from the config, so each test drives create / update / delete /
replace of exactly one object.

- ``kind``: none | tagged | named | opaque | late | slow | composite |
  secretive | named_auto (Named with an autoname) | pair (a source and its
  mover, X1–X6) | family (EN-23)
- ``present``: "0" removes the resource (delete)
- ``v``: version of the updatable property (update)
- ``rename``: version of the create-only property (replace)
- ``dbr``: "1" → delete_before_replace
- ``sink``: "1" → the generated secret of `secretive` goes to a sink
- ``moved``: "1" → `pair` renames its resource with an alias (move)

``family`` (EN-23): a composite, a resource depending on it and an
independent one.
"""
from buldoz import Config, ResourceOptions
from buldoz.providers import fake

config = Config()
kind = config.get("kind") or "tagged"
present = (config.get("present") or "1") == "1"
v = int(config.get("v") or "1")
rename = int(config.get("rename") or "0")
opts = ResourceOptions(delete_before_replace=True) if config.get("dbr") == "1" else None

# Always declared: a program declaring nothing does not emit (12 § No explicit
# emit), and `present=0` must still plan the delete. Not a type under test.
fake.Single("keeper", name="crash-keeper", value="k")

if present:
    if kind == "tagged":  # `tag`: one user tag key (F8: owned tags after a recovered update)
        tag = config.get("tag")
        fake.Tagged("res", name=f"crash-tagged-{rename}", size=v, opts=opts, **({"tags": {tag: "x"}} if tag else {}))
    elif kind == "named":
        fake.Named("res", name="crash-named", target=f"t{rename}", policy={"Version": "1", "Allow": [f"r{v}"]},
                   opts=opts)
    elif kind == "named_auto":
        fake.Named("res", target=f"t{rename}", policy={"Version": "1", "Allow": [f"r{v}"]}, opts=opts)
    elif kind == "opaque":
        fake.Opaque("res", payload=f"payload {v}")
    elif kind == "late":
        fake.TaggedLate("res", description=f"late {v}")
    elif kind == "slow":
        fake.Slow("res", name="crash-slow", capacity=v)
    elif kind == "composite":
        fake.Composite("res", name="crash-comp", versioning="Enabled" if v == 1 else "Suspended",
                       encryption={"Algorithm": "AES256" if v == 1 else "aws:kms"}, tags={"v": str(v)})
    elif kind == "secretive":
        sinks = {"secret": "ssm:fake.default@/crash/secret"} if config.get("sink") == "1" else None
        fake.Secretive("res", owner=f"owner-{rename}", password=config.require_secret("db_password"), sinks=sinks)
    elif kind == "family":
        comp = fake.Composite("res", name="crash-comp", versioning="Enabled", encryption={"Algorithm": "AES256"})
        fake.Named("dependent", name="crash-dependent", target=comp.name)
        fake.Tagged("independent", name="crash-independent", size=v)
    elif kind == "pair":
        if config.get("moved") == "1":
            fake.Tagged("moved", name="crash-mover", size=v, opts=ResourceOptions(aliases=["res"]))
        else:
            fake.Tagged("res", name="crash-mover", size=v)
