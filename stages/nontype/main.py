"""Restructure C code and publish the best validated candidate."""

from __future__ import annotations

import argparse
import difflib
import io
import json
import shutil
import tarfile
import tempfile
from pathlib import Path
from typing import Any

from agent import OpenCode
from analyze import describe
from sandbox import CLI, Sandbox

from proctor.contracts import OutputDestinations, StageInput, StageManifest, StageOutput

HERE = Path(__file__).resolve().parent
MANIFEST = StageManifest.load(HERE)
CHECKS = {
    name: ("stored_interior", "local_cursor")
    if name == "interior_pointers"
    else (name,)
    for name in MANIFEST.config_docs["families"]["default"]
}


def settings(values: dict[str, Any]) -> dict[str, Any]:
    defaults = {key: spec["default"] for key, spec in MANIFEST.config_docs.items()}
    if unknown := values.keys() - defaults.keys():
        raise ValueError(f"Unknown nontype settings {sorted(unknown)}")
    config = defaults | values
    families = config["families"]
    if (
        not isinstance(families, list)
        or not families
        or any(name not in defaults["families"] for name in families)
        or len(set(families)) != len(families)
    ):
        raise ValueError(
            f"families must be a nonempty list of distinct names from {defaults['families']}"
        )
    model = config["model"]
    if (
        not isinstance(model, str)
        or "/" not in model
        or not all(model.split("/"))
        or any(c.isspace() for c in model)
    ):
        raise ValueError("model must be a provider/model identifier")
    repairs = config["max_repair_attempts"]
    if type(repairs) is not int or repairs < 0:
        raise ValueError("max_repair_attempts must be a nonnegative integer")
    return config


def project_root(source: Path, work: Path) -> Path:
    if source.is_file():
        unpacked = work / "unpacked"
        with tarfile.open(source) as archive:
            archive.extractall(unpacked, filter="data")
        source = unpacked
    if (source / "CMakeLists.txt").is_file():
        return source
    roots = list(source.glob("*/CMakeLists.txt"))
    if len(roots) != 1:
        raise ValueError("Expected one CMake project")
    return roots[0].parent


def copy_project(source: Path, dest: Path, *, for_agent: bool = False) -> None:
    excluded = set()
    if for_agent:
        # Keep repository instructions and plugins out of the agent session.
        excluded.update(
            {
                ".opencode",
                ".claude",
                "AGENTS.md",
                "CLAUDE.md",
                "opencode.json",
                "opencode.jsonc",
            }
        )
    # Preserve nested resources verbatim, even when named like build outputs.
    root_only = {".git", "build", "CMakeFiles", "compile_commands.json"}
    shutil.copytree(
        source,
        dest,
        ignore=lambda root, names: (
            excluded | (root_only if Path(root) == source else set())
        ),
    )


def prepare_agent(source: Path, project: Path) -> None:
    copy_project(source, project, for_agent=True)
    permissions = {"*": "allow", "task": "deny", "external_directory": {"*": "deny"}}
    (project / "opencode.json").write_text(json.dumps({"permission": permissions}))


def sources(project: Path) -> dict[Path, str]:
    # Some executable drivers live under tests/. Only test_vectors is the oracle.
    result = {}
    for root, dirs, files in project.walk(on_error=raise_walk_error):
        dirs[:] = sorted(
            set(dirs) - {".git", ".opencode", "build", "CMakeFiles", "test_vectors"}
        )
        for name in files:
            path = root / name
            if path.suffix in {".c", ".h"}:
                if path.is_symlink() or not path.is_file():
                    raise ValueError(f"Expected a regular source file at {path}")
                result[path.relative_to(project)] = path.read_bytes().decode()
    return result


def raise_walk_error(exc: OSError) -> None:
    raise exc


