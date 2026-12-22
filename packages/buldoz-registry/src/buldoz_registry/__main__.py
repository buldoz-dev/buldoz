"""``bdz-registry`` / ``python -m buldoz_registry``.

::

    build   --ns aws --version 2026.12.1 --out <dir> [--skip-invalid] [--tfmap <provider>=<dir>] LAYER...
    base    --type aws:AWS::SQS::Queue --point identity LAYER...
    show    --type aws:AWS::SQS::Queue LAYER...
    record  --source <registry address> --version <v> --licence <SPDX> --out <file.json[.gz]> -- COMMAND...
    overlay --bundle <dir> --base <base.json> --out <kind>.json

LAYER = ``<layer>:<dir>`` (``generated``, ``curated``, ``extracted``,
``project``), ``generated:cfn:<source>[,<source>…]`` for CloudFormation
resource schemas: directories and/or ``CloudformationSchema.zip`` archives,
the first source of a type wins, or ``generated:tfplugin:<recording>`` for a
Terraform provider's schema answers recorded by ``record`` (types
``<ns>:<tf type>``, functions ``<ns>::<name>``). A layer directory may hold
function overlays (``function:`` instead of ``type:``); ``base`` and
``show`` take a function ref as ``--type``. Exit 1 with one diagnostic per line when the build
fails. ``--skip-invalid`` leaves generated-only types with diagnostics out of
the bundle (printed as ``skipped:`` lines) instead of failing.
``--tfmap hashicorp/aws=registry/aws/terraform`` compiles that directory's
per-type files (``<tf type>.yaml``, data sources in ``data/``) into the
bundle's ``tfmap.json`` (11 § Terraform map).

``record`` launches a plain provider (``COMMAND``, e.g. the installed
``terraform-provider-aws``), asks its ``GetProviderSchema``,
``GetMetadata``, ``GetResourceIdentitySchemas`` and ``GetFunctions`` once
and writes them as a recording, the input of ``generated:tfplugin:``. ``overlay`` writes the
plain-provider overlay of a bundle (05 § Plain-provider overlay): the
provider-wide keys from ``--base``, one ``types`` entry per bundle type.
"""

from __future__ import annotations

import argparse
import json
import sys

from buldoz_engine.function_entries import type_refs

from .build import BuildError, Layer, base_of, build, cfn_layer, load_layer, merge, tfplugin_layer
from .tfmap import load_tfmap


def _layer(spec: str, ns: str) -> Layer:
    name, _, rest = spec.partition(":")
    if not rest:
        raise SystemExit(f"layer {spec!r}: expected <layer>:<dir>")
    if rest.startswith("cfn:"):
        if name != "generated":
            raise SystemExit("cfn: schemas only feed the generated layer")
        return cfn_layer(*rest[4:].split(","), ns=ns)
    if rest.startswith("tfplugin:"):
        if name != "generated":
            raise SystemExit("tfplugin: recordings only feed the generated layer")
        return tfplugin_layer(rest[len("tfplugin:"):], ns=ns)
    return load_layer(name, rest)


def _record(args: argparse.Namespace) -> int:
    from .tfplugin import fetch, record, write_recording

    command = [c for c in args.provider_command if c != "--"]
    if not command:
        print("record: the provider command is missing (after --)", file=sys.stderr)
        return 2
    doc = record(fetch(command), provider=args.source, version=args.version, licence=args.licence)
    write_recording(args.out, doc)
    functions = len((doc.get("GetFunctions") or {}).get("functions") or {})
    print(f"{args.out}: {len((doc['GetProviderSchema'] or {}).get('resource_schemas') or {})} resource types, "
          f"{functions} functions")
    return 0


