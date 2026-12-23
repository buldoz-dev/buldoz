"""Human rendering of plans, outcomes and rows for the CLI (13, step 18).

Everything here returns text; the CLI passes it through the run's
``Redactor`` before printing (15 § Redaction). Values never print a secret
of their own accord: HMACs, encrypted fields and secret handles render as
``(sensitive)``, unknowns as ``(known after apply …)``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

__all__ = ["CREATE_LINES", "export_changes", "fmt_value", "plan_counts_line", "render_exports_written",
           "render_outcome", "render_outcomes", "render_plan", "render_row", "render_values"]

CREATE_LINES = 12  # properties listed per create before folding (``-v``: all)

# Ownership markers the engine adds (03 § Ownership codec: ``buldoz:…`` tags,
# ``buldoz-…`` labels): not the program's, not listed with a create's inputs.
_MARKER_PREFIXES = ("buldoz:", "buldoz-")

_SYMBOLS = {
    "create": "+", "update": "~", "revert": "~", "delete": "-", "release": "-", "record": "=",
    "replace.create": "+", "replace.delete": "-", "move": ">", "await_move": "…", "adopt": "<",
}


def _js_name(snake: str) -> str:
    """The Deno front-end's spelling of a bundle name (12 § C2): the Python
    binding's trailing ``_`` dropped, ``_x`` → ``X`` (``ts_stubs.js_name``)."""
    base = snake[:-1] if snake.endswith("_") and len(snake) > 1 else snake
    return re.sub(r"_([a-z0-9])", lambda m: m[1].upper(), base)


class Spelling:
    """Property paths in the program's spelling (◆ DX audit E4): the
    registry's ``names`` (JSON Pointer → snake_case, the front-end mapping of
    02 / 12 § B2), taken from the types the plan embeds; camelCase for a
    ``deno`` program (12 § C2, the 13 follow-up). ``None`` names (or a type
    the plan does not embed): the registry spelling."""

    def __init__(self, plan: Mapping[str, Any] | None = None, *, enabled: bool = True,
                 runtime: str = "python"):
        self._names: dict[str, Mapping[str, str]] = {}
        self._types: dict[str, str] = {}
        self._camel = runtime == "deno"
        if plan is None or not enabled:
            return
        for type_name, item in (plan.get("registry") or {}).items():
            names = ((item or {}).get("entry") or {}).get("names")
            if isinstance(names, Mapping):
                self._names[type_name] = names
        for address, node in (plan.get("nodes") or {}).items():
            if isinstance(node, Mapping) and node.get("type"):
                self._types[address] = node["type"]
        for action in plan.get("actions") or []:
            self._types.setdefault(action.get("address", ""), action.get("type", ""))

    def steps(self, type_name: str | None, path: Any) -> list[Any]:
        names = self._names.get(type_name or "")
        if not names:
            return list(path or [])
        out: list[Any] = []
        pointer = ""
        for step in path or []:
            if isinstance(step, int):
                pointer += "/*"
                out.append(step)
                continue
            pointer += "/" + str(step).replace("~", "~0").replace("/", "~1")
            named = names.get(pointer)  # a map key (tags, variables) is not in names: kept as is
            out.append(step if named is None else _js_name(named) if self._camel else named)
        return out

    def path(self, type_name: str | None, path: Any) -> str:
        return _path(self.steps(type_name, path))

    def ref(self, address: str, path: Any) -> str:
        where = _path(self.steps(self._types.get(address), path)) if path else ""
        return f"{address}.{where}" if where else address


_REGISTRY = Spelling()


def fmt_value(value: Any, spelling: Spelling | None = None) -> str:
    spelling = spelling or _REGISTRY
    if isinstance(value, Mapping):
        tag = value.get("$t")
        if tag in ("hmac", "enc", "secret", "sealed"):
            return "(sensitive)"
        if tag == "unknown":
            src = value.get("from") or {}
            return f"(known after apply: {spelling.ref(src.get('address', '?'), src.get('path'))})"
        if tag == "cel":  # over values known only at apply (08 § Unknowns): evaluated then
            inputs = [fmt_value(v, spelling) for v in (value.get("env") or {}).values()
                      if isinstance(v, Mapping) and v.get("$t") == "unknown"]
            return f"(computed at apply from {', '.join(inputs)})" if inputs else "(computed at apply)"
        if tag == "ref":
            return f"ref({spelling.ref(value.get('address', '?'), value.get('path'))})"
        if tag == "fn":  # a function call (20): an export definition, or over values known at apply only
            return f"{value.get('fn')}({', '.join(fmt_value(a, spelling) for a in value.get('args') or [])})"
        if tag == "lit":
            return fmt_value(value.get("v"), spelling)
        if tag == "interp":  # text with parts known only at apply
            return '"' + "".join(p if isinstance(p, str) else "{" + fmt_value(p, spelling).strip("()") + "}"
                                 for p in value.get("parts") or []) + '"'
    if isinstance(value, str) and value == "(sensitive)":
        return value
    text = json.dumps(_masked(value, spelling), ensure_ascii=False, sort_keys=True, default=str)
    return text if len(text) <= 120 else text[:117] + "..."


