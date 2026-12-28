"""Exercise the actual filesystem boundary with a shell in place of the model."""

import os
from pathlib import Path

import pytest

STAGE = Path(__file__).resolve().parents[2] / "stages/nontype"


@pytest.mark.e2e
def test_nontype_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(STAGE))
    from sandbox import Sandbox

    # Avoid provider calls and npm downloads. Keep Bubblewrap, Rust and the
    # test runner environment real.
    npm = tmp_path / "npm"
    npm.write_text("#!/bin/sh\necho /usr/bin/bash\n")
    npm.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("UNRELATED_API_KEY", "hidden")
    monkeypatch.setenv("MOCK_API_KEY", "for-provider")
    project = tmp_path / "project"
    project.mkdir()
    reference = tmp_path / "c-reference"
    reference.mkdir()
    (reference / "original.c").write_text("int main(void) {}")
    (tmp_path / "AGENTS.md").write_text("hidden")
    original = tmp_path / "original"
    original.mkdir()
    (original / "test_vectors").mkdir()
    (original / "test_vectors/oracle").write_text("original")
    (project / "test_vectors").mkdir()
    sandbox = Sandbox(tmp_path, original)
    probe = f"""
        test "$PWD" = /project
        test -z "$UNRELATED_API_KEY"
        test ! -f "{tmp_path}/AGENTS.md"
        test ! -f "{STAGE}/main.py"
        test ! -e /opt/bin/crat-finder
        test -f test_vectors/oracle
        test ! -w test_vectors/oracle
    """
    sandbox.run(
        project,
        [
            "opencode",
            "-ec",
            probe
            + """
            test "$MOCK_API_KEY" = for-provider
            test -r /c-reference/original.c
            test ! -w /c-reference/original.c
            touch "$HOME/session" edited
        """,
        ],
        provider="mock",
        check=True,
    )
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
            test ! -e /c-reference
            test -f edited
        """,
        ],
        check=True,
    )
