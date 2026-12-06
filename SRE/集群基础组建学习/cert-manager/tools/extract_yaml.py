#!/usr/bin/env python3
"""Extract the redacted YAML snapshots embedded in the SG10 cert-manager HTML.

The HTML report keeps all 333 collected objects in a JSON array inside:

    <script id="embedded-yaml-data" type="application/json">...</script>

This tool is intentionally dependency-free (Python 3 standard library only).
It does not talk to a cluster and it does not decrypt or invent anything.

Examples
--------
List object counts by kind:

    python3 tools/extract_yaml.py --list

Print a single object:

    python3 tools/extract_yaml.py --kind Certificate --namespace reposilite \
        --name reposilite --stdout

Dump every Certificate to a directory:

    python3 tools/extract_yaml.py --kind Certificate --out /tmp/certificates

Dump the five cert-manager control-plane resources:

    python3 tools/extract_yaml.py --kind Deployment --namespace cert-manager \
        --out /tmp/cert-manager-deployments

Notes
-----
* The embedded YAML keeps live status, UID, resourceVersion and timestamps.
  It is an analysis snapshot, **not** an applyable manifest. The author still
  needs to clean metadata/status and restore redacted values.
* `[REDACTED]` markers are part of the source snapshot. This tool never
  attempts to recover them.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path


DEFAULT_HTML = Path(__file__).resolve().parents[1] / "sg10-cert-manager-overview.html"
SCRIPT_RE = re.compile(
    r'<script[^>]*id="embedded-yaml-data"[^>]*>(.*?)</script>', re.S
)


def load_objects(html_path: Path) -> list[list[str]]:
    """Return the raw [kind, namespace, name, yaml] rows from the report."""
    text = html_path.read_text(encoding="utf-8")
    match = SCRIPT_RE.search(text)
    if not match:
        raise SystemExit(
            f"embedded-yaml-data not found in {html_path}; "
            "is this the SG10 cert-manager report?"
        )
    data = json.loads(match.group(1))
    if not isinstance(data, list):
        raise SystemExit("embedded-yaml-data is not a JSON array")
    for row in data:
        if not (isinstance(row, list) and len(row) == 4):
            raise SystemExit(f"unexpected row shape: {row!r}")
    return data


def strip_top_level_status(yaml_text: str) -> str:
    """Remove a top-level `status:` block, keeping the rest byte-for-byte."""
    out: list[str] = []
    skipping = False
    for line in yaml_text.splitlines(keepends=True):
        if not skipping and line.startswith("status:"):
            skipping = True
            continue
        if skipping:
            # A new top-level key starts at column 0 and is not a comment/blank.
            if line[:1] not in ("", " ", "\t", "#") and ":" in line:
                skipping = False
            else:
                continue
        out.append(line)
    return "".join(out)


def safe_name(kind: str, namespace: str, name: str) -> str:
    raw = f"{kind}__{namespace or '_cluster'}__{name}.yaml"
    return re.sub(r"[^A-Za-z0-9._-]+", "_", raw)


def matches(value: str, expected: str | None, use_regex: bool) -> bool:
    if expected is None:
        return True
    if use_regex:
        return re.search(expected, value) is not None
    return value == expected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Extract redacted YAML objects from the SG10 cert-manager HTML report."
    )
    parser.add_argument(
        "--html",
        type=Path,
        default=DEFAULT_HTML,
        help=f"path to the report HTML (default: {DEFAULT_HTML})",
    )
    parser.add_argument("--kind", help="exact kind, e.g. Certificate")
    parser.add_argument("--namespace", help="exact namespace; use '' for cluster-scoped")
    parser.add_argument("--name", help="exact object name")
    parser.add_argument(
        "--regex", action="store_true", help="treat --kind/--namespace/--name as regexes"
    )
    parser.add_argument("--list", action="store_true", help="print counts by kind and exit")
    parser.add_argument("--out", type=Path, help="directory to write matching objects")
    parser.add_argument("--stdout", action="store_true", help="print matching objects")
    parser.add_argument(
        "--no-status", action="store_true", help="drop the top-level status block"
    )
    parser.add_argument("--limit", type=int, help="stop after N matches")
    args = parser.parse_args(argv)

    if not args.html.exists():
        raise SystemExit(f"HTML not found: {args.html}")

    rows = load_objects(args.html)

    if args.list:
        counts = Counter(row[0] for row in rows)
        print(f"total objects: {len(rows)}")
        for kind, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
            print(f"{count:>4}  {kind}")
        return 0

    selected = [
        row
        for row in rows
        if matches(row[0], args.kind, args.regex)
        and matches(row[1], args.namespace, args.regex)
        and matches(row[2], args.name, args.regex)
    ]
    if args.limit is not None:
        selected = selected[: args.limit]

    if not selected:
        print("no matching objects", file=sys.stderr)
        return 1

    if not args.out and not args.stdout:
        print(f"{len(selected)} matching object(s):")
        for kind, namespace, name, _ in selected:
            print(f"  {kind:<28} {namespace or '-':<22} {name}")
        print("\nUse --stdout or --out DIR to extract.")
        return 0

    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        for kind, namespace, name, yaml_text in selected:
            if args.no_status:
                yaml_text = strip_top_level_status(yaml_text)
            path = args.out / safe_name(kind, namespace, name)
            path.write_text(yaml_text, encoding="utf-8")
        print(f"wrote {len(selected)} object(s) to {args.out}")

    if args.stdout:
        for kind, namespace, name, yaml_text in selected:
            if args.no_status:
                yaml_text = strip_top_level_status(yaml_text)
            print(f"# --- {kind} {namespace or '-'}/{name} ---")
            print(yaml_text.rstrip())
            print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
