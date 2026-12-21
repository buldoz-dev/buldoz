"""FN-06 through `bdz`: a provider function and a built-in the program inspects
at synth (`fn:` lock entries), and a call it only passes on (an IR call node)."""
import buldoz
from buldoz.providers import fake

for part in fake.fn.split(",", "a,b"):  # iterating inspects the result: a `fn:fake::split` lookup
    fake.Tagged(f"item-{part}", size=1)
fake.Tagged("host", size=len(buldoz.fn.cidrhost("10.0.0.0/24", 5)))  # "10.0.0.5": a `fn:buldoz::cidrhost@1` lookup
fake.Named("lazy", name="lazy", target=buldoz.fn.cidrhost("10.0.0.0/24", 6))  # evaluated at resolve
