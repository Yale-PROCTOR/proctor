"""Find records with trailing storage and allocations with hidden prefixes."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from clang.cindex import Cursor, CursorKind as K, Type, TypeKind as T

from .project import Evidence, Location, Project, operator, symbol, unwrap


@dataclass(frozen=True)
class Finding:
    description: str
    regions: tuple[str, ...]
    allocation_sites: tuple[Location, ...]
    evidence: tuple[Evidence, ...]
    family: str = "heterogeneous_allocation"


@dataclass(frozen=True)
class _Size:
    """A symbolic byte count. Integers denote formal parameter positions."""

    name: str | int
    args: tuple[_Size, ...] = ()
    source: str = ""  # declaration of the record or size helper, when known

    def __str__(self) -> str:
        if self.args:
            a, b = self.args
            return f"({a} {self.name} {b})"
        if isinstance(self.name, int):
            return f"argument {self.name + 1}"
        return self.name

    def bind(self, args: list[_Value]) -> _Size:
        if isinstance(self.name, int):
            return args[self.name].size if self.name < len(args) else _UNKNOWN
        if self.args:
            a, b = self.args
            return _arithmetic(self.name, a.bind(args), b.bind(args))
        return self

    def split_at(self, offset: _Size) -> bool:
        # Require room for both regions. A product alone typically allocates
        # an ordinary array, even if later code takes a pointer into it.
        return (
            self.name == "+"
            and offset not in (_ZERO, _UNKNOWN)
            and any(part == offset or part.split_at(offset) for part in self.args)
        )


_ZERO = _Size("0")
_ONE = _Size("1")
_UNKNOWN = _Size("?")


def _arithmetic(op: str, a: _Size, b: _Size) -> _Size:
    identity = _ZERO if op == "+" else _ONE
    if a == identity:
        return b
    if b == identity:
        return a
    return _Size(op, (a, b))


def _sizeof(ty: Type) -> _Size:
    canonical = ty.get_canonical()
    decl = canonical.get_declaration().get_usr() if canonical.kind == T.RECORD else ""
    return _Size(f"sizeof({canonical.spelling})", source=decl)


def _byte_count(p: Type, count: _Size) -> _Size:
    elem = p.get_canonical().get_pointee()
    if elem.kind in (T.VOID, T.CHAR_U, T.CHAR_S, T.UCHAR, T.SCHAR):
        return count
    return _arithmetic("*", _sizeof(elem), count)


@dataclass(eq=False)
class _Allocation:
    site: Location
    extent: _Size
    records: dict[_Size, str] = field(default_factory=dict)
    views: list[tuple[_Size, str, Location, bool]] = field(default_factory=list)
    returned: list[tuple[_Size, str, Location]] = field(default_factory=list)
    preceding: dict[_Size, set[Location]] = field(
        default_factory=lambda: defaultdict(set)
    )


@dataclass(frozen=True)
class _Pointer:
    origin: _Allocation | int  # allocated object or pointer parameter
    offset: _Size = _ZERO


@dataclass(frozen=True)
class _Value:
    size: _Size = _UNKNOWN
    pointers: frozenset[_Pointer] = frozenset()


def _join(a: _Value, b: _Value) -> _Value:
    return _Value(a.size if a.size == b.size else _UNKNOWN, a.pointers | b.pointers)


@dataclass
class _Summary:
    result: _Value = _Value()
    sizes: set[str] = field(default_factory=set)
    preceding: dict[int, set[Location]] = field(
        default_factory=lambda: defaultdict(set)
    )


class _Flow:
    """One forward traversal, joining alternative origins at branches."""

    def __init__(
        self, project: Project, function: Cursor, summaries: dict[str, _Summary]
    ):
        self.project = project
        self.function = function
        self.summaries = summaries
        self.summary = _Summary()
        self.allocations: list[_Allocation] = []
        self.env: dict[str | tuple[_Pointer, str], _Value] = {}
        for i, param in enumerate(function.get_arguments()):
            if param.type.get_canonical().kind == T.POINTER:
                value = _Value(pointers=frozenset({_Pointer(i)}))
            else:
                value = _Value(_Size(i))
            self.env[param.get_usr()] = value

    def loc(self, node: Cursor) -> Location:
        return self.project.location(node, self.function)

    def allocate(self, node: Cursor, extent: _Size) -> _Pointer:
        block = _Allocation(self.loc(node), extent)
        self.allocations.append(block)
        return _Pointer(block)

    def before(self, value: _Value, locations: set[Location]) -> None:
        for ptr in value.pointers:
            if isinstance(ptr.origin, int):
                if ptr.offset == _ZERO:
                    self.summary.preceding[ptr.origin].update(locations)
            elif ptr.offset != _ZERO:
                ptr.origin.preceding[ptr.offset].update(locations)

    def call(self, node: Cursor) -> _Value:
        args = [self.eval(arg) for arg in node.get_arguments()]
        callee = node.referenced
        if not callee or callee.kind != K.FUNCTION_DECL:
            return _Value()
        name = callee.spelling
        if (
            name in ("malloc", "realloc", "aligned_alloc", "calloc", "reallocarray")
            and args
        ):
            extent = args[-1].size
            if name in ("calloc", "reallocarray") and len(args) >= 2:
                extent = _arithmetic("*", args[-2].size, extent)
            # Each successful resize produces a new base. Existing pointers
            # to the old allocation must not become views into the result.
            return _Value(pointers=frozenset({self.allocate(node, extent)}))
        if name in ("memcpy", "memmove", "memset") and args:
            return args[0]
        summary = self.summaries.get(symbol(callee))
        if summary is None:
            return _Value()
        for index, locations in summary.preceding.items():
            if index < len(args):
                self.before(args[index], locations)
        # Retain the identity of a size helper across its uses, even if
        # different branches of that helper return different record sizes.
        if node.type.get_canonical().kind != T.POINTER:
            sizes = " or ".join(sorted(summary.sizes))
            detail = f"{name}() [{sizes}]" if sizes else f"{name}()"
            return _Value(_Size(detail, source=symbol(callee)))
        result: set[_Pointer] = set()
        for ptr in summary.result.pointers:
            origin = ptr.origin
            if isinstance(origin, int):
                if origin < len(args):
                    for arg in args[origin].pointers:
                        step = ptr.offset.bind(args)
                        result.add(
                            _Pointer(arg.origin, _arithmetic("+", arg.offset, step))
                        )
            elif ptr.offset == _ZERO and not origin.records:
                # A forwarding allocator gives every caller a fresh object.
                # A constructor's interior views belong to its own allocation.
                result.add(self.allocate(node, origin.extent.bind(args)))
            else:
                result.add(ptr)
        return _Value(pointers=frozenset(result))

    def observe(self, node: Cursor, value: _Value) -> None:
        if not value.pointers:
            return
        elem = node.type.get_canonical().get_pointee()
        for ptr in value.pointers:
            block = ptr.origin
            if isinstance(block, int):
                continue
            if ptr.offset == _ZERO and elem.kind == T.RECORD:
                size = _sizeof(elem)
                if block.extent.split_at(size):
                    block.records[size] = elem.get_declaration().get_usr()
            elif ptr.offset != _ZERO:
                description = f"{node.spelling}: {node.type.spelling}"
                block.views.append(
                    (
                        ptr.offset,
                        description,
                        self.loc(node),
                        node.kind == K.MEMBER_REF_EXPR,
                    )
                )

    def assign(self, node: Cursor, value: _Value) -> None:
        if node.kind in (K.VAR_DECL, K.DECL_REF_EXPR):
            self.env[node.referenced.get_usr()] = value
        elif node.kind == K.MEMBER_REF_EXPR:
            parent = self.eval(next(node.get_children()))
            for ptr in parent.pointers:
                self.env[ptr, node.spelling] = value
        else:
            self.eval(node)  # An indexed write can touch hidden metadata.
            return
        self.observe(node, value)

    def shift(self, base: Cursor, value: _Value, count: _Size) -> _Value:
        if not value.pointers:
            return _Value()
        size = _byte_count(base.type, count)
        return _Value(
            pointers=frozenset(
                _Pointer(ptr.origin, _arithmetic("+", ptr.offset, size))
                for ptr in value.pointers
            )
        )

    def binary(self, node: Cursor, left: Cursor, right: Cursor) -> _Value:
        op = operator(node)
        if op == "=":
            result = self.eval(right)
            self.assign(unwrap(left), result)
            return result
        a, b = self.eval(left), self.eval(right)
        if op == "-" and a.pointers and node.type.get_canonical().kind == T.POINTER:
            self.before(a, {self.loc(node)})
        if op == "+=":
            result = self.shift(left, a, b.size)
            self.assign(unwrap(left), result)
            return result
        if op == "+":
            if a.pointers:
                return self.shift(left, a, b.size)
            if b.pointers:
                return self.shift(right, b, a.size)
        if op in ("+", "*"):
            return _Value(_arithmetic(op, a.size, b.size))
        return _Value()

    def branch(self, children: list[Cursor]) -> _Value:
        self.eval(children[0])
        old = self.env.copy()
        yes = self.eval(children[1])
        changed = self.env
        self.env = old
        no = self.eval(children[2]) if len(children) > 2 else _Value()
        for key, value in changed.items():
            self.env[key] = _join(value, self.env.get(key, _Value()))
        return _join(yes, no)

    def eval(self, node: Cursor) -> _Value:
        node = unwrap(node)
        kind = node.kind
        if kind == K.DECL_REF_EXPR:
            return self.env.get(node.referenced.get_usr(), _Value())
        if kind == K.CALL_EXPR:
            return self.call(node)
        if kind == K.INTEGER_LITERAL:
            token = next(node.get_tokens(), None)
            return _Value(_Size(token.spelling.rstrip("uUlL"))) if token else _Value()

        children = list(node.get_children())
        if kind == K.CXX_UNARY_EXPR:
            if children:
                return _Value(_sizeof(children[0].type))
            return _Value(_Size("".join(t.spelling for t in node.get_tokens())))
        if kind in (K.BINARY_OPERATOR, K.COMPOUND_ASSIGNMENT_OPERATOR):
            return self.binary(node, *children)
        if kind in (K.IF_STMT, K.CONDITIONAL_OPERATOR):
            return self.branch(children)
        if kind == K.VAR_DECL:
            if children and children[-1].kind.is_expression():
                self.assign(node, self.eval(children[-1]))
            return _Value()
        if kind == K.MEMBER_REF_EXPR and children:
            base = self.eval(children[0])
            if node.type.kind == T.INCOMPLETEARRAY:
                record = children[0].type.get_canonical().get_pointee()
                result = self.shift(children[0], base, _ONE)
                if record.kind == T.RECORD:
                    self.observe(node, result)
                return result
            values = (
                self.env.get((ptr, node.spelling), _Value()) for ptr in base.pointers
            )
            result = next(values, _Value())
            for value in values:
                result = _join(result, value)
            return result
        if kind == K.UNARY_OPERATOR and operator(node) == "&":
            operand = unwrap(children[0])
            if operand.kind == K.ARRAY_SUBSCRIPT_EXPR:
                array, index = operand.get_children()
                return self.shift(array, self.eval(array), self.eval(index).size)
        if kind == K.ARRAY_SUBSCRIPT_EXPR:
            base, index = children
            value = self.eval(base)
            index = unwrap(index)
            if index.kind == K.UNARY_OPERATOR and operator(index) == "-":
                self.before(value, {self.loc(node)})
            self.eval(index)
            return _Value()
        if kind == K.RETURN_STMT and children:
            value = self.eval(children[0])
            self.summary.result = _join(self.summary.result, value)
            if str(value.size.name).startswith("sizeof("):
                self.summary.sizes.add(str(value.size))
            for ptr in value.pointers:
                block = ptr.origin
                if (
                    isinstance(block, _Allocation)
                    and block.site.function == self.function.spelling
                    and block.extent.split_at(ptr.offset)
                ):
                    payload = self.function.result_type.spelling
                    if ptr.offset in block.records:
                        block.views.append(
                            (ptr.offset, f"payload: {payload}", self.loc(node), False)
                        )
                    else:
                        block.returned.append((ptr.offset, payload, self.loc(node)))
            return _Value()
        for child in children:
            self.eval(child)
        return _Value()


@dataclass
class _Layout:
    description: str
    sites: set[Location] = field(default_factory=set)
    regions: set[str] = field(default_factory=set)
    evidence: set[Evidence] = field(default_factory=set)

    def finding(self) -> Finding:
        return Finding(
            self.description,
            tuple(sorted(self.regions)),
            tuple(sorted(self.sites)),
            tuple(sorted(self.evidence)),
        )


def analyze_allocations(project: Project) -> list[Finding]:
    summaries: dict[str, _Summary] = {}
    blocks = []
    for fn in project.functions:
        flow = _Flow(project, fn, summaries)
        for child in fn.get_children():
            if child.kind == K.COMPOUND_STMT:
                flow.eval(child)
        blocks.extend(flow.allocations)
        summaries[symbol(fn)] = flow.summary

    layouts: dict[tuple, _Layout] = {}
    for block in blocks:
        for size, record in block.records.items():
            starts = [
                name for off, name, _, member in block.views if off == size and member
            ]
            if not any(off == size for off, *_ in block.views):
                continue
            # The same field can be derived via differently named local
            # variables in different constructors for a single record.
            key = (record, starts[0] if starts else None)
            layout = layouts.setdefault(
                key, _Layout("Record followed by additional storage")
            )
            layout.sites.add(block.site)
            layout.regions.add(str(size))
            for offset, name, loc, _ in block.views:
                if offset == size or offset.split_at(size):
                    layout.regions.add(name)
                    layout.evidence.add(Evidence(loc, f"{name} derived after {size}"))
        for size, payload, loc in block.returned:
            if not block.preceding.get(size):
                continue
            # A shared header type or sizing helper is evidence of the
            # same layout. Equal byte counts alone do not establish that.
            key = ("prefix", size, payload, size.source or (loc.file, loc.function))
            layout = layouts.setdefault(
                key, _Layout("Returned payload with preceding metadata")
            )
            layout.sites.add(block.site)
            layout.regions.update([f"prefix sized by {size}", f"payload: {payload}"])
            layout.evidence.add(Evidence(loc, f"Returns {payload} after prefix"))
            for access in block.preceding.get(size, ()):
                layout.evidence.add(Evidence(access, "Access before payload"))

    return [layout.finding() for layout in layouts.values()]
