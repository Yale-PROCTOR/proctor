"""Find overlapping pointer arguments and borrows into mutable owners."""

from __future__ import annotations

from collections import defaultdict, deque
from ctypes import c_longlong, c_void_p
from dataclasses import dataclass, field
from itertools import combinations

from clang import cindex
from clang.cindex import Cursor, CursorKind as K, TypeKind as T

from .project import Evidence, Project, operator, symbol, unwrap


@dataclass(frozen=True)
class ConflictingPointerArguments:
    description: str
    bindings: tuple[str, ...]
    evidence: tuple[Evidence, ...]
    family: str = "conflicting_pointer_arguments"


_READ, _WRITE = 1, 2
_MODE = {_READ: "read", _WRITE: "write", _READ | _WRITE: "read/write"}
_ARRAY = {T.CONSTANTARRAY, T.INCOMPLETEARRAY, T.VARIABLEARRAY}
# Positional access through each parameter. A zero skips a scalar argument.
_LIBRARY = {
    "nanosleep": (_READ, _WRITE),
    "memcpy": (_WRITE, _READ),
    "memmove": (_WRITE, _READ),
    "mempcpy": (_WRITE, _READ),
    "memset": (_WRITE,),
    "memcmp": (_READ, _READ),
    "strcpy": (_WRITE, _READ),
    "strncpy": (_WRITE, _READ),
    "strcat": (_READ | _WRITE, _READ),
    "strncat": (_READ | _WRITE, _READ),
    "strcmp": (_READ, _READ),
    "strncmp": (_READ, _READ),
    "strlen": (_READ,),
    "fread": (_WRITE,),
    "fwrite": (_READ,),
    "fgets": (_WRITE,),
    "fputs": (_READ,),
    "read": (0, _WRITE),
    "write": (0, _READ),
    "recv": (0, _WRITE),
    "send": (0, _READ),
    "sprintf": (_WRITE, _READ),
    "snprintf": (_WRITE, 0, _READ),
}
_RETURNS_DESTINATION = {
    "memcpy",
    "memmove",
    "memset",
    "strcpy",
    "strncpy",
    "strcat",
    "strncat",
}


def _pointer(expr: Cursor) -> bool:
    kind = expr.type.get_canonical().kind
    # libclang preserves the spelling of adjusted array parameters.
    return kind == T.POINTER or (
        kind in _ARRAY and expr.referenced and expr.referenced.kind == K.PARM_DECL
    )


def _width(expr: Cursor) -> int:
    ty = expr.type.get_canonical()
    return (ty.element_type if ty.kind in _ARRAY else ty.get_pointee()).get_size()


def _constant(expr: Cursor) -> int | None:
    # The Python bindings omit clang's evaluator. Use it for integer
    # constants, including macro expansions without available tokens.
    lib = cindex.conf.lib
    lib.clang_Cursor_Evaluate.restype = c_void_p
    result = c_void_p(lib.clang_Cursor_Evaluate(expr))
    if not result:
        return None
    try:
        if lib.clang_EvalResult_getKind(result) == 1:  # CXEval_Int
            lib.clang_EvalResult_getAsLongLong.restype = c_longlong
            return lib.clang_EvalResult_getAsLongLong(result)
        return None
    finally:
        lib.clang_EvalResult_dispose.restype = None
        lib.clang_EvalResult_dispose(result)


@dataclass(frozen=True)
class _Place:
    # The projection records pointer loads. The address of p, p itself and
    # what p->next points at are three different origins, even at offset 0.
    root: Cursor
    loads: tuple[int, ...] = ()
    offset: int | None = 0

    def shift(self, delta: int | None) -> _Place:
        offset = None if self.offset is None or delta is None else self.offset + delta
        return _Place(self.root, self.loads, offset)

    @property
    def storage(self) -> tuple[Cursor, tuple[int, ...]]:
        return self.root, self.loads


type Values = frozenset[_Place]
type Env = dict[_Place, Values]


def _load(env: Env, slot: _Place) -> Values:
    if slot in env:
        return env[slot]
    if slot.offset is None or len(slot.loads) >= 2:
        return frozenset()
    return frozenset({_Place(slot.root, (*slot.loads, slot.offset))})


