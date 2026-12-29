"""Standalone C analyses shared by the command line and the stage."""

from pathlib import Path

from .conflicting_pointer_arguments import (
    ConflictingPointerArguments,
    analyze_conflicting_pointer_arguments,
)
from .escaping_global_borrows import (
    EscapingGlobalBorrow,
    analyze_escaping_global_borrows,
)
from .fork import ForkCall, analyze_fork
from .heterogeneous_allocation import (
    Finding as HeterogeneousAllocation,
    analyze_allocations,
)
from .incompatible_function_pointers import (
    IncompatibleFunctionPointers,
    analyze_incompatible_function_pointers,
)
from .integer_to_pointer import IntegerToPointer, analyze_integer_to_pointer
from .interior import LOCAL, STORED, InteriorPointer, analyze_interiors
from .mixed_ownership import MixedOwnership, analyze_mixed_ownership
from .ownership_transfer import OwnershipTransfer, analyze_ownership_transfer
from .project import AnalysisError, load_project
from .shared_nodes import SharedNodes, analyze_shared_nodes
from .variadic import Variadic, analyze_variadic

__all__ = [
    "AnalysisError",
    "ConflictingPointerArguments",
    "EscapingGlobalBorrow",
    "FAMILIES",
    "Finding",
    "ForkCall",
    "IncompatibleFunctionPointers",
    "IntegerToPointer",
    "InteriorPointer",
    "MixedOwnership",
    "OwnershipTransfer",
    "SharedNodes",
    "Variadic",
    "analyze",
]

type Finding = (
    HeterogeneousAllocation
    | MixedOwnership
    | OwnershipTransfer
    | InteriorPointer
    | SharedNodes
    | EscapingGlobalBorrow
    | ConflictingPointerArguments
    | IntegerToPointer
    | Variadic
    | IncompatibleFunctionPointers
    | ForkCall
)
FAMILIES = (
    HeterogeneousAllocation.family,
    MixedOwnership.family,
    OwnershipTransfer.family,
    STORED,
    LOCAL,
    SharedNodes.family,
    EscapingGlobalBorrow.family,
    ConflictingPointerArguments.family,
    IntegerToPointer.family,
    Variadic.family,
    IncompatibleFunctionPointers.family,
    ForkCall.family,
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
    if STORED in families or LOCAL in families:
        findings.extend(analyze_interiors(source, families))
    if SharedNodes.family in families:
        findings.extend(analyze_shared_nodes(source))
    if EscapingGlobalBorrow.family in families:
        findings.extend(analyze_escaping_global_borrows(source))
    if ConflictingPointerArguments.family in families:
        findings.extend(analyze_conflicting_pointer_arguments(source))
    if IntegerToPointer.family in families:
        findings.extend(analyze_integer_to_pointer(source))
    if Variadic.family in families:
        findings.extend(analyze_variadic(source))
    if IncompatibleFunctionPointers.family in families:
        findings.extend(analyze_incompatible_function_pointers(source))
    if ForkCall.family in families:
        findings.extend(analyze_fork(source))
    return findings
