#!/usr/bin/env python3
"""Apply fixed Crat commands, accepting only projects that build."""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG
from typing import Any

from proctor.contracts import ProjectManifest, StageInput, StageOutput
from proctor.contracts.stage_io import (
    ModelInfo,
    OutputDestinations,
    PromptUse,
    UsageSummary,
)
from proctor.crat import MAX_ANDERSEN_SOURCE_BYTES

STAGE_ID = "crat_repair"
STAGE_VERSION = "0.1.0"
STAGE_DIR = Path(__file__).resolve().parent
PASS_PLAN = (
    ("expand", ()),
    ("extern", ("--extern-ignore-return-type", "--extern-ignore-param-type")),
    ("preprocess", ()),
    ("outparam", ("--outparam-simplify",)),
    ("punning", ()),
    ("enum", ()),
    ("pointer-struct-arrays", ()),
    ("pointer-struct-param-fields", ()),
    ("pointer-epoch-split", ()),
    ("pointer-array-local-provenance", ()),
    ("pointer", ("--pointer-skip-preprocessing",)),
    ("io", ("--io-assume-to-str-ok",)),
    ("libc", ()),
    ("static", ()),
    ("simpl", ()),
    ("interface", ()),
    (
        "unsafe",
        (
            "--unsafe-remove-unused",
            "--unsafe-remove-no-mangle",
            "--unsafe-replace-pub",
            "--unsafe-remove-extern-c",
        ),
    ),
    ("unexpand", ("--unexpand-use-print",)),
    ("split", ()),
    ("bin", ()),
)
ANDERSEN_DEPENDENT_PASSES = {
    "outparam",
    "punning",
    "pointer-struct-arrays",
    "pointer-struct-param-fields",
    "pointer-array-local-provenance",
}
DEFAULTS = {
    "enable_interface": False,
    "skip_andersen_for_large_projects": False,
    "agent": "opencode",
    "model": None,
    "max_repair_attempts": 3,
    "max_validation_repairs": 3,
    "crat_timeout_s": 600,
    "build_timeout_s": 600,
    "agent_timeout_s": 900,
    "validation_timeout_s": 600,
    "crat_dir": "../crat",
    "testinfra_dir": "../test-infrastructure",
}


class StageFailure(RuntimeError):
    pass


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    @property
    def diagnostics(self) -> str:
        return f"stdout:\n{self.stdout}\nstderr:\n{self.stderr}"


@contextmanager
def reap_workers() -> Iterator[Callable[[], None]]:
    # testinfra starts Cargo and vector workers in separate process groups.
    libc = ctypes.CDLL(None) if sys.platform.startswith("linux") else None
    previous = ctypes.c_int()
    adopting = (
        libc is not None
        and libc.prctl(37, ctypes.byref(previous), 0, 0, 0) == 0
        and libc.prctl(36, 1, 0, 0, 0) == 0
    )

    def children() -> set[int]:
        result: set[int] = set()
        for task in Path("/proc/self/task").iterdir():
            with suppress(FileNotFoundError):
                result.update(
                    int(pid) for pid in (task / "children").read_text().split()
                )
        return result

    before = children() if adopting else set()

    def reap() -> None:
        if adopting:
            while adopted := children() - before:
                for pid in adopted:
                    with suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)
                for pid in adopted:
                    with suppress(ChildProcessError):
                        os.waitpid(pid, 0)

    try:
        yield reap
    finally:
        if adopting:
            try:
                reap()
            finally:
                libc.prctl(36, previous.value, 0, 0, 0)


