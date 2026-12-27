"""Test forwarding when abstraction recovery finds no candidates after Crat."""

import os
from pathlib import Path

import pytest

from proctor.config.model import PipelineConfig
from proctor.contracts.manifest import ProjectManifest
from proctor.contracts.stage_io import StageOutput
from proctor.orchestrator.run import start_run

REPO = Path(__file__).parent.parent.parent
FIXTURE = REPO / "tests" / "e2e" / "fixtures" / "001_helloworld"

pytestmark = pytest.mark.e2e


def test_full_pipeline_without_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude = tmp_path / "claude"
    claude.write_text('#!/bin/sh\necho \'{"result": "[]"}\'\n')
    claude.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    config = PipelineConfig.from_dict(
        {
            "run": {"output_dir": str(tmp_path / "runs")},
            "pipeline": {"order": ["c2rust", "crat", "abstraction_recovery"]},
            "stages": {
                "c2rust": {"uses": "stages/c2rust-adapter", "timeout_s": 1800},
                "crat": {"uses": "stages/crat-adapter", "timeout_s": 3600},
                "abstraction_recovery": {
                    "uses": "stages/abstraction-recovery",
                    "timeout_s": 3600,
                    "config": {"backend": "claude", "on_give_up": "fail"},
                },
            },
        }
    )

    result = start_run(
        config,
        REPO,
        name="full-pipeline",
        supplied_inputs={
            "c_project": FIXTURE / "c",
            "test_package": FIXTURE / "tests",
        },
        config_files=[],
        overrides=[],
        item="Public-Tests/B01_synthetic/001_helloworld",
    )
    assert result.ok, [s.error for s in result.stages]
    assert [s.status for s in result.stages] == ["success", "success", "skipped"]
    stage = result.run_dir / "stages/02-abstraction_recovery"
    assert StageOutput.read(stage / "stage_output.json").metrics["candidates"] == 0
    final = result.final["rust_project"]
    assert "01-crat" in str(final)  # skip forwarded, not copied
    assert ProjectManifest.load(final).target_name == "driver"
