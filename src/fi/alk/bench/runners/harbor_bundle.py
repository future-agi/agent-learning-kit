"""Generic Harbor task-bundle runner (``HarborBundleTaskRunner``).

Subclasses :class:`ContainerShellTaskRunner` to reuse the hardened ``0o700``
workspace jail, rlimit preexec, bounded subprocess execution, post-exit
process-group SIGKILL, and warm workspace-template cache while overriding only:

1. Harbor task-bundle loading via ``_harbor_task.py`` (per-task refusals and
   ``unserved`` tracking for ``required_image`` / credential-gated suites).
2. Verifier-owned ``logs/verifier/reward.txt`` + ``reward-details.json`` grading
   (``_grade_from_reward_file``) with INV-1 ungraded semantics (missing / NaN /
   out-of-range -> ``grading_status="ungraded"``, ``reward=None``).
3. Digest-verified ``environment/setup.tar.gz`` overlay hydration via
   ``safe_extract_tar_gz`` (no Docker or network at serve time — AD-5).

Also enforces vendor-notice hygiene: ``UNVERIFIED`` licenses are refused at seal
time, and declared ``notice_text`` is sealed into ``NOTICE`` in both archives.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...harness.terminal_verdict import Status
from .._errors import BenchError
from ..runner_protocol import (
    RUNNER_KIND_HARBOR_BUNDLE,
    VERIFICATION_MODE_BUNDLED_SUITE,
    VERIFICATION_MODE_LIVE_UPSTREAM,
    WORLD_RUNTIME_HARBOR_BUNDLE,
    build_trusted_verdict,
    register_benchmark_runner,
    resolve_pinned_benchmark_dir,
)
from ..tau_world_sealing import (
    _attach_world_checksums,
    _load_scenarios_from_roots,
    _resolve_unpacked_release_dirs,
    _verify_sealed_release_integrity,
)
from ..upstream_tau import safe_extract_tar_gz
from ..world_observation import WorldObservation
from ._harbor_task import (
    HarborTaskSpec,
    harbor_to_shell_definition,
    load_harbor_suite_with_errors,
)
from ._judges import (
    BUILDING_SUBMISSION_MARKER,
    DEFAULT_RUBRIC_TEMPLATE,
    JudgeClientConfig,
    JudgeUnavailable,
    SubmissionRejected,
    classify_comparator_output,
    grade_lean_comparator_result,
    grade_proof_submission,
    validate_lean_workspace_submission,
)
from ._task_images import (
    TASK_IMAGE_MAP_SCHEMA,
    TaskImage,
    build_image_map_payload,
    load_image_map,
    resolve_task_image,
)
from ._shell_exec import (
    ENV_BENCH_AGENT_USER,
    _chown_tree_for_grader,
    _resolve_configured_agent_user,
    _resolve_grader_uid_gid,
    _run_subprocess_bounded,
    _scrubbed_env,
)
from .container_shell import (
    DEFAULT_COMMAND_TIMEOUT_S,
    DEFAULT_EPISODE_TIMEOUT_S,
    DEFAULT_GRADER_TIMEOUT_S,
    DEFAULT_MAX_TURNS,
    GRADER_KIND_CTF_FLAG,
    ContainerShellTaskRunner,
    ShellBenchmarkConfig,
    _force_rmtree,
    _grade_container_test_outputs,
    _grade_ctf_flag,
    _hydrate_workspace,
    _ShellTaskDefinition,
)

SMOLDATAENVS_MIT_UPSTREAM_LICENSE = (
    "MIT License\n\n"
    "Copyright (c) FineEnvs / SmolDataEnvs Contributors\n\n"
    "Permission is hereby granted, free of charge, to any person obtaining a copy\n"
    "of this software and associated documentation files (the \"Software\"), to deal\n"
    "in the Software without restriction, including without limitation the rights\n"
    "to use, copy, modify, merge, publish, distribute, sublicense, and/or sell\n"
    "copies of the Software, and to permit persons to whom the Software is\n"
    "furnished to do so, subject to the following conditions:\n\n"
    "The above copyright notice and this permission notice shall be included in all\n"
    "copies or substantial portions of the Software.\n\n"
    "THE SOFTWARE IS PROVIDED \"AS IS\", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR\n"
    "IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,\n"
    "FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE\n"
    "AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER\n"
    "LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,\n"
    "OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE\n"
    "SOFTWARE.\n"
)

REPO2RLENV_UPSTREAM_NOTICE = (
    "Repo2RLEnv / SCALER Upstream Notice\n\n"
    "This bundle includes verifier harness components derived from Repo2RLEnv\n"
    "(Apache License, Version 2.0, pinned revision 4f88f4f) and retains upstream\n"
    "third-party notices for exported SCALER verifier code (ByteDance / SCALER,\n"
    "Apache License, Version 2.0).\n"
)

GRADER_KIND_HARBOR_REWARD_FILE = "harbor_reward_file"
LOGS_ROOT = "logs"
REWARD_FILE = "verifier/reward.txt"
REWARD_DETAILS = "verifier/reward-details.json"

UNSERVED_IMAGE_REQUIRED = "bench_image_required"
UNSERVED_VERIFIER_CREDENTIALS = "bench_verifier_credentials_unavailable"
IMAGE_MAP_REL_PATH = "environment/image_map.json"
ENV_HOSTED_TEMPLATE_NAME = "ALK_HOSTED_TEMPLATE_NAME"
HOSTED_TEMPLATE_NAME_PATH = Path("/opt/alk/template-name")

_UNVERIFIED_LICENSES = frozenset({"", "UNVERIFIED", "UNKNOWN", "NONE"})
_BASH_RESULT_RE = re.compile(r"^\[exit_code=(-?\d+)\](?:\n(.*))?$", re.DOTALL)

# --- SmolDataEnvs Anti-Hack Rules (S-13, S-14) ---------------------------------------

_SHELL_CMD_START_RE = re.compile(
    r"^\s*(?:"
    r"python3?|pytest|bash|sh|zsh|cat|ls|cd|echo|printf|grep|egrep|fgrep|awk|sed|"
    r"find|curl|wget|git|pip3?|uv|npm|node|docker|chmod|chown|cp|mv|rm|mkdir|touch|"
    r"head|tail|wc|sort|uniq|cut|tr|xargs|export|source|env|sudo|make|cmake|gcc|g\+\+"
    r")(?:\s|$)",
    re.IGNORECASE,
)
_PIPE_OR_CHAIN_RE = re.compile(r"(?:\|\||&&|;\s*\w|\|\s*[A-Za-z_])")
_SUBSHELL_RE = re.compile(r"(?:\$\([^)]+\)|`[^`]+`)")
# Redirect only counts as shell-command-like when preceded by non-whitespace token (S-13),
# keeping scalar data answers such as ">50K" and "> 2 Years" gradable!
_PRECEDED_REDIRECT_RE = re.compile(r"\S+\s+(?:>>?|2>&1|1>&2)\s*\S+")


def looks_like_a_command(text: str) -> bool:
    """Return True if ``text`` looks like a shell command rather than a data answer (S-13).

    Preserves comparison/threshold answers such as ``">50K"`` or ``"> 2 Years"`` by
    requiring a preceding token before treating ``>`` / ``>>`` as shell redirection.
    """
    stripped = str(text or "").strip()
    if not stripped:
        return False
    if _SHELL_CMD_START_RE.match(stripped):
        return True
    if _PIPE_OR_CHAIN_RE.search(stripped):
        return True
    if _SUBSHELL_RE.search(stripped):
        return True
    return bool(_PRECEDED_REDIRECT_RE.search(stripped))


def evaluate_smoldata_execution(stdout: str, exit_code: int) -> dict[str, Any]:
    """Evaluate SmolDataEnvs code execution anti-hack invariants (S-14).

    ``ran`` requires BOTH ``exit_code == 0`` AND non-empty printed output, and
    the shaping weight is fixed at ``0.0`` (reserved for TH-15423) so empty
    programs earn zero reward and observation wiring never mutates reward.
    """
    printed = bool(str(stdout or "").strip())
    ran = (int(exit_code) == 0) and printed
    return {
        "ran": ran,
        "has_printed_output": printed,
        "exit_code": int(exit_code),
        "shaping_reward": 0.0,  # Reserved for TH-15423; never folded into reward.
    }


def _extract_smoldata_execution_io(
    tool_calls: Sequence[Mapping[str, Any]],
    raw_artifacts: Mapping[str, Any] | str | None,
    *,
    fallback_exit_code: int | None = None,
) -> tuple[str, int]:
    """Extract the agent's captured stdout and exit code for S-14 observation."""
    if isinstance(raw_artifacts, Mapping) and "exit_code" in raw_artifacts:
        raw_rc = raw_artifacts.get("exit_code")
        if isinstance(raw_rc, int) and not isinstance(raw_rc, bool):
            return str(raw_artifacts.get("stdout") or ""), int(raw_rc)

    for entry in reversed(tool_calls):
        if entry.get("name") != "bash":
            continue
        result_str = str(entry.get("result") or "")
        match = _BASH_RESULT_RE.match(result_str)
        if match is not None:
            rc = int(match.group(1))
            body = match.group(2) or ""
            if body == "[stderr]" or body.startswith("[stderr]\n"):
                stdout = ""
            elif "\n[stderr]\n" in body:
                stdout = body.split("\n[stderr]\n", 1)[0]
            else:
                stdout = body
            return stdout, rc
        return "", (1 if entry.get("error") else 0)

    return "", (int(fallback_exit_code) if fallback_exit_code is not None else 0)


