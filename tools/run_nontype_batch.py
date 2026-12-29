#!/usr/bin/env python3

"""Run the nontype testset pipeline in parallel, once per C project."""

import argparse
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = "configs/nontype_c2rust_crat_testset_crat.toml"


def run(project: Path) -> int:
    name = project.name if project.is_dir() else project.stem.removesuffix(".tar")
    command = ["uv", "run", "proctor", "run", "-c", CONFIG]
    command += ["--input-c", str(project), "--name", f"nontype-{name}", "--item", name]
    try:
        return subprocess.run(command, cwd=ROOT).returncode
    except OSError as exc:
        print(f"{project}: {exc}", file=sys.stderr)
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "paths", nargs="+", type=Path, help="C projects or tar archives"
    )
    paths = [path.resolve() for path in parser.parse_args().paths]
    for path in paths:
        if not (path.is_dir() or path.is_file()):
            parser.error(f"not a file or directory: {path}")

    with ThreadPoolExecutor(max_workers=os.cpu_count() or 1) as pool:
        results = list(pool.map(run, paths))
    return int(any(results))


if __name__ == "__main__":
    raise SystemExit(main())
