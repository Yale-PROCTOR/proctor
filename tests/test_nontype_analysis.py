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
    [finding] = json.loads(result.stdout)["findings"]
    assert finding["allocation_sites"][0]["file"] == "source.c"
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
