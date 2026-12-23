"""SC-* (step 14): every storage class of 15 in one program.

- `s`: a given secret (`db_password`, a store ref) sent as the write-only
  `Password`, and a generated `Secret` returned once at create (→ `enc`);
- `conn`: an `interp` over the secret (→ HMAC with `refs`, its echo too);
- `c`: a `cel` over the secret;
- `lit`: a literal the program marks sensitive (`Output.secret`);
- `gen`: a reference to `s`'s generated secret;
- `open`: `nonsensitive()` — stored and shown in clear, listed in the plan.

Config keys: `token` (lit), `owner` (s), `with_open` ("0" drops `open`),
`s_name` (renames `s`, aliased to its old address: a move inside the stack),
`with_sink` ("1": `sunk`, a Secretive whose generated secret goes to a sink),
`with_lit` ("0" drops `lit`: no sensitive literal left), `with_cel` ("0" drops `c`),
`with_marked` ("1": `marked`, a Tagged whose `Endpoint` output the program marks
sensitive — `additional_secret_outputs` — and the fake does not; `uses`
references it)."""
from buldoz import Config, Output, ResourceOptions, cel, nonsensitive
from buldoz.providers import fake

config = Config()
pw = config.require_secret("db_password")
s_name = config.get("s_name") or "s"
s = fake.Secretive(s_name, owner=config.get("owner") or "owner-1", password=pw,
                   opts=ResourceOptions(aliases=["s"]) if s_name != "s" else None)
fake.Parent("conn", name="sc-conn", description=Output.concat("postgres://app:", pw, "@db"))
if (config.get("with_cel") or "1") == "1":
    fake.Single("c", name="sc-c", value=cel("'x-' + p", p=pw))
if (config.get("with_lit") or "1") == "1":
    fake.Single("lit", name="sc-lit", value=Output.secret(config.get("token") or "literal-token-0123456789"))
fake.Single("gen", name="sc-gen", value=s.secret)
if (config.get("with_open") or "1") == "1":
    fake.Single("open", name="sc-open", value=nonsensitive(Output.secret("visible-value-0123")))
if (config.get("with_sink") or "0") == "1":
    fake.Secretive("sunk", owner="owner-2", password=pw, sinks={"secret": "ssm:fake.default@/sc/sunk"})
if (config.get("with_marked") or "0") == "1":
    marked = fake.Tagged("marked", name="sc-marked", opts=ResourceOptions(additional_secret_outputs=["endpoint"]))
    fake.Single("uses", name="sc-uses", value=marked.endpoint)
