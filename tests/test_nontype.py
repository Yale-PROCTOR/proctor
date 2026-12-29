"""C recovery, session isolation, independent validation and candidate selection."""

import json
import os
import subprocess
import sys
import tarfile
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
FAMILIES = [
    "heterogeneous_allocation",
    "mixed_ownership",
    "ownership_transfer",
    "interior_pointers",
    "shared_nodes",
    "escaping_global_borrows",
    "conflicting_pointer_arguments",
    "integer_to_pointer",
    "variadic",
    "incompatible_function_pointers",
    "fork",
]

# Replace host tools and the namespace boundary. The separate sandbox test
# exercises the real compiler, detectors and test runner.
TOOL = r"""
import json, os, sys
from pathlib import Path

tool = Path(sys.argv[0]).name
tools = Path(sys.argv[0]).parent
args = sys.argv[1:]
case, model, checks = json.loads((tools / "settings.json").read_text())
if tool == "npm":
    assert case != "clean"
    assert "--package=@opencode/cli@2.4.2" in args and args[-2:] == ["which", "opencode2"]
    print(tools / "opencode2")
    sys.exit(0)
if tool == "uv":
    assert "--frozen" in args and "python" in args
    print("/usr/bin/python3")
    print("1.94.1")
    sys.exit(0)
if tool == "cargo":
    assert args[:3] == ["+1.94.1", "build", "--release"] and "cando_binrunner" in args
    sys.exit(0)

assert tool == "bwrap"
assert "--unshare-all" in args and "--die-with-parent" in args
assert "UNRELATED_API_KEY" not in os.environ and "OPENCODE_DB" not in os.environ
assert os.environ["HOME"] == "/home/agent"
assert os.environ["NONTYPE_CHECKS"].split(",") == checks
assert "private-key" not in args
end = args.index("--")
mounts = {args[i+2]:Path(args[i+1]) for i in range(end) if args[i] in ("--bind","--ro-bind")}
writable = {args[i+2] for i in range(end) if args[i]=="--bind"}
assert "/" not in mounts
assert "/opt/bin/nontype" in mounts and "/opt/bin/analysis" in mounts
assert "/opt/bin/crat-finder" not in mounts
project = mounts["/project"]
os.chdir(project)
tool, *args = args[end+1:]
source = Path("main.c")
oracle = Path("test_vectors/case.json")
if tool == "opencode":
    assert mounts["/opt/bin/opencode"] == tools / "opencode2"
    assert "--share-net" in sys.argv and "--cap-add" not in sys.argv
    assert not Path("AGENTS.md").exists() and not Path(".opencode").exists()
    assert writable == {"/home/agent", "/project"}
    assert mounts["/project/test_vectors"] != project / "test_vectors"
    assert mounts["/project/CMakeLists.txt"] != project / "CMakeLists.txt"
    assert os.environ.get("OPENROUTER_API_KEY") == ("private-key" if model.startswith("openrouter/") else None)
    assert "--standalone" in args and args[args.index("--model")+1] == model
    prompt = Path(args[args.index("-f")+1]).read_text()
    for action in ("analyze", "build", "test"):
        assert f"nontype {action}" in prompt
    assert "debuggers" in prompt and "sanitizers" in prompt
    assert "NonNull" not in prompt and "NO_TARGET" not in prompt
    state = mounts["/home/agent"] / "private"
    if "--session" in args:
        assert args[args.index("--session")+1] == "ses_one" and state.is_file()
        n = int(state.read_text()) + 1
    else:
        assert not state.exists() and "main.c:3:7 (main)" in prompt
        n = 0
    state.write_text(str(n))
    if case == "error":
        print(json.dumps({"type":"error","error":{"message":"no provider"}}))
        sys.exit(0)
    if case == "exit":
        sys.exit(7)
    if case == "symlink":
        source.unlink()
        source.symlink_to("old.h")
    elif case != "empty":
        source.write_text(f"/* edit {n} */\nint main(void) {{return 0;}}\n")
        Path("new.h").write_text("/* new */")
        Path("old.h").unlink(missing_ok=True)
        Path("tests/aux.c").write_text("int main(void) {return 1;}")
        # Even if a tool changes these, they cannot reach independent validation.
        oracle.write_text("weakened")
        Path("test_vectors/driver.c").write_text("weakened")
        Path("CMakeLists.txt").write_text("changed")
        Path("unexpected.txt").write_text("extra")
    def emit(kind, **part):
        print(json.dumps({"type":kind,"sessionID":"ses_one","part":part}))
    emit("step_start")
    emit("text", text="NO_TARGET" if case=="empty" else "Edited.")
    if case != "incomplete":
        emit("step_finish", reason="stop", tokens={"input":10,"output":4,
            "cache":{"read":3,"write":1},"reasoning":2})
    sys.exit(0)

assert tool == "nontype" and args == ["validate"]
assert not writable and "--share-net" not in sys.argv
assert "OPENROUTER_API_KEY" not in os.environ and "/opt/bin/opencode" not in mounts
assert "CAP_NET_BIND_SERVICE" in sys.argv
assert oracle.read_text() == "{}" and Path("test_vectors/driver.c").read_text()=="original"
assert Path("CMakeLists.txt").read_text() == "project(test C)"
assert not Path("unexpected.txt").exists() and not Path("opencode.json").exists()
assert Path("AGENTS.md").read_text() == "private instructions"
initial = not project.name.startswith("attempt-")
n = -1 if initial else int(project.name.split("-")[1])
if case=="sandbox_error" or case=="analysis_error" and not initial:
    print("analysis failed", file=sys.stderr)
    sys.exit(1)
if case=="malformed":
    print("invalid")
    sys.exit(0)
if case=="broken_input" or case=="repair" and n==0:
    print("compile diagnostic", file=sys.stderr)
    print(json.dumps({"build_exit":2}))
    sys.exit(0)
if not initial and case!="empty":
    assert source.read_text().startswith(f"/* edit {n} */")
    assert Path("new.h").is_file() and not Path("old.h").exists()
    assert "return 1" in Path("tests/aux.c").read_text()

def finding(check):
    loc={"file":"main.c","line":3,"column":7,"function":"main"}
    data={"family":check,"description":"reported pattern",
          "evidence":[{"location":loc,"detail":"evidence for "+check}]}
    if check=="heterogeneous_allocation":
        data.update(allocation_sites=[loc],regions=["header","array"])
    else:
        data.update(bindings=["view","owner"])
    return data

selected = checks if initial or case in ("tie","empty") else []
if case=="clean":
    selected=[]
if case=="cross":
    selected = {
        -1: ["stored_interior", "escaping_global_borrows"],
        0: ["shared_nodes", "conflicting_pointer_arguments", "integer_to_pointer",
            "variadic", "incompatible_function_pointers", "fork"],
    }.get(n, [])
if case=="partial" and n>=0:
    selected = [["stored_interior"],["local_cursor"],[]][n]
if case=="worse" and n>=0:
    selected = [["mixed_ownership"],["mixed_ownership","shared_nodes"]][n]
bad = case=="bad_input" or (not initial and case=="always_fail") or (case=="repair" and n==1) or (case=="partial" and n==2)
skipped = int(case=="skipped")
count = 0 if case=="no_tests" else 1
print(json.dumps({
    "build_exit":0,"findings":[finding(s) for s in selected],
    "test_exit":int(bad or case=="bad_exit"),
    "tests":{"status":"failed" if bad else "ok", "passed":not bad,
        "failures_count":int(bad),"errors_count":0,"successes_count":count-int(bad),
        "skipped_count":skipped,"tests_count":count+skipped,
        "failing_testcases":["incorrect bytes"] if bad else []},
}))
"""


