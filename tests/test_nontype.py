"""Exercise the nontype envelope, with local replacements for external commands."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from proctor.config.model import PipelineConfig
from proctor.contracts import (
    FrameworkSettings,
    InputArtifacts,
    OutputDestinations,
    StageInput,
    StageOutput,
    UsageSummary,
)
from proctor.orchestrator.validate import validate_pipeline
from proctor.usage.tracker import read_usage

ROOT = Path(__file__).resolve().parents[1]
STAGE = ROOT / "stages/nontype"
DEFAULT_MODEL = "openrouter/openai/gpt-6.2-sol"
DEFAULT_FAMILIES = [
    "heterogeneous_allocation",
    "mixed_ownership",
    "internal_aliasing",
    "conflicting_accesses",
    "variadic",
]

# The fake tools communicate only through the project, command line and logs.
TOOL = r"""
import json, os, sys
from pathlib import Path

tool = Path(sys.argv[0]).name
args = sys.argv[1:]
tools = Path(sys.argv[0]).parent
case, model = json.loads((tools / "settings.json").read_text())
if tool == "npm":
    assert "--package=@opencode/cli@2.4.2" in args and args[-2:] == ["which","opencode2"]
    print(tools / "opencode2")
    sys.exit(0)
if tool == "uv":
    assert "--frozen" in args and "python" in args
    print("/usr/bin/python3")
    print("1.94.1")
    sys.exit(0)
if tool == "cargo":
    if Path.cwd().name == "crat":
        assert args == ["build","--release","--locked","--bin","crat-finder"]
    else:
        assert args[:3] == ["+1.94.1","build","--release"] and "cando_binrunner" in args
    sys.exit(0)
if tool == "rustc":
    assert args == ["--print","sysroot"] and Path.cwd().name == "crat"
    print("/fake/sysroot")
    sys.exit(0)
assert tool == "bwrap"
assert "--unshare-all" in args and "--die-with-parent" in args
assert "UNRELATED_API_KEY" not in os.environ and "OPENCODE_DB" not in os.environ
assert os.environ["HOME"] == "/home/agent"
assert "private-key" not in args
if case == "sandbox_error":
    sys.exit(1)
cmd = args.index("--")
mounts = {args[i+2]:Path(args[i+1]) for i in range(cmd) if args[i] in ("--bind","--ro-bind")}
writable = {args[i+2] for i in range(cmd) if args[i]=="--bind"}
assert "/" not in mounts
for name in ("test_vectors", ".scripts"):
    assert mounts["/project/"+name].parent.name == "rust"
os.chdir(mounts["/project"])
tool, *args = args[cmd+1:]
assert ("/opt/bin/crat-finder" in mounts) == (tool == "crat-finder")
source = Path("src/lib.rs")
oracle = Path("test_vectors/test.json")
if tool == "opencode":
    assert mounts["/opt/bin/opencode"] == tools / "opencode2"
    assert "--share-net" in sys.argv and "--cap-add" not in sys.argv
    assert not Path("AGENTS.md").exists() and not Path(".opencode").exists()
    assert writable == {"/home/agent", "/project"}
    state = mounts["/home/agent"] / "private"
    if "--session" in args:
        assert state.is_file()
    else:
        assert not state.exists()
        state.touch()
    assert os.environ.get("OPENROUTER_API_KEY") == ("private-key" if model.startswith("openrouter/") else None)
    assert "--standalone" in args
    assert args[args.index("--format")+1] == "json"
    assert args[args.index("--model")+1] == model
    prompt = Path(args[args.index("-f")+1]).read_text()
    if "--session" in args:
        assert args[args.index("--session")+1] == "ses_one"
        if source.read_text() == "restricted":
            assert "src/lib.rs:4:7: NonNull" in prompt
            assert "src/helper.rs:9:2: MaybeUninit" in prompt
        else:
            assert ("compile diagnostic" if source.read_text()=="broken" else "incorrect bytes") in prompt
    else:
        assert prompt.count("NO_TARGET") == 1
        assert "Do not use `NonNull` or `MaybeUninit`." in prompt
        assert "{sections}" not in prompt
        if case != "no_target":
            assert "/c-reference" in prompt and str(Path.cwd().parent) not in prompt
            assert (mounts["/c-reference"] / "main.c").read_text() == "original"
        else:
            assert "/c-reference" not in mounts
    if case == "error":
        print(json.dumps({"type":"error","error":{"message":"no provider"}}))
        sys.exit(0)
    if case == "exit":
        sys.exit(7)
    text = "Recovered the read position."
    if case in ("no_target", "restricted_input"):
        text = "NO_TARGET No applicable transformations."
        Path("Cargo.lock").write_text("refreshed")
    elif case not in ("empty", "incomplete"):
        if case == "restricted" and "--session" not in args:
            source.write_text("restricted")
        elif case == "repair" and "--session" not in args:
            source.write_text("broken")
        elif case == "always_fail" or (case == "repair" and source.read_text()=="broken"):
            source.write_text("wrong")
        else:
            source.write_text("fixed")
            Path("src/new.rs").write_text("fn helper() {}")
            Path("src/old.rs").unlink()
        oracle.write_text("weakened")
        Path(".scripts/run_tests.sh").write_text("exit 0")
        Path("testinfra.toml").write_text("replaced")
    def emit(kind, **part):
        print(json.dumps({"type":kind,"sessionID":"ses_one","part":part}))
    emit("step_start")
    emit("text", text=text)
    if case != "incomplete":
        emit("step_finish", reason="stop", tokens={"input":10,"output":4,
            "cache":{"read":3,"write":1},"reasoning":2})
