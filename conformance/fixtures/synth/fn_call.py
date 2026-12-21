"""FN-06 (20 § Synth-time results): the `fn:` lookups listed in hello's
config (`calls`: [[kind, backend, args], ...]), raw, as a front-end sends them."""
from _common import emit, locked, node

from buldoz import synth as rt

values = [locked("lookup", {"kind": kind, "backend": backend, "args": args,
                            "origin": {"file": "fn_call.py", "line": 7}})
          for kind, backend, args in rt.hello()["config"]["calls"]]
emit([node("queue:a", Values=values)])