def run_command(
    command: list[str], *, cwd: Path, env: dict[str, str], timeout_s: float, log: Path
) -> CommandResult:
    with reap_workers() as reap, log.open("a", encoding="utf-8") as stream:
        stream.write(f"$ {shlex.join(command)}\n")
        stream.flush()
        with subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        ) as process:

            def kill_group() -> None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                reap()

            def cancel(signum: int, _frame: Any) -> None:
                kill_group()
                raise SystemExit(128 + signum)

            previous_handlers = {
                signum: signal.signal(signum, cancel)
                for signum in (signal.SIGTERM, signal.SIGINT)
            }
            timed_out = False
            try:
                try:
                    stdout, stderr = process.communicate(timeout=timeout_s)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    kill_group()
                    stdout, stderr = process.communicate()
            finally:
                for signum, handler in previous_handlers.items():
                    signal.signal(signum, handler)
            stream.write(stdout)
            stream.write(stderr)
            if timed_out:
                stream.write(f"\nTimed out after {timeout_s}s\n")
        return CommandResult(process.returncode, stdout, stderr, timed_out)


def require_success(result: CommandResult, operation: str) -> None:
    if result.returncode or result.timed_out:
        raise StageFailure(f"{operation} failed: {result.diagnostics}")


def resolve_config(raw: dict[str, Any]) -> dict[str, Any]:
    unknown = raw.keys() - DEFAULTS.keys()
    if unknown:
        raise StageFailure(
            f"unknown crat-repair configuration: {', '.join(sorted(unknown))}"
        )
    config = {**DEFAULTS, **raw}
    for name in ("enable_interface", "skip_andersen_for_large_projects"):
        if not isinstance(config[name], bool):
            raise StageFailure(f"{name} must be a boolean")
    attempts = config["max_repair_attempts"]
    if type(attempts) is not int or attempts < 1:
        raise StageFailure("max_repair_attempts must be a positive integer")
    attempts = config["max_validation_repairs"]
    if type(attempts) is not int or attempts < 0:
        raise StageFailure("max_validation_repairs must be a nonnegative integer")
    for name in (
        "crat_timeout_s",
        "build_timeout_s",
        "agent_timeout_s",
        "validation_timeout_s",
    ):
        value = config[name]
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise StageFailure(f"{name} must be a finite positive number")
    for name in ("agent", "crat_dir", "testinfra_dir", "model"):
        value = config[name]
        if name == "model" and value is None:
            continue
        if not isinstance(value, str) or not value.strip():
            raise StageFailure(f"{name} must be a nonempty string")
    for name in ("crat_dir", "testinfra_dir"):
        config[name] = str((STAGE_DIR / config[name]).resolve())
    return config


def library_source_size(project: Path) -> int | None:
    try:
        cargo = tomllib.loads((project / "Cargo.toml").read_text(encoding="utf-8"))
        lib = cargo.get("lib")
        path = lib.get("path") if isinstance(lib, dict) else None
        if not isinstance(path, str) or not path:
            return None
        source = (project / path).stat()
        return source.st_size if S_ISREG(source.st_mode) else None
    except (OSError, tomllib.TOMLDecodeError):
        return None


