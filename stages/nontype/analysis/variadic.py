"""Find variadic interfaces and erased arguments to runtime formats."""

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass

from clang.cindex import Cursor, CursorKind as K, Type, TypeKind as T

from .project import (
    Evidence,
    Location,
    Project,
    integer_constant,
    operator,
    symbol,
    unwrap,
)


@dataclass(frozen=True)
class Variadic:
    description: str
    bindings: tuple[str, ...]
    evidence: tuple[Evidence, ...]
    family: str = "variadic"


def _va_list(ty: Type) -> bool:
    # Follow typedefs before canonicalizing. On some targets the underlying
    # type of va_list is indistinguishable from an ordinary char pointer.
    while True:
        if ty.kind == T.UNEXPOSED:
            ty = ty.get_canonical()
        if ty.kind == T.POINTER:
            ty = ty.get_pointee()
        elif ty.kind in (T.CONSTANTARRAY, T.INCOMPLETEARRAY, T.VARIABLEARRAY):
            ty = ty.element_type
        elif (decl := ty.get_declaration()).kind == K.TYPEDEF_DECL:
            if decl.spelling in ("va_list", "__gnuc_va_list", "__builtin_va_list"):
                return True
            ty = decl.underlying_typedef_type
        else:
            # On x86-64, adjustment of the array parameter can leave just
            # a pointer to Clang's implicit struct, with no typedef left.
            return (
                decl.kind == K.STRUCT_DECL
                and decl.spelling == "__va_list_tag"
                and decl.location.file is None
            )


_PRINT = {
    "printf",
    "fprintf",
    "sprintf",
    "snprintf",
    "asprintf",
    "dprintf",
    "wprintf",
    "fwprintf",
    "swprintf",
}
_MESSAGES = {"gettext", "dgettext", "dcgettext", "ngettext", "dngettext", "dcngettext"}


def _base(expr: Cursor) -> Cursor | None:
    expr = unwrap(expr)
    if (expr.kind == K.UNARY_OPERATOR and operator(expr) in ("++", "--")) or (
        expr.kind == K.BINARY_OPERATOR and operator(expr) in ("+", "-")
    ):
        expr = unwrap(next(expr.get_children()))
    return expr.referenced if expr.kind == K.DECL_REF_EXPR else None


def _element(expr: Cursor) -> tuple[Cursor, int | None] | None:
    if expr.kind == K.ARRAY_SUBSCRIPT_EXPR:
        base, offset = expr.get_children()
        index = integer_constant(offset)
    elif expr.kind == K.UNARY_OPERATOR and operator(expr) == "*":
        base = unwrap(next(expr.get_children()))
        index = 0 if base.kind == K.DECL_REF_EXPR else None
    else:
        return None
    decl = _base(base)
    return (decl, index) if decl else None