def _overlay(args: argparse.Namespace) -> int:
    from buldoz_core.registry import Bundle

    from .tfplugin import plain_overlay

    bundle = Bundle.open(args.bundle)
    base = json.loads(open(args.base, encoding="utf-8").read())
    try:
        overlay = plain_overlay({t: bundle.entry(t) for t in type_refs(bundle.index)}, base)
    except ValueError as exc:
        print(f"overlay: {exc}", file=sys.stderr)
        return 1
    with open(args.out, "w", encoding="utf-8") as out:
        out.write(json.dumps(overlay, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bdz-registry", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p_build = sub.add_parser("build", help="merge layers into a bundle")
    p_build.add_argument("--ns", required=True)
    p_build.add_argument("--version", required=True)
    p_build.add_argument("--out", required=True)
    p_build.add_argument("--skip-invalid", action="store_true",
                         help="leave generated-only types with diagnostics out instead of failing")
    p_build.add_argument("--backend-default", action="append", default=[], metavar="KEY=VALUE",
                         help="a backend config default front-ends apply (manifest backend_defaults), "
                              "e.g. partition=aws; repeatable")
    p_build.add_argument("--tfmap", metavar="PROVIDER=DIR",
                         help="the Terraform map: a provider (namespace/type, e.g. hashicorp/aws) and the "
                              "directory of its per-type files")
    p_build.add_argument("layers", nargs="+")
    p_base = sub.add_parser("base", help="print override.base for a merge point")
    p_base.add_argument("--ns", default="aws")
    p_base.add_argument("--type", required=True)
    p_base.add_argument("--point", required=True, help="a top-level field (identity) or properties/<pointer>")
    p_base.add_argument("layers", nargs="+")
    p_show = sub.add_parser("show", help="print the merged entry of a type (no checks)")
    p_show.add_argument("--ns", default="aws")
    p_show.add_argument("--type", required=True)
    p_show.add_argument("layers", nargs="+")
    p_record = sub.add_parser("record", help="record a plain provider's schema answers")
    p_record.add_argument("--source", required=True, help="registry address, e.g. registry.opentofu.org/hashicorp/aws")
    p_record.add_argument("--version", required=True)
    p_record.add_argument("--licence", required=True, help="the provider's licence (SPDX id), e.g. MPL-2.0")
    p_record.add_argument("--out", required=True)
    p_record.add_argument("provider_command", nargs=argparse.REMAINDER)
    p_overlay = sub.add_parser("overlay", help="the plain-provider overlay of a bundle")
    p_overlay.add_argument("--bundle", required=True)
    p_overlay.add_argument("--base", required=True, help="provider-wide keys and curated type keys (JSON)")
    p_overlay.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    if args.command == "record":
        return _record(args)
    if args.command == "overlay":
        return _overlay(args)

    layers = [_layer(spec, args.ns) for spec in args.layers]
    if args.command == "build":
        defaults = {}
        for item in args.backend_default:
            key, eq, value = item.partition("=")
            if not eq or not key:
                raise SystemExit(f"--backend-default {item!r}: expected KEY=VALUE")
            defaults[key] = value
        tfmap = None
        if args.tfmap:
            provider, eq, directory = args.tfmap.partition("=")
            if not eq or not provider or not directory:
                raise SystemExit(f"--tfmap {args.tfmap!r}: expected PROVIDER=DIR")
            tfmap = load_tfmap(provider, directory)
        try:
            result = build(layers, ns=args.ns, version=args.version, out_dir=args.out,
                           skip_invalid=args.skip_invalid, backend_defaults=defaults or None, tfmap=tfmap)
        except BuildError as exc:
            for diag in exc.diagnostics:
                print(diag, file=sys.stderr)
            return 1
        for note in result.notes:
            print(f"note: {note}", file=sys.stderr)
        for type_name, reasons in result.skipped.items():
            print(f"skipped: {type_name}: {'; '.join(reasons)}", file=sys.stderr)
        print(result.root)
        return 0
    if args.command == "base":
        base = base_of(layers, args.type, args.point)
        if base is None:
            print(f"{args.type} {args.point}: not set by these layers", file=sys.stderr)
            return 1
        print(base)
        return 0
    entries, _, _ = merge(layers)
    if args.type not in entries:
        print(f"{args.type}: no such type or function in these layers", file=sys.stderr)
        return 1
    print(json.dumps(entries[args.type], indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