def _masked(value: Any, spelling: Spelling | None = None) -> Any:
    """A map or list with its sensitive values (at any depth) as
    ``(sensitive)``: neither plaintext nor HMAC is shown (◆ DX audit E1);
    other markers (unknown, ref…) as their text."""
    if isinstance(value, Mapping):
        if value.get("$t") in ("hmac", "enc", "secret", "sealed"):
            return "(sensitive)"
        if value.get("$t") is not None:
            return fmt_value(value, spelling)
        return {k: _masked(v, spelling) for k, v in value.items()}
    if isinstance(value, list):
        return [_masked(v, spelling) for v in value]
    return value


def _path(path: Any) -> str:
    out = ""
    for step in path or []:
        out += f"[{step}]" if isinstance(step, int) else (f".{step}" if out else str(step))
    return out or "(root)"


def export_changes(plan: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The export changes an apply of ``plan`` writes (16): all of them for a
    whole-stack plan, none under ``--target`` (exports need the whole-stack
    lease, so a targeted apply leaves them untouched and says so)."""
    if list(plan.get("subtrees") or [""]) != [""]:
        return []
    return list(plan.get("exports") or [])


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def plan_counts_line(plan: Mapping[str, Any]) -> str:
    """``Plan: 1 create, 2 update.`` — export changes count as changes too
    (``Plan: 0 resource changes, 1 export change.``, fix-engine-followups)."""
    counts = (plan.get("summary") or {}).get("counts") or {}
    exports = export_changes(plan)
    if not counts and not exports:
        return "No changes."
    parts = [f"{n} {kind}" for kind, n in sorted(counts.items())] or ["0 resource changes"]
    if exports:
        parts.append(_plural(len(exports), "export change"))
    return "Plan: " + ", ".join(parts) + "."


def render_exports_written(exports: list[Mapping[str, Any]]) -> str:
    """What an apply wrote to the stack's export set (16)."""
    return "Exports written: " + ", ".join(f"{e['name']} ({e['change']})" for e in exports) + "."


def output_text(value: Any) -> str:
    """An export value as ``bdz output`` prints it: text as is, the rest as JSON."""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)


def render_values(values: Mapping[str, Any]) -> str:
    """The stack's export values after an apply, as ``bdz output`` prints
    them (sensitive ones are ``(sensitive)`` already, ◆ DX audit E5)."""
    return "\n".join(["Outputs:", *(f"  {name} = {output_text(value)}" for name, value in values.items())])


def _without_markers(value: Any, fmt: str | None) -> Any:
    """A tag property without the engine's ownership markers, as a map."""
    if fmt == "list_kv" and isinstance(value, list):
        value = {t["Key"]: t.get("Value") for t in value if isinstance(t, Mapping) and "Key" in t}
    if isinstance(value, Mapping) and value.get("$t") is None:
        return {k: v for k, v in value.items() if not str(k).startswith(_MARKER_PREFIXES)}
    return value


def _create_lines(plan: Mapping[str, Any], action: Mapping[str, Any], spelling: Spelling, verbose: int) -> list[str]:
    """◆ DX audit E4: what a create sends, one top-level property a line in
    the program's spelling (as ``bdz show`` lists a row), without the
    ownership markers; folded past ``CREATE_LINES`` unless ``-v``."""
    after = action.get("after") or {}
    entry = ((plan.get("registry") or {}).get(action.get("type", "")) or {}).get("entry") or {}
    ownership = entry.get("ownership") or {}
    tag_prop = (ownership.get("tag_property") or [None])[0]
    leaves: list[tuple[list[Any], Any]] = []

    def walk(path: list[Any], value: Any) -> None:  # a map, key by key (as a diff shows its paths)
        if isinstance(value, Mapping) and value.get("$t") is None and value:
            for key in value:
                walk([*path, key], value[key])
        else:
            leaves.append((path, value))

    for prop, value in after.items():
        if prop == tag_prop:
            value = _without_markers(value, ownership.get("tag_format"))
            if value in ({}, []):
                continue
        walk([prop], value)
    spelled = sorted(((spelling.path(action.get("type"), path), value) for path, value in leaves),
                     key=lambda item: item[0])
    lines = [f"      {path}: {fmt_value(value, spelling)}" for path, value in spelled]
    if verbose < 1 and len(lines) > CREATE_LINES:
        lines = [*lines[:CREATE_LINES], f"      … {len(lines) - CREATE_LINES} more (-v shows all)"]
    return lines


