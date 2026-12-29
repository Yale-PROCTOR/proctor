"""Escape and mutation witnesses for independent synthetic C executables."""

import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

from stages.nontype.analysis import EscapingGlobalBorrow, analyze
from tests.test_nontype_analysis import CLI, database


def borrows(root: Path, src: str, **other: str) -> list[EscapingGlobalBorrow]:
    cc = database(root, source=src, **other)
    findings = analyze(root, cc, families=("escaping_global_borrows",))
    assert all(isinstance(f, EscapingGlobalBorrow) for f in findings)
    return [f for f in findings if isinstance(f, EscapingGlobalBorrow)]


def test_single_storage_many_escapes_across_files_and_cli(tmp_path: Path) -> None:
    [finding] = borrows(
        tmp_path,
        """
        extern char bytes[32];
        void update(char *p);
        char *tail(char *p);
        char *saved;
        char *get(void) { return tail(bytes); }
        void give(char **dest) { *dest = get(); }
        int main(void) {
            update(bytes);
            char *p;
            give(&p);
            saved = p;
        }
        """,
        helper="""
        #include <string.h>
        char bytes[32];
        char *tail(char *p) { return strchr(p + 1, 'x'); }
        void update(char *p) {
            char *q = p + 1;
            memset(q, 'x', 10);
        }
        """,
    )
    assert finding.bindings == ("bytes",)
    assert {e.location.function for e in finding.evidence} >= {"get", "give", "main"}
    assert any("saved" in e.detail for e in finding.evidence)
    data = subprocess.check_output(
        [
            sys.executable,
            CLI,
            tmp_path,
            "--compile-commands",
            tmp_path / "compile_commands.json",
            "--family",
            "escaping_global_borrows",
            "--json",
        ],
        text=True,
    )
    assert json.loads(data)["findings"] == json.loads(json.dumps([asdict(finding)]))
    assert finding in analyze(tmp_path, tmp_path / "compile_commands.json")


def test_same_named_local_statics_grouped_by_declaration(tmp_path: Path) -> None:
    findings = borrows(
        tmp_path,
        """
        typedef struct { int id; char data[20]; } Item;
        Item *first(void) { static Item slot; ++slot.id; return &slot; }
        char *second(void) {
            static Item slot;
            Item *p = &slot;
            p->data[0] = 'x';
            return p->data + 1;
        }
        char *unchanged(void) { static Item slot; slot.id++; return slot.data; }
        int main(void) { first(); second(); unchanged(); }
        """,
    )
    assert [f.bindings for f in findings] == [("first.slot",), ("second.slot",)]


@pytest.mark.parametrize(
    "write",
    [
        "owner.p[1] = 'a';",
        "char *p = owner.p; *p++ = 'a';",
        'memcpy(owner.p, "test", 5);',
        "owner.p = realloc(owner.p, 64);",
        "free(owner.p); owner.p = 0;",
    ],
)
def test_heap_owner_and_distinct_borrower(tmp_path: Path, write: str) -> None:
    [finding] = borrows(
        tmp_path,
        """
        #include <stdlib.h>
        #include <string.h>
        static struct { char *p; } owner;
        void *allocate(void) { return malloc(32); }
        void init(void) { owner.p = allocate(); }
        char *view(void) { return &owner.p[2]; }
        void change(void) { """
        + write
        + """ }
        int main(void) { init(); view(); change(); }
        """,
    )
    assert finding.bindings == ("owner.p",)
    assert {e.location.function for e in finding.evidence} >= {"change", "view"}


@pytest.mark.parametrize(
    "publish",
    [
        "published = &buf[2];",
        "save(buf);",
        "char *dest; fill(&dest);",
        "View result; set(&result);",
        "View tmp = {.p = buf}; shared = tmp;",
        "View tmp = {buf}; save_view(tmp);",
        "View tmp = {buf}; save_copy(&tmp);",
        "returned();",
        "allocated();",
    ],
)
def test_escape_channels(tmp_path: Path, publish: str) -> None:
    [finding] = borrows(
        tmp_path,
        """
        #include <stdlib.h>
        typedef struct { char *p; } View;
        static char buf[20], *published;
        static View shared;
        void save(char *p) { published = p; }
        void fill(char **out) { if (out) *out = buf; }
        void set(View *out) { out->p = buf; }
        void save_view(View v) { shared = v; }
        void save_copy(View *v) { shared = *v; }
        View returned(void) { View local = {buf}; return local; }
        View *allocated(void) {
            View *p = malloc(sizeof *p);
            p->p = buf;
            return p;
        }
        int main(void) { *buf = 'x'; """
        + publish
        + " }",
    )
    assert finding.bindings == ("buf",)


