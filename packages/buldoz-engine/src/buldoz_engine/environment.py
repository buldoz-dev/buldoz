"""What the engine's environment hands to child processes (06 § Process,
13 § Provider environment).

The engine runs third-party code: provider binaries (plain Terraform
providers included), the synth program and user data sources. None of them
gets the engine's whole environment:

- ``BULDOZ_PASSPHRASE`` (the passphrase KEK, 15) is read once and removed
  from ``os.environ`` (``take_passphrase``, called when the package is
  imported and again before each use, so a value set later is taken too).
- Providers get ``PROVIDER_ALLOWLIST`` (paths, locale, time zone, proxies,
  CA bundles), the variables their ``[providers]`` entry lists in
  ``pass_env`` (names, or prefixes ending in ``*``; ``buldoz/aws`` and
  ``*/aws`` sources default to ``AWS_*``) and the values of its ``env``;
  the engine adds ``BULDOZ_<KIND>_REGISTRY``, the bundle it uses for their
  namespace (``registry_env``), unless that ``env`` sets it.
- The synth program gets ``LANG``, ``LC_*`` and ``PATH`` (``synth.py``);
  the data-source worker additionally the proxy and CA variables (it may
  use the network, 06 § User data sources).
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Iterable, Mapping

__all__ = [
    "NETWORK_VARS",
    "PROVIDER_ALLOWLIST",
    "default_pass_env",
    "passphrase",
    "provider_env",
    "registry_env",
    "registry_var",
    "select",
    "take_passphrase",
]

PASSPHRASE_VAR = "BULDOZ_PASSPHRASE"

# Proxies and CA bundles: what a process needs to reach the network the way
# the engine does.
NETWORK_VARS = (
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
)

PROVIDER_ALLOWLIST = (
    "PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "TMP", "TEMP", "TZ", "LANG", "LC_*",
    *NETWORK_VARS,
)

# Provider name (last segment of `source`) -> variables passed by default:
# the provider's own credential chain for `source = "ambient"` (10).
_DEFAULT_PASS_ENV = {"aws": ("AWS_*",)}

_passphrase: list[str | None] = [None]


def take_passphrase() -> None:
    """Move ``BULDOZ_PASSPHRASE`` out of ``os.environ`` into this module."""
    value = os.environ.pop(PASSPHRASE_VAR, None)
    if value is not None:
        _passphrase[0] = value


def passphrase() -> str | None:
    """The passphrase of the passphrase KEK (15), if one was given."""
    take_passphrase()
    return _passphrase[0]


def select(patterns: Iterable[str], environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The variables of ``environ`` (default ``os.environ``) matching one of
    ``patterns``: exact names, or ``fnmatch`` patterns (``AWS_*``).
    ``BULDOZ_PASSPHRASE`` never matches."""
    environ = os.environ if environ is None else environ
    exact = {p for p in patterns if not any(c in p for c in "*?[")}
    globs = [p for p in patterns if p not in exact]
    return {k: v for k, v in environ.items()
            if k != PASSPHRASE_VAR and (k in exact or any(fnmatch.fnmatchcase(k, g) for g in globs))}


def default_pass_env(source: str | None) -> tuple[str, ...]:
    """Variables a provider from ``source`` gets without listing them."""
    if not source:
        return ()
    return _DEFAULT_PASS_ENV.get(source.rsplit("/", 1)[-1], ())


def provider_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """A provider process's environment: the allowlist from ``os.environ``,
    then ``extra`` (the ``env`` the provider was configured with, already
    holding its ``pass_env`` variables) on top."""
    env = select(PROVIDER_ALLOWLIST)
    env.update({k: v for k, v in (extra or {}).items() if k != PASSPHRASE_VAR})
    return env


def registry_var(kind: str) -> str:
    """``BULDOZ_<KIND>_REGISTRY``: the variable naming the registry bundle a
    provider of backend kind ``kind`` loads (13 § Provider environment)."""
    return f"BULDOZ_{re.sub(r'[^A-Z0-9]', '_', kind.upper())}_REGISTRY"


def registry_env(kind: str, bundle: str | os.PathLike[str], env: Mapping[str, str] | None) -> dict[str, str]:
    """``env`` with ``registry_var(kind)`` naming ``bundle``, the bundle the
    engine uses for the namespace ``kind`` (a project layer included), so
    the provider builds its calls from the same entries (05 § describe).
    A value ``env`` already holds wins."""
    return {registry_var(kind): str(bundle), **(env or {})}