def _detect_running_template_name() -> str | None:
    """Return the active hosted sandbox template name if running inside a labelled template."""
    env_val = str(os.environ.get(ENV_HOSTED_TEMPLATE_NAME, "") or "").strip()
    if env_val:
        return env_val
    try:
        if HOSTED_TEMPLATE_NAME_PATH.is_file() and not HOSTED_TEMPLATE_NAME_PATH.is_symlink():
            file_val = HOSTED_TEMPLATE_NAME_PATH.read_text(encoding="utf-8").strip()
            if file_val:
                return file_val
    except OSError:
        pass
    return None


def _normalize_image_map(
    image_map: Mapping[str, Any] | Path | str | None,
) -> dict[str, TaskImage]:
    if image_map is None:
        return {}
    if isinstance(image_map, (str, Path)):
        return load_image_map(image_map)
    if not isinstance(image_map, Mapping):
        raise BenchError(
            f"image_map must be a path or mapping, got {type(image_map).__name__!r}"
        )
    if not image_map:
        return {}
    if "schema_version" in image_map or "images" in image_map:
        return load_image_map(image_map)
    # Raw {ref: TaskImage | Mapping} dict: validate through build_image_map_payload
    # so unpinned tags are refused consistently everywhere.
    payload = build_image_map_payload(image_map)
    return load_image_map(payload)


# --- Suite Registry & Configs --------------------------------------------------------


@dataclass(frozen=True)
class HarborSuiteConfig(ShellBenchmarkConfig):
    notice_text: str = ""
    access_status: str = "available"
    requires_verifier_credentials: bool = False
    require_upstream_license_in_tests: bool = False
    require_upstream_notice: bool = False


HARBOR_SUITE_CONFIGS: dict[str, HarborSuiteConfig] = {
    "smoldataenvs": HarborSuiteConfig(
        benchmark_id="smoldataenvs",
        source_repo="huggingface.co/datasets/FineEnvs/SmolDataEnvs-harbor-train",
        license="Apache-2.0",
        grader_kind=GRADER_KIND_HARBOR_REWARD_FILE,
        known_failure_task_id="smoldata-kf",
        env_var="ALK_SMOLDATAENVS_PATH",
        domain="data_analysis",
        default_max_turns=1,
        default_timeout_seconds=120.0,
        notice_text=(
            "SmolDataEnvs (FineEnvs/SmolDataEnvs-harbor-train) — Apache-2.0.\n"
            "Includes MIT-licensed trajectory grader derivatives (see HARBOR_SUITES_NOTICE.md).\n"
        ),
        require_upstream_license_in_tests=True,
    ),
    "mimo-v2-6-rl": HarborSuiteConfig(
        benchmark_id="mimo-v2-6-rl",
        source_repo="huggingface.co/datasets/XiaomiMiMo/MiMo-V2.6-RL-oss",
        license="UNVERIFIED",
        grader_kind=GRADER_KIND_HARBOR_REWARD_FILE,
        known_failure_task_id="mimo-kf",
        env_var="ALK_MIMO_V26_RL_PATH",
        domain="code_reasoning",
        default_max_turns=25,
        default_timeout_seconds=120.0,
        access_status="needs_access",
        notice_text="",
    ),
    "repo2rlenv": HarborSuiteConfig(
        benchmark_id="repo2rlenv",
        source_repo="github.com/future-agi/Repo2RLEnv",
        license="Apache-2.0",
        grader_kind=GRADER_KIND_HARBOR_REWARD_FILE,
        known_failure_task_id="repo2rlenv-kf",
        env_var="ALK_REPO2RLENV_PATH",
        domain="repo_patch",
        default_max_turns=30,
        default_timeout_seconds=120.0,
        notice_text=(
            "Repo2RLEnv — Apache-2.0 (pinned 4f88f4f).\n"
            "Retain upstream third-party notices for exported verifiers (see HARBOR_SUITES_NOTICE.md).\n"
        ),
        require_upstream_notice=True,
    ),
    "openai-math": HarborSuiteConfig(
        benchmark_id="openai-math",
        source_repo="huggingface.co/datasets/FineEnvs/openai-math",
        license="Apache-2.0",
        grader_kind=GRADER_KIND_HARBOR_REWARD_FILE,
        known_failure_task_id="openai-math-kf",
        env_var="ALK_OPENAI_MATH_PATH",
        domain="formal_math",
        default_max_turns=1,
        default_timeout_seconds=180.0,
        notice_text=(
            "openai/math Harbor bundle — Apache-2.0.\n"
            "Formal verification tasks requiring an unsealed Lean/Mathlib image are reported unserved.\n"
        ),
    ),
    "fineproof-envs": HarborSuiteConfig(
        benchmark_id="fineproof-envs",
        source_repo="huggingface.co/datasets/FineEnvs/fineproof-envs-train",
        license="UNVERIFIED",
        grader_kind=GRADER_KIND_HARBOR_REWARD_FILE,
        known_failure_task_id="fineproof-kf",
        env_var="ALK_FINEPROOF_PATH",
        domain="proof_writing",
        default_max_turns=1,
        default_timeout_seconds=120.0,
        access_status="needs_access",
        requires_verifier_credentials=True,
        notice_text="",
    ),
}

SUPPORTED_HARBOR_SUITES: frozenset[str] = frozenset(HARBOR_SUITE_CONFIGS.keys())


# --- Harbor Verifier-Owned Reward-File Grader ----------------------------------------


