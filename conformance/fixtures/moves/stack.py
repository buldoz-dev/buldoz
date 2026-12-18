"""Move tests (14, MV-*): one program for every stack, driven by the JSON
config key ``spec``:

    {"providers": {name: {region, account}},
     "resources": [{"name", "kind", "alias"?: [stack, name], "provider"?, "protect"?, …kind args}],
     "group"?: {"name", "from": [stack, prefix], "resources": [...]},
     "moved_out"?: [[address, to_stack]]}

kinds: tagged (name, size), opaque (payload), parent (name), rule (parent: the
name of a parent in the same list, or ``parent_id``: a literal), secretive
(owner). The ``keeper`` key names a Single every stack declares (a program
declaring nothing does not emit, 12), unless ``spec`` says ``"keeper": false``
(a program left with ``moved_out`` only, MV-23).
"""
import json

from buldoz import Alias, Config, ResourceOptions, Stack, group, moved_out
from buldoz.providers import fake

config = Config()
spec = json.loads(config.get("spec") or "{}")
providers = {name: fake.Provider(name, **conf) for name, conf in (spec.get("providers") or {}).items()}

if spec.get("keeper", True):
    fake.Single("keeper", name=f"mv-keeper-{config.get('keeper') or 'x'}", value="k")


def declare(items):
    made = {}
    for item in items:
        kwargs = {}
        if item.get("alias"):
            stack, name = item["alias"]
            kwargs["aliases"] = [Alias(name, stack=stack)]
        if item.get("provider"):
            kwargs["provider"] = providers[item["provider"]]
        if item.get("protect"):
            kwargs["protect"] = True
        opts = ResourceOptions(**kwargs) if kwargs else None
        kind, name = item.get("kind", "tagged"), item["name"]
        if kind == "tagged":
            made[name] = fake.Tagged(name, name=item.get("object", f"mv-{name}"), size=item.get("size", 1), opts=opts)
        elif kind == "opaque":
            made[name] = fake.Opaque(name, payload=item.get("payload", f"payload {name}"), opts=opts)
        elif kind == "parent":
            made[name] = fake.Parent(name, name=item.get("object", f"mv-{name}"), opts=opts)
        elif kind == "rule":
            parent_id = made[item["parent"]].id if item.get("parent") else item["parent_id"]
            made[name] = fake.Rule(name, parent_id=parent_id, port=item.get("port", 22),
                                   cidr=item.get("cidr", "10.9.0.0/16"), opts=opts)
        elif kind == "secretive":
            made[name] = fake.Secretive(name, owner=item.get("owner", f"mv-{name}"),
                                        password=config.require_secret("db_password"), opts=opts)
        else:
            raise ValueError(f"unknown kind {kind}")
    return made


declare(spec.get("resources") or [])
if spec.get("group"):
    g = spec["group"]
    source = Stack(*g["from"]) if g.get("from") else None
    with group(g["name"], moved_from=source):
        declare(g["resources"])
for address, to_stack in spec.get("moved_out") or []:
    moved_out(address, to_stack)