def cargo_environment(target: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["CARGO_TARGET_DIR"] = str(target)
    env["CARGO_BUILD_BUILD_DIR"] = str(target)
    if "CARGO_ENCODED_RUSTFLAGS" in env:
        flags = env["CARGO_ENCODED_RUSTFLAGS"]
        env["CARGO_ENCODED_RUSTFLAGS"] = (
            f"{flags}\x1f-Awarnings" if flags else "-Awarnings"
        )
    else:
        key = "RUSTFLAGS" if "RUSTFLAGS" in env else "CARGO_BUILD_RUSTFLAGS"
        env[key] = f"{env.get(key, '')} -Awarnings".strip()
    return env


def build_crat(config: dict[str, Any], log: Path) -> tuple[Path, dict[str, str]]:
    root = Path(config["crat_dir"])
    env = os.environ.copy()
    timeout = config["build_timeout_s"]
    host = run_command(
        ["rustc", "--print", "host-tuple"],
        cwd=root,
        env=env,
        timeout_s=timeout,
        log=log,
    )
    require_success(host, "rustc host discovery")
    sysroot = run_command(
        ["rustc", "--print", "sysroot"], cwd=root, env=env, timeout_s=timeout, log=log
    )
    require_success(sysroot, "rustc sysroot discovery")
    for directory, command, target in (
        (
            root / "deps_crate",
            ["cargo", "build", "--target", host.stdout.strip()],
            root / "deps_crate" / "target",
        ),
        (
            root,
            [
                "cargo",
                "build",
                "--release",
                "--bin",
                "crat",
                "--target",
                host.stdout.strip(),
            ],
            root / "target",
        ),
    ):
        build_env = {
            **env,
            "CARGO_TARGET_DIR": str(target),
            "CARGO_BUILD_BUILD_DIR": str(target),
        }
        result = run_command(
            command, cwd=directory, env=build_env, timeout_s=timeout, log=log
        )
        require_success(result, "Crat tool build")
    binary = root / "target" / host.stdout.strip() / "release" / "crat"
    if not binary.is_file():
        raise StageFailure(f"Crat build produced no binary at {binary}")
    env["DIR"] = str(root)
    env["SYSROOT"] = sysroot.stdout.strip()
    libraries = [str(Path(env["SYSROOT"]) / "lib")]
    z3 = Path(env.get("PROCTOR_CACHE_DIR", Path.home() / ".cache/proctor")) / "z3/bin"
    if z3.is_dir():
        libraries.append(str(z3))
    if env.get("LD_LIBRARY_PATH"):
        libraries.append(env["LD_LIBRARY_PATH"])
    env["LD_LIBRARY_PATH"] = ":".join(libraries)
    return binary, env


def copy_project(source: Path, destination: Path) -> None:
    def ignore(directory: str, names: list[str]) -> set[str]:
        root = Path(directory)
        return {
            name
            for name in names
            if (
                name == "target"
                and root == source
                and (source / "Cargo.toml").is_file()
            )
            or (
                (root / name).is_symlink()
                and (root / name).resolve() in (root, *root.parents)
            )
        }

    shutil.copytree(
        source,
        destination,
        ignore=ignore,
    )


def oracle_paths(source: Path) -> tuple[list[Path], Path | None, str | None]:
    if not (source / "testinfra.toml").is_file():
        return [], None, None
    paths = list(
        map(
            Path,
            (
                "testinfra.toml",
                "tests",
                "test_vectors",
                "runner",
                ".scripts",
                ".config/nextest.toml",
            ),
        )
    )
    try:
        manifest = tomllib.loads((source / "testinfra.toml").read_text())
        runner = manifest.get("runner") or manifest.get("cando2", {}).get("runner")
        if not runner:
            return paths, None, None
        declared = Path(os.path.abspath(source / runner))
        relative = declared.relative_to(source)
        declared.resolve().relative_to(source)
        if not relative.parts:
            raise ValueError("runner must be inside the project")
        if not declared.is_dir() or not (declared / "Cargo.toml").is_file():
            raise ValueError("runner must be an existing Cargo project directory")
        if not any(relative == p or p in relative.parents for p in paths):
            paths.append(relative)
        return paths, relative, None
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        return paths, None, str(exc)


def restore_paths(source: Path, project: Path, paths: list[Path]) -> None:
    def remove(path: Path) -> None:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)

    for relative in paths:
        for parent in reversed(relative.parents):
            target = project / parent
            if target.is_symlink() or (target.exists() and not target.is_dir()):
                remove(target)
                target.mkdir()
        target, original = project / relative, source / relative
        remove(target)
        if original.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            if original.is_dir():
                copy_project(original, target)
            else:
                shutil.copy2(original, target)


