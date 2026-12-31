"""Local pointer origins and call effects in independent C projects."""

import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

from stages.nontype.analysis import ConflictingPointerArguments, analyze
from tests.test_nontype_analysis import CLI, database


def conflicts(root: Path, src: str, **other: str) -> list[ConflictingPointerArguments]:
    cc = database(root, source=src, **other)
    findings = analyze(root, cc, families=("conflicting_pointer_arguments",))
    assert all(isinstance(f, ConflictingPointerArguments) for f in findings)
    return [f for f in findings if isinstance(f, ConflictingPointerArguments)]


def test_forwarding_across_units_and_cli(tmp_path: Path) -> None:
    [finding] = conflicts(
        tmp_path,
        """
        typedef struct { int counts[8]; } Counts;
        void add(const Counts *a, double weight, const Counts *b, Counts *result);
        int main(void) {
            Counts x = {0}, y = {0};
            const Counts *read = &x;
            void *write = (void *)&x;
            add(read, 1.0, &y, write);
            add(&x, 1.0, &x, &y);
        }
        """,
        helper="""
        typedef struct { int counts[8]; } Counts;
        static void fill(int *dst, const int *a, const int *b) {
            for (int i = 0; i < 8; i++) dst[i] = a[i] + b[i];
        }
        void add(const Counts *a, double weight, const Counts *b, Counts *result) {
            fill(result->counts, a->counts, b->counts);
        }
        """,
    )
    assert finding.bindings == ("add argument 1", "add argument 4")
    [evidence] = finding.evidence
    assert evidence.location.function == "main"
    assert evidence.location.line == 8
    assert "1 (read)" in evidence.detail and "4 (write)" in evidence.detail
    assert "x" in evidence.detail
    data = subprocess.check_output(
        [
            sys.executable,
            CLI,
            tmp_path,
            "--compile-commands",
            tmp_path / "compile_commands.json",
            "--family",
            "conflicting_pointer_arguments",
            "--json",
        ],
        text=True,
    )
    assert json.loads(data)["findings"] == json.loads(json.dumps([asdict(finding)]))
    assert finding in analyze(tmp_path, tmp_path / "compile_commands.json")


def test_alias_groups_and_access_evidence(tmp_path: Path) -> None:
    found = conflicts(
        tmp_path,
        """
        void mutate(int *a, int *b, int *c, int *d, int *e, int *optional) {
            if (optional) *a += *b + *c;
            *d = *e;
        }
        int main(void) {
            int x = 0, y = 0;
            mutate(&x, &x, &x, &y, &y, &x);
        }
        """,
    )
    assert [f.bindings for f in found] == [
        ("mutate argument 1", "mutate argument 2", "mutate argument 3"),
        ("mutate argument 4", "mutate argument 5"),
    ]
    assert len(found[0].evidence) == 2
    assert "read/write" in found[0].evidence[0].detail


@pytest.mark.parametrize(
    "body, expected",
    [
        ("p = n ? &a : &b;", 1),
        ("if (n) p = &a;", 1),
        ("n && (p = &a);", 1),
        ("n || (p = &a);", 1),
        ("switch(n) { case 0: p = &a; break; default: p = &b; }", 1),
        ("if (n) { p = &a; return 0; }", 0),
        ("if (n) goto done; p = &a; done: ;", 1),
        ("p = n ? &a : &b; p = &b;", 0),
        ("p = &a; if(n) p = &b; else p = 0;", 0),
        ("p = &a; int **slot = &p; *slot = &b;", 0),
        ("while (n--) { p = &a; break; p = &b; }", 1),
        ("p = &a; do { p = &b; } while (n--);", 0),
        ("for (; n--; p = &a) continue;", 1),
        ("for (p = &a; ; ) { p = &b; break; }", 0),
        ("int *q = &b, *r = &b; while (n--) { p = q; q = r; r = &a; }", 1),
    ],
)
def test_branch_loop_and_overwrite(tmp_path: Path, body: str, expected: int) -> None:
    found = conflicts(
        tmp_path,
        f"""
        static void copy(const int *in, int *out) {{ *out = *in; }}
        int main(int n, char **argv) {{
            int a = 0, b = 1;
            int *p = &b;
            {body}
            copy(p, &a);
        }}
        """,
    )
    assert len(found) == expected


