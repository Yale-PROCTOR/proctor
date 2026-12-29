"""Restricted filesystem for OpenCode and independent candidate validation."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from functools import cached_property
from pathlib import Path
from typing import Any

import clang

CLI = "@opencode/cli@2.4.2"
HERE = Path(__file__).resolve().parent
TESTINFRA = Path(__file__).resolve().parents[1] / "test-infrastructure"
CANDO = TESTINFRA / "src/test_infrastructure/cando2/resources/cando2"
PROJECT = "/project"


def executable(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"nontype requires {name} on PATH")
    return path


class Sandbox:
    def __init__(
        self, work: Path, source: Path, checks: tuple[str, ...], item: str
    ) -> None:
        self.bwrap = executable("bwrap")
        self.source = source
        self.checks = checks
        self.item = item
        self.test_count = sum(
            1 for path in (source / "test_vectors").rglob("*.json") if path.is_file()
        )
        if not self.test_count:
            raise ValueError("Expected supplied JSON tests under test_vectors/")
        self.home = work / "home"
        self.home.mkdir(mode=0o700)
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

    @cached_property
    def cli(self) -> Path:
        # Resolve the pinned native executable before entering the private root.
        # Never run npm against files edited by the agent.
        return Path(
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
                cwd=self.home.parent,
                text=True,
            ).strip()
        ).resolve(strict=True)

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
            "NONTYPE_CHECKS": ",".join(self.checks),
            "NONTYPE_ITEM": self.item,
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
            "--bind" if provider else "--ro-bind",
            str(project),
            PROJECT,
            "--chdir",
            PROJECT,
        ]

        def readonly(source: Path | str, dest: str | None = None) -> None:
            args.extend(["--ro-bind", str(source), dest or str(source)])

        if provider:
            # Test drivers compiled into the executable may live under tests/.
            # Only the external vectors and build definitions are immutable.
            for name in (
                "test_vectors",
                "CMakeLists.txt",
                "CMakePresets.json",
                "opencode.json",
            ):
                path = project / name if name == "opencode.json" else self.source / name
                if path.exists():
                    readonly(path, f"{PROJECT}/{name}")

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
        for name in ("cargo", "rustc"):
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
        # Mount just the check command, the detector modules and libclang.
        # The stage environment may use a different Python from testinfra.
        python = Path(sys.executable).resolve()
        for prefix in {self.python, python.parent.parent}:
            if prefix != Path("/usr"):
                readonly(prefix)
        args.extend(["--symlink", str(python), "/opt/bin/python3"])
        readonly(HERE / "check.py", "/opt/bin/nontype")
        readonly(HERE / "analyze.py", "/opt/bin/analyze.py")
        readonly(HERE / "analysis", "/opt/bin/analysis")
        readonly(Path(clang.__file__).parent, "/opt/bin/clang")
        cmake = Path(executable("cmake")).resolve()
        if cmake.parent != Path("/usr/bin"):
            readonly(cmake, "/opt/bin/cmake")
            for data in (cmake.parent.parent / "share").glob("cmake-*"):
                readonly(data, f"/opt/share/{data.name}")
        for name in ("src", ".venv", "pyproject.toml"):
            readonly(TESTINFRA / name)
        args.extend(
            ["--overlay-src", str(self.cache), "--tmp-overlay", str(CANDO / "target")]
        )

        if provider is not None:
            args.extend(["--share-net", "--bind", str(self.home), env["HOME"]])
            readonly(self.cli, "/opt/bin/opencode")
            if rg := shutil.which("rg"):
                readonly(rg, "/opt/bin/rg")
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
        return subprocess.run(
            [*args, "--", *command], env=env, stdin=subprocess.DEVNULL, **kwargs
        )
