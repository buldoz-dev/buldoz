"""EN-49, EN-50 (proposal): strings built from values known only at apply;
`case` selects the variant: `json` (EN-49: ``Output.json_dumps`` over an
unknown ARN), `bool` (EN-50: a boolean in an f-string)."""
from buldoz import Config, Output, cel
from buldoz.providers import fake

config = Config()
case = config.get("case") or "json"

src = fake.Tagged("src", name="interp-src")
if case == "json":
    fake.Parent("doc", name="doc", description=Output.json_dumps({"arn": src.arn, "n": 1}))
if case == "bool":
    # a boolean known only at apply (no fake attribute is one: a cel over the ARN)
    enabled = cel("v.startsWith('arn:')", v=src.arn)
    fake.Parent("flag", name="flag", description=f"enabled={enabled}")