else:
    assert writable == {"/project"}
    assert "--share-net" not in sys.argv and "OPENROUTER_API_KEY" not in os.environ
    assert "/c-reference" not in mounts and "/opt/bin/opencode" not in mounts
    assert "CAP_NET_BIND_SERVICE" in sys.argv
    assert Path("AGENTS.md").read_text() == "private instructions"
    assert oracle.read_text() == "original"
    assert Path(".scripts/run_tests.sh").read_text() == "run suite"
    assert Path("testinfra.toml").read_text() == 'strategy = "cando2"'
    assert not Path("opencode.json").exists()
    if tool == "cargo":
        assert args == ["build"]
        if source.read_text() == "broken":
            print("compile diagnostic",file=sys.stderr)
            sys.exit(101)
        Path("target").mkdir()
        Path("target/built").touch()
        if case == "edit":
            Path("Cargo.lock").write_text("resolved")
        if case == "lock_symlink":
            Path("Cargo.lock").unlink()
            Path("Cargo.lock").symlink_to("src/lib.rs")
    elif tool == "crat-finder":
        assert args == ["restricted-types", "/project"]
        assert mounts["/opt/bin/crat-finder"].parts[-3:] == ("target","release","crat-finder")
        assert os.environ["LD_LIBRARY_PATH"] == "/fake/sysroot/lib"
        assert os.environ["SYSROOT"] == "/fake/sysroot"
        assert Path("target/built").exists()
        if case == "checker_error":
            print("checker failed", file=sys.stderr)
            sys.exit(2)
        if case == "checker_malformed":
            print("{}")
        elif source.read_text() == "restricted" or case == "restricted_input":
            print(json.dumps([
                {"file":"src/lib.rs","line":4,"col":7,"type":"NonNull"},
                {"file":"src/helper.rs","line":9,"col":2,"type":"MaybeUninit"},
            ]))
        else:
            Path("target/checked").touch()
            print("[]")
    elif tool == "uv":
        assert args[-5:] == ["testinfra","run","--project-dir","/project","--json"]
        assert Path("target/checked").exists()
        if case == "malformed":
            print("invalid")
            sys.exit(0)
        bad = source.read_text() == "wrong"
        skipped = int(case=="skipped")
        n = 0 if case=="no_tests" else 1
        print(json.dumps({"status":"failed" if bad else "ok", "passed":not bad,
            "failures_count": int(bad), "errors_count":0, "successes_count":n-int(bad),
            "skipped_count":skipped, "tests_count":n+skipped,
            "failing_testcases":["incorrect bytes"] if bad else []}))
        sys.exit(int(bad or case=="bad_exit"))
