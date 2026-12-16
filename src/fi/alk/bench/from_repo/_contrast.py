"""Oracle-pass / nop-fail contrast verifier for ``alk bench from-repo``.

Runs every stage in fresh ``0o700`` isolated workspaces using ALK's bounded
subprocess runner — NEVER invokes Docker (AD-5 / S-20).
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import tarfile
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ..runners._shell_exec import _run_subprocess_bounded, _scrubbed_env
from ..runners.container_shell import _SAFE_GIT_ARGS, _force_rmtree
from ._discover import RepoCandidate

POST_FIX_RUNS = 3

_PYTEST_LINE_RE = re.compile(
    r"^([^\s:]+::[^\s]+)\s+(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b",
    re.MULTILINE,
)


@dataclass(frozen=True)
class ContrastOutcome:
    """Audit outcome of oracle-vs-nop contrast across ``contrast_runs`` post-fix runs."""

    status: Literal["verified", "partial", "failed", "skipped"]
    fail_to_pass: tuple[str, ...]
    pass_to_pass: tuple[str, ...]
    flaky: tuple[str, ...]
    reason: str
    pre_log_tail: str
    post_log_tail: str
    test_cmds: tuple[str, ...]
    oracle_reward: float = 0.0
    baseline_reward: float = 0.0


def parse_pytest_outcomes(output: str) -> dict[str, str]:
    """Parse ``pytest -v`` lines into ``{node_id: status}``."""
    outcomes: dict[str, str] = {}
    for m in _PYTEST_LINE_RE.finditer(output):
        node_id = m.group(1).strip()
        status = m.group(2).strip().upper()
        outcomes[node_id] = status
    return outcomes


def _checkout_base_tree(repo_path: Path, base_commit: str, dest: Path) -> None:
    """Materialize ``base_commit`` into ``dest`` cleanly without copying ``.git``."""
    git = shutil.which("git") or "git"
    fd, tmp_tar = tempfile.mkstemp(prefix="alk_from_repo_arch_", suffix=".tar")
    os.close(fd)
    tar_path = Path(tmp_tar)
    try:
        rc, _, err, timed_out = _run_subprocess_bounded(
            [git, *_SAFE_GIT_ARGS, "archive", "--format=tar", f"--output={tar_path}", base_commit],
            cwd=repo_path,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            timeout_seconds=30.0,
        )
        if timed_out or rc != 0:
            raise RuntimeError(f"git archive failed for {base_commit}: {err.strip()}")
        with tarfile.open(tar_path, mode="r:") as tf:
            for member in tf.getmembers():
                if not member.isfile() and not member.isdir():
                    continue
                target = (dest / member.name).resolve()
                target.relative_to(dest.resolve())
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src_fp = tf.extractfile(member)
                    if src_fp is not None:
                        target.write_bytes(src_fp.read())
    finally:
        tar_path.unlink(missing_ok=True)


def _apply_patch(dest: Path, patch_text: str) -> tuple[bool, str]:
    if not patch_text.strip():
        return True, ""
    git = shutil.which("git") or "git"
    rc, out, err, timed_out = _run_subprocess_bounded(
        [git, *_SAFE_GIT_ARGS, "apply", "--whitespace=nowarn", "-"],
        cwd=dest,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        timeout_seconds=30.0,
        stdin_bytes=patch_text.encode("utf-8"),
    )
    if timed_out:
        return False, "git apply timed out"
    return rc == 0, (out + "\n" + err).strip()


def _run_pytest_stage(
    workspace: Path,
    test_targets: Sequence[str],
    *,
    timeout_seconds: float,
) -> tuple[int, str, bool]:
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "-v",
        "--tb=short",
        "-o",
        "addopts=",
        *list(test_targets),
    ]
    env = _scrubbed_env(workspace, {"PYTHONPATH": str(workspace.resolve())})
    rc, out, err, timed_out = _run_subprocess_bounded(
        cmd,
        cwd=workspace,
        env=env,
        timeout_seconds=timeout_seconds,
    )
    combined = (out + ("\n" + err if err else "")).strip()
    return rc, combined, timed_out


def verify_candidate(
    candidate: RepoCandidate,
    *,
    contrast_runs: int = POST_FIX_RUNS,
    timeout_seconds: float = 120.0,
    min_fail_to_pass: int = 1,
    test_cmds: Sequence[str] | None = None,
    runner: Any = None,
) -> ContrastOutcome:
    """Run nop (base + test_patch) vs oracle (base + source_patch + test_patch) x ``contrast_runs``.

    Drops any test whose status varies across post-fix runs as flaky.
    """
    _ = runner
    runs = max(1, int(contrast_runs))
    targets = tuple(test_cmds) if test_cmds else tuple(candidate.test_files)
    cmd_summary = tuple(f"pytest -v {t}" for t in targets)

    # Stage 1: Baseline (nop) = base_commit + test_patch ONLY
    pre_ws = Path(tempfile.mkdtemp(prefix="alk_from_repo_pre_"))
    try:
        os.chmod(pre_ws, 0o700)
        _checkout_base_tree(candidate.repo_path, candidate.base_commit, pre_ws)
        ok_apply, apply_msg = _apply_patch(pre_ws, candidate.test_patch)
        if not ok_apply:
            return ContrastOutcome(
                status="failed",
                fail_to_pass=(),
                pass_to_pass=(),
                flaky=(),
                reason="infra_error",
                pre_log_tail=apply_msg[-1000:],
                post_log_tail="",
                test_cmds=cmd_summary,
            )
        pre_rc, pre_log, pre_to = _run_pytest_stage(
            pre_ws, targets, timeout_seconds=timeout_seconds
        )
        if pre_to:
            return ContrastOutcome(
                status="failed",
                fail_to_pass=(),
                pass_to_pass=(),
                flaky=(),
                reason="infra_error",
                pre_log_tail="pre-fix pytest timed out",
                post_log_tail="",
                test_cmds=cmd_summary,
            )
        pre_outcomes = parse_pytest_outcomes(pre_log)
    finally:
        _force_rmtree(pre_ws)

    # Stage 2: Oracle = base_commit + source_patch + test_patch across `runs` fresh workspaces
    post_runs: list[dict[str, str]] = []
    post_rcs: list[int] = []
    last_post_log = ""
    for _run_idx in range(runs):
        post_ws = Path(tempfile.mkdtemp(prefix="alk_from_repo_post_"))
        try:
            os.chmod(post_ws, 0o700)
            _checkout_base_tree(candidate.repo_path, candidate.base_commit, post_ws)
            ok_src, msg_src = _apply_patch(post_ws, candidate.source_patch)
            if not ok_src:
                return ContrastOutcome(
                    status="failed",
                    fail_to_pass=(),
                    pass_to_pass=(),
                    flaky=(),
                    reason="oracle_did_not_pass",
                    pre_log_tail=pre_log[-1000:],
                    post_log_tail=msg_src[-1000:],
                    test_cmds=cmd_summary,
                )
            ok_tst, msg_tst = _apply_patch(post_ws, candidate.test_patch)
            if not ok_tst:
                return ContrastOutcome(
                    status="failed",
                    fail_to_pass=(),
                    pass_to_pass=(),
                    flaky=(),
                    reason="oracle_did_not_pass",
                    pre_log_tail=pre_log[-1000:],
                    post_log_tail=msg_tst[-1000:],
                    test_cmds=cmd_summary,
                )
            rc_post, post_log, post_to = _run_pytest_stage(
                post_ws, targets, timeout_seconds=timeout_seconds
            )
            last_post_log = post_log
            if post_to:
                return ContrastOutcome(
                    status="failed",
                    fail_to_pass=(),
                    pass_to_pass=(),
                    flaky=(),
                    reason="oracle_did_not_pass",
                    pre_log_tail=pre_log[-1000:],
                    post_log_tail="post-fix pytest timed out",
                    test_cmds=cmd_summary,
                )
            post_rcs.append(rc_post)
            post_runs.append(parse_pytest_outcomes(post_log))
        finally:
            _force_rmtree(post_ws)

    all_nodes = sorted(set(pre_outcomes.keys()) | set().union(*(r.keys() for r in post_runs)))
    flaky: list[str] = []
    stable_post: dict[str, str] = {}
    for node in all_nodes:
        statuses = {r.get(node, "MISSING") for r in post_runs}
        if len(statuses) > 1:
            flaky.append(node)
        else:
            stable_post[node] = next(iter(statuses))

    f2p = tuple(
        node
        for node in all_nodes
        if node not in flaky
        and pre_outcomes.get(node) in {"FAILED", "ERROR"}
        and stable_post.get(node) == "PASSED"
    )
    p2p = tuple(
        node
        for node in all_nodes
        if node not in flaky
        and pre_outcomes.get(node) == "PASSED"
        and stable_post.get(node) == "PASSED"
    )
    pre_failing = [n for n, st in pre_outcomes.items() if st in {"FAILED", "ERROR"}]

    if not pre_failing and pre_rc == 0:
        return ContrastOutcome(
            status="failed",
            fail_to_pass=(),
            pass_to_pass=p2p,
            flaky=tuple(flaky),
            reason="baseline_did_not_fail",
            pre_log_tail=pre_log[-1000:],
            post_log_tail=last_post_log[-1000:],
            test_cmds=cmd_summary,
            oracle_reward=1.0 if all(rc == 0 for rc in post_rcs) else 0.0,
            baseline_reward=1.0,
        )

    if pre_failing and all(n in flaky for n in pre_failing):
        return ContrastOutcome(
            status="skipped",
            fail_to_pass=(),
            pass_to_pass=p2p,
            flaky=tuple(flaky),
            reason="flaky_only",
            pre_log_tail=pre_log[-1000:],
            post_log_tail=last_post_log[-1000:],
            test_cmds=cmd_summary,
            oracle_reward=0.0,
            baseline_reward=0.0,
        )

    if len(f2p) < max(1, int(min_fail_to_pass)):
        any_post_failed = any(st in {"FAILED", "ERROR"} for st in stable_post.values()) or any(
            rc != 0 for rc in post_rcs
        )
        return ContrastOutcome(
            status="failed" if any_post_failed else "skipped",
            fail_to_pass=f2p,
            pass_to_pass=p2p,
            flaky=tuple(flaky),
            reason="oracle_did_not_pass" if any_post_failed else "no_fail_to_pass",
            pre_log_tail=pre_log[-1000:],
            post_log_tail=last_post_log[-1000:],
            test_cmds=cmd_summary,
            oracle_reward=0.0,
            baseline_reward=0.0,
        )

    # Check if any stable non-flaky test failed in oracle runs
    if any(st in {"FAILED", "ERROR"} for st in stable_post.values()):
        return ContrastOutcome(
            status="failed",
            fail_to_pass=f2p,
            pass_to_pass=p2p,
            flaky=tuple(flaky),
            reason="oracle_did_not_pass",
            pre_log_tail=pre_log[-1000:],
            post_log_tail=last_post_log[-1000:],
            test_cmds=cmd_summary,
            oracle_reward=0.0,
            baseline_reward=0.0,
        )

    return ContrastOutcome(
        status="verified",
        fail_to_pass=f2p,
        pass_to_pass=p2p,
        flaky=tuple(flaky),
        reason="verified",
        pre_log_tail=pre_log[-1000:],
        post_log_tail=last_post_log[-1000:],
        test_cmds=cmd_summary,
        oracle_reward=1.0,
        baseline_reward=0.0,
    )


__all__ = [
    "POST_FIX_RUNS",
    "ContrastOutcome",
    "parse_pytest_outcomes",
    "verify_candidate",
]
