"""Exercise the C toolchain and sandbox with a shell in place of the model."""

import json
import os
import shutil
from pathlib import Path

import pytest

STAGE = Path(__file__).resolve().parents[2] / "stages/nontype"


@pytest.mark.e2e
def test_nontype_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(STAGE))
    from sandbox import Sandbox

    npm = tmp_path / "npm"
    npm.write_text("#!/bin/sh\necho /usr/bin/bash\n")
    npm.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("UNRELATED_API_KEY", "hidden")
    monkeypatch.setenv("MOCK_API_KEY", "for-provider")
    (tmp_path / "AGENTS.md").write_text("hidden")
    original = tmp_path / "original"
    vectors = original / "test_vectors"
    vectors.mkdir(parents=True)
    (original / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.12)\nproject(driver C)\n"
        "add_executable(aux aux.c)\nadd_executable(driver main.c)\n"
        "set_target_properties(aux PROPERTIES RUNTIME_OUTPUT_DIRECTORY bin)\n"
    )
    (original / "main.c").write_text(
        """
        #include <stdint.h>
        #include <stdlib.h>
        #include <stdio.h>
        #include <unistd.h>
        typedef struct Node { struct Node *next; } Node;
        static int *counter(void) { static int n; ++n; return &n; }
        static void increment(const int *in, int *out) { *out = *in + 1; }
        static int first(int n, ...) { return n; }
        static void notify(int code) { (void)code; }
        int main(int argc, char **argv) {
            if (argc > 1) return fork() < 0;
            void (*hook)(void) = (void (*)(void))notify;
            int value = first(*counter(), 2);
            increment(&value, &value);
            if ((void *)(uintptr_t)value == NULL) return 1;
            Node *a = calloc(1, sizeof(Node)), *b = calloc(1, sizeof(Node));
            a->next = b;
            b->next = a;
            puts("driver");
            return a->next->next != a;
        }
        """
    )
    (original / "aux.c").write_text(
        '#include <stdio.h>\nint main(void) { puts("other"); return 7; }'
    )
    vector = {"argv": [], "stdin": "", "stdout": {"pattern": "driver\n"}, "rc": 0}
    (vectors / "default.json").write_text(json.dumps(vector))
    (vectors / "other.json").write_text(
        json.dumps(dict(vector, binary="aux", rc=7, stdout={"pattern": "other\n"}))
    )
    project = tmp_path / "project"
    shutil.copytree(original, project)
    checks = (
        "shared_nodes",
        "escaping_global_borrows",
        "conflicting_pointer_arguments",
        "integer_to_pointer",
        "variadic",
        "incompatible_function_pointers",
        "fork",
    )
    sandbox = Sandbox(tmp_path, original, checks, "driver")
    probe = f"""
        test "$PWD" = /project
        test -z "$UNRELATED_API_KEY"
        test ! -f "{tmp_path}/AGENTS.md"
        test ! -f "{STAGE}/main.py"
        test ! -e /opt/bin/crat-finder
        test ! -w /opt/bin/nontype
        test ! -w CMakeLists.txt
        test -f test_vectors/default.json
        test ! -w test_vectors/default.json
    """
    result = sandbox.run(
        project,
        [
            "opencode",
            "-ec",
            probe
            + """
            test "$MOCK_API_KEY" = for-provider
            touch "$HOME/session"
            findings=$(nontype analyze)
            for check in ${NONTYPE_CHECKS//,/ }; do
                grep -q "$check" <<< "$findings"
            done
            echo '#include <stdio.h>' > main.c
            echo 'int main(void) { puts("driver"); return 0; }' >> main.c
            nontype analyze | grep -q 'Findings: 0'
            nontype build
            test -x /tmp/nontype-build/driver
            nontype test
            """,
        ],
        provider="mock",
        capture_output=True,
    )
    assert result.returncode == 0, (result.stderr, result.stdout)
    assert json.loads(result.stdout)["successes_count"] == 2
    sandbox.run(
        project,
        ["opencode", "-ec", 'test -f "$HOME/session"'],
        provider="mock",
        check=True,
    )
    sandbox.run(
        project,
        [
            "bash",
            "-ec",
            probe
            + """
            test -z "$MOCK_API_KEY"
            test ! -f "$HOME/session"
            test ! -e /opt/bin/opencode
            test ! -w main.c
            test ! -e /tmp/nontype-build
        """,
        ],
        check=True,
    )
    for source, expected in ((original, checks), (project, ())):
        result = sandbox.run(
            source, ["nontype", "validate"], capture_output=True, check=True
        )
        report = json.loads(result.stdout)
        assert report["build_exit"] == report["test_exit"] == 0
        assert [f["family"] for f in report["findings"]] == list(expected)
        assert report["tests"]["successes_count"] == 2
    (project / "aux.c").write_text("int main(void) { return 1; }")
    result = sandbox.run(
        project, ["nontype", "validate"], capture_output=True, check=True
    )
    assert json.loads(result.stdout)["tests"]["failures_count"] == 1
