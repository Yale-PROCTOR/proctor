"""One private OpenCode session per Rust project."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from sandbox import Sandbox

from proctor.contracts import ModelInfo, PromptUse, StageInput, UsageSummary
from proctor.llm.types import RequestMetadata, Usage
from proctor.usage.tracker import UsageTracker


class OpenCode:
    def __init__(
        self, request: StageInput, model: str, project: Path, families: list[str]
    ) -> None:
        self.model = ModelInfo(*model.split("/", 1))
        self.project = project
        self.transformation = ".".join(families)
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

    def summary(self) -> UsageSummary:
        return UsageSummary(
            calls=len(self.steps),
            input_tokens=sum(s.input_tokens for s in self.steps),
            cached_input_tokens=sum(s.cached_input_tokens for s in self.steps),
            output_tokens=sum(s.output_tokens for s in self.steps),
            reasoning_tokens=sum(s.reasoning_tokens or 0 for s in self.steps),
        )

    def run(self, prompt: str, logs: Path, sandbox: Sandbox) -> str:
        purpose = "repair" if self.prompts else self.transformation
        self.prompts.append(PromptUse(f"nontype.{purpose}", 2))
        (logs / "prompt.md").write_text(prompt, encoding="utf-8")
        attachment = self.project / ".nontype-prompt.md"
        attachment.unlink(missing_ok=True)
        attachment.write_text(prompt, encoding="utf-8")
        command = [
            "opencode",
            "run",
            "--standalone",
            "--auto",
            "--format",
            "json",
            "--model",
            f"{self.model.provider}/{self.model.model}",
            "-f",
            attachment.name,
        ]
        if self.session:
            command.extend(["--session", self.session])
        else:
            command.extend(["--title", "Recover Rust abstractions"])
        command.append("Follow the attached instructions in this project.")
        trajectory = logs / "trajectory.jsonl"
        with trajectory.open("wb") as out, (logs / "agent.stderr").open("wb") as err:
            result = sandbox.run(
                self.project,
                command,
                provider=self.model.provider,
                stdout=out,
                stderr=err,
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
