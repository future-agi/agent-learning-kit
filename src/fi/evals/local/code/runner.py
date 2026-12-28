"""Docker-backed isolated code and test runner for local code evaluations."""

from __future__ import annotations

import dataclasses
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path

_LANGUAGE_IMAGES: dict[str, str] = {
    "python": "python:3.11-slim",
    "javascript": "node:20-slim",
    "go": "golang:1.22-alpine",
    "rust": "rust:1.78-slim",
}

_LANGUAGE_FILENAMES: dict[str, tuple[str, str]] = {
    "python": ("solution.py", "test_solution.py"),
    "javascript": ("solution.js", "solution.test.js"),
    "go": ("solution.go", "solution_test.go"),
    "rust": ("solution.rs", "test_solution.rs"),
}

_PASSED_RE = re.compile(r"(\d+)\s+passed", re.IGNORECASE)
_FAILED_RE = re.compile(r"(\d+)\s+failed", re.IGNORECASE)

ExecFn = Callable[[list[str], float], tuple[int, str, str]]


@dataclasses.dataclass(frozen=True)
class SandboxResult:
    """Structured outcome of running code/tests inside an isolated sandbox."""

    stdout: str
    stderr: str
    exit_code: int
    tests_passed: int
    tests_failed: int
    duration_ms: float
    timed_out: bool = False

    @property
    def all_pass(self) -> bool:
        return not self.timed_out and self.exit_code == 0 and self.tests_failed == 0

    @property
    def summary(self) -> str:
        if self.timed_out:
            return f"timed out after {self.duration_ms:.0f}ms"
        return (
            f"exit={self.exit_code} passed={self.tests_passed} "
            f"failed={self.tests_failed} ({self.duration_ms:.0f}ms)"
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "stdout": self.stdout,
            "stderr": self.stderr,
            "exit_code": self.exit_code,
            "tests_passed": self.tests_passed,
            "tests_failed": self.tests_failed,
            "duration_ms": self.duration_ms,
            "timed_out": self.timed_out,
            "all_pass": self.all_pass,
        }


def _default_exec(cmd: list[str], timeout_s: float) -> tuple[int, str, str]:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _parse_test_counts(stdout: str, stderr: str, exit_code: int) -> tuple[int, int]:
    combined = f"{stdout}\n{stderr}"
    passed_match = _PASSED_RE.search(combined)
    failed_match = _FAILED_RE.search(combined)
    passed = int(passed_match.group(1)) if passed_match else (1 if exit_code == 0 else 0)
    failed = int(failed_match.group(1)) if failed_match else (0 if exit_code == 0 else 1)
    return passed, failed


class SandboxedRunner:
    """Isolated Docker-backed runner with CPU timeout, memory cap, and network disabled."""

    def __init__(
        self,
        *,
        language: str = "python",
        timeout_s: float = 30.0,
        memory_limit: str = "1g",
        cpus: str = "1",
        image: str | None = None,
        executor: ExecFn | None = None,
    ) -> None:
        lang = language.strip().lower()
        if lang not in _LANGUAGE_IMAGES:
            supported = ", ".join(sorted(_LANGUAGE_IMAGES))
            raise ValueError(f"Unsupported language {language!r}; expected one of: {supported}")
        self.language = lang
        self.timeout_s = max(1.0, float(timeout_s))
        self.memory_limit = memory_limit
        self.cpus = cpus
        self.image = image or _LANGUAGE_IMAGES[lang]
        self._executor = executor or _default_exec

    @property
    def docker_available(self) -> bool:
        return shutil.which("docker") is not None

    def build_docker_command(self, workspace: Path) -> list[str]:
        """Build the ``docker run`` invocation for ``workspace``."""
        mount = f"{workspace.resolve()}:/workspace:rw"
        base = [
            "docker",
            "run",
            "--rm",
            "--network=none",
            f"--memory={self.memory_limit}",
            f"--cpus={self.cpus}",
            "--pids-limit=128",
            "-v",
            mount,
            "-w",
            "/workspace",
            self.image,
        ]
        if self.language == "python":
            return [*base, "python3", "-m", "unittest", "discover", "-s", "/workspace"]
        if self.language == "javascript":
            return [*base, "node", "--test", "/workspace/solution.test.js"]
        if self.language == "go":
            return [*base, "go", "test", "./..."]
        return [*base, "rustc", "--test", "/workspace/test_solution.rs", "-o", "/tmp/t"]

    def run_tests(
        self,
        code: str,
        test_cases: str | Sequence[str],
    ) -> SandboxResult:
        """Write ``code`` and ``test_cases`` into a temp workspace and run them in Docker."""
        src_name, test_name = _LANGUAGE_FILENAMES[self.language]
        test_source = (
            test_cases if isinstance(test_cases, str) else "\n\n".join(str(t) for t in test_cases)
        )
        start = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix="alk-sandbox-") as tmp:
            workspace = Path(tmp)
            (workspace / src_name).write_text(code, encoding="utf-8")
            (workspace / test_name).write_text(test_source, encoding="utf-8")
            cmd = self.build_docker_command(workspace)
            try:
                exit_code, stdout, stderr = self._executor(cmd, self.timeout_s)
            except subprocess.TimeoutExpired as exc:
                duration_ms = (time.perf_counter() - start) * 1000.0
                return SandboxResult(
                    stdout=str(exc.stdout or ""),
                    stderr=str(exc.stderr or "sandbox timeout"),
                    exit_code=124,
                    tests_passed=0,
                    tests_failed=1,
                    duration_ms=round(duration_ms, 2),
                    timed_out=True,
                )
        duration_ms = (time.perf_counter() - start) * 1000.0
        passed, failed = _parse_test_counts(stdout, stderr, exit_code)
        return SandboxResult(
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
            tests_passed=passed,
            tests_failed=failed,
            duration_ms=round(duration_ms, 2),
        )
