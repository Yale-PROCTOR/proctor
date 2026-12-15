"""Run testinfra setup with the vectors supplied by this C project."""

import argparse
import json
import os
from pathlib import Path

TESTINFRA = Path(__file__).resolve().parent.parent / "test-infrastructure"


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
        os.execvp(
            "uv",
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
