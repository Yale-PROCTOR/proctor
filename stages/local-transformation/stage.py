from __future__ import annotations

import os
import json
import hashlib
import re
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, Literal, cast

import tomli_w

from final_validation import validate_project
from compilation_repair import CompilationRepair
from wrapper_bounds import infer_wrapper_bounds
from libc_guidance import render_libc_guidance
from printf_guidance import render_printf_guidance
from model import (
    ContextOverflow,
    CallableCorrespondence,
    ItemRecord,
    PointerVariableMetadata,
    ReplacementMetadata,
    StatementDisposition,
    StatementPairMetadata,
    SkeletonView,
    SkeletonError,
    ObservationError,
    dependency_context,
    function_graph,
    function_target_size,
    group_functions,
    strongly_connected_components,
    load_skeletons,
    load_replacement_metadata,
    load_unstructured_replacement,
    UnstructuredReplacement,
    UnstructuredFailure,
    render_transformation_targets,
)
from patching import PatchError, apply_patch
from protocol import (
    Extraction,
    PROMPT_VERSION,
    PromptRenderInput,
    extract_code_block,
    llm_request,
    render_prompt,
    replacement_request,
    validation_request,
)
from tooling import (
    CommandResult,
    CratTools,
    StageFailure,
    install_candidate_transaction,
    install_final_transaction,
    write_json,
)

from proctor.contracts import (
    ModelInfo,
    OutputDestinations,
    PromptUse,
    StageInput,
    StageOutput,
    UsageSummary,
)
from proctor.contracts.manifest import ManifestError, ProjectManifest
from proctor.crat import MAX_ANDERSEN_SOURCE_BYTES
from proctor.llm.client import LlmClient, RateLimiter
from proctor.llm.types import Request, Response
from proctor.usage.pricing import PricingTable
from proctor.usage.tracker import UsageTracker, read_usage

STAGE_ID = "local_transformation"
STAGE_VERSION = "0.1.0"
CONTEXT_LIMIT = 100_000
MAX_FUNCTION_TARGET_CHARS = 1_000_000
CARGO_VERSION_COMPONENT_MAX = (1 << 64) - 1
REQUIRED_CRATES_IO_DEPENDENCIES = (
    ("bytemuck", "1.25.2", (1, 25, 2, 1)),
    ("xj_scanf", "0.2.6", (0, 2, 6, 1)),
    ("proctor-libc", "0.3.0", (0, 3, 0, 1)),
)
NON_REGISTRY_DEPENDENCY_KEYS = {"git", "path", "workspace"}
XJ_SCANF_FOREIGN_FUNCTION_NAMES = frozenset({"scanf", "fscanf", "sscanf"})
FOREIGN_STATIC_IO_REPLACEMENTS = (
    ("stdout", "std::io::stdout()"),
    ("stderr", "std::io::stderr()"),
    ("stdin", "std::io::stdin()"),
)


class DependencyNormalizationFailure(StageFailure):
    """A manifest-policy failure whose message is part of the stage contract."""


@dataclass
class Metrics:
    function_count: int = 0
    initializer_count: int = 0
    retained_initializers: int = 0
    scc_count: int = 0
    llm_generation_calls: int = 0
    repair_calls: int = 0
    structural_failures: int = 0
    compilation_failures: int = 0
    cargo_builds: int = 0
    unstructured_repair_calls: int = 0
    unstructured_group_count: int = 0
    retained_functions: int = 0
    compilation_repair_calls: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "function_count": self.function_count,
            "initializer_count": self.initializer_count,
            "retained_initializers": self.retained_initializers,
            "scc_count": self.scc_count,
            "llm_generation_calls": self.llm_generation_calls,
            "repair_calls": self.repair_calls,
            "structural_failures": self.structural_failures,
            "compilation_failures": self.compilation_failures,
            "cargo_builds": self.cargo_builds,
            "unstructured_repair_calls": self.unstructured_repair_calls,
            "unstructured_group_count": self.unstructured_group_count,
            "retained_functions": self.retained_functions,
            "compilation_repair_calls": self.compilation_repair_calls,
        }


@dataclass
class RunState:
    metrics: Metrics = field(default_factory=Metrics)
    config_used: dict[str, Any] = field(default_factory=dict)
    usage_path: Path | None = None
    usage_start: int = 0
    prompts_used: set[str] = field(default_factory=set)
    logs: tuple[str, ...] = ()
    statement_pairs: dict[tuple[int, int], AcceptedStatementPair] = field(
        default_factory=dict
    )
    accepted_observation_documents: list[Path] = field(default_factory=list)
    accepted_views: dict[int, SkeletonView] = field(default_factory=dict)
    unstructured_groups: set[tuple[int, ...]] = field(default_factory=set)
    retained_groups: set[tuple[int, ...]] = field(default_factory=set)
    stubbed_items: set[int] = field(default_factory=set)
    skip_compilation: bool = False
    compilation_report: dict[str, Any] | None = None
    validation_report: dict[str, Any] | None = None


@dataclass(frozen=True)
class ReplacementStatementPair:
    item_id: int
    path: str
    label: int
    after_statement: str


@dataclass(frozen=True)
class AcceptedStatementPair:
    item_id: int
    path: str
    metadata: StatementPairMetadata
    after_statement: str


@dataclass(frozen=True)
class CompilationFailure:
    item_id: int
    transformation: str
    diagnostics: str


@dataclass(frozen=True)
class TransformationGroup:
    members: tuple[int, ...]
    failures: tuple[CompilationFailure, ...] = ()


def _uses_xj_scanf_guidance(
    members: tuple[int, ...], records_by_id: dict[int, ItemRecord]
) -> bool:
    return any(
        name in XJ_SCANF_FOREIGN_FUNCTION_NAMES
        for item_id in members
        for name in records_by_id[item_id].foreign_function_names
    )


def _libc_guidance(
    members: tuple[int, ...], records_by_id: dict[int, ItemRecord]
) -> str:
    return render_libc_guidance(
        name
        for item_id in members
        for name in records_by_id[item_id].foreign_function_names
    )


def _printf_guidance(
    members: tuple[int, ...], records_by_id: dict[int, ItemRecord]
) -> str:
    return render_printf_guidance(
        specifier
        for item_id in members
        for specifier in records_by_id[item_id].printf_format_specifiers
    )


def _proctor_libc_call_guidance(
    members: tuple[int, ...], records_by_id: dict[int, ItemRecord]
) -> str:
    paths = sorted(
        {
            path
            for item_id in members
            for path in records_by_id[item_id].proctor_libc_function_paths
        }
    )
    if not paths:
        return ""
    identities = ", ".join(f"`{path}`" for path in paths)
    return (
        "The following source calls in the current group resolve to functions supplied "
        f"by `proctor_libc`: {identities}. These calls implement this pipeline's "
        "approved semantics safely and idiomatically. When rewriting a transformation "
        "region containing one, retain the same resolved `proctor_libc` callee rather "
        "than substituting, inlining, or reimplementing it. Adapt arguments and "
        "surrounding code as required by the target types. The canonical paths identify "
        "the resolved callees; they do not require the same source spelling."
    )


def _foreign_static_guidance(
    members: tuple[int, ...], records_by_id: dict[int, ItemRecord]
) -> str:
    names = {
        name
        for item_id in members
        for name in records_by_id[item_id].foreign_static_names
    }
    replacements = [
        (name, replacement)
        for name, replacement in FOREIGN_STATIC_IO_REPLACEMENTS
        if name in names
    ]
    if not replacements:
        return ""
    mappings = "; ".join(
        f"replace `{name}` with fully qualified `{replacement}`"
        for name, replacement in replacements
    )
    guidance = (
        "For each listed foreign-static reference named below, preserve the "
        "foreign static unless converting that use to Rust I/O. When converting "
        f"it, {mappings}."
    )
    if "stdin" in names:
        guidance += (
            " `Stdin` itself does not implement `BufRead`, so use "
            "`std::io::stdin().lock()` instead only when the chosen Rust I/O "
            "function requires a `BufRead` stream."
        )
    return guidance


def _effective_config(config: dict[str, Any], stage_dir: Path) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise StageFailure("stage config must be an object")
    unknown = sorted(
        set(config)
        - {
            "use_bo_analysis",
            "crat_dir",
            "dump_llm_exchanges",
            "workers",
            "max_group_chars",
            "max_repairs",
            "max_unstructured_repairs",
            "max_compilation_repairs",
            "max_validation_repairs",
            "testinfra_dir",
            "validation_timeout_s",
            "validation_repair_agent",
            "validation_repair_model",
            "validation_repair_timeout_s",
        }
    )
    if unknown:
        raise StageFailure(f"unknown local-transformation config keys: {unknown}")
    use_bo_analysis = config.get("use_bo_analysis", False)
    if not isinstance(use_bo_analysis, bool):
        raise StageFailure("config.use_bo_analysis must be a boolean")
    crat_dir = config.get("crat_dir", "../crat")
    if not isinstance(crat_dir, str) or not crat_dir:
        raise StageFailure("config.crat_dir must be a nonempty string")
    dump_llm_exchanges = config.get("dump_llm_exchanges", False)
    if not isinstance(dump_llm_exchanges, bool):
        raise StageFailure("config.dump_llm_exchanges must be a boolean")
    workers = config.get("workers", 4)
    if isinstance(workers, bool) or not isinstance(workers, int) or workers <= 0:
        raise StageFailure("config.workers must be a positive integer")
    max_group_chars = config.get("max_group_chars", 15_000)
    if type(max_group_chars) is not int or max_group_chars <= 0:
        raise StageFailure("config.max_group_chars must be a positive integer")
    max_repairs = config.get("max_repairs", 5)
    if (
        isinstance(max_repairs, bool)
        or not isinstance(max_repairs, int)
        or max_repairs < 0
    ):
        raise StageFailure("config.max_repairs must be a nonnegative integer")
    max_unstructured_repairs = config.get("max_unstructured_repairs", 5)
    if (
        isinstance(max_unstructured_repairs, bool)
        or not isinstance(max_unstructured_repairs, int)
        or max_unstructured_repairs < 0
    ):
        raise StageFailure(
            "config.max_unstructured_repairs must be a nonnegative integer"
        )
    max_validation_repairs = config.get("max_validation_repairs", 3)
    if (
        isinstance(max_validation_repairs, bool)
        or not isinstance(max_validation_repairs, int)
        or max_validation_repairs < 0
    ):
        raise StageFailure(
            "config.max_validation_repairs must be a nonnegative integer"
        )
    max_compilation_repairs = config.get("max_compilation_repairs", 3)
    if type(max_compilation_repairs) is not int or max_compilation_repairs < 0:
        raise StageFailure(
            "config.max_compilation_repairs must be a nonnegative integer"
        )
    testinfra_dir = config.get("testinfra_dir", "../test-infrastructure")
    if not isinstance(testinfra_dir, str) or not testinfra_dir:
        raise StageFailure("config.testinfra_dir must be a nonempty string")
    repair_agent = config.get("validation_repair_agent", "opencode")
    if repair_agent != "opencode":
        raise StageFailure("config.validation_repair_agent must be opencode")
    repair_model = config.get("validation_repair_model")
    if repair_model is not None and (
        not isinstance(repair_model, str) or not repair_model.strip()
    ):
        raise StageFailure("config.validation_repair_model must be a nonempty string")
    validation_timeout = config.get("validation_timeout_s", 600)
    repair_timeout = config.get("validation_repair_timeout_s", 900)
    for name, timeout in (
        ("validation_timeout_s", validation_timeout),
        ("validation_repair_timeout_s", repair_timeout),
    ):
        if type(timeout) is not int or timeout <= 0:
            raise StageFailure(f"config.{name} must be a positive integer")
    return {
        "use_bo_analysis": use_bo_analysis,
        "workers": workers,
        "max_group_chars": max_group_chars,
        "max_repairs": max_repairs,
        "max_unstructured_repairs": max_unstructured_repairs,
        "max_compilation_repairs": max_compilation_repairs,
        "crat_dir": str((stage_dir / crat_dir).resolve()),
        "dump_llm_exchanges": dump_llm_exchanges,
        "max_validation_repairs": max_validation_repairs,
        "testinfra_dir": str((stage_dir / testinfra_dir).resolve()),
        "validation_timeout_s": validation_timeout,
        "validation_repair_agent": repair_agent,
        "validation_repair_model": repair_model,
        "validation_repair_timeout_s": repair_timeout,
    }


