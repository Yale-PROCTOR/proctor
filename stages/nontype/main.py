"""Recover selected abstractions in one private session and validate the edit."""

from __future__ import annotations

import argparse
import difflib
import json
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Any

from agent import OpenCode
from sandbox import CLI, PROJECT, REFERENCE, TESTINFRA, Sandbox

from proctor.contracts import OutputDestinations, StageInput, StageManifest, StageOutput

HERE = Path(__file__).resolve().parent
MANIFEST = StageManifest.load(HERE)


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


def copy_project(source: Path, dest: Path, *, for_agent: bool = False) -> None:
    # Keep repository instructions and plugins out of the experiment, even
    # if the supplied project is itself an OpenCode workspace.
    excluded = (
        {
            ".opencode",
            ".claude",
            "AGENTS.md",
            "CLAUDE.md",
            "opencode.json",
            "opencode.jsonc",
        }
        if for_agent
        else set()
    )
    shutil.copytree(
        source,
        dest,
        ignore=lambda root, names: (
            excluded | ({".git", "target"} if Path(root) == source else set())
        ),
    )


def prepare_agent(
    source: Path, c_project: Path | None, project: Path, families: list[str]
) -> str:
    copy_project(source, project, for_agent=True)
    external = {"*": "deny"}
    sections = [(HERE / f"{name}.md").read_text(encoding="utf-8") for name in families]
    prompt = (
        (HERE / "prompt.md")
        .read_text(encoding="utf-8")
        .format(sections="\n".join(sections))
    )
    if c_project is not None:
        reference = project.parent / "c-reference"
        if c_project.is_dir():
            copy_project(c_project, reference)
        else:
            with tarfile.open(c_project) as archive:
                archive.extractall(reference, filter="data")
        prompt += f"\nRead-only C source reference at {REFERENCE}.\n"
        external[REFERENCE] = external[f"{REFERENCE}/**"] = "allow"
    permissions = {"*": "allow", "task": "deny", "external_directory": external}
    (project / "opencode.json").write_text(
        json.dumps({"permission": permissions}), encoding="utf-8"
    )
    return prompt


def sources(project: Path) -> dict[Path, str]:
    # The executable's own drivers (including src/test.rs) are implementation.
    # Keep the supplied external oracle and all pipeline metadata out of edits.
    result = {}
    for root, dirs, files in project.walk():
        if root == project:
            dirs[:] = sorted(
                set(dirs)
                - {".git", ".scripts", ".opencode", "target", "test_vectors", "tests"}
            )
        for name in files:
            if name.endswith(".rs") or name in {"Cargo.toml", "Cargo.lock"}:
                path = root / name
                if path.is_symlink() or not path.is_file():
                    raise ValueError(f"Expected a regular source file at {path}")
                result[path.relative_to(project)] = path.read_bytes().decode()
    return result


