"""Run testinfra setup with the vectors supplied by this C project."""

import argparse
import json
import subprocess
import tomllib
from pathlib import Path

import tomli_w

TESTINFRA = Path(__file__).resolve().parent.parent / "test-infrastructure"


def install_rustflags(project: Path, flags: list[str]) -> None:
    cargo = project / ".cargo"
    cargo.mkdir(exist_ok=True)
    # Cargo prefers the extensionless file when both names exist.
    path = cargo / "config"
    if not path.exists():
        path = cargo / "config.toml"
    settings = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    build = settings.setdefault("build", {})
    if not isinstance(build, dict):
        raise ValueError(f"expected a [build] table in {path}")
    existing = build.get("rustflags", [])
    if isinstance(existing, str):
        existing = existing.split()
    if not isinstance(existing, list):
        raise ValueError(f"expected a string or array for build.rustflags in {path}")
    if existing[-len(flags) :] != flags:
        build["rustflags"] = existing + flags
        path.write_text(tomli_w.dumps(settings), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    stage_id = "test_setup"
    try:
        envelope = json.loads(args.input.read_text(encoding="utf-8"))
        stage_id = envelope["stage_id"]
        config = envelope.setdefault("config", {})
        rustflags = config.get("rustflags", [])
        if not isinstance(rustflags, list) or not all(
            isinstance(flag, str) and flag.strip() for flag in rustflags
        ):
            raise ValueError(
                "test_setup rustflags must be an array of non-empty strings"
            )
        directory = config.get("vectors", "test_vectors")
        if not isinstance(directory, str) or not directory.strip():
            raise ValueError("test_setup requires a non-empty vectors path")
        vectors = Path(envelope["inputs"]["c_project"]) / directory
        # Without supplied vectors, testinfra would scaffold a sample test.
        if not any(path.is_file() for path in vectors.rglob("*.json")):
            raise ValueError(f"test_setup requires JSON test vectors in {vectors}")

        config.update(command="setup", vectors=str(vectors.absolute()))
        workdir = Path(
            envelope.get("framework", {}).get("workdir") or args.input.parent / "work"
        )
        workdir.mkdir(parents=True, exist_ok=True)
        forwarded = workdir / "testinfra_input.json"
        forwarded.write_text(json.dumps(envelope), encoding="utf-8")
        result = subprocess.run(
            [
                "uv",
                "run",
                "--directory",
                str(TESTINFRA),
                "testinfra-stage",
                "--input",
                str(forwarded.absolute()),
                "--output",
                str(args.output.absolute()),
            ],
        )
        if result.returncode == 0 and rustflags:
            output = json.loads(args.output.read_text(encoding="utf-8"))
            if output["status"] == "success":
                install_rustflags(Path(output["outputs"]["rust_project"]), rustflags)
        return result.returncode
    except (KeyError, OSError, TypeError, ValueError) as exc:
        failure = {
            "schema_version": 1,
            "stage_id": stage_id,
            "status": "failure",
            "error": str(exc),
        }
        args.output.write_text(json.dumps(failure), encoding="utf-8")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
