"""One private OpenCode session per Rust project."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

from proctor.contracts import ModelInfo, PromptUse, StageInput, UsageSummary
from proctor.llm.types import RequestMetadata, Usage
from proctor.usage.tracker import UsageTracker

CLI = "@opencode/cli@2.4.2"


class OpenCode:
    def __init__(self, request: StageInput, model: str, project: Path) -> None:
        self.model = ModelInfo(*model.split("/", 1))
        self.project = project
        self.session = None
        self.steps: list[Usage] = []
        self.prompts: list[PromptUse] = []
        self.tracker = None
        if request.framework.usage_log is not None:
            self.tracker = UsageTracker(
                request.framework.usage_log,
                run_id=request.run_id,
                stage=request.stage_id,
                item=request.item,
            )

        # Keep v2's database separate from the system OpenCode used by other stages.
        state = project.parent / "opencode"
        self.env = os.environ.copy()
        for area in ("CONFIG", "DATA", "CACHE", "STATE"):
            self.env[f"XDG_{area}_HOME"] = str(state / area.lower())
        runtime = state / "runtime"
        runtime.mkdir(mode=0o700, parents=True)
        self.env["XDG_RUNTIME_DIR"] = str(runtime)
        self.env["OPENCODE_DISABLE_AUTOUPDATE"] = "true"
        self.env.pop("OPENCODE_DB", None)
        self.env.pop("OPENCODE_CONFIG_DIR", None)
        self.env["GIT_CEILING_DIRECTORIES"] = str(project.parent)

    def summary(self) -> UsageSummary:
        return UsageSummary(
            calls=len(self.steps),
            input_tokens=sum(s.input_tokens for s in self.steps),
            cached_input_tokens=sum(s.cached_input_tokens for s in self.steps),
            output_tokens=sum(s.output_tokens for s in self.steps),
            reasoning_tokens=sum(s.reasoning_tokens or 0 for s in self.steps),
        )

    def run(self, prompt: str, logs: Path) -> str:
        purpose = "repair" if self.prompts else "interior_pointer"
        self.prompts.append(PromptUse(f"nontype.{purpose}", 1))
        (logs / "prompt.md").write_text(prompt, encoding="utf-8")
        attachment = self.project / ".nontype-prompt.md"
        attachment.write_text(prompt, encoding="utf-8")
        command = [
            "npm",
            "exec",
            "--yes",
            "--prefer-offline",
            "--",
            CLI,
            "run",
            "--standalone",
            "--auto",
            "--format",
            "json",
            "--model",
            f"{self.model.provider}/{self.model.model}",
            "-f",
            str(attachment),
        ]
        if self.session:
            command.extend(["--session", self.session])
        else:
            command.extend(["--title", "Recover interior pointers"])
        command.append("Follow the attached instructions in this project.")
        trajectory = logs / "trajectory.jsonl"
        with trajectory.open("wb") as out, (logs / "agent.stderr").open("wb") as err:
            result = subprocess.run(
                command,
                cwd=self.project,
                env=self.env,
                stdout=out,
                stderr=err,
                stdin=subprocess.DEVNULL,
            )
        reply, reason = self._read_events(trajectory, prompt)
        if result.returncode:
            raise RuntimeError(
                f"OpenCode exited with {result.returncode}. See {logs.name}/agent.stderr"
            )
        if reason != "stop":
            raise RuntimeError(
                f"OpenCode did not finish normally. See {logs.name}/trajectory.jsonl"
            )
        return reply

    def _read_events(self, path: Path, prompt: str) -> tuple[str, str | None]:
        metadata = RequestMetadata(
            prompt_id=self.prompts[-1].id,
            prompt_version=self.prompts[-1].version,
            prompt_hash=hashlib.sha256(prompt.encode()).hexdigest(),
        )
        reply = ""
        reason = None
        start = None
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                event = json.loads(line)
                kind = event["type"]
                if kind == "error":
                    raise RuntimeError(
                        f"OpenCode reported an error. See {path.parent.name}/{path.name}"
                    )
                part = event.get("part", {})
                if kind == "text":
                    reply = part["text"]
                elif kind == "step_start":
                    reason = None
                    start = event.get("timestamp")
                elif kind == "step_finish":
                    self.session = event["sessionID"]
                    reason = part["reason"]
                    tokens = part["tokens"]
                    cache = tokens.get("cache", {})
                    read = cache.get("read", 0)
                    reasoning = tokens.get("reasoning", 0)
                    # OpenCode reports uncached input and non-reasoning output.
                    usage = Usage(
                        input_tokens=tokens["input"] + read + cache.get("write", 0),
                        cached_input_tokens=read,
                        output_tokens=tokens["output"] + reasoning,
                        reasoning_tokens=reasoning,
                    )
                    self.steps.append(usage)
                    if self.tracker:
                        self.tracker.record(
                            metadata=metadata,
                            provider=self.model.provider,
                            model=self.model.model,
                            usage=usage,
                            latency_s=(event["timestamp"] - start) / 1000
                            if start
                            else 0,
                            finish_reason=reason,
                            attempt=len(self.prompts),
                        )
        return reply.strip(), reason
