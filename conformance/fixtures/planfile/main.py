"""PL-* (step 10): plan files. Config keys: `size` (a, b), `csize` (c),
`bsize` (b only), `rev` (a tag of s), `case` (computed8 | computed9 adds the
provider-computed chains), `srcsize` (their source), `cprotect` (protect on
c, a lifecycle-only change)."""
from buldoz import Config, ResourceOptions
from buldoz.providers import fake

config = Config()
case = config.get("case") or "base"
size = int(config.get("size") or "1")

a = fake.Tagged("a", name="pf-a", size=size)
fake.Tagged("b", name="pf-b", size=int(config.get("bsize") or size), labels=[a.id])  # after a
c_opts = ResourceOptions(protect=True) if config.get("cprotect") == "1" else None
fake.Tagged("c", name="pf-c", size=int(config.get("csize") or "1"), opts=c_opts)  # independent
fake.Secretive("s", owner="owner-1", password=config.require_secret("db_password"),
               tags={"rev": config.get("rev") or "1"})

srcsize = int(config.get("srcsize") or "1")
if case == "computed8":  # PL-08: a may-change value that keeps its value
    src = fake.Tagged("src", name="pf-src", size=srcsize)
    fake.Tagged("dst", name="pf-dst", labels=[src.endpoint])
if case == "computed9":  # PL-09: a may-change value flowing into a create-only path
    src = fake.Tagged("src", name="pf-src", size=srcsize)
    named = fake.Named("named", name="pf-named", target=src.endpoint)
    fake.Tagged("after", name="pf-after", size=srcsize, labels=[named.arn])
