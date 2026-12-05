"""Provider namespace modules, built at runtime from the registry bundles of
this synth (12 § B2)::

    from buldoz.providers import fake        # fake.Tagged, fake.Provider, …
    from buldoz.providers import aws         # aws.s3.Bucket, aws.sqs.Queue, …

Type ``ns:Name`` becomes ``<ns>.Name``; CloudFormation-style types
``ns:Org::Service::Name`` become ``<ns>.<service>.Name``. Every namespace module
also has a ``Provider`` class (12 § B6).

Naming note: 12 § B2 shows ``import buldoz_aws as aws`` (mirroring
``pulumi_aws``). Distributions named ``buldoz_<ns>`` will be thin shims
re-exporting ``buldoz.providers.<ns>`` for real providers; the canonical
path is ``buldoz.providers.<ns>``, and ``buldoz_fake`` is already the
fake cloud daemon package.
"""

from __future__ import annotations

import re
import sys
import types
from typing import Any


def _build(ns: str) -> types.ModuleType:
    from .._bundle import bundle
    from ..resource import Provider

    loaded = bundle(ns)
    module = types.ModuleType(f"buldoz.providers.{ns}", f"Resources of the {ns} registry ({loaded.root}).")
    module.Provider = type("Provider", (Provider,), {"ns": ns, "__module__": module.__name__})
    services: dict[str, types.ModuleType] = {}
    for type_name in loaded.types():
        local = type_name.split(":", 1)[1].split("@")[0]
        parts = local.split("::")
        cls = _LazyType(type_name, loaded)
        if len(parts) >= 3:  # e.g. AWS::S3::Bucket -> aws.s3.Bucket
            service = re.sub(r"[^a-z0-9_]", "_", parts[-2].lower())
            sub = services.get(service)
            if sub is None:
                sub = services[service] = types.ModuleType(f"{module.__name__}.{service}")
                setattr(module, service, sub)
            setattr(sub, parts[-1], cls)
        else:
            setattr(module, re.split(r"[/:]", local)[-1], cls)
    return module


class _LazyType:
    """Placeholder that builds the resource class on first use (one entry read)."""

    def __init__(self, type_name: str, loaded: Any):
        self._type_name, self._bundle, self._cls = type_name, loaded, None

    def _resolve(self):
        if self._cls is None:
            from ..resource import resource_class

            self._cls = resource_class(self._type_name, self._bundle.entry(self._type_name))
        return self._cls

    def __call__(self, *args: Any, **kwargs: Any):
        return self._resolve()(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._resolve(), name)

    def __repr__(self) -> str:
        return f"<buldoz type {self._type_name}>"


def __getattr__(ns: str) -> types.ModuleType:
    if ns.startswith("_"):
        raise AttributeError(ns)
    module = _build(ns)
    sys.modules[module.__name__] = module
    globals()[ns] = module
    return module
