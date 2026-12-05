"""Helpers for the SY-* test programs: a minimal valid IR built from what the
program consumed. Imported by programs (the runtime puts this directory on
sys.path)."""

from buldoz import synth as rt
from buldoz_core.hashing import digest

ZERO = "sha256:" + "0" * 64
consumed: dict = {}


def locked(method: str, params: dict):
    """A lock-backed call; remembers {lock_key: value} for lock_hash."""
    result = rt.call(method, params)
    consumed[result["lock_key"]] = result["value"]
    return result["value"]


def emit(resources=(), backends=None, **extra) -> str:
    ir = {
        "ir_version": "0.1",
        "stack": rt.hello()["stack"],
        "program": {"entry": "main.py", "sources_hash": ZERO, "buldoz": "0.1.0", "python": "3.13"},
        "lock_hash": digest(consumed),
        "registries": {},
        "backends": {"fake.main": {"kind": "fake", "config": {"partition": "fake", "account": "000000000001",
                                                              "region": "eu-west-3"}}, **(backends or {})},
        "resources": sorted(resources, key=lambda r: r["address"]),
        **extra,
    }
    return rt.emit(ir)


def node(address: str, **properties) -> dict:
    return {"address": address, "type": "fake:Tagged", "backend": "fake.main", "properties": properties,
            "origin": {"file": "main.py", "line": 1}}


BACKEND = {"kind": "fake", "config": {"partition": "fake", "account": "000000000001", "region": "eu-west-3"}}