def test_no_effect_from_inspection_rebinding_sizeof_or_unknown_calls(
    tmp_path: Path,
) -> None:
    assert not conflicts(
        tmp_path,
        """
        extern void opaque(int *, int *);
        static void f(int *a, int *b, int *c, int *d) {
            if (a == b) a = c;
            b++;
            (void)sizeof(*c);
            *d = 4;
        }
        int main(void) {
            int a = 1;
            f(&a, &a, &a, &a);
            opaque(&a, &a);
        }
        """,
    )


def test_fields_offsets_casts_and_alias_returns(tmp_path: Path) -> None:
    findings = conflicts(
        tmp_path,
        """
        typedef struct { int x; int y; } Pair;
        typedef int *Ptr;
        int *second(Pair *p) { return &p->y; }
        int *at(Ptr p) { return p+2; }
        void alter(int *p, int *q) { ++*p; --*q; }
        void apply(Pair *p, int *q) { p->y = *q; }
        int main(void) {
            Pair a = {0}, b = {0};
            Ptr p = (Ptr)(void*)&a.y;
            alter(&a.x, &a.y);
            alter(&a.y, &b.y);
            alter(p, second(&a));
            apply(&a, &a.y);
            int x[5] = {0};
            alter(x+1, &x[2]);
            alter(at(x), &x[2]);
            Ptr t = x;
            t += 3;
            alter(t - 1, &x[2]);
            alter(t++, &x[4]);
            alter(t, &x[4]);
        }
        """,
    )
    assert [f.evidence[0].location.line for f in findings] == [13, 14, 17, 20, 22]


def test_libc_effects_and_copy_exclusions(tmp_path: Path) -> None:
    found = conflicts(
        tmp_path,
        """
        #include <string.h>
        void wrapper(char *a, char *b) { memmove(a, b, 10); }
        int main(void) {
            char b[10] = {0};
            memmove(b, b, sizeof b);
            memcpy(b, b, 0);
            wrapper(b, b);
        }
        """,
    )
    assert [f.bindings for f in found] == [("wrapper argument 1", "wrapper argument 2")]


def test_fresh_allocations_and_copies(tmp_path: Path) -> None:
    found = conflicts(
        tmp_path,
        """
        #include <stdlib.h>
        void f(int *p, int *q) { *p = *q; }
        int main(int n, char **argv) {
            int *old = calloc(1, sizeof(int));
            while (n--) {
                int *fresh = calloc(1, sizeof(int));
                f(fresh, old);
                free(old);
                old = fresh;
            }
            int *alias = old;
            f(old, alias);
            free(old);
        }
        """,
    )
    assert [f.evidence[0].location.line for f in found] == [13]


def test_dynamic_offsets_and_independent_parameters(tmp_path: Path) -> None:
    assert not conflicts(
        tmp_path,
        """
        void f(int *p, int *q) { *p = *q; }
        void use(int *p, int *q, int i, int j) {
            f(p, q);
            f(&p[i], &p[j]);
        }
        int main(int n, char **argv) {
            int a[20] = {0}, b[20] = {0};
            use(a, b, n % 10, n % 10 + 2);
        }
        """,
    )


@pytest.mark.parametrize(
    "initial, step, expected",
    [
        ("seed", "prev = p; p += STRIDE;", 0),
        ("seed", "prev = p; p += 0;", 1),
        ("p", "prev = p; p += STRIDE;", 1),
        ("seed", "prev = p; if (n & 1) p += STRIDE;", 1),
    ],
)
def test_loop_carried_block_positions(
    tmp_path: Path, initial: str, step: str, expected: int
) -> None:
    found = conflicts(
        tmp_path,
        f"""
        #define STRIDE 4
        void update(int out[4], const int in[]) {{
            for (int i = 0; i < STRIDE; ++i) out[i] += in[i];
        }}
        void scan(int *p, int *seed, int n) {{
            int *prev = {initial};
            for (int i = 0; i < n; ++i) {{
                update(p, prev);
                {step}
            }}
        }}
        int main(void) {{
            int data[16] = {{0}}, first[4] = {{0}};
            scan(data, first, 4);
        }}
        """,
    )
    assert len(found) == expected