def _join(old: Env, new: Env) -> Env:
    result = old.copy()
    for k in old.keys() | new.keys():
        a, b = _load(old, k), _load(new, k)
        if a == b:
            continue
        # Loops such as p++ can generate infinitely many distinct offsets.
        # Keep known positions and widen further motion to an unknown offset.
        if len(a) >= 8:
            seen = {v.root for v in a}
            b = frozenset(v.shift(None) if v.root in seen else v for v in b - a)
        result[k] = a | b
    return result


def _offset(values: Values, count: int | None, size: int) -> Values:
    delta = None if count is None or size <= 0 else count * size
    return frozenset(v.shift(delta) for v in values)


def _overlap(left: Values, right: Values, left_size: int, right_size: int) -> set[str]:
    names = set()
    for a in left:
        for b in right:
            if (
                a.root == b.root
                and a.loads == b.loads
                and a.offset is not None
                and b.offset is not None
                and a.offset < b.offset + right_size
                and b.offset < a.offset + left_size
            ):
                base = a.root.spelling or "pointer"
                if a.loads:
                    base = f"pointer {base}"
                offset = max(a.offset, b.offset)
                names.add(f"{base} at byte {offset}" if offset else base)
    return names


def _for_parts(node: Cursor, parts: list[Cursor]) -> list[Cursor | None]:
    if len(parts) == 3:
        return parts
    # libclang omits empty clauses. Locate the available expressions relative
    # to the two semicolons, including when the initializer declares a local.
    separators = []
    for token in node.get_tokens():
        if token.spelling == ";":
            separators.append(token.location.offset)
            if len(separators) == 2:
                break
    result = [None, None, None]
    for part in parts:
        result[sum(part.extent.start.offset > s for s in separators)] = part
    return result


def _graph(body: Cursor) -> tuple[Cursor | None, dict[Cursor, list[Cursor | None]]]:
    """Link statement expressions, including backedges and early exits."""
    edges = {}
    switches = []

    def link(
        node: Cursor,
        after: Cursor | None,
        stop: Cursor | None = None,
        again: Cursor | None = None,
    ) -> Cursor | None:
        k = node.kind
        if k == K.COMPOUND_STMT:
            for child in reversed(list(node.get_children())):
                after = link(child, after, stop, again)
            return after
        if k == K.IF_STMT:
            cond, yes, *other = node.get_children()
            edges[cond] = [
                link(yes, after, stop, again),
                link(other[0], after, stop, again) if other else after,
            ]
            return cond
        if k in (K.FOR_STMT, K.WHILE_STMT, K.DO_STMT):
            init = step = None
            if k == K.FOR_STMT:
                *parts, loop = node.get_children()
                init, cond, step = _for_parts(node, parts)
            elif k == K.WHILE_STMT:
                cond, loop = node.get_children()
            else:
                loop, cond = node.get_children()
            head = cond or node
            if step:
                edges[step] = [head]
            start = link(loop, step or head, after, step or head)
            edges[head] = [start, after] if cond else [start]
            if k == K.DO_STMT:
                return start
            return link(init, head) if init else head
        if k == K.SWITCH_STMT:
            cond, block = node.get_children()
            switches.append({})
            link(block, after, after, again)
            cases = switches.pop()
            edges[cond] = list(cases.values())
            if not any(c.kind == K.DEFAULT_STMT for c in cases):
                edges[cond].append(after)
            return cond
        if k in (K.CASE_STMT, K.DEFAULT_STMT):
            start = link(list(node.get_children())[-1], after, stop, again)
            switches[-1][node] = start
            return start
        if k == K.BREAK_STMT:
            return stop
        if k == K.CONTINUE_STMT:
            return again
        if k == K.GOTO_STMT:
            return node.referenced
        if k == K.LABEL_STMT:
            after = link(next(node.get_children()), after, stop, again)
        edges[node] = [] if k == K.RETURN_STMT else [after]
        return node

    return link(body, None), edges


