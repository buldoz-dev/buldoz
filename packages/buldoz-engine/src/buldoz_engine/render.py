"""Human rendering of plans, outcomes and rows for the CLI (13, step 18).

Everything here returns text; the CLI passes it through the run's
``Redactor`` before printing (15 § Redaction). Values never print a secret
of their own accord: HMACs, encrypted fields and secret handles render as
``(sensitive)``, unknowns as ``(known after apply …)``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

__all__ = ["fmt_value", "render_plan", "render_outcomes", "render_row", "plan_counts_line"]

_SYMBOLS = {
    "create": "+", "update": "~", "revert": "~", "delete": "-", "release": "-", "record": "=",
    "replace.create": "+", "replace.delete": "-", "move": ">", "await_move": "…", "adopt": "<",
}


def fmt_value(value: Any) -> str:
    if isinstance(value, Mapping):
        tag = value.get("$t")
        if tag in ("hmac", "enc", "secret", "sealed"):
            return "(sensitive)"
        if tag == "unknown":
            src = value.get("from") or {}
            where = ".".join(str(p) for p in src.get("path") or [])
            return f"(known after apply: {src.get('address', '?')}{'.' + where if where else ''})"
        if tag == "ref":
            where = ".".join(str(p) for p in value.get("path") or [])
            return f"ref({value.get('address')}{'.' + where if where else ''})"
        if tag == "lit":
            return fmt_value(value.get("v"))
    if isinstance(value, str) and value == "(sensitive)":
        return value
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return text if len(text) <= 120 else text[:117] + "..."


def _path(path: Any) -> str:
    out = ""
    for step in path or []:
        out += f"[{step}]" if isinstance(step, int) else (f".{step}" if out else str(step))
    return out or "(root)"


def plan_counts_line(plan: Mapping[str, Any]) -> str:
    counts = (plan.get("summary") or {}).get("counts") or {}
    if not counts:
        return "No changes."
    parts = [f"{n} {kind}" for kind, n in sorted(counts.items())]
    return "Plan: " + ", ".join(parts) + "."


def render_plan(plan: Mapping[str, Any], *, plan_hash: str = "", plan_path: str | None = None) -> str:
    """The plan as a reviewer reads it: banner, one block per action (kind,
    address, type, reason, property diff), then what was skipped or blocked,
    unknowns, export changes, warnings and strict findings."""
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
        lines.append(head)
        if action.get("reason"):
            lines.append(f"      reason: {action['reason']}")
        if action.get("from"):
            src = action["from"]
            lines.append(f"      from: {src.get('stack', plan.get('stack'))}/{src.get('address')}")
        for change in action.get("diff") or []:
            before = fmt_value(change.get("before")) if "before" in change else "(absent)"
            after = fmt_value(change.get("after")) if "after" in change else "(absent)"
            observed = f" (observed {fmt_value(change['observed'])})" if "observed" in change else ""
            cls = f" [{change['class']}]" if change.get("class") and change["class"] != "config" else ""
            lines.append(f"      {_path(change.get('path'))}: {before} → {after}{observed}{cls}")
    summary = plan.get("summary") or {}
    for item in summary.get("skipped") or []:
        lines.append(f"  skipped: {item['kind']} of {item['address']}: {item['reason']}")
    for item in summary.get("blocked") or []:
        lines.append(f"  blocked: {item['address']} ({item['cause']}): {item['message']}")
    unknowns = plan.get("unknowns") or []
    if unknowns:
        lines.append(f"  {len(unknowns)} value(s) known only after apply")
    for change in plan.get("exports") or []:
        readers = f" (read by {', '.join(change['readers'])})" if change.get("readers") else ""
        lines.append(f"  export {change['name']}: {change['change']}{readers}")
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


def render_outcomes(outcomes: Mapping[str, Mapping[str, Any]], status: str) -> str:
    lines = []
    for outcome in sorted(outcomes.values(), key=lambda o: (o.get("address", ""), o.get("action", ""))):
        line = f"  {outcome.get('status', '?'):<9} {outcome.get('kind', '')} {outcome.get('address', '')}"
        if outcome.get("error"):
            error = outcome["error"]
            line += f": {error.get('message', error) if isinstance(error, Mapping) else error}"
        elif outcome.get("message"):
            line += f": {outcome['message']}"
        lines.append(line)
    lines.append(f"Apply {status}.")
    return "\n".join(lines)


def render_row(row: Mapping[str, Any]) -> str:
    data = row.get("data") or {}
    lines = [f"{row.get('address')}  ({data.get('type', '?')})",
             f"  status: {data.get('status')}  pid: {data.get('pid')}  row_version: {row.get('row_version')}"]
    if data.get("origin"):
        origin = data["origin"]
        lines.append(f"  origin: {origin.get('file')}:{origin.get('line')}")
    for column in ("applied_inputs", "observed"):
        values = data.get(column)
        if isinstance(values, Mapping) and values:
            lines.append(f"  {column}:")
            for key in sorted(values):
                lines.append(f"    {key}: {fmt_value(values[key])}")
    if data.get("observed_at"):
        lines.append(f"  observed_at: {data['observed_at']} via {data.get('observed_via', '?')}")
    return "\n".join(lines)
