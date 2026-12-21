"""PP-*: a program using the sample project provider's classes, built from
the generated bundle (19 § Types and the registry)."""
from buldoz import export
from buldoz.providers import hooks

hook = hooks.Webhook("deploy", url="https://hooks.internal/x")
hooks.Marker("seed", note="hello")
export("hook_id", hook.hook_id)
