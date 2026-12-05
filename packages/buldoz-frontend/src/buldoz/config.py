"""``Config``, ``get_stack``, ``get_project`` (12 § B7), from the engine's
``hello`` answer (``config`` = ``[config]`` of buldoz.toml, overlaid by the
environment and ``-c k=v``, 13).

Keys: ``Config()`` reads the project namespace (``stage`` or ``<project>:stage``);
``Config("aws")`` reads ``aws:<key>``. A value written ``{secret = "ssm:/…"}``
is a secret ref: only ``require_secret``/``get_secret`` return it.
"""

from __future__ import annotations

from typing import Any

from ._program import BuldozError

__all__ = ["Config", "ConfigMissingError", "get_project", "get_stack"]


class ConfigMissingError(BuldozError):
    pass


def _hello() -> dict[str, Any]:
    from .synth import runtime

    return runtime.hello()


def get_stack() -> str:
    return _hello()["stack"]


def get_project() -> str:
    return _hello().get("project", "")


class Config:
    def __init__(self, name: str | None = None):
        self.name = name

    def _raw(self, key: str) -> tuple[bool, Any]:
        config = _hello().get("config") or {}
        candidates = [f"{self.name}:{key}"] if self.name else [key, f"{get_project()}:{key}"]
        for candidate in candidates:
            if candidate in config:
                return True, config[candidate]
        return False, None

    def _full(self, key: str) -> str:
        return f"{self.name}:{key}" if self.name else key

    def _plain(self, key: str) -> tuple[bool, Any]:
        found, value = self._raw(key)
        if found and isinstance(value, dict) and set(value) == {"secret"}:
            raise BuldozError(f"config {self._full(key)!r} is a secret: use require_secret()/get_secret()")
        return found, value

    # ------------------------------------------------------------------ getters

    def get(self, key: str, default: Any = None) -> Any:
        found, value = self._plain(key)
        return value if found else default

    def require(self, key: str) -> Any:
        found, value = self._plain(key)
        if not found:
            raise ConfigMissingError(
                f"missing required configuration {self._full(key)!r} (buldoz.toml [config] or -c {self._full(key)}=…)"
            )
        return value

    def _typed(self, key: str, required: bool, default: Any, convert: Any, kind: str) -> Any:
        found, value = self._plain(key)
        if not found:
            if required:
                raise ConfigMissingError(f"missing required configuration {self._full(key)!r}")
            return default
        try:
            return convert(value)
        except (TypeError, ValueError):
            raise BuldozError(f"configuration {self._full(key)!r} is not {kind}: {value!r}") from None

    def get_int(self, key: str, default: int | None = None) -> int | None:
        return self._typed(key, False, default, int, "an integer")

    def require_int(self, key: str) -> int:
        return self._typed(key, True, None, int, "an integer")

    def get_float(self, key: str, default: float | None = None) -> float | None:
        return self._typed(key, False, default, float, "a number")

    def require_float(self, key: str) -> float:
        return self._typed(key, True, None, float, "a number")

    def get_bool(self, key: str, default: bool | None = None) -> bool | None:
        return self._typed(key, False, default, _to_bool, "a boolean")

    def require_bool(self, key: str) -> bool:
        return self._typed(key, True, None, _to_bool, "a boolean")

    def get_object(self, key: str, default: Any = None) -> Any:
        return self.get(key, default)

    def require_object(self, key: str) -> Any:
        return self.require(key)

    # ------------------------------------------------------------------ secrets

    def get_secret(self, key: str) -> Any:
        found, value = self._raw(key)
        if not found:
            return None
        if not (isinstance(value, dict) and isinstance(value.get("secret"), str)):
            raise BuldozError(
                f"config {self._full(key)!r} is not a secret ref: write it {{ secret = \"ssm:/…\" }} in buldoz.toml"
            )
        from .output import secret_ref

        return secret_ref(value["secret"])

    def require_secret(self, key: str) -> Any:
        value = self.get_secret(key)
        if value is None:
            raise ConfigMissingError(f"missing required secret configuration {self._full(key)!r}")
        return value


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    raise ValueError(value)
