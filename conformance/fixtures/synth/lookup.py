"""SY-05/06/10: one lookup, with its origin."""
from _common import BACKEND, emit, locked, node

value = locked("lookup", {"kind": "lookup:fake.get_config", "backend": BACKEND, "args": {"env": "dev"},
                          "origin": {"file": "lookup.py", "line": 4}})
emit([node("queue:a", Size=value["size"])])
