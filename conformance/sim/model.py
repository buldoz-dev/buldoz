"""Seeded generation of a simulation (docs/plan/simulation.md § Generator).

``generate(seed)`` returns a ``Scenario``: a few run settings and a list of
steps, all plain JSON, made from ``random.Random(seed)`` only — the same seed
always gives the same steps. Every step that runs the engine carries the
whole program it runs (``program``), so dropping steps (the shrinker) leaves
the others meaningful. Out-of-band steps name their target by a pick number,
resolved against the state when the step runs.
"""

from __future__ import annotations

import copy
import random
from dataclasses import dataclass, field
from typing import Any

# --------------------------------------------------------------------------- resource kinds
#
# kind → what the generator may do with it. ``update``: updatable properties
# and a value maker; ``replace``: create-only properties the generator
# changes; ``refs``: properties that may reference another resource
# (attr, kinds referenced). Types with ``lag`` declare ``observe.lag`` in the
# simulation's registry (harness.sim_registry): only they get lag faults.

KINDS: dict[str, dict[str, Any]] = {
    "Tagged": {"type": "fake:Tagged", "update": ["size", "tags"], "replace": ["name"], "lag": True},
    "TaggedLate": {"type": "fake:TaggedLate", "update": ["description"], "replace": []},
    "Named": {"type": "fake:Named", "update": ["policy", "tags"], "replace": ["target"], "lag": True,
              "refs": {"target": [("Tagged", "endpoint"), ("Tagged", "arn"), ("Composite", "arn"), ("Named", "arn")]}},
    "Composite": {"type": "fake:Composite", "update": ["versioning", "encryption", "tags"], "replace": ["name"]},
    "Parent": {"type": "fake:Parent", "update": ["tags"], "replace": ["description"],
               "refs": {"description": [("Tagged", "arn"), ("Named", "arn")]}},
    "Rule": {"type": "fake:Rule", "update": [], "replace": ["port"], "needs": "Parent"},
    "Additive": {"type": "fake:Additive", "update": ["tags"], "replace": ["name"]},
    "Member": {"type": "fake:Member", "update": [], "replace": ["member_name"], "needs": "Additive"},
    "Opaque": {"type": "fake:Opaque", "update": ["payload"], "replace": []},
    "Slow": {"type": "fake:Slow", "update": ["capacity"], "replace": ["name"], "lag": True},
    "Single": {"type": "fake:Single", "update": ["value"], "replace": ["name"]},
    "Secretive": {"type": "fake:Secretive", "update": ["tags"], "replace": ["owner"]},
}
KIND_WEIGHTS = {"Tagged": 6, "Named": 5, "TaggedLate": 2, "Composite": 3, "Parent": 2, "Rule": 2, "Additive": 1,
                "Member": 1, "Opaque": 2, "Slow": 2, "Single": 1, "Secretive": 2}
TAGGED_KINDS = {k for k in KINDS if k not in ("Rule", "Member", "Opaque")}  # carry the ownership markers
LAG_TYPES = sorted(v["type"] for v in KINDS.values() if v.get("lag"))
DRIFT = {  # out-of-band change of an updatable property: (registry property, value maker)
    "Tagged": ("Size", lambda r: r.randint(50, 99)),
    "TaggedLate": ("Description", lambda r: f"drift {r.randint(0, 999)}"),
    "Named": ("Policy", lambda r: {"Version": "1", "Allow": [f"drift{r.randint(0, 99)}"]}),
    "Composite": ("Versioning", lambda r: r.choice(["Enabled", "Suspended"])),
    "Opaque": ("Payload", lambda r: f"drift {r.randint(0, 999)}"),
    "Slow": ("Capacity", lambda r: r.randint(50, 99)),
    "Single": ("Value", lambda r: f"drift{r.randint(0, 99)}"),
}

# Engine-side crash points (07 § Fault hooks; buldoz_engine.faults) and their weights.
CRASH_POINTS = [("C1", 4), ("C4", 4), ("C5", 3), ("R1", 1), ("R2", 1), ("R3", 1), ("R4", 1), ("R5", 1), ("R6", 1),
                ("R7", 1), ("D1", 1), ("D2", 1), ("D3", 1), ("D4", 1), ("X1", 1), ("X2", 1), ("X3", 1), ("X4", 1),
                ("X5", 1), ("X6", 1), ("step:tags", 1), ("step:versioning", 1), ("step:encryption", 1),
                ("store:412", 2), ("C2", 3), ("C3", 1)]