def _library_relative_path(project: Path) -> Path:
    manifest = project / "Cargo.toml"
    if not manifest.is_file():
        raise StageFailure(f"input Rust project has no Cargo.toml: {manifest}")
    try:
        cargo = tomllib.loads(manifest.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise StageFailure(f"input Cargo.toml is invalid: {exc}") from exc
    lib = cargo.get("lib")
    if not isinstance(lib, dict) or "path" not in lib:
        raise StageFailure("input Cargo.toml must declare [lib].path")
    raw = lib["path"]
    if not isinstance(raw, str):
        raise StageFailure("Cargo [lib].path must be a string")
    path = PurePath(raw)
    if path.is_absolute():
        raise StageFailure("Cargo [lib].path must be relative")
    components = path.parts
    if ".." in components:
        raise StageFailure("Cargo [lib].path must not contain '..'")
    names = [component for component in components if component not in {"", "."}]
    if len(names) != 1:
        raise StageFailure("Cargo [lib].path must name one root-level source file")
    relative = Path(names[0])
    source = project / relative
    if not source.is_file():
        raise StageFailure(f"Cargo library source is not a regular file: {source}")
    return relative


def _cargo_version_key(version: str) -> tuple[int, int, int, int] | None:
    match = re.fullmatch(
        r"(\d+)(?:\.(\d+))?(?:\.(\d+))?"
        r"(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?",
        version,
    )
    if match is None:
        return None
    major, minor, patch, prerelease = match.groups()
    key = (
        int(major),
        int(minor or 0),
        int(patch or 0),
        0 if prerelease is not None else 1,
    )
    if any(component > CARGO_VERSION_COMPONENT_MAX for component in key[:3]):
        return None
    return key


def _cargo_requirement_needs_upgrade(
    requirement: str, minimum_version_key: tuple[int, int, int, int]
) -> bool:
    lower_bounds: list[tuple[int, int, int, int]] = []
    for raw_comparator in requirement.split(","):
        comparator = re.fullmatch(
            r"\s*(>=|<=|>|<|=|\^|~)?\s*"
            r"((?:\d+|[xX*])(?:\.(?:\d+|[xX*])){0,2}"
            r"(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)\s*",
            raw_comparator,
        )
        if comparator is None:
            return True
        operator, version = comparator.groups()
        if operator in {"<", "<="}:
            continue

        wildcard_core = version.split("-", 1)[0].split("+", 1)[0]
        wildcard_parts = wildcard_core.split(".")
        if any(part in {"x", "X", "*"} for part in wildcard_parts):
            if wildcard_core != version:
                return True
            numeric_parts: list[int] = []
            for part in wildcard_parts:
                if part in {"x", "X", "*"}:
                    break
                component = int(part)
                if component > CARGO_VERSION_COMPONENT_MAX:
                    return True
                numeric_parts.append(component)
            numeric_parts.extend([0] * (3 - len(numeric_parts)))
            lower_bounds.append(
                (numeric_parts[0], numeric_parts[1], numeric_parts[2], 1)
            )
            continue

        version_key = _cargo_version_key(version)
        if version_key is None:
            return True
        lower_bounds.append(version_key)

    return not any(bound >= minimum_version_key for bound in lower_bounds)


def _ensure_crates_io_dependency(
    dependencies: dict[str, Any],
    name: str,
    minimum_version: str,
    minimum_version_key: tuple[int, int, int, int],
) -> bool:
    aliases = sorted(
        dependency_name
        for dependency_name, value in dependencies.items()
        if dependency_name != name
        and isinstance(value, dict)
        and value.get("package") == name
    )
    if aliases:
        raise StageFailure(
            f"Cargo {name} dependency must use the name {name}, not {aliases}"
        )

    dependency = dependencies.get(name)
    changed = False
    if dependency is None:
        dependencies[name] = minimum_version
        changed = True
    elif isinstance(dependency, str):
        if _cargo_requirement_needs_upgrade(dependency, minimum_version_key):
            dependencies[name] = minimum_version
            changed = True
    elif isinstance(dependency, dict):
        package = dependency.get("package")
        if package is not None and package != name:
            raise StageFailure(
                f"Cargo dependency named {name} aliases a different package"
            )
        registry = dependency.get("registry")
        if NON_REGISTRY_DEPENDENCY_KEYS & dependency.keys() or registry not in {
            None,
            "crates-io",
        }:
            return changed
        version_value = dependency.get("version")
        if version_value is None:
            dependency["version"] = minimum_version
            changed = True
        elif not isinstance(version_value, str):
            raise DependencyNormalizationFailure(
                f"Cargo {name} dependency version must be a string"
            )
        elif _cargo_requirement_needs_upgrade(version_value, minimum_version_key):
            dependency["version"] = minimum_version
            changed = True
    else:
        raise DependencyNormalizationFailure(
            f"Cargo {name} dependency must be a string or table"
        )

    return changed


def _ensure_required_dependencies(project: Path) -> None:
    manifest = project / "Cargo.toml"
    try:
        cargo = tomllib.loads(manifest.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise DependencyNormalizationFailure(
            f"working Cargo.toml is invalid: {exc}"
        ) from exc

    dependencies = cargo.setdefault("dependencies", {})
    if not isinstance(dependencies, dict):
        raise DependencyNormalizationFailure("Cargo [dependencies] must be a table")

    changed = False
    for name, minimum_version, minimum_version_key in REQUIRED_CRATES_IO_DEPENDENCIES:
        changed |= _ensure_crates_io_dependency(
            dependencies, name, minimum_version, minimum_version_key
        )
    if changed:
        manifest.write_text(tomli_w.dumps(cargo), encoding="utf-8")


def _paths_overlap(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents


def _validate_boundaries(
    stage_input: StageInput, stage_dir: Path
) -> tuple[
    Path,
    Path,
    Path,
    Path | None,
    Path,
    Path,
    Path,
    Path | None,
    dict[str, Any],
]:
    config = _effective_config(stage_input.config, stage_dir)
    source = stage_input.inputs.rust_project
    destination = stage_input.outputs.rust_project
    workdir = stage_input.framework.workdir
    rule_set = stage_input.inputs.rule_set
    if source is None:
        raise StageFailure("inputs.rust_project is required")
    if destination is None:
        raise StageFailure("outputs.rust_project is required")
    if workdir is None:
        raise StageFailure("framework.workdir is required")
    if not source.is_dir():
        raise StageFailure(f"input Rust project is not a directory: {source}")
    if destination.exists() or destination.is_symlink():
        raise StageFailure(
            f"output Rust project destination already exists: {destination}"
        )
    for name in ("global-initializer-install.json", "initialized-frozen-project.json"):
        if (workdir / name).is_symlink():
            raise StageFailure(
                f"initializer scratch file must not be a symlink: {workdir / name}"
            )
    for directory in (
        "analysis",
        "current",
        "workers",
        "groups",
        "initializers",
        "final-rollback",
        "final-project",
        "test-validation",
        "compilation-repair",
        "wrapper-bounds",
    ):
        root = workdir / directory
        if root.is_symlink():
            raise StageFailure(f"scratch directory must not be a symlink: {root}")
        if (
            directory
            in {
                "workers",
                "groups",
                "initializers",
                "test-validation",
                "wrapper-bounds",
            }
            and root.is_dir()
        ):
            for child in root.iterdir():
                if child.is_symlink():
                    raise StageFailure(
                        f"scratch directory must not be a symlink: {child}"
                    )
    source_resolved = source.resolve()
    writable_paths = {
        "outputs.rust_project": destination.resolve(),
        "framework.workdir": workdir.resolve(),
        "config.crat_dir": Path(config["crat_dir"]).resolve(),
        "config.testinfra_dir": Path(config["testinfra_dir"]).resolve(),
    }
    if stage_input.outputs.artifacts_dir is not None:
        writable_paths["outputs.artifacts_dir"] = (
            stage_input.outputs.artifacts_dir.resolve()
        )
    if stage_input.framework.usage_log is not None:
        writable_paths["framework.usage_log"] = (
            stage_input.framework.usage_log.resolve()
        )
    for name, path in writable_paths.items():
        if (
            path == source_resolved
            or path in source_resolved.parents
            or source_resolved in path.parents
        ):
            raise StageFailure(f"{name} overlaps input Rust project: {path}")
    c_project = stage_input.inputs.c_project
    if c_project is not None:
        for name, path in writable_paths.items():
            if _paths_overlap(path, c_project.resolve()):
                raise StageFailure(f"{name} overlaps input C project: {path}")
    report_path = (
        stage_input.outputs.artifacts_dir / "statement-pairs.md"
        if stage_input.outputs.artifacts_dir is not None
        else workdir / "statement-pairs.md"
    )
    observations_path = (
        stage_input.outputs.artifacts_dir / "observations.json"
        if stage_input.outputs.artifacts_dir is not None
        else workdir / "observations.json"
    )
    statistics_path = (
        stage_input.outputs.artifacts_dir / "statistics.json"
        if stage_input.outputs.artifacts_dir is not None
        else workdir / "statistics.json"
    )
    report_resolved = report_path.resolve()
    destination_resolved = destination.resolve()
    if (
        report_resolved == destination_resolved
        or report_resolved in destination_resolved.parents
        or destination_resolved in report_resolved.parents
    ):
        raise StageFailure(
            "statement-pairs report path overlaps output Rust project: "
            f"{report_resolved}"
        )
    observations_resolved = observations_path.resolve()
    if (
        observations_resolved == destination_resolved
        or observations_resolved in destination_resolved.parents
        or destination_resolved in observations_resolved.parents
    ):
        raise StageFailure(
            "observations artifact path overlaps output Rust project: "
            f"{observations_resolved}"
        )
    if observations_resolved == report_resolved:
        raise StageFailure("statement-pairs and observations artifact paths overlap")
    statistics_resolved = statistics_path.resolve()
    validation_resolved = report_path.with_name("test-validation.json").resolve()
    if _paths_overlap(validation_resolved, destination_resolved):
        raise StageFailure("test validation report overlaps output Rust project")
    if _paths_overlap(statistics_resolved, destination_resolved):
        raise StageFailure(
            "statistics artifact path overlaps output Rust project: "
            f"{statistics_resolved}"
        )
    if any(
        _paths_overlap(statistics_resolved, path)
        for path in (report_resolved, observations_resolved)
    ):
        raise StageFailure("statistics and another artifact path overlap")
    current_resolved = (workdir / "current").resolve()
    current_sensitive_paths = {
        "statement-pairs report": report_resolved,
        "observations artifact": observations_resolved,
        "statistics artifact": statistics_resolved,
        "test validation report": validation_resolved,
        "framework usage log": (
            stage_input.framework.usage_log or workdir / "usage.jsonl"
        ).resolve(),
    }
    if stage_input.outputs.artifacts_dir is not None:
        current_sensitive_paths["artifacts directory"] = (
            stage_input.outputs.artifacts_dir.resolve()
        )
    for name, path in current_sensitive_paths.items():
        if (
            path == current_resolved
            or path in current_resolved.parents
            or current_resolved in path.parents
        ):
            raise StageFailure(f"{name} overlaps working Rust project: {path}")
    for directory in (
        "analysis",
        "workers",
        "groups",
        "initializers",
        "final-rollback",
        "final-project",
        "test-validation",
        "wrapper-bounds",
    ):
        root = (workdir / directory).resolve()
        if directory == "final-project" and _paths_overlap(destination_resolved, root):
            raise StageFailure("output Rust project overlaps final working project")
        if directory == "test-validation" and _paths_overlap(
            destination_resolved, root
        ):
            raise StageFailure("output Rust project overlaps test validation scratch")
        if directory == "wrapper-bounds" and _paths_overlap(destination_resolved, root):
            raise StageFailure("output Rust project overlaps wrapper bounds scratch")
        for name, path in current_sensitive_paths.items():
            if _paths_overlap(path, root):
                raise StageFailure(f"{name} overlaps working directory: {root}")
    usage_resolved = current_sensitive_paths["framework usage log"]
    reserved = [
        (workdir / name).resolve()
        for name in (
            "skeletons.json",
            "frozen-project.json",
            "initialized-frozen-project.json",
            "global-initializer-install.json",
            "normalized.rs",
            "initial.rs",
            "assembled.rs",
            "assembled.json",
            "final.rs",
            "final-proctor.toml",
            "merged-observations.json",
        )
    ]
    log_root = (stage_input.outputs.artifacts_dir or workdir).resolve()
    validation_logs = log_root / "test-validation-logs"
    if validation_logs.is_symlink():
        raise StageFailure("test validation logs must not be a symlink")
    if _paths_overlap(destination_resolved, validation_logs):
        raise StageFailure("output Rust project overlaps test validation logs")
    reserved.extend(
        (
            report_resolved,
            observations_resolved,
            statistics_resolved,
            validation_resolved,
            validation_logs,
            destination_resolved,
            (log_root / "local-transformation.log").resolve(),
        )
    )
    for name in (
        "compilation-repair.json",
        "compilation-repair-logs",
        "compilation-repair-project",
    ):
        path = log_root / name
        if path.is_symlink():
            raise StageFailure(
                f"compilation repair artifact must not be a symlink: {path}"
            )
        if _paths_overlap(path.resolve(), destination_resolved):
            raise StageFailure(
                "compilation repair artifact overlaps output Rust project"
            )
        reserved.append(path.resolve())
    reserved.extend(path.resolve() for path in log_root.glob("worker-*.log"))
    worker_log = re.fullmatch(r"worker-(\d{2,})\.log", usage_resolved.name)
    if any(_paths_overlap(usage_resolved, path) for path in reserved) or (
        usage_resolved.parent == log_root
        and worker_log is not None
        and int(worker_log.group(1)) < config["workers"]
    ):
        raise StageFailure(
            "framework usage log overlaps a stage output or scratch file"
        )
    if rule_set is not None:
        if rule_set.is_symlink() or not rule_set.is_file():
            raise StageFailure("inputs.rule_set must be a regular nonsymlink file")
        rule_resolved = rule_set.resolve()
        boundaries = {
            "input Rust project": source_resolved,
            "work directory": workdir.resolve(),
            "output Rust project": destination_resolved,
            "statement report": report_resolved,
            "observations artifact": observations_resolved,
            "statistics artifact": statistics_resolved,
            "configured Crat checkout": Path(config["crat_dir"]).resolve(),
        }
        if stage_input.outputs.artifacts_dir is not None:
            boundaries["artifacts directory"] = (
                stage_input.outputs.artifacts_dir.resolve()
            )
        if stage_input.framework.usage_log is not None:
            boundaries["framework usage log"] = (
                stage_input.framework.usage_log.resolve()
            )
        for name, boundary in boundaries.items():
            if _paths_overlap(rule_resolved, boundary):
                raise StageFailure(f"inputs.rule_set overlaps {name}")
    try:
        library_relative = _library_relative_path(source)
    except StageFailure as error:
        if not str(error).startswith("input Cargo.toml is invalid:"):
            raise
        library_relative = None
    return (
        source,
        destination,
        workdir,
        library_relative,
        report_path,
        observations_path,
        statistics_path,
        rule_set,
        config,
    )


def _clear_stale_artifact(path: Path, name: str) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        raise StageFailure(
            f"{name} destination is not a regular file or symlink: {path}"
        )


def _copy_final(
    current: Path,
    destination: Path,
    mark_destination_created: Callable[[], None],
) -> None:
    def ignore(directory: str, names: list[str]) -> set[str]:
        return {"target"} if Path(directory) == current else set()

    destination.mkdir()
    mark_destination_created()
    shutil.copytree(
        current, destination, ignore=ignore, dirs_exist_ok=True, symlinks=True
    )


def _usage_summary(records: list[dict[str, Any]]) -> UsageSummary | None:
    if not records:
        return None
    input_tokens = sum(int(record.get("input_tokens", 0)) for record in records)
    cached = sum(int(record.get("cached_input_tokens", 0)) for record in records)
    output = sum(int(record.get("output_tokens", 0)) for record in records)
    reasoning_values = [
        record.get("reasoning_tokens")
        for record in records
        if record.get("reasoning_tokens") is not None
    ]
    reasoning = (
        sum(cast(int, value) for value in reasoning_values)
        if reasoning_values
        else None
    )
    token_bearing_unknown = any(
        record.get("cost_usd") is None
        and (
            int(record.get("input_tokens", 0))
            or int(record.get("cached_input_tokens", 0))
            or int(record.get("output_tokens", 0))
        )
        for record in records
    )
    cost = None
    if not token_bearing_unknown:
        cost = sum(float(record.get("cost_usd") or 0.0) for record in records)
    return UsageSummary(
        calls=len(records),
        input_tokens=input_tokens,
        cached_input_tokens=cached,
        output_tokens=output,
        reasoning_tokens=reasoning,
        cost_usd=cost,
    )


def _models(records: list[dict[str, Any]]) -> tuple[ModelInfo, ...]:
    seen: set[tuple[str, str]] = set()
    result = []
    for record in records:
        pair = (str(record.get("provider", "")), str(record.get("model", "")))
        if pair not in seen and all(pair):
            seen.add(pair)
            result.append(ModelInfo(provider=pair[0], model=pair[1]))
    return tuple(result)


def _output(
    status: Literal["success", "failure"],
    state: RunState,
    *,
    destination: Path | None = None,
    error: str | None = None,
) -> StageOutput:
    records: list[dict[str, Any]] = []
    if state.usage_path is not None:
        records = read_usage(state.usage_path)[state.usage_start :]
    models = _models(records)
    for report in (state.compilation_report, state.validation_report):
        if report is not None and report["repair_attempts"]:
            model = ModelInfo(
                provider=report["repair_agent"], model=report["repair_model"]
            )
            if model not in models:
                models += (model,)
    return StageOutput(
        status=status,
        stage_id=STAGE_ID,
        stage_version=STAGE_VERSION,
        outputs=OutputDestinations(
            rust_project=destination if status == "success" else None
        ),
        config_used=state.config_used,
        models=models,
        usage=_usage_summary(records),
        prompts=tuple(
            PromptUse(id=prompt_id, version=PROMPT_VERSION)
            for prompt_id in sorted(state.prompts_used)
        ),
        metrics=state.metrics.to_dict(),
        logs=state.logs,
        metadata=(
            {"compilation_repair": state.compilation_report}
            if state.compilation_report is not None
            else {}
        ),
        error=error,
    )


def _validate_validator_response(value: dict[str, Any]) -> str:
    def require_exact_keys(
        object_name: str, actual: dict[str, Any], expected: set[str]
    ) -> None:
        if set(actual) != expected:
            raise StageFailure(
                f"validator {object_name} must contain exactly {sorted(expected)}"
            )

    def require_text(object_name: str, field: str, item: dict[str, Any]) -> None:
        if not isinstance(item.get(field), str):
            raise StageFailure(f"validator {object_name}.{field} must be a string")

    status = value.get("status")
    if not isinstance(status, str) or status not in {
        "valid",
        "invalid",
        "setup_error",
    }:
        raise StageFailure(f"unknown validator response status {status!r}")
    if status == "valid":
        require_exact_keys("valid response", value, {"status"})
        return status
    if status == "setup_error":
        error = value.get("error")
        require_exact_keys("setup_error response", value, {"status", "error"})
        if not isinstance(error, dict):
            raise StageFailure("validator setup_error.error must be an object")
        require_exact_keys("setup_error.error", error, {"code", "message"})
        require_text("setup_error.error", "code", error)
        require_text("setup_error.error", "message", error)
        raise StageFailure(f"validator setup_error: {error!r}")
    require_exact_keys("invalid response", value, {"status", "failures"})
    failures = value.get("failures")
    if not isinstance(failures, list) or not failures:
        raise StageFailure(
            "validator invalid response failures must be a nonempty array"
        )
    for failure_index, failure in enumerate(failures):
        object_name = f"failure[{failure_index}]"
        if not isinstance(failure, dict):
            raise StageFailure(f"validator {object_name} must be an object")
        require_exact_keys(
            object_name, failure, {"id", "name", "failed_snippet", "errors"}
        )
        item_id = failure.get("id")
        name = failure.get("name")
        if item_id is None or name is None:
            if item_id is not None or name is not None:
                raise StageFailure(
                    f"validator {object_name}.id and .name must both be null "
                    "or both identify a function"
                )
        elif (
            isinstance(item_id, bool)
            or not isinstance(item_id, int)
            or item_id < 0
            or item_id > 2**64 - 1
            or not isinstance(name, str)
        ):
            raise StageFailure(
                f"validator {object_name}.id and .name must identify a function"
            )
        require_text(object_name, "failed_snippet", failure)
        errors = failure.get("errors")
        if not isinstance(errors, list) or not errors:
            raise StageFailure(
                f"validator {object_name}.errors must be a nonempty array"
            )
        for error_index, error in enumerate(errors):
            error_name = f"{object_name}.errors[{error_index}]"
            if not isinstance(error, dict):
                raise StageFailure(f"validator {error_name} must be an object")
            require_exact_keys(error_name, error, {"code", "message"})
            require_text(error_name, "code", error)
            require_text(error_name, "message", error)
    return status


def _record_untracked_response(
    tracker: UsageTracker,
    before: int,
    request: Any,
    response: Response,
) -> None:
    if tracker.record_count == before:
        tracker.record(
            metadata=request.metadata,
            provider=response.provider,
            model=response.model,
            usage=response.usage,
            latency_s=response.latency_s,
            finish_reason=response.finish_reason,
        )


def _load_replacement_statement_pairs(
    path: Path,
    members: tuple[int, ...],
    records_by_id: dict[int, ItemRecord],
    views_by_id: dict[int, SkeletonView],
) -> tuple[ReplacementStatementPair, ...]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise StageFailure(
            f"replacement statement-pairs sidecar is malformed JSON: {exc}"
        ) from exc
    if not isinstance(value, dict) or set(value) != {"statements"}:
        raise StageFailure(
            "replacement statement-pairs sidecar must contain exactly ['statements']"
        )
    statements = value["statements"]
    if not isinstance(statements, list):
        raise StageFailure(
            "replacement statement-pairs sidecar statements must be an array"
        )
    expected: dict[tuple[int, int], str] = {
        (item_id, label): records_by_id[item_id].path
        for item_id in members
        for label in views_by_id[item_id].report_labels
    }
    result: list[ReplacementStatementPair] = []
    previous: tuple[int, int] | None = None
    for index, statement in enumerate(statements):
        where = f"replacement statement-pairs sidecar statements[{index}]"
        if not isinstance(statement, dict) or set(statement) != {
            "item_id",
            "path",
            "label",
            "after_statement",
        }:
            raise StageFailure(
                f"{where} must contain exactly "
                "['after_statement', 'item_id', 'label', 'path']"
            )
        item_id = statement["item_id"]
        if (
            isinstance(item_id, bool)
            or not isinstance(item_id, int)
            or not 0 <= item_id <= 2**64 - 1
        ):
            raise StageFailure(f"{where}.item_id must be in the u64 range")
        label = statement["label"]
        if (
            isinstance(label, bool)
            or not isinstance(label, int)
            or not 0 <= label <= 2**32 - 1
        ):
            raise StageFailure(f"{where}.label must be in the u32 range")
        function_path = statement["path"]
        if (
            not isinstance(function_path, str)
            or not function_path
            or "\r" in function_path
            or "\n" in function_path
        ):
            raise StageFailure(f"{where}.path must be a nonempty single-line string")
        after_statement = statement["after_statement"]
        if (
            not isinstance(after_statement, str)
            or not after_statement
            or "\r" in after_statement
            or after_statement.endswith("\n")
        ):
            raise StageFailure(
                f"{where}.after_statement must be nonempty, contain no carriage "
                "return, and have no trailing newline"
            )
        key = (item_id, label)
        if previous is not None and key <= previous:
            detail = "duplicate" if key == previous else "out of order"
            raise StageFailure(
                f"replacement statement-pairs sidecar key {key} is {detail}"
            )
        previous = key
        if expected.get(key) != function_path:
            raise StageFailure(
                f"replacement statement-pairs sidecar item/path is outside the "
                f"current group request: {item_id}:{function_path}"
            )
        result.append(
            ReplacementStatementPair(
                item_id=item_id,
                path=function_path,
                label=label,
                after_statement=after_statement,
            )
        )
    actual_keys = {(entry.item_id, entry.label) for entry in result}
    if actual_keys != set(expected):
        missing = sorted(set(expected) - actual_keys)
        extra = sorted(actual_keys - set(expected))
        raise StageFailure(
            "replacement statement-pairs sidecar labels do not exactly match "
            f"the current group request; missing={missing}, extra={extra}"
        )
    return tuple(result)


def _load_and_validate_replacement_metadata(
    path: Path,
    candidate: Path,
    statement_pairs: Path,
    observation_source: Path,
    members: tuple[int, ...],
    records_by_id: dict[int, ItemRecord],
    views_by_id: dict[int, SkeletonView],
    frozen: Path,
) -> ReplacementMetadata:
    try:
        metadata = load_replacement_metadata(path.read_text(encoding="utf-8"))
    except ObservationError as exc:
        raise StageFailure(f"invalid replacement observation metadata: {exc}") from exc
    if not set(metadata.unfilled_stub_items).issubset(members):
        raise StageFailure(
            "replacement metadata unfilled_stub_items contains a non-current item"
        )
    if (
        metadata.frozen_project_sha256
        != hashlib.sha256(frozen.read_bytes()).hexdigest()
    ):
        raise StageFailure(
            "replacement metadata frozen_project_sha256 differs from frozen project"
        )
    expected_dependencies = tuple(
        CallableCorrespondence(record.id, record.path, record.path, None)
        for record in sorted(records_by_id.values(), key=lambda record: record.id)
        if record.is_function and record.id not in members
    )
    if metadata.accepted_correspondence:
        raise StageFailure(
            "independent group metadata cannot contain accepted dependencies"
        )
    if metadata.dependency_correspondence != expected_dependencies:
        raise StageFailure(
            "replacement metadata dependency_correspondence differs from frozen interface"
        )
    if tuple(stub.item_id for stub in metadata.source_stubs) != tuple(
        sorted((*members, *(record.item_id for record in expected_dependencies)))
    ):
        raise StageFailure(
            "replacement metadata source_stubs do not cover the original interface"
        )
    companions = (
        ("candidate_sha256", candidate, "candidate"),
        ("statement_pairs_sha256", statement_pairs, "statement-pairs sidecar"),
        ("observation_source_sha256", observation_source, "observation source"),
    )
    for field_name, companion, display in companions:
        actual = hashlib.sha256(companion.read_bytes()).hexdigest()
        if getattr(metadata, field_name) != actual:
            raise StageFailure(
                f"replacement metadata {field_name} does not match {display} bytes"
            )
    if len(metadata.new_correspondence) != len(metadata.current_items):
        raise StageFailure("replacement metadata current/new record counts differ")
    for index, (new, current) in enumerate(
        zip(metadata.new_correspondence, metadata.current_items, strict=True)
    ):
        for field_name in (
            "item_id",
            "logical_path",
            "implementation_path",
            "wrapper_path",
        ):
            if getattr(new, field_name) != getattr(current, field_name):
                raise StageFailure(
                    f"replacement metadata current_items[{index}].{field_name} "
                    f"disagrees with new_correspondence[{index}].{field_name}"
                )
    expected_order = tuple(sorted(members))
    if (
        tuple(record.item_id for record in metadata.new_correspondence)
        != expected_order
        or tuple(record.item_id for record in metadata.current_items) != expected_order
    ):
        raise StageFailure("replacement metadata records do not preserve request order")
    for index, (new, current) in enumerate(
        zip(metadata.new_correspondence, metadata.current_items, strict=True)
    ):
        expected = records_by_id[new.item_id]
        if (
            new.logical_path != expected.path
            or new.implementation_path != expected.path
        ):
            raise StageFailure(
                f"replacement metadata item {new.item_id} paths do not match requested path {expected.path}"
            )
        expected_labels = views_by_id[new.item_id].transform_labels
        if current.transform_labels != expected_labels:
            raise StageFailure(
                f"replacement metadata current_items[{index}].transform_labels "
                f"does not equal {list(expected_labels)}"
            )
    all_records = (
        *metadata.accepted_correspondence,
        *metadata.dependency_correspondence,
        *metadata.new_correspondence,
    )
    categories: dict[str, list[tuple[str, int]]] = {
        "logical_path": [
            (record.logical_path, record.item_id) for record in all_records
        ],
        "implementation_path": [
            (record.implementation_path, record.item_id) for record in all_records
        ],
        "wrapper_path": [
            (record.wrapper_path, record.item_id)
            for record in all_records
            if record.wrapper_path is not None
        ],
        "source_copy_path": [
            (record.source_copy_path, record.item_id)
            for record in metadata.current_items
        ],
    }
    item_ids: set[int] = set()
    for record in all_records:
        if record.item_id in item_ids:
            raise StageFailure(
                f"replacement metadata has duplicate item_id {record.item_id}"
            )
        item_ids.add(record.item_id)
        if record.wrapper_path is not None:
            raise StageFailure("additive correspondence cannot contain a wrapper path")
    callables_by_id = {record.item_id: record for record in all_records}
    for stub in metadata.source_stubs:
        callable_record = callables_by_id.get(stub.item_id)
        if callable_record is None:
            raise StageFailure(
                f"replacement metadata source stub {stub.item_id} is not a callable item"
            )
        module, _, name = callable_record.logical_path.rpartition("::")
        stub_module, _, stub_name = stub.path.rpartition("::")
        expected_name = f"__proctor_source_stub_{name.removeprefix('r#')}"
        suffix = stub_name.removeprefix(f"{expected_name}_")
        if stub_module != module or not (
            stub_name == expected_name
            or (
                stub_name.startswith(f"{expected_name}_")
                and suffix.isascii()
                and suffix.isdigit()
            )
        ):
            raise StageFailure(
                f"replacement metadata source stub {stub.item_id} has wrong path"
            )
    categories["source_stub_path"] = [
        (stub.path, stub.item_id) for stub in metadata.source_stubs
    ]
    for category, values in categories.items():
        seen: set[str] = set()
        for value, _item_id in values:
            if value in seen:
                raise StageFailure(
                    f"replacement metadata has duplicate {category} {value}"
                )
            seen.add(value)
    path_roles: dict[str, tuple[str, int]] = {}
    for category, values in categories.items():
        for value, item_id in values:
            previous = path_roles.get(value)
            if previous is not None and not (
                previous[0] == "logical_path"
                and category == "implementation_path"
                and previous[1] == item_id
            ):
                raise StageFailure(
                    f"replacement metadata path {value} is used as both "
                    f"{previous[0]} and {category}"
                )
            path_roles.setdefault(value, (category, item_id))
    return metadata


def _accept_statement_pairs(
    pairs: tuple[ReplacementStatementPair, ...],
    records_by_id: dict[int, ItemRecord],
    views_by_id: dict[int, SkeletonView],
    accumulator: dict[tuple[int, int], AcceptedStatementPair],
) -> None:
    for pair in pairs:
        key = (pair.item_id, pair.label)
        if key in accumulator:
            raise StageFailure(
                f"duplicate accepted statement-pair key {pair.item_id}:{pair.label}"
            )
        metadata = next(
            (
                statement
                for statement in views_by_id[pair.item_id].statement_pair_metadata
                if statement.label == pair.label
            ),
            None,
        )
        if metadata is None:
            raise StageFailure(
                f"missing immutable statement metadata for {pair.item_id}:{pair.label}"
            )
        accumulator[key] = AcceptedStatementPair(
            item_id=pair.item_id,
            path=pair.path,
            metadata=metadata,
            after_statement=pair.after_statement,
        )


_TYPE_WHITESPACE = re.compile(r"[ \t\r\n\f]+")


def _code_value(value: str) -> str:
    if "\r" in value or "\n" in value:
        raise StageFailure("single-line report code value contains a newline")
    escaped = value
    for source, replacement in (
        ("&", "&amp;"),
        ("<", "&lt;"),
        (">", "&gt;"),
        ("|", "&#124;"),
        ("`", "&#96;"),
        ("\\", "&#92;"),
    ):
        escaped = escaped.replace(source, replacement)
    return f"<code>{escaped}</code>"


def _type_code_value(value: str) -> str:
    return _code_value(_TYPE_WHITESPACE.sub(" ", value).strip(" "))


def _rust_fence(snippet: str) -> str:
    longest = max(
        (len(match.group(0)) for match in re.finditer(r"`+", snippet)), default=0
    )
    fence = "`" * max(3, longest + 1)
    return f"{fence}rust\n{snippet}\n{fence}"


def _origin_text(variable: PointerVariableMetadata) -> str:
    if variable.origin.kind == "parameter":
        return f"parameter {variable.origin.value}"
    return f"local statement {variable.origin.value}"


def _pointer_variable_section(metadata: StatementPairMetadata) -> str:
    rows = metadata.pointer_variables
    pieces = ["#### Pointer variables"]
    if not metadata.pointer_variables_complete:
        pieces.append(
            "> **Warning:** Pointer-variable metadata is incomplete because Crat "
            "could not\n> resolve every possible binding occurrence in this source "
            "statement."
        )
    if rows:
        table = [
            "| Variable | Origin | Before type | Selected target type | Before type inferred |",
            "| --- | --- | --- | --- | --- |",
        ]
        table.extend(
            "| "
            + " | ".join(
                (
                    _code_value(variable.name),
                    _code_value(_origin_text(variable)),
                    _type_code_value(variable.before_type),
                    _type_code_value(variable.selected_target_type),
                    "yes" if variable.before_type_is_inferred else "no",
                )
            )
            + " |"
            for variable in rows
        )
        pieces.append("\n".join(table))
    elif metadata.pointer_variables_complete:
        pieces.append(
            "_No existing source raw-pointer parameter or simple local binding "
            "appears in\nthis statement._"
        )
    else:
        pieces.append(
            "_No eligible pointer-variable binding could be resolved for this "
            "statement._"
        )
    return "\n\n".join(pieces)


def _render_statement_pairs(
    pairs: dict[tuple[int, int], AcceptedStatementPair],
) -> str:
    introduction = (
        "# Before/After Statement Pairs\n\n"
        "This report contains build-accepted local-transformation statement pairs."
    )
    if not pairs:
        return introduction + "\n\n_No statements required local transformation._\n"
    sections = [introduction]
    previous_item: int | None = None
    for key in sorted(pairs):
        pair = pairs[key]
        if pair.item_id != previous_item:
            sections.append(f"## Item {pair.item_id}: {_code_value(pair.path)}")
            previous_item = pair.item_id
        sections.append(
            "\n\n".join(
                (
                    f"### Statement {pair.metadata.label}",
                    "#### Before",
                    _rust_fence(pair.metadata.before_statement),
                    "#### After",
                    _rust_fence(pair.after_statement),
                    _pointer_variable_section(pair.metadata),
                )
            )
        )
    return "\n\n".join(sections) + "\n"


def _remove_exact_output(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        raise OSError(f"cannot clean up unexpected output node: {path}")


def _remove_exact_report(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        raise OSError(f"cannot clean up unexpected report node: {path}")


def _remove_published_artifact_if_owned(
    path: Path, identity: tuple[int, int] | None
) -> None:
    if identity is None:
        return
    try:
        current = os.lstat(path)
    except FileNotFoundError:
        return
    if (current.st_dev, current.st_ino) == identity:
        _remove_exact_report(path)


def _statistics_json(state: RunState) -> str:
    counts = {
        "preserve": 0,
        "preserve_shell": 0,
        "rule_applied": 0,
        "transform": 0,
        "mechanical": 0,
    }

    def count(nodes: tuple[StatementDisposition, ...]) -> None:
        for node in nodes:
            counts[node.disposition] += 1
            count(node.children)

    for view in state.accepted_views.values():
        count(view.statement_dispositions)

    statistics = {
        "function_scc_count": state.metrics.scc_count,
        "llm_transformation_calls": (
            state.metrics.llm_generation_calls - state.metrics.repair_calls
        ),
        "llm_repair_calls": state.metrics.repair_calls,
        "llm_unstructured_repair_calls": state.metrics.unstructured_repair_calls,
        "unstructured_group_count": state.metrics.unstructured_group_count,
        "statements": {
            "total": sum(counts.values()),
            **counts,
        },
    }
    return json.dumps(statistics, indent=2) + "\n"


def _publish_final_outputs(
    current: Path,
    destination: Path,
    report_path: Path,
    report: str,
    observations_path: Path | None = None,
    observations: str | Path = (
        '{\n  "schema_version": 1,\n  "observations": [],\n'
        '  "printf_observations": []\n}\n'
    ),
    statistics_path: Path | None = None,
    statistics: str = (
        '{\n  "function_scc_count": 0,\n'
        '  "llm_transformation_calls": 0,\n  "llm_repair_calls": 0,\n'
        '  "llm_unstructured_repair_calls": 0,\n  "unstructured_group_count": 0,\n'
        '  "statements": {\n    "total": 0,\n    "preserve": 0,\n'
        '    "preserve_shell": 0,\n    "rule_applied": 0,\n'
        '    "transform": 0,\n    "mechanical": 0\n  }\n}\n'
    ),
    validation: str | None = None,
) -> None:
    observations_path = observations_path or report_path.with_name("observations.json")
    statistics_path = statistics_path or report_path.with_name("statistics.json")
    validation_path = report_path.with_name("test-validation.json")
    report_temporary: Path | None = None
    observations_temporary: Path | None = None
    statistics_temporary: Path | None = None
    validation_temporary: Path | None = None
    destination_created = False
    report_published = False
    observations_published = False
    statistics_published = False
    validation_published = False
    report_identity: tuple[int, int] | None = None
    observations_identity: tuple[int, int] | None = None
    statistics_identity: tuple[int, int] | None = None
    validation_identity: tuple[int, int] | None = None

    def mark_destination_created() -> None:
        nonlocal destination_created
        destination_created = True

    try:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            dir=report_path.parent,
            prefix=f".{report_path.name}.",
            suffix=".tmp",
        )
        report_temporary = Path(temporary_name)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as output:
            output.write(report)
        observations_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            dir=observations_path.parent,
            prefix=f".{observations_path.name}.",
            suffix=".tmp",
        )
        observations_temporary = Path(temporary_name)
        if isinstance(observations, Path):
            os.close(descriptor)
            shutil.copyfile(observations, observations_temporary)
        else:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as output:
                output.write(observations)
        statistics_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            dir=statistics_path.parent,
            prefix=f".{statistics_path.name}.",
            suffix=".tmp",
        )
        statistics_temporary = Path(temporary_name)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as output:
            output.write(statistics)
        if validation is not None:
            descriptor, temporary_name = tempfile.mkstemp(
                dir=validation_path.parent,
                prefix=f".{validation_path.name}.",
                suffix=".tmp",
            )
            validation_temporary = Path(temporary_name)
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as output:
                output.write(validation)
        _copy_final(current, destination, mark_destination_created)
        temporary_stat = os.lstat(report_temporary)
        report_identity = (temporary_stat.st_dev, temporary_stat.st_ino)
        os.replace(report_temporary, report_path)
        report_temporary = None
        report_published = True
        temporary_stat = os.lstat(observations_temporary)
        observations_identity = (temporary_stat.st_dev, temporary_stat.st_ino)
        os.replace(observations_temporary, observations_path)
        observations_temporary = None
        observations_published = True
        temporary_stat = os.lstat(statistics_temporary)
        statistics_identity = (temporary_stat.st_dev, temporary_stat.st_ino)
        os.replace(statistics_temporary, statistics_path)
        statistics_temporary = None
        statistics_published = True
        if validation_temporary is not None:
            temporary_stat = os.lstat(validation_temporary)
            validation_identity = (temporary_stat.st_dev, temporary_stat.st_ino)
            os.replace(validation_temporary, validation_path)
            validation_temporary = None
            validation_published = True
    except Exception as primary:
        cleanup_errors: list[str] = []
        cleanup_targets = [
            (report_temporary, _remove_exact_report),
            (observations_temporary, _remove_exact_report),
            (statistics_temporary, _remove_exact_report),
            (validation_temporary, _remove_exact_report),
        ]
        if validation_published:
            cleanup_targets.append(
                (
                    validation_path,
                    lambda path: _remove_published_artifact_if_owned(
                        path, validation_identity
                    ),
                )
            )
        if statistics_published:
            cleanup_targets.append(
                (
                    statistics_path,
                    lambda path: _remove_published_artifact_if_owned(
                        path, statistics_identity
                    ),
                )
            )
        if observations_published:
            cleanup_targets.append(
                (
                    observations_path,
                    lambda path: _remove_published_artifact_if_owned(
                        path, observations_identity
                    ),
                )
            )
        if report_published:
            cleanup_targets.append(
                (
                    report_path,
                    lambda path: _remove_published_artifact_if_owned(
                        path, report_identity
                    ),
                )
            )
        if destination_created:
            cleanup_targets.append((destination, _remove_exact_output))
        for path, remover in cleanup_targets:
            if path is None:
                continue
            try:
                remover(path)
            except OSError as cleanup:
                cleanup_errors.append(f"{path}: {cleanup}")
        detail = (
            f"; cleanup failures: {'; '.join(cleanup_errors)}" if cleanup_errors else ""
        )
        raise StageFailure(
            f"failed to publish final transformation outputs: "
            f"{type(primary).__name__}: {primary}{detail}"
        ) from primary


@contextmanager
def _replacement_attempt_outputs(paths: tuple[Path, ...]) -> Iterator[None]:
    primary: BaseException | None = None
    try:
        yield
    except BaseException as exc:
        primary = exc
        raise
    finally:
        cleanup_errors: list[str] = []
        for path in paths:
            try:
                if path.is_symlink() or path.is_file():
                    path.unlink()
                elif path.exists():
                    raise OSError(
                        f"attempt output is not a regular file or symlink: {path}"
                    )
            except OSError as exc:
                cleanup_errors.append(f"{path}: {exc}")
        if cleanup_errors:
            detail = "; ".join(cleanup_errors)
            if primary is None:
                raise StageFailure(
                    f"failed to clean replacement attempt outputs: {detail}"
                )
            raise StageFailure(
                f"{type(primary).__name__}: {primary}; cleanup failures: {detail}"
            ) from primary


def _load_unstructured_candidate(
    path: Path,
    members: tuple[int, ...],
    records_by_id: dict[int, ItemRecord],
    frozen: Path,
) -> UnstructuredReplacement | UnstructuredFailure:
    result = load_unstructured_replacement(path.read_text(encoding="utf-8"))
    if isinstance(result, UnstructuredFailure):
        return result
    if result.frozen_project_sha256 != hashlib.sha256(frozen.read_bytes()).hexdigest():
        raise StageFailure("unstructured frozen project digest mismatch")
    if (
        result.candidate_sha256
        != hashlib.sha256(result.source.encode("utf-8")).hexdigest()
    ):
        raise StageFailure("unstructured candidate source digest mismatch")
    expected = tuple(
        CallableCorrespondence(
            item_id, records_by_id[item_id].path, records_by_id[item_id].path, None
        )
        for item_id in sorted(members)
    )
    if result.new_correspondence != expected:
        raise StageFailure(
            "unstructured candidate identities differ from the requested group"
        )
    return result


def _extract_transformation(
    response: str,
    base: str | None,
    workdir: Path,
    exchange_dir: Path | None,
) -> Extraction:
    if base is None:
        extraction = extract_code_block(response)
    else:
        (workdir / "repair-base.rs").write_text(base, encoding="utf-8")
        if exchange_dir is not None:
            (exchange_dir / "repair-base.rs").write_text(base, encoding="utf-8")
        try:
            extraction = Extraction(apply_patch(base, response), None, None)
        except PatchError as error:
            diagnostics = str(error)
            (workdir / "last-failed-patch.txt").write_text(response, encoding="utf-8")
            (workdir / "patch-diagnostics.txt").write_text(
                diagnostics, encoding="utf-8"
            )
            extraction = Extraction(None, response, diagnostics)
    if exchange_dir is not None and extraction.candidate is not None:
        (exchange_dir / "transformation.rs").write_text(
            extraction.candidate, encoding="utf-8"
        )
    return extraction


def _load_retained_functions(
    path: Path, members: tuple[int, ...], frozen: Path
) -> tuple[str, tuple[int, ...]]:
    result = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(result, dict) or set(result) != {
        "source",
        "stubbed_items",
        "candidate_sha256",
        "frozen_project_sha256",
    }:
        raise StageFailure("invalid retained functions response")
    source = result["source"]
    stubs = result["stubbed_items"]
    if not isinstance(source, str) or not source:
        raise StageFailure("retained functions source must be a nonempty string")
    if (
        not isinstance(stubs, list)
        or any(type(item) is not int for item in stubs)
        or stubs != sorted(set(stubs))
        or not set(stubs).issubset(members)
    ):
        raise StageFailure("invalid retained function stub identities")
    if result["candidate_sha256"] != hashlib.sha256(source.encode()).hexdigest():
        raise StageFailure("retained candidate source digest mismatch")
    if (
        result["frozen_project_sha256"]
        != hashlib.sha256(frozen.read_bytes()).hexdigest()
    ):
        raise StageFailure("retained frozen project digest mismatch")
    return source, tuple(stubs)


def _retain_group(
    members: tuple[int, ...],
    transformations: list[str],
    diagnostics: str,
    *,
    workdir: Path,
    frozen: Path,
    tools: Any,
    state: RunState,
) -> None:
    request = workdir / "retained-request.json"
    output = workdir / "retained-functions.json"
    write_json(request, {"members": list(members), "transformations": transformations})
    tools.retain_functions(frozen, request, output)
    source, stubs = _load_retained_functions(output, members, frozen)
    (workdir / "accepted.rs").write_text(source, encoding="utf-8")
    (workdir / "retained-diagnostics.txt").write_text(diagnostics, encoding="utf-8")
    state.retained_groups.add(members)
    state.stubbed_items.update(stubs)
    state.metrics.retained_functions += len(members)


def _prepare_unstructured(
    members: tuple[int, ...],
    records_by_id: dict[int, ItemRecord],
    transformations: list[str],
    *,
    frozen: Path,
    workdir: Path,
    tools: Any,
) -> tuple[list[dict[str, Any]], str | None]:
    preparation_request = workdir / "unstructured-preparation-request.json"
    preparation_output = workdir / "unstructured-preparation.json"
    write_json(
        preparation_request,
        {"members": list(members), "transformations": transformations},
    )
    tools.prepare_unstructured(frozen, preparation_request, preparation_output)
    prepared = json.loads(preparation_output.read_text(encoding="utf-8"))
    if not isinstance(prepared, dict) or set(prepared) != {"targets", "candidate"}:
        raise StageFailure("invalid unstructured preparation response")
    targets = prepared["targets"]
    if not isinstance(targets, list) or len(targets) != len(members):
        raise StageFailure(
            "unstructured preparation must cover exactly the requested group"
        )
    for item_id, target in zip(sorted(members), targets, strict=True):
        record = records_by_id[item_id]
        if (
            not isinstance(target, dict)
            or set(target) != {"id", "path", "name", "source", "signature"}
            or isinstance(target["id"], bool)
            or not isinstance(target["id"], int)
            or target["id"] != item_id
            or target["path"] != record.path
            or target["name"] != record.name
            or target["signature"] != record.target_signature
            or not isinstance(target["source"], str)
            or not target["source"]
        ):
            raise StageFailure(
                "unstructured preparation target differs from the frozen interface"
            )
    transformation = prepared["candidate"]
    if transformation is not None and not isinstance(transformation, str):
        raise StageFailure(
            "unstructured preparation candidate must be a string or null"
        )
    return targets, transformation or None


def _process_unstructured_group(
    members: tuple[int, ...],
    records_by_id: dict[int, ItemRecord],
    *,
    transformations: list[str],
    stage_input: StageInput,
    current: Path,
    analysis: Path,
    frozen: Path,
    library_source: Path,
    workdir: Path,
    tools: Any,
    client: Any,
    tracker: UsageTracker,
    exchange_root: Path | None,
    max_repairs: int,
    state: RunState,
    initial_diagnostics: str | None = None,
    direct: bool = False,
) -> None:
    if initial_diagnostics is not None and max_repairs == 0:
        _retain_group(
            members,
            transformations,
            initial_diagnostics,
            workdir=workdir,
            frozen=frozen,
            tools=tools,
            state=state,
        )
        return
    targets, transformation = _prepare_unstructured(
        members,
        records_by_id,
        transformations,
        frozen=frozen,
        workdir=workdir,
        tools=tools,
    )
    target_text = "\n\n".join(
        f"### Function `{target['name']}`\n\nSource:\n```rust\n{target['source']}\n```\n"
        f"Target signature:\n```rust\n{target['signature']}\n```"
        for target in targets
    )
    context, _ = dependency_context(members, records_by_id, limit=CONTEXT_LIMIT)
    printf_guidance = render_printf_guidance(
        (
            specifier
            for item_id in members
            for specifier in records_by_id[item_id].printf_format_specifiers
        ),
        unstructured=True,
    )
    latest_failed = transformation
    if initial_diagnostics is not None:
        transformation = None
    stub_base = "\n\n".join(
        f"{target['signature']} {{ todo!() }}" for target in targets
    )
    diagnostics = initial_diagnostics
    patch_failure: tuple[str, str] | None = None
    seen_results: dict[str, int] = {}
    calls = 0
    call_limit = max_repairs + int(direct)
    response_path = workdir / "unstructured-response.json"
    while True:
        if transformation is None:
            if calls == call_limit:
                _retain_group(
                    members,
                    transformations,
                    diagnostics or "unstructured repair limit reached",
                    workdir=workdir,
                    frozen=frozen,
                    tools=tools,
                    state=state,
                )
                return
            calls += 1
            base = latest_failed or stub_base
            rendered = render_prompt(
                PromptRenderInput(
                    dependency_context=context,
                    transformation_targets=target_text,
                    repair_base=base,
                    patch_failure=patch_failure,
                    diagnostics=diagnostics,
                    use_xj_scanf_guidance=_uses_xj_scanf_guidance(
                        members, records_by_id
                    ),
                    libc_guidance=_libc_guidance(members, records_by_id),
                    printf_guidance=printf_guidance,
                    proctor_libc_call_guidance=_proctor_libc_call_guidance(
                        members, records_by_id
                    ),
                    foreign_static_guidance=_foreign_static_guidance(
                        members, records_by_id
                    ),
                    unstructured=True,
                )
            )
            request = llm_request(rendered, run_id=stage_input.run_id, members=members)
            exchange_dir = None
            if exchange_root is not None:
                group = "_".join(map(str, sorted(members)))
                exchange_dir = (
                    exchange_root / f"group-{group}" / f"unstructured-{calls:02d}"
                )
                exchange_dir.mkdir(parents=True, exist_ok=True)
                (exchange_dir / "prompt.md").write_text(rendered.text, encoding="utf-8")
            state.prompts_used.add(rendered.id)
            state.metrics.llm_generation_calls += 1
            if not direct or calls > 1:
                state.metrics.repair_calls += 1
                state.metrics.unstructured_repair_calls += 1
            before = tracker.record_count
            started = time.monotonic()
            try:
                response = client.complete(request)
            except Exception as exc:
                if tracker.record_count == before:
                    tracker.record(
                        metadata=request.metadata,
                        provider=str(
                            stage_input.framework.llm.get("provider", "unknown")
                        ),
                        model=str(stage_input.framework.llm.get("model", "")),
                        usage=None,
                        latency_s=time.monotonic() - started,
                        finish_reason="error",
                        error=f"{type(exc).__name__}: {exc}",
                    )
                raise
            _record_untracked_response(tracker, before, request, response)
            if exchange_dir is not None:
                (exchange_dir / "response.md").write_text(
                    response.text, encoding="utf-8"
                )
            extraction = _extract_transformation(
                response.text, base, workdir, exchange_dir
            )
            transformation = extraction.candidate
            if transformation is None:
                state.metrics.structural_failures += 1
                patch_failure = (response.text, extraction.diagnostics or "")
                continue
            patch_failure = None
            if transformation in seen_results:
                (workdir / "last-failed-transformation.txt").write_text(
                    transformation, encoding="utf-8"
                )
                _retain_group(
                    members,
                    transformations,
                    diagnostics or "unstructured transformation repeated",
                    workdir=workdir,
                    frozen=frozen,
                    tools=tools,
                    state=state,
                )
                return
            seen_results[transformation] = calls
        else:
            seen_results[transformation] = 0
        transformations.append(transformation)
        request_path = workdir / "unstructured-request.json"
        write_json(
            request_path, {"members": list(members), "transformation": transformation}
        )
        tools.replace_unstructured(
            analysis, current, frozen, request_path, response_path
        )
        result = _load_unstructured_candidate(
            response_path, members, records_by_id, frozen
        )
        if isinstance(result, UnstructuredFailure):
            state.metrics.structural_failures += 1
            latest_failed = (
                result.failed_transformation
                if result.failed_transformation is not None
                else transformation
            )
            diagnostics = result.diagnostics
        else:
            if state.skip_compilation:
                _retain_group(
                    members,
                    transformations,
                    "initial template compilation deferred",
                    workdir=workdir,
                    frozen=frozen,
                    tools=tools,
                    state=state,
                )
                return
            candidate = workdir / "unstructured-candidate.rs"
            with _replacement_attempt_outputs((candidate,)):
                candidate.write_text(result.source, encoding="utf-8")
                state.metrics.cargo_builds += 1
                build = install_candidate_transaction(
                    library_source,
                    candidate,
                    workdir / "rollback",
                    lambda: tools.cargo_build(current, library_only=True),
                )
            if build.returncode == 0:
                if (
                    hashlib.sha256(library_source.read_bytes()).hexdigest()
                    != result.candidate_sha256
                ):
                    raise StageFailure(
                        "successful cargo build changed unstructured candidate source bytes"
                    )
                shutil.copyfile(library_source, workdir / "accepted.rs")
                shutil.copyfile(response_path, workdir / "accepted-unstructured.json")
                state.unstructured_groups.add(members)
                state.metrics.unstructured_group_count += 1
                return
            state.metrics.compilation_failures += 1
            latest_failed = transformation
            diagnostics = f"cargo build --lib stdout:\n{build.stdout}\ncargo build --lib stderr:\n{build.stderr}"
            (workdir / "compiler-diagnostics.txt").write_text(
                diagnostics, encoding="utf-8"
            )
        (workdir / "last-failed-transformation.txt").write_text(
            transformation, encoding="utf-8"
        )
        (workdir / "unstructured-diagnostics.txt").write_text(
            diagnostics, encoding="utf-8"
        )
        transformation = None


def _process_group(
    members: tuple[int, ...],
    records_by_id: dict[int, ItemRecord],
    *,
    stage_input: StageInput,
    current: Path,
    analysis: Path,
    frozen: Path,
    library_source: Path,
    workdir: Path,
    tools: Any,
    client: Any,
    tracker: UsageTracker,
    exchange_root: Path | None,
    max_repairs: int,
    max_unstructured_repairs: int,
    state: RunState,
    failures: tuple[CompilationFailure, ...] = (),
) -> CompilationFailure | None:
    if records_by_id[members[0]].unstructured:
        _process_unstructured_group(
            members,
            records_by_id,
            transformations=[],
            stage_input=stage_input,
            current=current,
            analysis=analysis,
            frozen=frozen,
            library_source=library_source,
            workdir=workdir,
            tools=tools,
            client=client,
            tracker=tracker,
            exchange_root=exchange_root,
            max_repairs=max_unstructured_repairs,
            state=state,
            direct=True,
        )
        return None
    duplicate_names: dict[str, list[ItemRecord]] = {}
    for item_id in members:
        record = records_by_id[item_id]
        duplicate_names.setdefault(record.name or "", []).append(record)
    duplicates = [values for values in duplicate_names.values() if len(values) > 1]
    if duplicates:
        detail = "; ".join(
            ", ".join(f"{record.id}:{record.path}" for record in values)
            for values in duplicates
        )
        raise StageFailure(f"duplicate function names inside group: {detail}")

    use_xj_scanf_guidance = _uses_xj_scanf_guidance(members, records_by_id)
    libc_guidance = _libc_guidance(members, records_by_id)
    printf_guidance = _printf_guidance(members, records_by_id)
    proctor_libc_call_guidance = _proctor_libc_call_guidance(members, records_by_id)
    foreign_static_guidance = _foreign_static_guidance(members, records_by_id)
    context: str | None = None
    applied_views = {
        item_id: cast(SkeletonView, records_by_id[item_id].applied)
        for item_id in members
    }
    baseline_views = {
        item_id: cast(SkeletonView, records_by_id[item_id].baseline)
        for item_id in members
    }
    active_views = baseline_views if failures else applied_views
    latest_failed = (
        "\n\n".join(failure.transformation for failure in failures)
        if failures
        else None
    )
    latest_diagnostics = (
        "\n\n".join(
            f"Function {failure.item_id}:{records_by_id[failure.item_id].path}:\n"
            f"{failure.diagnostics}"
            for failure in failures
        )
        if failures
        else None
    )
    if failures and not any(
        view.contains_rule_application for view in applied_views.values()
    ):
        _process_unstructured_group(
            members,
            records_by_id,
            transformations=[cast(str, latest_failed)],
            stage_input=stage_input,
            current=current,
            analysis=analysis,
            frozen=frozen,
            library_source=library_source,
            workdir=workdir,
            tools=tools,
            client=client,
            tracker=tracker,
            exchange_root=exchange_root,
            max_repairs=max_unstructured_repairs,
            state=state,
            initial_diagnostics=latest_diagnostics,
        )
        return None
    patch_failure: tuple[str, str] | None = None
    seen_results: dict[str, int] = {}
    transformations: list[str] = [latest_failed] if latest_failed is not None else []
    stopping_reason: str | None = None
    generation = 1 if failures else 0
    mechanical = not any(view.needs_transformation for view in active_views.values())

    while generation <= max_repairs:
        targets = render_transformation_targets(members, records_by_id, active_views)
        if mechanical:
            transformation = "\n\n".join(
                active_views[item_id].skeleton for item_id in sorted(members)
            )
            transformations.append(transformation)
        else:
            if context is None:
                context, _ = dependency_context(
                    members, records_by_id, limit=CONTEXT_LIMIT
                )
            if generation:
                state.metrics.repair_calls += 1
            base = None
            if generation:
                base = latest_failed or "\n\n".join(
                    active_views[item_id].skeleton for item_id in sorted(members)
                )
            rendered = render_prompt(
                PromptRenderInput(
                    dependency_context=context,
                    transformation_targets=targets,
                    repair_base=base,
                    patch_failure=patch_failure,
                    diagnostics=latest_diagnostics,
                    use_xj_scanf_guidance=use_xj_scanf_guidance,
                    libc_guidance=libc_guidance,
                    printf_guidance=printf_guidance,
                    proctor_libc_call_guidance=proctor_libc_call_guidance,
                    foreign_static_guidance=foreign_static_guidance,
                )
            )
            request = llm_request(rendered, run_id=stage_input.run_id, members=members)
            exchange_dir: Path | None = None
            if exchange_root is not None:
                group = "_".join(str(item_id) for item_id in sorted(members))
                exchange_dir = (
                    exchange_root / f"group-{group}" / f"generation-{generation:02d}"
                )
                exchange_dir.mkdir(parents=True, exist_ok=True)
                (exchange_dir / "prompt.md").write_text(rendered.text, encoding="utf-8")
            state.prompts_used.add(rendered.id)
            state.metrics.llm_generation_calls += 1
            before = tracker.record_count
            started = time.monotonic()
            try:
                response = client.complete(request)
            except Exception as exc:
                if tracker.record_count == before:
                    tracker.record(
                        metadata=request.metadata,
                        provider=str(
                            stage_input.framework.llm.get("provider", "unknown")
                        ),
                        model=str(stage_input.framework.llm.get("model", "")),
                        usage=None,
                        latency_s=time.monotonic() - started,
                        finish_reason="error",
                        error=f"{type(exc).__name__}: {exc}",
                    )
                raise
            _record_untracked_response(tracker, before, request, response)
            if exchange_dir is not None:
                (exchange_dir / "response.md").write_text(
                    response.text, encoding="utf-8"
                )
            extraction = _extract_transformation(
                response.text, base, workdir, exchange_dir
            )
            if extraction.candidate is None:
                state.metrics.structural_failures += 1
                if base is not None:
                    patch_failure = (response.text, extraction.diagnostics or "")
                else:
                    latest_diagnostics = extraction.diagnostics
                    (workdir / "last-failed-transformation.txt").write_text(
                        extraction.failed_text or "", encoding="utf-8"
                    )
                    (workdir / "structural-diagnostics.txt").write_text(
                        latest_diagnostics or "", encoding="utf-8"
                    )
                generation += 1
                continue
            patch_failure = None
            transformation = extraction.candidate
            transformations.append(transformation)
            previous_generation = seen_results.get(transformation)
            if previous_generation is not None:
                (workdir / "last-failed-transformation.txt").write_text(
                    transformation, encoding="utf-8"
                )
                stopping_reason = (
                    f"group {','.join(map(str, members))} repeated transformation "
                    f"at generation {generation} (first seen at generation "
                    f"{previous_generation})"
                )
                break
            seen_results[transformation] = generation
            validation_request_path = workdir / "validation-request.json"
            validation_response_path = workdir / "validation-response.json"
            write_json(
                validation_request_path,
                validation_request(
                    members, records_by_id, active_views, transformation
                ),
            )
            raw_response, parsed_response = tools.validate(
                validation_request_path, validation_response_path
            )
            validation_status = _validate_validator_response(parsed_response)
            if validation_status == "invalid":
                state.metrics.structural_failures += 1
                latest_failed = transformation
                latest_diagnostics = raw_response
                (workdir / "last-failed-transformation.txt").write_text(
                    transformation, encoding="utf-8"
                )
                (workdir / "structural-diagnostics.txt").write_text(
                    raw_response, encoding="utf-8"
                )
                generation += 1
                continue

        (workdir / "last-transformation.rs").write_text(
            transformation, encoding="utf-8"
        )
        replacement_request_path = workdir / "replacement-request.json"
        candidate = workdir / "candidate.rs"
        statement_pairs_path = workdir / "replacement-statement-pairs.json"
        observation_source_path = workdir / "replacement-observation.rs"
        observation_metadata_path = workdir / "replacement-observation-metadata.json"
        write_json(
            replacement_request_path,
            replacement_request(
                members,
                records_by_id,
                active_views,
                transformation,
                (),
            ),
        )
        with _replacement_attempt_outputs(
            (
                candidate,
                statement_pairs_path,
                observation_source_path,
                observation_metadata_path,
            )
        ):
            tools.add_functions(
                analysis,
                current,
                replacement_request_path,
                candidate,
                statement_pairs_path,
                observation_source_path,
                observation_metadata_path,
                frozen=frozen,
            )
            statement_pairs = _load_replacement_statement_pairs(
                statement_pairs_path, members, records_by_id, active_views
            )
            metadata = _load_and_validate_replacement_metadata(
                observation_metadata_path,
                candidate,
                statement_pairs_path,
                observation_source_path,
                members,
                records_by_id,
                active_views,
                frozen,
            )
            if metadata.unfilled_stub_items:
                diagnostics = (
                    "Complete all unfilled transformation holes: "
                    + ", ".join(
                        f"{item_id}:{records_by_id[item_id].path}"
                        for item_id in metadata.unfilled_stub_items
                    )
                )
                if mechanical:
                    _retain_group(
                        members,
                        transformations,
                        diagnostics,
                        workdir=workdir,
                        frozen=frozen,
                        tools=tools,
                        state=state,
                    )
                    return
                state.metrics.structural_failures += 1
                latest_failed = transformation
                latest_diagnostics = diagnostics
                (workdir / "last-failed-transformation.txt").write_text(
                    transformation, encoding="utf-8"
                )
                (workdir / "structural-diagnostics.txt").write_text(
                    diagnostics, encoding="utf-8"
                )
                generation += 1
                continue
            if state.skip_compilation:
                _retain_group(
                    members,
                    transformations,
                    "initial template compilation deferred",
                    workdir=workdir,
                    frozen=frozen,
                    tools=tools,
                    state=state,
                )
                return
            state.metrics.cargo_builds += 1
            build = install_candidate_transaction(
                library_source,
                candidate,
                workdir / "rollback",
                lambda: tools.cargo_build(current, library_only=True),
            )
            if build.returncode == 0:
                if (
                    hashlib.sha256(library_source.read_bytes()).hexdigest()
                    != metadata.candidate_sha256
                ):
                    raise StageFailure(
                        "successful cargo build changed candidate source bytes"
                    )
                retained_source = workdir / "accepted.rs"
                shutil.copyfile(library_source, retained_source)
                for path in (
                    statement_pairs_path,
                    observation_source_path,
                    observation_metadata_path,
                ):
                    shutil.copyfile(path, workdir / f"accepted-{path.name}")
                accepted_pairs = dict(state.statement_pairs)
                _accept_statement_pairs(
                    statement_pairs,
                    records_by_id,
                    active_views,
                    accepted_pairs,
                )
                state.statement_pairs = accepted_pairs
                accepted_views = dict(state.accepted_views)
                accepted_views.update(active_views)
                state.accepted_views = accepted_views
                return

        state.metrics.compilation_failures += 1
        diagnostics = (
            f"cargo build --lib stdout:\n{build.stdout}\n"
            f"cargo build --lib stderr:\n{build.stderr}"
        )
        (workdir / "compiler-diagnostics.txt").write_text(diagnostics, encoding="utf-8")
        if mechanical:
            assert len(members) == 1
            return CompilationFailure(members[0], transformation, diagnostics)
        rule_involved = any(
            view.contains_rule_application for view in active_views.values()
        )
        if rule_involved:
            active_views = baseline_views
            seen_results.clear()
            latest_failed = transformation
            latest_diagnostics = diagnostics
            mechanical = False
            generation += 1
            continue
        latest_failed = transformation
        latest_diagnostics = diagnostics
        generation += 1

    stopping_reason = (
        stopping_reason
        or f"group {','.join(map(str, members))} exhausted {max_repairs} repair calls"
    )
    if max_unstructured_repairs:
        (workdir / "structured-stop.txt").write_text(stopping_reason, encoding="utf-8")
        _process_unstructured_group(
            members,
            records_by_id,
            transformations=transformations,
            stage_input=stage_input,
            current=current,
            analysis=analysis,
            frozen=frozen,
            library_source=library_source,
            workdir=workdir,
            tools=tools,
            client=client,
            tracker=tracker,
            exchange_root=exchange_root,
            max_repairs=max_unstructured_repairs,
            state=state,
            initial_diagnostics=latest_diagnostics
            if failures and generation == 1
            else None,
        )
        return
    _retain_group(
        members,
        transformations,
        stopping_reason,
        workdir=workdir,
        frozen=frozen,
        tools=tools,
        state=state,
    )


def _merge_job_state(state: RunState, job: RunState) -> None:
    for name in job.metrics.to_dict():
        setattr(
            state.metrics,
            name,
            getattr(state.metrics, name) + getattr(job.metrics, name),
        )
    state.prompts_used.update(job.prompts_used)
    state.unstructured_groups.update(job.unstructured_groups)
    state.retained_groups.update(job.retained_groups)
    state.stubbed_items.update(job.stubbed_items)
    state.statement_pairs.update(job.statement_pairs)
    state.accepted_observation_documents.extend(job.accepted_observation_documents)
    state.accepted_views.update(job.accepted_views)


def _run_initializers(
    records_by_id: dict[int, ItemRecord],
    *,
    stage_input: StageInput,
    frozen: Path,
    workdir: Path,
    tools: Any,
    usage_path: Path,
    state: RunState,
    limiter: RateLimiter,
    llm_client_factory: Callable[[dict[str, Any], UsageTracker], Any] | None,
) -> Path:
    selected = tuple(
        record
        for _, record in sorted(records_by_id.items())
        if record.initializer is not None
    )
    if not selected:
        return frozen
    state.metrics.initializer_count = len(selected)
    settings = dict(stage_input.framework.llm)
    settings["context_overflow"] = "error"
    tracker: UsageTracker | None = None
    client: Any = None
    histories: list[dict[str, Any]] = []
    for record in selected:
        initializer = record.initializer
        assert initializer is not None
        directory = workdir / "initializers" / f"{record.id:06d}"
        if directory.exists():
            shutil.rmtree(directory)
        directory.mkdir(parents=True)
        context = ""
        if initializer.needs_transformation:
            context, _ = dependency_context(
                (record.id,), records_by_id, limit=CONTEXT_LIMIT
            )
        targets = (
            f"### {record.kind} `{record.path}`\n\n"
            f"Source:\n```rust\n{initializer.annotated_source}\n```\n\n"
            f"Target skeleton:\n```rust\n{initializer.skeleton}\n```"
        )
        transformations: list[str] = []
        latest_failed: str | None = None
        diagnostics: str | None = None
        patch_failure: tuple[str, str] | None = None
        accepted = False
        for generation in range(state.config_used["max_repairs"] + 1):
            if initializer.needs_transformation:
                if tracker is None:
                    tracker = UsageTracker(
                        usage_path,
                        run_id=stage_input.run_id,
                        stage=STAGE_ID,
                        item=stage_input.item,
                        pricing=PricingTable.from_config(settings),
                    )
                    client = (
                        llm_client_factory(dict(settings), tracker)
                        if llm_client_factory is not None
                        else LlmClient(dict(settings), tracker=tracker, limiter=limiter)
                    )
                base = (latest_failed or initializer.skeleton) if generation else None
                rendered = render_prompt(
                    PromptRenderInput(
                        dependency_context=context,
                        transformation_targets=targets,
                        repair_base=base,
                        diagnostics=diagnostics,
                        patch_failure=patch_failure,
                        initializer=True,
                    )
                )
                request = llm_request(
                    rendered, run_id=stage_input.run_id, members=(record.id,)
                )
                exchange = None
                if state.config_used["dump_llm_exchanges"]:
                    exchange = (
                        (stage_input.outputs.artifacts_dir or workdir)
                        / "llm-exchanges"
                        / f"initializer-{record.id}"
                        / f"generation-{generation:02d}"
                    )
                    exchange.mkdir(parents=True, exist_ok=True)
                    (exchange / "prompt.md").write_text(rendered.text, encoding="utf-8")
                state.prompts_used.add(rendered.id)
                state.metrics.llm_generation_calls += 1
                if generation:
                    state.metrics.repair_calls += 1
                before = tracker.record_count
                started = time.monotonic()
                try:
                    response = client.complete(request)
                except Exception as exc:
                    if tracker.record_count == before:
                        tracker.record(
                            metadata=request.metadata,
                            provider=str(settings.get("provider", "unknown")),
                            model=str(settings.get("model", "")),
                            usage=None,
                            latency_s=time.monotonic() - started,
                            finish_reason="error",
                            error=f"{type(exc).__name__}: {exc}",
                        )
                    raise
                _record_untracked_response(tracker, before, request, response)
                if exchange is not None:
                    (exchange / "response.md").write_text(
                        response.text, encoding="utf-8"
                    )
                extraction = _extract_transformation(
                    response.text, base, directory, exchange
                )
                if extraction.candidate is None:
                    state.metrics.structural_failures += 1
                    if base is None:
                        diagnostics = extraction.diagnostics
                    else:
                        patch_failure = (response.text, extraction.diagnostics or "")
                    continue
                patch_failure = None
                transformation = extraction.candidate
            else:
                transformation = initializer.skeleton
            if transformation in transformations:
                diagnostics = "initializer transformation repeated"
                break
            transformations.append(transformation)
            latest_failed = transformation
            request_path = directory / "transformation-request.json"
            response_path = directory / "transformation-response.json"
            write_json(
                request_path, {"item_id": record.id, "transformation": transformation}
            )
            _, result = tools.transform_initializer(frozen, request_path, response_path)
            if result.get("status") == "valid" and set(result) == {"status", "source"}:
                source = result["source"]
                if not isinstance(source, str) or not source:
                    raise StageFailure(
                        "initializer transformation source must be nonempty"
                    )
                transformations.append(source)
                (directory / "accepted.rs").write_text(source, encoding="utf-8")
                accepted = True
                break
            if (
                result.get("status") != "invalid"
                or set(result) != {"status", "diagnostics"}
                or not isinstance(result["diagnostics"], str)
                or not result["diagnostics"]
            ):
                raise StageFailure("invalid initializer transformation response")
            state.metrics.structural_failures += 1
            diagnostics = result["diagnostics"]
            if not initializer.needs_transformation:
                break
        if not accepted:
            state.metrics.retained_initializers += 1
        (directory / "diagnostics.txt").write_text(diagnostics or "", encoding="utf-8")
        histories.append({"item_id": record.id, "transformations": transformations})
    request_path = workdir / "global-initializer-install.json"
    initialized = workdir / "initialized-frozen-project.json"
    write_json(request_path, {"items": histories})
    tools.install_initializers(frozen, request_path, initialized)
    return initialized


def _run_group_workers(
    components: tuple[tuple[int, ...], ...],
    records_by_id: dict[int, ItemRecord],
    *,
    stage_input: StageInput,
    template: Path,
    analysis: Path,
    frozen: Path,
    library_relative: Path,
    workdir: Path,
    tools: Any,
    usage_path: Path,
    exchange_root: Path | None,
    state: RunState,
    llm_client_factory: Callable[[dict[str, Any], UsageTracker], Any] | None,
    limiter: RateLimiter | None = None,
) -> tuple[tuple[tuple[int, ...], Path], ...]:
    ordered = tuple(item_id for members in components for item_id in members)
    positions = {item_id: index for index, item_id in enumerate(ordered)}
    limit = state.config_used["max_group_chars"]
    oversized: dict[int, int] = {}
    eligible: list[int] = []
    for item_id in ordered:
        size = function_target_size(records_by_id[item_id])
        if size > MAX_FUNCTION_TARGET_CHARS:
            oversized[item_id] = size
        else:
            eligible.append(item_id)
    transforming = tuple(
        item_id
        for item_id in eligible
        if not records_by_id[item_id].unstructured
        and cast(SkeletonView, records_by_id[item_id].applied).needs_transformation
    )
    schedule = [
        TransformationGroup(members)
        for members in group_functions(transforming, records_by_id, limit)
    ]
    schedule.extend(
        TransformationGroup(members)
        for members in group_functions(
            tuple(
                item_id for item_id in eligible if records_by_id[item_id].unstructured
            ),
            records_by_id,
            limit,
        )
    )
    schedule.extend(
        TransformationGroup((item_id,))
        for item_id in eligible
        if not records_by_id[item_id].unstructured
        and not cast(SkeletonView, records_by_id[item_id].applied).needs_transformation
    )
    schedule.extend(TransformationGroup((item_id,)) for item_id in oversized)
    schedule.sort(
        key=lambda group: min(positions[item_id] for item_id in group.members)
    )
    count = min(state.config_used["workers"], len(schedule))
    settings = dict(stage_input.framework.llm)
    settings["context_overflow"] = "error"
    rate = settings.get("rate_limit", {})
    rpm = rate.get("requests_per_minute") if isinstance(rate, dict) else None
    if limiter is None:
        limiter = RateLimiter(int(rpm) if rpm else None)
    factory = llm_client_factory or (
        lambda config, tracker: LlmClient(config, tracker=tracker, limiter=limiter)
    )
    dispatch = Lock()
    next_job = 0
    failures: dict[int, str] = {}
    jobs: dict[int, RunState] = {}
    accepted: dict[int, tuple[tuple[int, ...], Path]] = {}
    deferred: dict[int, CompilationFailure] = {}
    contexts: dict[int, tuple[Path, Any, UsageTracker, Any]] = {}
    artifacts = stage_input.outputs.artifacts_dir
    log_root = artifacts or workdir
    logs = tuple(log_root / f"worker-{index:02d}.log" for index in range(count))
    if artifacts is not None:
        state.logs += tuple(str(path.relative_to(artifacts)) for path in logs)

    def worker(index: int) -> None:
        nonlocal next_job
        root = workdir / "workers" / f"{index:02d}"
        job_index = -index - 1
        try:
            if index not in contexts:
                if root.exists():
                    shutil.rmtree(root)
                root.mkdir(parents=True)
                current = root / "project"
                shutil.copytree(
                    template,
                    current,
                    ignore=lambda directory, names: (
                        {"target"} if Path(directory) == template else set()
                    ),
                )
                worker_tools = tools.fork(logs[index], current / "target")
                tracker = UsageTracker(
                    usage_path,
                    run_id=stage_input.run_id,
                    stage=STAGE_ID,
                    item=stage_input.item,
                    pricing=PricingTable.from_config(settings),
                )
                client = factory(dict(settings), tracker)
                contexts[index] = current, worker_tools, tracker, client
            current, worker_tools, tracker, client = contexts[index]
            while True:
                with dispatch:
                    if failures or next_job == len(schedule):
                        return
                    job_index = next_job
                    next_job += 1
                group = schedule[job_index]
                members = group.members
                jobdir = workdir / "groups" / f"{job_index:06d}"
                if jobdir.exists():
                    shutil.rmtree(jobdir)
                jobdir.mkdir(parents=True)
                job = RunState(skip_compilation=state.skip_compilation)
                jobs[job_index] = job
                if (size := oversized.get(members[0])) is not None:
                    (target,), _ = _prepare_unstructured(
                        members,
                        records_by_id,
                        [],
                        frozen=frozen,
                        workdir=jobdir,
                        tools=worker_tools,
                    )
                    _retain_group(
                        members,
                        [target["source"]],
                        f"Function target is {size:,} characters, exceeding the "
                        f"{MAX_FUNCTION_TARGET_CHARS:,}-character limit. Retained the original body.\n",
                        workdir=jobdir,
                        frozen=frozen,
                        tools=worker_tools,
                        state=job,
                    )
                    accepted[job_index] = (members, jobdir / "accepted.rs")
                    continue
                # Only the private project's source is reset; Cargo's private
                # dependency and incremental cache survives successive jobs.
                shutil.copyfile(template / library_relative, current / library_relative)
                compilation_failure = _process_group(
                    members,
                    records_by_id,
                    stage_input=stage_input,
                    current=current,
                    analysis=analysis,
                    frozen=frozen,
                    library_source=current / library_relative,
                    workdir=jobdir,
                    tools=worker_tools,
                    client=client,
                    tracker=tracker,
                    exchange_root=exchange_root,
                    max_repairs=state.config_used["max_repairs"],
                    max_unstructured_repairs=state.config_used[
                        "max_unstructured_repairs"
                    ],
                    state=job,
                    failures=group.failures,
                )
                if compilation_failure is None:
                    accepted[job_index] = (members, jobdir / "accepted.rs")
                else:
                    deferred[compilation_failure.item_id] = compilation_failure
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            with dispatch:
                failures[job_index] = detail
            root.mkdir(parents=True, exist_ok=True)
            (root / "failure.txt").write_text(detail + "\n", encoding="utf-8")

    # Submit the workers, not the groups, so failures stop further dispatch while
    # already running groups finish and record all usage before stage reporting.
    try:
        with ThreadPoolExecutor(
            max_workers=count, thread_name_prefix="local-group"
        ) as pool:
            futures = [pool.submit(worker, index) for index in range(count)]
            for future in futures:
                future.result()
            if not failures and deferred:
                for rule_generated in (True, False):
                    failed_functions = tuple(
                        item_id
                        for item_id in ordered
                        if item_id in deferred
                        and cast(
                            SkeletonView, records_by_id[item_id].applied
                        ).contains_rule_application
                        == rule_generated
                    )
                    schedule.extend(
                        TransformationGroup(
                            members,
                            tuple(deferred[item_id] for item_id in members),
                        )
                        for members in group_functions(
                            failed_functions, records_by_id, limit
                        )
                    )
                futures = [pool.submit(worker, index) for index in range(count)]
                for future in futures:
                    future.result()
    finally:
        for index in sorted(jobs):
            _merge_job_state(state, jobs[index])
    if failures:
        raise StageFailure(
            "; ".join(
                f"group job {index}: {detail}"
                for index, detail in sorted(failures.items())
            )
        )
    return tuple(accepted[index] for index in sorted(accepted))


def run_stage(
    stage_input: StageInput,
    *,
    stage_dir: Path | None = None,
    tools: Any | None = None,
    llm_client_factory: Callable[[dict[str, Any], UsageTracker], Any] | None = None,
    validation_runner: Callable[..., Any] | None = None,
) -> StageOutput:
    stage_dir = (stage_dir or Path(__file__).parent).resolve()
    state = RunState()
    destination: Path | None = None
    try:
        (
            source,
            destination,
            workdir,
            library_relative,
            report_path,
            observations_path,
            statistics_path,
            rule_set,
            config,
        ) = _validate_boundaries(stage_input, stage_dir)
        manifest_info = ProjectManifest.load(source)
        manifest_fields = tomllib.loads(
            (source / "proctor.toml").read_text(encoding="utf-8")
        )
        for field_name in ("api_functions", "wrappers"):
            if field_name not in manifest_fields:
                raise StageFailure(f"input project manifest is missing {field_name}")
        if manifest_info.wrappers:
            raise StageFailure("input project contains unsupported existing wrappers")
        if any(not name for name in manifest_info.api_functions):
            raise StageFailure("input project contains an empty API function name")
        if (
            manifest_info.target_kind == "library"
            and "main" in manifest_info.api_functions
        ):
            raise StageFailure("main cannot be a library API function")
        _clear_stale_artifact(report_path, "statement-pairs report")
        _clear_stale_artifact(observations_path, "observations artifact")
        _clear_stale_artifact(statistics_path, "statistics artifact")
        _clear_stale_artifact(
            report_path.with_name("test-validation.json"), "test validation report"
        )
        _clear_stale_artifact(
            report_path.with_name("compilation-repair.json"),
            "compilation repair report",
        )
        state.config_used = config
        artifacts = stage_input.outputs.artifacts_dir
        log_path = (
            artifacts / "local-transformation.log"
            if artifacts is not None
            else workdir / "local-transformation.log"
        )
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.touch(exist_ok=True)
        state.logs = (
            (str(log_path.relative_to(artifacts)),) if artifacts is not None else ()
        )
        usage_path = stage_input.framework.usage_log or workdir / "usage.jsonl"
        state.usage_path = usage_path
        state.usage_start = len(read_usage(usage_path))

        active_tools = tools or CratTools(log_path)
        crat_dir = Path(config["crat_dir"])
        active_tools.build_tools(crat_dir)
        analysis = workdir / "analysis"
        if analysis.exists():
            shutil.rmtree(analysis)
        alias = source / "translated_rust"
        shutil.copytree(
            source,
            analysis,
            ignore=lambda directory, names: (
                {"translated_rust"}
                if Path(directory) == source
                and alias.is_symlink()
                and alias.resolve() == source.resolve()
                else set()
            ),
        )
        _ensure_required_dependencies(analysis)
        if library_relative is None:
            library_relative = _library_relative_path(analysis)
        active_tools.prepare(analysis, ("expand", "prepare", "unexpand"), True)
        if (source / "testinfra.toml").is_file():
            for name in ("tests", "runner"):
                if (source / name).is_dir():
                    shutil.copytree(source / name, analysis / name, dirs_exist_ok=True)
        library_source = analysis / library_relative
        if not library_source.is_file():
            raise StageFailure(
                f"prepared Cargo library source is not a regular file: {library_source}"
            )

        skeleton_path = workdir / "skeletons.json"
        frozen = workdir / "frozen-project.json"
        active_tools.make_skeleton(
            analysis,
            skeleton_path,
            rule_set,
            frozen_output=frozen,
            use_bo_analysis=config["use_bo_analysis"],
            skip_andersen=(
                not config["use_bo_analysis"]
                and library_source.stat().st_size > MAX_ANDERSEN_SOURCE_BYTES
            ),
        )
        records = load_skeletons(skeleton_path.read_text(encoding="utf-8"))
        records_by_id = {record.id: record for record in records}

        normalized = workdir / "normalized.rs"
        active_tools.normalize(library_source, normalized, frozen=frozen)
        os.replace(normalized, library_source)
        rate = stage_input.framework.llm.get("rate_limit", {})
        rpm = rate.get("requests_per_minute") if isinstance(rate, dict) else None
        limiter = RateLimiter(int(rpm) if rpm else None)
        frozen = _run_initializers(
            records_by_id,
            stage_input=stage_input,
            frozen=frozen,
            workdir=workdir,
            tools=active_tools,
            usage_path=usage_path,
            state=state,
            limiter=limiter,
            llm_client_factory=llm_client_factory,
        )
        current = workdir / "current"
        if current.exists():
            shutil.rmtree(current)
        shutil.copytree(analysis, current)
        library_source = current / library_relative
        initial_source = workdir / "initial.rs"
        active_tools.make_initial(analysis, initial_source, frozen=frozen)
        os.replace(initial_source, library_source)
        state.metrics.cargo_builds += 1
        initial_build: CommandResult = active_tools.cargo_build(
            current, library_only=True
        )
        if initial_build.returncode != 0:
            state.metrics.compilation_failures += 1
            state.skip_compilation = True
            (workdir / "initial-build-diagnostics.txt").write_text(
                f"stdout:\n{initial_build.stdout}\nstderr:\n{initial_build.stderr}",
                encoding="utf-8",
            )

        graph = function_graph(records)
        schedule = strongly_connected_components(graph)
        state.metrics.function_count = len(graph)
        state.metrics.scc_count = len(schedule)

        accepted: tuple[tuple[tuple[int, ...], Path], ...] = ()
        if schedule:
            exchange_root = (
                (artifacts or workdir) / "llm-exchanges"
                if config["dump_llm_exchanges"]
                else None
            )
            accepted = _run_group_workers(
                schedule,
                records_by_id,
                stage_input=stage_input,
                template=current,
                analysis=analysis,
                frozen=frozen,
                library_relative=library_relative,
                workdir=workdir,
                tools=active_tools,
                usage_path=usage_path,
                exchange_root=exchange_root,
                state=state,
                llm_client_factory=llm_client_factory,
                limiter=limiter,
            )
        for members, accepted_source in accepted:
            accepted_dir = accepted_source.parent
            if members in state.retained_groups:
                retained_source, _ = _load_retained_functions(
                    accepted_dir / "retained-functions.json", members, frozen
                )
                if accepted_source.read_bytes() != retained_source.encode():
                    raise StageFailure("retained source changed before assembly")
                continue
            if members in state.unstructured_groups:
                result = _load_unstructured_candidate(
                    accepted_dir / "accepted-unstructured.json",
                    members,
                    records_by_id,
                    frozen,
                )
                if (
                    isinstance(result, UnstructuredFailure)
                    or hashlib.sha256(accepted_source.read_bytes()).hexdigest()
                    != result.candidate_sha256
                ):
                    raise StageFailure("accepted unstructured source digest mismatch")
                continue
            _load_and_validate_replacement_metadata(
                accepted_dir / "accepted-replacement-observation-metadata.json",
                accepted_source,
                accepted_dir / "accepted-replacement-statement-pairs.json",
                accepted_dir / "accepted-replacement-observation.rs",
                members,
                records_by_id,
                state.accepted_views,
                frozen,
            )
        assembled = workdir / "assembled.rs"
        if state.stubbed_items:
            active_tools.assemble_project(
                frozen,
                accepted,
                assembled,
                stubbed_items=tuple(sorted(state.stubbed_items)),
            )
        else:
            active_tools.assemble_project(frozen, accepted, assembled)
        os.replace(assembled, library_source)

        state_lock = Lock()

        def build_repair(project: Path, tools: Any = active_tools) -> CommandResult:
            with state_lock:
                state.metrics.cargo_builds += 1
            result = tools.cargo_build(project)
            if result.returncode != 0:
                with state_lock:
                    state.metrics.compilation_failures += 1
            return result

        compilation = CompilationRepair(
            workdir=workdir,
            artifacts=stage_input.outputs.artifacts_dir or workdir,
            config=config,
            build=build_repair,
            analysis_project=analysis,
            c_project=stage_input.inputs.c_project,
            runner=validation_runner,
        )
        state.compilation_report = compilation.report
        compilation.report["retained_functions"] = [
            {
                "id": item,
                "path": records_by_id[item].path,
                "stubbed": item in state.stubbed_items,
            }
            for item in sorted(
                {item for group in state.retained_groups for item in group}
            )
        ]

        def ensure_compilation(
            project: Path, initial_result: CommandResult | None = None
        ) -> bool:
            succeeded = compilation.ensure(project, initial_result)
            state.metrics.compilation_repair_calls = compilation.report[
                "repair_attempts"
            ]
            return succeeded

        finalized_source = workdir / "final.rs"
        finalized_manifest = workdir / "final-proctor.toml"
        with _replacement_attempt_outputs((finalized_source, finalized_manifest)):
            active_tools.finalize_project(
                analysis,
                current,
                current / "proctor.toml",
                finalized_source,
                finalized_manifest,
                frozen=frozen,
            )
            final_manifest_info = ProjectManifest.load(finalized_manifest)
            if (
                final_manifest_info.target_kind != manifest_info.target_kind
                or final_manifest_info.target_name != manifest_info.target_name
                or final_manifest_info.api_functions != manifest_info.api_functions
            ):
                raise StageFailure(
                    "finalized project manifest changed target or API declarations"
                )
            final_project = workdir / "final-project"

            def postprocess_and_build() -> CommandResult:
                if not ensure_compilation(current):
                    return CommandResult(
                        1,
                        stderr=f"compilation repair failed: {compilation.report['reason']}",
                    )
                if final_project.exists():
                    shutil.rmtree(final_project)
                shutil.copytree(current, final_project)
                while True:
                    try:
                        with tempfile.TemporaryDirectory(
                            prefix="postprocess-harness-", dir=workdir
                        ) as snapshot:
                            saved = Path(snapshot)
                            for name in ("tests", "runner"):
                                if (final_project / name).is_dir():
                                    shutil.copytree(final_project / name, saved / name)
                            try:
                                active_tools.postprocess(final_project)
                            finally:
                                for name in ("tests", "runner"):
                                    if (saved / name).is_dir():
                                        shutil.copytree(
                                            saved / name,
                                            final_project / name,
                                            dirs_exist_ok=True,
                                        )
                        break
                    except StageFailure:
                        result = build_repair(final_project)
                        if result.returncode == 0:
                            raise
                        if not ensure_compilation(final_project, result):
                            return result
                result = build_repair(final_project)
                if result.returncode != 0 and ensure_compilation(final_project, result):
                    return CommandResult(0)
                return result

            final_build = install_final_transaction(
                library_source,
                finalized_source,
                current / "proctor.toml",
                finalized_manifest,
                workdir / "final-rollback",
                postprocess_and_build,
            )
            if final_build.returncode != 0:
                raise StageFailure(
                    "final cargo build failed "
                    f"({final_build.returncode})\nstdout:\n{final_build.stdout}"
                    f"\nstderr:\n{final_build.stderr}"
                )
        report = _render_statement_pairs(state.statement_pairs)
        merged_observations = workdir / "merged-observations.json"
        active_tools.merge_observations(
            tuple(state.accepted_observation_documents), merged_observations
        )

        bound_settings = {**stage_input.framework.llm, "context_overflow": "error"}
        bound_pricing = PricingTable.from_config(bound_settings)
        bound_factory = llm_client_factory or (
            lambda config, tracker: LlmClient(config, tracker=tracker, limiter=limiter)
        )

        def make_complete_bounds() -> Callable[[Request], Response]:
            client = None
            tracker = UsageTracker(
                usage_path,
                run_id=stage_input.run_id,
                stage=STAGE_ID,
                item=stage_input.item,
                pricing=bound_pricing,
            )

            def complete_bounds(request: Request) -> Response:
                nonlocal client
                with state_lock:
                    state.prompts_used.add("wrapper_bound_inference")
                before = tracker.record_count
                try:
                    if client is None:
                        client = bound_factory(dict(bound_settings), tracker)
                    response = client.complete(request)
                except Exception as exc:
                    if tracker.record_count == before:
                        tracker.record(
                            metadata=request.metadata,
                            provider=str(bound_settings.get("provider", "unknown")),
                            model=str(bound_settings.get("model", "")),
                            usage=None,
                            latency_s=0,
                            finish_reason="error",
                            error=f"{type(exc).__name__}: {exc}",
                        )
                    raise
                _record_untracked_response(tracker, before, request, response)
                return response

            return complete_bounds

        bound_report = infer_wrapper_bounds(
            final_project,
            workdir=workdir,
            stage_dir=stage_dir,
            tools=active_tools,
            make_complete=make_complete_bounds,
            build=build_repair,
            run_id=stage_input.run_id,
            workers=config["workers"],
            dump_exchanges=config["dump_llm_exchanges"],
        )
        validation = validate_project(
            final_project,
            workdir=workdir,
            artifacts=stage_input.outputs.artifacts_dir or workdir,
            config=config,
            build=build_repair,
            c_project=stage_input.inputs.c_project,
            runner=validation_runner,
        )
        validation["wrapper_bounds"] = bound_report
        state.validation_report = validation
        _publish_final_outputs(
            final_project,
            destination,
            report_path,
            report,
            observations_path,
            merged_observations,
            statistics_path,
            _statistics_json(state),
            validation=json.dumps(validation, indent=2) + "\n",
        )
        return _output("success", state, destination=destination)
    except DependencyNormalizationFailure as exc:
        return _output("failure", state, error=str(exc))
    except (
        StageFailure,
        ManifestError,
        SkeletonError,
        ObservationError,
        ContextOverflow,
        OSError,
        ValueError,
    ) as exc:
        return _output(
            "failure",
            state,
            error=f"{type(exc).__name__}: {exc}",
        )
    except Exception as exc:  # noqa: BLE001 - stage contract requires failure output
        return _output(
            "failure",
            state,
            error=f"{type(exc).__name__}: {exc}",
        )
