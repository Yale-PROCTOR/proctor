import os
from pathlib import Path

import pytest

from proctor.orchestrator import invoke


@pytest.fixture
def inherited_opencode_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "agent's bin"
    bin_dir.mkdir()
    opencode = bin_dir / "opencode"
    opencode.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = run ]; then\n'
        '    touch "$OPENCODE_DB" "${OPENCODE_DB}-wal" || exit 125\n'
        '    printf "%s %s\\n" "$$" "$OPENCODE_DB"\n'
        '    if [ "$2" = hang ]; then exec sleep 60; fi\n'
        '    exit "$2"\n'
        "fi\n"
        'printf "%s\\n" "$OPENCODE_DB"\n',
        encoding="utf-8",
    )
    opencode.chmod(0o700)
    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)
    wrapper_alias = tmp_path / "wrapper alias"
    wrapper_alias.symlink_to(Path(invoke.__file__).resolve().with_name("bin"))
    monkeypatch.setenv("PATH", str(wrapper_alias), prepend=os.pathsep)
    shared_db = tmp_path / "shared.db"
    shared_db.write_text("existing session data", encoding="utf-8")
    monkeypatch.setenv("OPENCODE_DB", str(shared_db))
    return shared_db


def test_parallel_opencode_runs_use_private_databases(
    tmp_path: Path, inherited_opencode_db: Path
) -> None:
    workdir = tmp_path / "stage: work"
    workdir.mkdir()
    stdout_log = tmp_path / "stdout.log"
    result = invoke.invoke_stage(
        tmp_path,
        (
            "/bin/sh",
            "-c",
            r"""
opencode run 0 &
first=$!
opencode run 7 &
second=$!
wait "$first" || exit 125
wait "$second"
status=$?
printf '%s %s\n' "$first" "$second"
opencode --version || exit 125
exit "$status"
""",
        ),
        tmp_path / "input.json",
        tmp_path / "output.json",
        workdir=workdir,
        stdout_log=stdout_log,
        stderr_log=tmp_path / "stderr.log",
        timeout_s=10,
    )

    assert result.returncode == 7
    *runs, expected_pids, inherited_db = stdout_log.read_text().splitlines()
    assert len(runs) == 2
    pids, databases = zip(*(run.split(" ", 1) for run in runs), strict=True)
    assert set(pids) == set(expected_pids.split())
    assert len(set(databases)) == 2
    assert all(Path(database).is_relative_to(workdir) for database in databases)
    assert inherited_db == str(inherited_opencode_db)
    assert inherited_opencode_db.read_text(encoding="utf-8") == "existing session data"
    assert list(workdir.iterdir()) == []


@pytest.mark.usefixtures("inherited_opencode_db")
def test_stage_timeout_removes_opencode_database(tmp_path: Path) -> None:
    workdir = tmp_path / "work"
    workdir.mkdir()
    stdout_log = tmp_path / "stdout.log"
    result = invoke.invoke_stage(
        tmp_path,
        ("/bin/sh", "-c", "exec opencode run hang"),
        tmp_path / "input.json",
        tmp_path / "output.json",
        workdir=workdir,
        stdout_log=stdout_log,
        stderr_log=tmp_path / "stderr.log",
        timeout_s=1,
    )

    assert result.timed_out
    _, database = stdout_log.read_text().strip().split(" ", 1)
    assert Path(database).is_relative_to(workdir)
    assert list(workdir.iterdir()) == []