def render_plan(plan: Mapping[str, Any], *, plan_hash: str = "", plan_path: str | None = None,
                verbose: int = 0, program_names: bool = True, runtime: str = "python",
                export_values: Mapping[str, Any] | None = None) -> str:
    """The plan as a reviewer reads it: banner, one block per action (kind,
    address, type, reason, property diff; a create's inputs), then what was
    skipped or blocked, the values known only after apply, export changes
    (with their value when known now), warnings and strict findings.
    ``program_names``: property paths in the program's spelling (◆ DX audit
    E4), else the registry's; ``runtime``: whose spelling (``deno`` programs
    read camelCase, 12 § C2)."""
    spelling = Spelling(plan, enabled=program_names, runtime=runtime)
    export_values = export_values or {}
    lines: list[str] = []
    subtrees = list(plan.get("subtrees") or [""])
    banner = f"Stack {plan.get('stack', '?')}"
    if subtrees != [""]:
        banner += f" — target: {', '.join(subtrees)}"
    inputs = plan.get("inputs") or {}
    if inputs.get("no_secrets"):
        banner += " — planned without secrets"
    lines.append(banner)
    for action in plan.get("actions") or []:
        symbol = _SYMBOLS.get(action["kind"], "*")
        head = f"  {symbol} {action['kind']:<15} {action['address']}  ({action.get('type', '')})"
        if action.get("not_observable"):  # 19: the engine trusts the row, the type cannot be read
            head += "  [not observable]"
        lines.append(head)
        if action.get("reason"):
            lines.append(f"      reason: {action['reason']}")
        if action.get("from"):
            src = action["from"]
            lines.append(f"      from: {src.get('stack', plan.get('stack'))}/{src.get('address')}")
        if action["kind"] in ("create", "replace.create") and not action.get("diff"):
            lines += _create_lines(plan, action, spelling, verbose)
        if action["kind"] == "adopt" and action.get("diff") == []:  # #40: the object found already matches
            lines.append("      the object matches the program (its update writes the ownership markers only)")
        for change in action.get("diff") or []:
            before = fmt_value(change.get("before"), spelling) if "before" in change else "(absent)"
            after = fmt_value(change.get("after"), spelling) if "after" in change else "(absent)"
            observed = f" (observed {fmt_value(change['observed'], spelling)})" if "observed" in change else ""
            cls = f" [{change['class']}]" if change.get("class") and change["class"] != "config" else ""
            lines.append(f"      {spelling.path(action.get('type'), change.get('path'))}: {before} → {after}"
                         f"{observed}{cls}")
    summary = plan.get("summary") or {}
    for item in summary.get("skipped") or []:
        lines.append(f"  skipped: {item['kind']} of {item['address']}: {item['reason']}")
    for item in summary.get("blocked") or []:
        lines.append(f"  blocked: {item['address']} ({item['cause']}): {item['message']}")
    unknowns = plan.get("unknowns") or []
    if unknowns:  # ◆ DX audit E4: which values, and where they go
        by_id = {a["id"]: a for a in plan.get("actions") or []}
        lines.append(f"  {len(unknowns)} value(s) known only after apply:")
        for item in unknowns:
            src = item.get("value") or {}
            into = sorted({spelling.ref(by_id[f["action"]]["address"], f.get("path"))
                           + (" (replace)" if f.get("effect") == "replace" else "")
                           for f in item.get("flows_into") or [] if f.get("action") in by_id})
            lines.append(f"    {spelling.ref(src.get('address', '?'), src.get('path'))}"
                         + (f" → {', '.join(into)}" if into else ""))
    targeted = subtrees != [""]
    for change in plan.get("exports") or []:
        names = sorted({r["stack"] if isinstance(r, Mapping) else str(r) for r in change.get("readers") or []})
        readers = f" (read by {', '.join(names)})" if names else ""
        skipped = " (not written: --target)" if targeted else ""
        if change["name"] in export_values:
            value = f" = {output_text(export_values[change['name']])}"
        elif "after" in change:
            after = change["after"]
            if change.get("sensitive"):
                value = " = (sensitive)"
            elif isinstance(after, Mapping) and after.get("$t") == "ref":
                value = f" = (known after apply: {spelling.ref(after.get('address', '?'), after.get('path'))})"
            elif not _marked(after):  # a literal (a plan file shown without the planner's values)
                value = f" = {output_text(after)}"
            else:
                value = " = (known after apply)"
        else:
            value = ""
        lines.append(f"  export {change['name']}: {change['change']}{readers}{skipped}{value}")
    for warning in summary.get("warnings") or []:
        lines.append(f"  warning: {warning.get('message', warning)}")
    for finding in summary.get("strict_findings") or []:
        lines.append(f"  strict: {finding['kind']}: {finding['message']}")
    lines.append(plan_counts_line(plan))
    if plan_hash:
        lines.append(f"Plan hash: {plan_hash}")
    if plan_path:
        lines.append(f"Plan file: {plan_path}")
    return "\n".join(lines)


