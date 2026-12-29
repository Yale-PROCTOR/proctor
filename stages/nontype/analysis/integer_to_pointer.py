"""Find conversions from integer values to pointers in reachable C code."""

from collections import Counter
from dataclasses import dataclass

from clang.cindex import Cursor, CursorKind as K, StorageClass, TypeKind as T

from .project import Evidence, Project, integer_constant, operator, symbol, unwrap


@dataclass(frozen=True)
class IntegerToPointer:
    description: str
    bindings: tuple[str, ...]
    evidence: tuple[Evidence, ...]
    family: str = "integer_to_pointer"


def _integer(kind: T) -> bool:
    # Clang's builtin integer kinds include both signed and unsigned char.
    return T.BOOL.value <= kind.value <= T.INT128.value or kind == T.ENUM


def _operand(expr: Cursor) -> Cursor | None:
    # An explicit cast can have type references before its operand. Keep the
    # operand's own casts, including those converting a pointer to an integer.
    return next(
        (c for c in reversed(list(expr.get_children())) if c.kind.is_expression()), None
    )


def _through_casts(expr: Cursor | None, width: int) -> Cursor | None:
    while expr and expr.kind in (K.PAREN_EXPR, K.UNEXPOSED_EXPR, K.CSTYLE_CAST_EXPR):
        if expr.kind == K.CSTYLE_CAST_EXPR:
            ty = expr.type.get_canonical()
            if not _integer(ty.kind) or ty.kind == T.BOOL or ty.get_size() < width:
                return None
        expr = _operand(expr)
    return expr.referenced if expr and expr.kind == K.DECL_REF_EXPR else None


def _local(decl: Cursor) -> bool:
    return (
        decl.kind in (K.VAR_DECL, K.PARM_DECL)
        and decl.semantic_parent.kind == K.FUNCTION_DECL
        and decl.storage_class not in (StorageClass.STATIC, StorageClass.EXTERN)
    )


def _thread_argument(
    call: Cursor, functions: dict[str, Cursor], uses: Counter[str]
) -> Cursor | None:
    # Match the integer transport Crat's thread preprocessor can remove.
    # An ordinary pointer passed to a worker may actually be dereferenced.
    # get_arguments() can give the same expression a different lexical parent
    # from walk_preorder() when the call occurs in a declaration.
    args = list(call.get_children())[1:]
    if len(args) != 4 or symbol(call.referenced) in functions:
        return None
    handle, attrs, callback, arg = args
    handle = unwrap(handle)
    if handle.kind != K.UNARY_OPERATOR or operator(handle) != "&":
        return None
    slot = unwrap(next(handle.get_children()))
    attrs = unwrap(attrs)
    if (
        slot.kind != K.DECL_REF_EXPR
        or not _local(slot.referenced)
        or uses[symbol(slot.referenced)] != 1
        or attrs.kind != K.INTEGER_LITERAL
        or integer_constant(attrs) != 0
    ):
        return None
    callback = unwrap(callback)
    if callback.kind != K.DECL_REF_EXPR:
        return None
    key = symbol(callback.referenced)
    worker = functions.get(key)
    if (
        not worker
        or uses[key] != 1
        or worker.result_type.get_canonical().kind != T.VOID
    ):
        return None
    params = list(worker.get_arguments())
    if (
        len(params) != 1
        or params[0].type.get_canonical().kind != T.POINTER
        or uses[symbol(params[0])] != 1
    ):
        return None
    body = next(c for c in worker.get_children() if c.kind == K.COMPOUND_STMT)
    first = next(body.get_children(), None)
    if not first or first.kind != K.DECL_STMT:
        return None
    binding = next(first.get_children(), None)
    if not binding or binding.kind != K.VAR_DECL:
        return None
    ty = binding.type.get_canonical()
    width = ty.get_size()
    while arg and arg.kind in (K.PAREN_EXPR, K.UNEXPOSED_EXPR):
        arg = _operand(arg)
    receiver = _through_casts(_operand(binding), width)
    if (
        not _integer(ty.kind)
        or ty.kind == T.BOOL
        or not arg
        or arg.kind != K.CSTYLE_CAST_EXPR
        or width > arg.type.get_size()
        or not receiver
        or receiver != params[0]
    ):
        return None
    source = _through_casts(_operand(arg), width)
    if source and _local(source) and source.type.get_canonical().kind == ty.kind:
        return arg
    return None


def analyze_integer_to_pointer(project: Project) -> list[IntegerToPointer]:
    definitions = [*project.globals, *project.functions]
    threads = []
    conversions = {}
    for owner in definitions:
        occurrences = Counter()
        for node in owner.walk_preorder():
            if (
                node.kind == K.CALL_EXPR
                and node.spelling == "pthread_create"
                and node.referenced
                and node.referenced.kind == K.FUNCTION_DECL
            ):
                threads.append(node)
            if node.kind not in (K.CSTYLE_CAST_EXPR, K.UNEXPOSED_EXPR):
                continue
            target = node.type.get_canonical()
            if target.kind != T.POINTER:
                continue
            source = _operand(node)
            if not source or not _integer(source.type.get_canonical().kind):
                continue
            value = integer_constant(source)
            if value == 0 or (
                value is not None
                and target.get_pointee().kind in (T.FUNCTIONPROTO, T.FUNCTIONNOPROTO)
            ):
                continue
            mode = "Explicit" if node.kind == K.CSTYLE_CAST_EXPR else "Implicit"
            detail = (
                f"{mode} conversion from {source.type.spelling} to {node.type.spelling}"
            )
            # Distinguish multiple casts expanded at one macro invocation
            # while deduplicating repeated definitions from included headers.
            loc = project.location(node, owner)
            occurrences[loc] += 1
            if occurrences[loc] > 1:
                detail += f" (cast {occurrences[loc]} at this location)"
            names = dict.fromkeys(
                c.spelling for c in source.walk_preorder() if c.kind == K.DECL_REF_EXPR
            )
            conversions[node] = IntegerToPointer(
                "Integer converted to a pointer",
                tuple(names) or (owner.spelling,),
                (Evidence(loc, detail),),
            )
    if threads:
        functions = {symbol(fn): fn for fn in project.functions}
        uses = Counter(
            symbol(node.referenced)
            for owner in definitions
            for node in owner.walk_preorder()
            if node.kind == K.DECL_REF_EXPR and node.referenced
        )
        for call in threads:
            conversions.pop(_thread_argument(call, functions, uses), None)
    return sorted(set(conversions.values()), key=lambda f: f.evidence)
