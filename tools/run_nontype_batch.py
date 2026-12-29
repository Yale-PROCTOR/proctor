#!/usr/bin/env python3

"""Run the nontype or baseline testset pipeline in parallel, once per C project."""

import argparse
import os
import subprocess
import sys
import tarfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent.parent
CONFIG = "configs/nontype_c2rust_crat_testset_crat.toml"
BASELINE_CONFIG = "configs/c2rust_crat_testset_crat.toml"


def run(project: Path, baseline: bool) -> int:
    name = project.name if project.is_dir() else project.stem.removesuffix(".tar")
    prefix, config = ("base", BASELINE_CONFIG) if baseline else ("nontype", CONFIG)
    command = ["uv", "run", "proctor", "run", "-c", config]
    command += ["--name", f"{prefix}-{name}", "--item", name]
    source = project
    try:
        with ExitStack() as stack:
            # Without nontype, test_setup needs the original vectors in a directory.
            if baseline and project.is_file():
                source = Path(stack.enter_context(TemporaryDirectory()))
                with tarfile.open(project) as archive:
                    archive.extractall(source, filter="data")
            if baseline and not (source / "CMakeLists.txt").is_file():
                roots = list(source.glob("*/CMakeLists.txt"))
                if len(roots) != 1:
                    raise ValueError("expected one CMake project")
                source = roots[0].parent
            command += ["--input-c", str(source)]
            return subprocess.run(command, cwd=ROOT).returncode
    except (OSError, tarfile.TarError, ValueError) as exc:
        print(f"{project}: {exc}", file=sys.stderr)
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--baseline",
        action="store_true",
        help="Skip nontype and name runs base-<project>",
    )
    parser.add_argument(
        "paths", nargs="+", type=Path, help="C projects or tar archives"
    )
    args = parser.parse_args()
    paths = [path.resolve() for path in args.paths]
    for path in paths:
        if not (path.is_dir() or path.is_file()):
            parser.error(f"not a file or directory: {path}")

    with ThreadPoolExecutor(max_workers=os.cpu_count() or 1) as pool:
        results = list(pool.map(lambda path: run(path, args.baseline), paths))
    return int(any(results))


if __name__ == "__main__":
    raise SystemExit(main())
