"""Simulation program (conformance/sim, docs/plan/simulation.md): declares the
resources of the JSON model in config key ``sim`` — the generator's program,
one entry per resource, in declaration order (a reference only points to an
earlier entry)::

    {"resources": [{"name", "kind", "group"?, "props": {snake_name: value | {"ref": name, "attr": a}},
                    "opts": {"protect"?, "retain"?, "dbr"?, "ignore"?, "aliases"?, "trigger"?,
                             "timeout"?: {"create"|"delete": Go duration}},
                    "secret"?: bool, "sink"?: uri}]}

``kind`` is the fake type's class name (``Tagged``, ``Named``…). ``secret``:
the ``password`` property is the stack's secret ``db_password``.
"""
import json

from buldoz import Config, CustomTimeouts, ResourceOptions, group
from buldoz.providers import fake

config = Config()
model = json.loads(config.get("sim") or '{"resources": []}')
made = {}

# Always declared: a program declaring nothing does not emit (12 § No explicit emit).
fake.Single("keeper", name="sim-keeper", value="k")


def value(v):
    if isinstance(v, dict) and "ref" in v:
        return getattr(made[v["ref"]], v["attr"])
    return v


groups = {}


def group_of(name):
    """The component of a group (declared once; its resources name it as their parent)."""
    if name not in groups:
        scope = group(name)
        groups[name] = scope.__enter__()
        scope.__exit__(None, None, None)
    return groups[name]


def options(opts, group_name=None):
    kwargs = {}
    if group_name:
        kwargs["parent"] = group_of(group_name)
    if opts.get("protect"):
        kwargs["protect"] = True
    if opts.get("retain"):
        kwargs["retain_on_delete"] = True
    if opts.get("dbr"):
        kwargs["delete_before_replace"] = True
    if opts.get("ignore"):
        kwargs["ignore_changes"] = list(opts["ignore"])
    if opts.get("aliases"):
        kwargs["aliases"] = list(opts["aliases"])
    if opts.get("trigger"):
        kwargs["replacement_trigger"] = opts["trigger"]
    if opts.get("timeout"):
        kwargs["custom_timeouts"] = CustomTimeouts(**opts["timeout"])
    return ResourceOptions(**kwargs) if kwargs else None


def declare(res):
    props = {k: value(v) for k, v in res.get("props", {}).items()}
    if res.get("secret"):
        props["password"] = config.require_secret("db_password")
    if res.get("sink"):
        props["sinks"] = {"secret": res["sink"]}
    return getattr(fake, res["kind"])(res["name"], **props, opts=options(res.get("opts") or {}, res.get("group")))


for res in model["resources"]:
    made[res["name"]] = declare(res)
