"""Inspect the storage layouts and ownership of a C executable project."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from analysis import FAMILIES, AnalysisError, analyze


def where(loc: dict) -> str:
    return f"{loc['file']}:{loc['line']}:{loc['column']} ({loc['function']})"


def describe(findings: list[dict]) -> str:
    lines = [f"Findings: {len(findings)}"]
    for f in findings:
        lines.append(f"\n{f['family']} — {f['description']}")
        if "bindings" in f:
            lines.append("  Bindings: " + ", ".join(f["bindings"]))
        else:
            lines.append("  Regions: " + ", ".join(f["regions"]))
            for site in f["allocation_sites"]:
                lines.append("  Allocation at " + where(site))
        for evidence in f["evidence"]:
            lines.append(f"  {where(evidence['location'])}: {evidence['detail']}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path, help="C project directory")
    parser.add_argument(
        "--compile-commands",
        type=Path,
        help="existing compile_commands.json (default: configure CMake in a temporary directory)",
    )
    parser.add_argument(
        "--family",
        action="append",
        choices=FAMILIES,
        help="select an analysis (repeatable, default: all)",
    )
    parser.add_argument("--json", action="store_true", help="report findings as JSON")
    args = parser.parse_args()
    try:
        findings = analyze(
            args.project, args.compile_commands, families=tuple(args.family or FAMILIES)
        )
    except AnalysisError as exc:
        parser.exit(1, f"Analysis failed: {exc}\n")
    records = [asdict(f) for f in findings]
    if args.json:
        print(json.dumps({"findings": records}, indent=2))
    else:
        print(describe(records))


if __name__ == "__main__":
    main()