def test_static_pointer_and_selected_bytes_have_separate_mutability(
    tmp_path: Path,
) -> None:
    findings = borrows(
        tmp_path,
        """
        static const char *choice, *other;
        static const char *const fixed = "a";
        const char *get(int i) { choice = i ? "a" : "b"; return choice; }
        const char **slot(void) { other = fixed; return &other; }
        int main(int argc, char **argv) { get(argc); slot(); }
        """,
    )
    assert [f.bindings for f in findings] == [("other",)]


def test_only_retained_mutable_storage_counts(tmp_path: Path) -> None:
    assert not borrows(
        tmp_path,
        """
        #include <stdlib.h>
        extern void observe(char *);
        static char initialized[] = "text";
        char *stable(void) { return initialized; }
        static char local_use[8], *input, *cache;
        typedef struct { int x; char data[4]; } Row;
        Row copy(void) { static Row row; ++row.x; return row; }
        char *borrow(char *arg) { input = arg; input[0]++; return input; }
        char *take(void) { char *p = cache; cache = 0; return p; }
        void ignored(char **out) { if (out) *out = local_use; }
        void unused(void) { observe(stable()); *initialized = 'x'; }
        int main(int argc, char **argv) {
            stable();
            copy();
            borrow(argv[0]);
            cache = malloc(64);
            cache[0] = 'x';
            free(take());
            char *p = local_use;
            *p = 'b';
            observe(p);
            ignored(NULL);
        }
        """,
    )


def test_owner_retained_across_aliases(tmp_path: Path) -> None:
    [finding] = borrows(
        tmp_path,
        """
        static char storage[32], *cursor = storage;
        void advance(void) { *cursor++ = 'x'; }
        char *value(void) { return cursor; }
        int main(void) { advance(); value(); }
        """,
    )
    assert finding.bindings == ("storage",)
    assert any(e.location.function == "advance" for e in finding.evidence)
    assert any(e.location.function == "value" for e in finding.evidence)


def test_detachment_is_checked_at_each_return(tmp_path: Path) -> None:
    [finding] = borrows(
        tmp_path,
        """
        #include <stdlib.h>
        static char *borrowed, *transferred;
        void init(void) {
            borrowed = malloc(10);
            transferred = malloc(10);
            *borrowed = *transferred = 1;
        }
        char *view(int keep) {
            if (keep) return borrowed;
            free(borrowed);
            borrowed = 0;
            return 0;
        }
        char *take(void) {
            if (transferred) {
                char *p = transferred;
                transferred = 0;
                return p;
            }
            return 0;
        }
        int main(int n, char **v) { init(); view(n); free(take()); }
        """,
    )
    assert finding.bindings == ("borrowed",)


def test_pointer_arrays_and_published_records(tmp_path: Path) -> None:
    findings = borrows(
        tmp_path,
        """
        static char first[8], second[8];
        static char *aliases[] = {first};
        struct Row { char *p; };
        static struct Row table[] = {{second}};
        int main(void) { aliases[0][0]++; *table[0].p = 'x'; }
        """,
    )
    assert [f.bindings for f in findings] == [("first",), ("second",)]


def test_returned_records_keep_the_container_separate_from_its_fields(
    tmp_path: Path,
) -> None:
    [finding] = borrows(
        tmp_path,
        """
        #include <stdlib.h>
        typedef struct { int count; char *data; } Item;
        static char shared[8], unchanged[8];
        Item *make(void) {
            Item *item = malloc(sizeof *item);
            item->data = unchanged;
            return item;
        }
        Item wrap(char *p) { return (Item){.data = p}; }
        Item get(void) { ++*shared; return wrap(shared); }
        int main(void) {
            Item *item = make();
            item->count = 1;
            free(item);
            get();
        }
        """,
    )
    assert finding.bindings == ("shared",)
    assert any(e.location.function == "get" for e in finding.evidence)
