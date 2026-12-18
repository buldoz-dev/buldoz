"""Invariants of a simulation (docs/plan/simulation.md § Invariants).

The fake cloud's objects are the ground truth; the store's rows and journal
are what the engine believes. ``World`` (harness) records what the
simulation itself did to the cloud (out-of-band objects, deletes and tags),
so the checks can tell the engine's doing from everyone else's.

Some checks hold at every step; orphans and dangling references are judged
only at *quiescent* points (no open journal entry, no transitional row),
since a crash legitimately leaves objects for recover to account for; the
final phase judges everything with no allowance.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import adapter

from .model import KINDS, TAGGED_KINDS

STACK = "sim"
TRANSITIONAL = ("creating", "deleting", "moving")
LIVE = ("live", "partial", "tainted")
REF_PROPS = {"fake:Named": ["Target"], "fake:Parent": ["Description"], "fake:Rule": ["ParentId"],
             "fake:Member": ["GroupId"]}
SNAKE = {"size": "Size", "tags": "Tags", "description": "Description", "name": "Name", "target": "Target",
         "policy": "Policy", "versioning": "Versioning", "encryption": "Encryption", "parent_id": "ParentId",
         "port": "Port", "cidr": "Cidr", "member_name": "MemberName", "group_id": "GroupId", "payload": "Payload",
         "capacity": "Capacity", "value": "Value", "owner": "Owner"}
ATTR = {"endpoint": "Endpoint", "arn": "Arn", "id": "Id"}
# Python errors that are engine bugs whatever the faults (a provider error is not one).
BUG_ERRORS = ("KeyError", "TypeError", "AttributeError", "AssertionError", "IndexError", "ValueError",
              "UnboundLocalError", "NameError", "RecursionError", "ZeroDivisionError", "StopIteration",
              "ExecutionError", "Corrupt", "Conflict", "SQLite", "JSONDecodeError")
MARKERS = ("buldoz:managed-by", "buldoz:stack", "buldoz:address")
_REF_LIKE = re.compile(r"^(arn:.*|.*\.fake\.internal|[A-Za-z]+-[0-9a-f]{8})$")


@dataclass
class Violation:
    code: str
    message: str
    step: Any = None
    fatal: bool = False

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}"


def tag_map(obj: dict[str, Any]) -> dict[str, str]:
    tags = (obj.get("properties") or {}).get("Tags") or []
    if isinstance(tags, dict):
        return dict(tags)
    return {t["Key"]: t["Value"] for t in tags if isinstance(t, dict) and "Key" in t}


def _fingerprints(obj: dict[str, Any]) -> set[str]:
    props = obj.get("properties") or {}
    out = set()
    for key in ("Id", "Arn", "Endpoint"):
        if isinstance(props.get(key), str):
            out.add(_norm(props[key]))
    return out


def _norm(value: str) -> str:
    """An Endpoint without its write generation (it changes on every write; the object is the same)."""
    return re.sub(r"\.g\d+\.", ".", value)


class Checker:
    def __init__(self, world: Any):
        self.w = world

    # ------------------------------------------------------------------ helpers

    def _ours(self, obj: dict[str, Any]) -> str | None:
        """The address marker of an object carrying this store's and stack's markers."""
        tags = tag_map(obj)
        if tags.get("buldoz:managed-by") == self.w.store_id and tags.get("buldoz:stack") == STACK:
            return tags.get("buldoz:address")
        return None

    def _tracked(self, rows: dict[str, dict[str, Any]]) -> dict[str, str]:
        """pid -> address of every object a row tracks (its pid, its deposed objects)."""
        out: dict[str, str] = {}
        for address, row in rows.items():
            if row.get("status") != "gone" and row.get("pid"):
                out[row["pid"]] = address
            for dep in row.get("deposed") or []:
                if dep.get("pid"):
                    out[dep["pid"]] = address
        return out

    def _quiescent(self, snap: dict[str, Any]) -> bool:
        return not snap["open"] and not any(
            r.get("status") in TRANSITIONAL or r.get("replacing") for r in snap["rows"].values())

    def _declared(self) -> set[str]:
        from .harness import _address

        return {_address(r) for r in self.w.current_program["resources"]} | {"keeper"}

    # ------------------------------------------------------------------ every step

    def after_step(self, step: dict[str, Any], before: dict[str, Any], after: dict[str, Any]) -> list[Violation]:
        out: list[Violation] = []
        out += self._results(step)
        out += self._foreign(after)
        out += self._protected(before, after)
        out += self._duplicates(after)
        out += [Violation("store-verify", f"{f['code']} {f['address']}: {f['message']}")
                for f in adapter.verify_store(self.w.store_path, STACK)]
        if self._quiescent(after):
            out += self._orphans(after, final=bool(step.get("final")))
            out += self._dangling(after, final=False)
        return out

    def _results(self, step: dict[str, Any]) -> list[Violation]:
        out = []
        for key in ("_result", "_recover"):
            result = step.get(key)
            if not result:
                continue
            if result.get("status") == "error":
                error = result["error"]
                if "plan.protected" in (result.get("codes") or []):
                    continue
                if error.startswith("SynthError"):
                    out.append(Violation("harness-error", error[:1500], fatal=True))  # the program is the harness's
                elif error.startswith("RuntimeError: recover is blocked"):
                    out.append(Violation("recover-blocked", error[:400]))
                elif error.split(":", 1)[0].endswith(BUG_ERRORS):
                    out.append(Violation("engine-crash", error[:400] + "\n" + result.get("traceback", "")[-1500:]))
            elif key == "_recover":
                out += self.after_recover(result, None, self.w.snapshot())
        if step.get("do") == "protected" and step.get("_expect_refusal", True):
            result = step.get("_result") or {}
            if "plan.protected" not in (result.get("codes") or []):
                out.append(Violation("protected-not-refused",
                                     f"removing protected {step['target']} was not refused: {result.get('status')}"))
        for key, what in (("_calls", "plan"), ("_recover_calls", "recover")):
            if step.get(key):
                out.append(Violation(f"{what}-mutates", f"{what} made mutating calls: "
                                     + ", ".join(f"{c['op']} {c['type']}" for c in step[key][:5])))
        crash = step.get("_crash")
        if crash and crash.get("stderr") and "Traceback" in crash["stderr"] and crash["exit"] not in (-9, 1):
            out.append(Violation("engine-crash", "crashed run died with a traceback:\n" + crash["stderr"][-1500:]))
        return out

    def _foreign(self, snap: dict[str, Any]) -> list[Violation]:
        out = []
        tracked = self._tracked(snap["rows"])
        for pid, why in self.w.foreign.items():
            if pid in self.w.sim_deleted:
                continue
            if pid not in snap["objects"]:
                out.append(Violation("foreign-deleted", f"{why} object {pid} was deleted by the engine"))
            elif pid in tracked:
                out.append(Violation("foreign-adopted", f"{why} object {pid} is tracked by row {tracked[pid]}"))
        for (pid, created), keys in self.w.foreign_tags.items():
            obj = snap["objects"].get(pid)
            if obj is None or obj.get("created_at") != created:
                continue  # that object is gone (a replace may reuse a derived pid)
            missing = sorted(k for k in keys if k not in tag_map(obj))
            if missing:
                out.append(Violation("foreign-tag-removed", f"tags {missing} of {pid} were removed by the engine"))
        return out

    def _protected(self, before: dict[str, Any], after: dict[str, Any]) -> list[Violation]:
        from .harness import _address

        protected_addresses = {_address(r) for r in self.w.current_program["resources"] if r["opts"].get("protect")}
        out = []
        if self.w.protect_lifted:
            return out
        for address, row in before["rows"].items():
            if row.get("status") not in LIVE or not row.get("pid"):
                continue
            if not ((row.get("lifecycle") or {}).get("protect") or address in protected_addresses):
                continue
            pid = row["pid"]
            if pid in before["objects"] and pid not in after["objects"] and pid not in self.w.sim_deleted:
                out.append(Violation("protected-deleted", f"protected {address} ({pid}) was deleted"))
        return out

    def _duplicates(self, snap: dict[str, Any]) -> list[Violation]:
        tracked = self._tracked(snap["rows"])
        by_address: dict[str, list[str]] = {}
        for pid, obj in snap["objects"].items():
            if pid in self.w.foreign:
                continue
            address = self._ours(obj)
            if address:
                by_address.setdefault(address, []).append(pid)
        # objects an unfinished operation may legitimately have made: one per open entry
        allowance = len(snap["open"]) + sum(1 for r in snap["rows"].values() if r.get("replacing"))
        out = []
        for address, pids in sorted(by_address.items()):
            known = [p for p in pids if tracked.get(p) == address]
            extra = [p for p in pids if p not in tracked]
            if extra and known and len(extra) > allowance:
                out.append(Violation("duplicate", f"{address}: untracked {extra} next to tracked {known}"))
            elif len(extra) > max(1, allowance):
                out.append(Violation("duplicate", f"{address}: {len(extra)} untracked objects {extra}"))
        return out

    def _orphans(self, snap: dict[str, Any], final: bool) -> list[Violation]:
        tracked = self._tracked(snap["rows"])
        declared = self._declared()
        has_object = {a for a in tracked.values()}
        out = []
        for pid, obj in sorted(snap["objects"].items()):
            if pid in self.w.foreign or pid in tracked or pid in self.w.released or pid in self.w.suspects:
                continue
            address = self._ours(obj)
            if address and address in declared and address not in has_object and not final:
                continue  # carries all our markers: the next plan adopts it (05 § apply, ◆ 12-18)
            row = snap["rows"].get(address or "")
            state = f"row {row.get('status')} pid {row.get('pid')}" if row else "no row"
            out.append(Violation("orphan", f"{obj['type']} {pid} (address marker {address!r}, {state}) is "
                                           "tracked by no row and was never reported as an orphan suspect"))
        return out

    def _dangling(self, snap: dict[str, Any], final: bool) -> list[Violation]:
        """No live object references an object that no longer exists (a delete
        ordered before its dependent's update or delete)."""
        tracked = self._tracked(snap["rows"])
        alive = set()
        for obj in snap["objects"].values():
            alive |= _fingerprints(obj)
        out = []
        for pid, obj in snap["objects"].items():
            if pid in self.w.foreign or pid in self.w.released or pid not in tracked:
                continue
            for prop in REF_PROPS.get(obj["type"], []):
                value = (obj.get("properties") or {}).get(prop)
                if not isinstance(value, str) or not _REF_LIKE.match(value) or _norm(value) in alive:
                    continue
                referent = next((h for h in self.w.history.values() if _norm(value) in _fingerprints(h)), None)
                if referent is not None and not final:
                    if referent["pid"] in self.w.sim_deleted or self._ours(referent) in self.w.ever_dbr:
                        continue
                out.append(Violation("dangling-ref", f"{tracked[pid]} ({obj['type']}) {prop}={value!r} references "
                                     f"{referent['pid'] if referent else 'an object'} that no longer exists"))
        return out

    # ------------------------------------------------------------------ recover / final

    def after_recover(self, result: dict[str, Any] | None, before: Any, after: dict[str, Any]) -> list[Violation]:
        out = []
        if not result or result.get("status") == "error":
            return out  # judged by _results
        report = result.get("recovery") or {}
        if result.get("status") != "finished" or report.get("ambiguous"):
            out.append(Violation("recover-blocked", f"recover {result.get('status')}: ambiguous "
                                 f"{[a.get('address') for a in report.get('ambiguous') or []]}"))
            return out
        if after["open"]:
            out.append(Violation("journal-open", "recover finished with open entries: " + ", ".join(
                f"{e['address']} {e['op']} {e['status']}" for e in after["open"][:5])))
        stuck = [f"{a} {r.get('status')}{' replacing' if r.get('replacing') else ''}"
                 for a, r in after["rows"].items() if r.get("status") in TRANSITIONAL or r.get("replacing")]
        if stuck:
            out.append(Violation("transitional-row", "recover finished leaving " + ", ".join(stuck[:5])))
        return out

    def final_apply(self, result: dict[str, Any]) -> list[Violation]:
        if result.get("status") == "error":
            return [Violation("final-apply-error", result["error"][:500] + "\n" + result.get("traceback", "")[-1500:])]
        failed = [o for o in (result.get("outcomes") or {}).values() if o["status"] == "failed"]
        if failed:
            return [Violation("final-apply-failed", "in a calm cloud: " + "; ".join(
                f"{o['address']} {o['kind']}: {(o.get('error') or {}).get('class')} "
                f"{str((o.get('error') or {}).get('message', ''))[:200]}" for o in failed[:4]))]
        return []

    def converged(self, program: dict[str, Any], snap: dict[str, Any]) -> list[Violation]:
        from .harness import _address, secret_value

        out: list[Violation] = []
        if snap["open"]:
            out.append(Violation("journal-open", f"{len(snap['open'])} open entries at the end"))
        rows, objects = snap["rows"], snap["objects"]
        for address, row in sorted(rows.items()):
            if row.get("status") in TRANSITIONAL or row.get("replacing") or row.get("deposed"):
                out.append(Violation("transitional-row", f"{address} {row.get('status')} at the end "
                                     f"(replacing={bool(row.get('replacing'))}, deposed={len(row.get('deposed') or [])})"))
        declared = self._declared()
        for address, row in sorted(rows.items()):
            if row.get("status") != "gone" and address not in declared:
                out.append(Violation("stale-row", f"{address} is {row.get('status')} but not in the program"))
        out += self._orphans(snap, final=True)
        out += self._duplicates(snap)
        by_name = {r["name"]: r for r in program["resources"]}
        for res in program["resources"]:
            address = _address(res)
            row = rows.get(address)
            if row is None or row.get("status") != "live":
                out.append(Violation("not-converged", f"{address}: row {row.get('status') if row else 'missing'}"))
                continue
            obj = objects.get(row.get("pid"))
            if obj is None:
                out.append(Violation("not-converged", f"{address}: its object {row.get('pid')} does not exist"))
                continue
            props = obj.get("all_properties") or obj.get("properties") or {}
            ignored = set(res["opts"].get("ignore") or [])
            for key, want in res["props"].items():
                if key in ignored or key == "tags":
                    continue
                if isinstance(want, dict) and "ref" in want:
                    ref = by_name[want["ref"]]
                    ref_row = rows.get(_address(ref)) or {}
                    ref_obj = objects.get(ref_row.get("pid")) or {}
                    want = (ref_obj.get("properties") or {}).get(ATTR[want["attr"]])
                have = props.get(SNAKE[key])
                if have != want:
                    out.append(Violation("not-converged", f"{address}.{SNAKE[key]} = {have!r}, program wants {want!r}"))
            if res["kind"] in TAGGED_KINDS:
                tags = tag_map(obj)
                expect = {"buldoz:managed-by": self.w.store_id, "buldoz:stack": STACK, "buldoz:address": address,
                          **(res["props"].get("tags") or {})}
                theirs = self.w.foreign_tags.get((obj["pid"], obj.get("created_at")), set())
                extra = {k: v for k, v in tags.items() if k not in expect and k not in theirs}
                wrong = {k: (tags.get(k), v) for k, v in expect.items() if tags.get(k) != v}
                if extra or wrong:
                    out.append(Violation("not-converged", f"{address} tags: wrong {wrong}, not ours {extra}"))
            if res.get("secret"):
                want = secret_value(int(program.get("secret_v", 1)))
                if (obj.get("write_only") or {}).get("Password") != want:
                    out.append(Violation("not-converged", f"{address}: the write-only Password is not the "
                                                          f"current secret (version {program.get('secret_v')})"))
            if res.get("sink"):
                uri = "ssm:" + res["sink"].split("@", 1)[1]
                meta = self.w.control.cloud("secret_meta", uri=uri)
                if not meta.get("exists") or meta["tags"].get("buldoz:pid") != row["pid"]:
                    out.append(Violation("not-converged", f"{address}: sink {uri} holds "
                                         f"{meta.get('tags') if meta.get('exists') else 'nothing'}, not {row['pid']}"))
        out += self._dangling(snap, final=True)
        out += self._foreign(snap)
        return out


__all__ = ["Checker", "KINDS", "Violation"]