def changes(before: dict[Path, str], after: dict[Path, str], log: Path) -> list[Path]:
    changed = sorted(
        p for p in before.keys() | after.keys() if before.get(p) != after.get(p)
    )
    # Cargo may refresh the lockfile during inspection of an unchanged project.
    if all(p.name == "Cargo.lock" for p in changed):
        changed = []
    with log.open("w", encoding="utf-8") as out:
        for path in changed:
            for line in difflib.unified_diff(
                before.get(path, "").splitlines(keepends=True),
                after.get(path, "").splitlines(keepends=True),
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


def check_restricted_types(
    project: Path, logs: Path, attempt: dict[str, Any], sandbox: Sandbox
) -> str | None:
    result = sandbox.run(
        project, ["crat-finder", "restricted-types", PROJECT], capture_output=True
    )
    (logs / "restricted-types.json").write_bytes(result.stdout)
    (logs / "restricted-types.stderr").write_bytes(result.stderr)
    attempt["restricted_types_exit"] = result.returncode
    if result.returncode:
        raise RuntimeError(
            f"Restricted type checker failed. See {logs.name}/restricted-types.stderr"
        )
    try:
        findings = json.loads(result.stdout)
        if not isinstance(findings, list):
            raise ValueError("expected a list")
        locations = [
            f"{hit['file']}:{hit['line']}:{hit['col']}: {hit['type']}"
            for hit in findings
        ]
    except (ValueError, TypeError, KeyError) as exc:
        raise RuntimeError(
            f"Invalid checker result. See {logs.name}/restricted-types.json"
        ) from exc
    attempt["restricted_types_count"] = len(locations)
    if locations:
        return (
            "The project uses restricted types. Remove all uses of NonNull and "
            "MaybeUninit. Prefer ordinary ownership, initialized storage and Option "
            "where appropriate.\n" + "\n".join(locations)[:12000]
        )
    return None


def validate(
    project: Path, logs: Path, attempt: dict[str, Any], sandbox: Sandbox
) -> str | None:
    build_log = logs / "build.log"
    with build_log.open("wb") as out:
        build = sandbox.run(
            project, ["cargo", "build"], stdout=out, stderr=subprocess.STDOUT
        )
    attempt["build_exit"] = build.returncode
    if build.returncode:
        return "Cargo build failed.\n" + build_log.read_text(errors="replace")[-12000:]
    if failure := check_restricted_types(project, logs, attempt, sandbox):
        return failure

    suite = sandbox.run(
        project,
        [
            "uv",
            "run",
            "--directory",
            str(TESTINFRA),
            "testinfra",
            "run",
            "--project-dir",
            PROJECT,
            "--json",
        ],
        capture_output=True,
    )
    (logs / "tests.json").write_bytes(suite.stdout)
    (logs / "tests.stderr").write_bytes(suite.stderr)
    attempt["test_exit"] = suite.returncode
    try:
        report = json.loads(suite.stdout)
        keys = (
            "tests_count",
            "successes_count",
            "failures_count",
            "errors_count",
            "skipped_count",
        )
        counts = {key: report[key] for key in keys}
        if any(type(n) is not int or n < 0 for n in counts.values()):
            raise ValueError("invalid test counts")
    except (KeyError, ValueError, TypeError) as exc:
        raise RuntimeError(
            f"Invalid testinfra result. See {logs.name}/tests.stderr"
        ) from exc
    attempt.update(counts)
    if (
        suite.returncode == 0
        and report.get("passed") is True
        and report.get("status") == "ok"
        and not report.get("compiler_errors")
        and not report.get("execution_error")
        and counts["tests_count"] == counts["successes_count"] > 0
        and not any(
            counts[key] for key in ("failures_count", "errors_count", "skipped_count")
        )
    ):
        return None
    if report.get("status") in ("no_tests", "harness_error"):
        raise RuntimeError(f"Cannot validate the project. See {logs.name}/tests.json")
    return (
        "The supplied suite did not pass.\n"
        + suite.stdout.decode(errors="replace")[:12000]
    )


def transform(
    request: StageInput,
    config: dict[str, Any],
    work: Path,
    logs: Path,
    agent: OpenCode,
    attempts: list[dict[str, Any]],
) -> str:
    source = request.inputs.rust_project
    output = request.outputs.rust_project
    if source is None or output is None:
        raise ValueError("nontype requires a rust_project input and output")
    if output.exists():
        raise ValueError(f"Output already exists at {output}")
    if not (source / "testinfra.toml").is_file():
        raise ValueError("Missing testinfra.toml. Run test_setup before nontype.")
    original = sources(source)
    prompt = prepare_agent(
        source, request.inputs.c_project, agent.project, config["families"]
    )
    sandbox = Sandbox(work, source)
    for index in range(config["max_repair_attempts"] + 1):
        folder = logs / f"attempt-{index}"
        folder.mkdir()
        attempt: dict[str, Any] = {
            "attempt": index,
            "purpose": "repair" if index else "transform",
        }
        attempts.append(attempt)
        try:
            reply = agent.run(prompt, folder, sandbox)
        finally:
            edited = sources(agent.project)
            changed = changes(original, edited, folder / "source.diff")
            attempt["changed_files"] = [str(p) for p in changed]
        if not changed and (index or not reply.startswith("NO_TARGET")):
            raise RuntimeError(
                "Agent returned without a transformation or a no-target result"
            )
        candidate = work / f"candidate-{index}"
        materialize(source, candidate, edited, changed)
        failure = validate(candidate, folder, attempt, sandbox)
        if failure is None:
            lock = Path("Cargo.lock")
            if (candidate / lock).is_symlink():
                raise ValueError("Validation produced a symlink for Cargo.lock")
            if changed and (candidate / lock).is_file():
                resolved = (candidate / lock).read_bytes().decode()
                if edited.get(lock) != resolved:
                    edited[lock] = resolved
                    changed = changes(original, edited, folder / "source.diff")
                    attempt["changed_files"] = [str(p) for p in changed]
            materialize(source, output, edited, changed)
            return "transformed" if changed else "no_target"
        if not changed or index == config["max_repair_attempts"]:
            raise RuntimeError(
                f"{failure.splitlines()[0]} See {folder.name} for diagnostics"
            )
        prompt = f"""Repair your edit in the same Rust project.
Keep the requested transformations and original behavior. Edit only the
working Rust project. Preserve the supplied tests, fixtures and runner. The independent
check used a disposable copy of your sources. Correct the issue in your
working files. The stage will build, check for restricted types and test
a fresh copy again.

{failure}
"""
    raise AssertionError("missing validation attempt")


def run_stage(request: StageInput) -> StageOutput:
    workdir = request.framework.workdir
    artifacts = request.outputs.artifacts_dir
    if workdir is None or artifacts is None:
        raise ValueError("nontype requires a workdir and artifacts_dir")
    config = settings(request.config)
    workdir.mkdir(parents=True, exist_ok=True)
    artifacts.mkdir(parents=True, exist_ok=True)
    attempts: list[dict[str, Any]] = []
    outcome = "failed"
    error = None
    with tempfile.TemporaryDirectory(dir=workdir) as directory:
        work = Path(directory)
        agent = OpenCode(request, config["model"], work / "project", config["families"])
        try:
            outcome = transform(request, config, work, artifacts, agent, attempts)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
    return StageOutput(
        status="failure" if error else "success",
        stage_id=request.stage_id,
        stage_version=MANIFEST.version,
        outputs=OutputDestinations(artifacts_dir=artifacts)
        if error
        else request.outputs,
        config_used=config,
        models=(agent.model,),
        prompts=tuple(agent.prompts),
        usage=agent.summary(),
        metrics={
            "outcome": outcome,
            "repair_attempts": max(0, len(attempts) - 1),
            "attempts": attempts,
        },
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
