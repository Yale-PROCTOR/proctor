"""Orchestrator behavior via the configurable fake stage: sequencing,
artifact wiring, failure policy, timeout, checkpoint/resume."""

import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from proctor.config.model import PipelineConfig
from proctor.contracts.stage_io import StageInput
from proctor.orchestrator.events import read_events
from proctor.orchestrator.invoke import invoke_stage
from proctor.orchestrator.run import record_inputs, resume_run, start_run

FAKE = Path(__file__).parent / "fake_stages" / "fake"


def _config(
    stage_configs: dict[str, dict[str, Any]],
    *,
    on_failure: str = "stop",
    no_fail: bool = False,
) -> PipelineConfig:
    return PipelineConfig.from_dict(
        {
            "run": {
                "provides": ["rust_project"],
                "on_stage_failure": on_failure,
                "no_fail": no_fail,
            },
            "pipeline": {"order": list(stage_configs)},
            "stages": {
                sid: {"uses": str(FAKE), "config": cfg}
                for sid, cfg in stage_configs.items()
            },
        }
    )


def _source_project(tmp_path: Path) -> Path:
    src = tmp_path / "src_project"
    src.mkdir()
    (src / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")
    return src


def _start(config: PipelineConfig, tmp_path: Path, src: Path) -> Any:
    return start_run(
        config,
        tmp_path,
        name="test",
        supplied_inputs={"rust_project": src},
        config_files=[],
        overrides=[],
    )


def test_record_inputs_preserves_project_symlinks(tmp_path: Path) -> None:
    source = _source_project(tmp_path)
    files = {
        "src/lib.rs": "pub fn example() {}\n",
        "testinfra.toml": 'strategy = "cando2"\n',
        "test_vectors/1.json": "{}\n",
        "runner/src/main.rs": "fn main() {}\n",
    }
    for relative, content in files.items():
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    alias = source / "translated_rust"
    alias.symlink_to(".", target_is_directory=True)
    (source / "target").mkdir()
    (source / "target" / "cache").write_text("build cache", encoding="utf-8")

    run = tmp_path / "run"
    recorded = record_inputs(run, {"rust_project": source})

    destination = run / "inputs" / "rust"
    assert recorded == {"rust_project": destination}
    copied_alias = destination / "translated_rust"
    assert copied_alias.is_symlink()
    assert copied_alias.readlink() == Path(".")
    assert copied_alias.resolve() == destination.resolve()
    assert (destination / "Cargo.toml").read_bytes() == (
        source / "Cargo.toml"
    ).read_bytes()
    assert not (destination / "target").exists()
    for relative, content in files.items():
        assert (destination / relative).read_text(encoding="utf-8") == content
        assert (source / relative).read_text(encoding="utf-8") == content
    assert alias.is_symlink()
    assert alias.readlink() == Path(".")
    assert (source / "target" / "cache").read_text(encoding="utf-8") == "build cache"


def test_two_stage_chain(tmp_path: Path) -> None:
    config = _config({"a": {"marker": "A"}, "b": {"marker": "B"}})
    result = _start(config, tmp_path, _source_project(tmp_path))
    assert result.ok
    assert [s.status for s in result.stages] == ["success", "success"]

    # stage b consumed stage a's output, not the original input
    envelope = StageInput.read(result.run_dir / "stages" / "01-b" / "stage_input.json")
    assert envelope.inputs.rust_project == (
        result.run_dir / "stages" / "00-a" / "out" / "rust"
    )
    assert result.stages[0].rust_project == envelope.inputs.rust_project
    assert result.stages[1].rust_project == result.final["rust_project"]
    # the final project went through both stages
    final_marker = (result.final["rust_project"] / "MARKER.txt").read_text()
    assert final_marker.startswith("B:")
    # run dir is self-contained
    assert (result.run_dir / "run.toml").is_file()
    assert (result.run_dir / "run.json").is_file()
    assert (result.run_dir / "inputs" / "rust" / "Cargo.toml").is_file()
    events = [e["event"] for e in read_events(result.run_dir / "events.jsonl")]
    assert events[0] == "run_started" and events[-1] == "run_finished"


@pytest.mark.parametrize("no_fail", [False, True])
def test_failure_stops_pipeline(tmp_path: Path, no_fail: bool) -> None:
    config = _config({"a": {"behavior": "fail"}, "b": {}}, no_fail=no_fail)
    result = _start(config, tmp_path, _source_project(tmp_path))
    assert not result.ok
    assert [s.status for s in result.stages] == ["failure"]
    assert result.stages[0].error == "deliberate failure"
    assert not (result.run_dir / "stages" / "01-b").exists()


@pytest.mark.parametrize("no_fail", [False, True])
def test_failure_continue_policy(tmp_path: Path, no_fail: bool) -> None:
    config = _config(
        {"a": {"behavior": "fail"}, "b": {"marker": "B"}},
        on_failure="continue",
        no_fail=no_fail,
    )
    result = _start(config, tmp_path, _source_project(tmp_path))
    assert [s.status for s in result.stages] == ["failure", "success"]
    assert result.stages[0].rust_project is None
    assert result.stages[1].rust_project == result.final["rust_project"]
    # b ran on the original input since a produced nothing
    envelope = StageInput.read(result.run_dir / "stages" / "01-b" / "stage_input.json")
    assert envelope.inputs.rust_project == result.run_dir / "inputs" / "rust"


def _fallback_config(
    local: str, repair: str, *, on_failure: str = "stop"
) -> PipelineConfig:
    raw = _config(
        {
            "discipline": {},
            "local": {"behavior": local},
            "repair": {"behavior": repair},
            "idiomaticity": {},
        },
        on_failure=on_failure,
    ).raw
    raw["stages"]["repair"]["fallback_for"] = "local"
    if local == "hang":
        raw["stages"]["local"]["timeout_s"] = 1
    return PipelineConfig.from_dict(raw)


@pytest.mark.parametrize(
    ("local", "status", "input_index"), [("ok", "success", 1), ("skip", "skipped", 0)]
)
def test_fallback_skipped_after_primary_success_or_skip(
    tmp_path: Path, local: str, status: str, input_index: int
) -> None:
    result = _start(
        _fallback_config(local, "fail"), tmp_path, _source_project(tmp_path)
    )

    assert result.ok
    assert [s.status for s in result.stages] == [
        "success",
        status,
        "skipped",
        "success",
    ]
    stages_dir = result.run_dir / "stages"
    assert not (stages_dir / "02-repair").exists()
    envelope = StageInput.read(stages_dir / "03-idiomaticity" / "stage_input.json")
    assert envelope.inputs.rust_project == result.stages[input_index].rust_project


@pytest.mark.parametrize("local", ["fail", "hang", "bad_output"])
def test_successful_fallback_recovers_primary(tmp_path: Path, local: str) -> None:
    result = _start(_fallback_config(local, "ok"), tmp_path, _source_project(tmp_path))

    assert result.ok
    assert [s.status for s in result.stages] == [
        "success",
        "recovered",
        "success",
        "success",
    ]
    assert result.stages[1].error
    stages_dir = result.run_dir / "stages"
    primary = StageInput.read(stages_dir / "01-local" / "stage_input.json")
    fallback = StageInput.read(stages_dir / "02-repair" / "stage_input.json")
    idm = StageInput.read(stages_dir / "03-idiomaticity" / "stage_input.json")
    assert (
        primary.inputs.rust_project
        == fallback.inputs.rust_project
        == result.stages[0].rust_project
    )
    assert idm.inputs.rust_project == result.stages[2].rust_project
    assert result.final["rust_project"] == result.stages[3].rust_project

    events = read_events(result.run_dir / "events.jsonl")
    assert any(
        e["event"] == "stage_finished"
        and e["stage_id"] == "local"
        and e["status"] == "failure"
        for e in events
    )
    assert any(
        e["event"] == "stage_recovered"
        and e["stage_id"] == "local"
        and e["fallback_stage_id"] == "repair"
        for e in events
    )


@pytest.mark.parametrize(
    ("repair", "status"), [("fail", "failure"), ("skip", "skipped")]
)
@pytest.mark.parametrize("on_failure", ["stop", "continue"])
def test_unsuccessful_fallback_obeys_failure_policy(
    tmp_path: Path, repair: str, status: str, on_failure: str
) -> None:
    result = _start(
        _fallback_config("fail", repair, on_failure=on_failure),
        tmp_path,
        _source_project(tmp_path),
    )

    assert not result.ok
    assert [s.status for s in result.stages[:3]] == ["success", "failure", status]
    idm_dir = result.run_dir / "stages" / "03-idiomaticity"
    if on_failure == "continue":
        envelope = StageInput.read(idm_dir / "stage_input.json")
        assert envelope.inputs.rust_project == result.stages[0].rust_project
        assert result.stages[3].status == "success"
        assert result.final["rust_project"] == result.stages[3].rust_project
    else:
        assert len(result.stages) == 3
        assert not idm_dir.exists()
        assert result.final["rust_project"] == result.stages[0].rust_project


@pytest.mark.parametrize(("broken", "input_index"), [("local", 2), ("repair", 0)])
def test_fallback_handles_stage_launch_failure(
    tmp_path: Path, broken: str, input_index: int
) -> None:
    broken_stage = tmp_path / "broken"
    broken_stage.mkdir()
    (broken_stage / "stage.toml").write_text(
        'id = "broken"\nversion = "0.1.0"\nexec = ["./missing-executable"]\n'
        '[requires]\nrust_project = "required"\n[produces]\nrust_project = true\n'
    )
    raw = _fallback_config("fail", "ok", on_failure="continue").raw
    raw["stages"][broken]["uses"] = str(broken_stage)
    result = _start(PipelineConfig.from_dict(raw), tmp_path, _source_project(tmp_path))

    failed = next(s for s in result.stages if s.stage_id == broken)
    assert "could not launch stage" in (failed.error or "")
    assert result.ok == (broken == "local")
    idm = StageInput.read(
        result.run_dir / "stages" / "03-idiomaticity" / "stage_input.json"
    )
    assert idm.inputs.rust_project == result.stages[input_index].rust_project


def test_resume_reevaluates_fallback_after_retrying_primary(tmp_path: Path) -> None:
    first = _start(_fallback_config("fail", "ok"), tmp_path, _source_project(tmp_path))
    run_dir = first.run_dir
    fallback_dir = run_dir / "stages" / "02-repair"
    assert fallback_dir.is_dir()

    retried = resume_run(run_dir, tmp_path)
    assert [s.status for s in retried.stages] == [
        "reused",
        "recovered",
        "success",
        "success",
    ]

    run_toml = run_dir / "run.toml"
    run_toml.write_text(
        run_toml.read_text().replace('behavior = "fail"', 'behavior = "ok"')
    )
    fixed = resume_run(run_dir, tmp_path)

    assert fixed.ok
    assert [s.status for s in fixed.stages] == [
        "reused",
        "success",
        "skipped",
        "success",
    ]
    assert not fallback_dir.exists()
    idm = StageInput.read(run_dir / "stages" / "03-idiomaticity" / "stage_input.json")
    assert idm.inputs.rust_project == fixed.stages[1].rust_project
    reused = resume_run(run_dir, tmp_path)
    assert [s.status for s in reused.stages] == [
        "reused",
        "reused",
        "skipped",
        "reused",
    ]


def test_skipped_forwards_input(tmp_path: Path) -> None:
    config = _config({"a": {"behavior": "skip"}, "b": {"marker": "B"}})
    result = _start(config, tmp_path, _source_project(tmp_path))
    assert result.ok
    assert [s.status for s in result.stages] == ["skipped", "success"]
    envelope = StageInput.read(result.run_dir / "stages" / "01-b" / "stage_input.json")
    assert envelope.inputs.rust_project == result.run_dir / "inputs" / "rust"


@pytest.mark.parametrize("no_fail", [False, True])
def test_timeout_kills_stage(tmp_path: Path, no_fail: bool) -> None:
    config = PipelineConfig.from_dict(
        {
            "run": {"provides": ["rust_project"], "no_fail": no_fail},
            "pipeline": {"order": ["slow"]},
            "stages": {
                "slow": {
                    "uses": str(FAKE),
                    "timeout_s": 1,
                    "config": {"behavior": "hang", "sleep_s": 30},
                }
            },
        }
    )
    result = _start(config, tmp_path, _source_project(tmp_path))
    assert not result.ok
    assert "timed out" in (result.stages[0].error or "")
    assert result.stages[0].duration_s < 15


def test_stage_receives_the_launcher_deadline(tmp_path: Path) -> None:
    timeout_s = 10
    before = time.monotonic()
    stdout = tmp_path / "stdout.log"
    invocation = invoke_stage(
        tmp_path,
        (
            sys.executable,
            "-c",
            'import os; print(os.environ["PROCTOR_STAGE_DEADLINE_MONOTONIC"])',
        ),
        tmp_path / "stage_input.json",
        tmp_path / "stage_output.json",
        workdir=tmp_path,
        stdout_log=stdout,
        stderr_log=tmp_path / "stderr.log",
        timeout_s=timeout_s,
    )
    assert invocation.returncode == 0
    deadline = float(stdout.read_text())
    assert before <= deadline - timeout_s <= time.monotonic()


@pytest.mark.parametrize("no_fail", [False, True])
def test_missing_output_is_contract_violation(tmp_path: Path, no_fail: bool) -> None:
    config = _config({"a": {"behavior": "bad_output"}}, no_fail=no_fail)
    result = _start(config, tmp_path, _source_project(tmp_path))
    assert not result.ok
    assert "no valid stage_output.json" in (result.stages[0].error or "")


@pytest.mark.parametrize("no_fail", [False, True])
def test_global_no_fail_reaches_every_stage(tmp_path: Path, no_fail: bool) -> None:
    config = _config({"a": {}, "b": {}}, no_fail=no_fail)
    result = _start(config, tmp_path, _source_project(tmp_path))
    assert result.ok
    for directory in sorted((result.run_dir / "stages").iterdir()):
        stage_input = StageInput.read(directory / "stage_input.json")
        assert stage_input.framework.no_fail is no_fail
        assert "no_fail" not in stage_input.config


@pytest.mark.parametrize("initial", [False, True])
def test_resume_reruns_skipped_stages_when_no_fail_changes(
    tmp_path: Path, initial: bool
) -> None:
    config = _config({"a": {"behavior": "skip"}, "b": {}}, no_fail=initial)
    first = _start(config, tmp_path, _source_project(tmp_path))
    assert first.ok
    assert [stage.status for stage in first.stages] == ["skipped", "success"]

    unchanged = resume_run(first.run_dir, tmp_path)
    assert [stage.status for stage in unchanged.stages] == ["reused", "reused"]

    run_toml = first.run_dir / "run.toml"
    run_toml.write_text(
        run_toml.read_text().replace(
            f"no_fail = {str(initial).lower()}",
            f"no_fail = {str(not initial).lower()}",
        )
    )
    changed = resume_run(first.run_dir, tmp_path)
    assert changed.ok
    assert [stage.status for stage in changed.stages] == ["skipped", "success"]
    stage_input = StageInput.read(
        first.run_dir / "stages" / "00-a" / "stage_input.json"
    )
    assert stage_input.framework.no_fail is not initial


def _markers(run_dir: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for stage_dir in (run_dir / "stages").iterdir():
        marker = stage_dir / "out" / "rust" / "MARKER.txt"
        if marker.is_file():
            out[stage_dir.name] = marker.read_text()
    return out


def test_resume_reuses_everything(tmp_path: Path) -> None:
    config = _config({"a": {"marker": "A"}, "b": {"marker": "B"}})
    first = _start(config, tmp_path, _source_project(tmp_path))
    assert first.ok
    before = _markers(first.run_dir)

    second = resume_run(first.run_dir, tmp_path)
    assert second.ok
    assert [s.status for s in second.stages] == ["reused", "reused"]
    assert [s.rust_project for s in second.stages] == [
        s.rust_project for s in first.stages
    ]
    assert _markers(first.run_dir) == before  # nothing re-ran


def test_c_project_output_reaches_next_stage_and_survives_resume(
    tmp_path: Path,
) -> None:
    stage = tmp_path / "transform"
    stage.mkdir()
    (stage / "stage.toml").write_text(
        'id = "transform"\nversion = "1"\nexec = ["python3", "main.py"]\n'
        '[requires]\nc_project = "required"\n[produces]\nc_project = true\n'
    )
    (stage / "main.py").write_text(
        """import json, shutil, sys
from pathlib import Path
request = json.loads(Path(sys.argv[2]).read_text())
src = Path(request["inputs"]["c_project"])
dst = Path(request["outputs"]["c_project"])
shutil.copytree(src, dst)
with (dst / "main.c").open("a") as f:
    f.write(request["stage_id"])
Path(sys.argv[4]).write_text(json.dumps({
    "schema_version": 1, "stage_id": request["stage_id"], "status": "success",
    "outputs": {"c_project": str(dst)}
}))
"""
    )
    config = PipelineConfig.from_dict(
        {
            "run": {"provides": ["c_project"]},
            "pipeline": {"order": ["first", "next"]},
            "stages": {name: {"uses": "transform"} for name in ("first", "next")},
        }
    )
    source = tmp_path / "original"
    source.mkdir()
    (source / "main.c").write_text("input")
    run = start_run(
        config,
        tmp_path,
        name="test",
        supplied_inputs={"c_project": source},
        config_files=[],
        overrides=[],
    )
    assert run.ok
    first = run.run_dir / "stages/00-first/out/c"
    assert (first / "main.c").read_text() == "inputfirst"
    assert (run.final["c_project"] / "main.c").read_text() == "inputfirstnext"
    assert (run.run_dir / "inputs/c/main.c").read_text() == "input"
    again = resume_run(run.run_dir, tmp_path, force_from="next")
    assert [s.status for s in again.stages] == ["reused", "success"]
    assert (again.final["c_project"] / "main.c").read_text() == "inputfirstnext"


def test_resume_reruns_after_config_change(tmp_path: Path) -> None:
    config = _config({"a": {"marker": "A"}, "b": {"marker": "B"}})
    first = _start(config, tmp_path, _source_project(tmp_path))
    before = _markers(first.run_dir)

    # editing stage b's config in run.toml invalidates b but not a
    run_toml = first.run_dir / "run.toml"
    run_toml.write_text(
        run_toml.read_text(encoding="utf-8").replace('"B"', '"B2"'),
        encoding="utf-8",
    )
    second = resume_run(first.run_dir, tmp_path)
    assert second.ok
    assert [s.status for s in second.stages] == ["reused", "success"]
    after = _markers(first.run_dir)
    assert after["00-a"] == before["00-a"]
    assert after["01-b"] != before["01-b"]
    assert after["01-b"].startswith("B2:")


def test_resume_from_forces_reexecution(tmp_path: Path) -> None:
    config = _config({"a": {"marker": "A"}, "b": {"marker": "B"}})
    first = _start(config, tmp_path, _source_project(tmp_path))
    before = _markers(first.run_dir)

    second = resume_run(first.run_dir, tmp_path, force_from="b")
    assert second.ok
    assert [s.status for s in second.stages] == ["reused", "success"]
    after = _markers(first.run_dir)
    assert after["00-a"] == before["00-a"]
    assert after["01-b"] != before["01-b"]


def test_resume_completes_failed_run(tmp_path: Path) -> None:
    config = _config({"a": {"behavior": "fail"}, "b": {"marker": "B"}})
    first = _start(config, tmp_path, _source_project(tmp_path))
    assert not first.ok

    # "fix" stage a by rewriting its config in run.toml
    run_toml = first.run_dir / "run.toml"
    run_toml.write_text(
        run_toml.read_text(encoding="utf-8").replace(
            'behavior = "fail"', 'marker = "A"'
        ),
        encoding="utf-8",
    )
    second = resume_run(first.run_dir, tmp_path)
    assert second.ok
    assert [s.status for s in second.stages] == ["success", "success"]


def test_run_record_contents(tmp_path: Path) -> None:
    config = _config({"a": {}})
    result = _start(config, tmp_path, _source_project(tmp_path))
    record = json.loads((result.run_dir / "run.json").read_text(encoding="utf-8"))
    assert record["run_id"] == result.run_id
    assert record["stages"][0]["id"] == "a"
    assert record["stages"][0]["fingerprint"]
    assert record["inputs"] == {"rust_project": "inputs/rust"}
    assert record["resolved_config_hash"]


def test_testing_gate_blocks_failing_stage(tmp_path: Path, monkeypatch: Any) -> None:
    from proctor.testing import runner as testing_runner
    from proctor.testing.runner import TestResult

    def fake_run_tests(project: Path, package: Path, **kwargs: Any) -> TestResult:
        return TestResult(
            build_ok=True,
            passed=False,
            exit_code=1,
            duration_s=0.1,
            stdout="",
            stderr="diff mismatch",
        )

    monkeypatch.setattr(testing_runner, "run_tests", fake_run_tests)

    tests_dir = tmp_path / "tests_pkg"
    (tests_dir / "test_data").mkdir(parents=True)
    (tests_dir / "run_test.sh").write_text("#!/bin/sh\nexit 0\n")

    config = PipelineConfig.from_dict(
        {
            "run": {"provides": ["rust_project", "test_package"]},
            "testing": {"after_each_stage": True},
            "pipeline": {"order": ["a"]},
            "stages": {"a": {"uses": str(FAKE)}},
        }
    )
    result = start_run(
        config,
        tmp_path,
        name="gated",
        supplied_inputs={
            "rust_project": _source_project(tmp_path),
            "test_package": tests_dir,
        },
        config_files=[],
        overrides=[],
    )
    assert not result.ok
    assert "post-stage gate" in (result.stages[0].error or "")


def test_testing_gate_allows_passing_stage(tmp_path: Path, monkeypatch: Any) -> None:
    from proctor.testing import runner as testing_runner
    from proctor.testing.runner import TestResult

    monkeypatch.setattr(
        testing_runner,
        "run_tests",
        lambda project, package, **kwargs: TestResult(
            build_ok=True,
            passed=True,
            exit_code=0,
            duration_s=0.1,
            stdout="ok",
            stderr="",
        ),
    )
    tests_dir = tmp_path / "tests_pkg"
    (tests_dir / "test_data").mkdir(parents=True)
    (tests_dir / "run_test.sh").write_text("#!/bin/sh\nexit 0\n")

    config = PipelineConfig.from_dict(
        {
            "run": {"provides": ["rust_project", "test_package"]},
            "testing": {"after_each_stage": True},
            "pipeline": {"order": ["a"]},
            "stages": {"a": {"uses": str(FAKE)}},
        }
    )
    result = start_run(
        config,
        tmp_path,
        name="gated-ok",
        supplied_inputs={
            "rust_project": _source_project(tmp_path),
            "test_package": tests_dir,
        },
        config_files=[],
        overrides=[],
    )
    assert result.ok
    events = read_events(result.run_dir / "events.jsonl")
    test_events = [e for e in events if e["event"] == "test_result"]
    assert test_events and test_events[0]["ok"] is True


def _metrics_config(
    stages: dict[str, dict[str, Any]], **metrics: Any
) -> PipelineConfig:
    return PipelineConfig.from_dict(
        {
            "run": {"provides": ["rust_project"]},
            "pipeline": {"order": list(stages)},
            "stages": {
                sid: {"uses": str(FAKE), "config": c} for sid, c in stages.items()
            },
            "metrics": {"after_each_stage": True, **metrics},
        }
    )


def _stub_measurement(monkeypatch: Any) -> list[tuple[Any, Any]]:
    from proctor.testing import metrics
    from proctor.testing.diff_eval import DiffReport
    from proctor.testing.unsafe_eval import UnsafeReport

    diffs: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        metrics,
        "measure_unsafe",
        lambda c, **k: UnsafeReport.from_stats({"unsafe_score": 3, "total_lines": 10}),
    )

    def fake_diff(before: Any, after: Any, **k: Any) -> DiffReport:
        diffs.append((before, after))
        return DiffReport.from_json(
            {"files_changed": 1, "lines_added": 1, "abi": {"ok": True}}
        )

    monkeypatch.setattr(metrics, "measure_diff", fake_diff)
    monkeypatch.setattr(
        metrics, "_clippy", lambda rust, loc: {"idiomaticity": {"total": 2}}
    )
    return diffs


def test_metrics_written_after_each_stage(tmp_path: Path, monkeypatch: Any) -> None:
    diffs = _stub_measurement(monkeypatch)
    config = _metrics_config({"a": {"marker": "A"}, "b": {"marker": "B"}})
    src = _source_project(tmp_path)
    result = _start(config, tmp_path, src)
    assert result.ok
    stages = result.run_dir / "stages"
    a = json.loads((stages / "00-a" / "metrics.json").read_text())
    b = json.loads((stages / "01-b" / "metrics.json").read_text())
    assert a["stage"] == "a" and b["stage"] == "b"
    # each stage is diffed against the Rust it was given
    assert diffs[0][1] == stages / "00-a" / "out" / "rust"
    assert diffs[1] == (
        stages / "00-a" / "out" / "rust",
        stages / "01-b" / "out" / "rust",
    )
    run = json.loads((result.run_dir / "metrics.json").read_text())
    assert [r["stage"] for r in run["stages"]] == ["a", "b"]
    assert run["summary"]["clippy_first"] == 2
    events = [e["event"] for e in read_events(result.run_dir / "events.jsonl")]
    assert events.count("stage_metrics") == 2


def test_metrics_off_by_default(tmp_path: Path) -> None:
    result = _start(
        _config({"a": {"marker": "A"}}), tmp_path, _source_project(tmp_path)
    )
    assert result.ok
    assert not (result.run_dir / "metrics.json").exists()
    assert not (result.run_dir / "stages" / "00-a" / "metrics.json").exists()


def test_metrics_failure_never_fails_the_run(tmp_path: Path, monkeypatch: Any) -> None:
    from proctor.testing import metrics

    def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("measure_unsafety missing")

    monkeypatch.setattr(metrics, "_measure", boom)
    config = _metrics_config({"a": {"marker": "A"}})
    result = _start(config, tmp_path, _source_project(tmp_path))
    assert result.ok
    row = json.loads((result.run_dir / "stages" / "00-a" / "metrics.json").read_text())
    assert "measure_unsafety missing" in row["metrics_error"]
