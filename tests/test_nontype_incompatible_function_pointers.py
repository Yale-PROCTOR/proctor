"""Function pointer conversions and unions in independent C projects."""

import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

from stages.nontype.analysis import IncompatibleFunctionPointers, analyze
from tests.test_nontype_analysis import CLI, database

FAMILY = ("incompatible_function_pointers",)


def test_reachable_storage_and_recovery_across_units(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        source="""
        typedef void (*Erased)(void);
        extern Erased saved;
        struct Table { Erased slot; };
        int main(void) {
            struct Table table = { saved };
            return ((int (*)(int))table.slot)(7);
        }
        """,
        other="""
        typedef void (*Erased)(void);
        static int twice(int x) { return 2 * x; }
        Erased saved = (Erased)twice;
        static Erased unused(void) { return (Erased)&twice; }
        """,
    )
    found = analyze(tmp_path, cc, families=FAMILY)
    store, load = found
    assert isinstance(store, IncompatibleFunctionPointers)
    assert isinstance(load, IncompatibleFunctionPointers)
    assert store.bindings == ("twice",)
    assert "slot" in load.bindings
    assert [(e.location.file, e.location.line) for f in found for e in f.evidence] == [
        ("other.c", 4),
        ("source.c", 7),
    ]
    assert "int (*)(int) to void (*)(void)" in store.evidence[0].detail
    assert "void (*)(void) to int (*)(int)" in load.evidence[0].detail
    assert [
        f for f in analyze(tmp_path, cc) if isinstance(f, IncompatibleFunctionPointers)
    ] == found
    assert not analyze(tmp_path, cc, families=("integer_to_pointer",))
    data = subprocess.check_output(
        [
            sys.executable,
            CLI,
            tmp_path,
            "--compile-commands",
            cc,
            "--family",
            FAMILY[0],
            "--json",
        ],
        text=True,
    )
    assert json.loads(data)["findings"] == json.loads(
        json.dumps([asdict(f) for f in found])
    )


def test_qualifiers_and_unrelated_conversions(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        source="""
        typedef const char *(*Query)(const char *);
        typedef void (*Apply)(volatile int *const *, const int (*)[3], Query);
        char *identity(char *s) { return s; }
        void invoke(int **p, int (*a)[3], char *(*f)(char *)) {}
        int main(void) {
            Query q = (Query)identity;
            Apply a = (Apply)&invoke;
            Apply selected = __builtin_choose_expr(1, a, q);
            void *data = (void *)identity;
            Query f = (Query)data, g = (Query)0, h = (Query)1;
            char *(*same)(char *) = identity;
            char s[2] = "x";
            return ((char *(*)(char *))same)(s) == s;
        }
        """,
    )
    assert analyze(tmp_path, cc, families=FAMILY) == []


def test_tagged_registration_union_across_units(tmp_path: Path) -> None:
    (tmp_path / "hooks.h").write_text(
        """
        typedef void (*Notify)(int);
        typedef int (*Lookup)(const char *);
        typedef union {
            Notify notify;
            Lookup lookup;
        } Hook;
        void install(int key, Hook hook);
        """
    )
    cc = database(
        tmp_path,
        source="""
        #include "hooks.h"
        static void notify(int value) {}
        int main(void) { install(0, (Hook){.notify = notify}); }
        """,
        other="""
        #include "hooks.h"
        static struct { Notify notify; Lookup lookup; } hooks;
        void install(int key, Hook hook) {
            if (key) hooks.lookup = hook.lookup;
            else hooks.notify = hook.notify;
        }
        """,
    )
    [finding] = analyze(tmp_path, cc, families=FAMILY)
    assert finding.bindings == ("notify", "lookup")
    notify, lookup = finding.evidence
    assert [(e.location.file, e.location.line) for e in finding.evidence] == [
        ("hooks.h", 5),
        ("hooks.h", 6),
    ]
    assert "void (*)(int)" in notify.detail
    assert "int (*)(const char *)" in lookup.detail


def test_nested_stored_union_checks_all_pairs(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        source="""
        struct State {
            union {
                int (*unspecified)();
                int (*number)(int);
                int (*text)(const char *);
            };
            struct State *next;
        };
        static struct State states[2];
        int get(int value) { return value; }
        int main(void) {
            states[0].number = get;
            return states[0].text != 0;
        }
        """,
    )
    [finding] = analyze(tmp_path, cc, families=FAMILY)
    assert finding.bindings == ("unspecified", "number", "text")
    assert [e.location.line for e in finding.evidence] == [4, 5, 6]


