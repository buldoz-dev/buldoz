"""FN-03, FN-05, FN-10, FN-11 (20, step FN3): provider-function calls in a
program. The frontend's function stubs are FN5: this program writes the IR
``fn`` nodes itself (01 § Values). ``case`` selects the variant: ``calls``
(provider calls: nested, memoized, over a ref), ``refused`` (a call
the fake refuses), ``echo`` (the program uses fake::echo only)."""
from buldoz import Config
from buldoz.output import Output, to_ir
from buldoz.providers import fake

config = Config()
case = config.get("case") or "calls"


def fn(ref, *args, line=1):
    """An IR call of ``ref``; ``line``: the call site the plan errors name."""
    return Output({"$t": "fn", "fn": ref, "args": [to_ir(a) for a in args],
                   "origin": {"file": "functions.py", "line": line, "column": 1}}, known=False)


if case == "calls":
    anchor = fake.Single("anchor", name="anchor-1", value="v1")
    fake.Opaque("a", payload=fn("fake::concat", "-", "a", "b"))
    fake.Opaque("b", payload=fn("fake::concat", "-", "a", "b", line=2))  # the same call: memoized
    fake.Opaque("nested", payload=fn("fake::concat", "/", fn("fake::echo", "x"), "y"))  # two waves
    fake.Named("over_ref", name="over-ref-1", target=fn("fake::concat", ":", anchor.name, "t"))
    # five calls in one wave, then the concat over them in the next
    fake.Opaque("many", payload=fn("fake::concat", ",", *[fn("fake::echo", f"p{i}") for i in range(5)]))

if case == "refused":
    fake.Opaque("port", payload=fn("fake::parse_port", "http", line=7))

if case == "echo":
    fake.Opaque("echo", payload=fn("fake::echo", "e"))
