"""Stored positions and competing local cursors in synthetic C projects."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

from stages.nontype.analysis import InteriorPointer, analyze
from tests.test_nontype_analysis import CLI, database


def positions(root: Path, source: str) -> list[InteriorPointer]:
    cc = database(root, source=source)
    return [
        f
        for f in analyze(root, cc, families=("stored_interior", "local_cursor"))
        if isinstance(f, InteriorPointer)
    ]


def test_owner_and_initially_equal_cursor_across_helpers(tmp_path: Path) -> None:
    [finding] = positions(
        tmp_path,
        """
        #include <stdlib.h>
        struct Stream { char *owner, *view; };
        static void init(struct Stream *s) {
            s->view = s->owner = calloc(8, 1);
        }
        static void trim(struct Stream *s) { ++s->view; }
        static void grow(struct Stream *s) {
            s->owner = realloc(s->owner, 20);
            s->view = s->owner + 1;
        }
        int main(void) {
            struct Stream s;
            init(&s);
            trim(&s);
            grow(&s);
            free(s.owner);
        }
        """,
    )
    assert finding.family == "stored_interior"
    assert finding.bindings == ("owner", "view")
    assert [e.location.function for e in finding.evidence] == ["init", "trim"]


def test_embedded_fields_and_const_view_of_owned_sibling(tmp_path: Path) -> None:
    results = positions(
        tmp_path,
        """
        #include <stdlib.h>
        struct Frame {
            int sample, *selected;
            char data[4], *pos;
            char *rows;
            const char *finish;
        };
        int main(void) {
            struct Frame f;
            struct Frame *same = &f;
            same->selected = &f.sample;
            f.pos = &same->data[1];
            char *values = malloc(16);
            f.rows = values;
            same->finish = values + 16;
            free(f.rows);
        }
        """,
    )
    assert {f.bindings for f in results} == {
        ("sample", "selected"),
        ("data", "pos"),
        ("rows", "finish"),
    }


def test_related_positions_group_by_storage_across_copies(tmp_path: Path) -> None:
    [finding] = positions(
        tmp_path,
        """
        #include <stdlib.h>
        #include <string.h>
        struct Packet { int *first, *middle, *last; };
        static void build(struct Packet *p) {
            p->first = malloc(4 * sizeof(int));
            p->middle = p->first + 2;
            p->last = p->middle + 2;
            *p->middle = 7;
        }
        int main(void) {
            struct Packet a, b;
            build(&a);
            memcpy(&b, &a, sizeof b);
            b.first = malloc(4 * sizeof(int));
            b.middle = b.first + 2;
            free(b.first);
            free(a.first);
        }
        """,
    )
    assert finding.bindings == ("first", "middle", "last")


def test_mutable_global_positions_grouped_and_read_only_views_unreported(
    tmp_path: Path,
) -> None:
    [finding] = positions(
        tmp_path,
        """
        static char digits[8];
        static char *out = digits;
        static const char *limit = &digits[7];
        static const char text[] = "hello";
        static const char *part = text + 1;
        static int fallback;
        static int *current = &fallback;
        int main(void) {
            *out++ = *part;
            *current = 1;
            return out == limit;
        }
        """,
    )
    assert set(finding.bindings) == {"digits", "out", "limit"}


def test_external_borrows_different_instances_and_node_edges(tmp_path: Path) -> None:
    assert (
        positions(
            tmp_path,
            """
        #include <stdlib.h>
        struct Dir { const char *base, *entry; };
        struct Node { struct Node *left, *right; };
        static void attach(struct Dir *a, struct Dir *b, const char *text) {
            a->base = text;
            a->entry = a->base + 1;
            b->base = malloc(4);
            a->entry = b->base + 2;
        }
        int main(void) {
            struct Dir a, b;
            attach(&a, &b, "abcd");
            free((void *)b.base);
            struct Node root = {0}, leaf = {0};
            root.left = &leaf;
            root.right = root.left;
        }
        """,
        )
        == []
    )


def test_position_survives_owner_swap_and_helper_writes_across_units(
    tmp_path: Path,
) -> None:
    (tmp_path / "stream.h").write_text("""
        struct Stream { char *data; };
        char *locate(struct Stream *);
        void fill(struct Stream *);
        void swap(struct Stream **, struct Stream **);
    """)
    cc = database(
        tmp_path,
        library="""
        #include "stream.h"
        char *locate(struct Stream *s) {
            char *p = s->data;
            p++;
            return p;
        }
        void fill(struct Stream *s) { s->data[1] = 3; }
        void swap(struct Stream **a, struct Stream **b) {
            struct Stream *t = *a; *a = *b; *b = t;
        }
        """,
        client="""
        #include "stream.h"
        int main(void) {
            char first[8] = {0}, second[8] = {0};
            struct Stream left = {first}, right = {second};
            struct Stream *a = &left, *b = &right;
            char *keep = locate(a);
            swap(&a, &b);
            char *view = locate(a);
            fill(a);
            return *keep + *view;
        }
        """,
    )
    results = analyze(tmp_path, cc, families=("local_cursor",))
    assert [(f.family, f.bindings) for f in results] == [
        ("local_cursor", ("keep", "left.data", "view")),
    ]
    assert any("replacement" in e.detail for e in results[0].evidence)


def test_writing_aliases_and_direct_base_uses(tmp_path: Path) -> None:
    results = positions(
        tmp_path,
        """
        static void update(char *out) { out[0] = 3; }
        static int walk(char *buf) {
            char *write = buf;
            char *read = &buf[2];
            *write++ = *read;
            return *read++ + *write;
        }
        static int fill(char *bytes) {
            char *cursor = bytes + 2;
            update(bytes);
            return *cursor;
        }
        static int reverse(char *s) {
            char *p = s;
            *p++ = 1;
            return s[0] + *p;
        }
        int main(void) {
            char buf[10] = {0};
            return walk(buf) + fill(buf) + reverse(buf);
        }
        """,
    )
    assert [f.bindings for f in results] == [
        ("buf", "read", "write"),
        ("bytes", "cursor"),
        ("p", "s"),
    ]
    assert all(f.family == "local_cursor" for f in results)
    assert all(e.location.line > 0 for f in results for e in f.evidence)


def test_pointer_array_retains_buffer_across_direct_writes(tmp_path: Path) -> None:
    [finding] = positions(
        tmp_path,
        """
        #include <stdlib.h>
        enum { First, Second };
        static char *select_byte(char **parts, int first) {
            if (first) return parts[First];
            return parts[Second] + 1;
        }
        static int fill(unsigned *words, int first) {
            char **parts = malloc(2 * sizeof *parts);
            parts[First] = "x";
            parts[Second] = (char *)words;
            words[0] = 7;
            int value = *select_byte(parts, first);
            free(parts);
            return value;
        }
        int main(void) {
            unsigned words[4] = {0};
            return fill(words, 0);
        }
        """,
    )
    assert finding.family == "local_cursor"
    assert finding.bindings == ("parts", "words")
    assert [e.detail for e in finding.evidence] == [
        "parts[1] retains words",
        "Write through words",
        "Access through parts[1]",
    ]


def test_write_through_saved_entry_after_reading_base(tmp_path: Path) -> None:
    [finding] = positions(
        tmp_path,
        """
        static void update(int **parts) { parts[0][1] = 1; }
        int main(void) {
            int values[2] = {0}, *parts[1], *slice = values;
            int **alias = parts;
            alias[0] = slice;
            int old = slice[1];
            update(parts);
            return old;
        }
        """,
    )
    assert finding.bindings == ("parts", "slice", "values")
    assert any(e.detail == "Write through parts[0]" for e in finding.evidence)


def test_registration_helper_and_scanned_table(tmp_path: Path) -> None:
    [finding] = positions(
        tmp_path,
        """
        static int count;
        static void append(char ***table, char *p) { (*table)[count++] = p; }
        static char *find(char **table, int key) {
            for (int i = 0; i < count; i++)
                if (table[i][0] == key) return table[i];
            return 0;
        }
        int main(void) {
            char text[4] = {0}, other[4] = {0}, *slots[2], **index = slots;
            append(&index, text);
            append(&index, other);
            text[0] = 1;
            return *find(index, 1);
        }
        """,
    )
    assert finding.family == "local_cursor"
    assert [e.detail for e in finding.evidence] == [
        "slots[*] retains text",
        "Write through text",
        "Access through slots[*]",
    ]


def test_registered_record_array_behind_a_wrapper(tmp_path: Path) -> None:
    [finding] = positions(
        tmp_path,
        """
        struct Span { int length; char *bytes; };
        struct Set { struct Span *items; };
        static char *first(struct Span *item) { return item->bytes; }
        static char *find(struct Set *s, int n) {
            for (int i = 0; i < n; i++) {
                char *p = first(&s->items[i]);
                if (p) return p;
            }
            return 0;
        }
        int main(void) {
            char text[4], other[4];
            struct Span items[2];
            items[0] = (struct Span){.bytes = text, .length = 4};
            items[1] = (struct Span){4, other};
            struct Set set = {items};
            text[0] = 1;
            return *find(&set, 2);
        }
        """,
    )
    assert finding.bindings == ("items.bytes", "text")
    assert finding.evidence[0].detail == "items[0].bytes retains text"


def test_appended_record_initializer_and_reverse_lookup(tmp_path: Path) -> None:
    [finding] = positions(
        tmp_path,
        """
        struct Slot { char *buf; };
        struct Table { struct Slot rows[2]; int used; };
        static void add(struct Table *t, char *buf) {
            t->rows[t->used++] = (struct Slot){buf};
        }
        static char *find(struct Table *t) {
            for (int i = t->used - 1; i >= 0; --i)
                if (t->rows[i].buf) return t->rows[i].buf;
            return 0;
        }
        int main(void) {
            char bytes[8];
            struct Table table = {0};
            add(&table, bytes);
            bytes[0] = 1;
            return *find(&table);
        }
        """,
    )
    assert finding.bindings == ("bytes", "table.rows.buf")


def test_linked_registration_through_helpers(tmp_path: Path) -> None:
    [finding] = positions(
        tmp_path,
        """
        struct Link { int *data; struct Link *next; };
        static struct Link *head;
        static void push(struct Link *link, int *p) {
            link->data = p;
            link->next = head;
            head = link;
        }
        static void add(int *p) {
            static struct Link entries[2];
            static int used;
            push(&entries[used++], p);
        }
        static int *find(int value) {
            for (struct Link *p = head; p; p = p->next)
                if (*p->data == value) return p->data;
            return 0;
        }
        int main(void) {
            int a[2] = {0}, b[2] = {0};
            add(a);
            add(b);
            a[0] = 5;
            return *find(5);
        }
        """,
    )
    assert finding.bindings == ("a", "head.data")


def test_computed_table_lookup_after_writing_retained_buffer(tmp_path: Path) -> None:
    [finding] = positions(
        tmp_path,
        """
        static char *select_byte(char **pages, unsigned offset) {
            return pages[offset / 8] + (offset % 8);
        }
        int main(int argc, char **argv) {
            char bytes[8] = {0}, *pages[] = {bytes};
            bytes[1] = 7;
            return *select_byte(pages, argc % 8);
        }
        """,
    )
    assert finding.bindings == ("bytes", "pages")


@pytest.mark.parametrize(
    "read",
    [
        "*select_byte(table.slots, 4)",
        "first(&table) != 0",
        "*table.slots[1]",
    ],
)
def test_unselected_or_unused_pointer_table_entry(tmp_path: Path, read: str) -> None:
    assert not positions(
        tmp_path,
        f"""
        struct Table {{ char **slots; }};
        static char *first(struct Table *t) {{ return t->slots[0]; }}
        static char *select_byte(char **pages, int offset) {{
            return pages[offset / 4] + offset % 4;
        }}
        int main(void) {{
            char bytes[4], other[4] = {{0}}, *slots[] = {{0, other}};
            struct Table table = {{slots}};
            table.slots[0] = bytes;
            bytes[0] = 1;
            return {read};
        }}
        """,
    )


def test_indirect_write_through_returned_record_field(tmp_path: Path) -> None:
    [finding] = positions(
        tmp_path,
        """
        struct Buffer { char *start; };
        static char *at(struct Buffer *b, int n) { return b->start + n; }
        int main(void) {
            char buf[2] = {0};
            struct Buffer b = {buf};
            int old = buf[1];
            char *pos = at(&b, 1);
            *pos = 3;
            return old;
        }
        """,
    )
    assert finding.bindings == ("b.start", "buf")
    assert any(e.detail == "Write through b.start" for e in finding.evidence)


@pytest.mark.parametrize(
    "body",
    [
        "return *find(&a);",
        "x[0] = 1; return find(&a) != 0;",
        "x[0] = 1; char *p = find(&a); return p == x;",
        "x[0] = 1; return *find(&b);",
        "x[0] = 1; return *a.other;",
        "x[0] = 1; put(&a, y); return *find(&a);",
        "x[0] = 1; a.data = 0; return find(&a) ? *find(&a) : 0;",
        "int old = *find(&a); x[0] = 1; return old;",
        "a.other = x; *find(&a) = 1; return 0;",
        "x[0] = 1; return *borrow(x);",
    ],
)
def test_no_conflicting_access_via_registered_buffer(tmp_path: Path, body: str) -> None:
    assert not positions(
        tmp_path,
        f"""
        struct Set {{ char *data, *other; }};
        static void put(struct Set *s, char *p) {{ s->data = p; }}
        static char *find(struct Set *s) {{ return s->data; }}
        static char *borrow(char *p) {{ return p; }}
        int main(void) {{
            char x[2] = {{0}}, y[2] = {{0}};
            struct Set a = {{0, y}}, b = {{y, 0}};
            put(&a, x);
            {body}
        }}
        """,
    )


@pytest.mark.parametrize(
    "scan",
    [
        "int i; i = 0; while (i < n) { if (keys[i] == key) return &p[i][1]; ++i; }",
        "for (int i = 0; i < n; ++i) if (keys[i] == key) return p[i] + 1;",
    ],
)
def test_pointer_table_lookup_after_writing_retained_buffer(
    tmp_path: Path, scan: str
) -> None:
    [finding] = positions(
        tmp_path,
        f"""
        static char *find(char **p, int *keys, int n, int key) {{
            {scan}
            return 0;
        }}
        int main(void) {{
            char text[4] = {{0}}, other[4] = {{0}}, *parts[2];
            int keys[2] = {{1, 2}}, count = 2;
            parts[0] = other;
            parts[1] = text;
            int old = other[0];
            text[1] = 7;
            *find(parts, keys, count, 2) = 9;
            return old;
        }}
        """,
    )
    assert finding.family == "local_cursor"
    assert finding.bindings == ("parts", "text")
    assert [e.detail for e in finding.evidence] == [
        "parts[1] retains text",
        "Write through text",
        "Access through parts[1]",
    ]


@pytest.mark.parametrize(
    "body",
    [
        "text[0] = 1; return *find(parts, 1);",
        "parts[0] = text; parts[1] = other; text[0] = 1; return *find(parts + 1, 1);",
        "char *list[] = {other}; text[0] = 1; return *find(list, 1);",
        "text[0] = 1; return find(parts, 2) != 0;",
        "text[0] = 1; parts[1] = other; return *find(parts, 2);",
        "int key = 0; text[0] = 1; return *at(parts, key);",
        "int old = *find(parts, 2); text[0] = 1; return old;",
        "return text[0] + *find(parts, 2);",
    ],
)
def test_table_lookup_without_overlap(tmp_path: Path, body: str) -> None:
    assert not positions(
        tmp_path,
        f"""
        static char *find(char **p, int n) {{
            for (int i = 0; i < n; ++i) if (p[i]) return p[i];
            return 0;
        }}
        static char *at(char **p, int i) {{ return p[i]; }}
        int main(void) {{
            char text[2] = {{0}}, other[2] = {{0}}, *parts[2];
            parts[0] = other;
            parts[1] = text;
            {body}
        }}
        """,
    )


@pytest.mark.parametrize(
    "scan",
    [
        "for (int i = 2; i < n; ++i) if (p[i]) return p[i];",
        "for (int i = 0; i < n; i += 2) if (p[i]) return p[i];",
        "int i = 0; while (i < n) { if (p[i]) return p[i]; ++i; ++i; }",
        "for (int i = 0; i < n; ++i) if (p[i]) return p[key];",
    ],
)
def test_lookup_skipping_or_not_indexing_by_counter(tmp_path: Path, scan: str) -> None:
    assert not positions(
        tmp_path,
        f"""
        static char *find(char **p, int n, int key) {{
            {scan}
            return 0;
        }}
        int main(void) {{
            char text[2] = {{0}}, other[2] = {{0}}, *parts[3];
            parts[0] = parts[2] = other;
            parts[1] = text;
            text[0] = 1;
            return *find(parts, 3, 0);
        }}
        """,
    )


@pytest.mark.parametrize(
    "body",
    [
        "return data[0] + *parts[0];",
        "int n = *parts[0]; data[0] = 1; return n;",
        "*parts[0] = 1; return *parts[0];",
        "data[0] = 1; parts[0] = other; return *parts[0];",
        "data[0] = 1; char **p = parts; p[0] = other; return *parts[0];",
        "data[0] = 1; return *parts[1];",
        "data[0] = 1; return second(parts);",
        "data = other; data[0] = 1; return *parts[0];",
        "data[0] = 1; return parts[0] != 0;",
        "data[0] = 1; return argc > 1 ? argv[1][0] : 0;",
    ],
)
def test_pointer_array_without_overlapping_mutation(tmp_path: Path, body: str) -> None:
    assert not positions(
        tmp_path,
        f"""
        static int second(char **p) {{ return *p[1]; }}
        static int run(char *data, int argc, char **argv) {{
            char other[4] = {{0}}, *parts[2];
            parts[0] = data;
            parts[1] = other;
            {body}
        }}
        int main(int argc, char **argv) {{
            char text[4] = {{0}};
            return run(text, argc, argv);
        }}
        """,
    )


@pytest.mark.parametrize(
    ("storage", "body"),
    [
        (
            "struct Cell *cells",
            """
            struct Cell *cur = &q->cells[i];
            if (cur->keep) link = &cur->next;
            else *link = cur->next;
            """,
        ),
        (
            "struct Cell *cells",
            """
            if (!q->cells[i].keep) *link = q->cells[i].next;
            else link = &q->cells[i].next;
            """,
        ),
        (
            "struct Cell **cells",
            """
            struct Cell *cur = q->cells[i];
            if (!cur->keep) {
                *link = cur->next;
                q->cells[i] = 0;
            } else link = &cur->next;
            """,
        ),
        (
            "struct Cell **cells",
            """
            if (q->cells[i]->keep) link = &q->cells[i]->next;
            else {
                *link = q->cells[i]->next;
                q->cells[i] = 0;
            }
            """,
        ),
    ],
)
def test_loop_carries_link_to_previous_array_element(
    tmp_path: Path, storage: str, body: str
) -> None:
    [finding] = positions(
        tmp_path,
        f"""
        struct Cell {{ int next, keep; }};
        struct Queue {{ int head; {storage}; }};
        static void remove_dead(struct Queue *q) {{
            int *link = &q->head;
            while (*link >= 0) {{
                int i = *link;
                {body}
            }}
        }}
        int main(void) {{
            struct Queue q = {{ -1, 0 }};
            remove_dead(&q);
        }}
        """,
    )
    assert finding.family == "local_cursor"
    assert {"q.cells", "link"}.issubset(finding.bindings)
    assert any("next iteration" in e.detail for e in finding.evidence)
    assert any("Write through link" in e.detail for e in finding.evidence)


@pytest.mark.parametrize(
    "update",
    [
        "cur->keep = 0;",
        "cur->keep = 0; *link = 1;",
        "other[i] = 0;",
        "cells[i] = 0; link = &head;",
    ],
)
def test_no_carried_link_into_unchanged_or_reset_pointer_table(
    tmp_path: Path, update: str
) -> None:
    assert not positions(
        tmp_path,
        f"""
        struct Cell {{ int next, keep; }};
        int main(void) {{
            struct Cell vals[2] = {{0}};
            struct Cell *cells[2], *other[2];
            cells[0] = vals;
            cells[1] = vals + 1;
            int head = 0, *link = &head;
            for (int i = 0; i < 2; ++i) {{
                struct Cell *cur = cells[i];
                *link = cur->next;
                link = &cur->next;
                {update}
            }}
        }}
        """,
    )


def test_cursor_advanced_by_copying_a_search_position(tmp_path: Path) -> None:
    [finding] = positions(
        tmp_path,
        """
        #include <string.h>
        int main(void) {
            char buf[4] = {0};
            char *p = buf;
            buf[0] = 'x';
            char *end = buf + 4;
            while (p != end) {
                char *next = memchr(p, 'x', end - p);
                if (next) ++next;
                else next = end;
                p = next;
            }
        }
        """,
    )
    assert finding.bindings == ("buf", "p")
    assert [e.detail for e in finding.evidence] == [
        "p derived from buf",
        "Write through buf",
    ]


def test_nullable_previous_position_and_pointer_array(tmp_path: Path) -> None:
    [finding] = positions(
        tmp_path,
        """
        struct Item { int id; };
        int main(void) {
            struct Item cells[3] = {0};
            struct Item *pointers[3] = {cells, cells + 1, cells + 2};
            int *prev = 0, *other = 0;
            for (int i = 0; i < 3; ++i) {
                cells[i].id++;
                if (prev) *prev = i;
                prev = &cells[i].id;
                pointers[i]->id++;
                if (other) *other = i;
                other = &pointers[i]->id;
            }
        }
        """,
    )
    assert finding.bindings == ("cells", "prev")


@pytest.mark.parametrize(
    "body",
    [
        "cells[i].tag = 1; link = &cells[i].next;",
        "if (cells[i].tag) link = &cells[i].next;",
        "*link = other[i].next; link = &cells[i].next;",
        "*link = cells[i].next; link = &cells[i].next; link = &head;",
    ],
)
def test_no_carried_conflict_after_last_use_or_reset(tmp_path: Path, body: str) -> None:
    assert not positions(
        tmp_path,
        f"""
        struct Cell {{ int next, tag; }};
        int main(void) {{
            struct Cell cells[2] = {{0}}, other[2] = {{0}};
            int head = 0, *link = &head;
            for (int n = 0; n < 2; ++n) {{
                int i = *link;
                {body}
            }}
        }}
        """,
    )


@pytest.mark.parametrize(
    "code",
    [
        "char *p = s, *end = s+4; while (p < end && *p) ++p; return p-s;",
        "char *p = s+2; *p++ = 1; s[0] = 3; return s[1];",
        "char *p = s+2; *p++ = 1; char *q = s+4; return *q;",
        "char *p = s+2; *p++ = 1; s[0] = 3; p = s+4; return *p;",
        "char *p = s+2; if (argc) *p = 1; else { s[0] = 2; p=s+3; } return *p;",
        "char *p = s; char *q = s; *p = 1; return *q;",
        "char *p = select_field(s); update(t); return *p;",
        "update(s); char *p = s; "
        "for (int i=0; i<2; i++) { char *next = p+1; argc += *p; p = next; } return argc;",
        "char *p = s; update(s); "
        "for (int i=0; i<2; i++) { argc += *p; p = t+1; } return argc;",
        "char *p = s; update(s); "
        "for (int i=0; i<2; i++) { argc += *p; p = s+1; p = s; } return argc;",
        "char *p = s; "
        "for (int i=0; i<2; i++) { argc += *p; update(s); p = s+1; } return argc;",
    ],
)
def test_read_only_separate_lifetimes_and_unrelated_storage(
    tmp_path: Path, code: str
) -> None:
    assert (
        positions(
            tmp_path,
            f"""
        static char *select_field(char *s) {{ return s + 1; }}
        static void update(char *s) {{ *s = 1; }}
        int main(int argc, char **argv) {{
            char s[8] = {{0}}, t[8] = {{0}};
            {code}
        }}
        """,
        )
        == []
    )


def test_selectors_and_default_cli_agree_with_api(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        source="""
        struct State { char data[4], *keep; };
        int main(void) {
            struct State s = {0};
            s.keep = s.data + 2;
            char *p = s.data + 1;
            s.data[0] = 5;
            return *p;
        }
        """,
    )
    expected = analyze(tmp_path, cc)
    assert {f.family for f in expected} == {"local_cursor", "stored_interior"}
    for finding in expected:
        assert analyze(tmp_path, cc, families=(finding.family,)) == [finding]
    args = [sys.executable, CLI, tmp_path, "--compile-commands", cc]
    result = subprocess.run(
        [*args, "--json"], text=True, capture_output=True, check=True
    )
    assert json.loads(result.stdout)["findings"] == json.loads(
        json.dumps([asdict(f) for f in expected])
    )
    result = subprocess.run(
        [*args, "--family", "local_cursor"], text=True, capture_output=True, check=True
    )
    assert "Bindings: p, s.data" in result.stdout
    assert "stored_interior" not in result.stdout