def changes(before: dict[Path, str], after: dict[Path, str], log: Path) -> list[Path]:
    changed = sorted(
        p for p in before.keys() | after.keys() if before.get(p) != after.get(p)
    )
    with log.open("w", encoding="utf-8") as out:
        for path in changed:
            # Unified diffs count LF only. C sources can contain form feeds
            # between declarations and CRLF endings that must stay intact.
            for line in difflib.unified_diff(
                io.StringIO(before.get(path, "")).readlines(),
                io.StringIO(after.get(path, "")).readlines(),
                f"a/{path}" if path in before else "/dev/null",
                f"b/{path}" if path in after else "/dev/null",
            ):
                out.write(line)
                if not line.endswith("\n"):
                    out.write("\n\\ No newline at end of file\n")
    return changed


def materialize(
    source: Path, dest: Path, edited: dict[Path, str], changed: list[Path]
) -> None:
    copy_project(source, dest)
    for path in changed:
        if path in edited:
            (dest / path).parent.mkdir(parents=True, exist_ok=True)
            (dest / path).write_bytes(edited[path].encode())
        else:
            (dest / path).unlink()


def validate(
    project: Path,
    logs: Path,
    attempt: dict[str, Any],
    sandbox: Sandbox,
    families: list[str],
) -> tuple[list[dict], str | None]:
    result = sandbox.run(project, ["nontype", "validate"], capture_output=True)
    (logs / "validation.log").write_bytes(result.stderr)
    if result.returncode:
        raise RuntimeError(
            f"Independent C validation failed. See {logs.name}/validation.log\n"
            + result.stderr.decode(errors="replace")[-1200:]
        )

    data = json.loads(result.stdout)
    attempt["build_exit"] = data["build_exit"]
    if data["build_exit"]:
        return [], "C build failed.\n" + result.stderr.decode(errors="replace")[-12000:]

    findings = data["findings"]
    if not isinstance(findings, list) or any(
        f["family"] not in sandbox.checks for f in findings
    ):
        raise RuntimeError("Invalid analysis result")
    attempt["findings_count"] = len(findings)
    attempt["findings_by_family"] = {
        name: sum(f["family"] in CHECKS[name] for f in findings) for name in families
    }
    (logs / "findings.json").write_text(
        json.dumps({"findings": findings}, indent=2) + "\n"
    )

    report = data["tests"]
    (logs / "tests.json").write_text(json.dumps(report, indent=2) + "\n")
    attempt["test_exit"] = data["test_exit"]
    keys = (
        "tests_count",
        "successes_count",
        "failures_count",
        "errors_count",
        "skipped_count",
    )
    counts = {key: report[key] for key in keys}
    if any(type(n) is not int or n < 0 for n in counts.values()):
        raise RuntimeError(f"Invalid test counts. See {logs.name}/tests.json")
    attempt.update(counts)
    if report.get("status") in ("no_tests", "harness_error"):
        raise RuntimeError(f"Cannot validate the project. See {logs.name}/tests.json")
    if (
        data["test_exit"] == 0
        and report.get("passed") is True
        and report.get("status") == "ok"
        and not report.get("compiler_errors")
        and not report.get("execution_error")
        and counts["tests_count"] == counts["successes_count"] == sandbox.test_count
        and not any(
            counts[k] for k in ("failures_count", "errors_count", "skipped_count")
        )
    ):
        return findings, None
    return findings, "The supplied C suite did not pass.\n" + json.dumps(report)[:12000]


def instructions(
    families: list[str], findings: list[dict], failure: str | None, *, repair: bool
) -> tuple[str, list[str]]:
    if repair:
        intro = """Repair the same C project. The independent checks used a fresh
copy of your C sources and headers. Preserve behavior and cleanup. Fix the
reported errors and resolve all remaining findings, including any introduced
by the previous edit. Recheck with `nontype analyze` and `nontype test`.
Use only those commands and `nontype build` for validation. Do not run
debuggers or sanitizers, invoke compilers directly, or create custom test
harnesses."""
    else:
        intro = (HERE / "prompt.md").read_text().strip()
    sections = [intro]
    active = []
    if failure:
        sections.append(failure)
    for name in families:
        current = [f for f in findings if f["family"] in CHECKS[name]]
        if current:
            active.append(name)
            sections.append((HERE / f"{name}.md").read_text().strip())
            sections.append(describe(current))
    return "\n\n".join(sections) + "\n", active


