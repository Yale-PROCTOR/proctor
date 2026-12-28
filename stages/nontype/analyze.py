"""Inspect the storage layouts and ownership of a C executable project."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from analysis import (
    FAMILIES,
    AnalysisError,
    InteriorPointer,
    MixedOwnership,
    OwnershipTransfer,
    SharedNodes,
    analyze,
)
from analysis.project import Location


def where(loc: Location) -> str:
    return f"{loc.file}:{loc.line}:{loc.column} ({loc.function})"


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
    if args.json:
        print(json.dumps({"findings": [asdict(f) for f in findings]}, indent=2))
        return
    print(f"Findings: {len(findings)}")
    for f in findings:
        print(f"\n{f.family} — {f.description}")
        if isinstance(
            f, (MixedOwnership, OwnershipTransfer, InteriorPointer, SharedNodes)
        ):
            print("  Bindings: " + ", ".join(f.bindings))
        else:
            print("  Regions: " + ", ".join(f.regions))
            for site in f.allocation_sites:
                print("  Allocation at " + where(site))
        for evidence in f.evidence:
            print(f"  {where(evidence.location)}: {evidence.detail}")


if __name__ == "__main__":
    main()