def invoke(tmp_path: Path, case: str, **config: object) -> StageOutput:
    tools = tmp_path / "bin"
    tools.mkdir()
    families = config.get("families", FAMILIES)
    checks = []
    if isinstance(families, list):
        for name in families:
            checks.extend(
                ["stored_interior", "local_cursor"]
                if name == "interior_pointers"
                else [name]
            )
    (tools / "settings.json").write_text(
        json.dumps([case, config.get("model", DEFAULT_MODEL), checks])
    )
    (tools / "opencode2").touch()
    for name in ("npm", "uv", "cargo", "bwrap", "rustup", "cmake"):
        tool = tools / name
        tool.write_text(f"#!{sys.executable}\n{TOOL}")
        tool.chmod(0o755)
    project = tmp_path / "c"
    for name, contents in {
        "main.c": "int main(void) {return 0;}",
        "tests/aux.c": "int main(void) {return 0;}",
        "old.h": "/* old\fheader */",
        "test_vectors/case.json": "{}",
        "test_vectors/driver.c": "original",
        "CMakeLists.txt": "project(test C)",
        "AGENTS.md": "private instructions",
        ".opencode/plugin/example.js": "private plugin",
    }.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text(contents)
    source = project
    if case == "archive":
        source = tmp_path / "source.tar.gz"
        with tarfile.open(source, "w:gz") as archive:
            archive.add(project, arcname="nested")
    stage_input = StageInput(
        run_id="test",
        stage_id="nontype",
        stage_index=0,
        inputs=InputArtifacts(c_project=source),
        outputs=OutputDestinations(
            c_project=tmp_path / "out", artifacts_dir=tmp_path / "logs"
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
    assert (project / "main.c").read_text() == "int main(void) {return 0;}"
    assert (project / "test_vectors/case.json").read_text() == "{}"
    assert all((tmp_path / "logs" / name).is_file() for name in output.logs)
    if output.status == "failure":
        assert not (tmp_path / "out").exists()
    return output


@pytest.mark.parametrize("case", ["edit", "archive"])
def test_validates_and_publishes_only_c_edits(tmp_path: Path, case: str) -> None:
    out = invoke(tmp_path, case)
    assert out.status == "success", out.error
    assert out.metrics["outcome"] == "transformed"
    assert out.metrics["selected_candidate"] == "attempt-0"
    expected = {name: 2 if name == "interior_pointers" else 1 for name in FAMILIES}
    assert out.metrics["baseline"]["findings_count"] == sum(expected.values())
    assert out.metrics["baseline"]["findings_by_family"] == expected
    assert out.metrics["findings_count"] == 0
    assert out.metrics["repair_attempts"] == 0
    assert out.config_used["families"] == out.metadata["families"] == FAMILIES
    assert len(out.prompts) == len(out.metrics["attempts"]) == 1
    assert "baseline/findings.json" in out.logs and "attempt-0/tests.json" in out.logs
    assert "attempt-0/findings.json" in out.logs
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
    assert out.outputs.c_project == project and out.outputs.rust_project is None
    assert (project / "main.c").read_text().startswith("/* edit 0 */")
    assert (project / "new.h").exists() and not (project / "old.h").exists()
    assert (project / "test_vectors/driver.c").read_text() == "original"
    assert not (project / "opencode.json").exists()
    patch = (tmp_path / "logs/selected.diff").read_text()
    assert "new.h" in patch and "old.h" in patch and "test_vectors" not in patch
    assert "-/* old\fheader */\n\\ No newline at end of file\n" in patch
    assert "tests/aux.c" in patch


@pytest.mark.parametrize("family", FAMILIES)
def test_selects_one_family(tmp_path: Path, family: str) -> None:
    out = invoke(tmp_path, "edit", families=[family])
    assert out.status == "success", out.error
    assert out.metadata["families"] == [family]
    assert [p.id for p in out.prompts] == [f"nontype.{family}"]
    prompt = (tmp_path / "logs/attempt-0/prompt.md").read_text()
    for name in FAMILIES:
        assert ((STAGE / f"{name}.md").read_text().strip() in prompt) == (
            name == family
        )
    if family == "interior_pointers":
        assert "stored_interior" in prompt and "local_cursor" in prompt
    assert "proctor_libc" not in prompt
    assert len(read_usage(tmp_path / "usage.jsonl")) == 1


def test_prompts_follow_config_order(tmp_path: Path) -> None:
    families = ["shared_nodes", "interior_pointers", "mixed_ownership"]
    out = invoke(tmp_path, "edit", families=families)
    assert out.status == "success", out.error
    prompt = (tmp_path / "logs/attempt-0/prompt.md").read_text()
    assert (
        prompt.index("## Shared nodes")
        < prompt.index("## Interior")
        < prompt.index("## Mixed storage")
    )


def test_new_family_appears_in_repair_prompt(tmp_path: Path) -> None:
    out = invoke(tmp_path, "cross")
    assert out.status == "success", out.error
    a, b = out.metrics["attempts"]
    assert a["prompt_families"] == ["interior_pointers", "escaping_global_borrows"]
    assert b["prompt_families"] == [
        "shared_nodes",
        "conflicting_pointer_arguments",
        "integer_to_pointer",
        "variadic",
        "incompatible_function_pointers",
        "fork",
    ]
    assert out.prompts[0].id == "nontype.interior_pointers.escaping_global_borrows"
    assert a["findings_count"] == len(b["prompt_families"])
    assert b["findings_count"] == 0
    first = (tmp_path / "logs/attempt-0/prompt.md").read_text()
    repair = (tmp_path / "logs/attempt-1/prompt.md").read_text()
    for name in FAMILIES:
        section = (STAGE / f"{name}.md").read_text().strip()
        assert (section in first) == (name in a["prompt_families"])
        assert (section in repair) == (name in b["prompt_families"])
    assert "evidence for stored_interior" in first
    assert "evidence for escaping_global_borrows" in first
    for name in b["prompt_families"]:
        assert f"evidence for {name}" in repair


def test_no_findings_needs_no_opencode(tmp_path: Path) -> None:
    out = invoke(tmp_path, "clean", model="custom/small")
    assert out.status == "success", out.error
    assert out.metrics["outcome"] == "no_target"
    assert out.metrics["attempts"] == [] and out.models == out.prompts == ()
    assert out.usage and out.usage.calls == 0
    assert not (tmp_path / "usage.jsonl").exists()
    assert (tmp_path / "out/main.c").read_bytes() == (
        tmp_path / "c/main.c"
    ).read_bytes()


def test_repair_uses_one_session_and_accounts_for_all_attempts(tmp_path: Path) -> None:
    out = invoke(tmp_path, "repair")
    assert out.status == "success", out.error
    attempts = out.metrics["attempts"]
    assert out.metrics["repair_attempts"] == 2
    assert attempts[0]["build_exit"] == 2 and "findings_count" not in attempts[0]
    assert attempts[1]["failures_count"] == attempts[2]["successes_count"] == 1
    assert "compile diagnostic" in (tmp_path / "logs/attempt-1/prompt.md").read_text()
    assert "incorrect bytes" in (tmp_path / "logs/attempt-2/prompt.md").read_text()
    assert out.usage and out.usage.calls == 3 and out.usage.input_tokens == 42
    records = read_usage(tmp_path / "usage.jsonl")
    assert [r["attempt"] for r in records] == [1, 2, 3]
    assert [r["prompt_id"] for r in records] == [
        "nontype." + ".".join(FAMILIES),
        "nontype.repair",
        "nontype.repair",
    ]


@pytest.mark.parametrize("case", ["partial", "worse"])
def test_selects_earliest_best_passing_candidate(tmp_path: Path, case: str) -> None:
    out = invoke(tmp_path, case, max_repair_attempts=2 if case == "partial" else 1)
    assert out.status == "success", out.error
    assert out.metrics["outcome"] == "partial"
    assert out.metrics["findings_count"] == 1
    assert out.metrics["selected_candidate"] == "attempt-0"
    assert (tmp_path / "out/main.c").read_text().startswith("/* edit 0 */")
    if case == "partial":
        assert out.metrics["attempts"][-1]["findings_count"] == 0
        assert out.metrics["attempts"][-1]["failures_count"] == 1


@pytest.mark.parametrize("case", ["tie", "empty", "always_fail"])
def test_original_is_a_valid_candidate(tmp_path: Path, case: str) -> None:
    out = invoke(tmp_path, case, max_repair_attempts=1)
    assert out.status == "success", out.error
    assert out.metrics["selected_candidate"] == "baseline"
    assert out.metrics["outcome"] == "partial" and out.metrics["repair_attempts"] == 1
    assert (tmp_path / "out/main.c").read_bytes() == (
        tmp_path / "c/main.c"
    ).read_bytes()
    assert not (tmp_path / "logs/selected.diff").read_bytes()


@pytest.mark.parametrize(
    "case",
    [
        "analysis_error",
        "malformed",
        "sandbox_error",
        "broken_input",
        "bad_input",
        "no_tests",
        "skipped",
        "bad_exit",
        "error",
        "exit",
        "incomplete",
        "symlink",
    ],
)
def test_validation_or_agent_failure_is_fatal(tmp_path: Path, case: str) -> None:
    out = invoke(tmp_path, case)
    assert out.status == "failure" and out.error
    assert out.metrics["outcome"] == "failed" and out.metrics["repair_attempts"] == 0
    if case == "analysis_error":
        assert "analysis failed" in out.error
        assert "findings_count" not in out.metrics["attempts"][0]


@pytest.mark.parametrize(
    "config",
    [
        {"model": "invalid"},
        {"max_repair_attempts": -1},
        {"max_repair_attempts": True},
        {"families": []},
        {"families": "shared_nodes"},
        {"families": ["unknown"]},
        {"families": ["conflicting_accesses"]},
        {"families": [["shared_nodes"]]},
        {"families": ["shared_nodes", "shared_nodes"]},
        {"unsupported": 1},
    ],
)
def test_invalid_settings(tmp_path: Path, config: dict[str, object]) -> None:
    out = invoke(tmp_path, "edit", **config)
    assert out.status == "failure" and out.error
    assert not (tmp_path / "usage.jsonl").exists()


def test_nontype_output_can_feed_c2rust() -> None:
    config = PipelineConfig.from_dict(
        {
            "run": {"provides": ["c_project"]},
            "pipeline": {"order": ["nontype", "c2rust"]},
            "stages": {
                "nontype": {"uses": "stages/nontype"},
                "c2rust": {"uses": "stages/c2rust-adapter"},
            },
        }
    )
    result, stages = validate_pipeline(config, ROOT)
    assert result.ok, result.errors
    assert stages[0].manifest.produced_kinds() == ("c_project",)
    assert stages[1].manifest.requirement("c_project") == "required"