def transform(
    request: StageInput,
    config: dict[str, Any],
    work: Path,
    logs: Path,
    agent: OpenCode,
    metrics: dict[str, Any],
) -> None:
    source = request.inputs.c_project
    output = request.outputs.c_project
    if source is None or output is None:
        raise ValueError("nontype requires a c_project input and output")
    if output.exists():
        raise ValueError(f"Output already exists at {output}")
    source = project_root(source, work)
    families = config["families"]
    checks = tuple(check for name in families for check in CHECKS[name])
    sandbox = Sandbox(work, source, checks, request.item or source.name)
    original = sources(source)
    baseline = logs / "baseline"
    baseline.mkdir()
    findings, failure = validate(
        source, baseline, metrics["baseline"], sandbox, families
    )
    if failure:
        raise RuntimeError(f"Original C project failed validation. {failure}")

    best = original
    selected = "baseline"
    remaining = len(findings)
    if findings:
        prepare_agent(source, agent.project)
        for index in range(config["max_repair_attempts"] + 1):
            folder = logs / f"attempt-{index}"
            folder.mkdir()
            attempt: dict[str, Any] = {
                "attempt": index,
                "purpose": "repair" if index else "transform",
            }
            metrics["attempts"].append(attempt)
            prompt, active = instructions(families, findings, failure, repair=index > 0)
            attempt["prompt_families"] = active
            try:
                agent.run(prompt, active, folder, sandbox)
            finally:
                edited = sources(agent.project)
                changed = changes(original, edited, folder / "source.diff")
                attempt["changed_files"] = [str(p) for p in changed]

            candidate = work / folder.name
            materialize(source, candidate, edited, changed)
            findings, failure = validate(candidate, folder, attempt, sandbox, families)
            if failure is None and len(findings) < remaining:
                best = edited
                remaining = len(findings)
                selected = folder.name
                if not remaining:
                    break

    changed = changes(original, best, logs / "selected.diff")
    materialize(source, output, best, changed)
    metrics.update(
        selected_candidate=selected,
        findings_count=remaining,
        outcome="partial" if remaining else "transformed" if changed else "no_target",
    )


def run_stage(request: StageInput) -> StageOutput:
    workdir = request.framework.workdir
    artifacts = request.outputs.artifacts_dir
    if workdir is None or artifacts is None:
        raise ValueError("nontype requires a workdir and artifacts_dir")
    config = settings(request.config)
    workdir.mkdir(parents=True, exist_ok=True)
    artifacts.mkdir(parents=True, exist_ok=True)
    metrics: dict[str, Any] = {"outcome": "failed", "baseline": {}, "attempts": []}
    error = None
    with tempfile.TemporaryDirectory(dir=workdir) as directory:
        work = Path(directory)
        agent = OpenCode(request, config["model"], work / "project")
        try:
            transform(request, config, work, artifacts, agent, metrics)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
    metrics["repair_attempts"] = max(0, len(metrics["attempts"]) - 1)
    return StageOutput(
        status="failure" if error else "success",
        stage_id=request.stage_id,
        stage_version=MANIFEST.version,
        outputs=OutputDestinations(artifacts_dir=artifacts)
        if error
        else request.outputs,
        config_used=config,
        models=(agent.model,) if agent.prompts else (),
        prompts=tuple(agent.prompts),
        usage=agent.summary(),
        metrics=metrics,
        logs=tuple(
            str(p.relative_to(artifacts))
            for p in sorted(artifacts.rglob("*"))
            if p.is_file()
        ),
        metadata={"agent": CLI, "families": config["families"]},
        error=error,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    stage_id = MANIFEST.id
    try:
        request = StageInput.read(args.input)
        stage_id = request.stage_id
        output = run_stage(request)
    except Exception as exc:
        output = StageOutput(
            status="failure",
            stage_id=stage_id,
            stage_version=MANIFEST.version,
            error=f"{type(exc).__name__}: {exc}",
        )
    output.write(args.output)
    return 0 if output.status == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
