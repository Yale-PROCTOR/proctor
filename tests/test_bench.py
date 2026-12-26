"""Batch driver: discovery, parallel case runs, summary, failure
isolation — all via the fake stage."""

import json
import os
import sys
import tomllib
from pathlib import Path

import pytest

from proctor.config.load import ConfigError, load_config
from proctor.config.model import PipelineConfig
from proctor.contracts.stage_io import StageInput, StageOutput
from proctor.orchestrator.bench import (
    BenchSettings,
    discover_cases,
    run_bench,
)
from proctor.orchestrator.run import RunError, RunResult

FAKE = Path(__file__).parent / "fake_stages" / "fake"


def _corpus(tmp_path: Path, cases: dict[str, bool]) -> Path:
    """cases: name -> should this case carry the FAIL flag."""
    corpus = tmp_path / "corpus"
    for name, fail in cases.items():
        rust = corpus / name / "rust"
        rust.mkdir(parents=True)
        (rust / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")
        if fail:
            (rust / "FAIL.txt").write_text("boom", encoding="utf-8")
    return corpus


def _config(**extra: object) -> PipelineConfig:
    return PipelineConfig.from_dict(
        {
            "run": {"provides": ["rust_project"]},
            "bench": {"layout": {"rust_project": "rust"}, "jobs": 2},
            "pipeline": {"order": ["a"]},
            "stages": {"a": {"uses": str(FAKE), "config": {"fail_if_flag": True}}},
            **extra,
        }
    )


def test_discovery_layout_and_nesting(tmp_path: Path) -> None:
    corpus = _corpus(
        tmp_path, {"suite1/case1": False, "suite1/case2": False, "solo": False}
    )
    (corpus / "not_a_case").mkdir()  # no rust/ subdir -> skipped
    cases = discover_cases(corpus, ("rust_project",), {"rust_project": "rust"})
    assert [c.name for c in cases] == ["solo", "suite1/case1", "suite1/case2"]
    assert cases[0].inputs["rust_project"] == corpus / "solo" / "rust"


def test_bench_runs_all_cases(tmp_path: Path) -> None:
    corpus = _corpus(tmp_path, {"s/c1": False, "s/c2": False})
    result = run_bench(_config(), tmp_path, corpus, name="t")
    assert result.ok
    assert len(result.outcomes) == 2
    summary = json.loads((result.bench_dir / "bench.json").read_text())
    assert summary["ok"] == 2 and summary["total"] == 2
    # each case is a complete, ordinary run dir
    case_dir = result.bench_dir / "s__c1"
    assert (case_dir / "run.json").is_file()
    assert (case_dir / "stages" / "00-a" / "stage_output.json").is_file()


@pytest.fixture
def fake_testinfra(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(__file__).parents[1]
    uv = tmp_path / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        'if [ "$1 $2 $3 $4" = "run --project ../.. python3" ]; then\n'
        f'    shift 4\n    exec "{sys.executable}" "$@"\nfi\n'
        f'[ "$1 $2 $3 $4" = "run --directory {root}/stages/test-infrastructure testinfra-stage" ] || exit 2\n'
        f'shift 4\nexec python3 "{FAKE / "main.py"}" "$@"\n'
    )
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")


def test_comparison_setup_uses_each_cases_recorded_vectors(
    tmp_path: Path, fake_testinfra: None
) -> None:
    root = Path(__file__).parents[1]
    raw = load_config([root / "configs" / "comparison_smartc2rust.toml"])
    assert raw["run"]["provides"] == ["c_project"]
    assert raw["pipeline"]["order"][:3] == ["c2rust", "crat", "test_setup"]

    # Run the real adapter and capture the config it sends to testinfra-stage.
    raw["pipeline"]["order"] = ["test_setup"]
    raw["run"]["provides"].append("rust_project")
    raw["run"]["output_dir"] = str(tmp_path / "runs")
    config = PipelineConfig.from_dict(raw)
    corpus = tmp_path / "corpus"
    for name in ("first", "second", "empty", "missing"):
        (corpus / name / "c2rust").mkdir(parents=True)
        if name != "missing":
            vectors = corpus / name / "test_vectors" / "suite"
            vectors.mkdir(parents=True)
            if name != "empty":
                (vectors / f"{name}.json").write_text("{}")

    result = run_bench(config, root, corpus, name="comparison", jobs=2)
    runs = {outcome.case.name: outcome.run for outcome in result.outcomes}
    for name in ("first", "second"):
        run = runs[name]
        assert isinstance(run, RunResult) and run.ok
        stage = run.run_dir / "stages/00-test_setup"
        envelope = StageInput.read(stage / "stage_input.json")
        assert envelope.config == config.stages["test_setup"].config
        recorded = run.run_dir / "inputs/c/test_vectors"
        assert StageOutput.read(stage / "stage_output.json").config_used == {
            "command": "setup",
            "strategy": "cando2",
            "vectors": str(recorded),
        }
        assert (recorded / "suite" / f"{name}.json").is_file()
        assert not (run.final["rust_project"] / ".cargo").exists()
    for name in ("empty", "missing"):
        run = runs[name]
        assert isinstance(run, RunResult) and not run.ok
        assert "test_vectors" in str(run.stages[0].error)
    assert config.stages["test_setup"].config["vectors"] == "test_vectors"


@pytest.mark.parametrize(
    "filename", ["c2rust_crat_testset.toml", "c2rust_crat_testset_crat.toml"]
)
def test_testset_setup_installs_rustflags_in_the_output(
    tmp_path: Path, fake_testinfra: None, filename: str
) -> None:
    root = Path(__file__).parents[1]
    raw = load_config([root / "configs" / filename])
    raw["pipeline"]["order"] = ["test_setup"]
    raw["run"]["provides"].append("rust_project")
    raw["run"]["output_dir"] = str(tmp_path / "runs")
    corpus = tmp_path / "corpus"
    for case in ("fresh", "existing", "configured"):
        (corpus / case / "c2rust").mkdir(parents=True)
        vectors = corpus / case / "test_vectors"
        vectors.mkdir()
        (vectors / "case.json").write_text("{}")
    flag = "-Zon-broken-pipe=inherit"
    existing = corpus / "existing/c2rust/.cargo/config"
    existing.parent.mkdir()
    existing.write_text('[build]\njobs = 2\nrustflags = "-C debuginfo=1"\n')
    configured = corpus / "configured/c2rust/.cargo/config.toml"
    configured.parent.mkdir()
    configured.write_text(f'[build]\nrustflags = ["{flag}"]\n')

    result = run_bench(PipelineConfig.from_dict(raw), root, corpus, name="flags")
    assert result.ok
    for outcome in result.outcomes:
        run = outcome.run
        assert isinstance(run, RunResult)
        original = run.run_dir / "inputs/rust/.cargo"
        cargo = run.final["rust_project"] / ".cargo"
        if outcome.case.name == "existing":
            assert (original / "config").read_bytes() == existing.read_bytes()
            assert not (cargo / "config.toml").exists()
            assert tomllib.loads((cargo / "config").read_text())["build"] == {
                "jobs": 2,
                "rustflags": ["-C", "debuginfo=1", flag],
            }
        elif outcome.case.name == "configured":
            assert (cargo / "config.toml").read_bytes() == configured.read_bytes()
        else:
            assert not original.exists()
            settings = tomllib.loads((cargo / "config.toml").read_text())
            assert settings["build"]["rustflags"] == [flag]


@pytest.mark.parametrize("flags", ["-Awarnings", ["-C", 1], [" "]])
def test_setup_rejects_invalid_rustflags(
    tmp_path: Path, fake_testinfra: None, flags: object
) -> None:
    root = Path(__file__).parents[1]
    raw = load_config([root / "configs/c2rust_crat_testset.toml"])
    raw["pipeline"]["order"] = ["test_setup"]
    raw["run"]["provides"].append("rust_project")
    raw["run"]["output_dir"] = str(tmp_path / "runs")
    raw["stages"]["test_setup"]["config"]["rustflags"] = flags
    corpus = tmp_path / "corpus"
    (corpus / "case/c2rust").mkdir(parents=True)
    (corpus / "case/test_vectors").mkdir()
    (corpus / "case/test_vectors/test.json").write_text("{}")
    result = run_bench(PipelineConfig.from_dict(raw), root, corpus, name="invalid")
    run = result.outcomes[0].run
    assert isinstance(run, RunResult) and not run.ok
    assert "rustflags" in str(run.stages[0].error)


def test_bench_isolates_failures(tmp_path: Path) -> None:
    corpus = _corpus(tmp_path, {"good": False, "bad": True})
    result = run_bench(_config(), tmp_path, corpus, name="t")
    assert not result.ok
    by_name = {
        o.case.name: o.run for o in result.outcomes if isinstance(o.run, RunResult)
    }
    assert by_name["good"].ok
    assert not by_name["bad"].ok
    summary = json.loads((result.bench_dir / "bench.json").read_text())
    assert summary["ok"] == 1
    bad = next(c for c in summary["cases"] if c["name"] == "bad")
    assert bad["stages"][0]["error"] == "input project carries FAIL.txt"


def test_bench_empty_corpus_errors(tmp_path: Path) -> None:
    (tmp_path / "corpus").mkdir()
    with pytest.raises(RunError, match="no cases"):
        run_bench(_config(), tmp_path, tmp_path / "corpus", name="t")


def test_bench_settings_validation() -> None:
    with pytest.raises(ConfigError, match="not implemented"):
        BenchSettings.from_config({"bench": {"rule_set_policy": "chained"}})
    with pytest.raises(ConfigError, match="jobs"):
        BenchSettings.from_config({"bench": {"jobs": 0}})
    settings = BenchSettings.from_config({})
    assert settings.layout["c_project"] == "c"


def test_bench_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from proctor.cli import main

    corpus = _corpus(tmp_path, {"c1": False})
    config_file = tmp_path / "bench.toml"
    config_file.write_text(
        "[run]\nprovides = ['rust_project']\n"
        "[bench]\njobs = 1\n[bench.layout]\nrust_project = 'rust'\n"
        "[pipeline]\norder = ['a']\n"
        f"[stages.a]\nuses = '{FAKE}'\n",
        encoding="utf-8",
    )
    code = main(
        [
            "bench",
            "-c",
            str(config_file),
            "--root",
            str(tmp_path),
            "--corpus",
            str(corpus),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "1/1 cases ok" in out


def test_bench_match_filters_to_one_case(tmp_path: Path) -> None:
    corpus = _corpus(tmp_path, {"keep": False, "drop": False})
    result = run_bench(_config(), tmp_path, corpus, name="t", match="keep")
    assert [o.case.name for o in result.outcomes] == ["keep"]


def test_bench_match_no_cases_errors(tmp_path: Path) -> None:
    corpus = _corpus(tmp_path, {"a": False})
    with pytest.raises(RunError, match="matching"):
        run_bench(_config(), tmp_path, corpus, name="t", match="nope")


def test_case_metrics_compacts_run_metrics(tmp_path: Path) -> None:
    from proctor.orchestrator.bench import _case_metrics

    assert _case_metrics(tmp_path) is None  # metrics off: nothing recorded
    (tmp_path / "metrics.json").write_text(
        json.dumps(
            {
                "stages": [
                    {
                        "stage": "c2rust",
                        "unsafe": {"score": 50},
                        "idiomaticity": {"total": 9},
                    },
                    {
                        "stage": "crat",
                        "unsafe": {"score": 20},
                        "diff": {
                            "files_changed": 3,
                            "lines_added": 4,
                            "lines_removed": 8,
                            "abi_ok": True,
                        },
                    },
                ],
                "summary": {"unsafe_first": 50, "unsafe_final": 20},
            }
        )
    )
    m = _case_metrics(tmp_path)
    assert m is not None and m["summary"]["unsafe_final"] == 20
    assert m["stages"][0] == {
        "stage": "c2rust",
        "unsafe": 50,
        "clippy": 9,
        "files_changed": None,
        "lines_added": None,
        "lines_removed": None,
        "abi_ok": None,
    }
    assert m["stages"][1]["lines_removed"] == 8 and m["stages"][1]["abi_ok"]
