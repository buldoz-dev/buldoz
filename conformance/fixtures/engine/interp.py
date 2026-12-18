"""EN-49 (proposal): strings built from values known only at apply; `case`
selects the variant: `json` (``Output.json_dumps`` over an unknown ARN)."""
from buldoz import Config, Output
from buldoz.providers import fake

config = Config()
case = config.get("case") or "json"

src = fake.Tagged("src", name="interp-src")
if case == "json":
    fake.Parent("doc", name="doc", description=Output.json_dumps({"arn": src.arn, "n": 1}))