RETRYABLE = ["Transient", "Throttled", "OperationInProgress"]
# Definite errors a provider can give per call (05 § Error taxonomy). Not: NotFound on a delete
# (success to the engine: a provider saying so of an object that exists is outside the contract),
# AlreadyExists on anything but a create (a tag call after a create never meets one).
DEFINITE = {"create": ["Invalid", "Fatal", "QuotaExceeded", "Forbidden", "AlreadyExists"],
            "update": ["Invalid", "Fatal", "QuotaExceeded", "Forbidden", "NotFound", "PreconditionFailed"],
            "tag": ["Invalid", "Fatal", "QuotaExceeded", "Forbidden"],
            "delete": ["Invalid", "Fatal", "Forbidden", "DependencyViolation"]}


@dataclass
class Scenario:
    seed: int
    settings: dict[str, Any]
    steps: list[dict[str, Any]] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {"seed": self.seed, "settings": self.settings, "steps": self.steps}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Scenario:
        return cls(int(data["seed"]), dict(data["settings"]), list(data["steps"]))


class _Gen:
    def __init__(self, seed: int):
        self.r = random.Random(seed)
        self.counter = 0
        self.program: list[dict[str, Any]] = []
        self.secret_v = 1

    # ------------------------------------------------------------------ helpers

    def uid(self) -> int:
        self.counter += 1
        return self.counter

    def names(self) -> list[str]:
        return [res["name"] for res in self.program]

    def by_name(self, name: str) -> dict[str, Any]:
        return next(res for res in self.program if res["name"] == name)

    def dependents(self, name: str) -> list[str]:
        out = []
        for res in self.program:
            if any(isinstance(v, dict) and v.get("ref") == name for v in res["props"].values()):
                out.append(res["name"])
        return out

    def snapshot(self) -> dict[str, Any]:
        return {"resources": copy.deepcopy(self.program), "secret_v": self.secret_v}

    # ------------------------------------------------------------------ resources

    def new_resource(self) -> dict[str, Any]:
        r = self.r
        kinds = list(KIND_WEIGHTS)
        kind = r.choices(kinds, [KIND_WEIGHTS[k] for k in kinds])[0]
        need = KINDS[kind].get("needs")
        if need and not any(res["kind"] == need for res in self.program):
            kind = need
        n = self.uid()
        res: dict[str, Any] = {"name": f"r{n}", "kind": kind, "props": {}, "opts": {}}
        if r.random() < 0.15 and kind not in ("Rule", "Member"):
            res["group"] = r.choice(["net", "app"])
        p = res["props"]
        if kind == "Tagged":
            if r.random() < 0.5:
                p["name"] = f"sim-t{n}"  # literal create-only name; else autonamed
            p["size"] = r.randint(1, 5)
            if r.random() < 0.5:
                p["tags"] = {"team": r.choice(["core", "web"])}
        elif kind == "TaggedLate":
            p["description"] = f"late {n}"
        elif kind == "Named":
            if r.random() < 0.5:
                p["name"] = f"sim-n{n}"  # literal natural key: a replace is delete-before-replace
            p["target"] = self.ref_or_literal("target", kind) or f"t{n}"
            p["policy"] = {"Version": "1", "Allow": [f"a{r.randint(0, 3)}"]}
        elif kind == "Composite":
            p["name"] = f"sim-c{n}"
            p["versioning"] = r.choice(["Enabled", "Suspended"])
            p["encryption"] = {"Algorithm": r.choice(["AES256", "KMS"])}
            if r.random() < 0.5:
                p["tags"] = {"team": "core"}
        elif kind == "Parent":
            p["name"] = f"sim-p{n}"
            p["description"] = self.ref_or_literal("description", kind) or f"parent {n}"
        elif kind == "Rule":
            parent = r.choice([x for x in self.program if x["kind"] == "Parent"])
            p["parent_id"] = {"ref": parent["name"], "attr": "id"}
            p["port"] = 1000 + n
            p["cidr"] = f"10.{n % 250}.0.0/16"
        elif kind == "Additive":
            p["name"] = f"sim-a{n}"
        elif kind == "Member":
            group = r.choice([x for x in self.program if x["kind"] == "Additive"])
            p["group_id"] = {"ref": group["name"], "attr": "id"}
            p["member_name"] = f"m{n}"
        elif kind == "Opaque":
            p["payload"] = f"payload {n}"
        elif kind == "Slow":
            p["name"] = f"sim-s{n}"
            p["capacity"] = r.randint(1, 3)
        elif kind == "Single":
            p["name"] = f"sim-g{n}"
            p["value"] = f"v{n}"
        elif kind == "Secretive":
            p["owner"] = f"owner-{n}"
            res["secret"] = True
            if r.random() < 0.4:
                res["sink"] = f"ssm:fake.default@/sim/{res['name']}"
        if r.random() < 0.08 and not _has_refs(res):
            # never on a resource with references: a replace upstream would replace it (plan.protected)
            res["opts"]["protect"] = True
        if r.random() < 0.08:
            # on a child too: removed with its parent, the plan is refused
            # (plan.retained_child, F6) and the harness keeps the previous program
            res["opts"]["retain"] = True
        if r.random() < 0.15 and KINDS[kind]["replace"]:
            res["opts"]["dbr"] = True
        if r.random() < 0.08 and kind == "Tagged":
            res["opts"]["ignore"] = ["size"]
        if r.random() < 0.1 and kind == "Slow":
            res["opts"]["timeout"] = {"create": "2s"}  # with a long LRO: the create outlives its deadline
        return res

    def ref_or_literal(self, prop: str, kind: str) -> dict[str, Any] | None:
        options = [(res["name"], attr) for res in self.program for k, attr in KINDS[kind]["refs"][prop]
                   if res["kind"] == k]
        if options and self.r.random() < 0.7:
            name, attr = self.r.choice(options)
            return {"ref": name, "attr": attr}
        return None

    # ------------------------------------------------------------------ edits

    def edit(self) -> list[str]:
        """One random change of the program; returns what changed (the trace)."""
        r = self.r
        unprotected = [res for res in self.program if not res["opts"].get("protect")]
        choices = [("add", 5), ("update", 6), ("replace", 3), ("remove", 3), ("rename", 1), ("rewire", 1),
                   ("lifecycle", 2), ("secret", 1)]
        what = r.choices([c for c, _ in choices], [w for _, w in choices])[0]
        if not self.program:
            what = "add"
        if what == "add":
            res = self.new_resource()
            self.program.append(res)
            return [f"+{res['name']}:{res['kind']}"]
        if what == "update":
            candidates = [res for res in self.program if KINDS[res["kind"]]["update"]]
            if not candidates:
                return self.edit_add()
            res = r.choice(candidates)
            prop = r.choice(KINDS[res["kind"]]["update"])
            res["props"][prop] = self.value_for(res, prop)
            return [f"~{res['name']}.{prop}"]
        if what == "replace":
            candidates = [res for res in unprotected if KINDS[res["kind"]]["replace"]]
            if not candidates:
                return self.edit_add()
            res = r.choice(candidates)
            if res["kind"] == "Tagged" and "name" not in res["props"] or r.random() < 0.2:
                res["opts"]["trigger"] = f"t{self.uid()}"  # replacement_trigger
                return [f"!{res['name']}.trigger"]
            prop = r.choice(KINDS[res["kind"]]["replace"])
            res["props"][prop] = self.replaced_value(res, prop)
            return [f"!{res['name']}.{prop}"]
        if what == "remove":
            candidates = [res for res in unprotected if not any(
                self.by_name(d)["opts"].get("protect") for d in self.dependents(res["name"]))]
            if not candidates:
                return self.edit_add()
            res = r.choice(candidates)
            gone = self.remove(res["name"])
            return [f"-{name}" for name in gone]
        if what == "rename":
            candidates = [res for res in self.program if not res.get("group") and not res["opts"].get("protect")
                          and res["kind"] not in ("Rule", "Member")]  # children of exclusive parents: 14 refusals
            if not candidates:
                return self.edit_add()
            res = r.choice(candidates)
            old = res["name"]
            new = f"r{self.uid()}"
            res["name"] = new
            res["opts"]["aliases"] = [*res["opts"].get("aliases", []), old][-2:]
            for other in self.program:
                for k, v in other["props"].items():
                    if isinstance(v, dict) and v.get("ref") == old:
                        other["props"][k] = {**v, "ref": new}
            return [f">{old}->{new}"]
        if what == "rewire":
            candidates = [res for res in unprotected if KINDS[res["kind"]].get("refs")]
            if not candidates:
                return self.edit_add()
            res = r.choice(candidates)
            prop = next(iter(KINDS[res["kind"]]["refs"]))
            before = self.program.index(res)
            saved, self.program = self.program, self.program[:before]  # refs to earlier resources only
            value = self.ref_or_literal(prop, res["kind"])
            self.program = saved
            res["props"][prop] = value or f"lit{self.uid()}"
            return [f"!{res['name']}.{prop}(rewire)"]
        if what == "lifecycle":
            res = r.choice(self.program)
            flag = r.choice(["protect", "retain", "dbr", "ignore"])
            if flag == "retain" and res["kind"] in ("Rule", "Member"):
                return self.edit_add()
            if flag == "protect" and _has_refs(res) and not res["opts"].get("protect"):
                return self.edit_add()
            if flag == "ignore":
                if res["kind"] != "Tagged":
                    return self.edit_add()
                res["opts"]["ignore"] = [] if res["opts"].get("ignore") else ["size"]
            else:
                res["opts"][flag] = not res["opts"].get(flag)
            return [f"*{res['name']}.{flag}={bool(res['opts'].get(flag))}"]
        # secret: rotate the stack's secret (write-only Password of every Secretive)
        self.secret_v += 1
        return [f"~secret={self.secret_v}"]

    def edit_add(self) -> list[str]:
        res = self.new_resource()
        self.program.append(res)
        return [f"+{res['name']}:{res['kind']}"]

    def remove(self, name: str) -> list[str]:
        gone = [name]
        for dep in self.dependents(name):
            if dep in [x["name"] for x in self.program]:
                gone += self.remove(dep)
        self.program = [res for res in self.program if res["name"] != name]
        return gone

    def value_for(self, res: dict[str, Any], prop: str) -> Any:
        r = self.r
        if prop == "size":
            return r.randint(1, 9)
        if prop == "tags":
            return r.choice([{}, {"team": "core"}, {"team": "web"}, {"team": "core", "env": f"e{r.randint(0, 3)}"}])
        if prop == "description":
            return f"late {self.uid()}"
        if prop == "policy":
            return {"Version": "1", "Allow": [f"a{r.randint(0, 5)}"]}
        if prop == "versioning":
            return r.choice(["Enabled", "Suspended"])
        if prop == "encryption":
            return r.choice([{"Algorithm": "AES256"}, {"Algorithm": "KMS"}, {"Algorithm": "KMS", "KeyId": "k1"}])
        if prop == "payload":
            return f"payload {self.uid()}"
        if prop == "capacity":
            return r.randint(1, 9)
        if prop == "value":
            return f"v{self.uid()}"
        raise AssertionError(prop)

    def replaced_value(self, res: dict[str, Any], prop: str) -> Any:
        n = self.uid()
        return {"name": {"Tagged": f"sim-t{n}", "Composite": f"sim-c{n}", "Additive": f"sim-a{n}",
                         "Slow": f"sim-s{n}", "Single": f"sim-g{n}"}.get(res["kind"]),
                "target": f"t{n}", "description": f"parent {n}", "port": 1000 + n, "member_name": f"m{n}",
                "owner": f"owner-{n}"}[prop]

    # ------------------------------------------------------------------ faults

    def faults(self) -> list[dict[str, Any]]:
        """0–3 fault rules for the next engine run, aimed at the program's types."""
        r = self.r
        out: list[dict[str, Any]] = []
        types = sorted({KINDS[res["kind"]]["type"] for res in self.program}) or ["fake:Tagged"]
        for _ in range(r.choices([0, 1, 2, 3], [3, 4, 2, 1])[0]):
            what = r.choices(["retry", "definite", "created", "lose", "lro", "lag", "list_lag", "throttle", "poll"],
                             [5, 3, 1, 3, 2, 2, 2, 1, 1])[0]
            t = r.choice(types)
            if what == "retry":
                op = r.choice(["create", "update", "delete", "tag", "untag", "read", "list"])
                out.append({"fail": {"op": op, "type": t, "error": {"class": r.choice(RETRYABLE), "retry_after": 0.01},
                                     "times": r.randint(1, 3)}})
            elif what == "definite":
                op = r.choice(["create", "update", "delete", "tag"])
                rule = {"op": op, "type": t, "error": r.choice(DEFINITE[op]), "times": 1}
                if t == "fake:Composite" and op == "update" and r.random() < 0.7:
                    rule["step"] = r.choice(["tags", "versioning", "encryption"])
                out.append({"fail": rule})
            elif what == "created":
                out.append({"fail": {"op": "create", "type": t, "times": 1, "created": True,
                                     "error": r.choice(["Transient", "OperationInProgress", "Invalid", "Fatal"])}})
            elif what == "lose":
                out.append({"lose_response": {"op": r.choice(["create", "update", "delete", "tag"]), "type": t,
                                              "times": r.randint(1, 2)}})
            elif what == "lro":
                out.append({"lro": {"type": "fake:Slow", "polls": r.choice([0, 1, 3, 8, 40])}})
            elif what == "lag":
                out.append({"lag": {"type": r.choice(LAG_TYPES), "reads": r.randint(1, 2),
                                    "results": r.random() < 0.5}})
            elif what == "list_lag":
                out.append({"list_lag": {"type": r.choice(LAG_TYPES), "lists": r.randint(1, 2),
                                         "lookups": r.random() < 0.5}})
            elif what == "throttle":
                out.append({"throttle": {"family": r.choice(["mutate", "read"]), "rate": r.choice([20.0, 50.0])}})
            else:
                out.append({"fail": {"op": "poll", "error": {"class": r.choice(["Transient", "Throttled"]),
                                                             "retry_after": 0.01}, "times": r.randint(1, 2)}})
        return out

    def crash_point(self) -> dict[str, Any]:
        r = self.r
        point = r.choices([p for p, _ in CRASH_POINTS], [w for _, w in CRASH_POINTS])[0]
        if point in ("C2", "C3"):
            types = sorted({KINDS[res["kind"]]["type"] for res in self.program}) or ["fake:Tagged"]
            if point == "C3":
                return {"point": "C3", "op": r.choice(["create", "delete"]), "type": "fake:Slow"}
            op = r.choice(["create", "update", "delete", "tag", "poll"])
            return {"point": "C2", "op": op, "type": None if op == "poll" else r.choice(types)}
        if point == "store:412":
            return {"point": f"store:412@{r.randint(2, 9)}"}
        if point in ("C1", "C4", "C5"):
            return {"point": f"{point}@{r.randint(1, 3)}"}
        return {"point": point}

    # ------------------------------------------------------------------ steps

    def step(self) -> dict[str, Any]:
        r = self.r
        kind = r.choices(["apply", "crash", "oob", "plan", "protected"], [10, 4, 2, 1, 0.3])[0]
        if kind in ("apply", "crash"):
            changes = self.edit() if r.random() < 0.75 else []
            step = {"do": kind, "changes": changes, "program": self.snapshot()}
            if kind == "apply":
                step["faults"] = self.faults() if r.random() < 0.6 else []
            else:
                step["faults"] = self.faults() if r.random() < 0.3 else []
                step["crash"] = self.crash_point()
                step["recover"] = r.random() < 0.5  # an explicit `recover` right after, else the next apply's
            return step
        if kind == "oob":
            return {"do": "oob", "what": r.choices(
                ["delete", "drift", "foreign_tag", "strip_marker", "foreign_object", "other_store"],
                [3, 4, 2, 1, 1, 1])[0], "pick": r.randint(0, 10**6), "value_seed": r.randint(0, 10**6)}
        if kind == "plan":
            return {"do": "plan", "program": self.snapshot()}
        protected = [res for res in self.program if res["opts"].get("protect")]
        if not protected:
            return {"do": "plan", "program": self.snapshot()}
        # Remove a protected resource: the plan must refuse and nothing may be deleted.
        res = r.choice(protected)
        program = self.snapshot()
        gone, todo = {res["name"]}, [res["name"]]
        while todo:  # its dependents, transitively: the program must still declare
            for dep in self.dependents(todo.pop()):
                if dep not in gone:
                    gone.add(dep)
                    todo.append(dep)
        program["resources"] = [x for x in program["resources"] if x["name"] not in gone]
        return {"do": "protected", "target": res["name"], "program": program}


def _has_refs(res: dict[str, Any]) -> bool:
    return any(isinstance(v, dict) and "ref" in v for v in res["props"].values())


def generate(seed: int, steps: int | None = None) -> Scenario:
    gen = _Gen(seed)
    r = gen.r
    settings = {
        "parallel": r.random() < 0.25,  # executor concurrency 4 (else 1: deterministic order)
        "profile": "aws",
    }
    for _ in range(r.randint(2, 5)):
        gen.program.append(gen.new_resource())
    scenario = Scenario(seed, settings)
    scenario.steps.append({"do": "apply", "changes": [f"+{x['name']}:{x['kind']}" for x in gen.program],
                           "program": gen.snapshot(), "faults": gen.faults() if r.random() < 0.3 else []})
    for _ in range(steps if steps is not None else r.randint(4, 10)):
        scenario.steps.append(gen.step())
    return scenario