def _marked(value: Any) -> bool:
    if isinstance(value, Mapping):
        return "$t" in value or any(_marked(v) for v in value.values())
    if isinstance(value, list):
        return any(_marked(v) for v in value)
    return False


# 19 § bdz.Command / § The worker (PP4 open question 2, decided 12-23): the
# last lines of what a project worker printed for an action, under it
OUTPUT_TAIL = 5
_WORKER_LINE = re.compile(r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL) buldoz\.project\.[^:\s]+: (.*)$", re.S)


def output_line(line: str) -> str:
    """A project worker's line as the apply output shows it: its logger
    prefix dropped (``INFO buldoz.project.cmd: …`` → ``…``), a level other
    than info kept (``warning: …``)."""
    found = _WORKER_LINE.match(line)
    if found is None:
        return line
    level, text = found.groups()
    return text if level == "INFO" else f"{level.lower()}: {text}"


def output_tail(lines: list[str], tail: int = OUTPUT_TAIL) -> list[str]:
    """The folded output of an action: its last ``tail`` lines, indented
    under it, after a count of the earlier ones (``-v`` shows them all)."""
    shown = [output_line(line) for line in lines if line.strip()]
    if not shown:
        return []
    out = []
    if len(shown) > tail:
        earlier = len(shown) - tail
        out.append(f"              … {earlier} earlier line{'s' if earlier != 1 else ''} (-v shows them all)")
        shown = shown[-tail:]
    return out + [f"              {line}" for line in shown]


def render_outcome(outcome: Mapping[str, Any], output: list[str] | None = None) -> str:
    """One action's result: ``  done      create worker (5.1 s)`` (◆ DX audit
    E5: the duration of an action that ran), then ``output``'s folded tail
    (a project worker's lines for the action, 19 § bdz.Command)."""
    line = f"  {outcome.get('status', '?'):<9} {outcome.get('kind', '')} {outcome.get('address', '')}"
    seconds = outcome.get("seconds")
    if seconds is not None:
        line += f" ({seconds:.1f} s)" if seconds >= 0.1 else f" ({seconds * 1000:.0f} ms)"
    if outcome.get("error"):
        error = outcome["error"]
        line += f": {error.get('message', error) if isinstance(error, Mapping) else error}"
    elif outcome.get("message"):
        line += f": {outcome['message']}"
    return "\n".join([line, *output_tail(output or [])])


def render_outcomes(outcomes: Mapping[str, Mapping[str, Any]], status: str,
                    exports: list[Mapping[str, Any]] | None = None, *,
                    shown: Callable[[str], bool] | None = None, values: Mapping[str, Any] | None = None) -> str:
    """Per-action outcomes (those not ``shown`` already, streamed as they
    ended), the export changes written (16), the stack's export values
    (◆ DX audit E5), then the run's status."""
    lines = []
    for outcome in sorted(outcomes.values(), key=lambda o: (o.get("address", ""), o.get("action", ""))):
        if shown is None or not shown(outcome.get("id", "")):
            lines.append(render_outcome(outcome))
    if exports:
        lines.append(render_exports_written(exports))
    if values:
        lines.append(render_values(values))
    lines.append(f"Apply {status}.")
    return "\n".join(lines)


def render_row(row: Mapping[str, Any]) -> str:
    data = row.get("data") or {}
    lines = [f"{row.get('address')}  ({data.get('type', '?')})",
             f"  status: {data.get('status')}  pid: {data.get('pid')}  row_version: {row.get('row_version')}"]
    if data.get("taint_reason"):
        lines.append(f"  tainted: {data['taint_reason']}")
    if data.get("origin"):
        origin = data["origin"]
        lines.append(f"  origin: {origin.get('file')}:{origin.get('line')}")
    if data.get("provider_fingerprint"):  # 19 § State: provenance of a project provider's row
        lines.append(f"  provider: {data['provider_fingerprint']}  schema_version: {data.get('provider_schema', 1)}")
    for column in ("applied_inputs", "observed"):
        values = data.get(column)
        if isinstance(values, Mapping) and values:
            lines.append(f"  {column}:")
            for key in sorted(values):
                lines.append(f"    {key}: {fmt_value(values[key])}")
    if data.get("observed_at"):
        lines.append(f"  observed_at: {data['observed_at']} via {data.get('observed_via', '?')}")
    return "\n".join(lines)
