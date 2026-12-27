"""CLI validation and stage listing."""

from pathlib import Path

import pytest

from proctor.cli import main

REPO = Path(__file__).parent.parent


@pytest.fixture
def example_config(tmp_path: Path) -> Path:
    path = tmp_path / "pipeline.toml"
    path.write_text(
        '[run]\nprovides = ["rust_project"]\n'
        '[pipeline]\norder = ["example"]\n'
        '[stages.example]\nuses = "stages/example-stage"\n'
    )
    return path


def test_validate_example_config(
    example_config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["validate", "-c", str(example_config), "--root", str(REPO)])
    captured = capsys.readouterr()
    assert code == 0, captured.out
    assert "ok: 1 stage(s) validated: example" in captured.out


def test_stages_lists_example(
    example_config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["stages", "-c", str(example_config), "--root", str(REPO)])
    captured = capsys.readouterr()
    assert code == 0
    assert "example" in captured.out
    assert "produces: rust_project" in captured.out


def test_missing_config_reports_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["validate", "-c", str(tmp_path / "nope.toml")])
    captured = capsys.readouterr()
    assert code == 1
    assert "does not exist" in captured.err


def test_unknown_verb_exits_2() -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["definitely-not-a-verb"])
    assert excinfo.value.code == 2


def test_validate_llm_example_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "pipeline.toml"
    path.write_text(
        '[run]\nprovides = ["rust_project"]\n'
        '[llm]\nprovider = "anthropic"\nmodel = "test-model"\n'
        '[pipeline]\norder = ["example_llm"]\n'
        '[stages.example_llm]\nuses = "stages/example-llm-stage"\n'
    )
    code = main(["validate", "-c", str(path), "--root", str(REPO)])
    captured = capsys.readouterr()
    assert code == 0, captured.out
    assert "example_llm" in captured.out
