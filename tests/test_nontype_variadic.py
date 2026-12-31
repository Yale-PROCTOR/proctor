"""Variadic interfaces in independent C projects."""

import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from stages.nontype.analysis import Variadic, analyze
from tests.test_nontype_analysis import CLI, database


def test_reachable_definitions_and_cli(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        source="""
        #include <stdarg.h>
        #include <stdio.h>
        int relay(const char *, va_list);
        static int unused(int x, ...) { return x; }
        int output(const char *format, ...) {
            va_list args;
            va_start(args, format);
            int n = relay(format, args);
            va_end(args);
            return n;
        }
        int main(void) { return output("%d", 7) + printf("!"); }
        """,
        other="""
        #include <stdarg.h>
        #include <stdio.h>
        int relay(const char *format, va_list args) {
            return vfprintf(stdout, format, args);
        }
        """,
    )
    found = analyze(tmp_path, cc, families=("variadic",))
    relay, output = found
    assert isinstance(relay, Variadic) and relay.bindings == ("relay",)
    assert isinstance(output, Variadic) and output.bindings == ("output",)
    assert "args uses va_list" in relay.evidence[0].detail
    assert "..." in output.evidence[0].detail
    assert [f for f in analyze(tmp_path, cc) if isinstance(f, Variadic)] == found
    assert not analyze(tmp_path, cc, families=("integer_to_pointer",))
    data = subprocess.check_output(
        [
            sys.executable,
            CLI,
            tmp_path,
            "--compile-commands",
            cc,
            "--family",
            "variadic",
            "--json",
        ],
        text=True,
    )
    assert json.loads(data)["findings"] == json.loads(
        json.dumps([asdict(f) for f in found])
    )


def test_one_finding_per_definition_across_headers(tmp_path: Path) -> None:
    (tmp_path / "shared.h").write_text(
        """
        #include <stdarg.h>
        typedef va_list Args;
        typedef const Args *Input;
        static inline int read_args(Input input, Args args, ...) { return 0; }
        """
    )
    cc = database(
        tmp_path,
        source="""
        #include "shared.h"
        int other(void);
        int main(void) { Args a; return read_args(&a, a) + other(); }
        """,
        second="""
        #include "shared.h"
        int other(void) { Args a; return read_args(&a, a); }
        """,
    )
    [finding] = analyze(tmp_path, cc, families=("variadic",))
    assert isinstance(finding, Variadic)
    assert finding.bindings == ("read_args",)
    assert {e.location.file for e in finding.evidence} == {"shared.h"}
    ellipsis, pointer, direct = finding.evidence
    assert "..." in ellipsis.detail
    assert "input uses va_list (Input)" in pointer.detail
    assert "args uses va_list (Args)" in direct.detail


def test_adjusted_parameter_and_unrelated_pointers(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        source="""
        #include <stdarg.h>
        typedef __typeof__(&(*(__builtin_va_list *)0)[0]) Decayed;
        static int use(Decayed args) { return 0; }
        typedef char *va_list_like;
        int ordinary(va_list_like a, int (*cb)(va_list), int (*emit)(int, ...)) {
            return 0;
        }
        int old_style() { return ordinary(0, 0, 0); }
        int main(void) { va_list args; return old_style() + use(args); }
        """,
    )
    [finding] = analyze(tmp_path, cc, families=("variadic",))
    assert isinstance(finding, Variadic)
    assert finding.bindings == ("use",)
    assert "args uses va_list (Decayed)" in finding.evidence[0].detail


def test_runtime_format_reads_mixed_words_through_cursor(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        source="""
        #include <stdint.h>
        #include <stdio.h>
        int main(int n, char **args) {
            uintptr_t words[4], *end = words;
            *end++ = (uintptr_t)args[0];
            *end++ = n;
            *end++ = (uintptr_t)args[1];
            uintptr_t *frame = end - 3;
            return printf((char *)frame[0], frame[1], frame[2]);
        }
        """,
    )
    [finding] = analyze(tmp_path, cc, families=("variadic",))
    assert finding.bindings == ("main", "printf")
    assert finding.evidence[0].location.line == 10


def test_runtime_format_repacked_addresses(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        source="""
        #include <stdint.h>
        #include <stdio.h>
        char *lookup(uintptr_t);
        uintptr_t resolve(uintptr_t);
        int main(int n, char **args) {
            uintptr_t words[2] = {1, 2};
            char *fmt = lookup(words[0]);
            uintptr_t value = words[1];
            if (*fmt == 's') value = (uintptr_t)lookup(value);
            typedef uintptr_t Word;
            fprintf(stderr, fmt, lookup(words[0]), (Word)value, (long)value);
            char out[80];
            return snprintf(out, sizeof out, args[0], resolve(words[1]));
        }
        """,
        helper="""
        #include <stdint.h>
        char *lookup(uintptr_t);
        uintptr_t resolve(uintptr_t value) {
            char *text = lookup(value);
            return text ? (uintptr_t)text : value;
        }
        """,
    )
    found = analyze(tmp_path, cc, families=("variadic",))
    assert [f.bindings for f in found] == [("main", "fprintf"), ("main", "snprintf")]
    assert found[0].evidence[0].detail.endswith("trailing argument 2")


def test_typed_dynamic_formats_and_shared_storage(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        source="""
        #include <stdint.h>
        #include <stdio.h>
        char *gettext(const char *);
        char *lookup(uintptr_t);
        int main(int n, char **args) {
            uintptr_t words[3];
            *words = (uintptr_t)args[0];
            words[1] = n;
            words[2] = n + 1;
            char *fmt = lookup(words[0]);
            printf(fmt, words[1], words[2]);
            printf((char *)words[0], words[1]);
            uintptr_t value = n ? (uintptr_t)args[0] : (uintptr_t)n;
            printf(fmt, lookup(value), (int)value);
            printf(fmt, (long)value);
            printf("number %lu", value);
            printf(gettext("number %lu"), value);
            const char *translated = gettext("number %lu");
            printf(translated, value);
            return printf(n ? "%lu" : "%lx", value);
        }
        """,
    )
    assert not analyze(tmp_path, cc, families=("variadic",))