def _disjoint_on_entry(
    call: Cursor,
    left: Cursor,
    right: Cursor,
    incoming: dict[Cursor, Env],
    predecessors: dict[Cursor, list[Cursor]],
) -> bool:
    # Independent joins can pair the previous block from one iteration
    # with the current block from another. Walk back through simple copies
    # and fixed steps, requiring disjoint positions on *every* incoming edge.
    a, b = unwrap(left), unwrap(right)
    if a.kind != K.DECL_REF_EXPR or b.kind != K.DECL_REF_EXPR:
        return False
    x, y = a.referenced, b.referenced
    sx, sy = _width(left), _width(right)
    if x == y or not _pointer(a) or not _pointer(b) or min(sx, sy) <= 0:
        return False
    work = [(call, 0)]
    seen = set()
    shifted_copy = False
    while work:
        site, gap = work.pop()
        if site in seen:
            return False
        seen.add(site)
        env = incoming[site]
        first, second = _load(env, _Place(x)), _load(env, _Place(y))
        if first and second and all(v.offset is not None for v in first | second):
            if not _overlap(_offset(first, gap, 1), second, sx, sy):
                continue
        if not predecessors[site]:
            return False
        for prev in predecessors[site]:
            if prev.kind in (K.BINARY_OPERATOR, K.COMPOUND_ASSIGNMENT_OPERATOR):
                lhs, rhs = map(unwrap, prev.get_children())
                if lhs.kind == K.DECL_REF_EXPR and lhs.referenced in (x, y):
                    other = y if lhs.referenced == x else x
                    op = operator(prev)
                    if (
                        op == "="
                        and rhs.kind == K.DECL_REF_EXPR
                        and rhs.referenced == other
                    ):
                        if -sx < gap < sy:
                            return False
                        shifted_copy = True
                        continue
                    if op in ("+=", "-=") and (n := _constant(rhs)) is not None:
                        delta = n * (
                            _width(lhs) if lhs.referenced == x else -_width(lhs)
                        )
                        work.append((prev, gap + delta if op == "+=" else gap - delta))
                        continue
            if any(
                n == x
                or n == y
                or (n.kind == K.DECL_REF_EXPR and n.referenced in (x, y))
                for n in prev.walk_preorder()
            ):
                return False
            work.append((prev, gap))
    return shifted_copy


@dataclass
class _Summary:
    access: dict[int, int] = field(default_factory=dict)
    returns: set[tuple[int, int | None]] = field(default_factory=set)
    # A lookup can return a child of an input without returning the input.
    children: set[tuple[int, Cursor | None]] = field(default_factory=set)
    releases: set[int] = field(default_factory=set)


def _field_name(member: Cursor) -> str:
    record = member.semantic_parent.spelling
    return f"{record}.{member.spelling}" if record.isidentifier() else member.spelling