def test_repeated_dynamic_pointer_and_indirect_reassignment(tmp_path: Path) -> None:
    found = conflicts(
        tmp_path,
        """
        void f(int *p, int *q) { *p = *q; }
        int main(int n, char **v) {
            int a[8] = {0};
            int *p = a + n % 8;
            f(p, p);
            int *x = a, *y = a+1, **slot = &y;
            *slot = a;
            f(x, y);
        }
        """,
    )
    assert [f.evidence[0].location.line for f in found] == [6, 9]


def test_mutable_owner_and_reallocated_storage(tmp_path: Path) -> None:
    [finding] = conflicts(
        tmp_path,
        """
        #include <stdlib.h>
        typedef struct { char *bytes; int count; } Buffer;
        void grow(Buffer *owner) {
            char *old = owner->bytes;
            owner->bytes = realloc(old, 16);
        }
        void append(Buffer *owner, const char *src) {
            grow(owner);
            owner->bytes[owner->count++] = *src;
        }
        int main(void) {
            Buffer buf;
            buf.count = 0;
            buf.bytes = calloc(8, 1);
            Buffer *alias = &buf;
            const char *p = alias->bytes + 1;
            append(&buf, p);
            free(buf.bytes);
        }
        """,
    )
    assert finding.bindings == ("append argument 1", "append argument 2")
    call, invalidation = finding.evidence
    assert "bytes" in call.detail
    assert "realloc" in invalidation.detail
    assert invalidation.location.function == "grow"


def test_lookup_result_and_recursive_call_across_units(tmp_path: Path) -> None:
    (tmp_path / "types.h").write_text(
        """
        typedef struct { char *script; } Item;
        typedef struct { Item **entries; } Map;
        typedef struct { int depth; Map table; } Engine;
        Item *lookup(Engine *, int);
        void replace(Engine *, int);
        """
    )
    [finding] = conflicts(
        tmp_path,
        """
        #include "types.h"
        void eval(Engine *engine, const char *text) {
            engine->depth++;
            if (*text) {
                Item *entry = lookup(engine, *text);
                eval(engine, entry->script);
            }
        }
        int main(void) {
            Engine e = {0};
            eval(&e, "");
            replace(&e, 0);
        }
        """,
        helper="""
        #include "types.h"
        #include <stdlib.h>
        static void *get(Map *m, int k) { return m->entries[k]; }
        Item *lookup(Engine *e, int k) { return get(&e->table, k); }
        static void drop(void *p) { free(p); }
        void replace(Engine *e, int k) {
            Item *item = lookup(e, k);
            drop(item->script);
            item->script = 0;
        }
        """,
    )
    assert finding.bindings == ("eval argument 1", "eval argument 2")
    site, invalidation = finding.evidence
    assert site.location.function == "eval"
    assert invalidation.location.function == "replace"
    assert "drop" in invalidation.detail and "script" in site.detail


def test_direct_and_child_conflicts_form_one_group(tmp_path: Path) -> None:
    [finding] = conflicts(
        tmp_path,
        """
        #include <stdlib.h>
        struct State { char *a, *b; int n; };
        void process(struct State *s, const struct State *other, char *a, char *b) {
            s->n = other->n + a[0] + b[1];
        }
        void clear(struct State *s) {
            free(s->a);
            free(s->b);
            s->a = s->b = 0;
        }
        void run(struct State *s) {
            process(s, s, s->a, s->b);
            clear(s);
        }
        int main(void) {
            struct State s = {0};
            run(&s);
        }
        """,
    )
    assert finding.bindings == tuple(f"process argument {i}" for i in range(1, 5))
    assert len([e for e in finding.evidence if e.location.function == "clear"]) == 2


