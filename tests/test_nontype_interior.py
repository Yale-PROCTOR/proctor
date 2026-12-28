"""Stored positions in synthetic C projects."""

from __future__ import annotations

from pathlib import Path


from stages.nontype.analysis import InteriorPointer, analyze
from tests.test_nontype_analysis import database


def positions(root: Path, source: str) -> list[InteriorPointer]:
    cc = database(root, source=source)
    return [
        f
        for f in analyze(root, cc, families=("stored_interior",))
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
