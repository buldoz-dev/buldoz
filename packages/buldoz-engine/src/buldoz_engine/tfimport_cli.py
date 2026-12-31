"""``bdz import terraform`` (13; docs/plan/tf-import.md, decided 12-31).

Reads a Terraform state and the converter's ``tf-address-map.json``, then
writes the stack's adoption file (``[project] adopt``, added to
``buldoz.toml`` when absent) and fills the empty account keys the map's
``accounts`` names. It never writes Terraform's state or the store, takes no
lock, and makes no cloud call but the state's one S3 ``GetObject``. The next
step is ``bdz plan --strict``: only adopts, each "the object matches the
program".

Exit: 0 written (or could be, ``--dry-run``); 1 error (state unreadable or
encrypted, map invalid, a tainted or deposed instance, an account key set to
another account); 3 written but something needs a human (or a secret, with
``--fail-on-secrets``).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .tfimport import TfImportError, accounts, fetch_state, import_state, state_source

__all__ = ["ADOPT_DEFAULT", "cmd_import_terraform", "set_config_key", "set_project_adopt"]

ADOPT_DEFAULT = "tf-import/{stack}.json"
_HEADER = re.compile(r"^\s*\[(?!\[)([^\]]+)\]\s*(?:#.*)?$")
_BARE = re.compile(r"^[A-Za-z0-9_-]+$")
_FILLED = "# filled by bdz import terraform from the Terraform state"


# --------------------------------------------------------------------------- buldoz.toml edits

def _section_name(header: str) -> str:
    return ".".join(part.strip().strip('"') for part in header.split("."))


def _toml_key(key: str) -> str:
    return key if _BARE.match(key) else json.dumps(key)


def _sections(lines: list[str]) -> dict[str, tuple[int, int]]:
    """Section name → (header line, end line exclusive)."""
    out: dict[str, tuple[int, int]] = {}
    current, start = None, 0
    for i, line in enumerate(lines):
        m = _HEADER.match(line)
        if m:
            if current is not None:
                out.setdefault(current, (start, i))
            current, start = _section_name(m.group(1)), i
    if current is not None:
        out.setdefault(current, (start, len(lines)))
    return out


def _set_in_section(text: str, section: str, key: str, line_text: str) -> str:
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    found = _sections(lines).get(section)
    key_line = re.compile(rf"^\s*(?:{re.escape(key)}|\"{re.escape(key)}\")\s*=")
    if found is None:
        return "".join(lines) + ("\n" if lines else "") + f"[{section}]\n{line_text}\n"
    start, end = found
    for i in range(start + 1, end):
        if key_line.match(lines[i]):
            lines[i] = line_text + "\n"
            return "".join(lines)
    lines.insert(start + 1, line_text + "\n")
    return "".join(lines)


def _lookup(doc: Mapping[str, Any], path: list[str]) -> Any:
    for part in path:
        if not isinstance(doc, Mapping) or part not in doc:
            return None
        doc = doc[part]
    return doc


def set_config_key(text: str, key: str, value: str, env: str | None) -> str:
    """``buldoz.toml`` with config ``key`` = ``value``: in ``[config]``, or
    in ``[env.<env>.config]`` when ``env`` is set (where that stack reads
    it). Comments elsewhere are kept. Raises ValueError when the edit cannot
    be made safely (an inline ``config = {…}`` table there)."""
    section = "config" if env is None else f"env.{env}.config"
    new = _set_in_section(text, section, key, f"{_toml_key(key)} = {json.dumps(value)}  {_FILLED}")
    try:
        doc = tomllib.loads(new)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"[{section}] {key}: cannot be written safely ({exc}): set it by hand") from None
    if _lookup(doc, [*section.split("."), key]) != value:
        raise ValueError(f"[{section}] {key}: cannot be written safely: set it by hand")
    return new


def set_project_adopt(text: str, value: str = ADOPT_DEFAULT) -> str:
    """``buldoz.toml`` with ``[project] adopt = value``."""
    new = _set_in_section(text, "project", "adopt", f"adopt = {json.dumps(value)}  # the stack's adoption "
                          "file (bdz import terraform)")
    if _lookup(tomllib.loads(new), ["project", "adopt"]) != value:
        raise ValueError("[project] adopt: cannot be written safely: set it by hand")
    return new


# --------------------------------------------------------------------------- bundles

def _tfmap_bundles(project: Any, extra: list[str], address_map: Mapping[str, Any]) -> dict[str, Any]:
    """ns → Bundle for reading tfmaps (backend facts, account_from): the
    project's pins, ``--registries ns=path``, and for a namespace of the
    map's ``tfmaps`` the project does not pin, the bundle its installed
    provider package ``buldoz_<ns>`` ships (located, never imported)."""
    from buldoz_core.registry import Bundle

    out: dict[str, Any] = {}
    for ns in sorted(address_map.get("tfmaps") or {}):
        if ns in project.registries:
            continue
        spec = importlib.util.find_spec(f"buldoz_{ns}")
        if spec is not None and spec.submodule_search_locations:
            shipped = Path(list(spec.submodule_search_locations)[0]) / "bundle"
            if (shipped / "manifest.json").is_file():
                out[ns] = Bundle.open(shipped)
    for item in extra:
        ns, sep, path = item.partition("=")
        if not sep or not ns or not path:
            raise TfImportError("import.usage", f"--registries {item!r}: expected <ns>=<bundle directory>")
        out[ns] = Bundle.open(Path(path))
    return out


# --------------------------------------------------------------------------- the command

def _report_text(out: Any, report: Mapping[str, Any]) -> None:
    st = report["state"]
    out.text(f"Terraform state: {report['source']} (serial {st['serial']}, Terraform {st['terraform_version']})")
    s = report["summary"]
    sources: dict[str, int] = {}
    for a in report["adoptions"].values():
        sources[a["source"]] = sources.get(a["source"], 0) + 1
    by = ", ".join(f"{k} {v}" for k, v in sorted(sources.items()))
    out.text(f"Adopted: {s['adopted']} of {s['instances']} instance(s) as {s['nodes']} node(s)"
             f"{' (' + by + ')' if by else ''}; folded {s['folded']}; skipped {s['skipped']}")
    for a in report["accounts"]:
        out.text(f"Account {a['key']}: {a['outcome']}" + (f" (from {', '.join(a['sources'])})" if a["sources"] else ""))
    for w in report["warnings"]:
        out.text(f"warning: {w}")
    if report["needs_human"]:
        out.text(f"Needs a human ({len(report['needs_human'])}):")
        for f in report["needs_human"]:
            out.text(f"  {f['kind']}: {f['message']}")
    if report["secrets"]:
        out.text(f"Secrets read from plaintext state ({len(report['secrets'])}): rotate each at its source "
                 "(nothing was copied), then purge the state's old versions:")
        for item in report["secrets"]:
            out.text(f"  {item['tf']}: {', '.join(item['paths'])}" if "tf" in item else f"  output {item['output']}")


def cmd_import_terraform(args: argparse.Namespace, out: Any) -> int:
    from buldoz_core.registry import Bundle

    from .adopt_file import write_adoption_file
    from .cli import EXIT_OK, EXIT_STRICT, CliError, _project
    from .config import CONFIG_FILE

    project = _project(args)
    map_path = Path(args.map) if args.map else project.root / "tf-address-map.json"
    try:
        map_bytes = map_path.read_bytes()
        address_map = json.loads(map_bytes)
    except (OSError, ValueError) as exc:
        raise CliError(f"{map_path}: {exc} (bdz convert writes tf-address-map.json next to the program)") from None
    try:
        bundles = {ns: Bundle.open(path) for ns, path in project.registries.items()}
        source = state_source(args.state, address_map, map_path.resolve().parent, workspace=args.workspace)
        state = fetch_state(source)
        result = import_state(state, address_map, bundles)
        tfmaps: dict[str, Any] = {}
        for bundle in [*bundles.values(), *_tfmap_bundles(project, args.registries or [], address_map).values()]:
            tfmap = bundle.tfmap()
            if tfmap is not None:
                tfmaps.setdefault(tfmap.provider, tfmap)
        answers = accounts(result, address_map, tfmaps)
    except TfImportError as exc:
        raise CliError(str(exc)) from None

    refused = [f for f in result.needs_human if f.kind in ("tainted", "deposed")]
    if refused:  # ◆9: Terraform has unfinished work on these objects
        for f in refused:
            out.error(f.message)
        raise CliError(f"{len(refused)} tainted or deposed instance(s): let Terraform finish (terraform apply, "
                       "or terraform untaint an object that is fine), then import again; nothing was written")

    toml_path = project.root / CONFIG_FILE
    toml_text = toml_path.read_text("utf-8")
    new_text = toml_text
    account_rows: list[dict[str, Any]] = []
    problems: list[dict[str, Any]] = []
    for answer in answers:
        row: dict[str, Any] = {"key": answer.key, "backends": list(answer.backends), "sources": list(answer.sources)}
        current = project.config.get(answer.key)
        if answer.account is None:
            if current not in (None, ""):
                row["outcome"] = "set already"
            else:
                row["outcome"] = "not filled"
                problems.append({"kind": "account", "tf": answer.key, "message": answer.problem})
        elif current not in (None, ""):
            if str(current) != answer.account:
                raise CliError(f"config {answer.key} is set to another account than the one this state's "
                               f"{', '.join(answer.sources)} live in: wrong workspace or backend? (never "
                               "overwritten; nothing was written)")
            row["outcome"] = "set already, matches"
        else:
            try:
                new_text = set_config_key(new_text, answer.key, answer.account, project.env)
            except ValueError as exc:
                row["outcome"] = "not filled"
                problems.append({"kind": "account", "tf": answer.key, "message": str(exc)})
            else:
                row["outcome"] = "filled"
        account_rows.append(row)

    adopt_path = project.adopt_file or project.root / ADOPT_DEFAULT.replace("{stack}", project.stack)
    if project.adopt_file is None:
        new_text = set_project_adopt(new_text)
    try:
        shown_adopt = str(adopt_path.relative_to(project.root))
    except ValueError:
        shown_adopt = str(adopt_path)
    doc = {
        "adopt_file_version": 1,
        "stack": project.stack,
        "source": {"kind": "terraform", "state": source.shown, "lineage": state.lineage, "serial": state.serial,
                   "terraform_version": state.terraform_version,
                   "address_map": "sha256:" + hashlib.sha256(map_bytes).hexdigest()},
        "adopt": {a: {k: v for k, v in x.to_json().items() if k != "source"} for a, x in result.adoptions.items()},
    }
    report = result.report()
    report["source"] = source.shown
    report["accounts"] = account_rows
    report["needs_human"] = report["needs_human"] + problems
    report["adoption_file"] = shown_adopt
    report["dry_run"] = bool(args.dry_run)
    if not args.dry_run:
        if result.adoptions or adopt_path.is_file():
            write_adoption_file(adopt_path, doc)
        if new_text != toml_text:
            toml_path.write_text(new_text, "utf-8")
    if args.report:
        Path(args.report).write_text(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                                     "utf-8")
    needs_human = bool(report["needs_human"])
    secrets = bool(report["secrets"]) and args.fail_on_secrets
    if out.json:
        out.event("import.report", **report, adoption=doc if args.dry_run else None)
    else:
        _report_text(out, report)
        verb = "Would write" if args.dry_run else "Wrote"
        edits = (["[project] adopt"] if project.adopt_file is None else []) + \
            [r["key"] for r in account_rows if r["outcome"] == "filled"]
        out.text(f"{verb} {shown_adopt} ({len(result.adoptions)} adoption(s))"
                 + (f"; {CONFIG_FILE}: {', '.join(edits)}" if edits else ""))
        if args.dry_run:
            out.text(json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False))
        out.text("Next: bdz plan --strict (only adopts, each \"the object matches the program\"), then bdz apply. "
                 "Do not run terraform apply from now on; after the first bdz apply, terraform state rm every "
                 "address (or archive the state) and purge the state's old versions.")
    return EXIT_STRICT if needs_human or secrets else EXIT_OK
