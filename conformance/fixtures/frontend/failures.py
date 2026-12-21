"""FE-03/04/05/06/09/10/18: one failing construct per `case` config value."""
from buldoz import Config, Output, ResourceOptions
from buldoz.providers import fake

case = Config().require("case")
src = fake.Tagged("src", name="src")

if case == "upper":
    fake.Parent("p", description=f"{src.arn}".upper())
elif case == "slice":
    fake.Parent("p", description=f"{src.arn}"[:5])
elif case == "ascii":
    fake.Parent("p", description=f"x{src.arn}".encode("ascii", "ignore").decode())
elif case == "map-key":
    fake.Named("p", name="p", policy={f"{src.arn}": 1})
elif case == "name":
    fake.Parent(f"p-{src.arn}")
elif case == "key":
    fake.Parent("p", key=str(src.id))
elif case == "bool":
    if src.arn:
        pass
elif case == "eq":
    print(src.arn == "x")
elif case == "len":
    len(src.arn)
elif case == "iter":
    list(src.arn)
elif case == "int":
    int(src.size)
elif case == "unknown-kwarg":
    fake.Tagged("t", nmae="x")
elif case == "missing-required":
    fake.Rule("r", parent_id="p", cidr="10.0.0.0/8")
elif case == "enum":
    fake.Tagged("t", name="t", mode="bogus")
elif case == "pattern":
    fake.Tagged("t", name="UPPER")
elif case == "read-only":
    fake.Tagged("t", name="t", arn="x")
elif case == "buldoz-tag":
    fake.Tagged("t", name="t", tags={"buldoz:stack": "x"})
elif case == "credentials":
    fake.Provider("a", region="eu-west-1", account="1", profile="admin")
elif case == "transformations":
    fake.Parent("p", opts=ResourceOptions(transformations=[]))
elif case == "deleted_with":
    fake.Parent("p", opts=ResourceOptions(deleted_with=src))
elif case == "version":
    fake.Parent("p", opts=ResourceOptions(version="1.2.3"))
elif case == "dynamic":  # a Pulumi dynamic provider: the error names project providers (19, PP4)
    from buldoz import dynamic

    class Provider(dynamic.ResourceProvider):
        pass
elif case == "duplicate":
    fake.Parent("dup")
    fake.Parent("dup")
elif case == "bad-name":
    fake.Parent("bad name")
elif case == "set":
    fake.Tagged("t", name="t", labels={"b", "a"})
elif case == "known-ok":
    known = Output.from_input("abc")
    assert known == "abc" and len(known) == 3 and bool(known)
    fake.Parent("p", description=known)
