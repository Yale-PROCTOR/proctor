"""Direct process creation in independent C projects."""

import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from stages.nontype.analysis import ForkCall, analyze
from tests.test_nontype_analysis import CLI, database


def test_reachable_calls_and_cli(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        source="""
        #include <unistd.h>
        int launch(void);
        static int unused(void) { return fork(); }
        int main(void) { return fork() ? launch() : 0; }
        """,
        worker="""
        extern int vfork(void);
        #define CALL(f) ((f)())
        int launch(void) { return CALL(vfork); }
        """,
    )
    found = analyze(tmp_path, cc, families=("fork",))
    first, second = found
    assert isinstance(first, ForkCall) and first.bindings == ("fork",)
    assert isinstance(second, ForkCall) and second.bindings == ("vfork",)
    assert [
        (e.location.file, e.location.line, e.location.function, e.detail)
        for f in found
        for e in f.evidence
    ] == [
        ("source.c", 5, "main", "Direct call to fork()"),
        ("worker.c", 4, "launch", "Direct call to vfork()"),
    ]
    assert [f for f in analyze(tmp_path, cc) if isinstance(f, ForkCall)] == found
    assert not analyze(tmp_path, cc, families=("variadic",))
    result = subprocess.check_output(
        [
            sys.executable,
            CLI,
            tmp_path,
            "--compile-commands",
            cc,
            "--family",
            "fork",
            "--json",
        ],
        text=True,
    )
    assert json.loads(result)["findings"] == json.loads(
        json.dumps([asdict(f) for f in found])
    )


def test_distinct_macro_calls_in_repeated_header(tmp_path: Path) -> None:
    (tmp_path / "launch.h").write_text(
        """
        extern int fork(void);
        #define TWICE() (fork() || fork())
        static inline int launch(void) { return TWICE(); }
        """
    )
    cc = database(
        tmp_path,
        source='#include "launch.h"\nint worker(void); int main(void) {return launch() + worker();}',
        worker='#include "launch.h"\nint worker(void) {return launch();}',
    )
    a, b = analyze(tmp_path, cc, families=("fork",))
    assert a.evidence[0].location.file == "launch.h"
    assert a.evidence[0].location == b.evidence[0].location
    assert a.evidence != b.evidence


def test_wrapped_designators_and_external_symbol_names(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        source="""
        extern int fork(void);
        extern int child(void) __asm__("vfork");
        typedef int (*Action)(void);
        int main(void) {
            (fork)();
            (*&fork)();
            ((Action)child)();
            return 0;
        }
        """,
    )
    found = analyze(tmp_path, cc, families=("fork",))
    assert [f.evidence[0].location.line for f in found] == [6, 7, 8]
    assert "vfork()" in found[-1].evidence[0].detail


def test_excludes_other_apis_references_and_indirect_calls(tmp_path: Path) -> None:
    cc = database(
        tmp_path,
        source="""
        #include <unistd.h>
        #include <spawn.h>
        struct Ops { int (*fork)(void); };
        int main(void) {
            struct Ops ops = {fork};
            int (*vfork)(void) = fork;
            int x = sizeof(fork());
            ops.fork();
            vfork();
            posix_spawn(0, "true", 0, 0, 0, 0);
            return execvp("true", 0);
        }
        """,
    )
    assert not analyze(tmp_path, cc, families=("fork",))


def test_excludes_project_definitions_and_system_header_bodies(tmp_path: Path) -> None:
    (tmp_path / "system.h").write_text(
        """
        #pragma GCC system_header
        extern int vfork(void);
        static inline int external(void) { return vfork(); }
        """
    )
    cc = database(
        tmp_path,
        source="""
        #include "system.h"
        extern int fork(void);
        int main(void) { return fork() + external(); }
        """,
        other="""
        static int vfork(void) { return 1; }
        int fork(void) { return vfork(); }
        """,
    )
    assert not analyze(tmp_path, cc, families=("fork",))
