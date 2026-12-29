"""Trace saved positions and overlapping local cursors to their backing storage."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from clang.cindex import Cursor, CursorKind as K, StorageClass, TypeKind as T

from .project import Evidence, Project, integer_constant, operator, symbol, unwrap

STORED = "stored_interior"
LOCAL = "local_cursor"


@dataclass(frozen=True)
class InteriorPointer:
    family: str
    description: str
    bindings: tuple[str, ...]
    evidence: tuple[Evidence, ...]


# A path includes its root declaration so a->bytes and b->bytes remain
# distinct. Only the cross-function facts about a field merge instances.
type Path = tuple[Cursor, ...]
_ARRAY = {T.CONSTANTARRAY, T.INCOMPLETEARRAY, T.VARIABLEARRAY}
_PTR = _ARRAY | {T.POINTER}
_ALLOCATE = {
    "malloc",
    "calloc",
    "realloc",
    "reallocarray",
    "strdup",
    "strndup",
    "aligned_alloc",
}
_DROP = {"free", "realloc", "reallocarray"}
_SEARCH = {"strchr", "strrchr", "strstr", "memchr", "memrchr", "rawmemchr", "strpbrk"}
_WRITE = {
    "memcpy": 0,
    "memmove": 0,
    "memset": 0,
    "strcpy": 0,
    "strncpy": 0,
    "strcat": 0,
    "strncat": 0,
    "sprintf": 0,
    "snprintf": 0,
    "fgets": 0,
    "fread": 0,
    "read": 1,
    "recv": 1,
}
_LOOP = {K.DO_STMT, K.WHILE_STMT, K.FOR_STMT}


def _name(path: Path) -> str:
    return ".".join(d.spelling for d in path)


def _persistent(decl: Cursor) -> bool:
    return (
        decl.kind == K.FIELD_DECL
        or decl.semantic_parent.kind == K.TRANSLATION_UNIT
        or decl.storage_class == StorageClass.STATIC
    )


@dataclass(frozen=True)
class _Ref:
    path: Path
    shifted: bool = False
    address: bool = False
    table: Path | None = None


@dataclass
class _Summary:
    # Parameter number and projected fields. Transfers are instantiated
    # separately at each call, so two uses of a helper never share a base.
    writes: set[tuple[int, Path]] = field(default_factory=set)
    returns: set[tuple[int, Path, bool]] = field(default_factory=set)
    # A helper may access or return pointers from several distinct entries.
    entries: set[tuple[int, int, str]] = field(default_factory=set)
    # Table and count parameters of a lookup returning a scanned entry.
    scans: set[tuple[int, int]] = field(default_factory=set)
    allocates: bool = False


@dataclass
class _Use:
    """One lifetime, from a definition through its last observed use."""

    path: Path
    start: int
    born: Cursor
    move: Cursor | None = None
    reads: dict[int, Cursor] = field(default_factory=dict)
    writes: dict[int, Cursor] = field(default_factory=dict)
    end: int = 0
    carried: bool = False
    entry: int | None = None

    @property
    def label(self) -> str:
        name = _name(self.path)
        return name if self.entry is None else f"{name}[{self.entry}]"

    def during(self, events: dict[int, Cursor]) -> Cursor | None:
        # Reading the base to create this cursor doesn't count as a conflict.
        return next((v for i, v in events.items() if self.start < i <= self.end), None)

    def origin_detail(self, base: Path) -> str:
        if self.entry is not None:
            return f"{self.label} retains {_name(base)}"
        if self.carried:
            return f"{_name(self.path)} points into {_name(base)} on the next iteration"
        return f"{_name(self.path)} derived from {_name(base)}"


@dataclass
class _Store:
    owner: Path
    view: Path
    at: Cursor
    shifted: bool
    embedded: bool


class _Analysis:
    def __init__(self, project: Project, families: tuple[str, ...]):
        self.project = project
        self.stored = STORED in families
        self.local = LOCAL in families
        self.summaries: dict[str, _Summary] = {}
        self.fields: dict[str, Cursor] = {}
        self.stores: list[tuple[_Store, Cursor]] = []
        self.owned: set[str] = set()
        self.motion: dict[str, Evidence] = {}
        self.written: dict[str, Evidence] = {}
        self.results: list[InteriorPointer] = []

    def collect_stores(self) -> None:
        # Keep assignments from different functions together if they
        # maintain the same relationship (e.g. initialization and growth).
        groups: list[dict[str, tuple[str, Evidence]]] = []
        roots: set[str] = set()
        for store, function in self.stores:
            owner, view = store.owner[-1], store.view[-1]
            base, key = symbol(owner), symbol(view)
            if base == key:
                continue
            if not (store.shifted or key in self.motion or store.embedded):
                continue
            if not _persistent(owner) and not store.embedded and key not in self.motion:
                continue
            evidence = Evidence(
                self.project.location(store.at, function),
                f"{_name(store.view)} points into {_name(store.owner)}",
            )
            # A saved position may be the origin for the next position.
            # Keep the entire chain together across constructors and copies.
            if store.owner == store.view[:-1]:
                base = symbol(view.semantic_parent)
            if store.embedded or base in self.owned:
                roots.add(base)
            group = {}
            for existing in groups.copy():
                if base in existing or key in existing:
                    group.update(existing)
                    groups.remove(existing)
            group.setdefault(base, (owner.spelling, evidence))
            group.setdefault(key, (view.spelling, evidence))
            groups.append(group)
        for members in groups:
            # Mutation through one cursor also affects a read-only view
            # saved beside it. Check this after grouping all related slots.
            if roots.isdisjoint(members) and members.keys().isdisjoint(self.written):
                continue
            evidence = list(dict.fromkeys(ev for _, ev in members.values()))
            motion = next((self.motion[k] for k in members if k in self.motion), None)
            if motion:
                evidence.append(motion)
            write = next((self.written[k] for k in members if k in self.written), None)
            if write:
                evidence.append(write)
            self.results.append(
                InteriorPointer(
                    STORED,
                    "Retained position in shared storage",
                    tuple(name for name, _ in members.values()),
                    tuple(evidence),
                )
            )


class _Body:
    def __init__(self, analysis: _Analysis, function: Cursor):
        self.analysis = analysis
        self.fn = function
        self.params = {p: i for i, p in enumerate(function.get_arguments())}
        self.summary = _Summary()
        self.alias: dict[Path, _Ref] = {}
        self.owners: dict[Cursor, set[Path]] = defaultdict(set)
        self.saved: dict[Path, list[tuple[Path, _Ref, Cursor]]] = defaultdict(list)
        self.active: dict[Path, _Use] = {}
        self.entries: dict[tuple[Cursor, int], _Use] = {}
        self.loop: Cursor | None = None
        self.groups: dict[Path, list[_Use]] = defaultdict(list)
        self.positions: dict[Path, dict[_Ref, _Use]] = {}
        self.slot_writes: dict[Path, int] = {}
        self.replacements: set[tuple[Path, Cursor]] = set()
        self.time = 0

    def evidence(self, e: Cursor, detail: str) -> Evidence:
        return Evidence(self.analysis.project.location(e, self.fn), detail)

    def origin(self, ref: _Ref) -> _Ref:
        src = self.alias.get(ref.path)
        if src:
            return _Ref(
                src.path,
                ref.shifted or src.shifted,
                ref.address or src.address,
                ref.table or src.table,
            )
        return ref

    def owned(self, path: Path) -> None:
        self.owners[path[-1]].add(path)
        self.analysis.owned.add(symbol(path[-1]))

    def use(self, ref: _Ref) -> _Use:
        if ref.path not in self.active:
            row = _Use(ref.path, self.time, ref.path[-1])
            self.groups[self.origin(ref).path].append(row)
            self.active[ref.path] = row
        return self.active[ref.path]

    def access(self, ref: _Ref | None, e: Cursor, write: bool = False) -> None:
        if not ref:
            return
        root = self.origin(ref).path
        if write:
            if root[0] in self.params:
                self.summary.writes.add((self.params[root[0]], root[1:]))
            if self.analysis.stored and _persistent(root[-1]):
                self.analysis.written.setdefault(
                    symbol(root[-1]),
                    self.evidence(e, f"Write through {_name(ref.path)}"),
                )
        if self.analysis.local:
            row = self.use(ref)
            row.end = self.time
            (row.writes if write else row.reads)[self.time] = e

    def move(self, ref: _Ref, e: Cursor) -> None:
        orig = self.origin(ref)
        self.alias[ref.path] = _Ref(orig.path, True, orig.address)
        if self.analysis.stored and _persistent(ref.path[-1]):
            self.analysis.motion.setdefault(
                symbol(ref.path[-1]),
                self.evidence(e, f"{_name(ref.path)} advances within the storage"),
            )
        if self.analysis.local:
            self.use(ref).move = e
        self.access(ref, e)

    def assign(self, dst: Path, src: _Ref | None, e: Cursor) -> None:
        self.positions.pop(dst, None)
        if self.entries:
            self.entries = {k: v for k, v in self.entries.items() if v.path != dst}
        if not src or (src.table and not src.address):
            self.alias.pop(dst, None)
            self.active.pop(dst, None)
            if self.analysis.local and not _persistent(dst[-1]):
                if src:
                    # A loaded pointer denotes the pointee, not the slot.
                    self.alias[dst] = _Ref(dst, table=src.table)
                # Even a null initial value may become a cursor after a loop edge.
                self.use(_Ref(dst))
            return
        orig = self.origin(src)
        if src.path == dst or orig.path == dst:
            if src.shifted or orig.shifted:
                self.move(_Ref(dst), e)
            return
        self.access(src, e)
        if _persistent(dst[-1]):
            if self.analysis.stored:
                self.saved[orig.path].append((dst, orig, e))
        else:
            self.alias[dst] = orig
            if self.analysis.local:
                self.active.pop(dst, None)
                row = self.use(_Ref(dst))
                row.born = e
                if orig.shifted:
                    row.move = e
                    if orig.address or src.shifted:
                        self.positions[dst] = {_Ref(orig.path): row}
                elif src.table and src.address:
                    self.positions[dst] = {src: row}

    def entry_table(self, ref: _Ref) -> Cursor | None:
        origin = self.origin(ref)
        if origin.shifted or len(origin.path) != 1:
            return None
        return origin.path[0]

    def save_entry(self, dst: Cursor, src: _Ref | None, e: Cursor) -> None:
        if (
            dst.kind != K.ARRAY_SUBSCRIPT_EXPR
            or dst.type.get_canonical().kind != T.POINTER
        ):
            return
        array, subscript = dst.get_children()
        table = unwrap(array)
        if table.kind != K.DECL_REF_EXPR:
            return
        decl = self.entry_table(_Ref((table.referenced,)))
        if decl is None or decl.kind != K.VAR_DECL or _persistent(decl):
            return
        index = integer_constant(subscript)
        if index is None:
            return
        self.entries.pop((decl, index), None)
        if src and (base := self.origin(src)).path != (decl,):
            # Start the backing pointer's lifetime before recording the entry.
            self.use(base)
            row = _Use((decl,), self.time, e, entry=index)
            self.entries[decl, index] = row
            self.groups[base.path].append(row)

    def use_entry(self, ref: _Ref, index: int, effect: str, e: Cursor) -> None:
        table = self.entry_table(ref)
        if table is None:
            return
        if table in self.params:
            self.summary.entries.add((self.params[table], index, effect))
        elif row := self.entries.get((table, index)):
            row.end = self.time
            (row.writes if effect == "write" else row.reads)[self.time] = e

    def scan_counter(self, var: Cursor, step: Cursor) -> bool:
        # Accept one initialization (including a separate assignment) and
        # the loop's increment. Other updates can skip retained entries.
        starts = [c for c in var.get_children() if c.kind.is_expression()]
        for node in self.fn.walk_preorder():
            if node.kind == K.UNARY_OPERATOR:
                if node == step or operator(node) not in ("++", "--", "&"):
                    continue
            elif node.kind == K.BINARY_OPERATOR:
                if operator(node) != "=":
                    continue
            elif node.kind != K.COMPOUND_ASSIGNMENT_OPERATOR:
                continue
            target, *rest = node.get_children()
            target = unwrap(target)
            if target.kind == K.DECL_REF_EXPR and target.referenced == var:
                if node.kind != K.BINARY_OPERATOR:
                    return False
                starts.extend(rest)
        return len(starts) == 1 and integer_constant(starts[0]) == 0

    def scan_return(self, ref: _Ref, subscript: Cursor) -> None:
        # Recognize only the induction variable of a zero-based, unit-step
        # scan. An arbitrary subscript need not reach any retained entry.
        table = self.entry_table(ref)
        index = unwrap(subscript)
        if not self.loop or table not in self.params or index.kind != K.DECL_REF_EXPR:
            return
        var = index.referenced
        if var.kind != K.VAR_DECL or _persistent(var):
            return
        parts = list(self.loop.get_children())
        if self.loop.kind == K.WHILE_STMT:
            condition, body = parts
            if body.kind != K.COMPOUND_STMT:
                return
            step = list(body.get_children())[-1]
        elif self.loop.kind == K.FOR_STMT and len(parts) == 4:
            _, condition, step, _ = parts
        else:
            return
        if (
            condition.kind != K.BINARY_OPERATOR
            or operator(condition) != "<"
            or step.kind != K.UNARY_OPERATOR
            or operator(step) != "++"
        ):
            return
        left, limit = map(unwrap, condition.get_children())
        counter = unwrap(next(step.get_children()))
        if (
            left.kind == counter.kind == limit.kind == K.DECL_REF_EXPR
            and left.referenced == counter.referenced == var
            and limit.referenced in self.params
            and self.scan_counter(var, step)
        ):
            self.summary.scans.add((self.params[table], self.params[limit.referenced]))

    def stores(self) -> None:
        for root, items in self.saved.items():
            for dst, src, e in items:
                # Direct field relation, including a pointer to a member of
                # the enclosing record. Check identity before merging fields.
                same = root[:-1] == dst[:-1] and (len(dst) > 1 or _persistent(root[0]))
                embedded = (
                    len(dst) > 1
                    and same
                    and (src.address or root[-1].type.get_canonical().kind in _ARRAY)
                    or root == dst[:-1]
                    and src.shifted
                )
                if same or embedded:
                    # Local ownership evidence distinguishes instances
                    # even when they share a field declaration.
                    owners = self.owners.get(root[-1])
                    if owners and root not in owners and not embedded:
                        continue
                    self.analysis.stores.append(
                        (_Store(root, dst, e, src.shifted, embedded), self.fn)
                    )
                elif len(root) == 1 and not _persistent(root[0]):
                    # One temporary may initialize an owner and several views.
                    others = [
                        d
                        for d, r, _ in items
                        if d != dst and d[:-1] == dst[:-1] and not r.shifted
                    ]
                    if others:
                        for owner in others:
                            if symbol(root[0]) in self.analysis.owned:
                                self.owned(owner)
                            self.analysis.stores.append(
                                (_Store(owner, dst, e, src.shifted, False), self.fn)
                            )
                    elif (
                        root[0].kind == K.VAR_DECL
                        and symbol(root[0]) in self.analysis.owned
                    ):
                        self.analysis.stores.append(
                            (_Store(root, dst, e, src.shifted, False), self.fn)
                        )

    def carry_cursors(self, start: int, incoming: dict[Path, _Use]) -> None:
        # A cursor may first point outside a buffer, then be assigned a
        # position in it. Replay the uses of the incoming value with the
        # new origin, stopping at the last actual use before rebinding.
        for path, positions in self.positions.items():
            prev = incoming.get(path)
            if not prev:
                continue
            reads = {i: e for i, e in prev.reads.items() if i > start}
            writes = {i: e for i, e in prev.writes.items() if i > start}
            end = max((*reads, *writes), default=0)
            if not end:
                continue
            for origin, row in positions.items():
                # A table of independent pointers need not be borrowed
                # across iterations unless the loop changes its slots.
                base = origin.table or origin.path
                if origin.table and self.slot_writes.get(base, 0) <= start:
                    continue
                if row.start <= start or prev in self.groups[base]:
                    continue
                self.groups[base].append(
                    _Use(
                        path,
                        start,
                        row.born,
                        row.move or row.born,
                        reads,
                        writes,
                        end,
                        carried=True,
                    )
                )

    def cursors(self) -> None:
        for base, group in self.groups.items():
            names = set()
            evidence = []
            for row in group:
                if row.path == base or not row.end:
                    continue
                for peer in group:
                    if peer.entry is not None or row.path == peer.path:
                        continue
                    if row.entry is not None:
                        # Rebinding the source doesn't change the saved entry.
                        if peer.start > row.start:
                            continue
                    elif not (row.move or peer.move):
                        continue
                    if peer.path == base or row.entry is not None:
                        # Owners can be used before and after a temporary
                        # borrow. Require an actual use within the interval.
                        change = row.during(peer.writes)
                        use = row.during(peer.reads)
                        if not change and not (use and row.writes):
                            continue
                    else:
                        # Compare the later definition against aliases that
                        # were still live when it was created.
                        if not peer.start <= row.start < peer.end:
                            continue
                        change = next(iter(peer.writes.values()), None)
                        if not change and not row.writes:
                            continue
                        use = peer.born
                    names.update((_name(base), _name(row.path), _name(peer.path)))
                    if evidence:
                        continue
                    writer = peer if change else row
                    at = change or next(iter(row.writes.values()))
                    detail = (
                        f"Owner of {writer.label} passed for replacement"
                        if (writer.path, at) in self.replacements
                        else f"Write through {writer.label}"
                    )
                    evidence = [
                        self.evidence(row.born, row.origin_detail(base)),
                        self.evidence(at, detail),
                    ]
                    if row.entry is not None and change:
                        last = row.reads.get(row.end) or row.writes[row.end]
                        evidence.append(
                            self.evidence(last, f"Access through {row.label}")
                        )
                    elif use and (peer.path != base or not change):
                        detail = (
                            f"Use of {peer.label} while {row.label} is live"
                            if peer.path == base or row.entry is not None
                            else peer.origin_detail(base)
                        )
                        evidence.append(self.evidence(use, detail))
            if evidence:
                self.analysis.results.append(
                    InteriorPointer(
                        LOCAL,
                        "Overlapping cursors into one buffer",
                        tuple(sorted(names)),
                        tuple(evidence),
                    )
                )

    def call(self, e: Cursor, through: str) -> _Ref | None:
        args = [self.visit(arg) for arg in e.get_arguments()]
        fn = e.referenced
        if not fn:
            return None
        name = fn.spelling
        summary = self.analysis.summaries.get(symbol(fn), _Summary())
        if through in ("read", "write") and summary.scans:
            actuals = list(e.get_arguments())
            for i, bound in summary.scans:
                if max(i, bound) >= len(args) or not (arg := args[i]):
                    continue
                table = self.entry_table(arg)
                if table is None:
                    continue
                limit = integer_constant(actuals[bound])
                for slot, index in self.entries:
                    if slot != table or index < 0:
                        continue
                    if limit is None or index < limit:
                        # Any one of these entries may be selected. Require an
                        # observed write to the backing buffer for a conflict.
                        self.use_entry(arg, index, "read", e)
        for i, index, effect in summary.entries:
            if effect == "return":
                effect = through
            if effect and i < len(args) and (arg := args[i]):
                self.use_entry(arg, index, effect, e)
        for i, r in enumerate(args):
            self.access(r, e, _WRITE.get(name) == i)
        if name in _DROP and args and (arg := args[0]):
            self.owned(self.origin(arg).path)
        for i, tail in summary.writes:
            if i < len(args) and (arg := args[i]):
                if tail:
                    self.access(_Ref(self.origin(arg).path + tail), e, True)
                else:
                    self.access(arg, e, True)
                    if self.analysis.local and arg.address:
                        # Passing &record to a helper that replaces the
                        # record also changes what record->field denotes.
                        root = self.origin(arg).path
                        for base in tuple(self.groups):
                            if len(base) > len(root) and base[: len(root)] == root:
                                self.replacements.add((base, e))
                                row = self.use(_Ref(base))
                                row.writes[self.time] = e
                                row.end = self.time
        if name in _SEARCH and args and (arg := args[0]):
            return _Ref(arg.path, True)
        if len(summary.returns) == 1:
            i, tail, shifted = next(iter(summary.returns))
            if i < len(args) and (arg := args[i]):
                root = self.origin(arg).path if tail else arg.path
                return _Ref(root + tail, arg.shifted or shifted)
        return None

    def fresh(self, e: Cursor) -> bool:
        node = unwrap(e)
        if node.kind != K.CALL_EXPR or not node.referenced:
            return False
        return (
            node.spelling in _ALLOCATE
            or self.analysis.summaries.get(
                symbol(node.referenced), _Summary()
            ).allocates
        )

    def visit(
        self,
        node: Cursor,
        write: bool = False,
        address: bool = False,
        through: str = "",
        load: bool = False,
    ) -> _Ref | None:
        e = unwrap(node)
        kind = e.kind
        self.time += 1
        if kind == K.DECL_REF_EXPR:
            return (
                _Ref((e.referenced,))
                if address or e.type.get_canonical().kind in _PTR
                else None
            )
        if kind == K.CALL_EXPR:
            return self.call(e, through)
        children = list(e.get_children())
        if kind == K.VAR_DECL:
            if children:
                init = children[-1]
                src = self.visit(init, load=True)
                if e.type.get_canonical().kind == T.POINTER:
                    self.assign((e,), src, e)
                    if self.fresh(init):
                        self.owned((e,))
            return None
        # Track how a pointer loaded from an entry is consumed, separately
        # from reading or overwriting the entry itself.
        effect = "write" if write else "read"
        if kind == K.MEMBER_REF_EXPR and children:
            base = self.visit(
                children[0], address=True, through=through if address else effect
            )
            if base:
                origin = self.origin(base)
                # A field address in an indexed slot borrows the array,
                # even when the slot is accessed through a temporary.
                if (
                    address
                    and origin.shifted
                    and e.type.get_canonical().kind != T.POINTER
                ):
                    return _Ref(base.path, True)
                if base.shifted and not address:
                    # Track the element access without merging pointer
                    # members from different array elements into one field.
                    self.access(base, e, write)
                    return None
                if address or e.type.get_canonical().kind in _PTR:
                    # Header fields in two translation units have different
                    # libclang cursors even when they refer to the same slot.
                    member = self.analysis.fields.setdefault(
                        symbol(e.referenced), e.referenced
                    )
                    table = origin.table if address else None
                    return _Ref(origin.path + (member,), table=table)
                self.access(base, e, write)
            return None
        if kind == K.ARRAY_SUBSCRIPT_EXPR:
            ref = self.visit(children[0], through=effect)
            self.visit(children[1])
            element = e.type.get_canonical()
            if self.analysis.local and through and ref and element.kind == T.POINTER:
                if (index := integer_constant(children[1])) is not None:
                    self.use_entry(ref, index, through, e)
                elif through == "return":
                    self.scan_return(ref, children[1])
            if address and ref and element.kind != T.POINTER:
                return _Ref(ref.path, True)
            self.access(ref, e, write)
            if (
                self.analysis.local
                and ref
                and element.kind == T.POINTER
                and element.get_pointee().kind == T.RECORD
            ):
                table = self.origin(ref).path
                if write:
                    self.slot_writes[table] = self.time
                elif load or (address and not through):
                    return _Ref(ref.path, table=table)
            return None
        if kind == K.UNARY_OPERATOR:
            op = operator(e)
            x = unwrap(children[0])
            if op == "&" and x.kind == K.ARRAY_SUBSCRIPT_EXPR:
                arr, idx = x.get_children()
                ref = self.visit(arr, through=through)
                self.visit(idx)
                return _Ref(ref.path, True) if ref else None
            ref = self.visit(
                x,
                op in ("++", "--"),
                address=op == "&",
                through=effect if op == "*" else "",
            )
            if op == "&":
                if ref:
                    return _Ref(ref.path, ref.shifted, True, ref.table)
            elif op == "*":
                self.access(ref, e, write)
            elif op in ("++", "--") and ref:
                self.move(ref, e)
                return _Ref(ref.path, True)
            return None
        if kind in (K.BINARY_OPERATOR, K.COMPOUND_ASSIGNMENT_OPERATOR):
            op = operator(e)
            left, right = children
            mut = op == "=" or kind == K.COMPOUND_ASSIGNMENT_OPERATOR
            a = self.visit(left, mut, through=through if op in ("+", "-") else "")
            b = self.visit(right, load=op == "=" and a is not None)
            if op == "=" and a:
                self.assign(a.path, b, e)
                if self.fresh(right):
                    self.owned(a.path)
                return a
            if op == "=" and self.analysis.local:
                self.save_entry(unwrap(left), b, e)
            if op in ("+=", "-=") and a:
                self.move(a, e)
                return a
            if (
                op in ("+", "-")
                and (ref := a or b)
                and e.type.get_canonical().kind == T.POINTER
            ):
                return _Ref(ref.path, True)
            self.access(a, e)
            self.access(b, e)
            return None
        if kind == K.RETURN_STMT and children:
            ref = self.visit(children[0], through="return")
            if ref:
                self.access(ref, e)
                orig = self.origin(ref)
                if orig.path[0] in self.params:
                    self.summary.returns.add(
                        (self.params[orig.path[0]], orig.path[1:], orig.shifted)
                    )
                elif symbol(orig.path[-1]) in self.analysis.owned:
                    self.summary.allocates = True
            elif self.fresh(children[0]):
                self.summary.allocates = True
            return None
        if kind == K.IF_STMT and len(children) == 3:
            # Definitions created by the true arm aren't live in the false
            # arm. Retain recorded uses from both for the enclosing scope.
            cond, yes, no = children
            self.visit(cond)
            alias, active = self.alias.copy(), self.active.copy()
            entries = self.entries.copy()
            positions = self.positions.copy()
            self.visit(yes)
            self.alias, self.active = alias, active
            self.entries = entries
            then_positions, self.positions = self.positions, positions
            self.visit(no)
            # Either branch can supply the address used on the next iteration.
            for path, targets in then_positions.items():
                self.positions[path] = targets | self.positions.get(path, {})
            return None
        start = self.time
        if kind in _LOOP and self.analysis.local:
            incoming = self.active.copy()
            outer, self.loop = self.loop, e
        for c in children:
            self.visit(c)
        if kind in _LOOP and self.analysis.local:
            self.loop = outer
            self.carry_cursors(start, incoming)
            for path, prev in incoming.items():
                if prev.end <= start:
                    continue
                row = self.active.get(path)
                if row is prev:
                    prev.end = self.time
                elif row and row.move:
                    # A saved position can advance the incoming cursor.
                    # Its old value is live only through its last actual use.
                    base = self.origin(_Ref(path)).path
                    if prev in self.groups[base]:
                        prev.move = row.move
        return None


def analyze_interiors(
    project: Project, families: tuple[str, ...] = (STORED, LOCAL)
) -> list[InteriorPointer]:
    analysis = _Analysis(project, families)
    for decl in (*project.globals, *project.functions):
        body = _Body(analysis, decl)
        body.visit(decl)
        analysis.summaries[symbol(decl)] = body.summary
        if analysis.stored:
            body.stores()
        if analysis.local:
            body.cursors()
    if analysis.stored:
        analysis.collect_stores()
    return sorted(analysis.results, key=lambda f: (f.family, f.evidence, f.bindings))
