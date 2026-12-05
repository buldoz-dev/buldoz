"""FE-13 / FE-14: Output.apply on values known at plan (run for real) and on
unknown values (traced), selected by config `case`."""
from buldoz import Config, Output, export
from buldoz.providers import fake

case = Config().require("case")
calls = []


def counted(value):
    calls.append(value)
    return value


src = fake.Tagged("src", name="alpha")
auto = fake.Tagged("auto")  # Name omitted: autoname (12 § A5)

if case == "known-literal":  # a property this program set literally: no engine call
    fake.Tagged("dst", name=src.name.apply(lambda n: n + "-copy"))
elif case == "known-engine":  # read-only Id and the autoname, answered by the engine's `known`
    fake.Tagged("dst", name=src.id.apply(lambda i: i.split("-")[0]))
    fake.Named("role", name=auto.name.apply(lambda n: n.upper()))
elif case == "traced-string":
    fake.Named("role", name="r1", target=src.id.apply(lambda i: f"https://{i}.example/hook"))
elif case == "traced-json":
    fake.Named("role", name="r1", policy=src.arn.apply(lambda arn: {
        "Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "q:Send", "Resource": arn}]}))
elif case == "all":
    fake.Named("role", name="r1", target=Output.all(src.id, src.name).apply(lambda a: f"{a[0]}/{a[1]}"))
    fake.Named("role2", name="r2", target=Output.all(i=src.id, n=src.name).apply(lambda d: d["n"] + ":" + d["i"]))
elif case == "once":
    src.name.apply(counted)
    src.name.apply(counted)
    export("calls", len(calls))
elif case == "inspect-split":
    fake.Named("role", name="r1", target=src.id.apply(lambda i: i.split("-")[1]))
elif case == "inspect-len":
    fake.Named("role", name="r1", target=src.id.apply(lambda i: "long" if len(i) > 3 else "short"))
elif case == "inspect-upper":
    fake.Named("role", name="r1", target=src.id.apply(lambda i: i.upper()))
elif case == "inspect-drop":
    fake.Named("role", name="r1", target=src.id.apply(lambda i: "constant"))
