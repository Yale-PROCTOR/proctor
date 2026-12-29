"""Integer and pointer conversions in independent C projects."""

import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

from stages.nontype.analysis import IntegerToPointer, analyze
from tests.test_nontype_analysis import CLI, database


def conversions(root: Path, src: str, **other: str) -> list[IntegerToPointer]:
    cc = database(root, source=src, **other)
    findings = analyze(root, cc, families=("integer_to_pointer",))
    assert all(isinstance(f, IntegerToPointer) for f in findings)
    return [f for f in findings if isinstance(f, IntegerToPointer)]


def test_reachable_casts_and_cli(tmp_path: Path) -> None:
    found = conversions(
        tmp_path,
        """
        extern void *saved;
        int compare(void *p, unsigned long value);
        static void *unused(void) { return (void *)1; }
        int main(void) { return compare(saved, (unsigned long)saved); }
        """,
        other="""
        typedef unsigned long Word;
        void *saved = (void *)4;
        int compare(void *p, Word value) {
            char *a = (char *)(Word)p;
            return p == (void *)value || a == (char *)value;
        }
        """,
    )
    locations = [f.evidence[0].location for f in found]
    assert [(loc.file, loc.line, loc.function) for loc in locations] == [
        ("other.c", 3, "saved"),
        ("other.c", 5, "compare"),
        ("other.c", 6, "compare"),
        ("other.c", 6, "compare"),
    ]
    assert locations[2].column < locations[3].column
    assert "Word to char *" in found[1].evidence[0].detail
    cc = tmp_path / "compile_commands.json"
    assert [
        f for f in analyze(tmp_path, cc) if isinstance(f, IntegerToPointer)
    ] == found
    data = subprocess.check_output(
        [
            sys.executable,
            CLI,
            tmp_path,
            "--compile-commands",
            cc,
            "--family",
            "integer_to_pointer",
            "--json",
        ],
        text=True,
    )
    assert json.loads(data)["findings"] == json.loads(
        json.dumps([asdict(f) for f in found])
    )


def test_implicit_integer_conversion(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        source="""
        int main(int n, char **args) {
            void *p = n;
            int *q = 0;
            return p == q;
        }
    """,
    )
    commands = json.loads(cc.read_text())
    commands[0]["arguments"].append("-Wno-int-conversion")
    cc.write_text(json.dumps(commands))
    [finding] = analyze(tmp_path, cc, families=("integer_to_pointer",))
    assert "Implicit conversion from int to void *" in finding.evidence[0].detail


def test_constant_exclusions_and_dynamic_function_pointer(tmp_path: Path) -> None:
    found = conversions(
        tmp_path,
        """
        #include <stddef.h>
        typedef void (*Handler)(int);
        enum Token { NONE, ITEM };
        #define SENTINEL ((Handler) 1)
        int main(int n, char **args) {
            Handler f = SENTINEL, g = (Handler)(n + 1);
            enum Token token = ITEM;
            int *p = (int *)token;
            void *q = (void *)-1;
            void *a = NULL, *b = (void *)(2 - 2), *c = (void *)NONE;
            int *d = (int *)(void *)p;
            unsigned long address = (unsigned long)d;
        }
        """,
    )
    assert [f.evidence[0].location.line for f in found] == [7, 9, 10]


def test_deduplicate_header_casts_across_units(tmp_path: Path) -> None:
    (tmp_path / "helper.h").write_text(
        "static int *as_ptr(long n) { return (int *)n; }"
    )
    found = conversions(
        tmp_path,
        """
        #include "helper.h"
        int *lookup(long);
        int main(void) { return lookup(3) == as_ptr(4); }
        """,
        other="""
        #include "helper.h"
        int *lookup(long n) { return as_ptr(n); }
        """,
    )
    assert len(found) == 1
    assert found[0].evidence[0].location.file == "helper.h"


def test_multiple_casts_in_one_macro_expansion(tmp_path: Path) -> None:
    first, second = conversions(
        tmp_path,
        """
        #define PAIR(n) ((void *)(n) == (void *)((n) + 1))
        int main(int n, char **args) { return PAIR(n); }
        """,
    )
    assert first.bindings == second.bindings == ("n",)
    assert first.evidence != second.evidence


THREAD = """
    #include <stdint.h>
    int pthread_create(long *, const void *, void *(*)(void *), void *);
    static void worker(void *arg) {
        int recovered = (intptr_t)arg;
        recovered++;
    }
    int main(int n, char **args) {
        long thread;
        int rc = pthread_create(&thread, (void *)0, (void *)worker, (void *)(intptr_t)n);
        return rc;
    }
"""


def test_thread_argument_recovered_as_the_same_integer(tmp_path: Path) -> None:
    assert conversions(tmp_path, THREAD) == []


def test_thread_with_a_return_value(tmp_path: Path) -> None:
    code = THREAD.replace("void worker", "void *worker").replace(
        "recovered++;", "return 0;"
    )
    [finding] = conversions(tmp_path, code)
    assert finding.bindings == ("n",)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("(intptr_t)arg", "*(int *)arg"),
        ("(intptr_t)arg", "(short)(intptr_t)arg"),
        ("(intptr_t)n", "(intptr_t)(char)n"),
        ("int recovered", "unsigned recovered"),
        ("recovered++;", "recovered += *(int *)arg;"),
        ("(void *)0", "&n"),
        ("return rc;", "return rc + thread;"),
        ("return rc;", "worker(&n); return rc;"),
        ("(intptr_t)n", "(intptr_t)(n + 1)"),
    ],
)
def test_other_thread_arguments_still_reported(
    tmp_path: Path, old: str, new: str
) -> None:
    [finding] = conversions(tmp_path, THREAD.replace(old, new))
    assert finding.evidence[0].location.function == "main"
