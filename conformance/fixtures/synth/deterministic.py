"""SY-01: dict and set ordering must not leak into the IR."""
from _common import BACKEND, emit, locked, node

names = {"zeta", "alpha", "mid", "beta"}  # set iteration order depends on hashing
cfg = locked("lookup", {"kind": "fake.get_config", "backend": BACKEND, "args": {"env": "dev"}})
emit([node(f"queue:{n}", Size=cfg["size"]) for n in names])
