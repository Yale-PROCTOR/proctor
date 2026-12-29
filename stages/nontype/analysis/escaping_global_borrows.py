"""Find borrows that escape calls while mutable storage remains owned by globals."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from clang.cindex import Cursor, CursorKind as K, StorageClass, Type, TypeKind as T

from .project import Evidence, Project, operator, symbol, unwrap


@dataclass(frozen=True)
class EscapingGlobalBorrow:
    description: str
    bindings: tuple[str, ...]
    evidence: tuple[Evidence, ...]
    family: str = "escaping_global_borrows"


_ARRAY = {T.CONSTANTARRAY, T.INCOMPLETEARRAY, T.VARIABLEARRAY}
_FRESH = {
    "malloc",
    "calloc",
    "realloc",
    "reallocarray",
    "aligned_alloc",
    "strdup",
    "strndup",
}
_RELEASE = {"free", "realloc", "reallocarray"}
_SEARCH = {"strchr", "strrchr", "strstr", "memchr", "memrchr", "rawmemchr", "strpbrk"}
_DESTINATION = {
    "memcpy",
    "memmove",
    "mempcpy",
    "memset",
    "strcpy",
    "strncpy",
    "strcat",
    "strncat",
    "stpcpy",
    "stpncpy",
    "fgets",
    "getcwd",
}
_WRITES = _DESTINATION | {
    "sprintf",
    "snprintf",
    "vsprintf",
    "vsnprintf",
    "fread",
    "bzero",
    "mkstemp",
    "qsort",
}


@dataclass(frozen=True)
class _Path:
    # A string identifies a global, an integer a parameter's pointee. Cursors
    # are local storage or a fresh allocation. A '*' loads a pointer slot,
    # distinguishing writing a pointer from writing the object it selects.
    base: str | int | Cursor
    steps: tuple[str, ...] = ()

    def step(self, name: str) -> _Path:
        return _Path(self.base, (*self.steps, name))

    def owner(self) -> _Path:
        for i in reversed(range(len(self.steps))):
            if self.steps[i] == "*":
                return _Path(self.base, self.steps[: i + 1])
        return _Path(self.base)


type Values = set[_Path]


@dataclass
class _Summary:
    writes: dict[_Path, bool] = field(default_factory=dict)
    stores: dict[_Path, Values] = field(default_factory=dict)
    # Empty projection for the result itself, nonempty for pointers it carries.
    returns: dict[tuple[str, ...], Values] = field(default_factory=dict)


class _Analysis:
    def __init__(self, project: Project):
        self.project = project
        self.globals = {symbol(g): g for g in project.globals}
        self.summaries: dict[str, _Summary] = {}
        self.owned: Values = set()
        self.aliases: dict[_Path, Values] = defaultdict(set)
        self.written: dict[_Path, Evidence] = {}
        self.released: dict[_Path, Evidence] = {}
        self.escaping: dict[_Path, set[Evidence]] = defaultdict(set)
        self.supplied: dict[str, set[int]] = defaultdict(set)
        self.outputs: list[tuple[str, int, _Path, Evidence]] = []

    def name(self, path: _Path) -> str:
        assert isinstance(path.base, str)
        decl = self.globals[path.base]
        name = decl.spelling
        if decl.semantic_parent.kind == K.FUNCTION_DECL:
            name = f"{decl.semantic_parent.spelling}.{name}"
        return ".".join([name, *(step for step in path.steps if step != "*")])

    def resolve(self, path: _Path) -> Values:
        # Resolve global aliases after collecting assignments from all bodies.
        work = [path]
        seen = set()
        result = set()
        while work:
            current = work.pop()
            owner = current.owner()
            if not owner.steps or owner in self.owned:
                result.add(current)
                continue
            for i, step in enumerate(current.steps):
                if step == "*":
                    slot = _Path(current.base, current.steps[: i + 1])
                    if slot in seen:
                        continue
                    seen.add(slot)
                    for src in self.aliases.get(slot, ()):
                        work.append(_Path(src.base, src.steps + current.steps[i + 1 :]))
        return result

    def findings(self) -> list[EscapingGlobalBorrow]:
        # An optional output that every direct caller leaves null cannot escape.
        for key, index, path, evidence in self.outputs:
            if key not in self.supplied or index in self.supplied[key]:
                self.escaping[path].add(evidence)
        writes = defaultdict(dict)
        for path, evidence in (self.written | self.released).items():
            for target in self.resolve(path):
                owner = target.owner()
                if path in self.written or owner in self.owned:
                    writes[owner][target.steps] = self.written.get(path, evidence)
        groups = defaultdict(set)
        mutation = {}
        for path, escapes in self.escaping.items():
            for target in self.resolve(path):
                owner = target.owner()
                for steps, site in writes[owner].items():
                    # A write to a sibling field leaves the borrowed field alone.
                    common = min(len(steps), len(target.steps))
                    if steps[:common] == target.steps[:common]:
                        groups[owner].update(escapes)
                        mutation.setdefault(owner, site)
                        break
        findings = []
        for owner, escapes in groups.items():
            name = self.name(owner)
            decl = self.globals[owner.base]
            loc = self.project.location(
                decl,
                decl.semantic_parent
                if decl.semantic_parent.kind == K.FUNCTION_DECL
                else decl,
            )
            findings.append(
                EscapingGlobalBorrow(
                    "Borrow of mutable global storage escapes its owner",
                    (name,),
                    (
                        Evidence(loc, f"Storage owned by {name}"),
                        mutation[owner],
                        *sorted(escapes),
                    ),
                )
            )
        return sorted(findings, key=lambda f: (f.evidence, f.bindings))


class _Body:
    def __init__(self, analysis: _Analysis, function: Cursor):
        self.analysis = analysis
        self.fn = function
        self.env: dict[_Path, Values] = {}
        self.sites: dict[_Path, Cursor] = {}
        self.writes: dict[_Path, tuple[Cursor, bool]] = {}
        self.results: list[tuple[Values, Cursor, tuple[str, ...]]] = []
        for i, param in enumerate(function.get_arguments()):
            ty = param.type.get_canonical()
            if ty.kind == T.RECORD:
                for f in ty.get_fields():
                    if f.type.get_canonical().kind == T.POINTER:
                        self.env[_Path(param).step(f.spelling)] = {
                            _Path(i).step(f.spelling).step("*")
                        }
            elif ty.kind == T.POINTER:
                self.env[_Path(param)] = {_Path(i)}

    def storage(self, decl: Cursor) -> _Path:
        if decl.kind == K.VAR_DECL and (
            decl.storage_class == StorageClass.STATIC
            or decl.semantic_parent.kind == K.TRANSLATION_UNIT
        ):
            key = symbol(decl)
            # libclang does not mark tentative C definitions as definitions.
            if not decl.location.is_in_system_header:
                current = self.analysis.globals.get(key)
                if not current or current.storage_class == StorageClass.EXTERN:
                    self.analysis.globals[key] = decl
                return _Path(key)
        return _Path(decl)

    def load(self, path: _Path) -> Values:
        if path in self.env:
            return self.env[path]
        return set() if isinstance(path.base, Cursor) else {path.step("*")}

    def write(self, locations: Values, site: Cursor, release: bool = False) -> None:
        for path in locations:
            if path not in self.writes or not release:
                self.writes[path] = site, release

    def store(self, path: _Path, values: Values, site: Cursor) -> None:
        self.env[path] = values
        self.sites[path] = site

    def retained(self, path: _Path) -> bool:
        # A return after detaching an allocation from its slot is a transfer.
        # Check this at the return itself, before merging alternative paths.
        owner = path.owner()
        if not owner.steps:
            return True
        slot = _Path(owner.base, owner.steps[:-1])
        return slot not in self.env or owner in self.env[slot]

    def fields(self, path: _Path) -> dict[tuple[str, ...], Values]:
        return {
            child.steps[len(path.steps) :]: value
            for child, value in self.env.items()
            if type(child.base) is type(path.base)
            and child.base == path.base
            and len(child.steps) > len(path.steps)
            and child.steps[: len(path.steps)] == path.steps
        }

    def assign(self, targets: Values, values: Values, ty: Type, site: Cursor) -> None:
        # Collapse array indices, retaining the pointer fields of each element.
        while ty.kind in _ARRAY:
            ty = ty.element_type.get_canonical()
        for target in targets:
            if ty.kind == T.POINTER:
                self.store(target, values, site)
            if ty.kind == T.RECORD:
                copied = defaultdict(set)
                for source in values:
                    fields = self.fields(source)
                    for f in ty.get_fields():
                        if f.type.get_canonical().kind == T.POINTER:
                            fields.setdefault(
                                (f.spelling,), self.load(source.step(f.spelling))
                            )
                    for tail, refs in fields.items():
                        copied[tail].update(refs)
                for tail, refs in copied.items():
                    self.store(_Path(target.base, target.steps + tail), refs, site)

    def call(self, e: Cursor) -> Values:
        actuals = list(e.get_arguments())
        args = [self.visit(arg) for arg in actuals]
        callee = e.referenced
        if not callee or callee.kind != K.FUNCTION_DECL:
            return set()
        key = symbol(callee)
        summary = self.analysis.summaries.get(key)
        if not summary:
            name = callee.spelling.removeprefix("__builtin_")
            if args and name in _WRITES | _RELEASE:
                self.write(args[0], e, name in _RELEASE)
            if len(args) > 1 and name in (
                "read",
                "pread",
                "recv",
                "recvfrom",
                "readlink",
            ):
                self.write(args[1], e)
            if name in _FRESH:
                return {_Path(e)}
            return args[0] if args and name in _SEARCH | _DESTINATION else set()

        self.analysis.supplied[key].update(
            i for i, arg in enumerate(actuals) if unwrap(arg).kind != K.INTEGER_LITERAL
        )

        def bind(path: _Path) -> Values:
            i = path.base
            if isinstance(i, Cursor):
                return {_Path(e, path.steps)}
            # Bound propagation through recursive structs in helper chains.
            if len(path.steps) > 5:
                return set()
            if isinstance(i, str):
                roots = {_Path(i)}
            else:
                roots = args[i] if i < len(args) else set()
            for step in path.steps:
                if step == "*":
                    roots = {p for r in roots for p in self.load(r)}
                else:
                    roots = {r.step(step) for r in roots}
            return roots

        for path, release in summary.writes.items():
            self.write(bind(path), e, release)
        # Bind all inputs before applying stores, so an earlier out-parameter
        # cannot recursively expand a later access through the same argument.
        returned = {
            tail: {v for src in sources for v in bind(src)}
            for tail, sources in summary.returns.items()
        }
        results = returned.pop((), set())
        if e.type.get_canonical().kind == T.RECORD:
            results = {_Path(e)}
        stores = [
            (bind(path), {v for src in sources for v in bind(src)})
            for path, sources in summary.stores.items()
        ]
        for targets, values in stores:
            for dest in targets:
                self.store(dest, values, e)
        for tail, values in returned.items():
            for obj in results:
                self.store(_Path(obj.base, obj.steps + tail), values, e)
        return results

    def branch(self, children: list[Cursor]) -> Values:
        self.visit(children[0])
        old = self.env.copy()
        yes = self.visit(children[1])
        after = self.env
        self.env = old
        no = self.visit(children[2]) if len(children) > 2 else set()
        self.env = {
            k: after.get(k, set() if isinstance(k.base, Cursor) else {k.step("*")})
            | self.load(k)
            for k in after | self.env
        }
        return yes | no

    def visit(self, expr: Cursor, address: bool = False) -> Values:
        e = unwrap(expr)
        kind = e.kind
        if kind == K.CALL_EXPR:
            return self.call(e)
        if kind == K.DECL_REF_EXPR:
            places = {self.storage(e.referenced)}
        else:
            children = list(e.get_children())
            if kind == K.VAR_DECL:
                target = self.storage(e)
                if children and children[-1].kind.is_expression():
                    self.assign(
                        {target},
                        self.visit(children[-1]),
                        e.type.get_canonical(),
                        e,
                    )
                return set()
            if kind == K.MEMBER_REF_EXPR and children:
                places = {base.step(e.spelling) for base in self.visit(children[0])}
            elif kind == K.ARRAY_SUBSCRIPT_EXPR:
                places = self.visit(children[0])
                self.visit(children[1])
            elif kind == K.UNARY_OPERATOR:
                op = operator(e)
                if op == "&":
                    return self.visit(children[0], True)
                if op in ("++", "--"):
                    targets = self.visit(children[0], True)
                    self.write(targets, e)
                    return (
                        {v for dst in targets for v in self.load(dst)}
                        if e.type.get_canonical().kind == T.POINTER
                        else set()
                    )
                places = self.visit(children[0])
                if op != "*":
                    return set()
            elif kind in (K.BINARY_OPERATOR, K.COMPOUND_ASSIGNMENT_OPERATOR):
                op = operator(e)
                if op == "=" or kind == K.COMPOUND_ASSIGNMENT_OPERATOR:
                    values = self.visit(children[1])
                    targets = self.visit(children[0], True)
                    self.write(targets, e)
                    if op == "=":
                        self.assign(targets, values, e.type.get_canonical(), e)
                    elif e.type.get_canonical().kind == T.POINTER:
                        return {p for dst in targets for p in self.load(dst)}
                    return values
                a, b = (self.visit(c) for c in children)
                if op == ",":
                    return b
                return (
                    a | b
                    if op in ("+", "-") and e.type.get_canonical().kind == T.POINTER
                    else set()
                )
            elif kind == K.RETURN_STMT and children:
                values = self.visit(children[0])
                ty = self.fn.result_type.get_canonical().kind
                if ty == T.POINTER:
                    self.results.append(
                        ({p for p in values if self.retained(p)}, e, ())
                    )
                if ty in (T.POINTER, T.RECORD):
                    for obj in values:
                        if ty == T.RECORD or isinstance(obj.base, Cursor):
                            for tail, refs in self.fields(obj).items():
                                self.results.append(
                                    ({p for p in refs if self.retained(p)}, e, tail)
                                )
                return set()
            elif kind in (K.IF_STMT, K.CONDITIONAL_OPERATOR):
                return self.branch(children)
            elif kind == K.COMPOUND_LITERAL_EXPR:
                return self.visit(children[-1])
            elif kind == K.INIT_LIST_EXPR and e.type.get_canonical().kind in _ARRAY:
                return {p for c in children for p in self.visit(c)}
            elif kind == K.INIT_LIST_EXPR and e.type.get_canonical().kind == T.RECORD:
                fields = list(e.type.get_canonical().get_fields())
                index = 0
                for child in children:
                    first = next(child.get_children(), None)
                    if first and first.kind == K.MEMBER_REF:
                        index = next(
                            (i for i, f in enumerate(fields) if f == first.referenced),
                            len(fields),
                        )
                    refs = self.visit(child)
                    if index < len(fields):
                        field = fields[index]
                        self.assign(
                            {_Path(e).step(field.spelling)},
                            refs,
                            field.type.get_canonical(),
                            child,
                        )
                    index += 1
                return {_Path(e)}
            else:
                for c in children:
                    self.visit(c)
                return set()
        ty = e.type.get_canonical().kind
        if address or ty in _ARRAY or ty == T.RECORD:
            return places
        if ty == T.POINTER:
            return {p for ref in places for p in self.load(ref)}
        return set()

    def finish(self) -> _Summary:
        result = _Summary()
        analysis = self.analysis
        # Bind a fresh allocation to the persistent slot retaining it. Return
        # values detached by clearing that slot no longer borrow it.
        owners: dict[Cursor, _Path] = {}
        for dst, refs in self.env.items():
            if isinstance(dst.base, str):
                for ref in refs:
                    if (
                        isinstance(ref.base, Cursor)
                        and ref.base.kind == K.CALL_EXPR
                        and not (ref in self.writes and self.writes[ref][1])
                    ):
                        owners.setdefault(ref.base, dst.step("*"))
        analysis.owned.update(owners.values())

        def canonical(path: _Path) -> _Path:
            if isinstance(path.base, Cursor) and path.base in owners:
                start = owners[path.base]
                return _Path(start.base, start.steps + path.steps)
            return path

        def escape(
            path: _Path, site: Cursor, detail: str, output: int | None = None
        ) -> None:
            path = canonical(path)
            if isinstance(path.base, str):
                evidence = Evidence(analysis.project.location(site, self.fn), detail)
                if output is None:
                    analysis.escaping[path].add(evidence)
                else:
                    analysis.outputs.append((symbol(self.fn), output, path, evidence))

        for path, (site, release) in self.writes.items():
            path = canonical(path)
            if isinstance(path.base, int):
                result.writes[path] = release
            elif isinstance(path.base, str) and (not release or "*" in path.steps):
                detail = "Release or resize" if release else "Write to storage"
                if site.kind == K.CALL_EXPR and site.spelling:
                    detail += f" via {site.spelling}"
                events = analysis.released if release else analysis.written
                events.setdefault(
                    path, Evidence(analysis.project.location(site, self.fn), detail)
                )
        for slot, values in self.env.items():
            dst = canonical(slot)
            if isinstance(dst.base, Cursor):
                continue
            for ref in values:
                if not self.retained(ref):
                    continue
                path = canonical(ref)
                if isinstance(path.base, int) or isinstance(dst.base, int):
                    result.stores.setdefault(dst, set()).add(path)
                if isinstance(dst.base, str):
                    if isinstance(path.base, str) and path == dst.step("*"):
                        continue
                    if isinstance(path.base, str):
                        analysis.aliases[dst.step("*")].add(path)
                    escape(ref, self.sites[slot], f"Stored in {analysis.name(dst)}")
                else:
                    escape(
                        ref,
                        self.sites[slot],
                        "Stored through caller's pointer",
                        dst.base,
                    )
        for values, site, tail in self.results:
            detail = "Returned object contains pointer" if tail else "Returned pointer"
            for ref in values:
                result.returns.setdefault(tail, set()).add(canonical(ref))
                escape(ref, site, detail)
        return result


def analyze_escaping_global_borrows(project: Project) -> list[EscapingGlobalBorrow]:
    analysis = _Analysis(project)
    for decl in (*project.globals, *project.functions):
        body = _Body(analysis, decl)
        body.visit(decl)
        analysis.summaries[symbol(decl)] = body.finish()
    return analysis.findings()
