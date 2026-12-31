"""Find reachable conversions and unions of incompatible C function pointers."""

from collections import Counter
from dataclasses import dataclass
from itertools import combinations

from clang.cindex import Cursor, CursorKind as K, Type, TypeKind as T, conf

from .project import Evidence, Location, Project


@dataclass(frozen=True)
class IncompatibleFunctionPointers:
    description: str
    bindings: tuple[str, ...]
    evidence: tuple[Evidence, ...]
    family: str = "incompatible_function_pointers"


_FUNCTIONS = (T.FUNCTIONPROTO, T.FUNCTIONNOPROTO)
_ARRAYS = (T.CONSTANTARRAY, T.INCOMPLETEARRAY, T.VARIABLEARRAY)


def _compatible(a: Type, b: Type) -> bool:
    # Canonical types resolve typedefs. Ignore qualifiers at every depth
    # without conflating different records, integer types or pointer levels.
    if a == b:
        return True
    if a.kind == b.kind == T.POINTER:
        return _compatible(a.get_pointee(), b.get_pointee())
    if a.kind in _ARRAYS and b.kind in _ARRAYS:
        if a.kind == b.kind == T.CONSTANTARRAY and a.element_count != b.element_count:
            return False
        return _compatible(a.element_type, b.element_type)
    if a.kind in _FUNCTIONS and b.kind in _FUNCTIONS:
        convention = conf.lib.clang_getFunctionTypeCallingConv
        if convention(a) != convention(b) or not _compatible(
            a.get_result(), b.get_result()
        ):
            return False
        if a.kind == b.kind == T.FUNCTIONNOPROTO:
            return True
        if a.kind != b.kind:
            # A C declaration with unspecified parameters can match a
            # prototype whose arguments survive default argument promotions.
            proto = a if a.kind == T.FUNCTIONPROTO else b
            promoted = (
                T.BOOL,
                T.CHAR_U,
                T.CHAR_S,
                T.UCHAR,
                T.SCHAR,
                T.SHORT,
                T.USHORT,
                T.FLOAT,
            )
            return not proto.is_function_variadic() and all(
                t.kind not in promoted for t in proto.argument_types()
            )
        left, right = a.argument_types(), b.argument_types()
        return (
            a.is_function_variadic() == b.is_function_variadic()
            and len(left) == len(right)
            and all(_compatible(x, y) for x, y in zip(left, right))
        )
    if a.kind == T.ENUM and b.kind != T.ENUM:
        a = a.get_declaration().enum_type
    elif b.kind == T.ENUM and a.kind != T.ENUM:
        b = b.get_declaration().enum_type
    if a.kind != b.kind or a.kind == T.INVALID:
        return False
    # libclang 18 exposes this accessor only through its C API.
    unqualified = conf.lib.clang_getUnqualifiedType
    unqualified.restype = Type
    unqualified.errcheck = Type.from_result
    return bool(unqualified(a) == unqualified(b))


def _collect_records(ty: Type, records: set[Cursor]) -> None:
    ty = ty.get_canonical()
    while ty.kind == T.POINTER or ty.kind in _ARRAYS:
        ty = ty.get_pointee() if ty.kind == T.POINTER else ty.element_type
    if ty.kind != T.RECORD:
        return
    record = ty.get_declaration()
    if record in records or record.location.is_in_system_header:
        return
    records.add(record)
    for field in ty.get_fields():
        _collect_records(field.type, records)


def _union_finding(
    project: Project, union: Cursor
) -> IncompatibleFunctionPointers | None:
    members = []
    for field in union.type.get_fields():
        ty = field.type.get_canonical()
        if ty.kind == T.POINTER and ty.get_pointee().kind in _FUNCTIONS:
            members.append((field, ty))
    # An unspecified parameter list can match two mutually incompatible prototypes.
    if all(_compatible(a, b) for (_, a), (_, b) in combinations(members, 2)):
        return None
    return IncompatibleFunctionPointers(
        "Union contains incompatible function pointers",
        tuple(field.spelling for field, _ in members),
        tuple(
            Evidence(
                project.location(field, field if union.is_anonymous() else union),
                f"Union member {field.spelling} has type {ty.spelling}",
            )
            for field, ty in members
        ),
    )


def analyze_incompatible_function_pointers(
    project: Project,
) -> list[IncompatibleFunctionPointers]:
    findings = set()
    records: set[Cursor] = set()
    for owner in [*project.globals, *project.functions]:
        occurrences: Counter[Location] = Counter()
        for node in owner.walk_preorder():
            # Follow types used by the executable, including unions nested in
            # records, without scanning unrelated definitions in headers.
            if node.kind in (
                K.TYPE_REF,
                K.STRUCT_DECL,
                K.UNION_DECL,
                K.DECL_REF_EXPR,
                K.CALL_EXPR,
            ):
                _collect_records(node.type, records)
            if node.kind not in (K.CSTYLE_CAST_EXPR, K.UNEXPOSED_EXPR):
                continue
            target = node.type.get_canonical()
            if target.kind != T.POINTER or target.get_pointee().kind not in _FUNCTIONS:
                continue
            # Explicit casts may include expressions in the target type.
            # Implicit conversions have just one operand, unlike other
            # unexposed expressions such as __builtin_choose_expr.
            args = [c for c in node.get_children() if c.kind.is_expression()]
            if not args or (node.kind == K.UNEXPOSED_EXPR and len(args) != 1):
                continue
            operand = args[-1]
            source = operand.type.get_canonical()
            fn = source.get_pointee() if source.kind == T.POINTER else source
            if fn.kind not in _FUNCTIONS or _compatible(fn, target.get_pointee()):
                continue
            mode = "Explicit" if node.kind == K.CSTYLE_CAST_EXPR else "Implicit"
            detail = f"{mode} conversion from {source.spelling} to {target.spelling}"
            loc = project.location(node, owner)
            # Distinguish casts expanded together while merging copies of an
            # included header definition across translation units.
            occurrences[loc] += 1
            if occurrences[loc] > 1:
                detail += f" (cast {occurrences[loc]} at this location)"
            names = dict.fromkeys(
                n.spelling
                for n in operand.walk_preorder()
                if n.kind in (K.DECL_REF_EXPR, K.MEMBER_REF_EXPR) and n.spelling
            )
            findings.add(
                IncompatibleFunctionPointers(
                    "Incompatible function pointer conversion",
                    tuple(names) or (owner.spelling,),
                    (Evidence(loc, detail),),
                )
            )
    for record in records:
        if record.kind == K.UNION_DECL and (finding := _union_finding(project, record)):
            findings.add(finding)
    return sorted(findings, key=lambda f: f.evidence)
