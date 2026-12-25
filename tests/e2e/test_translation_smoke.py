"""Full Translation-component e2e: C source → c2rust → CRAT → tested
Rust project carrying proctor.toml. Needs a c2rust-transpile (PATH,
cache, or buildable submodule) — see tests/e2e/README.md.
"""

import subprocess
from pathlib import Path

import pytest

from proctor.config.load import load_config
from proctor.config.model import PipelineConfig
from proctor.contracts.manifest import ProjectManifest
from proctor.orchestrator.run import resume_run, start_run
from proctor.testing.runner import run_tests

REPO = Path(__file__).parent.parent.parent
FIXTURE = REPO / "tests" / "e2e" / "fixtures" / "001_helloworld"
SMOKE_CONFIG = REPO / "tests" / "e2e" / "translation_smoke.toml"

pytestmark = pytest.mark.e2e


def test_c_source_to_tested_rust(tmp_path: Path) -> None:
    merged = load_config([SMOKE_CONFIG], [f"run.output_dir='{tmp_path / 'runs'}'"])
    config = PipelineConfig.from_dict(merged)

    result = start_run(
        config,
        REPO,
        name="translation-smoke",
        supplied_inputs={
            "c_project": FIXTURE / "c",
            "test_package": FIXTURE / "tests",
        },
        config_files=[SMOKE_CONFIG],
        overrides=[],
        item="Public-Tests/B01_synthetic/001_helloworld",
    )
    assert result.ok, [s.error for s in result.stages]
    assert [s.status for s in result.stages] == ["success", "success"]

    final = result.final["rust_project"]

    # the Translation component's contract: proctor.toml with an empty
    # wrapper list, correct target identity
    manifest = ProjectManifest.load(final)
    assert manifest.target_kind == "executable"
    assert manifest.target_name == "driver"
    assert manifest.api_functions == ()
    assert manifest.wrappers == ()

    # final project builds and passes the TRACTOR-style test package
    outcome = run_tests(final, FIXTURE / "tests")
    assert outcome.ok, outcome.stderr

    # both stages resume from checkpoints
    resumed = resume_run(result.run_dir, REPO)
    assert resumed.ok
    assert [s.status for s in resumed.stages] == ["reused", "reused"]


def test_time_and_helper_through_both_validation_runners(tmp_path: Path) -> None:
    config = REPO / "configs" / "comparison_smartc2rust.toml"
    merged = load_config([config], [f"run.output_dir='{tmp_path / 'runs'}'"])
    merged["pipeline"]["order"] = ["c2rust", "crat", "test_setup"]
    merged["stages"]["c2rust"]["config"] = {}
    merged.pop("llm")
    result = start_run(
        PipelineConfig.from_dict(merged),
        REPO,
        name="translation-time",
        supplied_inputs={"c_project": REPO / "smartc2rust-benchmarks" / "time-1.9"},
        config_files=[config],
        overrides=[],
        item="time-1.9",
    )
    assert result.ok, [s.error for s in result.stages]
    project = result.final["rust_project"]
    manifest = ProjectManifest.load(project)
    assert manifest.target_name == "time"
    assert manifest.additional_executables == ("time-aux",)

    # Exercise each stage's build and test checks without starting a model.
    checks = {
        "abstraction-recovery": """
from common import validate
from validation import FinalValidation

ok, detail = validate(project)
assert ok, detail
validation = FinalValidation({"inputs": {"rust_project": project}, "outputs": {}})
validation.prepare()
assert validation.enabled, validation.report
assert validation.report["baseline"]["results"]["successes_count"] == 4
""",
        "discipline-repair": """
from dr_agent.cargo import build
from dr_agent.testrunner import TestinfraRunner

compiled = build(project)
assert compiled.ok, compiled.output
result = TestinfraRunner(root=Path("../test-infrastructure")).run(project)
assert result.passed and result.successes_count == 4, result
""",
    }
    for stage, check in checks.items():
        script = "import sys\nfrom pathlib import Path\nproject = Path(sys.argv[1])\n"
        subprocess.run(
            ["uv", "run", "python", "-c", script + check, str(project)],
            cwd=REPO / "stages" / stage,
            check=True,
        )