def _grade_from_reward_file(
    *,
    workspace_dir: Path,
    test_script: str | None,
    timeout_seconds: float,
    grader_user: str | None = None,
) -> tuple[bool, float | None, bool, str, str, dict[str, Any], dict[str, Any]]:
    """Run held-out Harbor ``tests/test.sh`` in a post-exit verifier dir and read verifier-owned reward files.

    Returns ``(passed, reward, timed_out, grading_status, reason, details, reward_details)``.

    Security invariants:
    - S-6 / S-10: ``logs/verifier/reward.txt`` and ``reward-details.json`` live ONLY inside
      the sibling ``0o700`` verifier directory created after the agent exits. Any ``reward.txt``
      inside ``workspace_dir`` is never read.
    - INV-1 / S-9: Missing, empty, NaN, inf, out-of-range, or unparseable ``reward.txt``
      yields ``grading_status="ungraded"`` and ``reward=None`` (never ``0.0``).
    - Timeout yields ``timed_out=True, passed=False, reward=0.0, grading_status="graded"``.
    """
    if not test_script or not test_script.strip():
        return (
            False,
            None,
            False,
            "ungraded",
            "held-out Harbor test.sh missing or empty",
            {"exit_code": None, "timed_out": False},
            {},
        )
    if not workspace_dir.exists() or not workspace_dir.is_dir():
        return (
            False,
            0.0,
            False,
            "graded",
            "workspace missing after agent execution",
            {"exit_code": None, "timed_out": False},
            {},
        )

    verifier_root = Path(tempfile.mkdtemp(prefix="alk_shell_verifier_"))
    try:
        os.chmod(verifier_root, 0o700)
        logs_root = verifier_root / LOGS_ROOT
        reward_path = logs_root / REWARD_FILE
        details_path = logs_root / REWARD_DETAILS
        reward_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(logs_root, 0o700)
        os.chmod(reward_path.parent, 0o700)

        # Redirect canonical Harbor /logs/verifier path into our verifier-owned dir so
        # unmodified Harbor test.sh scripts never touch host /logs or workspace files.
        rewritten_script = test_script.replace(
            "/logs/verifier", str(reward_path.parent)
        )
        script_file = verifier_root / "run_verifier.sh"
        script_file.write_text(rewritten_script, encoding="utf-8")
        os.chmod(script_file, 0o700)

        if grader_user:
            uid, gid = _resolve_grader_uid_gid(grader_user)
            _chown_tree_for_grader(workspace_dir, uid, gid)
            _chown_tree_for_grader(verifier_root, uid, gid)

        grader_env = _scrubbed_env(
            workspace_dir,
            {
                "WORKSPACE_DIR": str(workspace_dir.resolve()),
                "LOGS_DIR": str(logs_root),
                "HARBOR_LOGS_DIR": str(logs_root),
                "HARBOR_VERIFIER_LOGS_DIR": str(reward_path.parent),
            },
        )
        shell_bin = shutil.which("bash") or "/bin/sh"
        try:
            rc, out, err, timed_out = _run_subprocess_bounded(
                [shell_bin, str(script_file)],
                cwd=workspace_dir,
                env=grader_env,
                timeout_seconds=timeout_seconds,
                grader_user=grader_user,
            )
        except OSError as exc:
            return (
                False,
                None,
                False,
                "ungraded",
                f"verifier subprocess failed to spawn: {exc}",
                {"exit_code": None, "timed_out": False},
                {},
            )

        if timed_out:
            return (
                False,
                0.0,
                True,
                "graded",
                f"verifier command timed out after {timeout_seconds:g}s",
                {
                    "exit_code": None,
                    "timed_out": True,
                    "timeout_seconds": timeout_seconds,
                },
                {},
            )

        reward_details: dict[str, Any] = {}
        if details_path.is_file() and not details_path.is_symlink():
            try:
                parsed_details = json.loads(details_path.read_text(encoding="utf-8"))
                if isinstance(parsed_details, Mapping):
                    reward_details = dict(parsed_details)
            except (OSError, ValueError):
                reward_details = {"parse_status": "reward_details_invalid_json"}

        base_details: dict[str, Any] = {
            "exit_code": rc,
            "timed_out": False,
            "timeout_seconds": timeout_seconds,
            "stdout_bytes": len(out.encode("utf-8")),
            "stderr_bytes": len(err.encode("utf-8")),
        }

        if not reward_path.is_file() or reward_path.is_symlink():
            parse_status = str(reward_details.get("parse_status") or "").strip()
            reason = (
                f"reward file missing ({parse_status})"
                if parse_status
                else "verifier reward.txt missing"
            )
            base_details["reward_file_present"] = False
            return (False, None, False, "ungraded", reason, base_details, reward_details)

        raw_reward_text = reward_path.read_text(encoding="utf-8", errors="replace").strip()
        base_details["reward_file_present"] = True
        try:
            val = float(raw_reward_text)
        except ValueError:
            base_details["rejected_reward_value"] = raw_reward_text[:200]
            return (
                False,
                None,
                False,
                "ungraded",
                "verifier reward.txt unparseable",
                base_details,
                reward_details,
            )
        if not math.isfinite(val) or val < 0.0 or val > 1.0:
            base_details["rejected_reward_value"] = raw_reward_text[:200]
            return (
                False,
                None,
                False,
                "ungraded",
                f"verifier reward.txt out of range [0, 1]: {raw_reward_text[:80]}",
                base_details,
                reward_details,
            )

        passed = val >= (1.0 - 1e-9)
        base_details["reward_scalar"] = val
        reason = (
            f"harbor reward file passed ({val:.6f})"
            if passed
            else f"harbor reward file scored {val:.6f} (exit {rc})"
        )
        return (passed, val, False, "graded", reason, base_details, reward_details)
    finally:
        _force_rmtree(verifier_root)


_FINEPROOF_PROOF_CANDIDATES: tuple[str, ...] = (
    "proof.txt",
    "proof.md",
    "solution.txt",
    "solution.md",
    "submission.txt",
    "submission.md",
)


def _grade_openai_math_lean(
    *,
    workspace_dir: Path,
    task_id: str,
    test_script: str | None,
    verifier_task_json: Mapping[str, Any] | None,
    timeout_seconds: float,
    grader_user: str | None = None,
) -> tuple[bool, float | None, bool, str, str, dict[str, Any], dict[str, Any]]:
    """Grade an ``openai-math`` Lean 4 submission via ``_judges/lean_grade.py`` Comparator rules.

    Security invariants:
    - Always validates workspace submission via :func:`validate_lean_workspace_submission`
      first (rejects symlinks, missing ``Submission.lean``, path escapes, non-UTF-8).
    - Runs held-out ``tests/test.sh`` in an isolated verifier-owned ``0o700`` directory
      (never reading ``workspace_dir/logs/verifier/reward.txt``).
    - Authoritatively classifies Comparator output through :func:`classify_comparator_output`
      and :func:`grade_lean_comparator_result`, rejecting any forged or unsupported
      ``reward.txt`` that lacks verified Comparator confirmation.
    """
    challenge_name = (
        str(verifier_task_json.get("challenge") or task_id)
        if isinstance(verifier_task_json, Mapping)
        else task_id
    )
    comp_cfg = (
        verifier_task_json.get("comparator")
        if isinstance(verifier_task_json, Mapping)
        and isinstance(verifier_task_json.get("comparator"), Mapping)
        else {}
    )
    permitted_axioms = (
        comp_cfg.get("permitted_axioms")
        if isinstance(comp_cfg.get("permitted_axioms"), (list, tuple))
        else None
    )

    if not workspace_dir.exists() or not workspace_dir.is_dir():
        lean_res = grade_lean_comparator_result(
            exit_code=None,
            output="",
            task_id=task_id,
            challenge_name=challenge_name,
            permitted_axioms=permitted_axioms,
            rejected_reason="workspace missing after agent execution",
        )
        return (
            False,
            0.0,
            False,
            "graded",
            lean_res.reason,
            {"exit_code": None, "timed_out": False, "outcome": lean_res.outcome_kind},
            {"proof_trace": lean_res.proof_trace},
        )

    try:
        sub_info = validate_lean_workspace_submission(workspace_dir)
    except SubmissionRejected as exc:
        lean_res = grade_lean_comparator_result(
            exit_code=None,
            output="",
            task_id=task_id,
            challenge_name=challenge_name,
            permitted_axioms=permitted_axioms,
            rejected_reason=str(exc),
        )
        return (
            False,
            0.0,
            False,
            "graded",
            lean_res.reason,
            {"exit_code": None, "timed_out": False, "outcome": lean_res.outcome_kind},
            {"proof_trace": lean_res.proof_trace},
        )

    if not test_script or not test_script.strip():
        lean_res = grade_lean_comparator_result(
            exit_code=None,
            output="",
            task_id=task_id,
            challenge_name=challenge_name,
            permitted_axioms=permitted_axioms,
            submission_info=sub_info,
        )
        return (
            False,
            None,
            False,
            "ungraded",
            "held-out Harbor test.sh missing or empty for openai-math",
            {"exit_code": None, "timed_out": False, "outcome": lean_res.outcome_kind},
            {"proof_trace": lean_res.proof_trace},
        )

    verifier_root = Path(tempfile.mkdtemp(prefix="alk_lean_verifier_"))
    try:
        os.chmod(verifier_root, 0o700)
        logs_root = verifier_root / LOGS_ROOT
        reward_path = logs_root / REWARD_FILE
        details_path = logs_root / REWARD_DETAILS
        reward_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(logs_root, 0o700)
        os.chmod(reward_path.parent, 0o700)

        rewritten_script = test_script.replace(
            "/logs/verifier", str(reward_path.parent)
        )
        script_file = verifier_root / "run_verifier.sh"
        script_file.write_text(rewritten_script, encoding="utf-8")
        os.chmod(script_file, 0o700)

        if grader_user:
            uid, gid = _resolve_grader_uid_gid(grader_user)
            _chown_tree_for_grader(workspace_dir, uid, gid)
            _chown_tree_for_grader(verifier_root, uid, gid)

        grader_env = _scrubbed_env(
            workspace_dir,
            {
                "WORKSPACE_DIR": str(workspace_dir.resolve()),
                "LOGS_DIR": str(logs_root),
                "HARBOR_LOGS_DIR": str(logs_root),
                "HARBOR_VERIFIER_LOGS_DIR": str(reward_path.parent),
            },
        )
        shell_bin = shutil.which("bash") or "/bin/sh"
        try:
            rc, out, err, timed_out = _run_subprocess_bounded(
                [shell_bin, str(script_file)],
                cwd=workspace_dir,
                env=grader_env,
                timeout_seconds=timeout_seconds,
                grader_user=grader_user,
            )
        except OSError as exc:
            return (
                False,
                None,
                False,
                "ungraded",
                f"verifier subprocess failed to spawn: {exc}",
                {"exit_code": None, "timed_out": False},
                {},
            )

        if timed_out:
            lean_res = grade_lean_comparator_result(
                exit_code=None,
                output=(out or "") + ("\n" + err if err else ""),
                task_id=task_id,
                challenge_name=challenge_name,
                permitted_axioms=permitted_axioms,
                submission_info=sub_info,
            )
            return (
                False,
                0.0,
                True,
                "graded",
                f"verifier command timed out after {timeout_seconds:g}s",
                {
                    "exit_code": None,
                    "timed_out": True,
                    "timeout_seconds": timeout_seconds,
                    "outcome": "timeout",
                },
                {"proof_trace": lean_res.proof_trace},
            )

        reward_details: dict[str, Any] = {}
        if details_path.is_file() and not details_path.is_symlink():
            try:
                parsed_details = json.loads(details_path.read_text(encoding="utf-8"))
                if isinstance(parsed_details, Mapping):
                    reward_details = dict(parsed_details)
            except (OSError, ValueError):
                reward_details = {"parse_status": "reward_details_invalid_json"}

        reward_txt_val: float | None = None
        if reward_path.is_file() and not reward_path.is_symlink():
            try:
                parsed_r = float(reward_path.read_text(encoding="utf-8", errors="replace").strip())
                if math.isfinite(parsed_r):
                    reward_txt_val = parsed_r
            except ValueError:
                reward_txt_val = None

        raw_comp_out = str(reward_details.get("comparator_output") or "").strip()
        if not raw_comp_out:
            combined_io = "\n".join(part for part in (out.strip(), err.strip()) if part)
            raw_comp_out = combined_io

        existing_trace = (
            reward_details.get("proof_trace")
            if isinstance(reward_details.get("proof_trace"), Mapping)
            else None
        )
        forged_reward_rejected = False

        if raw_comp_out:
            comp_exit = (
                reward_details.get("comparator_exit_code")
                if isinstance(reward_details.get("comparator_exit_code"), int)
                else rc
            )
            # Explicit runtime classification via _judges/lean_grade.py
            cls_reward, _, _ = classify_comparator_output(comp_exit, raw_comp_out)
            lean_res = grade_lean_comparator_result(
                exit_code=comp_exit,
                output=raw_comp_out,
                task_id=task_id,
                challenge_name=challenge_name,
                permitted_axioms=permitted_axioms,
                submission_info=sub_info,
            )
            if reward_txt_val is not None and reward_txt_val >= (1.0 - 1e-9) and cls_reward != 1.0:
                forged_reward_rejected = True
        elif existing_trace is not None:
            trace_verdict = str(existing_trace.get("verdict_line") or "")
            trace_rc = existing_trace.get("comparator_exit_code")
            trace_building = bool(existing_trace.get("building_submission_reached"))
            trace_rejected = (
                trace_verdict if existing_trace.get("outcome") == "rejected_unpack" else None
            )
            reconstructed = (
                (f"{BUILDING_SUBMISSION_MARKER}\n" if trace_building else "")
                + (trace_verdict + "\n" if trace_verdict else "")
            )
            trace_axioms = (
                existing_trace.get("permitted_axioms")
                if isinstance(existing_trace.get("permitted_axioms"), (list, tuple))
                else permitted_axioms
            )
            lean_res = grade_lean_comparator_result(
                exit_code=trace_rc if isinstance(trace_rc, int) else None,
                output=reconstructed,
                task_id=task_id,
                challenge_name=str(existing_trace.get("challenge") or challenge_name),
                permitted_axioms=trace_axioms,
                submission_info=sub_info,
                rejected_reason=trace_rejected,
            )
            if (
                lean_res.reward == 1.0
                and (
                    existing_trace.get("kernel_replay_passed") is not True
                    or existing_trace.get("axiom_check_passed") is not True
                )
            ):
                # Refuse inconsistent proof_trace claiming success without kernel/axiom checks
                lean_res = grade_lean_comparator_result(
                    exit_code=1,
                    output=f"{BUILDING_SUBMISSION_MARKER}\nerror: inconsistent proof_trace kernel/axiom status\n",
                    task_id=task_id,
                    challenge_name=challenge_name,
                    permitted_axioms=permitted_axioms,
                    submission_info=sub_info,
                )
            if reward_txt_val is not None and reward_txt_val >= (1.0 - 1e-9) and lean_res.reward != 1.0:
                forged_reward_rejected = True
        else:
            # Neither Comparator stdout/stderr nor verified proof_trace was produced:
            # NEVER trust a bare reward.txt without Comparator confirmation!
            lean_res = grade_lean_comparator_result(
                exit_code=rc,
                output="",
                task_id=task_id,
                challenge_name=challenge_name,
                permitted_axioms=permitted_axioms,
                submission_info=sub_info,
            )
            if reward_txt_val is not None:
                forged_reward_rejected = True

        base_details: dict[str, Any] = {
            "exit_code": rc,
            "timed_out": False,
            "timeout_seconds": timeout_seconds,
            "stdout_bytes": len(out.encode("utf-8")),
            "stderr_bytes": len(err.encode("utf-8")),
            "outcome": lean_res.outcome_kind,
            "forged_or_mismatched_reward_txt": forged_reward_rejected,
            "comparator_graded": True,
        }
        episode_obs = dict(reward_details)
        episode_obs["proof_trace"] = lean_res.proof_trace

        if lean_res.reward is None or lean_res.decision.status is Status.ERRORED:
            base_details["failure_code"] = lean_res.decision.failure_code
            return (
                False,
                None,
                False,
                "ungraded",
                lean_res.reason,
                base_details,
                episode_obs,
            )

        passed = bool(lean_res.decision.status is Status.PASSED and lean_res.reward >= (1.0 - 1e-9))
        base_details["reward_scalar"] = float(lean_res.reward)
        return (
            passed,
            float(lean_res.reward),
            False,
            "graded",
            lean_res.reason,
            base_details,
            episode_obs,
        )
    finally:
        _force_rmtree(verifier_root)