def test_compatible_unions_and_unrelated_headers(tmp_path: Path) -> None:
    (tmp_path / "extra.h").write_text(
        """
        union Unused { void (*a)(int); int (*b)(char *); };
        static void unused(void) { union Unused u; }
        #pragma GCC system_header
        union System { void (*a)(int); int (*b)(char *); };
        """
    )
    cc = database(
        tmp_path,
        source="""
        #include "extra.h"
        typedef const char *(*Query)(const int *);
        int main(void) {
            union System external;
            union { Query query; char *(*other)(int *); } compatible;
            union { Query query; int *value; void (**indirect)(int); } single;
            struct { Query query; void (*notify)(int); } independent;
            return 0;
        }
        """,
    )
    assert analyze(tmp_path, cc, families=FAMILY) == []


@pytest.mark.parametrize(
    "signature",
    [
        "void (*)(int *)",
        "int (*)(int *, int)",
        "int (*)(int *, ...)",
        "int (*)(unsigned int *)",
        "int (*)(const int **)",
        "int (*)(void *)",
        "int (*)(int)",
        "int (*)(int (*)(int))",
    ],
)
def test_incompatible_signatures(tmp_path: Path, signature: str) -> None:
    cc = database(
        tmp_path,
        source=f"""
        int read(const int *p) {{ return *p; }}
        int main(void) {{ return ({signature})&read != 0; }}
        """,
    )
    [finding] = analyze(tmp_path, cc, families=FAMILY)
    assert "Explicit" in finding.evidence[0].detail


def test_implicit_conversions_when_allowed_by_compiler(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        source="""
        typedef int (*Unary)(int);
        int sum(int a, int b) { return a + b; }
        Unary pick(void) { return sum; }
        void register_op(Unary f) {}
        int main(void) {
            Unary f = sum;
            f = &sum;
            register_op(sum);
            return pick() == f;
        }
        """,
    )
    commands = json.loads(cc.read_text())
    commands[0]["arguments"].append("-Wno-incompatible-function-pointer-types")
    cc.write_text(json.dumps(commands))
    found = analyze(tmp_path, cc, families=FAMILY)
    assert [f.evidence[0].location.line for f in found] == [4, 7, 8, 9]
    assert all("Implicit" in f.evidence[0].detail for f in found)


def test_header_deduplication_preserves_distinct_macro_casts(tmp_path: Path) -> None:
    (tmp_path / "shared.h").write_text(
        """
        typedef void (*Slot)(void);
        #define MATCH(x) ((Slot)(x) == (Slot)(x))
        static int calc(int n) { return n; }
        static int check(void) { return MATCH(calc); }
        """
    )
    cc = database(
        tmp_path,
        source='#include "shared.h"\nint other(void); int main(void) {return other() + check();}',
        second='#include "shared.h"\nint other(void) {return check();}',
    )
    a, b = analyze(tmp_path, cc, families=FAMILY)
    assert a.evidence[0].location.file == "shared.h"
    assert a.evidence[0].location == b.evidence[0].location
    assert a.evidence != b.evidence


def test_unspecified_parameters_and_default_promotions(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        source="""
        typedef int (*Old)();
        int stable(int x) { return x; }
        int small(char x) { return x; }
        int extra(int x, ...) { return x; }
        int main(void) {
            Old a = (Old)stable;
            Old b = (Old)small;
            Old c = (Old)extra;
            return a(7);
        }
        """,
    )
    found = analyze(tmp_path, cc, families=FAMILY)
    assert [f.evidence[0].location.line for f in found] == [8, 9]


def test_distinguishes_nominal_types_and_calling_conventions(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        source="""
        enum Signed { NEG = -1 };
        enum Other { OTHER_NEG = -1 };
        enum Incomplete;
        int code(enum Signed x);
        int use(enum Incomplete *x);
        int native(int x);
        int main(void) {
            int (*same)(int) = (int (*)(int))code;
            int (*different)(enum Other) = (int (*)(enum Other))code;
            int (*opaque)(int *) = (int (*)(int *))use;
            (void)(int (__attribute__((ms_abi)) *)(int))native;
            return 0;
        }
        """,
    )
    commands = json.loads(cc.read_text())
    commands[0]["arguments"].append("--target=x86_64-unknown-linux-gnu")
    cc.write_text(json.dumps(commands))
    found = analyze(tmp_path, cc, families=FAMILY)
    assert [f.evidence[0].location.line for f in found] == [10, 11, 12]
