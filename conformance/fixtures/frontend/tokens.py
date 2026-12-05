"""FE-02: every way a ref travels through strings ends up as interp (or a bare ref)."""
import json

from buldoz import Output
from buldoz.providers import fake

src = fake.Tagged("src", name="src")
fake.Parent("fstring", description=f"arn={src.arn}!")
fake.Parent("str", description=str(src.arn))
fake.Parent("format", description=f"{src.arn}-{src.id}")
fake.Parent("percent", description="%s/x" % src.arn)  # noqa: UP031 - %-formatting is what FE-02 tests
fake.Parent("concat", description=Output.concat("a", src.arn, "b"))
fake.Parent("oformat", description=Output.format("{0}:{1}", src.arn, 7))
fake.Parent("json", description=Output.json_dumps({"arn": src.arn, "n": 1}))
fake.Parent("plus", description="pre-" + src.arn + "-post")
fake.Named("named", name="named", policy={"k": json.loads('{"x": 1}'), "arn": src.arn})