class _Body:
    def __init__(self, fn: Cursor, summaries: dict[str, _Summary]):
        self.fn = fn
        self.params = {p: i for i, p in enumerate(fn.get_arguments()) if _pointer(p)}
        self.summaries = summaries
        self.summary = _Summary()
        self.env: Env = {}
        self.conflicts: dict[Cursor, dict[tuple[int, int], str]] = defaultdict(dict)
        self.owners: dict[
            tuple[Cursor, tuple[int, ...]], set[tuple[_Place, Cursor | None]]
        ] = defaultdict(set)
        self.freed: dict[_Place, Cursor] = {}
        self.candidates: dict[tuple[Cursor, int, int], set[Cursor]] = defaultdict(set)

    def access(self, places: Values, mode: int) -> None:
        for place in places:
            if place.loads == (0,) and place.root in self.params:
                i = self.params[place.root]
                self.summary.access[i] = self.summary.access.get(i, 0) | mode

    def assign(self, slots: Values, values: Values) -> None:
        for loc in slots:
            if loc.offset is not None:
                if len(slots) > 1:
                    self.env[loc] = _load(self.env, loc) | values
                else:
                    self.env[loc] = values

    def link(self, refs: Values, bases: Values, member: Cursor | None) -> None:
        # Preserve the original owner through nested lookups. The last field
        # identifies whose referent must be subject to replacement.
        owners = set(bases)
        for base in bases:
            owners.update(p for p, _ in self.owners.get(base.storage, ()))
        for ref in refs:
            if not ref.loads and ref.root.kind == K.VAR_DECL:
                continue  # a separate object whose address was stored here
            self.owners[ref.storage].update(
                (p, member) for p in owners if p.storage != ref.storage
            )

    def borrowed_arguments(
        self, site: Cursor, args: list[Cursor], refs: list[Values]
    ) -> None:
        for j, values in enumerate(refs):
            for value in values:
                for origin, member in self.owners.get(value.storage, ()):
                    if member is None or origin.offset is None:
                        continue
                    for i, owners in enumerate(refs):
                        if i != j and any(
                            p.storage == origin.storage
                            and p.offset is not None
                            and p.offset
                            <= origin.offset
                            < p.offset + max(1, _width(args[i]))
                            for p in owners
                        ):
                            self.candidates[site, i, j].add(member)

    def call(self, node: Cursor) -> Values:
        args = list(node.get_arguments())
        refs = [self.visit(a) for a in args]
        callee = node.referenced
        if not callee or callee.kind != K.FUNCTION_DECL:
            return self.opaque_result(node)
        summary = self.summaries.get(symbol(callee))
        name = callee.spelling.removeprefix("__builtin_")
        library = summary is None
        if summary is None:
            effects = _LIBRARY.get(name, ())
            summary = _Summary({i: mode for i, mode in enumerate(effects) if mode})
            if name in _RETURNS_DESTINATION:
                summary.returns.add((0, 0))
            if name in ("free", "realloc", "reallocarray"):
                summary.releases.add(0)

        for i in summary.releases:
            if i < len(refs):
                for value in refs[i]:
                    self.freed[value] = node
                    if value.loads == (0,) and value.root in self.params:
                        self.summary.releases.add(self.params[value.root])
        if len(args) > 1 and self.owners:
            self.borrowed_arguments(node, args, refs)

        positions = []
        for i, mode in summary.access.items():
            if i < len(args) and refs[i]:
                self.access(refs[i], mode)
                positions.append(i)
        # Crat handles these memory copies directly. Their effects still
        # matter in the access summaries of callers.
        if not library or name not in ("memcpy", "memmove"):
            for i, j in combinations(sorted(positions), 2):
                mi, mj = summary.access[i], summary.access[j]
                if (mi | mj) & _WRITE:
                    shared = _overlap(
                        refs[i],
                        refs[j],
                        max(1, _width(args[i])),
                        max(1, _width(args[j])),
                    )
                    if not shared:
                        a, b = unwrap(args[i]), unwrap(args[j])
                        if (
                            a.kind == b.kind == K.DECL_REF_EXPR
                            and a.referenced == b.referenced
                        ):
                            shared.add(a.spelling)
                    if shared:
                        self.conflicts[node][i, j] = (
                            f"Arguments {i + 1} ({_MODE[mi]}) and {j + 1} ({_MODE[mj]}) "
                            f"can overlap at {', '.join(sorted(shared))}"
                        )
        result = frozenset(
            v.shift(delta)
            for i, delta in summary.returns
            if i < len(refs)
            for v in refs[i]
        )
        if not result or summary.children:
            child = self.opaque_result(node)
            for i, member in summary.children:
                if i < len(refs):
                    self.link(child, refs[i], member)
            result |= child
        return result

    def opaque_result(self, node: Cursor) -> Values:
        if not _pointer(node):
            return frozenset()
        # Copies of a single result agree. A loop's next allocation or opaque
        # call at the same site is not evidence that two results alias.
        for k, refs in list(self.env.items()):
            if k.root == node:
                del self.env[k]
            elif any(v.root == node for v in refs):
                self.env[k] = frozenset(v for v in refs if v.root != node)
        return frozenset({_Place(node)})

    def visit(self, expr: Cursor, address: bool = False) -> Values:
        node = unwrap(expr)
        k = node.kind
        if k == K.CALL_EXPR:
            return self.call(node)
        if k == K.DECL_REF_EXPR:
            if (
                not address
                and not _pointer(node)
                and node.type.get_canonical().kind not in _ARRAY
            ):
                return frozenset()
            places = frozenset({_Place(node.referenced)})
        else:
            parts = list(node.get_children())
            if k == K.VAR_DECL:
                if parts and parts[-1].kind.is_expression():
                    values = self.visit(parts[-1])
                    if _pointer(node):
                        self.env[_Place(node)] = values
                return frozenset()
            if k == K.RETURN_STMT and parts:
                values = self.visit(parts[0])
                if self.fn.result_type.get_canonical().kind == T.POINTER:
                    for val in values:
                        if val.loads == (0,) and val.root in self.params:
                            self.summary.returns.add(
                                (self.params[val.root], val.offset)
                            )
                        for owner, member in self.owners.get(val.storage, ()):
                            if owner.loads == (0,) and owner.root in self.params:
                                self.summary.children.add(
                                    (self.params[owner.root], member)
                                )
                return frozenset()
            if k == K.CONDITIONAL_OPERATOR:
                self.visit(parts[0])
                saved = self.env.copy()
                yes = self.visit(parts[1])
                self.env, saved = saved, self.env
                no = self.visit(parts[2])
                self.env = _join(saved, self.env)
                return yes | no
            if k == K.MEMBER_REF_EXPR and parts:
                bases = self.visit(parts[0], not _pointer(parts[0]))
                bits = node.referenced.get_field_offsetof()
                places = _offset(bases, bits // 8 if bits >= 0 else None, 1)
            elif k == K.ARRAY_SUBSCRIPT_EXPR:
                bases = self.visit(parts[0])
                self.visit(parts[1])
                places = _offset(bases, _constant(parts[1]), node.type.get_size())
            elif k == K.UNARY_OPERATOR:
                op = operator(node)
                if op == "&":
                    return self.visit(parts[0], True)
                if op in ("++", "--"):
                    slots = self.visit(parts[0], True)
                    self.access(slots, _READ | _WRITE)
                    if _pointer(node):
                        old = frozenset(
                            v for loc in slots for v in _load(self.env, loc)
                        )
                        moved = _offset(
                            old,
                            1 if op == "++" else -1,
                            _width(node),
                        )
                        self.assign(slots, moved)
                        postfix = (
                            node.extent.start.offset == parts[0].extent.start.offset
                        )
                        return old if postfix else moved
                    return frozenset()
                places = self.visit(parts[0])
                if op != "*":
                    return frozenset()
            elif k in (K.BINARY_OPERATOR, K.COMPOUND_ASSIGNMENT_OPERATOR):
                op = operator(node)
                lhs, rhs = parts
                if op == "=" or k == K.COMPOUND_ASSIGNMENT_OPERATOR:
                    values = self.visit(rhs)
                    slots = self.visit(lhs, True)
                    self.access(slots, _WRITE if op == "=" else _READ | _WRITE)
                    if _pointer(lhs):
                        if op != "=":
                            old = frozenset(
                                v for loc in slots for v in _load(self.env, loc)
                            )
                            count = _constant(rhs)
                            values = _offset(
                                old,
                                -count if count and op == "-=" else count,
                                _width(lhs),
                            )
                        self.assign(slots, values)
                    return values
                left = self.visit(lhs)
                if op in ("&&", "||"):
                    before = self.env.copy()
                    self.visit(rhs)
                    self.env = _join(before, self.env)
                    return frozenset()
                right = self.visit(rhs)
                if op == ",":
                    return right
                if op in ("+", "-") and _pointer(node):
                    base, n = (
                        (left, _constant(rhs))
                        if _pointer(lhs)
                        else (right, _constant(lhs))
                    )
                    return _offset(
                        base,
                        -n if n and op == "-" else n,
                        _width(node),
                    )
                return frozenset()
            else:
                if k != K.CXX_UNARY_EXPR:  # sizeof does not evaluate its operand
                    for c in parts:
                        self.visit(c)
                return frozenset()
        if address or (node.type.get_canonical().kind in _ARRAY and not _pointer(node)):
            return places
        self.access(places, _READ)
        if _pointer(node):
            refs = frozenset(v for loc in places for v in _load(self.env, loc))
            if k in (K.MEMBER_REF_EXPR, K.ARRAY_SUBSCRIPT_EXPR) and parts:
                if not refs and any(loc not in self.env for loc in places):
                    # A dynamic array index can obscure the address but leave
                    # the containing table known. No direct overlap follows.
                    refs = frozenset({_Place(node, offset=None)})
                self.link(
                    refs, bases, node.referenced if k == K.MEMBER_REF_EXPR else None
                )
            return refs
        return frozenset()

    def run(self) -> None:
        entry, edges = _graph(
            next(c for c in self.fn.get_children() if c.kind == K.COMPOUND_STMT)
        )
        incoming = {entry: {}}
        work = deque([entry])
        queued = {entry}
        while work:
            node = work.popleft()
            queued.remove(node)
            if node is None:
                continue
            self.env = incoming[node].copy()
            if node.kind not in (K.FOR_STMT, K.LABEL_STMT):
                self.visit(node)
            for target in edges[node]:
                if target is None:
                    continue
                merged = (
                    _join(incoming[target], self.env)
                    if target in incoming
                    else self.env
                )
                if incoming.get(target) != merged:
                    incoming[target] = merged
                    if target not in queued:
                        queued.add(target)
                        work.append(target)

        if self.conflicts:
            predecessors = defaultdict(list)
            for src, dsts in edges.items():
                if src in incoming:
                    for dst in dsts:
                        predecessors[dst].append(src)
            for site, pairs in self.conflicts.items():
                if site in incoming:
                    args = list(site.get_arguments())
                    for i, j in list(pairs):
                        if _disjoint_on_entry(
                            site, args[i], args[j], incoming, predecessors
                        ):
                            del pairs[i, j]

    def invalidations(self, project: Project) -> dict[str, Evidence]:
        invalidated = {}
        released = {p.storage for p in self.freed}
        for place, release in self.freed.items():
            origins = self.owners.get(place.storage, ())
            # A release during local cleanup or whole-object destruction
            # gives no evidence of a change to a surviving caller's object.
            if any(owner.storage in released for owner, _ in origins) or not any(
                owner.root in self.params and owner.loads for owner, _ in origins
            ):
                continue
            for owner, member in origins:
                if member:
                    self.access(frozenset({owner}), _WRITE)
                    invalidated[symbol(member)] = Evidence(
                        project.location(release, self.fn),
                        f"{release.spelling} can invalidate storage held by {_field_name(member)}",
                    )
        return invalidated

    def findings(self, project: Project, invalidations: dict[str, Evidence]):
        witnesses = defaultdict(set)
        for (site, i, j), fields in self.candidates.items():
            summary = self.summaries.get(symbol(site.referenced))
            if (
                not summary
                or not summary.access.get(i, 0) & _WRITE
                or not summary.access.get(j)
                or j in summary.releases
            ):
                continue
            pair = tuple(sorted((i, j)))
            for member in sorted(fields, key=_field_name):
                if witness := invalidations.get(symbol(member)):
                    self.conflicts[site].setdefault(
                        pair,
                        f"Argument {j + 1} ({_MODE[summary.access[j]]}) borrows "
                        f"{_field_name(member)} through argument {i + 1} ({_MODE[summary.access[i]]})",
                    )
                    witnesses[site, pair].add(witness)
        for site, conflicts in self.conflicts.items():
            groups = []
            for i, j in conflicts:
                group = {i, j}
                for other in groups.copy():
                    if not other.isdisjoint(group):
                        groups.remove(other)
                        group.update(other)
                groups.append(group)
            location = project.location(site, self.fn)
            for group in groups:
                pairs = [p for p in sorted(conflicts) if p[0] in group]
                yield ConflictingPointerArguments(
                    f"Conflicting pointer arguments to {site.spelling}",
                    tuple(f"{site.spelling} argument {i + 1}" for i in sorted(group)),
                    (
                        *(Evidence(location, conflicts[p]) for p in pairs),
                        *sorted({w for p in pairs for w in witnesses[site, p]}),
                    ),
                )


def analyze_conflicting_pointer_arguments(
    project: Project,
) -> list[ConflictingPointerArguments]:
    summaries = {}
    invalidations = {}
    pending = []
    for fn in project.functions:
        body = _Body(fn, summaries)
        body.run()
        summaries[symbol(fn)] = body.summary
        invalidations.update(body.invalidations(project))
        if body.conflicts or body.candidates:
            pending.append(body)
    # Recursive calls and replacement commands can follow the borrow in
    # traversal order. Resolve them once all direct summaries are available.
    findings = {f for body in pending for f in body.findings(project, invalidations)}
    return sorted(findings, key=lambda f: (f.evidence, f.bindings))