@pytest.mark.parametrize(
    "call",
    [
        "read_only(s, s->script);",
        "inspect(s, s->script);",
        "evaluate(s, other->script);",
        "evaluate(s, s->title);",
        "evaluate(s, clone(s->script));",
        "const char *p = s->script; p = copy; evaluate(s, p);",
        "memcpy(copy, s->script, 2); evaluate(s, copy);",
        "const char *p = s->script; tick(s); copy[0] = p[0];",
        "s->script = copy; evaluate(s, s->script);",
        "take(s, s->script);",
    ],
)
def test_unrelated_or_nonborrowed_storage(tmp_path: Path, call: str) -> None:
    assert not conflicts(
        tmp_path,
        f"""
        #include <stdlib.h>
        #include <string.h>
        typedef struct {{ int n; char *script; const char *title; }} State;
        void replace(State *s) {{ free(s->script); s->script = 0; }}
        void tick(State *s) {{ s->n++; }}
        void evaluate(State *s, const char *p) {{ tick(s); s->n += *p; }}
        int read_only(State *s, const char *p) {{ return s->n + *p; }}
        void inspect(State *s, const char *p) {{ if (p) ++s->n; }}
        void take(State *s, char *p) {{ s->n = *p; free(p); }}
        char *clone(char *p) {{ char *c = malloc(2); memcpy(c, p, 2); return c; }}
        void run(State *s, State *other) {{
            char copy[8] = {{0}};
            {call}
        }}
        int main(void) {{
            State a = {{0}}, b = {{0}};
            run(&a, &b);
            replace(&a);
        }}
        """,
    )


def test_initialization_and_whole_owner_destruction(tmp_path: Path) -> None:
    assert not conflicts(
        tmp_path,
        """
        #include <stdlib.h>
        typedef struct { char *text; int n; } Config;
        typedef struct { char *text; } Other;
        void destroy(Config *c) { free(c->text); free(c); }
        void clear(Other *o) { free(o->text); o->text = 0; }
        void use(Config *c, const char *p) { c->n += p[0]; }
        int main(void) {
            Config *c = calloc(1, sizeof(*c));
            c->text = calloc(1, 4);
            use(c, c->text);
            destroy(c);
            Other o = {0};
            clear(&o);
        }
        """,
    )


def test_alias_freed_after_field_replacement(tmp_path: Path) -> None:
    [finding] = conflicts(
        tmp_path,
        """
        #include <stdlib.h>
        typedef struct State { int n; char *text; } State;
        const char *source(State *s) { return s->text; }
        void run(const char *p, State *s) { s->n += *p; }
        void replace(State *s, char *new_text) {
            char *old = s->text;
            s->text = new_text;
            free(old);
        }
        int main(void) {
            State s = {0, calloc(1, 8)};
            run(source(&s), &s);
            replace(&s, 0);
        }
        """,
    )
    assert (
        "Argument 1 (read) borrows State.text through argument 2"
        in finding.evidence[0].detail
    )
    assert finding.evidence[1].location.function == "replace"


def test_local_allocation_and_cleanup_are_not_replacement(tmp_path: Path) -> None:
    assert not conflicts(
        tmp_path,
        """
        #include <stdlib.h>
        typedef struct { int n; char *text; } State;
        void run(State *s, const char *text) { s->n += *text; }
        int main(void) {
            State s;
            s.text = calloc(1, 32);
            run(&s, s.text);
            free(s.text);
        }
        """,
    )


def test_live_lookup_and_saved_scope_across_callback(tmp_path: Path) -> None:
    [finding] = conflicts(
        tmp_path,
        """
        typedef struct { int value; } Entry;
        typedef struct { Entry **entries; int count; } Scope;
        typedef struct Engine { Scope *active; void (*watch)(struct Engine *); } Engine;
        Entry *lookup(Scope *scope, int index) { return scope->entries[index]; }
        void update(Engine *e) { lookup(e->active, 0)->value++; }
        void run(int mode, Engine *e) { if (mode) e->watch(e); }
        Entry *set(Engine *e, int index) {
            Scope *saved = e->active;
            Entry *item = lookup(saved, index);
            run(1, e);
            e->active = saved;
            return item;
        }
        int main(void) {
            Entry v = {1}, *entries[] = {&v};
            Scope s = {entries, 1};
            Engine e = {&s, update};
            return set(&e, 0)->value;
        }
        """,
    )
    assert finding.bindings == ("run argument 2", "item", "saved")
    call, *details = finding.evidence
    assert call.location.function == "set" and call.location.line == 11
    assert {e.location.line for e in details} == {6, 12, 13}
    assert any("item" in e.detail and e.location.line == 13 for e in details)


