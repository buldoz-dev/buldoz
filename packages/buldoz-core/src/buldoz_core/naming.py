"""Python bindings of registry types and properties (12 § B2).

One rule, shared by the front-end (``buldoz.providers``), ``bdz sdk stubs``
and the registry build (which refuses types whose binding collides):

- type ``ns:Org::Service::Name`` → module ``buldoz.providers.<ns>.<service>``,
  class ``Name``; ``ns:Name`` → class ``Name`` in the namespace module.
  ``<service>`` is the lowercased service with non-identifier characters
  replaced by ``_``; a Python keyword gets a trailing ``_`` (``aws.lambda_``,
  as Pulumi spells it).
- a top-level property's snake name that is a Python keyword, or an argument
  or attribute ``Resource`` already has (``key``, ``address``…), gets a
  trailing ``_`` (``key_``): the registry build derives ``names`` with
  ``property_name``.

Pure functions, standard library only: the front-end imports this on its
import-time budget.
"""

from __future__ import annotations

import keyword
import re

__all__ = ["RESERVED", "binding", "property_name", "service_module"]

# Arguments of ``Resource.__init__`` (``self`` and ``**props`` included: the
# stubs spell the signature out) and attributes of ``Resource`` instances
# (buldoz/resource.py): a top-level property with one of these snake names
# could not be passed or read under that name.
RESERVED = frozenset({"self", "resource_name", "args", "opts", "key", "sinks", "props", "address"})

_NON_IDENT = re.compile(r"[^a-z0-9_]")


def _identifier(name: str) -> str:
    if not name or not (name[0].isalpha() or name[0] == "_"):
        name = "x_" + name
    return name + "_" if keyword.iskeyword(name) else name


def service_module(service: str) -> str:
    """``Lambda`` → ``lambda_``, ``EC2`` → ``ec2``, ``Route53Resolver`` → ``route53resolver``."""
    return _identifier(_NON_IDENT.sub("_", service.lower()))


def binding(type_name: str) -> tuple[str | None, str]:
    """(service module or ``None``, class name) of a registry type."""
    local = type_name.split(":", 1)[1].split("@")[0] if ":" in type_name else type_name.split("@")[0]
    parts = local.split("::")
    cls = re.split(r"[/:]", parts[-1])[-1]
    if len(parts) >= 3:
        return service_module(parts[-2]), cls
    return None, cls


def property_name(snake: str) -> str:
    """The binding of a top-level property's snake name: a keyword or a name
    ``Resource`` reserves gets a trailing ``_``."""
    return snake + "_" if keyword.iskeyword(snake) or snake in RESERVED else snake