def evaluate_tests(payload: Any) -> tuple[str, str]:
    if not isinstance(payload, dict):
        return "no_executable_tests", "invalid_runner_output"
    counts = ("successes_count", "failures_count", "errors_count", "skipped_count")
    if (
        any(
            type(payload.get(name)) is not int or payload[name] < 0
            for name in ("tests_count", *counts)
        )
        or sum(payload[name] for name in counts) != payload["tests_count"]
    ):
        return "no_executable_tests", "invalid_runner_output"
    if payload.get("compiler_errors") or payload.get("status") == "build_failed":
        return "no_executable_tests", "test_build_failed"
    if payload.get("execution_error") or payload.get("status") == "harness_error":
        return "no_executable_tests", "test_execution_failed"
    if not sum(payload[name] for name in counts[:3]):
        return "no_executable_tests", "no_tests_executed"
    verifications = payload.get("verifications", [])
    if not isinstance(verifications, list):
        return "no_executable_tests", "invalid_runner_output"
    verified = [
        evaluate_tests(v.get("result") if isinstance(v, dict) else None)
        for v in verifications
    ]
    for outcome in verified:
        if outcome[0] == "no_executable_tests":
            return outcome
    if payload.get("status") == "failed" and payload.get("passed") is False:
        return "validation_failed", "tests_failed"
    if (
        payload.get("status") == "ok"
        and payload.get("passed") is True
        and payload["failures_count"] == payload["errors_count"] == 0
        and all(outcome[0] == "validation_succeeded" for outcome in verified)
    ):
        return "validation_succeeded", "all_tests_passed"
    return "no_executable_tests", "invalid_runner_output"


