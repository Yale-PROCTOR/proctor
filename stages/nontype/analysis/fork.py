"""Find direct calls to fork and vfork in reachable C code."""

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass

from clang.cindex import Cursor, CursorKind as K, LinkageKind

from .project import Evidence, Location, Project, integer_constant, operator, symbol


@dataclass(frozen=True)
class ForkCall:
    description: str
    bindings: tuple[str, ...]
    evidence: tuple[Evidence, ...]
    family: str = "fork"


def _calls(node: Cursor) -> Iterator[Cursor]:
    # A constant sizeof does not evaluate its operand.
    if node.kind == K.CXX_UNARY_EXPR and integer_constant(node) is not None:
        return
    if node.kind == K.CALL_EXPR:
        yield node
    for child in node.get_children():
        yield from _calls(child)


def _callee(call: Cursor) -> Cursor | None:
    # Clang leaves call.referenced empty for expressions such as (fork)().
    if target := call.referenced:
        return target
    expr = next(call.get_children(), None)
    while expr and expr.kind in (
        K.UNEXPOSED_EXPR,
        K.PAREN_EXPR,
        K.CSTYLE_CAST_EXPR,
        K.UNARY_OPERATOR,
    ):
        if expr.kind == K.UNARY_OPERATOR and operator(expr) not in ("&", "*"):
            return None
        operands = [c for c in expr.get_children() if c.kind.is_expression()]
        if len(operands) != 1:
            return None
        expr = operands[0]
    return expr.referenced if expr and expr.kind == K.DECL_REF_EXPR else None


def analyze_fork(project: Project) -> list[ForkCall]:
    defined = {symbol(fn) for fn in project.functions}
    findings = set()
    for fn in project.functions:
        # Distinguish calls expanded by one macro while merging copies of
        # the same header function included in multiple translation units.
        occurrences: Counter[Location] = Counter()
        for call in _calls(fn):
            target = _callee(call)
            if (
                not target
                or target.kind != K.FUNCTION_DECL
                or target.linkage != LinkageKind.EXTERNAL
                or (name := target.mangled_name) not in ("fork", "vfork")
                or symbol(target) in defined
                or any(call.get_arguments())
            ):
                continue
            loc = project.location(call, fn)
            occurrences[loc] += 1
            detail = f"Direct call to {name}()"
            if occurrences[loc] > 1:
                detail += f" (call {occurrences[loc]} at this location)"
            findings.add(
                ForkCall(
                    "Fork-based process creation", (name,), (Evidence(loc, detail),)
                )
            )
    return sorted(findings, key=lambda f: f.evidence)
