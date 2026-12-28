"""Find conflicting ownership at calls, returns and successive pointer definitions."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass

from clang.cindex import Cursor, CursorKind as K, TypeKind as T

from .project import Evidence, Project, operator, symbol, unwrap


@dataclass(frozen=True)
class OwnershipTransfer:
    description: str
    bindings: tuple[str, ...]
    evidence: tuple[Evidence, ...]
    kind: str
    family: str = "ownership_transfer"


# An origin is either a primitive result, a parameter/field, or the return
# of a particular function. Keep the defining expression for each alternative.
type Values = dict[Cursor, str]
type Environment = dict[Cursor, Values]

_FRESH = {
    "malloc",
    "calloc",
    "aligned_alloc",
    "strdup",
    "strndup",
    "realloc",
    "reallocarray",
}
_VIEW = {"getenv", "strchr", "strrchr", "strstr", "memchr", "getpwuid", "getpwnam"}
_RELEASE = {"free", "realloc", "reallocarray", "__builtin_free", "__builtin_realloc"}


def _pointer(node: Cursor) -> bool:
    return bool(node.type.get_canonical().kind == T.POINTER)


def _field(node: Cursor) -> str:
    field = node.referenced
    return f"field:{field.location.file}:{field.location.offset}"


def _place(node: Cursor) -> tuple[Cursor, ...]:
    """A declaration path distinguishes a->value from b->value on detachment."""
    node = unwrap(node)
    if node.kind == K.DECL_REF_EXPR:
        return (node.referenced,)
    if node.kind == K.MEMBER_REF_EXPR:
        return (*_place(next(node.get_children())), node.referenced)
    return (node,)


def _merge(a: Environment, b: Environment) -> Environment:
    return {k: a.get(k, {}) | b.get(k, {}) for k in a.keys() | b.keys()}


class _Body:
    """Forward reaching definitions with strong updates of local pointers."""

    def __init__(
        self,
        function: Cursor,
        functions: dict[str, list[Cursor]],
        forwarded: dict[str, int],
    ):
        self.function = function
        self.key = symbol(function)
        self.functions = functions
        self.forwarded = forwarded
        self.env: Environment = {}
        self.params: dict[str, Cursor] = {}
        self.moved: set[Cursor] = set()
        self.history: dict[Cursor, Values] = defaultdict(dict)
        self.uses: dict[str, list[tuple[Cursor, Values]]] = defaultdict(list)
        self.callbacks: dict[str, set[str]] = defaultdict(set)
        self.returned: Values = {}
        for arg in function.get_arguments():
            if _pointer(arg):
                self.params[symbol(arg)] = arg
                self.env[arg] = {arg: symbol(arg)}
        for node in function.get_children():
            if node.kind == K.COMPOUND_STMT:
                self.walk(node)
        # Substitute identity helpers at each call. A helper that checks
        # its input for null can forward either a borrow or an allocation.
        if self.returned:
            for i, arg in enumerate(function.get_arguments()):
                if set(self.returned.values()) == {symbol(arg)}:
                    forwarded[self.key] = i

    def assign(self, lhs: Cursor, values: Values) -> None:
        if lhs.kind in (K.VAR_DECL, K.DECL_REF_EXPR):
            decl = lhs.referenced
            if decl.semantic_parent.kind == K.FUNCTION_DECL:
                self.env[decl] = values
                self.history[decl].update(values)
        elif lhs.kind in (K.MEMBER_REF_EXPR, K.ARRAY_SUBSCRIPT_EXPR):
            field = _field(lhs) if lhs.kind == K.MEMBER_REF_EXPR else "element"
            self.uses[field].append((lhs, values))
            # A result still installed in an object is a view. Conversely,
            # clearing an owning slot can transfer its value to a saved local.
            for local, current in self.env.items():
                if values and current == values:
                    self.env[local] = {lhs: field}
            if lhs.kind == K.MEMBER_REF_EXPR:
                self.detach(lhs)

    def detach(self, place: Cursor, *, owner_freed: bool = False) -> None:
        for local, current in self.env.items():
            for node, source in current.items():
                if not source.startswith("field:") or node == place:
                    continue
                slot = next(node.get_children()) if owner_freed else node
                if _place(slot) == _place(place):
                    self.moved.add(node)
                    self.env[local] = {
                        n: k for n, k in self.env[local].items() if n != node
                    } | {place: "taken"}

    def call(self, node: Cursor) -> Values:
        args = list(node.get_arguments())
        sources = [self.walk(arg) for arg in args]
        fn = node.referenced
        if not fn or fn.kind != K.FUNCTION_DECL:
            # A callback writing through &p may supply a replacement. Its
            # caller may use a flag to choose this replacement over a copy.
            for arg in map(unwrap, args):
                if arg.kind == K.UNARY_OPERATOR and operator(arg) == "&":
                    place = unwrap(next(arg.get_children()))
                    if place.kind == K.DECL_REF_EXPR and _pointer(place):
                        self.env[place.referenced] = {arg: "out"}
            if _pointer(node):
                callee = next(node.get_children())
                signature = callee.type.get_canonical().get_pointee().spelling
                return {node: "callback:" + signature}
            return {}
        key = symbol(fn)
        if key in self.functions:
            for param, actual in zip(self.functions[key], sources):
                if actual and _pointer(param):
                    self.uses[symbol(param)].append((node, actual))
            if key in self.forwarded and self.forwarded[key] < len(sources):
                return sources[self.forwarded[key]]
            return {node: key} if _pointer(node) else {}
        name = fn.spelling
        if name in _RELEASE and sources:
            self.uses["release"].append((node, sources[0]))
            if name in ("free", "__builtin_free"):
                self.detach(args[0], owner_freed=True)
        if name in _FRESH or (
            name == "getcwd" and args and unwrap(args[0]).kind == K.INTEGER_LITERAL
        ):
            return {node: "fresh"}
        if name in _VIEW:
            return {node: "view"}
        if (
            name
            in {"memcpy", "memmove", "memset", "strcpy", "strcat", "strncpy", "getcwd"}
            and sources
        ):
            return sources[0]
        return {}

    def branch(self, children: list[Cursor]) -> Values:
        self.walk(children[0])
        before = self.env.copy()
        yes = self.walk(children[1])
        after = self.env
        self.env = before
        no = self.walk(children[2]) if len(children) == 3 else {}
        self.env = _merge(after, self.env)
        return yes | no

    def assignment(self, lhs: Cursor, rhs: Cursor) -> Values:
        # In either order of `slot->p = local = alloc()`, the field gets
        # the allocation. Track the local as an alias for subsequent uses
        # without counting this store as a separate ownership decision.
        targets = [unwrap(lhs)]
        rhs = unwrap(rhs)
        while rhs.kind == K.BINARY_OPERATOR and _pointer(rhs) and operator(rhs) == "=":
            lhs, rhs = rhs.get_children()
            targets.append(unwrap(lhs))
            rhs = unwrap(rhs)
        value = self.walk(rhs)
        slot = next((t for t in targets if t.kind == K.MEMBER_REF_EXPR), None)
        for target in reversed(targets):
            if slot and target.kind == K.DECL_REF_EXPR and value:
                self.env[target.referenced] = {slot: _field(slot)}
            else:
                self.assign(target, value)
        return value

    def walk(self, node: Cursor) -> Values:
        node = unwrap(node)
        kind = node.kind
        if kind == K.DECL_REF_EXPR:
            decl = node.referenced
            if decl.kind == K.FUNCTION_DECL:
                signature = decl.type.get_canonical().spelling
                self.callbacks["callback:" + signature].add(symbol(decl))
            if decl.kind == K.PARM_DECL and decl in self.env:
                self.history[decl].update(self.env[decl])
            return self.env.get(decl, {})
        if kind == K.MEMBER_REF_EXPR:
            return {node: _field(node)} if _pointer(node) else {}
        if kind == K.CALL_EXPR:
            return self.call(node)
        children = list(node.get_children())
        if kind == K.VAR_DECL and _pointer(node):
            if children and children[-1].kind.is_expression():
                self.assign(node, self.walk(children[-1]))
            return {}
        if kind == K.RETURN_STMT and children:
            value = self.walk(children[0])
            if self.function.result_type.get_canonical().kind == T.POINTER:
                self.returned.update(value)
                self.uses[self.key].append((node, value))
            return {}
        if kind in (K.IF_STMT, K.CONDITIONAL_OPERATOR):
            return self.branch(children)
        if kind == K.BINARY_OPERATOR and _pointer(node):
            op = operator(node)
            if op == "=":
                return self.assignment(children[0], children[1])
            a, b = (self.walk(c) for c in children)
            return b if op == "," else {}
        if kind == K.UNARY_OPERATOR and operator(node) == "&":
            operand = unwrap(children[0])
            if (
                operand.kind == K.DECL_REF_EXPR
                and operand.referenced.kind == K.FUNCTION_DECL
            ):
                self.walk(operand)
            return {}
        if kind in (K.FOR_STMT, K.WHILE_STMT):
            if kind == K.FOR_STMT and len(children) == 4:
                # Visit the initializer once and the step after the body.
                self.walk(children.pop(0))
                children[1], children[2] = children[2], children[1]
            before = self.env.copy()
            for child in children:
                self.walk(child)
            self.env = _merge(before, self.env)
            return {}
        for child in children:
            self.walk(child)
        return {}


def _propagate(edges: dict[str, set[str]], seeds: set[str]) -> set[str]:
    work = deque(seeds)
    seen = set(seeds)
    while work:
        for key in edges.get(work.popleft(), ()):
            if key not in seen:
                seen.add(key)
                work.append(key)
    return seen


type Sites = dict[str, tuple[Cursor, Cursor]]


def _releases(bodies: list[_Body]) -> Sites:
    """Propagate cleanup through formal parameters, fields and results."""
    inputs: dict[str, Sites] = defaultdict(dict)
    callbacks: dict[str, set[str]] = defaultdict(set)
    for body in bodies:
        for target, uses in body.uses.items():
            for site, values in uses:
                for key in values.values():
                    inputs[target].setdefault(key, (body.function, site))
        for key, targets in body.callbacks.items():
            callbacks[key].update(targets)
    released: Sites = {}
    work = deque(["release"])
    while work:
        for key, site in inputs[work.popleft()].items():
            # Indirect calls can consume results of address-taken functions
            # with the same canonical signature.
            for source in [key, *sorted(callbacks.get(key, ()))]:
                if source not in released:
                    released[source] = site
                    work.append(source)
    return released


def _caller_retains(bodies: list[_Body], fresh: set[str]) -> Sites:
    # With no copy inside the callee, look for distinct callers that
    # sometimes retain cleanup responsibility for a heap argument.
    retained: Sites = {}
    passed: set[str] = set()
    for body in bodies:
        cleanup = {n: site for site, v in body.uses.get("release", ()) for n in v}
        for target, uses in body.uses.items():
            for site, values in uses:
                for origin, key in values.items():
                    if key in fresh and site.kind == K.CALL_EXPR:
                        if origin not in cleanup:
                            passed.add(target)
                        elif site.location.offset < cleanup[origin].location.offset:
                            retained[target] = body.function, cleanup[origin]
    return {k: v for k, v in retained.items() if k in passed}


def _consumers(
    body: _Body, released: Sites
) -> tuple[dict[Cursor, Cursor], list[tuple[str, Cursor, Values]]]:
    """Join alternative writes to one slot, but keep separate calls independent."""
    consumed: dict[Cursor, Cursor] = {}
    transfers = []
    fields: dict[tuple[Cursor, ...], Values] = defaultdict(dict)
    for target, uses in body.uses.items():
        if target != "release" and target not in released:
            continue
        for site, values in uses:
            consumed.update(dict.fromkeys(values, site))
            if target.startswith("field:"):
                fields[_place(site)].update(values)
    for target, uses in body.uses.items():
        if target == body.key or (target != "release" and target not in released):
            continue
        for site, values in uses:
            if any(key in body.params for key in values.values()):
                if target.startswith("field:"):
                    values = fields[_place(site)]
                transfers.append((target, site, values))
    return consumed, transfers


def analyze_ownership_transfer(project: Project) -> list[OwnershipTransfer]:
    functions = {symbol(f): list(f.get_arguments()) for f in project.functions}
    forwarded: dict[str, int] = {}
    bodies = [_Body(f, functions, forwarded) for f in project.functions]
    released = _releases(bodies)
    outputs: dict[str, set[str]] = defaultdict(set)
    borrowed: set[str] = {"view"}
    for body in bodies:
        for key in body.returned.values():
            outputs[key].add(body.key)
            if key.startswith("field:"):
                borrowed.add(key)
        for values in body.history.values():
            borrowed.update(k for k in values.values() if k.startswith("field:"))
    fresh = _propagate(outputs, {"fresh", "taken"})
    views = _propagate(outputs, borrowed)
    # Report a mixed result where the two sources actually meet. Do not
    # report each forwarding wrapper again.
    fresh, views = fresh - views, views - fresh
    retained = _caller_retains(bodies, fresh)

    reports = []
    for body in bodies:
        fn = body.function

        def evidence(node: Cursor, detail: str) -> Evidence:
            return Evidence(project.location(node, fn), detail)

        def report(kind: str, name: str, description: str, *steps: Evidence) -> None:
            reports.append(
                OwnershipTransfer(description, (fn.spelling + "." + name,), steps, kind)
            )

        consumed, transfers = _consumers(body, released)
        mixed: set[Cursor] = set()
        for target, site, origins in transfers:
            if "out" in origins.values():
                continue
            replacement = next(
                (node for node, key in origins.items() if key in fresh), None
            )
            for key, arg in body.params.items():
                if key not in origins.values() or arg in mixed:
                    continue
                # Releasing the original before replacing it is an ordinary
                # transfer on both paths. Include user-defined releasers.
                if any(
                    other != site and other.kind == K.CALL_EXPR and key in v.values()
                    for _, other, v in transfers
                ):
                    continue
                if replacement:
                    alternate = evidence(replacement, "Fresh replacement")
                elif key in retained:
                    caller, release = retained[key]
                    alternate = Evidence(
                        project.location(release, caller),
                        "Caller later releases the input",
                    )
                else:
                    continue
                mixed.add(arg)
                steps = [
                    evidence(arg, "Incoming pointer"),
                    alternate,
                    evidence(site, "Can transfer original pointer"),
                ]
                if target in released:
                    owner, consumer = released[target]
                    steps.append(
                        Evidence(
                            project.location(consumer, owner),
                            "Destination can reach cleanup",
                        )
                    )
                report(
                    "argument",
                    arg.spelling,
                    "Argument can be borrowed or transferred",
                    *steps,
                )

        if body.key in released:
            allocated = [n for n, k in body.returned.items() if k in fresh]
            aliases = [n for n, k in body.returned.items() if k in views]
            if allocated and aliases:
                caller, use = released[body.key]
                report(
                    "return",
                    "return",
                    "Consumed result can be owned or retained elsewhere",
                    evidence(allocated[0], "Fresh or transferred result"),
                    *(
                        evidence(n, "Returned without detaching from owner")
                        for n in aliases
                    ),
                    Evidence(
                        project.location(use, caller), "Caller can consume the result"
                    ),
                )

        for decl, definitions in body.history.items():
            if decl in mixed:
                continue
            view = next(
                (
                    n
                    for n, k in definitions.items()
                    if n not in body.moved
                    and n not in consumed
                    and (k in views or (k in body.params and k not in released))
                ),
                None,
            )
            owned = next(
                (n for n, k in definitions.items() if k in fresh and n in consumed),
                None,
            )
            if owned is None:
                owned = next(
                    (
                        n
                        for n, k in definitions.items()
                        if k.startswith("field:") and n in consumed
                    ),
                    None,
                )
            if view and owned:
                report(
                    "reuse",
                    decl.spelling,
                    "Binding reused for borrowed and owned pointers",
                    evidence(view, "Borrowed value"),
                    evidence(owned, "Owned value"),
                    evidence(consumed[owned], "Ownership passed on or released"),
                )
    return sorted(reports, key=lambda issue: (issue.evidence, issue.bindings))
