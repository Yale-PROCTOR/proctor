#!/usr/bin/env python3
"""Build, analyze and test the C project inside the private workspace."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

from analysis import AnalysisError, analyze
from analyze import describe

PROJECT = Path("/project")
BUILD = Path("/tmp/nontype-build")
API = BUILD / ".cmake/api/v1"


def configure() -> int:
    query = API / "query"
    query.mkdir(parents=True, exist_ok=True)
    (query / "codemodel-v2").touch()
    command = [
        "cmake",
        "-S",
        str(PROJECT),
        "-B",
        str(BUILD),
        "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON",
    ]
    if (PROJECT / "CMakePresets.json").is_file():
        command += ["--preset", "test"]
    return subprocess.run(command, stdout=sys.stderr).returncode


def executables() -> dict[str, Path]:
    reply = API / "reply"
    index = json.loads(next(reply.glob("index-*.json")).read_bytes())
    model = json.loads(
        (reply / index["reply"]["codemodel-v2"]["jsonFile"]).read_bytes()
    )
    binaries = {}
    for ref in model["configurations"][0]["targets"]:
        target = json.loads((reply / ref["jsonFile"]).read_bytes())
        if target["type"] == "EXECUTABLE":
            binaries[target["name"]] = BUILD / target["artifacts"][0]["path"]
    if not binaries:
        raise ValueError("CMake did not produce any executable targets")
    return binaries


def test_command(suite: Path) -> list[str]:
    (suite / "test_vectors").symlink_to(PROJECT / "test_vectors")
    binaries = executables()
    if len(binaries) == 1:
        override = next(iter(binaries.values()))
    else:
        # Cando2 selects by the vector's binary field, defaulting to the
        # primary CMake target when the vector doesn't specify a name.
        item = os.environ["NONTYPE_ITEM"]
        names = [
            n
            for n in binaries
            if re.search(rf"\b{re.escape(n)}\b", item) or f"_{n}_" in f"_{item}_"
        ]
        primary = max(names, key=len) if names else next(iter(binaries))
        others = sorted(binaries.keys() - {primary})
        (suite / "proctor.toml").write_text(
            'target_kind = "executable"\n'
            f"target_name = {json.dumps(primary)}\n"
            f"additional_executables = {json.dumps(others)}\n"
        )
        override = suite / "bin"
        override.mkdir()
        for name, binary in binaries.items():
            (override / name).symlink_to(binary)

    runner = Path(os.environ["PROCTOR_TESTINFRA_ROOT"]) / ".venv/bin/testinfra"
    return [
        str(runner),
        "run",
        "cando2",
        "--project-dir",
        str(suite),
        "--target-kind",
        "bin",
        "--bin-override",
        str(override),
        "--json",
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("analyze", "build", "test", "validate"))
    action = parser.parse_args().action
    checks = tuple(os.environ["NONTYPE_CHECKS"].split(","))
    status = configure()
    if not status and action != "analyze":
        status = subprocess.run(
            ["cmake", "--build", str(BUILD), "--parallel", "4"], stdout=sys.stderr
        ).returncode
    if status and action == "validate":
        print(json.dumps({"build_exit": status}))
        return 0
    if status or action == "build":
        return status

    with tempfile.TemporaryDirectory() as directory:
        if action == "test":
            return subprocess.run(test_command(Path(directory))).returncode
        # Reuse this build's database for one parse across all enabled checks.
        findings = analyze(PROJECT, BUILD / "compile_commands.json", families=checks)
        records = [asdict(f) for f in findings]
        if action == "analyze":
            print(describe(records))
            return 0

        suite = subprocess.run(test_command(Path(directory)), stdout=subprocess.PIPE)
        print(
            json.dumps(
                {
                    "build_exit": 0,
                    "findings": records,
                    "test_exit": suite.returncode,
                    "tests": json.loads(suite.stdout),
                }
            )
        )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AnalysisError as exc:
        sys.exit(f"Analysis failed: {exc}")
