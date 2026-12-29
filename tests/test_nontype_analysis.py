"""C storage analysis over synthetic, independent projects."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from stages.nontype.analysis import AnalysisError, analyze

CLI = Path(__file__).resolve().parents[1] / "stages/nontype/analyze.py"


def database(root: Path, **sources: str) -> Path:
    entries = []
    for name, source in sources.items():
        filename = f"{name}.c"
        (root / filename).write_text(source)
        entries.append(
            {
                "file": filename,
                "directory": str(root),
                "arguments": ["cc", "-std=c11", "-c", filename, "-o", f"{name}.o"],
            }
        )
    path = root / "compile_commands.json"
    path.write_text(json.dumps(entries))
    return path


def test_group_constructors_and_follow_wrapped_allocators(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        storage="""
        #include <stdlib.h>
        static void *require(void *p) { if (!p) abort(); return p; }
        void *reserve(size_t n) { return require(malloc(n)); }
        void *grow(void *p, size_t n) { return require(realloc(p, n)); }
        """,
        use="""
        #include <stdlib.h>
        void *reserve(size_t n);
        void *grow(void *, size_t n);
        typedef struct { long *items; long *spare; } Batch;
        static Batch *build(size_t n) {
            size_t bytes = sizeof(Batch) + (2 * n) * sizeof(long);
            Batch *p = reserve(bytes);
            Batch *alias = p;
            alias->items = (long *)((char *)p + sizeof(*alias));
            p->spare = p->items + n;
            return p;
        }
        static Batch *resize(Batch *b, size_t n) {
            Batch *q = grow(b, sizeof *q + n * sizeof(long));
            long *values = (long *)&q[1];
            q->items = values;
            return q;
        }
        static Batch *unused(void) {
            Batch *p = reserve(sizeof *p + 24);
            p->items = (long *)(p + 1);
            return p;
        }
        int main(void) { free(resize(build(5), 50)); }
        """,
    )
    [finding] = analyze(tmp_path, cc, families=("heterogeneous_allocation",))
    assert finding.family == "heterogeneous_allocation"
    assert [(s.file, s.function) for s in finding.allocation_sites] == [
        ("use.c", "build"),
        ("use.c", "resize"),
    ]
    assert "items: long *" in finding.regions
    assert "spare: long *" in finding.regions
    assert all(e.location.line > 0 for e in finding.evidence)


def test_hidden_prefix_with_resize_and_alternative_origins(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        image="""
        #include <stdlib.h>
        #define GET malloc
        typedef unsigned char *Image;
        static size_t skip(int extended) { return extended ? 2 : 1; }
        Image update(Image old, size_t bytes, int extended) {
            size_t prefix = skip(extended);
            void *base;
            if (old) base = realloc(old - prefix, bytes + prefix);
            else base = GET(prefix + bytes);
            if (!base) return 0;
            Image result = (unsigned char *)base + prefix;
            result[-1] = extended;
            return result;
        }
        int main(void) { return !update(0, 80, 0); }
    """,
    )
    [finding] = analyze(tmp_path, cc)
    assert len(finding.allocation_sites) == 2
    assert "payload: Image" in finding.regions
    assert any("skip()" in region for region in finding.regions)
    assert any("before" in step.detail for step in finding.evidence)


def test_recovery_in_consumer_and_one_byte_tag(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        make="""
        #include <stdlib.h>
        char *make(size_t n) {
            char *base = calloc(n + 1, 1);
            base[0] = 7;
            return base + 1;
        }
    """,
        run="""
        char *make(unsigned long);
        int tag(char *s) { return s[-1]; }
        int main(void) { return tag(make(3)); }
    """,
    )
    [finding] = analyze(tmp_path, cc)
    assert finding.allocation_sites[0].function == "make"
    assert {e.location.function for e in finding.evidence} == {"make", "tag"}


def test_indexed_header_accessed_through_a_table(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        pool="""
        #include <stdlib.h>
        enum { LINK, LENGTH, PREFIX = 3 };
        static void *reserve(size_t n) { return malloc(n); }
        static char *lookup(char **table, size_t offset) {
            void **item = (void **)table[1];
            if (item && offset < ((size_t *)item)[LENGTH])
                return (char *)item + PREFIX * sizeof(size_t) + offset;
            return NULL;
        }
        static void insert(char **table, size_t n) {
            size_t bytes = sizeof(size_t) * PREFIX + n;
            void **p = reserve(bytes);
            p[LINK] = table[1];
            ((size_t *)p)[LENGTH] = n;
            table[1] = (char *)p;
        }
        int main(int argc, char **argv) {
            char **table = calloc(2, sizeof *table);
            for (int i = 0; i < argc; ++i) {
                if (lookup(table, 0)) break;
                insert(table, argc);
            }
        }
        """,
    )
    [finding] = analyze(tmp_path, cc, families=("heterogeneous_allocation",))
    assert [s.function for s in finding.allocation_sites] == ["insert"]
    assert [e.location.function for e in finding.evidence] == [
        "lookup",
        "insert",
        "insert",
    ]
    assert "trailing payload" in finding.regions


@pytest.mark.parametrize("prefix", ["2 * sizeof *p", "sizeof(size_t[2])"])
def test_indexed_header_returned_by_a_constructor(tmp_path: Path, prefix: str) -> None:
    cc = database(
        tmp_path,
        storage=f"""
        #include <stdlib.h>
        void **make(size_t n) {{
            void **p = malloc(n + {prefix});
            p[0] = NULL;
            ((size_t *)p)[1] = n;
            return p;
        }}
        """,
        use="""
        #include <stdlib.h>
        void **make(size_t);
        static char *contents(void **p) { return (char *)&p[2]; }
        int main(void) { return !contents(make(5)); }
        """,
    )
    [finding] = analyze(tmp_path, cc, families=("heterogeneous_allocation",))
    assert [s.function for s in finding.allocation_sites] == ["make"]
    assert {e.location.function for e in finding.evidence} == {"make", "contents"}


def test_indexed_header_with_backwards_access_counts_once(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        storage="""
        #include <stdlib.h>
        char *create(size_t n) {
            size_t prefix = 3 * sizeof(size_t);
            void **p = malloc(n + prefix);
            p[0] = NULL;
            ((size_t *)p)[1] = n;
            char *payload = (char *)p + prefix;
            payload[-1] = 1;
            return payload;
        }
        int main(void) { return !create(3); }
        """,
    )
    [finding] = analyze(tmp_path, cc, families=("heterogeneous_allocation",))
    assert any("before" in e.detail for e in finding.evidence)


@pytest.mark.parametrize(
    ("first", "second", "view"),
    [
        ("p[0]", "p[1]", "table[0] + prefix"),
        ("words[0]", "words[1]", "table[0] + prefix"),
        ("p[0]", "words[0]", "table[0] + prefix"),
        ("p[0]", "words[2]", "table[0] + prefix"),
        ("p[0]", "words[1]", "table[0] + 1"),
        ("p[0]", "words[1]", "table[1] + prefix"),
    ],
)
def test_indexed_header_needs_distinct_words_and_matching_view(
    tmp_path: Path, first: str, second: str, view: str
) -> None:
    cc = database(
        tmp_path,
        buffers=f"""
        #include <stdlib.h>
        #define prefix (2 * sizeof(size_t))
        static char *view(char **table) {{ return {view}; }}
        static void *reserve(size_t n) {{ return malloc(n); }}
        int main(int n, char **argv) {{
            char **table = reserve(2 * sizeof *table);
            void **p = reserve(prefix + n + sizeof(size_t));
            size_t *words = (size_t *)p;
            {first} = 0;
            {second} = 0;
            table[0] = (char *)p;
            table[1] = reserve(prefix + n);
            return !view(table);
        }}
        """,
    )
    assert not analyze(tmp_path, cc, families=("heterogeneous_allocation",))


def test_independent_regions_are_not_combined(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        safe="""
        #include <stdlib.h>
        struct Packet { union { long n; float x; } code; char *bytes; };
        void *reserve(size_t n) { return malloc(n); }
        char *path(size_t n) {
            char *base = reserve(2 * n);
            char *p = base + n;
            p[-1] = 0;
            return base;
        }
        int main(void) {
            struct Packet *p = reserve(sizeof *p);
            p->bytes = reserve(512);
            p->code.n = 2;
            char *bytes = (char *)p;
            struct Packet *q = reserve(sizeof *q + 128);
            q->bytes = reserve(128);
            char *old = (char *)q;
            old = reserve(1024);
            q->bytes = old + sizeof *q;
            struct Packet *array = reserve(4 * sizeof *q);
            array[0].bytes = (char *)(array + 1);
            char *typed = path(12);
            return typed[0] + bytes[0];
        }
    """,
    )
    assert not analyze(tmp_path, cc)


def test_typed_header_returning_its_tail(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        payload="""
        #include <stdlib.h>
        typedef struct { int size; } Header;
        char *create(int size) {
            Header *h = malloc(sizeof *h + size);
            h->size = size;
            return (char *)(h + 1);
        }
        int main(void) { return !create(7); }
    """,
    )
    [finding] = analyze(tmp_path, cc)
    assert finding.allocation_sites[0].function == "create"
    assert "payload: char *" in finding.regions


def test_identical_sizes_do_not_merge_independent_prefixes(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        prefixes="""
        #include <stdlib.h>
        char *tagged(int count) {
            char *p = malloc(count + 1);
            p += 1;
            p[-1] = 't';
            return p;
        }
        char *other(int count) {
            char *p = malloc(count + 1);
            char *s = p + 1;
            s[-1] = 0;
            return s;
        }
        int main(void) { return tagged(4) == other(3); }
    """,
    )
    findings = analyze(tmp_path, cc)
    assert len(findings) == 2
    assert {f.allocation_sites[0].function for f in findings} == {"other", "tagged"}


def test_flexible_member_via_callback_and_multiple_entry_points(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        first="int main(void) {return 0;}",
        second="""
        #include <stdlib.h>
        struct Blob { int dim; short data[]; };
        static int fill(void) {
            struct Blob *b = malloc(sizeof *b + 12 * sizeof(short));
            b->data[1] = 3;
            return b->dim;
        }
        static int (*handlers[])(void) = {fill};
        int main(void) { return handlers[0](); }
    """,
    )
    [finding] = analyze(tmp_path, cc)
    assert finding.allocation_sites[0].function == "fill"


def test_command_flags_and_json(tmp_path: Path) -> None:
    folder = tmp_path / "generated"
    folder.mkdir()
    (folder / "flag.h").write_text("struct Head { unsigned n; char *bytes; };")
    cc = database(
        tmp_path,
        source="""
        #include "flag.h"
        #include <stdlib.h>
        int main(void) {
        #if ENABLED
            struct Head *h = malloc(sizeof *h + 32);
            h->bytes = (char *)(h+1);
        #endif
        }
    """,
    )
    [entry] = json.loads(cc.read_text())
    del entry["arguments"]
    entry["command"] = "cc -DENABLED=1 -Igenerated -c source.c -o source.o"
    cc.write_text(json.dumps([entry]))
    result = subprocess.run(
        [sys.executable, CLI, tmp_path, "--compile-commands", cc, "--json"],
        text=True,
        capture_output=True,
        check=True,
    )
    [finding, position] = json.loads(result.stdout)["findings"]
    assert finding["allocation_sites"][0]["file"] == "source.c"
    assert position["family"] == "stored_interior"
    assert not (tmp_path / "source.o").exists()


def test_cli_configures_cmake_out_of_tree(tmp_path: Path) -> None:
    (tmp_path / "CMakeLists.txt").write_text("""
        cmake_minimum_required(VERSION 3.15)
        project(synthetic C)
        add_executable(demo driver.c)
    """)
    (tmp_path / "driver.c").write_text("int main(void) {return 0;}")
    result = subprocess.run(
        [sys.executable, CLI, tmp_path], text=True, capture_output=True, check=True
    )
    assert "Findings: 0" in result.stdout
    assert {p.name for p in tmp_path.iterdir()} == {"CMakeLists.txt", "driver.c"}


def test_invalid_unit_cannot_look_like_zero_findings(tmp_path: Path) -> None:
    cc = database(tmp_path, ok="int main(void) {return 0;}", broken="int x = ;")
    result = subprocess.run(
        [sys.executable, CLI, tmp_path, "--compile-commands", cc, "--json"],
        text=True,
        capture_output=True,
    )
    assert result.returncode
    assert "broken.c" in result.stderr
    assert not result.stdout


def test_missing_source_and_empty_analysis_are_errors(tmp_path: Path) -> None:
    with pytest.raises(AnalysisError, match="nonempty"):
        analyze(tmp_path, database(tmp_path))
    with pytest.raises(AnalysisError, match="entry point"):
        analyze(tmp_path, database(tmp_path, stub="int val;"))
    cc = database(tmp_path, entry="int main(void){return 0;}")
    (tmp_path / "entry.c").unlink()
    with pytest.raises(AnalysisError, match="source"):
        analyze(tmp_path, cc)


def test_mixed_storage_follows_assignments_wrappers_and_retries(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        owner="""
        #include <stdlib.h>
        void *resize(void *old, size_t n) { return realloc(old, n); }
        void *ensure(void *p) { return resize(p, 20); }
        void release(void *p) { free(p); }
        """,
        main="""
        #include <stdlib.h>
        void *ensure(void *);
        void release(void *);
        static char initial[5];
        static char *buffer = initial;
        int main(int argc, char **argv) {
            char *p = buffer;
            if (argc > 1) p = ensure(p == initial ? NULL : p);
            buffer = p;
            char small[12];
            char *line = small;
            if (argc > 2) line = malloc(200);
            if (line != small) release(line);
            if (line != small) release(line);
        }
        """,
    )
    findings = analyze(tmp_path, cc)
    assert [f.bindings for f in findings] == [
        ("buffer", "main.p"),
        ("main.line",),
    ]
    assert [e.location.function for e in findings[0].evidence] == [
        "buffer",
        "main",
        "ensure",
        "resize",
    ]
    assert findings[0].evidence[-1].location.file == "owner.c"
    assert "realloc" in findings[0].evidence[-1].detail
    assert "free" in findings[1].evidence[-1].detail


def test_distinct_fields_and_global_initializers(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        src="""
        #include <stdlib.h>
        typedef struct { int size; char *bytes; char *owner; } Record;
        static char initial[12];
        static Record first = {.bytes=initial};
        static Record *table = &first;
        static Record records[] = {{4, "demo", NULL}};
        int main(int argc, char **argv) {
            Record *p = table;
            if (argc > 2) p = realloc(p == &first ? NULL : p, 200);
            char *value = p[0].bytes;
            if (value != initial) free(value);
            records[0].owner = malloc(10);
            free(records[0].owner);
        }
        """,
    )
    assert {f.bindings for f in analyze(tmp_path, cc)} == {
        ("Record.bytes", "main.value"),
        ("main.p", "table"),
    }


def test_repaired_views_do_not_consume_fixed_storage(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        src="""
        #include <stdlib.h>
        void visit(char *p);
        struct Frame { char *view; char *owner; };
        static char *pass(char *x) { char *local = x; return local; }
        static char *forward(char *x) { return pass(x); }
        int main(int argc, char **argv) {
            char scratch[12];
            char *owner = argc > 1 ? malloc(100) : NULL;
            struct Frame f = {scratch, owner};
            f.view = owner ? owner : scratch;
            visit(forward(f.view));
            free(forward(f.owner));
            char *read = scratch;
            char *empty = NULL;
            if (read == scratch) free(empty);
            free(read ? NULL : (void *)0);
            free(realloc(NULL, 100));
        }
        """,
    )
    assert analyze(tmp_path, cc) == []


def test_independent_owners_with_common_helper_and_reassignment(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        src="""
        #include <stdlib.h>
        void release(char *p) { free(p); }
        char *unknown_origin(void);
        int main(int argc, char **argv) {
            char scratch[8];
            char *first = scratch;
            first = unknown_origin();
            release(first);
            char *second;
            if (argc == 1) second = &scratch[2];
            else { second = unknown_origin(); release(second); }
        }
        """,
    )
    assert {f.bindings for f in analyze(tmp_path, cc)} == {
        ("main.first",),
        ("main.second",),
    }


def test_shared_field_and_call_result(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        src="""
        #include <stdlib.h>
        static struct Cache { char *value; } cache;
        void set(char *p) { cache.value = p; }
        char *lookup(void) { return cache.value; }
        void release(char *p) { free(p); }
        int main(int argc, char **argv) {
            static char tiny[4];
            set(tiny);
            if (argc > 1) { set(malloc(10)); release(lookup()); }
        }
        """,
    )
    [finding] = analyze(tmp_path, cc)
    assert "Cache.value" in finding.bindings


@pytest.mark.parametrize(
    "address",
    [
        "&rows[i]",
        "&rows[i].value",
        "&rows[1].first",
        "&rows->value",
        "rows + 1",
        "rows + i",
        "i + rows",
    ],
)
def test_released_slot_borrows_an_allocated_subobject(
    tmp_path: Path, address: str
) -> None:
    cc = database(
        tmp_path,
        src="""
        #include <stdlib.h>
        struct Row { int first, value; };
        struct Slot { void *data; };
        void save(struct Slot *slot, void *p) { slot->data = p; }
        void *reserve(void) { return calloc(4, sizeof(struct Row)); }
        int main(void) {
            struct Row *rows = reserve();
            struct Slot s;
            for (int i = 0; i < 4; ++i) save(&s, ADDRESS);
            free(rows);
            save(&s, malloc(sizeof(int)));
            free(s.data);
        }
        """.replace("ADDRESS", address),
    )
    [finding] = analyze(tmp_path, cc)
    assert finding.family == "mixed_ownership"
    assert finding.bindings == ("Slot.data", "save.p")
    assert "subobject" in finding.evidence[0].detail
    assert "Slot.data passed to free" in finding.evidence[-1].detail


def test_allocation_base_and_independent_element_owners(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        src="""
        #include <stdlib.h>
        struct Row { int first; int *data; };
        void release(void *p) { free(p); }
        void observe(void *p);
        int main(void) {
            struct Row *rows = malloc(4 * sizeof(*rows));
            for (int i = 0; i < 4; ++i) {
                rows[i].data = malloc(sizeof(int));
                observe(&rows[i]);
                release(rows[i].data);
            }
            enum { START = 0 };
            release((void *)&rows[START].first);
            int *p = malloc(sizeof(int));
            release((char *)&p[1 - 1]);
            char *bytes = malloc(32);
            release(bytes + START);
            char *parts[2];
            parts[0] = malloc(16);
            parts[1] = parts[0] + 8;
            observe(parts[1]);
            release(parts[0]);
        }
        """,
    )
    assert analyze(tmp_path, cc, families=("mixed_ownership",)) == []


def test_recovering_base_only_restores_ownership_for_allocations(
    tmp_path: Path,
) -> None:
    cc = database(
        tmp_path,
        src="""
        #include <stdlib.h>
        int main(int argc, char **argv) {
            int offset = argc % 4;
            char *bytes = malloc(16);
            char *view = &bytes[offset];
            char *base = view - offset;
            free(base);
            char local[16];
            char *p = argc > 1 ? malloc(16) : local;
            char *tail = p + 2;
            if (argc > 1) free(tail - 2);
        }
        """,
    )
    [finding] = analyze(tmp_path, cc, families=("mixed_ownership",))
    assert finding.bindings == ("main.p", "main.tail")
    assert finding.evidence[0].detail == "Fixed storage local"


def test_only_free_the_value_read_from_an_address(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        src="""
        #include <stdlib.h>
        void dispose(char **addr) { free(*addr); }
        void assign(char **addr, char *value) { *addr = value; }
        int main(int argc, char **argv) {
            char *owner = malloc(4);
            dispose(&owner);
            char fixed[4], *p;
            assign(&p, fixed);
            if (argc > 1) { p = malloc(40); free(p); }
            char *slots[] = {"string", NULL};
            if (argc > 2) { slots[0] = malloc(80); free(slots[0]); }
        }
        """,
    )
    assert {f.bindings for f in analyze(tmp_path, cc)} == {
        ("main.p",),
        ("main.slots",),
    }


def test_shared_header_with_different_include_paths(tmp_path: Path) -> None:
    (tmp_path / "client").mkdir()
    (tmp_path / "buffer.h").write_text(
        "struct Buffer { char *data; char *cursor; };\n"
        "void init(struct Buffer *, char *, int);\n"
    )
    cc = database(
        tmp_path,
        provider="""
        #include <buffer.h>
        #include <stdlib.h>
        void init(struct Buffer *b, char *input, int copy) {
            b->data = copy ? malloc(8) : input;
            b->cursor = b->data;
        }
        """,
        consumer="""
        #include "client/../buffer.h"
        #include <stdlib.h>
        int main(int argc, char **argv) {
            struct Buffer b;
            char fixed[8];
            init(&b, fixed, argc > 1);
            if (!b.data) return 1;
            ++b.cursor;
            *b.cursor = 'a';
            if (argc > 1) free(b.data);
        }
        """,
    )
    # The first include is relative to the compiler's working directory.
    provider, consumer = json.loads(cc.read_text())
    provider["arguments"].append("-I.")
    cc.write_text(json.dumps([provider, consumer]))
    assert {(f.family, f.bindings) for f in analyze(tmp_path, cc)} == {
        ("mixed_ownership", ("Buffer.data", "init.input")),
        ("ownership_transfer", ("init.input",)),
        ("stored_interior", ("data", "cursor")),
    }


def test_separate_declarations_and_array_parameters(tmp_path: Path) -> None:
    (tmp_path / "other").mkdir()
    for name in ("local.h", "other/local.h"):
        (tmp_path / name).write_text("struct Local { char *name; };\n")
    cc = database(
        tmp_path,
        a="""
        #include "local.h"
        void observe(char *);
        void work(void);
        int main(void) {
            struct Local item = {"literal"};
            observe(item.name);
            work();
        }
        """,
        b="""
        #include "other/local.h"
        #include <stdlib.h>
        void discard(char data[]) { free(data); }
        void work(void) {
            struct Local item = {malloc(10)};
            discard(item.name);
        }
        """,
    )
    assert analyze(tmp_path, cc) == []


def test_select_analysis_family(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        src="""
        #include <stdlib.h>
        struct Rec { char *data; };
        int main(int argc, char **argv) {
            struct Rec *r = malloc(sizeof(*r) + 32);
            r->data = (char *)(r+1);
            char *word = "short";
            if (argc > 1) { word = malloc(43); free(word); }
        }
        """,
    )
    assert [f.family for f in analyze(tmp_path, cc)] == [
        "heterogeneous_allocation",
        "mixed_ownership",
        "stored_interior",
    ]
    assert [
        f.family for f in analyze(tmp_path, cc, families=("heterogeneous_allocation",))
    ] == ["heterogeneous_allocation"]
    [mixed] = analyze(tmp_path, cc, families=("mixed_ownership",))
    assert mixed.bindings == ("main.word",)
    result = subprocess.run(
        [
            sys.executable,
            CLI,
            tmp_path,
            "--compile-commands",
            cc,
            "--family",
            "mixed_ownership",
            "--json",
        ],
        text=True,
        capture_output=True,
        check=True,
    )
    [item] = json.loads(result.stdout)["findings"]
    assert item["family"] == "mixed_ownership"
    assert item["bindings"] == ["main.word"]
    with pytest.raises(AnalysisError):
        analyze(tmp_path, cc, families=("unknown",))


def test_output_helpers_keep_independent_pointed_slots(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        src="""
        #include <stdlib.h>
        struct Pair { char *owner, *view; };
        static void put(char **slot, char *p) { *slot = p; }
        static char *read_slot(char **slot) { return *slot; }
        void observe(char *);
        int main(int argc, char **argv) {
            struct Pair p;
            char local[8];
            put(&p.owner, malloc(80));
            put(&p.view, local);
            observe(read_slot(&p.view));
            free(read_slot(&p.owner));
            if (argc > 1) {
                put(&p.view, malloc(80));
                free(p.view);
            }
        }
    """,
    )
    [finding] = analyze(tmp_path, cc)
    assert finding.bindings == ("Pair.view",)


def test_conditional_key_transfer_and_owning_slot(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        memory="""
        #include <stdlib.h>
        char *check(char *p) { if (!p) abort(); return p; }
        char *copy(char *s) { char *p=check(malloc(1)); *p=*s; return p; }
        void release(char *p) { free(p); }
        """,
        client="""
        #include <stdlib.h>
        char *copy(char *);
        void release(char *);
        struct Cell { char *s; };
        void save(struct Cell *cell, char *s, int duplicate) {
            char *tmp = s;
            if (duplicate) tmp = copy(tmp);
            cell->s = tmp;
        }
        void discard(struct Cell *cell) { release(cell->s); }
        int main(void) {
            struct Cell c;
            char *p = calloc(1,1);
            save(&c, p, 1);
            free(p);
            discard(&c);
            save(&c, malloc(1), 0);
            discard(&c);
        }
        """,
    )
    [f] = analyze(tmp_path, cc)
    assert (f.family, f.kind, f.bindings) == (
        "ownership_transfer",
        "argument",
        ("save.s",),
    )
    assert f.evidence[-1].location.function == "discard"


@pytest.mark.parametrize(
    "statement",
    [
        "e->key = dup ? clone(key) : key;",
        "if (dup) e->key = clone(key); else e->key = key;",
        "if (dup) key = clone(key); e->key = key;",
    ],
)
def test_conditional_transfer_requires_cleanup(tmp_path: Path, statement: str) -> None:
    source = """
        #include <stdlib.h>
        struct Entry { char *key; };
        char *clone(char *s) { char *r = malloc(1); *r = *s; return r; }
        void put(struct Entry *e, char *key, int dup) { STATEMENT }
        int main(int argc, char **argv) {
            struct Entry e;
            put(&e, calloc(1,1), argc > 1);
            CLEANUP
        }
        """.replace("STATEMENT", statement)
    cc = database(tmp_path, unit=source.replace("CLEANUP", ""))
    assert not analyze(tmp_path, cc)
    cc = database(tmp_path, unit=source.replace("CLEANUP", "free(e.key);"))
    [f] = analyze(tmp_path, cc)
    assert (f.kind, f.bindings) == ("argument", ("put.key",))


def test_distinct_heap_callers_can_retain_or_give_up_cleanup(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        main="""
        #include <stdlib.h>
        int run(char *p, int consume) {
            int v = p[0];
            if (consume) free(p);
            return v;
        }
        int main(void) {
            char *a = calloc(1,1);
            run(a, 0);
            free(a);
            return run(calloc(1,1), 1);
        }
        """,
    )
    [f] = analyze(tmp_path, cc)
    assert (f.kind, f.bindings) == ("argument", ("run.p",))
    assert f.evidence[1].location.function == "main"


def test_consumed_callback_return_groups_retained_alternatives(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        main="""
        #include <stdlib.h>
        struct State { char *a, *b; };
        typedef char *(*Callback)(struct State *,int);
        struct Handler { Callback read; };
        void add(struct Handler *h, Callback fn) { h->read = fn; }
        char *make(void) {return calloc(1,2);}
        char *lookup(struct State *s, int mode) {
            if (mode == 1) return s->a;
            if (mode == 2) return s->b;
            return make();
        }
        void release(char *p) { free(p); }
        int main(int n, char **args) {
            struct Handler h;
            struct State s = {calloc(1,2), calloc(1,2)};
            add(&h, lookup);
            char *r = h.read(&s,n);
            release(r);
        }
        """,
    )
    [f] = analyze(tmp_path, cc)
    assert (f.kind, f.bindings) == ("return", ("lookup.return",))
    assert [e.location.function for e in f.evidence] == ["lookup"] * 3 + ["main"]


def test_return_must_be_consumed_and_still_attached(tmp_path: Path) -> None:
    source = """
        #include <stdlib.h>
        struct State {char *value;};
        char *choose(struct State *s, int use_old) {
            if (!use_old) return malloc(80);
            char *r=s->value;
            DETACH
            return r;
        }
        char *wrapper(struct State *s, int b) {return choose(s,b);}
        int main(int argc, char **argv) {
            struct State s = {malloc(80)};
            char *result=wrapper(&s,argc>1);
            DISPOSE
        }
        """
    for detach, dispose in [("s->value=NULL;", "free(result);"), ("", "")]:
        cc = database(
            tmp_path, unit=source.replace("DETACH", detach).replace("DISPOSE", dispose)
        )
        assert not analyze(tmp_path, cc)
    cc = database(
        tmp_path, unit=source.replace("DETACH", "").replace("DISPOSE", "free(result);")
    )
    [f] = analyze(tmp_path, cc)
    assert (f.kind, f.bindings) == ("return", ("choose.return",))


def test_only_detaching_the_same_record_releases_the_old_field(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        unit="""
        #include <stdlib.h>
        struct Node { char *name; };
        char *choose(struct Node *a, struct Node *b, int fresh) {
            if (fresh) return malloc(10);
            char *r=a->name;
            b->name=NULL;
            return r;
        }
        int main(int n, char **argv) {
            struct Node a={malloc(1)}, b={NULL};
            free(choose(&a,&b,n>1));
        }
        """,
    )
    [f] = analyze(tmp_path, cc)
    assert (f.kind, f.bindings) == ("return", ("choose.return",))


def test_unconditional_replacement_and_local_reuse(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        unit="""
        #include <stdlib.h>
        char *strdup(const char *);
        struct State {char *label;};
        void visit(char *);
        void take(char *p) { free(p); }
        char *allocate(void) { return calloc(1, 5); }
        char *label(struct State *s) { return s->label; }
        void process(char *input) {
            input = strdup(input);
            take(input);
        }
        char *create(struct State *s,int flag) {
            char *p = label(s);
            visit(p);
            if (flag) p = allocate();
            else p = malloc(5);
            return p;
        }
        int main(int argc, char **argv) {
            struct State s={argv[0]};
            process(s.label);
            take(create(&s,argc>1));
        }
        """,
    )
    results = analyze(tmp_path, cc)
    assert {(f.kind, f.bindings) for f in results} == {
        ("reuse", ("process.input",)),
        ("reuse", ("create.p",)),
    }
    assert all(f.family == "ownership_transfer" for f in results)


def test_independent_fresh_values_and_ordinary_moves_are_uniform(
    tmp_path: Path,
) -> None:
    cc = database(
        tmp_path,
        unit="""
        #include <stdlib.h>
        struct Node { struct Node *next; };
        struct Node *pop(struct Node **list);
        struct Pool { struct Node *head; };
        struct Node *new_or_pop(struct Pool *p) {
            struct Node *r;
            if (p->head) {
                r = p->head;
                p->head = r->next;
            } else r=malloc(sizeof *r);
            return r;
        }
        void dispose(char *p) { free(p); }
        void reset(char *p, int flag) {
            if(flag) {
                dispose(p);
                p = malloc(10);
            }
            dispose(p);
            dispose(malloc(50));
        }
        int main(int n, char **args) {
            struct Pool p={NULL};
            free(new_or_pop(&p));
            char *buf = malloc(20);
            buf=realloc(buf, 40);
            reset(buf, n>1);
            buf=malloc(80);
            dispose(buf);
        }
        """,
    )
    assert analyze(tmp_path, cc) == []


def test_repaired_roles_and_forwards_stay_clear(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        unit="""
        #include <stdlib.h>
        char *strdup(const char *);
        char *pass(char *p) {return p;}
        struct Box { char *name; };
        void consume(char *p) {free(p);}
        void save(struct Box *out, char *in) {out->name = in;}
        void copy(struct Box *out, char *in) {save(out,strdup(in));}
        void release(struct Box *out) { consume(out->name); }
        char *get(struct Box *out,int flag) {
            if (flag) return strdup(out->name);
            return malloc(5);
        }
        int main(int n, char **argv) {
            struct Box b;
            char *source = pass(argv[0]);
            copy(&b, source);
            consume(pass(get(&b,n)));
            release(&b);
            save(&b,malloc(3));
            release(&b);
        }
        """,
    )
    assert analyze(tmp_path, cc) == []


def test_cli_selects_transfer_without_fixed_storage(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        unit="""
        #include <stdlib.h>
        char *strdup(const char *);
        void change(char *s) {s=strdup(s);free(s);}
        int main(int n, char **argv) {
            char *p="short";
            if(n > 1) { p=malloc(10); free(p); }
            change(argv[0]);
        }
        """,
    )
    result = subprocess.run(
        [
            sys.executable,
            CLI,
            tmp_path,
            "--compile-commands",
            cc,
            "--family",
            "ownership_transfer",
            "--json",
        ],
        text=True,
        capture_output=True,
        check=True,
    )
    [f] = json.loads(result.stdout)["findings"]
    assert f["bindings"] == ["change.s"]
    assert f["kind"] == "reuse"
    assert [item.family for item in analyze(tmp_path, cc)] == [
        "mixed_ownership",
        "ownership_transfer",
    ]


@pytest.mark.parametrize(
    "installation",
    [
        "s->text = view = malloc(20);",
        "view = s->text = malloc(20);",
        "s->text = malloc(20); view = s->text;",
    ],
)
def test_local_borrowing_an_immediately_installed_value(
    tmp_path: Path, installation: str
) -> None:
    source = """
        #include <stdlib.h>
        struct State { char *text; };
        void show(char *);
        void update(struct State *s, int replace) {
            char *view = s->text;
            show(view);
            if (replace) {
                free(s->text);
                INSTALLATION
            }
            show(view);
        }
        int main(int argc, char **argv) {
            struct State s = {malloc(10)};
            update(&s, argc>1);
            free(s.text);
        }
        """
    cc = database(tmp_path, unit=source.replace("INSTALLATION", installation))
    assert analyze(tmp_path, cc, families=("ownership_transfer",)) == []
    cc = database(
        tmp_path,
        unit=source.replace(
            "INSTALLATION", "view=malloc(20); show(view); s->text=view;"
        ),
    )
    [f] = analyze(tmp_path, cc, families=("ownership_transfer",))
    assert (f.kind, f.bindings) == ("reuse", ("update.view",))
