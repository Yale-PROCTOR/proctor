"""Track retained paths to records and borrows into transferred records."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Hashable
from copy import copy
from dataclasses import dataclass, field, replace
from itertools import zip_longest

from clang.cindex import Cursor, CursorKind as K, StorageClass, TypeKind as T

from .project import Evidence, Project, operator, symbol, unwrap


@dataclass(frozen=True)
class SharedNodes:
    kind: str
    description: str
    bindings: tuple[str, ...]
    evidence: tuple[Evidence, ...]
    family: str = "shared_nodes"


_ARRAY = {T.CONSTANTARRAY, T.INCOMPLETEARRAY, T.VARIABLEARRAY}
_LOOP = {K.DO_STMT, K.WHILE_STMT, K.FOR_STMT}
_RESULT = -1
_MAX_PATHS = 4
_ALLOCATORS = {"malloc", "calloc", "aligned_alloc", "realloc", "reallocarray"}


def _record(e: Cursor) -> str | None:
    """A concrete record, a possible carrier (empty), or an unrelated type."""
    t = e.type.get_canonical()
    depth = 0
    while t.kind == T.POINTER or t.kind in _ARRAY:
        t = t.get_pointee() if t.kind == T.POINTER else t.element_type
        depth += 1
    if t.kind == T.RECORD and (depth or not t.is_const_qualified()):
        return t.get_declaration().get_usr() if depth <= 1 else ""
    if depth and t.kind == T.VOID:
        return ""
    return None


# A summary path names a formal parameter and selectors relative to it.
# Stores and returns are instantiated afresh for each caller.
type Path = tuple[int, tuple[str, ...]]
type Slot = tuple[_Node | None, str | Cursor]


@dataclass(eq=False)
class _Node:
    """Object identity survives overwrites of the slot it was loaded from."""

    name: str
    record: str
    path: Path | None = None
    address: Slot | None = None
    allocation: Cursor | None = None


@dataclass(frozen=True)
class _Link:
    target: _Node
    at: Cursor
    stored: bool
    position: bool = False


@dataclass
class _Summary:
    stores: dict[Path, Path | None] = field(default_factory=dict)
    returns: set[Path] = field(default_factory=set)
    releases: set[int] = field(default_factory=set)
    writes: set[int] = field(default_factory=set)
    indices: dict[str, int] = field(default_factory=dict)
    allocates: bool = False

    def effects(self) -> Hashable:
        # Even clearing an absent field matters when a caller has set it.
        return (
            tuple(self.stores.items()),
            frozenset(self.returns),
            frozenset(self.releases),
            self.allocates,
        )


def _name(slot: Slot) -> str:
    owner, label = slot
    if isinstance(label, Cursor):
        return label.spelling
    if label == "*":
        return "*" + owner.name
    return owner.name + label.partition("@")[0]


def _extend(owner: _Node, label: str) -> Path | None:
    if owner.path is None:
        return None
    index, steps = owner.path
    return index, (*steps, label)


def _address(slot: Slot) -> _Node:
    owner, key = slot
    # Keep &obj->field distinct from the value read out of obj->field.
    path = _extend(owner, "&" + key) if owner and key.startswith(".") else None
    return _Node("&" + _name(slot), "", path, address=slot)


def _path(fields: dict[Slot, _Link], start: _Node, end: _Node) -> list[Slot] | None:
    """Direction relation, retaining a witness of reachability."""
    todo = [(start, [])]
    seen = set()
    while todo:
        node, path = todo.pop()
        if node is end:
            return path
        if node not in seen:
            seen.add(node)
            for slot, link in fields.items():
                if slot[0] is node:
                    todo.append((link.target, [*path, slot]))
    return None


@dataclass
class _Loop:
    entry: dict[Slot, _Link]
    advanced: dict[Slot, tuple[_Link, Cursor]] = field(default_factory=dict)
    indices: set[str] = field(default_factory=set)


@dataclass
class _Group:
    roles: set[str]
    direct: dict[SharedNodes, bool]


def _witnesses(candidates: dict[SharedNodes, bool]) -> SharedNodes:
    # A modification of this particular object is stronger evidence than
    # an unrelated mutation of the same type elsewhere in the project.
    ordered = sorted(candidates, key=candidates.__getitem__, reverse=True)
    primary = ordered[0]
    if primary.kind != "sharing" or len(candidates) == 1:
        return primary
    extra = []
    destinations = set()
    for candidate in ordered:
        # Keep the primary witness and at most three other link sites.
        # A directly observed mutation can distinguish different indices.
        dest = re.sub(r"\[[^]]*\]", "[]", candidate.bindings[-1])
        source = candidate.bindings[0] if candidates[candidate] else None
        if (dest, source) in destinations:
            continue
        if source is None and any(d == dest for d, _ in destinations):
            continue
        destinations.add((dest, source))
        if candidate is primary:
            continue
        extra.append(candidate.evidence[-2])
        if candidates[candidate]:
            extra.append(candidate.evidence[-1])
        if len(destinations) == 4:
            break
    return replace(primary, evidence=tuple(dict.fromkeys((*primary.evidence, *extra))))


class _Analysis:
    def __init__(self, project: Project):
        self.project = project
        self.summaries: dict[str, list[_Summary]] = {}
        self.mutations: dict[str, dict[Cursor, Cursor]] = defaultdict(dict)
        self.shared: list[tuple[str, Cursor | None, SharedNodes]] = []
        self.groups: dict[tuple[str, str], list[_Group]] = defaultdict(list)

    def add(self, record: str, result: SharedNodes, *, direct: bool = True) -> None:
        # Variable-index accesses to the same collection can expose many
        # instances of the same retained relationship.
        if result.kind == "retained_field":
            # Separate fields can be borrowed across the same owner transfer.
            roles = {re.sub(r"\[[^]]*\]", "[]", " ".join(result.bindings))}
        else:
            roles = {s.partition("[")[0] for s in result.bindings}
        groups = self.groups[record, result.kind]
        for group in groups:
            if group.roles & roles:
                group.roles.update(roles)
                group.direct[result] = direct
                return
        groups.append(_Group(roles, {result: direct}))

    def results(self) -> list[SharedNodes]:
        # Other functions can mutate a retained record after the function
        # that installed the two paths has returned. Read-only DAGs are fine.
        for record, fn, result in self.shared:
            if fn is None:
                self.add(record, result)
                continue
            for writer, site in self.mutations[record].items():
                if writer == fn:
                    continue
                loc = self.project.location(site, writer)
                change = Evidence(loc, "Function modifies or releases this record type")
                self.add(
                    record,
                    replace(result, evidence=(*result.evidence, change)),
                    direct=False,
                )
                break
        return sorted(
            (
                _witnesses(group.direct)
                for groups in self.groups.values()
                for group in groups
            ),
            key=lambda f: (f.evidence, f.kind),
        )


class _Body:
    def __init__(self, analysis: _Analysis, fn: Cursor):
        self.analysis = analysis
        self.fn = fn
        self.params = {arg: i for i, arg in enumerate(fn.get_arguments())}
        self.links: dict[Slot, _Link] = {}
        self.versions: dict[Cursor, int] = {}
        self.loops: list[_Loop] = []
        self.summary = _Summary()
        self.replaced: set[Path] = set()
        self.external: set[_Node] = set()

    def fork(self) -> _Body:
        branch = copy(self)
        branch.links = self.links.copy()
        branch.versions = self.versions.copy()
        branch.loops = [
            _Loop(loop.entry, loop.advanced.copy(), loop.indices.copy())
            for loop in self.loops
        ]
        branch.replaced = self.replaced.copy()
        branch.external = self.external.copy()
        s = self.summary
        branch.summary = _Summary(
            s.stores.copy(), s.returns.copy(), s.releases.copy(), s.writes.copy()
        )
        return branch

    def evidence(self, e: Cursor, detail: str) -> Evidence:
        return Evidence(self.analysis.project.location(e, self.fn), detail)

    def load(self, slot: Slot, e: Cursor, record: str, position: bool = False) -> _Node:
        owner, key = slot
        if owner and ("++" in key or "--" in key):
            # A pop consumes its slot. The next read of the same expression
            # accesses a different element.
            return _Node(_name(slot), record)
        if slot in self.links:
            link = self.links[slot]
            val = link.target
            if link.position and not position:
                self.links[slot] = _Link(val, e, False)
            if not val.record:
                val.record = record
            return val
        if owner and key.startswith("[") and (owner, "[…]") in self.links:
            return self.links[owner, "[…]"].target
        path = None
        if owner:
            path = _extend(owner, key)
        elif key in self.params:
            path = (self.params[key], ())
        val = _Node(_name(slot), record, path)
        self.links[slot] = _Link(val, e, False, position)
        if not owner and (path or key.semantic_parent.kind == K.TRANSLATION_UNIT):
            self.external.add(val)
        return val

    def mutate(self, val: _Node, e: Cursor) -> None:
        if not val.record:
            return
        if val.path:
            self.analysis.mutations[val.record][self.fn] = e
            if not val.path[1]:
                self.summary.writes.add(val.path[0])
        # A subsequent clear need not erase sharing that has already
        # been observed during a mutation.
        # A write through *out passes the result back to the caller. The
        # caller's actual destination determines if that link is retained.
        slots = [
            s
            for s, link in self.links.items()
            if s[0] and s[1] != "*" and link.target is val
        ]
        if len(slots) > 1:
            self.sharing(val, slots, e)

    def store(self, slot: Slot, val: _Node | None, e: Cursor) -> None:
        owner, key = slot
        old = self.links.pop(slot, None)
        if owner and (dst := _extend(owner, key)):
            self.replaced.add(dst)
            self.summary.stores.pop(dst, None)
            if val is None:
                self.summary.stores[dst] = None
            elif val.path and dst[0] != val.path[0]:
                self.summary.stores[dst] = val.path
        if owner:
            self.mutate(owner, e)
        if not val:
            return
        if old and self.loops and slot in self.loops[-1].entry:
            for (base, _), edge in self.links.items():
                if base is old.target and edge.target is val:
                    self.loops[-1].advanced[slot] = edge, e
                    break
        self.links[slot] = _Link(val, e, True)

    def returning(self, val: _Node) -> None:
        self.summary.allocates = val.allocation is not None
        if val.path:
            index, steps = val.path
            # A return of a detached subtree or an element popped from a
            # stack cannot be read again by following its old path.
            if any(
                (index, steps[:j]) in self.replaced for j in range(1, len(steps) + 1)
            ):
                return
            if not any("++" in s or "--" in s for s in steps):
                self.summary.returns.add(val.path)
        else:
            # A constructor can install a fresh node and return it too.
            for (owner, key), link in self.links.items():
                if owner and link.target is val and (dst := _extend(owner, key)):
                    self.summary.stores[dst] = (_RESULT, ())

    def release(self, val: _Node, e: Cursor) -> None:
        self.mutate(val, e)
        self.forget_fields(val)
        if val.allocation:
            for slot, edge in list(self.links.items()):
                if edge.target.address and edge.target.address[0] is val:
                    del self.links[slot]
        if val.path and not val.path[1]:
            self.summary.releases.add(val.path[0])

    def forget_fields(self, val: _Node) -> None:
        self.links = {s: link for s, link in self.links.items() if s[0] is not val}

    def endpoints(self, loop: _Loop) -> None:
        # A cached endpoint is reachable from the front of the chain even
        # when that chain has no shared incoming links. Both ends advance
        # across iterations, with at least one appending through a link.
        for end, (edge, at) in loop.advanced.items():
            if not edge.stored:
                continue
            for front, (other, step) in loop.advanced.items():
                if front == end or (
                    other is edge and at.location.offset > step.location.offset
                ):
                    continue
                a, b = loop.entry[front].target, loop.entry[end].target
                if not a.record or _path(loop.entry, a, b) is None:
                    continue
                first, last = _name(front), _name(end)
                self.analysis.add(
                    a.record,
                    SharedNodes(
                        "endpoints",
                        "Independently advanced endpoints of one chain",
                        (first, last),
                        (
                            self.evidence(
                                loop.entry[end].at, f"{last} reachable from {first}"
                            ),
                            self.evidence(at, f"Advance {last} to an installed node"),
                            self.evidence(step, f"Advance {first} along the chain"),
                        ),
                    ),
                )

    def repeated(self, loop: _Loop) -> None:
        # Storing the same loop-invariant value in varying slots creates
        # sharing even when the syntax contains just one assignment.
        initial = {link.target for link in loop.entry.values()}
        for slot, link in list(self.links.items()):
            owner, key = slot
            if (
                not owner
                or not link.stored
                or link.target not in initial
                or slot in loop.entry
            ):
                continue
            for idx in sorted(loop.indices):
                if f"[{idx}]" in _name(slot):
                    label = "[…]" if f"[{idx}]" in key else key + " (other iteration)"
                    self.links[owner, label] = link
                    break

    def sharing(
        self, target: _Node, slots: list[Slot], at: Cursor | None = None
    ) -> None:
        if not any(self.links[s].stored for s in slots):
            return
        names, evidence = self.witness(slots)
        if at:
            detail = (
                f"{at.spelling} may modify or release {target.name}"
                if at.kind == K.CALL_EXPR
                else f"Write to {target.name}"
            )
            evidence += (self.evidence(at, detail),)
        result = SharedNodes(
            "sharing", "Multiple retained paths to a mutable record", names, evidence
        )
        self.analysis.shared.append((target.record, None if at else self.fn, result))

    def retained_fields(
        self, roots: set[_Node], returned: _Node | None, at: Cursor | None
    ) -> None:
        def retained(slot: Slot) -> bool:
            owner, key = slot
            if not owner:
                return (
                    key.semantic_parent.kind == K.TRANSLATION_UNIT
                    or key.storage_class == StorageClass.STATIC
                )
            return any(_path(self.links, r, owner) is not None for r in roots)

        # store() reinserts each slot in write order. Walk backwards so a
        # borrow made through an already placed owner is not a move conflict.
        transfers = {}
        if returned and at and returned.allocation:
            transfers[returned] = "return", at
        for dst, link in reversed(self.links.items()):
            if not link.stored:
                continue
            target = link.target
            if target.allocation and target.record and retained(dst):
                # Writing through an output pointer can transfer ownership.
                # It still does not count as a second incoming node link.
                transfers[target] = _name(dst), link.at
            if not target.address:
                continue
            obj, _ = target.address
            if obj not in transfers or dst[0] is obj or not retained(dst):
                continue
            transfer, site = transfers[obj]
            member = _name(target.address)
            self.analysis.add(
                obj.record,
                SharedNodes(
                    "retained_field",
                    "Stored field address outlives transfer of its enclosing object",
                    (member, _name(dst), transfer),
                    (
                        self.evidence(obj.allocation, f"Allocate {obj.name}"),
                        self.evidence(link.at, f"{_name(dst)} retains &{member}"),
                        self.evidence(site, f"Transfer {obj.name} through {transfer}"),
                    ),
                ),
            )

    def check(self, returned: _Node | None = None, at: Cursor | None = None) -> None:
        # Resolve shape only after the ordered overwrites. A rotation can
        # temporarily expose two paths to a middle subtree between stores.
        incoming: dict[_Node, list[Slot]] = defaultdict(list)
        cyclic = set()
        positions = set()
        for slot, edge in self.links.items():
            owner, key = slot
            if not owner:
                continue
            target = edge.target
            if not target.record:
                continue
            # Forming a position, including a possible one-past-end pointer,
            # is insufficient to establish that this slot contains an object.
            if edge.position:
                positions.add(target)
            elif key != "*":
                incoming[target].append(slot)
            if not edge.stored or target in cyclic:
                continue
            path = _path(self.links, target, owner)
            if path is not None:
                cyclic.update(s[0] for s in (*path, slot))
                names, evidence = self.witness([*path, slot])
                self.analysis.add(
                    target.record,
                    SharedNodes("cycle", "Stored links form a cycle", names, evidence),
                )
        # Intersection of two paths is witnessed by their first common
        # node. Ignore additional local names used for ordinary traversal.
        # Other functions can observe paths through parameters and returned
        # owners. Temporary local copies made while growing a table die here.
        roots = self.external.copy()
        # Popping a node can leave a stale successor link in the returned
        # object. Require an observed use before treating that as sharing.
        if returned and returned.path not in self.replaced:
            roots.add(returned)
        self.retained_fields(roots, returned, at)
        for target, slots in incoming.items():
            if len(slots) < 2 or target in positions:
                continue
            if not all(self.links[s].stored for s in slots):
                if target in cyclic:
                    continue
                if all(s[0] is slots[0][0] and s[1].startswith("[") for s in slots):
                    # An element shift can leave a stale copy in a vacated
                    # slot. Require two stores or direct mutation evidence.
                    continue
            live = [
                s
                for s in slots
                if any(_path(self.links, r, s[0]) is not None for r in roots)
            ]
            if len(live) > 1:
                self.sharing(target, live)

    def witness(
        self, slots: list[Slot]
    ) -> tuple[tuple[str, ...], tuple[Evidence, ...]]:
        return (
            tuple(_name(s) for s in slots),
            tuple(
                self.evidence(
                    self.links[s].at,
                    f"{_name(s)} points to {self.links[s].target.name}"
                    if _name(s) != self.links[s].target.name
                    else f"Record at {_name(s)}",
                )
                for s in slots
            ),
        )

    def follow(self, val: _Node, label: str) -> Slot:
        if val.address and label == "*":
            return val.address
        return (val, label)

    def call(
        self, e: Cursor, fn: Cursor | None, summary: _Summary | None
    ) -> _Node | None:
        actuals = list(e.get_arguments())
        args = [self.visit(arg) for arg in actuals]
        if (
            fn
            and fn.spelling in {"free", "realloc", "reallocarray"}
            and args
            and args[0]
        ):
            val = args[0]
            if fn.spelling == "free":
                self.release(val, e)
            else:
                self.mutate(val, e)
        record = _record(e)
        result = _Node(f"{e.spelling}()", record) if record is not None else None
        if result and (
            (fn and fn.spelling in _ALLOCATORS) or (summary and summary.allocates)
        ):
            result.allocation = e

        def bind(label: str) -> str:
            # Distinguish lookups through the same helper at two indices.
            if (
                summary
                and (i := summary.indices.get(label)) is not None
                and i < len(actuals)
            ):
                return self.index(actuals[i])
            return label

        def resolve(path: Path) -> _Node | None:
            index, tail = path
            val = (
                result
                if index == _RESULT
                else args[index]
                if index < len(args)
                else None
            )
            for label in tail:
                if val is None:
                    break
                if label.startswith("&."):
                    val = _address((val, label[1:]))
                    continue
                val = self.load(
                    self.follow(val, bind(label)), e, "", position=label.startswith("[")
                )
            return val

        if summary:
            for i in summary.writes:
                if i < len(args) and args[i]:
                    self.mutate(args[i], e)
            for i in summary.releases:
                if i < len(args) and args[i]:
                    self.release(args[i], e)
            for (index, tail), src in summary.stores.items():
                val = resolve(src) if src else None
                owner = resolve((index, tail[:-1]))
                if owner:
                    self.store(self.follow(owner, bind(tail[-1])), val, e)
            if len(summary.returns) == 1 and (
                record is not None or e.type.get_canonical().kind == T.POINTER
            ):
                result = resolve(next(iter(summary.returns)))
                if result and record and not result.record:
                    result.record = record
        return result

    def index(self, expr: Cursor) -> str:
        expr = unwrap(expr)
        name = "".join(t.spelling for t in expr.get_tokens())
        # Keep old array elements reachable through their stored aliases.
        # The suffix distinguishes slots without changing the source spelling
        # shown as evidence.
        version = (
            self.versions.get(expr.referenced, 0) if expr.kind == K.DECL_REF_EXPR else 0
        )
        return f"[{name}]@{version}" if version else f"[{name}]"

    def advance(self, slot: Slot) -> None:
        owner, key = slot
        if self.loops:
            self.loops[-1].indices.add(_name(slot))
        if not owner:
            self.versions[key] = self.versions.get(key, 0) + 1

    def indexed(self, left: Cursor, right: Cursor) -> Slot | None:
        # C accepts both i[a] and a[i], and both i+a and a+i.
        if left.type.get_canonical().kind in _ARRAY | {T.POINTER}:
            array, index = left, right
        else:
            array, index = right, left
        base = self.visit(array)
        self.visit(index)
        if base:
            return base, self.index(index)
        return None

    def position(self, slot: Slot | None, e: Cursor) -> _Node | None:
        if slot is None:
            return None
        if e.type.get_canonical().get_pointee().kind == T.POINTER:
            return _Node("&" + _name(slot), "", address=slot)
        if (record := _record(e)) is not None:
            return self.load(slot, e, record, position=True)
        return None

    def slot(self, e: Cursor) -> Slot | None:
        if e.kind == K.DECL_REF_EXPR and e.referenced:
            return (None, e.referenced)
        if e.kind == K.MEMBER_REF_EXPR:
            base = self.visit(next(e.get_children()))
            if base:
                return base, "." + e.spelling
        if e.kind == K.ARRAY_SUBSCRIPT_EXPR:
            return self.indexed(*e.get_children())
        if e.kind == K.UNARY_OPERATOR and operator(e) == "*":
            base = self.visit(next(e.get_children()))
            if base:
                return self.follow(base, "*")
        return None

    def assign(self, e: Cursor, target: Cursor, val: _Node | None) -> None:
        dst = (None, target) if target.kind == K.VAR_DECL else self.slot(target)
        if not dst:
            return
        owner, key = dst
        record = _record(target)
        if record is None and target.type.get_canonical().kind == T.POINTER:
            # Scalar pointers can carry a field address or a formal argument
            # through a helper. Keep clears, without inventing scalar nodes.
            self.store(dst, val if val and (val.address or val.path) else None, e)
            return
        if record is not None and target.type.get_canonical().kind == T.POINTER:
            if val is not None and not val.record:
                val.record = record
            if val is not None and val.name.endswith("()"):
                val.name = _name(dst)
            self.store(dst, val, e)
            return
        if owner:
            self.mutate(owner, e)
            if key == "*" and record:
                # Whole-record overwrites invalidate outgoing links.
                self.forget_fields(owner)
        if e.kind == K.COMPOUND_ASSIGNMENT_OPERATOR and operator(e) in ("+=", "-="):
            self.advance(dst)
        elif not owner:
            self.versions.pop(key, None)

    def visit(
        self, node: Cursor, others: list[tuple[_Body, _Node | None]] | None = None
    ) -> _Node | None:
        # Statements and their assignment/return chains can carry several
        # states. Inside a larger expression use just the preferred outcome.
        e = unwrap(node)
        kind = e.kind
        if kind == K.CALL_EXPR:
            fn = e.referenced
            choices = self.analysis.summaries.get(symbol(fn)) if fn else None
            if choices and others is not None:
                for summary in choices[1:]:
                    b = self.fork()
                    others.append((b, b.call(e, fn, summary)))
            return self.call(e, fn, choices[0] if choices else None)
        if kind in (K.MEMBER_REF_EXPR, K.DECL_REF_EXPR, K.ARRAY_SUBSCRIPT_EXPR):
            if (
                kind == K.MEMBER_REF_EXPR
                and e.referenced
                and e.referenced.is_anonymous()
            ):
                return self.visit(next(e.get_children()))
            rec = _record(e)
            if (
                rec is None
                and kind == K.DECL_REF_EXPR
                and e.type.get_canonical().kind == T.POINTER
            ):
                if e.referenced in self.params:
                    rec = ""
                elif link := self.links.get((None, e.referenced)):
                    return link.target
            if rec is not None:
                slot = self.slot(e)
                if slot:
                    return self.load(slot, e, rec)
            elif kind != K.DECL_REF_EXPR:
                for child in e.get_children():
                    self.visit(child)
            return None
        children = list(e.get_children())
        op = operator(e) if kind == K.BINARY_OPERATOR else None
        if kind in (K.VAR_DECL, K.COMPOUND_ASSIGNMENT_OPERATOR) or op == "=":
            if children and children[-1].kind.is_expression():
                target = e if kind == K.VAR_DECL else unwrap(children[0])
                val = self.visit(children[-1], others)
                self.assign(e, target, val)
                if others:
                    for b, v in others:
                        b.assign(e, target, v)
                return val
            return None
        if kind == K.UNARY_OPERATOR:
            op = operator(e)
            arg = unwrap(children[0])
            if op == "&" and arg.kind == K.ARRAY_SUBSCRIPT_EXPR:
                return self.position(self.slot(arg), e)
            if op == "&" and (
                arg.type.get_canonical().kind == T.POINTER
                or arg.kind == K.MEMBER_REF_EXPR
            ):
                address = self.slot(arg)
                if address:
                    if rec := _record(arg):
                        # Embedded records remain nodes in the original graph.
                        if arg.type.get_canonical().kind != T.POINTER:
                            val = self.load(address, arg, rec)
                            val.address = address
                            return val
                    return _address(address)
            if op in ("++", "--"):
                slot = self.slot(arg)
                if slot:
                    owner, _ = slot
                    if owner:
                        self.mutate(owner, e)
                    if (rec := _record(arg)) is not None:
                        old = self.load(slot, e, rec)
                        self.store(slot, _Node(_name(slot), rec), e)
                        return old
                    self.advance(slot)
                return None
            if op == "*" and (rec := _record(e)) is not None:
                if e.type.get_canonical().kind == T.RECORD:
                    return self.visit(arg)
                if slot := self.slot(e):
                    return self.load(slot, e, rec)
                return None
            val = self.visit(arg)
            return val if op == "&" else None
        if kind == K.BINARY_OPERATOR:
            left, right = children
            if op == "+" and _record(e) is not None:
                return self.position(self.indexed(left, right), e)
            a = self.visit(left)
            b = self.visit(right)
            if op == "-" and (rec := _record(e)) is not None and (base := a or b):
                # An offset is not another pointer to the same record.
                return _Node(base.name + "[*]", rec, _extend(base, "[*]"))
            return None
        if kind == K.RETURN_STMT:
            val = self.visit(children[0], others) if children else None
            for b, value in [(self, val), *(others or ())]:
                if value:
                    b.returning(value)
                b.check(value, e)
            return None
        if kind == K.CONDITIONAL_OPERATOR:
            if others is not None and _record(e) is not None:
                self.visit(children[0])
                b = self.fork()
                others.append((b, b.visit(children[2])))
                return self.visit(children[1])
            _, yes, no = [self.visit(c) for c in children]
            if yes and no and yes.path and no.path and yes.path[0] == no.path[0]:
                val = _Node("conditional()", yes.record)
                self.external.add(val)
                return val
            return None
        for child in children:
            self.visit(child)
        return None


def _branches(paths: list[_Body]) -> list[_Body]:
    # Writes are possible effects. Stores and releases must stay on their
    # own paths so a conditional clear cannot remove a live caller link.
    seen = {}
    for b in paths:
        links = frozenset(
            (slot, link.target, link.stored, link.position)
            for slot, link in b.links.items()
            if link.stored or slot[0]
        )
        key = links, b.summary.effects(), frozenset(b.versions.items())
        if key in seen:
            seen[key].summary.writes.update(b.summary.writes)
        elif len(seen) < _MAX_PATHS:
            seen[key] = b
    return list(seen.values())


def _evaluate(paths: list[_Body], node: Cursor) -> list[_Body]:
    continuations = []
    for b in paths:
        others: list[tuple[_Body, _Node | None]] = []
        b.visit(node, others)
        continuations.append(b)
        continuations.extend(other for other, _ in others)
    return _branches(continuations) if len(continuations) > len(paths) else paths


def _run(paths: list[_Body], node: Cursor, exits: list[_Summary]) -> list[_Body]:
    kind = node.kind
    if kind == K.IF_STMT:
        cond, yes, *other = node.get_children()
        paths = _evaluate(paths, cond)
        positive = _run([b.fork() for b in paths], yes, exits)
        negative = _run(paths, other[0], exits) if other else paths
        return _branches(
            [b for pair in zip_longest(positive, negative) for b in pair if b]
        )
    if kind in (K.COMPOUND_STMT, K.DECL_STMT) or kind in _LOOP:
        if kind in _LOOP:
            skip = [b.fork() for b in paths]
            for b in paths:
                b.loops.append(_Loop(b.links.copy()))
        for child in node.get_children():
            paths = _run(paths, child, exits)
            if not paths:
                break
        if kind in _LOOP:
            for b in paths:
                loop = b.loops.pop()
                b.endpoints(loop)
                b.repeated(loop)
                b.check()
            return paths or skip
        return paths
    paths = _evaluate(paths, node)
    if kind == K.RETURN_STMT:
        exits.extend(b.summary for b in paths)
        return []
    if kind == K.CALL_EXPR and node.spelling in {
        "abort",
        "exit",
        "_exit",
        "_Exit",
        "quick_exit",
        "__builtin_unreachable",
        "__builtin_trap",
    }:
        return []
    return paths


def analyze_shared_nodes(project: Project) -> list[SharedNodes]:
    analysis = _Analysis(project)
    for fn in project.functions:
        exits: list[_Summary] = []
        for block in fn.get_children():
            if block.kind != K.COMPOUND_STMT:
                continue
            for b in _run([_Body(analysis, fn)], block, exits):
                b.check()
                exits.append(b.summary)
        if exits:
            indices = {
                f"[{p.spelling}]": i
                for i, p in enumerate(fn.get_arguments())
                if p.spelling
            }
            choices = {}
            for s in exits:
                summary = choices.setdefault(s.effects(), s)
                summary.writes.update(s.writes)
                summary.indices = indices
            analysis.summaries[symbol(fn)] = sorted(
                choices.values(),
                key=lambda s: sum(src is not None for src in s.stores.values()),
                reverse=True,
            )[:_MAX_PATHS]
    return analysis.results()
