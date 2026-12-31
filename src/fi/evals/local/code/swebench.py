"""SWE-bench patch-apply and test harness gated by SWEBENCH_HARNESS_ENABLED."""

from __future__ import annotations

import dataclasses
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

SWEBENCH_ENV_VAR = "SWEBENCH_HARNESS_ENABLED"
_REPO_REF_RE = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)@([A-Za-z0-9_.-]+)$")
_PASSED_RE = re.compile(r"(\d+)\s+passed", re.IGNORECASE)
_FAILED_RE = re.compile(r"(\d+)\s+failed", re.IGNORECASE)

CmdRunner = Callable[[list[str], Path, float], tuple[int, str, str]]


@dataclasses.dataclass(frozen=True)
class SWEBenchResult:
    """Result of applying a patch and running a SWE-bench test specification."""

    all_pass: bool
    tests_passed: int
    tests_failed: int
    stdout: str
    stderr: str
    summary: str


def _default_cmd_runner(cmd: list[str], cwd: Path, timeout_s: float) -> tuple[int, str, str]:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def parse_repo_ref(repo_ref: str) -> tuple[str, str]:
    """Validate and split ``owner/repo@rev`` into ``(owner/repo, rev)``."""
    match = _REPO_REF_RE.fullmatch(repo_ref.strip())
    if not match:
        raise ValueError(
            f"Invalid repo_ref {repo_ref!r}; expected 'owner/repo@commit_or_ref'"
        )
    return match.group(1), match.group(2)


class SWEBenchHarness:
    """Apply a patch onto a temporary checkout and execute a SWE-bench test spec."""

    def __init__(
        self,
        *,
        timeout_s: float = 300.0,
        cmd_runner: CmdRunner | None = None,
        enabled: bool | None = None,
    ) -> None:
        self.timeout_s = max(10.0, float(timeout_s))
        self._run = cmd_runner or _default_cmd_runner
        self._enabled_override = enabled

    @property
    def enabled(self) -> bool:
        if self._enabled_override is not None:
            return self._enabled_override
        return os.environ.get(SWEBENCH_ENV_VAR, "").strip().lower() in {"1", "true", "yes"}

    @property
    def available(self) -> bool:
        if not self.enabled:
            return False
        if self._run is not _default_cmd_runner:
            return True
        return shutil.which("git") is not None and shutil.which("docker") is not None

    def apply_patch_and_test(
        self,
        repo_ref: str,
        patch: str,
        test_spec: Sequence[str],
    ) -> SWEBenchResult:
        """Clone ``repo_ref`` into a temp workspace, apply ``patch``, and run ``test_spec``."""
        if not self.available:
            return SWEBenchResult(
                all_pass=False,
                tests_passed=0,
                tests_failed=0,
                stdout="",
                stderr="",
                summary=f"SWE-bench harness disabled ({SWEBENCH_ENV_VAR}!=true)",
            )
        repo_slug, rev = parse_repo_ref(repo_ref)
        spec_cmd = [str(part) for part in test_spec if str(part).strip()]
        if not spec_cmd:
            raise ValueError("test_spec must be a non-empty command sequence")

        with tempfile.TemporaryDirectory(prefix="alk-swebench-") as tmp:
            root = Path(tmp)
            repo_dir = root / "repo"
            clone_url = f"https://github.com/{repo_slug}.git"
            code, out, err = self._run(
                ["git", "clone", "--depth", "1", clone_url, str(repo_dir)],
                root,
                self.timeout_s,
            )
            if code != 0:
                return SWEBenchResult(
                    all_pass=False,
                    tests_passed=0,
                    tests_failed=1,
                    stdout=out,
                    stderr=err,
                    summary=f"git clone failed for {repo_slug} (exit={code})",
                )
            repo_dir.mkdir(parents=True, exist_ok=True)
            code, out, err = self._run(
                ["git", "checkout", rev],
                repo_dir,
                self.timeout_s,
            )
            if code != 0:
                return SWEBenchResult(
                    all_pass=False,
                    tests_passed=0,
                    tests_failed=1,
                    stdout=out,
                    stderr=err,
                    summary=f"git checkout {rev} failed (exit={code})",
                )
            patch_file = root / "candidate.patch"
            patch_file.write_text(patch, encoding="utf-8")
            code, out, err = self._run(
                ["git", "apply", str(patch_file)],
                repo_dir,
                self.timeout_s,
            )
            if code != 0:
                return SWEBenchResult(
                    all_pass=False,
                    tests_passed=0,
                    tests_failed=1,
                    stdout=out,
                    stderr=err,
                    summary=f"git apply failed (exit={code})",
                )
            code, out, err = self._run(spec_cmd, repo_dir, self.timeout_s)
            combined = f"{out}\n{err}"
            pm = _PASSED_RE.search(combined)
            fm = _FAILED_RE.search(combined)
            passed = int(pm.group(1)) if pm else (1 if code == 0 else 0)
            failed = int(fm.group(1)) if fm else (0 if code == 0 else 1)
            ok = code == 0 and failed == 0
            return SWEBenchResult(
                all_pass=ok,
                tests_passed=passed,
                tests_failed=failed,
                stdout=out,
                stderr=err,
                summary=f"{'PASS' if ok else 'FAIL'} ({passed} passed, {failed} failed)",
            )