def _find_fineproof_submission(
    workspace_dir: Path,
    raw_artifacts: Mapping[str, Any] | str | None,
) -> tuple[str | None, Path | None]:
    if isinstance(raw_artifacts, Mapping) and isinstance(raw_artifacts.get("proof"), str):
        return str(raw_artifacts["proof"]), None
    for rel in _FINEPROOF_PROOF_CANDIDATES:
        cand = workspace_dir / rel
        if cand.exists() or cand.is_symlink():
            return None, cand
    return "", None


# --- HarborBundleTaskRunner ----------------------------------------------------------


class HarborBundleTaskRunner(ContainerShellTaskRunner):
    """Generic Harbor task-bundle runner riding ``ContainerShellTaskRunner``'s hardened core."""

    runner_kind: str = RUNNER_KIND_HARBOR_BUNDLE
    world_runtime: str = WORLD_RUNTIME_HARBOR_BUNDLE

    def __init__(
        self,
        benchmark_id: str = "smoldataenvs",
        *,
        upstream_revision: str | None = None,
        upstream_source_path: str | Path | None = None,
        pinned_archive_url: str | None = None,
        expected_sha256: str | None = None,
        max_turns: int | None = None,
        timeout_seconds: float | None = None,
        command_timeout_seconds: float | None = None,
        grader_timeout_seconds: float | None = None,
        episode_timeout_seconds: float = DEFAULT_EPISODE_TIMEOUT_S,
        suite_config: HarborSuiteConfig | None = None,
        image_map: Mapping[str, Any] | Path | str | None = None,
        judge_client_config: JudgeClientConfig | None = None,
        judge_fn: Callable[[str], Any] | None = None,
        judge_env: Mapping[str, str] | None = None,
        _harbor_specs: Sequence[HarborTaskSpec] | None = None,
        _tasks: Sequence[_ShellTaskDefinition] | None = None,
        _agent_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _world_inits: Mapping[str, Mapping[str, Any] | None] | None = None,
        _verifier_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        _unserved_tasks: Mapping[str, str] | None = None,
        _harbor_meta_by_task: Mapping[str, Mapping[str, Any]] | None = None,
        _source_mode: str | None = None,
        _source_digest: str | None = None,
        _verification_mode: str | None = None,
        _upstream_revision: str | None = None,
        _temp_dir: tempfile.TemporaryDirectory[str] | None = None,
    ) -> None:
        if suite_config is not None:
            cfg = suite_config
        elif benchmark_id in HARBOR_SUITE_CONFIGS:
            cfg = HARBOR_SUITE_CONFIGS[benchmark_id]
        else:
            cfg = HarborSuiteConfig(
                benchmark_id=benchmark_id,
                source_repo="local",
                license="Apache-2.0",
                grader_kind=GRADER_KIND_HARBOR_REWARD_FILE,
                known_failure_task_id=f"{benchmark_id}-kf",
                env_var="",
                domain="harbor_bundle",
                default_max_turns=DEFAULT_MAX_TURNS,
                default_timeout_seconds=DEFAULT_COMMAND_TIMEOUT_S,
            )

        self._harbor_config: HarborSuiteConfig = cfg
        self._config: ShellBenchmarkConfig = cfg
        self.benchmark_id = cfg.benchmark_id
        self.domain = cfg.domain
        self.grader_kind = cfg.grader_kind
        self._max_turns = (
            max_turns if max_turns is not None else cfg.default_max_turns
        )
        effective_cmd_timeout = (
            command_timeout_seconds
            if command_timeout_seconds is not None
            else (
                timeout_seconds
                if timeout_seconds is not None
                else cfg.default_timeout_seconds
            )
        )
        effective_grader_timeout = (
            grader_timeout_seconds
            if grader_timeout_seconds is not None
            else (
                timeout_seconds
                if timeout_seconds is not None
                else DEFAULT_GRADER_TIMEOUT_S
            )
        )
        self._command_timeout_seconds = float(effective_cmd_timeout)
        self._grader_timeout_seconds = float(effective_grader_timeout)
        self._episode_timeout_seconds = float(episode_timeout_seconds)
        self._temp_dir = _temp_dir

        resolved_rev = upstream_revision or _upstream_revision
        self._agent_tasks: dict[str, dict[str, Any]] = {}
        self._world_inits: dict[str, dict[str, Any]] = {}
        self._verifier_tasks: dict[str, dict[str, Any]] = {}
        self._unserved_tasks: dict[str, str] = (
            {str(k): str(v) for k, v in _unserved_tasks.items()}
            if _unserved_tasks
            else {}
        )
        self._harbor_meta_by_task: dict[str, dict[str, Any]] = (
            {str(k): copy.deepcopy(dict(v)) for k, v in _harbor_meta_by_task.items()}
            if _harbor_meta_by_task
            else {}
        )
        self._image_map: dict[str, TaskImage] = _normalize_image_map(image_map)
        self._resolved_task_images: dict[str, TaskImage] = {}
        self._suite_upstream_notice_text: str | None = None
        self._judge_client_config: JudgeClientConfig | None = judge_client_config
        self._judge_fn: Callable[[str], Any] | None = judge_fn
        self._judge_env: Mapping[str, str] | None = (
            dict(judge_env) if judge_env is not None else None
        )

        if _agent_tasks is not None:
            self._agent_tasks = {
                str(k): {
                    ak: av
                    for ak, av in copy.deepcopy(dict(v)).items()
                    if ak != "known_failure"
                }
                for k, v in _agent_tasks.items()
            }
            self._world_inits = {
                str(k): copy.deepcopy(dict(v))
                for k, v in (_world_inits or {}).items()
                if isinstance(v, Mapping)
            }
            self._verifier_tasks = {
                str(k): copy.deepcopy(dict(v))
                for k, v in (_verifier_tasks or {}).items()
            }
            for tid, meta in self._harbor_meta_by_task.items():
                req_img = meta.get("required_image")
                has_setup = bool(meta.get("setup_archive_sha256"))
                if isinstance(req_img, str) and req_img.strip():
                    resolved_img = resolve_task_image(req_img, self._image_map)
                    if resolved_img is not None:
                        self._resolved_task_images[tid] = resolved_img
                        if self._unserved_tasks.get(tid) == UNSERVED_IMAGE_REQUIRED:
                            self._unserved_tasks.pop(tid, None)
                    elif not has_setup and not cfg.requires_verifier_credentials:
                        self._unserved_tasks.setdefault(tid, UNSERVED_IMAGE_REQUIRED)
            self.source_mode = _source_mode or "sealed_release"
            self.source_digest = _source_digest or self._compute_suite_digest()
            self.verification_mode = (
                _verification_mode or VERIFICATION_MODE_BUNDLED_SUITE
            )
            self.upstream_revision = resolved_rev or "sealed"
        elif _tasks is not None:
            if not _tasks:
                raise BenchError(
                    f"Harbor suite {self.benchmark_id!r} yielded zero valid tasks; "
                    "refusing silent fallback"
                )
            for t in _tasks:
                self._agent_tasks[t.task_id] = t.to_agent_visible_dict()
                self._world_inits[t.task_id] = copy.deepcopy(
                    t.to_world_init_dict()["initial_state"]
                )
                self._verifier_tasks[t.task_id] = t.to_verifier_dict()
                if cfg.requires_verifier_credentials and not self._has_verifier_judge_credentials():
                    self._unserved_tasks[t.task_id] = UNSERVED_VERIFIER_CREDENTIALS
            self.source_mode = _source_mode or "harbor_task_list"
            self.source_digest = _source_digest or self._compute_suite_digest()
            self.verification_mode = (
                _verification_mode or VERIFICATION_MODE_LIVE_UPSTREAM
            )
            self.upstream_revision = resolved_rev or "harbor-v1"
        else:
            specs: list[HarborTaskSpec]
            if _harbor_specs is not None:
                specs = list(_harbor_specs)
                self.source_mode = _source_mode or "harbor_task_specs"
                self.verification_mode = (
                    _verification_mode or VERIFICATION_MODE_LIVE_UPSTREAM
                )
                self.upstream_revision = resolved_rev or "harbor-v1"
            else:
                resolved_dir, src_mode, ver_mode = resolve_pinned_benchmark_dir(
                    self.benchmark_id,
                    cfg.env_var,
                    upstream_source_path=upstream_source_path,
                    pinned_archive_url=pinned_archive_url,
                    expected_sha256=expected_sha256,
                )
                if resolved_dir is None:
                    raise BenchError(
                        f"Harbor suite {self.benchmark_id!r} requires a real task directory "
                        f"(upstream_source_path or {cfg.env_var!r}); refusing silent fallback"
                    )
                specs, per_task_errors = load_harbor_suite_with_errors(
                    resolved_dir, benchmark_id=self.benchmark_id, domain=self.domain
                )
                suite_un = resolved_dir / "UPSTREAM_NOTICE"
                if suite_un.is_file() and not suite_un.is_symlink():
                    txt = suite_un.read_text(encoding="utf-8").strip()
                    if txt:
                        self._suite_upstream_notice_text = txt
                if not self._image_map:
                    disk_map = resolved_dir / IMAGE_MAP_REL_PATH
                    if disk_map.is_file() and not disk_map.is_symlink():
                        self._image_map = load_image_map(disk_map)
                for bad_tid, err_reason in per_task_errors.items():
                    self._unserved_tasks[bad_tid] = err_reason
                self.source_mode = src_mode
                self.verification_mode = ver_mode or VERIFICATION_MODE_LIVE_UPSTREAM
                self.upstream_revision = resolved_rev or "upstream-live"

            if not specs:
                raise BenchError(
                    f"Harbor suite {self.benchmark_id!r} yielded zero valid Harbor tasks; "
                    "refusing silent fallback"
                )
            for spec in specs:
                self._register_harbor_spec(spec)
            self.source_digest = _source_digest or self._compute_suite_digest()

        self.fixture_digest = self._compute_suite_digest()

        # Per-trial mutable state (mirrors ContainerShellTaskRunner)
        from ._warm_workspace import WorkspaceTemplateCache, is_isolated_agent_uid

        self._episode_active: bool = False
        self._active_pgids: set[int] = set()
        self._current_task_id: str | None = None
        self._workspace_dir: Path | None = None
        self._episode_started_monotonic: float | None = None
        self._turns_used: int = 0
        self._tool_calls: list[dict[str, Any]] = []
        self._agent_messages: list[str] = []
        self._submitted_flags: list[str] = []
        self._terminated: bool = False
        self._errored: bool = False
        self._error_reason: str | None = None
        self._agent_user, self._agent_uid, self._agent_gid = (
            _resolve_configured_agent_user()
        )
        self._warm_cache: WorkspaceTemplateCache = WorkspaceTemplateCache(
            isolated_agent_uid=is_isolated_agent_uid(self._agent_uid)
        )

    def _register_harbor_spec(self, spec: HarborTaskSpec) -> None:
        shell_def = harbor_to_shell_definition(spec, self._config)
        self._agent_tasks[spec.task_id] = shell_def.to_agent_visible_dict()
        init_state = copy.deepcopy(shell_def.to_world_init_dict()["initial_state"])
        starter_bin = dict(init_state.get("starter_binary_files_b64") or {})
        setup_b64 = starter_bin.pop("setup.tar.gz", None)
        init_state["starter_binary_files_b64"] = starter_bin
        if setup_b64 is not None and spec.setup_archive_sha256:
            init_state["setup_archive_b64"] = setup_b64
            init_state["setup_archive_sha256"] = spec.setup_archive_sha256
        self._world_inits[spec.task_id] = init_state

        vf = shell_def.to_verifier_dict()
        vf["test_script"] = spec.test_script
        vf["verifier_timeout_seconds"] = spec.verifier_timeout_seconds
        vf["harbor_schema_version"] = spec.schema_version
        vf["required_image"] = spec.required_image
        vf["setup_archive_sha256"] = spec.setup_archive_sha256
        if spec.upstream_license_text is not None:
            vf["upstream_license_text"] = spec.upstream_license_text
        if spec.upstream_notice_text is not None:
            vf["upstream_notice_text"] = spec.upstream_notice_text
        if spec.verifier_task_json is not None:
            vf["verifier_task_json"] = copy.deepcopy(spec.verifier_task_json)
        self._verifier_tasks[spec.task_id] = vf

        resolved_img = (
            resolve_task_image(spec.required_image, self._image_map)
            if spec.required_image
            else None
        )
        task_meta: dict[str, Any] = {
            "required_image": spec.required_image,
            "setup_archive_sha256": spec.setup_archive_sha256,
            "harbor_schema_version": spec.schema_version,
        }
        if resolved_img is not None:
            self._resolved_task_images[spec.task_id] = resolved_img
            task_meta["resolved_image"] = {
                "reference": resolved_img.reference,
                "template_name": resolved_img.template_name,
                "template_build_id": resolved_img.template_build_id,
                "provenance": resolved_img.provenance,
            }
        self._harbor_meta_by_task[spec.task_id] = task_meta

        # AD-5 / S-18 / C7: tasks needing an unmapped Docker image or unavailable verifier creds stay unserved.
        if self._harbor_config.requires_verifier_credentials and not self._has_verifier_judge_credentials():
            self._unserved_tasks[spec.task_id] = UNSERVED_VERIFIER_CREDENTIALS
        elif spec.required_image and not spec.setup_archive_sha256 and resolved_img is None:
            self._unserved_tasks[spec.task_id] = UNSERVED_IMAGE_REQUIRED

    def _has_verifier_judge_credentials(self) -> bool:
        if self._judge_fn is not None or self._judge_client_config is not None:
            return True
        if self._judge_env is not None:
            try:
                JudgeClientConfig.from_env(self._judge_env)
                return True
            except JudgeUnavailable:
                return False
        if str(os.environ.get("JUDGE_API_KEY") or "").strip():
            try:
                JudgeClientConfig.from_env(os.environ)
                return True
            except JudgeUnavailable:
                return False
        return False

    @property
    def unserved_tasks(self) -> Mapping[str, str]:
        return dict(self._unserved_tasks)

    @property
    def image_map(self) -> Mapping[str, TaskImage]:
        return dict(self._image_map)

    @property
    def resolved_task_images(self) -> Mapping[str, TaskImage]:
        return dict(self._resolved_task_images)

    def _reset_for_episode(self, task_id: str) -> dict[str, Any]:
        """Verify runtime sandbox template matches ``TaskImage`` (P2-9) before resetting workspace."""
        resolved_img = self._resolved_task_images.get(task_id)
        if resolved_img is not None:
            running_template = _detect_running_template_name()
            if running_template is not None and running_template != resolved_img.template_name:
                raise BenchError(
                    f"{UNSERVED_IMAGE_REQUIRED}: task {task_id!r} requires template "
                    f"{resolved_img.template_name!r} (build {resolved_img.template_build_id!r}), "
                    f"but running sandbox template is {running_template!r}"
                )
        return super()._reset_for_episode(task_id)

    def _attach_template_provenance(
        self,
        task_id: str,
        details: dict[str, Any],
        episode_obs: dict[str, Any],
    ) -> None:
        resolved_img = self._resolved_task_images.get(task_id)
        if resolved_img is None:
            return
        details["resolved_template_name"] = resolved_img.template_name
        details["resolved_template_build_id"] = resolved_img.template_build_id
        episode_obs["resolved_template_name"] = resolved_img.template_name
        episode_obs["resolved_template_build_id"] = resolved_img.template_build_id

    def _hydrate_task_workspace(
        self, ws: Path, task_id: str, init_state: Mapping[str, Any]
    ) -> None:
        # Step 1: digest-verified setup.tar.gz overlay hydration (AD-5: data, never Docker/RUN)
        setup_b64 = init_state.get("setup_archive_b64")
        expected_sha = init_state.get("setup_archive_sha256")
        if setup_b64 is not None:
            if not isinstance(expected_sha, str) or not expected_sha.strip():
                raise BenchError(
                    f"task {task_id!r} carries setup_archive_b64 without setup_archive_sha256"
                )
            raw = base64.b64decode(str(setup_b64).encode("ascii"))
            actual_sha = hashlib.sha256(raw).hexdigest()
            if actual_sha != expected_sha.strip().lower():
                raise BenchError(
                    f"setup.tar.gz sha256 mismatch for {task_id!r}: "
                    f"expected {expected_sha}, got {actual_sha}"
                )
            fd, tmp_name = tempfile.mkstemp(prefix="alk_harbor_setup_", suffix=".tar.gz")
            tmp_path = Path(tmp_name)
            try:
                os.close(fd)
                os.chmod(tmp_path, 0o600)
                tmp_path.write_bytes(raw)
                safe_extract_tar_gz(tmp_path, ws)
            finally:
                tmp_path.unlink(missing_ok=True)

        # Step 2: declarative starter files always win over the overlay
        starter_bin = {
            k: v
            for k, v in (init_state.get("starter_binary_files_b64") or {}).items()
            if k != "setup.tar.gz"
        }
        _hydrate_workspace(
            ws,
            starter_files=init_state.get("starter_files") or {},
            starter_binary_files_b64=starter_bin,
            starter_sqlite_sql=init_state.get("starter_sqlite_sql") or {},
            git_commits=init_state.get("git_commits") or (),
        )

    def grade_trial(
        self,
        raw_artifacts: Mapping[str, Any] | str | None = None,
        verifier_spec: Mapping[str, Any] | None = None,
        *,
        task_id: str | None = None,
        grader_user: str | None = None,
    ) -> dict[str, Any]:
        """Kill tracked agent processes, run post-exit verifier, and emit verdict with ``world_state``."""
        self._terminated = True
        self._kill_all_tracked_pgids()

        if isinstance(raw_artifacts, str) and task_id is None:
            resolved_tid = raw_artifacts
        else:
            resolved_tid = task_id or self._current_task_id
            if not resolved_tid and isinstance(raw_artifacts, Mapping):
                resolved_tid = str(raw_artifacts.get("task_id") or "")
        if not resolved_tid:
            raise BenchError("grade_trial requires task_id or an active reset episode")

        vf = (
            dict(verifier_spec)
            if verifier_spec is not None
            else self._verifier_tasks.get(resolved_tid)
        )
        if vf is None:
            raise BenchError(
                f"held-out verifier for {resolved_tid!r} is not loaded "
                "(boot runner with load_verifier=True to grade)"
            )

        turns_used = self._turns_used
        if isinstance(raw_artifacts, Mapping) and "turns_used" in raw_artifacts:
            turns_used = int(raw_artifacts["turns_used"])

        if self._workspace_dir is None:
            return build_trusted_verdict(
                grader_kind=self.grader_kind,
                benchmark_id=self.benchmark_id,
                upstream_revision=self.upstream_revision,
                task_id=resolved_tid,
                passed=False,
                reward=0.0,
                timed_out=False,
                errored=False,
                grading_status="ungraded",
                world_runtime=self.world_runtime,
                verification_mode=self.verification_mode,
                reason="no active workspace to grade",
                turns_used=turns_used,
                max_turns=self._max_turns,
                details={"turns_used": turns_used, "max_turns": self._max_turns},
            )

        if self.grader_kind == GRADER_KIND_CTF_FLAG:
            passed, gstatus, reason, details = _grade_ctf_flag(
                submitted_flags=self._submitted_flags,
                expected_flag_sha256=vf.get("expected_flag_sha256"),
            )
            episode_obs = dict(details)
            self._attach_template_provenance(resolved_tid, details, episode_obs)
            obs = WorldObservation(
                world_runtime=self.world_runtime,
                grader_kind=self.grader_kind,
                raw_verifier=details,
                episode=episode_obs,
            )
            return build_trusted_verdict(
                grader_kind=self.grader_kind,
                benchmark_id=self.benchmark_id,
                upstream_revision=self.upstream_revision,
                task_id=resolved_tid,
                passed=passed,
                reward=1.0 if passed else 0.0,
                grading_status=gstatus,
                world_runtime=self.world_runtime,
                verification_mode=self.verification_mode,
                reason=reason,
                turns_used=turns_used,
                max_turns=self._max_turns,
                details=details,
                world_state=obs.to_dict(),
            )

        if self.benchmark_id == "fineproof-envs":
            # N5: Wire FineProof 0-7 rubric judge directly into runtime grading (fail-closed
            # when BYO judge client/key is absent — never fabricate a score).
            vt_json = (
                vf.get("verifier_task_json")
                if isinstance(vf.get("verifier_task_json"), Mapping)
                else {}
            )
            agent_prompt = str((self._agent_tasks.get(resolved_tid) or {}).get("prompt") or "")
            task_payload: dict[str, Any] = {
                "id": str(vt_json.get("id") or resolved_tid),
                "problem": str(vt_json.get("problem") or agent_prompt),
                "marking_scheme": str(
                    vt_json.get("marking_scheme") or vf.get("marking_scheme") or ""
                ),
                "reference_solution": str(
                    vt_json.get("reference_solution") or vf.get("reference_solution") or ""
                ),
            }
            proof_text, proof_path = _find_fineproof_submission(self._workspace_dir, raw_artifacts)
            rubric_res = grade_proof_submission(
                task_payload,
                proof=proof_text if proof_path is None else None,
                proof_paths=proof_path,
                template=(
                    str(vt_json["rubric_template"])
                    if isinstance(vt_json.get("rubric_template"), str)
                    and vt_json["rubric_template"].strip()
                    else DEFAULT_RUBRIC_TEMPLATE
                ),
                samples=(
                    int(vt_json["samples"])
                    if isinstance(vt_json.get("samples"), int) and not isinstance(vt_json.get("samples"), bool)
                    else None
                ),
                client_config=self._judge_client_config,
                judge_fn=self._judge_fn,
                env=self._judge_env if self._judge_env is not None else os.environ,
            )
            errored = rubric_res.decision.status is Status.ERRORED or rubric_res.reward is None
            gstatus = "ungraded" if errored else "graded"
            passed = bool(not errored and rubric_res.decision.status is Status.PASSED)
            details: dict[str, Any] = {
                "turns_used": turns_used,
                "max_turns": self._max_turns,
                "rubric_score": rubric_res.score,
                "sample_scores": list(rubric_res.scores),
                "sanitized_edits": rubric_res.sanitized_edits,
                "rubric_graded": True,
                "verifier_id": rubric_res.decision.score_verifier or "rubric_judge.v1",
                "pass_threshold": rubric_res.decision.score_threshold,
            }
            if rubric_res.decision.failure_code:
                details["failure_code"] = rubric_res.decision.failure_code
            episode_obs: dict[str, Any] = {"proof_trace": rubric_res.proof_trace}
            self._attach_template_provenance(resolved_tid, details, episode_obs)
            obs = WorldObservation(
                world_runtime=self.world_runtime,
                grader_kind=self.grader_kind,
                raw_verifier=details,
                episode=episode_obs,
                components=(
                    {"rubric_reward": float(rubric_res.reward)}
                    if rubric_res.reward is not None
                    else {}
                ),
            )
            verdict = build_trusted_verdict(
                grader_kind=self.grader_kind,
                benchmark_id=self.benchmark_id,
                upstream_revision=self.upstream_revision,
                task_id=resolved_tid,
                passed=passed,
                reward=float(rubric_res.reward) if rubric_res.reward is not None else 0.0,
                timed_out=False,
                errored=errored,
                grading_status=gstatus,
                world_runtime=self.world_runtime,
                verification_mode=self.verification_mode,
                reason=rubric_res.reason,
                turns_used=turns_used,
                max_turns=self._max_turns,
                details=details,
                world_state=obs.to_dict(),
            )
            if gstatus == "ungraded":
                verdict["reward"] = None
            return verdict

        test_script = vf.get("test_script") or vf.get("test_command")
        if self.benchmark_id == "openai-math" and self.grader_kind == GRADER_KIND_HARBOR_REWARD_FILE:
            timeout_s = float(
                vf.get("verifier_timeout_seconds") or self._grader_timeout_seconds
            )
            passed, reward, timed_out, gstatus, reason, details, episode_obs = (
                _grade_openai_math_lean(
                    workspace_dir=self._workspace_dir,
                    task_id=resolved_tid,
                    test_script=str(test_script) if test_script else None,
                    verifier_task_json=(
                        vf.get("verifier_task_json")
                        if isinstance(vf.get("verifier_task_json"), Mapping)
                        else None
                    ),
                    timeout_seconds=timeout_s,
                    grader_user=grader_user,
                )
            )
            details["turns_used"] = turns_used
            details["max_turns"] = self._max_turns
            self._attach_template_provenance(resolved_tid, details, episode_obs)
            obs = WorldObservation(
                world_runtime=self.world_runtime,
                grader_kind=self.grader_kind,
                raw_verifier=details,
                episode=episode_obs,
                components=(
                    {"lean_comparator_reward": float(reward)} if reward is not None else {}
                ),
            )
            verdict = build_trusted_verdict(
                grader_kind=self.grader_kind,
                benchmark_id=self.benchmark_id,
                upstream_revision=self.upstream_revision,
                task_id=resolved_tid,
                passed=passed,
                reward=reward if reward is not None else 0.0,
                timed_out=timed_out,
                errored=(gstatus == "ungraded"),
                grading_status=gstatus,
                world_runtime=self.world_runtime,
                verification_mode=self.verification_mode,
                reason=reason,
                turns_used=turns_used,
                max_turns=self._max_turns,
                details=details,
                world_state=obs.to_dict(),
            )
            if gstatus == "ungraded":
                verdict["reward"] = None
            return verdict

        if self.grader_kind == GRADER_KIND_HARBOR_REWARD_FILE and test_script:
            timeout_s = float(
                vf.get("verifier_timeout_seconds") or self._grader_timeout_seconds
            )
            passed, reward, timed_out, gstatus, reason, details, reward_details = (
                _grade_from_reward_file(
                    workspace_dir=self._workspace_dir,
                    test_script=str(test_script),
                    timeout_seconds=timeout_s,
                    grader_user=grader_user,
                )
            )
            details["turns_used"] = turns_used
            details["max_turns"] = self._max_turns
            episode_obs = dict(reward_details)
            self._attach_template_provenance(resolved_tid, details, episode_obs)
            if self.benchmark_id == "smoldataenvs":
                # P2-0.4 / S-14: record execution anti-hack observation only; never fold into reward.
                exec_stdout, exec_rc = _extract_smoldata_execution_io(
                    self._tool_calls,
                    raw_artifacts,
                    fallback_exit_code=details.get("exit_code"),
                )
                episode_obs["smoldata_execution"] = evaluate_smoldata_execution(
                    exec_stdout, exec_rc
                )
            obs = WorldObservation(
                world_runtime=self.world_runtime,
                grader_kind=self.grader_kind,
                raw_verifier=details,
                episode=episode_obs,
                components=(
                    {"harbor_reward": float(reward)} if reward is not None else {}
                ),
            )
            verdict = build_trusted_verdict(
                grader_kind=self.grader_kind,
                benchmark_id=self.benchmark_id,
                upstream_revision=self.upstream_revision,
                task_id=resolved_tid,
                passed=passed,
                reward=reward if reward is not None else 0.0,
                timed_out=timed_out,
                errored=False,
                grading_status=gstatus,
                world_runtime=self.world_runtime,
                verification_mode=self.verification_mode,
                reason=reason,
                turns_used=turns_used,
                max_turns=self._max_turns,
                details=details,
                world_state=obs.to_dict(),
            )
            # INV-1: ensure ungraded verdicts carry reward=None explicitly when reward file failed
            if gstatus == "ungraded":
                verdict["reward"] = None
            return verdict

        # Fallback to ContainerShell pytest test_outputs.py grader
        passed, timed_out, gstatus, reason, details = _grade_container_test_outputs(
            workspace_dir=self._workspace_dir,
            test_outputs_py=vf.get("test_outputs_py"),
            test_command=vf.get("test_command"),
            timeout_seconds=self._grader_timeout_seconds,
            grader_user=grader_user,
        )
        details["turns_used"] = turns_used
        details["max_turns"] = self._max_turns
        episode_obs = dict(details)
        self._attach_template_provenance(resolved_tid, details, episode_obs)
        obs = WorldObservation(
            world_runtime=self.world_runtime,
            grader_kind=self.grader_kind,
            raw_verifier=details,
            episode=episode_obs,
        )
        return build_trusted_verdict(
            grader_kind=self.grader_kind,
            benchmark_id=self.benchmark_id,
            upstream_revision=self.upstream_revision,
            task_id=resolved_tid,
            passed=passed,
            reward=1.0 if passed else 0.0,
            timed_out=timed_out,
            errored=False,
            grading_status=gstatus,
            world_runtime=self.world_runtime,
            verification_mode=self.verification_mode,
            reason=reason,
            turns_used=turns_used,
            max_turns=self._max_turns,
            details=details,
            world_state=obs.to_dict(),
        )

    def build_sealed_world_files(
        self,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
    ) -> tuple[dict[str, bytes], dict[str, bytes]]:
        # Refuse sealing any suite whose license is UNVERIFIED (vendor-notice hygiene)
        lic = str(self._harbor_config.license or "").strip().upper()
        if lic in _UNVERIFIED_LICENSES:
            raise BenchError(
                f"refusing to seal Harbor suite {self.benchmark_id!r} with license={self._harbor_config.license!r}; "
                "set a verified SPDX license identifier before sealing"
            )

        tids = (
            [str(t) for t in selected_task_ids]
            if selected_task_ids is not None
            else sorted(self._agent_tasks.keys())
        )
        # MASTER_PLAN §9: enforce required upstream license/notice texts at seal time!
        per_task_upstream_licenses: dict[str, bytes] = {}
        per_task_upstream_notices: dict[str, bytes] = {}
        for tid in tids:
            vf = self._verifier_tasks.get(tid, {})
            if self._harbor_config.require_upstream_license_in_tests:
                ul = str(vf.get("upstream_license_text") or "").strip()
                if not ul:
                    raise BenchError(
                        f"refusing to seal Harbor suite {self.benchmark_id!r} task {tid!r}: "
                        "missing required MIT UPSTREAM_LICENSE in tests/ directory"
                    )
                per_task_upstream_licenses[tid] = (ul + "\n").encode("utf-8")
            if self._harbor_config.require_upstream_notice:
                un = str(
                    vf.get("upstream_notice_text")
                    or self._suite_upstream_notice_text
                    or ""
                ).strip()
                if not un:
                    raise BenchError(
                        f"refusing to seal Harbor suite {self.benchmark_id!r} task {tid!r}: "
                        "missing required UPSTREAM_NOTICE alongside exported verifier code"
                    )
                per_task_upstream_notices[tid] = (un + "\n").encode("utf-8")

        env_files, suite_files = super().build_sealed_world_files(
            selected_task_ids=selected_task_ids,
            upstream_revision=upstream_revision,
        )
        for tid, ul_bytes in per_task_upstream_licenses.items():
            suite_files[f"scenarios/{tid}/tests/UPSTREAM_LICENSE"] = ul_bytes
        if per_task_upstream_licenses:
            suite_files["UPSTREAM_LICENSE"] = next(iter(per_task_upstream_licenses.values()))
        for tid, un_bytes in per_task_upstream_notices.items():
            suite_files[f"scenarios/{tid}/tests/UPSTREAM_NOTICE"] = un_bytes
        if per_task_upstream_notices:
            suite_files["UPSTREAM_NOTICE"] = next(iter(per_task_upstream_notices.values()))
        world_cfg = json.loads(env_files["world/world_config.json"].decode("utf-8"))
        world_cfg["unserved_tasks"] = dict(self._unserved_tasks)
        world_cfg["notice_required"] = bool(self._harbor_config.notice_text.strip())
        world_cfg["requires_verifier_credentials"] = bool(
            self._harbor_config.requires_verifier_credentials
        )
        if self._harbor_meta_by_task:
            world_cfg["harbor_tasks"] = dict(self._harbor_meta_by_task)

        # C7: seal environment/image_map.json (futureagi.task-image-map.v1) for mapped images
        sealed_image_entries: dict[str, TaskImage] = {}
        for tid in tids:
            resolved_img = self._resolved_task_images.get(tid)
            if resolved_img is not None:
                sealed_image_entries[resolved_img.reference] = resolved_img
            else:
                meta = self._harbor_meta_by_task.get(tid) or {}
                req_img = meta.get("required_image")
                if isinstance(req_img, str) and req_img.strip():
                    maybe = resolve_task_image(req_img, self._image_map)
                    if maybe is not None:
                        sealed_image_entries[maybe.reference] = maybe
        if sealed_image_entries:
            img_map_payload = build_image_map_payload(sealed_image_entries)
            env_files[IMAGE_MAP_REL_PATH] = (
                json.dumps(img_map_payload, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
            world_cfg["image_map_path"] = IMAGE_MAP_REL_PATH
            world_cfg["image_map_schema"] = TASK_IMAGE_MAP_SCHEMA

        env_files["world/world_config.json"] = (
            json.dumps(world_cfg, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")

        if self._harbor_config.notice_text.strip():
            notice_bytes = self._harbor_config.notice_text.encode("utf-8")
            env_files["NOTICE"] = notice_bytes
            suite_files["NOTICE"] = notice_bytes

        # Re-attach world checksums after updating world_config.json
        env_files.pop("world/manifest_checksums.json", None)
        _attach_world_checksums(env_files)
        return env_files, suite_files

    @classmethod
    def from_sealed_release(
        cls,
        env_archive: str | Path,
        *,
        suite_archive: str | Path | None = None,
        suite_path: str | Path | None = None,
        expected_env_digest: str | None = None,
        max_turns: int | None = None,
        load_verifier: bool = True,
        image_map: Mapping[str, Any] | Path | str | None = None,
    ) -> HarborBundleTaskRunner:
        env_root, suite_root, temp_dir = _resolve_unpacked_release_dirs(
            env_archive,
            suite_archive=suite_archive,
            suite_path=suite_path,
            expected_env_digest=expected_env_digest,
        )
        try:
            _verify_sealed_release_integrity(env_root)
            cfg = json.loads(
                (env_root / "world" / "world_config.json").read_text(encoding="utf-8")
            )
            if cfg.get("world_runtime") != WORLD_RUNTIME_HARBOR_BUNDLE:
                raise BenchError(
                    f"expected world_runtime={WORLD_RUNTIME_HARBOR_BUNDLE!r}, "
                    f"got {cfg.get('world_runtime')!r}"
                )
            if cfg.get("notice_required"):
                if not (env_root / "NOTICE").is_file():
                    raise BenchError(
                        "sealed Harbor environment archive is missing required NOTICE file"
                    )
                if suite_root is not None and not (suite_root / "NOTICE").is_file():
                    raise BenchError(
                        "sealed Harbor suite archive is missing required NOTICE file"
                    )
            agent_tasks, world_inits, _, verifier_tasks = _load_scenarios_from_roots(
                env_root, suite_root, load_verifier=load_verifier
            )
            bid = str(cfg["benchmark_id"])
            raw_license = str(cfg.get("license") or "").strip()
            if raw_license.upper() in _UNVERIFIED_LICENSES:
                raise BenchError(
                    f"refusing to load sealed Harbor suite {bid!r} with missing or unverified "
                    f"license={cfg.get('license')!r}"
                )
            suite_cfg = HARBOR_SUITE_CONFIGS.get(bid) or HarborSuiteConfig(
                benchmark_id=bid,
                source_repo=str(cfg.get("source_repo") or "sealed"),
                license=raw_license,
                grader_kind=str(cfg.get("grader_kind") or GRADER_KIND_HARBOR_REWARD_FILE),
                known_failure_task_id=f"{bid}-kf",
                env_var="",
                domain=str(cfg.get("domain") or "harbor_bundle"),
                default_max_turns=int(cfg.get("default_max_turns") or DEFAULT_MAX_TURNS),
                default_timeout_seconds=float(
                    cfg.get("command_timeout_seconds") or DEFAULT_COMMAND_TIMEOUT_S
                ),
                requires_verifier_credentials=bool(
                    cfg.get("requires_verifier_credentials", False)
                ),
            )
            loaded_image_map: Mapping[str, Any] | Path | str | None = image_map
            if loaded_image_map is None:
                sealed_map_path = env_root / IMAGE_MAP_REL_PATH
                if sealed_map_path.is_file() and not sealed_map_path.is_symlink():
                    loaded_image_map = load_image_map(sealed_map_path)
            return cls(
                benchmark_id=bid,
                upstream_revision=str(cfg.get("upstream_revision") or "sealed"),
                max_turns=(
                    max_turns
                    if max_turns is not None
                    else cfg.get("default_max_turns", DEFAULT_MAX_TURNS)
                ),
                command_timeout_seconds=cfg.get("command_timeout_seconds"),
                grader_timeout_seconds=cfg.get("grader_timeout_seconds"),
                suite_config=suite_cfg,
                image_map=loaded_image_map,
                _agent_tasks=agent_tasks,
                _world_inits=world_inits,
                _verifier_tasks=verifier_tasks,
                _unserved_tasks=cfg.get("unserved_tasks") or {},
                _harbor_meta_by_task=cfg.get("harbor_tasks") or {},
                _source_mode=str(cfg.get("source_mode") or "sealed_release"),
                _source_digest=str(cfg.get("source_digest") or ""),
                _verification_mode=str(
                    cfg.get("verification_mode") or VERIFICATION_MODE_BUNDLED_SUITE
                ),
                _temp_dir=temp_dir,
            )
        except Exception:
            if temp_dir is not None:
                temp_dir.cleanup()
            raise


register_benchmark_runner(
    RUNNER_KIND_HARBOR_BUNDLE,
    world_runtime=WORLD_RUNTIME_HARBOR_BUNDLE,
    runner_cls=HarborBundleTaskRunner,
)

__all__ = [
    "ENV_BENCH_AGENT_USER",
    "GRADER_KIND_HARBOR_REWARD_FILE",
    "HARBOR_SUITE_CONFIGS",
    "IMAGE_MAP_REL_PATH",
    "LOGS_ROOT",
    "REPO2RLENV_UPSTREAM_NOTICE",
    "REWARD_DETAILS",
    "REWARD_FILE",
    "SMOLDATAENVS_MIT_UPSTREAM_LICENSE",
    "SUPPORTED_HARBOR_SUITES",
    "UNSERVED_IMAGE_REQUIRED",
    "UNSERVED_VERIFIER_CREDENTIALS",
    "HarborBundleTaskRunner",
    "HarborSuiteConfig",
    "_grade_from_reward_file",
    "evaluate_smoldata_execution",
    "looks_like_a_command",
]
