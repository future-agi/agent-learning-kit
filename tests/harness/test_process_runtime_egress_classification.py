"""Unit tests for classifying package-install egress/network refusals as ENVIRONMENT."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
from fi.alk.harness.process_runtime import (
    FailureDomain,
    ProcessRuntimeError,
    build_process_tree,
)


def _completed(
    cmd: list[str], *, returncode: int = 1, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=cmd, returncode=returncode, stdout=stdout, stderr=stderr
    )


def _run_build(
    tmp_path: Path, step: list[str], *, stderr: str = "", stdout: str = ""
) -> ProcessRuntimeError:
    source = tmp_path / "src"
    source.mkdir(exist_ok=True)
    proc = SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=[step],
        run_command=["node", "index.js"],
    )

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _completed(cmd, returncode=1, stdout=stdout, stderr=stderr)

    with pytest.raises(ProcessRuntimeError) as exc_info:
        build_process_tree(
            proc,
            source_root=source,
            build_root=tmp_path / "build",
            run=_fake_run,
            build_step_network_retries=0,
            ladder=None,
        )
    return exc_info.value


@pytest.mark.parametrize(
    ("step", "stderr"),
    [
        (
            ["corepack", "npm", "ci"],
            "npm error code ENOTFOUND\nnpm error syscall getaddrinfo\nnpm error errno ENOTFOUND\nnpm error request to https://registry.npmjs.org/express failed, reason: getaddrinfo ENOTFOUND registry.npmjs.org\n",
        ),
        (
            ["npm", "install"],
            "npm ERR! code ECONNREFUSED\nnpm ERR! errno ECONNREFUSED\nconnect ECONNREFUSED 104.16.0.35:443\n",
        ),
        (
            ["pnpm", "install", "--frozen-lockfile"],
            "ERR_PNPM_FETCH_FAIL  GET https://registry.npmjs.org/zod: getaddrinfo EAI_AGAIN registry.npmjs.org\n",
        ),
        (
            [".venv/bin/python", "-m", "pip", "install", "-r", "requirements.txt"],
            "WARNING: Retrying after connection broken by 'NewConnectionError': [Errno -3] Temporary failure in name resolution\n",
        ),
        (
            ["uv", "sync", "--no-cache"],
            "error: Failed to fetch: `https://pypi.org/simple/httpx/`\n  Caused by: client error (Connect): tunnel connection failed: 403 Forbidden (egress blocked)\n",
        ),
    ],
)
def test_package_install_egress_or_network_refusal_classified_as_environment(
    tmp_path: Path, step: list[str], stderr: str
) -> None:
    """Package-install DNS/connect/proxy/egress refusals classify as FailureDomain.ENVIRONMENT."""
    err = _run_build(tmp_path, step, stderr=stderr)
    assert err.code == "build_failed"
    assert err.domain is FailureDomain.ENVIRONMENT
    assert "network/egress" in str(err).lower()


@pytest.mark.parametrize(
    ("step", "stderr"),
    [
        (
            ["npm", "ci"],
            "npm error code EUSAGE\nnpm error `npm ci` can only install packages when your package.json and package-lock.json are in sync.\n",
        ),
        (
            ["npm", "install"],
            "npm error code E404\nnpm error 404 Not Found - GET https://registry.npmjs.org/nonexistent-pkg-xyz - Not found\n",
        ),
        (
            ["uv", "sync", "--no-cache"],
            "error: Failed to parse `pyproject.toml`\n  Caused by: TOML parse error at line 3\n",
        ),
        (
            ["npx", "tsc", "--noEmit"],
            "error TS2322: Type 'string' is not assignable to type 'number' (ECONNREFUSED in comment)\n",
        ),
    ],
)
def test_agent_lockfile_syntax_and_non_install_errors_stay_agent_domain(
    tmp_path: Path, step: list[str], stderr: str
) -> None:
    """Lockfile mismatches, 404 packages, syntax errors, and non-install steps stay FailureDomain.AGENT."""
    err = _run_build(tmp_path, step, stderr=stderr)
    assert err.code == "build_failed"
    assert err.domain is FailureDomain.AGENT