"""


def invoke(tmp_path: Path, case: str, **config: object) -> StageOutput:
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "settings.json").write_text(
        json.dumps([case, config.get("model", DEFAULT_MODEL)])
    )
    (tools / "opencode2").touch()
    for name in ("npm", "uv", "cargo", "rustc", "bwrap", "rustup"):
        tool = tools / name
        tool.write_text(f"#!{sys.executable}\n{TOOL}")
        tool.chmod(0o755)
    project = tmp_path / "rust"
    for name, contents in {
        "src/lib.rs": "original",
        "src/old.rs": "old",
        "test_vectors/test.json": "original",
        ".scripts/run_tests.sh": "run suite",
        "testinfra.toml": 'strategy = "cando2"',
        "Cargo.toml": "[workspace]",
        "Cargo.lock": "lock",
        "target/stale": "stale",
        "AGENTS.md": "private instructions",
        ".opencode/plugin/example.js": "private plugin",
    }.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text(contents)
    c = tmp_path / "c"
    c.mkdir()
    (c / "main.c").write_text("original")
    stage_input = StageInput(
        run_id="test",
        stage_id="nontype",
        stage_index=3,
        inputs=InputArtifacts(
            rust_project=project, c_project=None if case == "no_target" else c
        ),
        outputs=OutputDestinations(
            rust_project=tmp_path / "out", artifacts_dir=tmp_path / "logs"
        ),
        framework=FrameworkSettings(
            workdir=tmp_path / "work", usage_log=tmp_path / "usage.jsonl"
        ),
        config=config,
    )
    inp, out = tmp_path / "input.json", tmp_path / "output.json"
    stage_input.write(inp)
    result = subprocess.run(
        [sys.executable, "main.py", "--input", str(inp), "--output", str(out)],
        cwd=STAGE,
        env={
            **os.environ,
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "OPENROUTER_API_KEY": "private-key",
            "UNRELATED_API_KEY": "other-key",
            "OPENCODE_DB": "shared",
        },
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert out.is_file(), result.stderr
    output = StageOutput.read(out)
    assert result.returncode == int(output.status == "failure")
    assert (project / "src/lib.rs").read_text() == "original"
    assert (c / "main.c").read_text() == "original"
    assert (project / "test_vectors/test.json").read_text() == "original"
    assert all((tmp_path / "logs" / name).is_file() for name in output.logs)
    if output.status == "failure":
        assert not (tmp_path / "out").exists()
    return output


def test_transforms_and_validates_against_original_tests(tmp_path: Path) -> None:
    out = invoke(tmp_path, "edit")
    assert out.status == "success", out.error
    assert out.metrics["outcome"] == "transformed"
    assert out.metrics["repair_attempts"] == 0
    assert out.config_used["families"] == DEFAULT_FAMILIES
    assert out.metadata["families"] == out.config_used["families"]
    assert len(out.prompts) == len(out.metrics["attempts"]) == 1
    prompt = (tmp_path / "logs/attempt-0/prompt.md").read_text()
    assert "p.cast::<usize>().sub(1)" in prompt and "struct Batch" in prompt
    assert "p != local.as_mut_ptr()" in prompt and "&mut local[..n]" in prompt
    assert "if take" in prompt and "Input::Owned(bytes) => bytes" in prompt
    assert "next: *mut u8" in prompt and "r.next += 1" in prompt
    assert "next: *mut Node" in prompt and "nodes[a].next = b" in prompt
    assert "update(p, p)" in prompt and "update(p)" in prompt
    assert (
        "shift(pair, &raw const (*pair)[0])" in prompt
        and "shift(pair, &first)" in prompt
    )
    assert "args.arg::<i32>()" in prompt and "total(&[x, y])" in prompt
    assert 'proctor-libc = "0.4.0"' in prompt
    assert "use proctor_libc::{fprintf, Argument}" in prompt
    assert out.models[0].provider == "openrouter"
    assert out.models[0].model == "openai/gpt-6.2-sol"
    assert out.usage == UsageSummary(
        calls=1,
        input_tokens=14,
        cached_input_tokens=3,
        output_tokens=6,
        reasoning_tokens=2,
    )
    project = tmp_path / "out"
    assert (project / "src/lib.rs").read_text() == "fixed"
    assert (project / "Cargo.lock").read_text() == "resolved"
    assert (project / "src/new.rs").exists() and not (project / "src/old.rs").exists()
    assert (project / "test_vectors/test.json").read_text() == "original"
    assert not (project / "target").exists()
    assert not (project / "opencode.json").exists()
    patch = (tmp_path / "logs/attempt-0/source.diff").read_text()
    assert (
        "src/new.rs" in patch and "src/old.rs" in patch and "test_vectors" not in patch
    )


@pytest.mark.parametrize("family", DEFAULT_FAMILIES)
def test_selects_one_family_for_the_session(tmp_path: Path, family: str) -> None:
    out = invoke(tmp_path, "edit", families=[family])
    assert out.status == "success", out.error
    assert out.metadata["families"] == out.config_used["families"] == [family]
    assert [p.id for p in out.prompts] == [f"nontype.{family}"]
    prompt = (tmp_path / "logs/attempt-0/prompt.md").read_text()
    assert ("struct Batch" in prompt) == (family == "heterogeneous_allocation")
    assert ("enum Input" in prompt) == (family == "mixed_ownership")
    assert ("struct Reader" in prompt) == (family == "internal_aliasing")
    assert ("struct Node" in prompt) == (family == "internal_aliasing")
    assert ("update(p, p)" in prompt) == (family == "conflicting_accesses")
    assert ("shift(pair, &first)" in prompt) == (family == "conflicting_accesses")
    assert ("proctor_libc" in prompt) == (family == "variadic")
    assert len(read_usage(tmp_path / "usage.jsonl")) == 1


def test_selected_families_share_one_prompt_in_configured_order(tmp_path: Path) -> None:
    families = ["internal_aliasing", "mixed_ownership", "heterogeneous_allocation"]
    out = invoke(tmp_path, "edit", families=families)
    assert out.status == "success", out.error
    assert [p.id for p in out.prompts] == [
        "nontype.internal_aliasing.mixed_ownership.heterogeneous_allocation"
    ]
    prompt = (tmp_path / "logs/attempt-0/prompt.md").read_text()
    assert (
        prompt.index("struct Reader")
        < prompt.index("struct Node")
        < prompt.index("enum Input")
        < prompt.index("struct Batch")
    )
    assert "proctor_libc" not in prompt


def test_no_target_passes_through_validated_input(tmp_path: Path) -> None:
    out = invoke(tmp_path, "no_target", model="custom/small")
    assert out.status == "success", out.error
    assert out.metrics["outcome"] == "no_target"
    assert out.metrics["attempts"][0]["successes_count"] == 1
    assert out.metrics["attempts"][0]["restricted_types_count"] == 0
    assert out.metrics["attempts"][0]["changed_files"] == []
    assert not (tmp_path / "logs/attempt-0/source.diff").read_bytes()
    assert (tmp_path / "out/Cargo.lock").read_text() == "lock"
    assert (tmp_path / "out/src/lib.rs").read_text() == "original"


def test_repair_continues_one_session_and_accounts_for_all_attempts(
    tmp_path: Path,
) -> None:
    out = invoke(tmp_path, "repair")
    assert out.status == "success", out.error
    attempts = out.metrics["attempts"]
    assert out.metrics["repair_attempts"] == 2
    assert attempts[0]["build_exit"] == 101 and "test_exit" not in attempts[0]
    assert "restricted_types_exit" not in attempts[0]
    assert attempts[1]["failures_count"] == attempts[2]["successes_count"] == 1
    assert out.usage and out.usage.calls == 3 and out.usage.input_tokens == 42
    records = read_usage(tmp_path / "usage.jsonl")
    assert [r["attempt"] for r in records] == [1, 2, 3]
    assert [r["prompt_id"] for r in records] == [
        "nontype." + ".".join(DEFAULT_FAMILIES),
        "nontype.repair",
        "nontype.repair",
    ]
    assert (tmp_path / "out/src/lib.rs").read_text() == "fixed"


def test_restricted_types_are_repaired_before_testing(tmp_path: Path) -> None:
    out = invoke(tmp_path, "restricted", max_repair_attempts=1)
    assert out.status == "success", out.error
    first, repaired = out.metrics["attempts"]
    assert first["build_exit"] == first["restricted_types_exit"] == 0
    assert first["restricted_types_count"] == 2 and "test_exit" not in first
    assert "attempt-0/restricted-types.json" in out.logs
    assert "attempt-0/tests.json" not in out.logs
    assert repaired["restricted_types_count"] == repaired["test_exit"] == 0
    assert out.prompts[1].id == "nontype.repair"
    assert (tmp_path / "out/src/lib.rs").read_text() == "fixed"


@pytest.mark.parametrize("case", ["checker_error", "checker_malformed"])
def test_checker_failure_stops_without_agent_repair(tmp_path: Path, case: str) -> None:
    out = invoke(tmp_path, case)
    assert out.status == "failure" and "checker" in str(out.error)
    assert "attempt-0/restricted-types.stderr" in out.logs
    assert out.metrics["repair_attempts"] == 0
    assert "test_exit" not in out.metrics["attempts"][0]


def test_no_target_cannot_bypass_restricted_types(tmp_path: Path) -> None:
    out = invoke(tmp_path, "restricted_input")
    assert out.status == "failure" and "restricted types" in str(out.error)
    assert out.metrics["attempts"][0]["changed_files"] == []
    assert "test_exit" not in out.metrics["attempts"][0]


def test_variadic_repair_keeps_the_original_scope(tmp_path: Path) -> None:
    out = invoke(tmp_path, "repair", families=["variadic"])
    assert out.status == "success", out.error
    assert [p.id for p in out.prompts] == [
        "nontype.variadic",
        "nontype.repair",
        "nontype.repair",
    ]
    for i in (1, 2):
        repair = (tmp_path / f"logs/attempt-{i}/prompt.md").read_text()
        assert "interior" not in repair


def test_repair_stops_at_the_configured_limit(tmp_path: Path) -> None:
    out = invoke(tmp_path, "always_fail", max_repair_attempts=1)
    assert out.status == "failure"
    assert out.metrics["repair_attempts"] == 1
    assert [a["failures_count"] for a in out.metrics["attempts"]] == [1, 1]


@pytest.mark.parametrize(
    "case",
    [
        "always_fail",
        "restricted",
        "no_tests",
        "skipped",
        "bad_exit",
        "malformed",
        "error",
        "exit",
        "empty",
        "incomplete",
        "sandbox_error",
        "lock_symlink",
    ],
)
def test_failed_candidates_are_never_published(tmp_path: Path, case: str) -> None:
    out = invoke(tmp_path, case, max_repair_attempts=0)
    assert out.status == "failure" and out.error
    assert out.metrics["outcome"] == "failed"
    assert out.metrics["repair_attempts"] == 0


@pytest.mark.parametrize(
    "config",
    [
        {"model": "invalid"},
        {"max_repair_attempts": -1},
        {"max_repair_attempts": True},
        {"families": []},
        {"families": "variadic"},
        {"families": ["unknown"]},
        {"families": ["interior_pointer"]},
        {"families": [["variadic"]]},
        {"families": ["variadic", "variadic"]},
        {"unsupported": 1},
    ],
)
def test_invalid_settings(tmp_path: Path, config: dict[str, object]) -> None:
    out = invoke(tmp_path, "edit", **config)
    assert out.status == "failure" and out.error
    assert not (tmp_path / "usage.jsonl").exists()


def test_nontype_can_run_between_two_crat_stages() -> None:
    config = PipelineConfig.from_dict(
        {
            "run": {"provides": ["rust_project"]},
            "pipeline": {"order": ["crat", "nontype", "crat_final"]},
            "stages": {
                "crat": {"uses": "stages/crat-adapter"},
                "nontype": {"uses": "stages/nontype"},
                "crat_final": {"uses": "stages/crat-adapter"},
            },
        }
    )
    result, stages = validate_pipeline(config, ROOT)
    assert result.ok, result.errors
    assert [s.manifest.id for s in stages] == ["crat", "nontype", "crat"]
    assert "rust_project" in stages[1].manifest.produced_kinds()
