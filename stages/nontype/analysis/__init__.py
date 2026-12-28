"""Standalone C analyses shared by the command line and the stage."""

from pathlib import Path

from .heterogeneous_allocation import (
    Finding as HeterogeneousAllocation,
    analyze_allocations,
)
from .mixed_ownership import MixedOwnership, analyze_mixed_ownership
from .ownership_transfer import OwnershipTransfer, analyze_ownership_transfer
from .project import AnalysisError, load_project

__all__ = [
    "AnalysisError",
    "FAMILIES",
    "Finding",
    "MixedOwnership",
    "OwnershipTransfer",
    "analyze",
]

type Finding = HeterogeneousAllocation | MixedOwnership | OwnershipTransfer
FAMILIES = (
    HeterogeneousAllocation.family,
    MixedOwnership.family,
    OwnershipTransfer.family,
)


def analyze(
    project: Path,
    compile_commands: Path | None = None,
    *,
    families: tuple[str, ...] = FAMILIES,
) -> list[Finding]:
    if not families or set(families).difference(FAMILIES):
        raise AnalysisError(f"Invalid analysis families: {families}")
    source = load_project(project, compile_commands)
    findings: list[Finding] = []
    if HeterogeneousAllocation.family in families:
        findings.extend(analyze_allocations(source))
    if MixedOwnership.family in families:
        findings.extend(analyze_mixed_ownership(source))
    if OwnershipTransfer.family in families:
        findings.extend(analyze_ownership_transfer(source))
    return findings
