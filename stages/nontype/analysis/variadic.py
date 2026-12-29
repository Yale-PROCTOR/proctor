"""Find reachable C function definitions accepting ... or va_list."""

from collections import defaultdict
from dataclasses import dataclass

from clang.cindex import CursorKind as K, Type, TypeKind as T

from .project import Evidence, Location, Project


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
    ]
