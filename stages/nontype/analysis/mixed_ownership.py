"""Find pointer bindings that both borrow storage and own released storage."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass

from clang.cindex import Cursor, CursorKind as K, StorageClass, TypeKind as T

from .project import (
    ALLOCATORS,
    Evidence,
    Project,
    integer_constant,
    operator,
    symbol,
    unwrap,
)


@dataclass(frozen=True)
class MixedOwnership:
    description: str
    bindings: tuple[str, ...]
    evidence: tuple[Evidence, ...]
    family: str = "mixed_ownership"


_ARRAY = (T.CONSTANTARRAY, T.INCOMPLETEARRAY, T.VARIABLEARRAY)
_POINTER = (*_ARRAY, T.POINTER)
_RELEASE = {"free", "realloc", "reallocarray", "__builtin_free", "__builtin_realloc"}
# Strings name declarations and function results. Cursors distinguish borrowed
# addresses and the results of individual calls, including macro expansions.
type Node = str | Cursor
type Graph = dict[Node, list[Node]]


def _reverse(edges: Graph) -> Graph:
    reverse: Graph = defaultdict(list)
    for src, targets in edges.items():
        for dst in targets:
            reverse[dst].append(src)
    return reverse


def _reach(seeds: Iterable[Node], *graphs: Graph) -> dict[Node, Node]:
    """Keep one short witness path to each reachable node."""
    previous = {node: node for node in seeds}
    queue = deque(previous)
    while queue:
        src = queue.popleft()
        for graph in graphs:
            for dst in graph.get(src, ()):
                if dst not in previous:
                    previous[dst] = src
                    queue.append(dst)
    return previous


def _propagate(
    seeds: Iterable[Node], copies: Graph, up: Graph, down: Graph, shared: set[Node]
) -> tuple[dict[Node, Node], set[Node]]:
    # Follow returns up the call stack, then actuals down. A value cannot
    # enter one call and leave a different call unless stored in a shared
    # slot. Matched call/return pairs already have direct copy edges.
    previous = {node: node for node in seeds}
    unrestricted = set(seeds)
    queue = deque(previous)
    while queue:
        src = queue.popleft()
        for graph in (copies, up, down):
            if graph is up and src not in unrestricted:
                continue
            for dst in graph.get(src, ()):
                upgrade = dst not in unrestricted and (
                    dst in shared or (src in unrestricted and graph is not down)
                )
                if upgrade:
                    unrestricted.add(dst)
                if upgrade or dst not in previous:
                    previous.setdefault(dst, src)
                    queue.append(dst)
    return previous, unrestricted


def _name(decl: Cursor) -> str:
    parent = decl.semantic_parent
    if parent.kind == K.TRANSLATION_UNIT:
        return str(decl.spelling)
    owner = parent.spelling or parent.type.spelling
    return f"{owner}.{decl.spelling}"


def _displacement(node: Cursor) -> int | None:
    """Only the sign matters. A first field may still belong to an indexed row."""
    node = unwrap(node)
    while node.kind == K.MEMBER_REF_EXPR:
        if node.referenced.get_field_offsetof() > 0:
            return 1
        base = next(node.get_children())
        if base.type.get_canonical().kind == T.POINTER:
            return 0
        node = unwrap(base)
    if node.kind == K.ARRAY_SUBSCRIPT_EXPR:
        _, index = node.get_children()
        return integer_constant(index)
    return 0


class _Flow:
    def __init__(self, project: Project):
        self.project = project
        self.params = {symbol(f): list(f.get_arguments()) for f in project.functions}
        self.bindings: dict[str, Cursor] = {}
        self.borrowed: dict[Node, Cursor] = {}
        self.allocations: dict[Node, Cursor] = {}
        self.subobjects: dict[Cursor, list[Node]] = {}
        self.recovered: set[Node] = set()
        self.released: dict[Node, Cursor] = {}
        self.context: dict[Cursor, Cursor] = {}
        self.copies: Graph = defaultdict(list)
        self.arguments: Graph = defaultdict(list)
        self.returns: Graph = defaultdict(list)
        self.calls: dict[str, list[tuple[Node, dict[str, list[Node]]]]] = defaultdict(
            list
        )
        self.actuals: dict[tuple[Node, Node], Cursor] = {}
        self.writes: dict[tuple[Node, str], Cursor] = {}
        self.argv: list[Node] = []
        self.addresses: dict[Cursor, str] = {}
        self.loads: set[Node] = set()
        self.stores: set[Node] = set()

    def binding(self, decl: Cursor) -> str:
        key = symbol(decl)
        self.bindings[key] = decl
        return key

    def address(self, node: Cursor) -> list[Node]:
        """Storage of an object, distinct from the pointer stored in it."""
        node = unwrap(node)
        if node.kind == K.MEMBER_REF_EXPR:
            base = next(node.get_children())
            roots = (
                self.values(base)
                if base.type.get_canonical().kind == T.POINTER
                else self.address(base)
            )
            if node.type.get_canonical().kind != T.POINTER:
                return roots
            self.addresses[node] = self.binding(node.referenced)
            for root in roots:
                self.copies[root].append(node)
            return [node]
        if node.kind in (K.ARRAY_SUBSCRIPT_EXPR, K.UNARY_OPERATOR):
            return self.values(next(node.get_children()))
        if node.kind not in (
            K.DECL_REF_EXPR,
            K.STRING_LITERAL,
            K.COMPOUND_LITERAL_EXPR,
        ):
            return []
        if node.kind == K.DECL_REF_EXPR:
            if node.referenced.kind == K.FUNCTION_DECL:
                return []
            self.addresses[node] = self.binding(node.referenced)
        self.borrowed[node] = self.function
        return [node]

    def indirect(self, pointers: list[Node], write: bool) -> list[Node]:
        slots = []
        for ptr in pointers:
            if ptr in self.addresses:
                slots.append(self.addresses[ptr])
            elif isinstance(ptr, str):
                (self.stores if write else self.loads).add(ptr)
                slots.append("*" + ptr)
        return slots

    def offset(self, node: Cursor, roots: list[Node], amount: int | None) -> list[Node]:
        if not roots or amount == 0:
            return roots
        if amount is not None and amount < 0:
            # Moving back may recover the allocation base. Keep this edge
            # for fixed storage, which is still borrowed at any offset.
            self.recovered.add(node)
            for root in roots:
                self.copies[root].append(node)
            return [node]
        # Preserve the base for indirect loads and stores. Only the
        # selected object's address can introduce a new borrow.
        self.subobjects[node] = roots
        self.context[node] = self.function
        return [*roots, node]

    def values(self, node: Cursor, write: bool = False) -> list[Node]:
        node = unwrap(node)
        if node.type.get_canonical().kind not in _POINTER:
            return []
        kind = node.kind
        if kind in (K.DECL_REF_EXPR, K.MEMBER_REF_EXPR):
            decl = node.referenced
            if decl.kind == K.PARM_DECL or node.type.get_canonical().kind == T.POINTER:
                return [self.binding(decl)]
            return self.address(node)
        if kind in (K.STRING_LITERAL, K.COMPOUND_LITERAL_EXPR):
            return self.address(node)
        if kind == K.CALL_EXPR:
            return [node]
        children = list(node.get_children())
        if kind == K.CONDITIONAL_OPERATOR:
            return self.values(children[1]) + self.values(children[2])
        if kind == K.BINARY_OPERATOR:
            op = operator(node)
            if op in ("=", ","):
                return self.values(children[1])
            if op in ("+", "-"):
                base, index = children
                if base.type.get_canonical().kind not in _POINTER:
                    index, base = children
                amount = integer_constant(index)
                if op == "-":
                    amount = -1 if amount is None else -amount
                return self.offset(node, self.values(base), amount)
            return self.values(children[0]) + self.values(children[1])
        if kind == K.UNARY_OPERATOR and operator(node) == "&":
            return self.offset(
                node, self.address(children[0]), _displacement(children[0])
            )
        if kind == K.ARRAY_SUBSCRIPT_EXPR or (
            kind == K.UNARY_OPERATOR and operator(node) == "*"
        ):
            return self.indirect(self.values(children[0]), write)
        if kind in (K.UNARY_OPERATOR, K.COMPOUND_ASSIGNMENT_OPERATOR, K.INIT_LIST_EXPR):
            return self.values(children[0]) if children else []
        return []

    def assign(self, targets: list[Node], value: Cursor) -> None:
        for src in self.values(value):
            self.copies[src].extend(targets)
            for dst in targets:
                if isinstance(dst, str):
                    self.writes.setdefault((src, dst), value)
                    self.context[value] = self.function

    def initialize(self, node: Cursor) -> None:
        ty = node.type.get_canonical()
        if ty.kind != T.RECORD:
            return
        fields = list(ty.get_fields())
        index = 0
        for value in node.get_children():
            # libclang exposes a designated initializer as (.field, value).
            if value.kind == K.UNEXPOSED_EXPR:
                first = next(value.get_children(), None)
                if first and first.kind == K.MEMBER_REF:
                    index = fields.index(first.referenced)
            if index < len(fields):
                field = fields[index]
                if field.type.get_canonical().kind == T.POINTER:
                    self.assign([self.binding(field)], value)
            index += 1

    def call(self, node: Cursor) -> None:
        fn = node.referenced
        if not fn or fn.kind != K.FUNCTION_DECL:
            return
        if fn.spelling in ALLOCATORS:
            self.allocations[node] = self.function
        if fn.spelling in _RELEASE:
            for source in self.values(next(node.get_arguments())):
                self.released.setdefault(source, node)
            self.context[node] = self.function
            return
        key = symbol(fn)
        if key not in self.params:
            return
        args = {}
        for decl, actual in zip(self.params[key], node.get_arguments()):
            if decl.type.get_canonical().kind not in _POINTER:
                continue
            param = self.binding(decl)
            sources = self.values(actual)
            args[param] = sources
            # A helper reading *p takes an extra input. One writing *p has
            # an extra result. Match each to the caller's own pointed slot.
            if param in self.loads:
                args["*" + param] = self.indirect(sources, False)
            if param in self.stores:
                for slot in self.indirect(sources, True):
                    self.calls["*" + param].append((slot, args))
            if "*" + param in self.stores:
                # A helper can append to (*table)[i] through &table.
                for slot in self.indirect(self.indirect(sources, False), True):
                    self.calls["**" + param].append((slot, args))
        for target, sources in args.items():
            for src in sources:
                self.arguments[src].append(target)
                if target in self.bindings:
                    self.actuals.setdefault((src, target), node)
                    self.context[node] = self.function
        if node.type.get_canonical().kind == T.POINTER:
            self.calls[key].append((node, args))

    def scan(self, function: Cursor) -> None:
        self.function = function
        if function.kind == K.FUNCTION_DECL and function.spelling == "main":
            params = list(function.get_arguments())
            if len(params) >= 2:
                vector = params[1].type.get_canonical()
                entry = (
                    vector.element_type
                    if vector.kind in _ARRAY
                    else vector.get_pointee()
                )
                if entry.kind == T.POINTER and entry.get_pointee().kind in (
                    T.CHAR_S,
                    T.CHAR_U,
                ):
                    key = self.binding(params[1])
                    self.argv.extend((key, "*" + key))
        for node in function.walk_preorder():
            kind = node.kind
            if kind == K.CALL_EXPR:
                self.call(node)
            elif kind == K.VAR_DECL:
                ty = node.type.get_canonical()
                if ty.kind not in _POINTER:
                    continue
                value = next(
                    (
                        v
                        for v in reversed(list(node.get_children()))
                        if v.kind.is_expression()
                    ),
                    None,
                )
                if value and ty.kind == T.POINTER:
                    self.assign([self.binding(node)], value)
                elif (
                    value
                    and value.kind == K.INIT_LIST_EXPR
                    and ty.element_type.get_canonical().kind == T.POINTER
                ):
                    for element in value.get_children():
                        self.assign([self.binding(node)], element)
            elif kind == K.INIT_LIST_EXPR:
                self.initialize(node)
            elif (
                kind == K.BINARY_OPERATOR
                and node.type.get_canonical().kind == T.POINTER
                and operator(node) == "="
            ):
                left, right = node.get_children()
                self.assign(self.values(left, write=True), right)
            elif (
                kind == K.RETURN_STMT
                and function.result_type.get_canonical().kind == T.POINTER
            ):
                for value in node.get_children():
                    self.assign([symbol(function)], value)

    def summarize(self) -> None:
        # Connect actuals directly to the corresponding call's result for
        # every parameter which can flow to a return, including via wrappers.
        for result, calls in self.calls.items():
            self.returns[result] = [target for target, _ in calls]
        added = set()
        while True:
            changed = False
            back = _reverse(self.copies)
            for result, calls in self.calls.items():
                inputs = _reach([result], back)
                for site, args in calls:
                    for param, actuals in args.items():
                        if param not in inputs:
                            continue
                        for actual in actuals:
                            if (actual, site) not in added:
                                added.add((actual, site))
                                self.copies[actual].append(site)
                                if isinstance(site, str) and (
                                    call := self.actuals.get((actual, param))
                                ):
                                    self.writes.setdefault((actual, site), call)
                                changed = True
            if not changed:
                break

    def link_indirect(self) -> None:
        # A pointer to a slot may be passed through several copies. A load
        # reads the slot; only a store may propagate values back into it.
        for address, slot in self.addresses.items():
            if self.bindings[slot].type.get_canonical().kind not in _POINTER:
                continue
            for ptr in _reach([address], self.copies):
                if ptr in self.loads:
                    self.copies[slot].append("*" + ptr)
                if ptr in self.stores:
                    self.copies["*" + ptr].append(slot)

    def argument_findings(
        self,
        shared: set[Node],
        allocated: dict[Node, Node],
        backward: dict[Node, Node],
        conflicts: set[Node],
    ) -> list[MixedOwnership]:
        incoming, _ = _propagate(
            self.argv, self.copies, self.returns, self.arguments, shared
        )
        candidates = (allocated.keys() & backward.keys()) - conflicts
        reports = []
        for (src, slot), site in self.writes.items():
            if src not in incoming or slot not in candidates:
                continue
            decl = self.bindings.get(slot.removeprefix("*"))
            if not decl or decl.kind == K.PARM_DECL:
                continue
            if slot.startswith("*") or decl.type.get_canonical().kind in _ARRAY:
                name = _name(decl) + "[]"
            elif decl.kind == K.FIELD_DECL and src in allocated:
                # Disjoint collections may use the same record declaration.
                # Require both origins to reach a common write to that field.
                name = _name(decl)
            else:
                continue
            candidates.remove(slot)
            while src not in self.argv:
                site = self.actuals.get((incoming[src], src), site)
                src = incoming[src]
            origin = release = slot
            while origin not in self.allocations:
                origin = allocated[origin]
            while release not in self.released:
                release = backward[release]
            call = self.released[release]
            reports.append(
                MixedOwnership(
                    "Borrowed arguments and ownership of released storage",
                    (name,),
                    (
                        Evidence(
                            self.project.location(site, self.context[site]),
                            f"Borrowed argument storage reaches {name}",
                        ),
                        Evidence(
                            self.project.location(origin, self.allocations[origin]),
                            f"Allocated storage reaches {name}",
                        ),
                        Evidence(
                            self.project.location(call, self.context[call]),
                            f"Entry passed to {call.spelling}",
                        ),
                    ),
                )
            )
        return reports

    def findings(self) -> list[MixedOwnership]:
        self.summarize()
        self.link_indirect()
        shared = {
            k
            for k, decl in self.bindings.items()
            if decl.kind == K.FIELD_DECL
            or decl.semantic_parent.kind == K.TRANSLATION_UNIT
            or decl.storage_class == StorageClass.STATIC
        }
        # Equally short witnesses can include long-lived buffers registered
        # at startup. Prefer later allocations for the release evidence.
        allocated, _ = _propagate(
            list(reversed(self.allocations)),
            self.copies,
            self.returns,
            self.arguments,
            shared,
        )
        # Indirect loads and arrays of pointers merge different slots.
        # One may hold the allocation and another a position within it.
        bases = {
            key
            for key in allocated
            if isinstance(key, Cursor)
            or key in self.bindings
            and self.bindings[key].type.get_canonical().kind == T.POINTER
        }
        back = _reverse(self.copies)
        args, results = _reverse(self.arguments), _reverse(self.returns)
        backward, released_here = _propagate(
            self.released,
            back,
            args,
            results,
            shared,
        )
        direct = backward
        if self.recovered:
            plain = {k: v for k, v in back.items() if k not in self.recovered}
            direct, _ = _propagate(self.released, plain, args, results, shared)
        for node, roots in self.subobjects.items():
            if node in direct and not bases.isdisjoint(roots):
                self.borrowed[node] = self.context[node]
        forward, borrowed_here = _propagate(
            self.borrowed, self.copies, self.returns, self.arguments, shared
        )
        anchored = _reach(self.borrowed, self.copies, self.returns).keys()
        conflicts = forward.keys() & backward.keys() & (borrowed_here | released_here)
        # A declaration and its copies usually describe one edit. Never
        # combine independent owners just because they call the same helper.
        copies = {
            src: [dst for dst in targets if dst in conflicts]
            for src, targets in self.copies.items()
            if src in conflicts
        }
        for result, sites in self.returns.items():
            if result in borrowed_here and result in conflicts:
                copies.setdefault(result, []).extend(s for s in sites if s in conflicts)
        aliases = _reverse(copies)
        reports = self.argument_findings(shared, allocated, backward, conflicts)
        for key in self.bindings:
            if key not in conflicts:
                continue
            group = _reach([key], copies, aliases)
            conflicts.difference_update(group)
            # Ignore pass-through helpers when an upstream binding already
            # explains the conflict. A direct literal/array argument can
            # introduce a conflict at the callee's parameter itself.
            if anchored.isdisjoint(group):
                callers = _reach(group, back, args, results)
                if any(
                    p in self.bindings and p in forward and p not in group
                    for p in callers
                ):
                    continue
            origin = release = key
            while origin not in self.borrowed:
                origin = forward[origin]
            assert isinstance(origin, Cursor)
            subobject = origin in self.subobjects
            evidence = [
                Evidence(
                    self.project.location(origin, self.borrowed[origin]),
                    "Address of a subobject in allocated storage"
                    if subobject
                    else f"Fixed storage {origin.spelling[:80] or 'object'}",
                )
            ]
            while release not in self.released:
                target = backward[release]
                if site := self.actuals.get((release, target)):
                    evidence.append(
                        Evidence(
                            self.project.location(site, self.context[site]),
                            f"Passed to {_name(self.bindings[target])}",
                        )
                    )
                if (
                    target in self.bindings
                    and self.bindings[target].kind == K.FIELD_DECL
                    and (value := self.writes.get((release, target)))
                ):
                    evidence.append(
                        Evidence(
                            self.project.location(value, self.context[value]),
                            f"Stored in {_name(self.bindings[target])}",
                        )
                    )
                release = target
            call = self.released[release]
            subject = (
                _name(self.bindings[release]) if release in self.bindings else "Pointer"
            )
            evidence.append(
                Evidence(
                    self.project.location(call, self.context[call]),
                    f"{subject} passed to {call.spelling}",
                )
            )
            names = tuple(
                sorted(_name(self.bindings[k]) for k in group if k in self.bindings)
            )
            reports.append(
                MixedOwnership(
                    "Borrowed subobject and ownership of released storage"
                    if subobject
                    else "Fixed storage and ownership of released storage",
                    names,
                    tuple(evidence),
                )
            )
        return sorted(reports, key=lambda f: (f.evidence, f.bindings))


def analyze_mixed_ownership(project: Project) -> list[MixedOwnership]:
    flow = _Flow(project)
    for decl in (*project.globals, *project.functions):
        flow.scan(decl)
    return flow.findings()