def validate_final_project(
    project: Path,
    *,
    config: dict[str, Any],
    work: Path,
    artifacts: Path,
    env: dict[str, str],
    paths: list[Path],
    runner: Path | None,
    oracle_error: str | None,
    target_args: tuple[str, ...],
    repair: Callable[[Path, str, Path, float], dict[str, Any]],
    deadline: float | None,
) -> tuple[Path, dict[str, Any]]:
    report: dict[str, Any] = {
        "status": "no_manifest",
        "reason": "testinfra_manifest_missing",
        "validation_runs": 0,
        "repair_attempts": 0,
        "repair_limit": config["max_validation_repairs"],
        "attempts": [],
    }
    if not paths:
        return project, report
    if oracle_error:
        report.update(
            status="no_executable_tests", reason="invalid_manifest", error=oracle_error
        )
        return project, report
    scratch = work / "test-validation"
    try:
        scratch.mkdir()
    except OSError as exc:
        report.update(
            status="no_executable_tests", reason="workspace_unavailable", error=str(exc)
        )
        return project, report
    log = artifacts / "commands.log"

    def timeout(limit: float) -> float:
        remaining = (
            limit if deadline is None else min(limit, deadline - time.monotonic())
        )
        if remaining <= 0:
            raise TimeoutError("stage time budget exhausted during test validation")
        return remaining

    def test(repaired: dict[str, Any] | None = None) -> None:
        index = report["validation_runs"]
        attempt: dict[str, Any] = {"repair": repaired}
        try:
            timeout(config["validation_timeout_s"])
            tested = scratch / f"validation-{index}"
            copy_project(project, tested)
            command = [
                "uv",
                "run",
                "--directory",
                config["testinfra_dir"],
                "testinfra",
                "run",
                "--project-dir",
                str(tested),
                "--json",
                "--no-auto-complete",
                "--build-timeout",
                str(config["build_timeout_s"]),
            ]
            if runner is not None:
                command += ["--runner", str(tested / runner)]
            result = run_command(
                command,
                cwd=tested,
                env=env,
                timeout_s=timeout(config["validation_timeout_s"]),
                log=log,
            )
            attempt.update(returncode=result.returncode, timed_out=result.timed_out)
            payload = json.loads(result.stdout)
            status, reason = evaluate_tests(payload)
            if (
                result.timed_out
                or result.returncode not in (0, 1)
                or (result.returncode and status == "validation_succeeded")
            ):
                status, reason = "no_executable_tests", "runner_failed"
            attempt.update(
                status=status, reason=reason, results=payload, stderr=result.stderr
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            attempt.update(
                status="no_executable_tests", reason="runner_error", error=str(exc)
            )
        report.update(status=attempt["status"], reason=attempt["reason"])
        report["validation_runs"] += 1
        report["attempts"].append(attempt)

    test()
    for index in range(1, config["max_validation_repairs"] + 1):
        if report["status"] != "validation_failed":
            break
        try:
            timeout(config["agent_timeout_s"])
            candidate = scratch / f"repair-{index}"
            copy_project(project, candidate)
            agent_timeout = timeout(config["agent_timeout_s"])
        except TimeoutError:
            report["reason"] = "stage_time_budget_exhausted"
            break
        except OSError as exc:
            report.update(reason="repair_workspace_unavailable", error=str(exc))
            break
        prompt = f"""Repair failing tests in this Rust project after all Crat passes.
Preserve the transformations, existing interfaces, and observable behavior.
Only edit implementation files and necessary Cargo build configuration.
Do not edit tests, test vectors, expected outputs, runners, config.toml, testinfra.toml,
proctor.toml, Crat, pipeline tools, or input projects. Do not weaken or bypass tests,
replace implementations with stubs, disable code, or undo the passes.
Verify with `cargo build --quiet`. The stage independently rebuilds the project and
runs the original test suite after this invocation. Do not complete expected outputs.
This is final test repair {index} of {config["max_validation_repairs"]}.

Latest independent validation and build diagnostics:
{json.dumps(report["attempts"][-1], indent=2)}
"""
        report["repair_attempts"] = index
        repaired: dict[str, Any] = {}
        try:
            agent_result = repair(
                candidate, prompt, artifacts / f"test-repair-{index}", agent_timeout
            )
            repaired["agent"] = agent_result
        except Exception as exc:
            repaired["agent_error"] = f"{type(exc).__name__}: {exc}"
        try:
            restore_paths(
                project, candidate, [*paths, Path("config.toml"), Path("proctor.toml")]
            )
            for args in ((), target_args):
                result = run_command(
                    ["cargo", "build", "--quiet", *args],
                    cwd=candidate,
                    env=env,
                    timeout_s=timeout(config["build_timeout_s"]),
                    log=log,
                )
                repaired.update(
                    build_returncode=result.returncode,
                    build_diagnostics=result.diagnostics,
                )
                if result.returncode or result.timed_out:
                    break
            repaired["rolled_back"] = bool(result.returncode or result.timed_out)
        except Exception as exc:
            repaired.update(
                rolled_back=True, build_error=f"{type(exc).__name__}: {exc}"
            )
        if not repaired["rolled_back"]:
            project = candidate
        test(repaired)
    else:
        if report["status"] == "validation_failed":
            report["reason"] = "repair_limit_reached"
    return project, report


def repair_prompt(plugin: str, result: CommandResult) -> str:
    return (
        f"The Crat pass `{plugin}` left this Rust project failing to compile.\n"
        "You can read and edit the full current project in your working directory.\n"
        "Make only the minimal edits needed to fix the compiler errors. Preserve "
        "the transformation, existing interfaces, and observable behavior. Do not "
        "replace implementations with stubs, disable code, or undo the pass. "
        "Do not edit config.toml or change build settings to bypass compilation.\n"
        "Verify with `cargo build --quiet`; the environment already suppresses "
        "warnings and selects the private Cargo cache.\n\n"
        f"Compiler diagnostics:\n{result.diagnostics}\n"
    )


def run_agent(
    config: dict[str, Any],
    project: Path,
    prompt: str,
    directory: Path,
    env: dict[str, str],
) -> dict[str, Any]:
    request = directory / "request.json"
    result_path = directory / "agent.json"
    directory.mkdir()
    request.write_text(
        json.dumps(
            {
                "agent": config["agent"],
                "model": config["model"],
                "workspace": str(project),
                "prompt": prompt,
                "timeout_s": config["agent_timeout_s"],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    generated_config = config["agent"] == "opencode" and not any(
        (project / name).exists() for name in ("opencode.json", ".opencode.json")
    )
    prompt_file = project / ".agent_prompt.md"
    original_prompt = prompt_file.read_bytes() if prompt_file.is_file() else None
    try:
        result = run_command(
            [
                sys.executable,
                str(STAGE_DIR / "repair_agent.py"),
                "--request",
                str(request),
                "--result",
                str(result_path),
            ],
            cwd=project,
            env=env,
            timeout_s=config["agent_timeout_s"],
            log=directory / "driver.log",
        )
    finally:
        if generated_config:
            (project / "opencode.json").unlink(missing_ok=True)
        if original_prompt is None:
            prompt_file.unlink(missing_ok=True)
        else:
            prompt_file.write_bytes(original_prompt)
    if result_path.is_file():
        return json.loads(result_path.read_text(encoding="utf-8"))
    if not result.timed_out:
        require_success(result, "repair agent driver")
    return {"metrics": {}, "timed_out": result.timed_out}


def write_manifest(
    project: Path, project_config: dict[str, Any], metadata: dict[str, Any]
) -> tuple[str, ...]:
    manifest = project / "Cargo.toml"
    package = next(
        (
            p
            for p in metadata["packages"]
            if Path(p["manifest_path"]).resolve() == manifest.resolve()
        ),
        None,
    )
    if package is None:
        raise StageFailure("Cargo metadata does not describe the transformed project")
    bin_table = project_config.get("bin", {})
    binary_name = bin_table.get("name")
    if binary_name:
        additional = tuple(n for n in bin_table.get("targets", {}) if n != binary_name)
        names = (binary_name, *additional)
        binaries = {t["name"]: t for t in package["targets"] if "bin" in t["kind"]}
        for name in names:
            if name not in binaries or not Path(binaries[name]["src_path"]).is_file():
                raise StageFailure(
                    f"final project is missing its declared binary {name} target"
                )
        ProjectManifest(
            target_kind="executable",
            target_name=binary_name,
            additional_executables=additional,
        ).dump(project)
        return tuple(arg for name in names for arg in ("--bin", name))

    targets = [
        t
        for t in package["targets"]
        if any(k in {"lib", "rlib", "staticlib", "cdylib", "dylib"} for k in t["kind"])
    ]
    if not targets or not Path(targets[0]["src_path"]).is_file():
        raise StageFailure("final project is missing its declared library target")
    ProjectManifest(
        target_kind="library",
        target_name=targets[0]["name"],
        api_functions=tuple(project_config.get("c_exposed_fns", [])),
    ).dump(project)
    return ("--lib",)


def run_stage(stage_input: StageInput) -> StageOutput:
    stage_timeout = stage_input.framework.timeout_s
    deadline = (
        time.monotonic() + stage_timeout - min(5, stage_timeout / 10)
        if stage_timeout
        else None
    )
    config: dict[str, Any] = {}
    records: list[dict[str, Any]] = []
    validation: dict[str, Any] | None = None
    usage = {
        "calls": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "cost_usd": 0.0,
    }
    artifacts: Path | None = None
    destination: Path | None = None
    published = False
    error: str | None = None
    try:
        config = resolve_config(stage_input.config)
        source = stage_input.inputs.rust_project
        destination = stage_input.outputs.rust_project
        work = stage_input.framework.workdir
        if source is None or destination is None or work is None:
            raise StageFailure("crat-repair requires a Rust input, output, and workdir")
        artifacts_path = stage_input.outputs.artifacts_dir or work / "artifacts"
        source, destination, work, artifacts_path = (
            p.resolve() for p in (source, destination, work, artifacts_path)
        )
        protected = [
            p.resolve()
            for p in (
                stage_input.inputs.rust_project,
                stage_input.inputs.c_project,
                stage_input.inputs.test_package,
                stage_input.inputs.rule_set,
            )
            if p is not None
        ]
        for output in (destination, work, artifacts_path):
            if any(
                output == p or output.is_relative_to(p) or p.is_relative_to(output)
                for p in protected
            ):
                raise StageFailure(
                    "stage outputs and workdir must not overlap input artifacts"
                )
        if (
            destination.exists()
            or destination.is_symlink()
            or destination.is_relative_to(work)
            or work.is_relative_to(destination)
            or destination.is_relative_to(artifacts_path)
            or artifacts_path.is_relative_to(destination)
        ):
            raise StageFailure(
                "Rust output must be new and separate from work and artifacts"
            )
        project_config = tomllib.loads(
            (source / "config.toml").read_text(encoding="utf-8")
        )
        if project_config.get("passes") or project_config.get("analysis"):
            raise StageFailure(
                "project config.toml must not select Crat passes or analyses"
            )
        work.mkdir(parents=True, exist_ok=True)
        artifacts_path.mkdir(parents=True, exist_ok=True)
        if any(
            (artifacts_path / name).exists() or (artifacts_path / name).is_symlink()
            for name in ("commands.log", "statistics.json", "test-validation.json")
        ):
            raise StageFailure("stage artifacts already exist")
        artifacts = artifacts_path
        log = artifacts / "commands.log"
        log.touch()
        (work / "initial").mkdir()
        (work / "cargo-target").mkdir()
        env = cargo_environment(work / "cargo-target")
        current = work / "initial" / "project"
        paths, runner, oracle_error = oracle_paths(source)
        copy_project(source, current)
        original = current

        def build(project: Path, *target_args: str) -> CommandResult:
            result = run_command(
                ["cargo", "build", "--quiet", *target_args],
                cwd=project,
                env=env,
                timeout_s=config["build_timeout_s"],
                log=log,
            )
            if result.timed_out:
                raise StageFailure("Cargo build timed out")
            return result

        def repair(
            project: Path, prompt: str, directory: Path, timeout_s: float
        ) -> dict[str, Any]:
            usage["calls"] += 1
            agent_result = run_agent(
                {**config, "agent_timeout_s": timeout_s},
                project,
                prompt,
                directory,
                env,
            )
            metrics = agent_result.get("metrics", {})
            for output_key, metric_key in (
                ("input_tokens", "input_tokens"),
                ("cached_input_tokens", "cached_read_tokens"),
                ("output_tokens", "output_tokens"),
                ("reasoning_tokens", "reasoning_tokens"),
                ("cost_usd", "cost_usd"),
            ):
                usage[output_key] += metrics.get(metric_key, 0) or 0
            return agent_result

        require_success(build(current), "initial Cargo build")
        binary, crat_env = build_crat(config, log)
        andersen_skip_reason = None
        for plugin, flags in PASS_PLAN:
            if plugin == "interface" and not config["enable_interface"]:
                continue
            if plugin == "outparam" and config["skip_andersen_for_large_projects"]:
                source_size = library_source_size(current)
                if source_size is not None and source_size > MAX_ANDERSEN_SOURCE_BYTES:
                    andersen_skip_reason = (
                        f"library source is {source_size} bytes, exceeding the "
                        f"{MAX_ANDERSEN_SOURCE_BYTES}-byte Andersen cutoff"
                    )
            record = {"pass": plugin, "status": "failure", "repair_calls": 0}
            records.append(record)
            if andersen_skip_reason is not None:
                if plugin in ANDERSEN_DEPENDENT_PASSES:
                    record.update(status="skipped", reason=andersen_skip_reason)
                    continue
                if plugin == "pointer":
                    flags += ("--pointer-skip-andersen",)
            pass_root = work / plugin
            pass_root.mkdir()
            candidate = pass_root / current.name
            result = run_command(
                [
                    str(binary),
                    "--config",
                    str(current / "config.toml"),
                    "--pass",
                    plugin,
                    *flags,
                    "-o",
                    str(pass_root),
                    str(current),
                ],
                cwd=Path(config["crat_dir"]),
                env=crat_env,
                timeout_s=config["crat_timeout_s"],
                log=log,
            )
            if result.returncode or result.timed_out:
                shutil.rmtree(pass_root)
                record.update(
                    status="skipped",
                    returncode=result.returncode,
                    timed_out=result.timed_out,
                )
                require_success(build(current), f"Cargo build after skipping {plugin}")
                continue
            if not candidate.is_dir():
                raise StageFailure(f"Crat pass {plugin} produced no project")
            restore_paths(original, candidate, paths)
            result = build(candidate)
            original_config = (candidate / "config.toml").read_bytes()
            for attempt in range(1, config["max_repair_attempts"] + 1):
                if result.returncode == 0:
                    break
                record["repair_calls"] += 1
                repair(
                    candidate,
                    repair_prompt(plugin, result),
                    artifacts / f"{plugin}-repair-{attempt}",
                    config["agent_timeout_s"],
                )
                if (candidate / "config.toml").read_bytes() != original_config:
                    raise StageFailure("repair agent changed protected config.toml")
                restore_paths(original, candidate, paths)
                result = build(candidate)
            require_success(
                result, f"Cargo build after {plugin} ({record['repair_calls']} repairs)"
            )
            current = candidate
            record["status"] = "repaired" if record["repair_calls"] else "success"

        metadata = run_command(
            ["cargo", "metadata", "--quiet", "--no-deps", "--format-version", "1"],
            cwd=current,
            env=env,
            timeout_s=config["build_timeout_s"],
            log=log,
        )
        require_success(metadata, "final Cargo metadata")
        target_args = write_manifest(
            current, project_config, json.loads(metadata.stdout)
        )
        require_success(build(current, *target_args), "final declared target build")
        current, validation = validate_final_project(
            current,
            config=config,
            work=work,
            artifacts=artifacts,
            env=env,
            paths=paths,
            runner=runner,
            oracle_error=oracle_error,
            target_args=target_args,
            repair=repair,
            deadline=deadline,
        )
        (artifacts / "test-validation.json").write_text(
            json.dumps(validation, indent=2) + "\n", encoding="utf-8"
        )
        try:
            copy_project(current, destination)
        except Exception:
            if destination.exists():
                shutil.rmtree(destination)
            raise
        published = True
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    metrics = {
        "passes": len(records),
        "skipped_passes": sum(r["status"] == "skipped" for r in records),
        "repair_calls": usage["calls"],
        "compilation_repair_calls": sum(r["repair_calls"] for r in records),
        "validation_repair_calls": validation["repair_attempts"] if validation else 0,
    }
    if artifacts is not None:
        try:
            (artifacts / "statistics.json").write_text(
                json.dumps(
                    {
                        "passes": records,
                        "test_validation": validation,
                        "usage": usage,
                        "error": error,
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            error = f"failed to write stage statistics: {exc}"
    if error is not None and published:
        shutil.rmtree(destination)
        published = False
    return StageOutput(
        status="failure" if error else "success",
        stage_id=stage_input.stage_id,
        stage_version=STAGE_VERSION,
        outputs=OutputDestinations(rust_project=destination if published else None),
        config_used=config,
        models=(ModelInfo(provider=config["agent"], model=config["model"]),)
        if usage["calls"] and config.get("model")
        else (),
        usage=UsageSummary(**usage),
        prompts=tuple(
            PromptUse(id=name, version=1)
            for name, calls in (
                ("crat_compile_repair", metrics["compilation_repair_calls"]),
                ("crat_test_repair", metrics["validation_repair_calls"]),
            )
            if calls
        ),
        metrics=metrics,
        logs=(
            "commands.log",
            "statistics.json",
            *(("test-validation.json",) if validation else ()),
        )
        if artifacts
        else (),
        metadata={"passes": records, "test_validation": validation},
        error=error,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--build-only", action="store_true")
    args = parser.parse_args(argv)
    if args.build_only:
        try:
            build_crat(resolve_config({}), STAGE_DIR / "build.log")
        except Exception as exc:
            print(f"Crat build failed: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.input is None or args.output is None:
        parser.error("--input and --output are required unless --build-only is used")
    try:
        output = run_stage(StageInput.read(args.input))
    except Exception as exc:
        output = StageOutput(
            status="failure",
            stage_id=STAGE_ID,
            stage_version=STAGE_VERSION,
            error=f"{type(exc).__name__}: {exc}",
        )
    output.write(args.output)
    return 0 if output.status == "success" else 1


if __name__ == "__main__":
    sys.exit(main())
