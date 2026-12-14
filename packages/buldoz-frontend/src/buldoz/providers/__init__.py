"""Provider namespace modules, built at runtime from the registry bundles of
this synth (12 § B2)::

    from buldoz.providers import fake        # fake.Tagged, fake.Provider, …
    from buldoz.providers import aws         # aws.s3.Bucket, aws.sqs.Queue, …

Type ``ns:Name`` becomes ``<ns>.Name``; CloudFormation-style types
``ns:Org::Service::Name`` become ``<ns>.<service>.Name`` (a keyword service
gets a trailing ``_``: ``aws.lambda_.Function``; ``buldoz_core.naming``).
Every namespace module also has a ``Provider`` class (12 § B6).

Only the bundle's index is read here: a service module is created on its
first attribute access and each class from its entry on first use, so
``from buldoz.providers import aws`` costs one index line per type, not
their schemas (thousands of AWS types).

Naming note: 12 § B2 shows ``import buldoz_aws as aws`` (mirroring
``pulumi_aws``). Distributions named ``buldoz_<ns>`` will be thin shims
re-exporting ``buldoz.providers.<ns>`` for real providers; the canonical
path is ``buldoz.providers.<ns>``, and ``buldoz_fake`` is already the
fake cloud daemon package.
"""

from __future__ import annotations

import sys
import types
from typing import Any


def _build(ns: str) -> types.ModuleType:
    from buldoz_core.naming import binding

    from .._bundle import bundle
    from ..resource import Provider

    loaded = bundle(ns)
    module = types.ModuleType(f"buldoz.providers.{ns}", f"Resources of the {ns} registry ({loaded.root}).")
    module.Provider = type("Provider", (Provider,), {"ns": ns, "__module__": module.__name__})
    services: dict[str, list[tuple[str, str]]] = {}
    for type_name in loaded.index:
        service, cls = binding(type_name)
        if service is None:
            setattr(module, cls, _LazyType(type_name, loaded))
        else:  # e.g. AWS::S3::Bucket -> aws.s3.Bucket, built on first access to aws.s3
            services.setdefault(service, []).append((cls, type_name))

    def service_module(name: str) -> types.ModuleType:
        members = services.get(name)
        if members is None:
            raise AttributeError(f"module {module.__name__!r} has no attribute {name!r}")
        sub = types.ModuleType(f"{module.__name__}.{name}")
        for cls, type_name in members:
            setattr(sub, cls, _LazyType(type_name, loaded))
        setattr(module, name, sub)
        return sub

    module.__getattr__ = service_module  # PEP 562
    module.__dir__ = lambda: sorted({*vars(module), *services})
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