def _mixed_arguments(
    fn: Cursor, fmt: Cursor, args: list[Cursor], functions: dict[str, Cursor]
) -> list[int]:
    width = fmt.type.get_size()

    def word(expr: Cursor) -> bool:
        ty = expr.type.get_canonical()
        return bool(
            T.UINT.value <= ty.kind.value <= T.INT128.value and ty.get_size() == width
        )

    # A conversion to a different integer kind can select a numeric type.
    # Recasting to the same word type through a typedef leaves roles erased.
    words = {
        i: arg
        for i, arg in enumerate(args, 1)
        if word(arg)
        and arg.type.get_canonical().kind == unwrap(arg).type.get_canonical().kind
    }
    if not words:
        return []

    # Keep fixed slots distinct. A cursor write or a variable subscript may
    # supply any slot, including through a pointer into the same buffer.
    values: dict[Cursor, list[Cursor]] = defaultdict(list)
    stores: dict[Cursor, list[tuple[int | None, Cursor]]] = defaultdict(list)
    for node in fn.walk_preorder():
        if node.kind == K.VAR_DECL:
            children = list(node.get_children())
            if children and children[-1].kind.is_expression():
                values[node].append(children[-1])
        elif node.kind == K.BINARY_OPERATOR and operator(node) == "=":
            target, value = node.get_children()
            target = unwrap(target)
            if target.kind == K.DECL_REF_EXPR:
                values[target.referenced].append(value)
            elif word(target) and (slot := _element(target)):
                base, index = slot
                stores[base].append((index, value))

    def origins(arg: Cursor, *, message: bool = False) -> Iterator[Cursor]:
        pending = [arg]
        seen = set()
        while pending:
            expr = unwrap(pending.pop())
            if expr in seen:
                continue
            seen.add(expr)
            sources = []
            if expr.kind == K.CONDITIONAL_OPERATOR:
                sources = list(expr.get_children())[1:]
            elif expr.kind == K.DECL_REF_EXPR and (message or word(expr)):
                sources = values[expr.referenced]
            elif not message and word(expr):
                if expr.kind == K.CALL_EXPR and expr.referenced:
                    if helper := functions.get(symbol(expr.referenced)):
                        for node in helper.walk_preorder():
                            if node.kind == K.RETURN_STMT:
                                sources.extend(node.get_children())
                elif slot := _element(expr):
                    base, index = slot
                    for alias in (base, *map(_base, values[base])):
                        for dest, value in stores.get(alias, ()):
                            if index is None or dest is None or dest == index:
                                sources.append(value)
            if sources:
                pending.extend(sources)
            else:
                yield expr

    if all(
        x.kind == K.STRING_LITERAL
        or (x.kind == K.CALL_EXPR and x.spelling in _MESSAGES)
        for x in origins(fmt, message=True)
    ):
        return []

    # Merely sharing storage with the format says nothing about a trailing
    # value's role. Require evidence of both pointer and numeric origins.
    def mixed(arg: Cursor) -> bool:
        types = {x.type.get_canonical().kind for x in origins(arg)}
        return bool(types & {T.POINTER, T.CONSTANTARRAY}) and any(
            T.BOOL.value <= t.value <= T.INT128.value or t == T.ENUM for t in types
        )

    return [i for i, arg in words.items() if mixed(arg)]


def _format_calls(project: Project) -> list[Variadic]:
    functions = {symbol(fn): fn for fn in project.functions}
    findings = set()
    for fn in project.functions:
        for call in fn.walk_preorder():
            if call.kind != K.CALL_EXPR or call.spelling not in _PRINT:
                continue
            target = call.referenced
            if (
                not target
                or target.kind != K.FUNCTION_DECL
                or symbol(target) in functions
            ):
                continue
            fixed = len(list(target.get_arguments()))
            args = list(call.get_arguments())
            if not fixed or len(args) <= fixed:
                continue
            fmt = args[fixed - 1]
            if unwrap(fmt).kind == K.STRING_LITERAL:
                continue
            mixed = _mixed_arguments(fn, fmt, args[fixed:], functions)
            if mixed:
                loc = project.location(call, fn)
                label = "argument" if len(mixed) == 1 else "arguments"
                detail = (
                    f"{call.spelling} may pass numbers or addresses as integer "
                    f"words in trailing {label} {', '.join(map(str, mixed))}"
                )
                findings.add(
                    Variadic(
                        "Runtime format with erased argument types",
                        (fn.spelling, call.spelling),
                        (Evidence(loc, detail),),
                    )
                )
    return sorted(findings, key=lambda f: f.evidence)


def analyze_variadic(project: Project) -> list[Variadic]:
    # Coalesce copies of one header definition across translation units.
    sites: dict[Location, set[Evidence]] = defaultdict(set)
    for fn in project.functions:
        if fn.type.kind == T.FUNCTIONPROTO and fn.type.is_function_variadic():
            loc = project.location(fn, fn)
            sites[loc].add(Evidence(loc, "Function accepts trailing arguments (...)"))
        for i, param in enumerate(fn.get_arguments(), 1):
            if _va_list(param.type):
                name = param.spelling or f"#{i}"
                sites[project.location(fn, fn)].add(
                    Evidence(
                        project.location(param, fn),
                        f"Parameter {name} uses va_list ({param.type.spelling})",
                    )
                )
    return [
        Variadic(
            "User-defined variadic interface",
            (loc.function,),
            tuple(sorted(sites[loc])),
        )
        for loc in sorted(sites)
    ] + _format_calls(project)
