"""``bdz-registry`` / ``python -m buldoz_registry``.

::

    build --ns aws --version 2026.12.1 --out <dir> [--skip-invalid] LAYER...
    base  --type aws:AWS::SQS::Queue --point identity LAYER...
    show  --type aws:AWS::SQS::Queue LAYER...

LAYER = ``<layer>:<dir>`` (``generated``, ``curated``, ``extracted``,
``project``) or ``generated:cfn:<source>[,<source>…]`` for CloudFormation
resource schemas: directories and/or ``CloudformationSchema.zip`` archives,
the first source of a type wins. Exit 1 with one diagnostic per line when the
build fails. ``--skip-invalid`` leaves generated-only types with diagnostics
out of the bundle (printed as ``skipped:`` lines) instead of failing.
"""

from __future__ import annotations

import argparse
import json
import sys

from .build import BuildError, Layer, base_of, build, cfn_layer, load_layer, merge


def _layer(spec: str, ns: str) -> Layer:
    name, _, rest = spec.partition(":")
    if not rest:
        raise SystemExit(f"layer {spec!r}: expected <layer>:<dir>")
    if rest.startswith("cfn:"):
        if name != "generated":
            raise SystemExit("cfn: schemas only feed the generated layer")
        return cfn_layer(*rest[4:].split(","), ns=ns)
    return load_layer(name, rest)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bdz-registry", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p_build = sub.add_parser("build", help="merge layers into a bundle")
    p_build.add_argument("--ns", required=True)
    p_build.add_argument("--version", required=True)
    p_build.add_argument("--out", required=True)
    p_build.add_argument("--skip-invalid", action="store_true",
                         help="leave generated-only types with diagnostics out instead of failing")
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
    args = parser.parse_args(argv)

    layers = [_layer(spec, args.ns) for spec in args.layers]
    if args.command == "build":
        try:
            result = build(layers, ns=args.ns, version=args.version, out_dir=args.out,
                           skip_invalid=args.skip_invalid)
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
        print(f"{args.type}: no such type in these layers", file=sys.stderr)
        return 1
    print(json.dumps(entries[args.type], indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
