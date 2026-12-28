"""Restricted filesystem for OpenCode and independent candidate validation."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

CLI = "@opencode/cli@2.4.2"
CRAT = Path(__file__).resolve().parents[1] / "crat"
TESTINFRA = Path(__file__).resolve().parents[1] / "test-infrastructure"
CANDO = TESTINFRA / "src/test_infrastructure/cando2/resources/cando2"
PROJECT = "/project"
REFERENCE = "/c-reference"


def executable(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"nontype requires {name} on PATH")
    return path


class Sandbox:
    def __init__(self, work: Path, source: Path) -> None:
        self.bwrap = executable("bwrap")
        self.source = source
        self.home = work / "home"
        self.home.mkdir(mode=0o700)
        # Resolve the pinned native executable before entering the private root.
        # Never run npm against files edited by the agent.
        self.cli = Path(
            subprocess.check_output(
                [
                    "npm",
                    "exec",
                    "--yes",
                    "--prefer-offline",
                    f"--package={CLI}",
                    "--",
                    "which",
                    "opencode2",
                ],
                cwd=work,
                text=True,
            ).strip()
        ).resolve(strict=True)

        # Use the test stage's own interpreter and runner toolchain. A dedicated
        # cache avoids exposing other projects' build products in Cando's target.
        python, runner = subprocess.check_output(
            [
                "uv",
                "run",
                "--frozen",
                "--directory",
                str(TESTINFRA),
                "python",
                "-c",
                "import sys; from test_infrastructure.cando2.models import DEFAULT_RUNNER_TOOLCHAIN; "
                "print(sys._base_executable); print(DEFAULT_RUNNER_TOOLCHAIN)",
            ],
            text=True,
        ).splitlines()
        self.python = Path(python).parent.parent
        if not self.python.is_absolute() or self.python == Path("/"):
            raise ValueError("Expected the test runner's Python installation directory")
        self.cache = CANDO / "target/nontype"
        subprocess.run(
            [
                "cargo",
                f"+{runner}",
                "build",
                "--release",
                "--locked",
                "--bin",
                "cando_binrunner",
                "--target-dir",
                str(self.cache),
            ],
            cwd=CANDO,
            check=True,
        )
        subprocess.run(
            ["cargo", "build", "--release", "--locked", "--bin", "crat-finder"],
            cwd=CRAT,
            check=True,
        )
        self.sysroot = subprocess.check_output(
            ["rustc", "--print", "sysroot"], cwd=CRAT, text=True
        ).strip()

    def run(
        self,
        project: Path,
        command: list[str],
        *,
        provider: str | None = None,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[bytes]:
        cargo = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo"))
        rustup = Path(os.environ.get("RUSTUP_HOME", Path.home() / ".rustup"))
        env = {
            "HOME": "/home/agent",
            "PATH": "/opt/bin:/usr/bin:/bin",
            "SHELL": "/bin/bash",
            "LANG": "C.UTF-8",
            "CARGO_HOME": str(cargo),
            "RUSTUP_HOME": str(rustup),
            "UV_NO_SYNC": "1",
            "UV_OFFLINE": "1",
            "PROCTOR_TESTINFRA_ROOT": str(TESTINFRA),
        }
        args = [
            self.bwrap,
            "--die-with-parent",
            "--new-session",
            "--unshare-all",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--bind",
            str(project),
            PROJECT,
            "--chdir",
            PROJECT,
        ]

        def readonly(source: Path | str, dest: str | None = None) -> None:
            args.extend(["--ro-bind", str(source), dest or str(source)])

        # Reuse the original oracle, including when build scripts run. The
        # executable's Rust driver under src/ is still part of the edit.
        for name in (".scripts", "test_vectors", "tests"):
            if (self.source / name).exists():
                readonly(self.source / name, f"{PROJECT}/{name}")

        for path in (
            "/usr",
            "/bin",
            "/lib",
            "/lib64",
            "/etc/alternatives",
            "/etc/passwd",
            "/etc/group",
            "/etc/nsswitch.conf",
            "/etc/hosts",
            "/etc/services",
            "/etc/resolv.conf",
            "/etc/ssl/certs",
            "/etc/ld.so.cache",
        ):
            if Path(path).exists():
                readonly(path)
        readonly(executable("rustup"), "/opt/bin/rustup")
        for name in (
            "cargo",
            "rustc",
            "rustdoc",
            "rustfmt",
            "cargo-fmt",
            "cargo-clippy",
            "clippy-driver",
        ):
            args.extend(["--symlink", "rustup", f"/opt/bin/{name}"])
        readonly(rustup / "toolchains")
        if (cargo / "registry").is_dir():
            args.extend(
                [
                    "--overlay-src",
                    str(cargo / "registry"),
                    "--tmp-overlay",
                    str(cargo / "registry"),
                ]
            )
        readonly(executable("uv"), "/opt/bin/uv")
        if self.python != Path("/usr"):
            readonly(self.python)
        for name in ("src", ".venv", "uv.lock", "pyproject.toml"):
            readonly(TESTINFRA / name)
        args.extend(
            ["--overlay-src", str(self.cache), "--tmp-overlay", str(CANDO / "target")]
        )

        if provider is not None:
            args.extend(["--share-net", "--bind", str(self.home), env["HOME"]])
            readonly(self.cli, "/opt/bin/opencode")
            if rg := shutil.which("rg"):
                readonly(rg, "/opt/bin/rg")
            reference = project.parent / "c-reference"
            if reference.exists():
                readonly(reference, REFERENCE)
            env["OPENCODE_DISABLE_AUTOUPDATE"] = "true"
            key = provider.upper().replace("-", "_") + "_API_KEY"
            if key in os.environ:
                env[key] = os.environ[key]
        else:
            # Some supplied servers bind privileged ports. Only the private
            # network namespace gets this capability, mapped to the caller's UID.
            args.extend(
                [
                    "--dir",
                    env["HOME"],
                    "--uid",
                    "0",
                    "--gid",
                    "0",
                    "--cap-drop",
                    "ALL",
                    "--cap-add",
                    "CAP_NET_BIND_SERVICE",
                ]
            )
            env["CARGO_NET_OFFLINE"] = "true"
            if command[0] == "crat-finder":
                readonly(CRAT / "target/release/crat-finder", "/opt/bin/crat-finder")
                env["SYSROOT"] = self.sysroot
                env["LD_LIBRARY_PATH"] = f"{self.sysroot}/lib"
        return subprocess.run(
            [*args, "--", *command], env=env, stdin=subprocess.DEVNULL, **kwargs
        )