@pytest.mark.parametrize(
    "body, expected",
    [
        ("replace(s); return p->value;", 1),
        ("if (n) replace(s); return p->value;", 1),
        ("if (n) { replace(s); return 0; } return p->value;", 0),
        ("replace(s); p = lookup(s); return p->value;", 0),
        ("replace(s); if (n) p = lookup(s); return p->value;", 1),
        ("Entry **slot = &p; replace(s); *slot = lookup(s); return p->value;", 0),
        ("while (n--) { p->value++; replace(s); } return 0;", 1),
        ("while (n--) { p = lookup(s); p->value++; replace(s); } return 0;", 0),
        ("replace(other); return p->value;", 0),
        ("tick(s); return p->value;", 0),
        ("update(s); return p->value;", 1),
        ("update(s); return p->tag;", 0),
        ("lookup(s); return p->value;", 0),
        ("replace(s); return p != 0;", 0),
        ("int value = p->value; replace(s); return value;", 0),
        ("s->current = 0; replace(s); return p->value;", 0),
    ],
)
def test_live_borrow_flow(tmp_path: Path, body: str, expected: int) -> None:
    found = conflicts(
        tmp_path,
        f"""
        typedef struct {{ int value, tag; }} Entry;
        typedef struct {{ Entry *current, *other; int count; }} State;
        Entry *lookup(State *s) {{ return s->current; }}
        void change(Entry *p) {{ ++p->value; }}
        void update(State *s) {{ change(lookup(s)); }}
        void tick(State *s) {{ ++s->count; change(s->other); }}
        void replace(State *s) {{ s->current = s->other; }}
        int test(State *s, State *other, int n) {{
            Entry *p = lookup(s);
            {body}
        }}
        int main(int argc, char **argv) {{
            Entry a = {{0}}, b = {{0}};
            State s = {{&a, &b}}, t = {{&b, &a}};
            return test(&s, &t, argc);
        }}
        """,
    )
    assert len(found) == expected


def test_reallocation_across_units_and_taken_value(tmp_path: Path) -> None:
    (tmp_path / "types.h").write_text(
        """
        typedef struct { char *bytes; } Buffer;
        void grow(Buffer *);
        """
    )
    [finding] = conflicts(
        tmp_path,
        """
        #include "types.h"
        char *take(Buffer *b) { char *old = b->bytes; b->bytes = 0; return old; }
        int test(Buffer *a, Buffer *b) {
            char *taken = take(a);
            char *p = b->bytes + 1;
            grow(a);
            grow(b);
            return *taken + *p;
        }
        int main(void) { Buffer a = {0}, b = {0}; return test(&a, &b); }
        """,
        helper="""
        #include "types.h"
        #include <stdlib.h>
        void grow(Buffer *b) { b->bytes = realloc(b->bytes, 64); }
        """,
    )
    assert finding.bindings == ("grow argument 1", "p")
    assert finding.evidence[0].location.line == 8
    assert any(e.location.function == "grow" for e in finding.evidence)


def test_inline_table_and_independent_field(tmp_path: Path) -> None:
    [finding] = conflicts(
        tmp_path,
        """
        typedef struct { int value; } Entry;
        typedef struct { Entry entries[4], spare; } State;
        Entry *lookup(State *s, int i) { return &s->entries[i]; }
        void tick(State *s) { s->spare.value++; }
        void update(State *s, int i) { s->entries[i].value++; }
        int test(State *s, int i) {
            Entry *p = lookup(s, i);
            tick(s);
            update(s, i);
            return p->value;
        }
        int main(void) { State s = {0}; return test(&s, 2); }
        """,
    )
    assert finding.bindings == ("update argument 1", "p")
