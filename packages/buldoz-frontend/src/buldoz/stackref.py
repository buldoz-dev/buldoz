"""``StackReference`` (12 § B7, 16 § B): values of another stack of the same store.

Reads go through the ``stack_read`` RPC, live (not lock-backed). Every read is
recorded in ``stack_reads`` with ``value_hash`` = digest of the value (or of
the secret handle for sensitive values), exactly as the engine records it.
Sensitive values come back as secret handles (``buldoz-export:<stack>/<name>``
or ``buldoz:<stack>/<address>#<path>``) and stay sensitive ``Output``s.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ._program import BuldozError, arm, program
from .output import Output

__all__ = ["StackReference", "StackReferenceOutputDetails"]

_STACK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


@dataclass
class StackReferenceOutputDetails:
    """``value`` for plain exports, ``secret_value`` (an Output) for sensitive ones."""

    value: Any = None
    secret_value: Output | None = None


class StackReference:
    """Another stack of the same store, by name (``StackReference("net")``).

    Pulumi's ``org/project/stack`` names are accepted; only the last segment
    is the Buldoz stack."""

    def __init__(self, name: str, stack_name: str | None = None):
        from .origin import node_origin

        origin = node_origin()
        stack = (stack_name or name).rsplit("/", 1)[-1]
        if not _STACK.match(stack):
            raise BuldozError(f"invalid stack name {stack!r} (01 § Address)", origin)
        self.name = stack
        arm()

    # ------------------------------------------------------------------ exports

    def _read(self, params: dict[str, Any]) -> tuple[bool, Any]:
        from buldoz_core.hashing import digest

        from .synth import runtime

        answer = runtime.call("stack_read", params)
        read = {"stack": params["stack"]}
        if "export" in params:
            read["export"] = params["export"]
        else:
            read.update(address=params["address"], path=params.get("path", []))
        if "handle" in answer:
            read["value_hash"] = digest(answer["handle"])
            program().stack_reads.append(read)
            return False, answer["handle"]
        read["value_hash"] = digest(answer["value"])
        program().stack_reads.append(read)
        return True, answer["value"]

    def get_output(self, name: str) -> Output:
        plain, value = self._read({"stack": self.name, "export": name})
        return _wrap(plain, value)

    require_output = get_output

    def get_output_details(self, name: str) -> StackReferenceOutputDetails:
        plain, value = self._read({"stack": self.name, "export": name})
        if plain:
            return StackReferenceOutputDetails(value=value)
        return StackReferenceOutputDetails(secret_value=_wrap(False, value))

    # ------------------------------------------------------------------ resources (Buldoz extension)

    def resource(self, address: str) -> _RemoteResource:
        plain, value = self._read({"stack": self.name, "address": address, "path": []})
        if not plain:
            raise BuldozError(
                f"{self.name}/{address} is sensitive as a whole; read its attributes through exports (16)"
            )
        if not isinstance(value, dict):
            raise BuldozError(f"{self.name}/{address} did not return an attribute map")
        return _RemoteResource(self.name, address, value)


class _RemoteResource:
    """Another stack's resource: attributes are known ``Output``s (sensitive
    ones wrap their secret handle)."""

    def __init__(self, stack: str, address: str, attributes: dict[str, Any]):
        self._stack, self._address, self._attributes = stack, address, attributes

    def __getattr__(self, name: str) -> Output:
        if name.startswith("_"):
            raise AttributeError(name)
        for key, value in self._attributes.items():
            if key == name or _snake(key) == name:
                if isinstance(value, dict) and value.get("$t") == "secret":
                    return Output(value, known=False, sensitive=True)
                return Output(value, known=True)
        raise AttributeError(f"{self._stack}/{self._address} has no attribute {name!r}")

    def __repr__(self) -> str:
        return f"<{self._stack}/{self._address}>"


def _wrap(plain: bool, value: Any) -> Output:
    if plain:
        return Output(value, known=True)
    handle = value if isinstance(value, dict) else {"$t": "secret", "ref": value}
    return Output(handle, known=False, sensitive=True)


def _snake(name: str) -> str:
    """``VpcId`` → ``vpc_id``, ``ARN`` → ``arn`` (CloudFormation-style names)."""
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)
    return s.lower()
