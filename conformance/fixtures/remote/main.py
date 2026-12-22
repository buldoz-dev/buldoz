"""RV-* (step 14b): values from other stacks of the same store.

`role=net` — the producer:
- `vpc` (fake.Tagged: provider-assigned `Id`, input `Name`/`Size`), renamed
  by `vpc_addr` (aliased: a move inside the stack), dropped by `with_vpc=0`;
- `db` (fake.Secretive): the given secret `db_password` as `Password`, a
  generated `Secret`;
- `pub` (`with_pub=1`): a Secretive whose generated secret is published to
  the fake SSM (16 § C);
- exports: `vpc_id` (provider-assigned), `vpc_name` (interp), `size`
  (applied input), `size_label` (cel, prefix `label_prefix`, default `n-`),
  `db_password` (given secret),
  `db_secret` (generated secret); `drop` (comma list) removes some;
  `with_fn=1` adds `joined` (a provider function call, `fake::concat`) and
  `digest` (a built-in, `buldoz::sha256@1`) over the vpc's name (20, FN5).

`role=app` — the consumer; `reads` (comma list) picks what it reads:
`vpc_id`, `size`, `name`, `label`, `res` (the `vpc` row's `Id` through
`resource()`), `fn` (`joined` and `digest`, as values and inspected at
synth), `pw`, `gen`, `ssm`, `missing` (an export that does not exist),
`ghost` (a row that does not exist)."""
import buldoz
from buldoz import Config, Output, ResourceOptions, StackReference, cel, export, secret_ref
from buldoz.providers import fake

config = Config()
role = config.require("role")

if role == "net":
    drop = set(filter(None, (config.get("drop") or "").split(",")))
    pw = config.require_secret("db_password")
    db = fake.Secretive("db", owner="owner-net", password=pw)
    if (config.get("with_vpc") or "1") == "1":
        addr = config.get("vpc_addr") or "vpc"
        vpc = fake.Tagged(addr, name="rv-vpc", size=int(config.get("size") or "1"),
                          opts=ResourceOptions(aliases=["vpc"]) if addr != "vpc" else None)
        exports = {
            "vpc_id": vpc.id,
            "vpc_name": Output.concat("vpc-", vpc.name),
            "size": vpc.size,
            "size_label": cel(f"'{config.get('label_prefix') or 'n-'}' + string(s)", s=vpc.size),
        }
        if config.get("with_fn") == "1":
            exports["joined"] = fake.fn.concat("-", "net", vpc.name)
            exports["digest"] = buldoz.fn.sha256(vpc.name)
    else:
        exports = {}
    exports["db_password"] = pw
    exports["db_secret"] = db.secret
    for name, value in exports.items():
        if name not in drop:
            export(name, value)
    if (config.get("with_pub") or "0") == "1":
        fake.Secretive("pub", owner="owner-pub", password=pw, sinks={"secret": "ssm:fake.default@/rv/pub"})

elif role == "app":
    net = StackReference("org/project/net")  # Pulumi-style name: the last segment is the stack
    fake.Single("a-local", name="rv-a-local", value="local")  # a resource that reads nothing
    raw = config.get("reads")
    reads = set(filter(None, ("vpc_id" if raw is None else raw).split(",")))
    if "vpc_id" in reads:
        fake.Single("a-id", name="rv-a-id", value=net.get_output("vpc_id"))
    if "size" in reads:
        fake.Single("a-size", name="rv-a-size", value=net.get_output("size").apply(str))
    if "name" in reads:
        fake.Single("a-name", name="rv-a-name", value=net.get_output("vpc_name"))
    if "label" in reads:
        fake.Single("a-label", name="rv-a-label", value=net.get_output("size_label"))
    if "res" in reads:
        fake.Single("a-res", name="rv-a-res", value=net.resource("vpc").id)
    if "fn" in reads:
        fake.Single("a-joined", name="rv-a-joined", value=net.get_output("joined"))
        fake.Single("a-digest", name="rv-a-digest", value=net.get_output("digest"))
        # read at synth (a `stack_read` RPC): the producer's calls evaluated then
        fake.Single("a-joined-synth", name="rv-a-joined-synth", value=net.get_output("joined").apply(str.upper))
    if "pw" in reads:
        fake.Secretive("a-pw", owner="owner-a-pw", password=net.get_output("db_password"))
    if "gen" in reads:
        fake.Secretive("a-gen", owner="owner-a-gen", password=net.get_output("db_secret"))
    if "ssm" in reads:
        fake.Secretive("a-ssm", owner="owner-a-ssm", password=secret_ref("ssm:fake.default@/rv/pub"))
    if "missing" in reads:
        net.get_output("nope")
    if "ghost" in reads:
        net.resource("ghost")
