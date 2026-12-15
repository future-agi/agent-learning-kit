"""Tests for install_ladder.promote() and _NODE_INSTALLS recognition."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fi.alk.harness.bundle_author_v2 import (
    BundleAuthorError,
    EnvironmentPlanV2,
    _NODE_INSTALLS,
    _NPM_INSTALL,
    _NPM_INSTALL_PINNED_UNLOCKED,
    _NPM_INSTALL_UNPINNED,
    _PNPM_INSTALL,
    _YARN1_INSTALL,
    _YARN_BERRY_INSTALL,
    _is_node_install_process,
    _node_install_step_info,
    _uv_sync_build_command,
)
from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
from fi.alk.harness.install_ladder import TIERS, TierId, promote


def _plan(process: SourceProcess) -> EnvironmentPlanV2:
    return EnvironmentPlanV2(
        packaging="hosted_process",
        control_service=process.name,
        processes=(process,),
        capabilities={},
        readiness=(),
    )


def _node_proc(
    install_cmd: list[str], *, post_install: list[list[str]] | None = None
) -> SourceProcess:
    return SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=[
            ["python3", "-I", "-c", "print('node probe')"],
            list(install_cmd),
            *(post_install or []),
        ],
        run_command=["node", "dist/index.js"],
    )


def test_promote_no_file_leaves_plan_unchanged(tmp_path: Path) -> None:
    proc = _node_proc(_NPM_INSTALL, post_install=[["./node_modules/.bin/tsc", "-b"]])
    plan = _plan(proc)
    promoted = promote(plan, tmp_path)
    assert promoted is plan
    assert promoted.processes[0].build_commands == proc.build_commands


@pytest.mark.parametrize(
    ("tier_id", "tier0_cmd", "expected_lockfile"),
    [
        (TierId.NPM_UNLOCKED, _NPM_INSTALL, "package.json"),
        (TierId.NPM_UNLOCKED, _NPM_INSTALL_UNPINNED, "package.json"),
        (TierId.NPM_UNLOCKED_LEGACY_PEERS, _NPM_INSTALL, "package.json"),
        (TierId.NPM_UNLOCKED_LEGACY_PEERS, _NPM_INSTALL_UNPINNED, "package.json"),
        (TierId.PNPM_UNFROZEN, _PNPM_INSTALL, "pnpm-lock.yaml"),
        (TierId.YARN1_UNFROZEN, _YARN1_INSTALL, "yarn.lock"),
        (TierId.YARN_BERRY_MUTABLE, _YARN_BERRY_INSTALL, "yarn.lock"),
    ],
)
def test_promote_node_tiers_keeps_probe_and_post_install_and_matches_node_installs(
    tmp_path: Path,
    tier_id: TierId,
    tier0_cmd: list[str],
    expected_lockfile: str,
) -> None:
    probe = ["python3", "-I", "-c", "print('node probe')"]
    workspace_compile = ["./node_modules/.bin/tsc", "-b"]
    proc = _node_proc(tier0_cmd, post_install=[workspace_compile])
    plan = _plan(proc)

    tiers_file = tmp_path / "generic-harness" / TIERS
    tiers_file.parent.mkdir(parents=True, exist_ok=True)
    tiers_file.write_text(
        json.dumps(
            {
                "agent": {
                    "tier": tier_id.value,
                    "failed_step": list(tier0_cmd),
                }
            }
        ),
        encoding="utf-8",
    )

    promoted = promote(plan, tmp_path)
    promoted_proc = promoted.processes[0]
    assert isinstance(promoted_proc, SourceProcess)

    # Probe step (index 0) and post-install step (index -1) stay intact.
    assert promoted_proc.build_commands[0] == probe
    assert promoted_proc.build_commands[-1] == workspace_compile
    promoted_install = tuple(promoted_proc.build_commands[1])
    assert promoted_install != tuple(tier0_cmd)

    # Promoted argv is recognised by _NODE_INSTALLS, _node_install_step_info, and _is_node_install_process.
    assert _NODE_INSTALLS.get(promoted_install) == expected_lockfile
    assert _node_install_step_info(promoted_proc) == (expected_lockfile, ".")
    assert _is_node_install_process(promoted_proc) is True


def test_promote_python_uv_pip_and_py_next_version_keep_post_install(
    tmp_path: Path,
) -> None:
    uv_step = [
        "uv",
        "sync",
        "--no-cache",
        "--python",
        "python3.12",
        "--no-dev",
        "--extra",
        "livekit",
    ]
    livekit_dl = [
        "uv",
        "run",
        "--no-sync",
        "python",
        "-m",
        "livekit.agents",
        "download-files",
    ]
    proc = SourceProcess(
        name="voice",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=[uv_step, livekit_dl],
        run_command=["uv", "run", "--no-sync", "python", "agent.py"],
    )
    tiers_file = tmp_path / "generic-harness" / TIERS
    tiers_file.parent.mkdir(parents=True, exist_ok=True)
    tiers_file.write_text(
        json.dumps(
            {
                "voice": {
                    "tier": TierId.UV_PIP_PROJECT.value,
                    "failed_step": uv_step,
                }
            }
        ),
        encoding="utf-8",
    )

    promoted = promote(_plan(proc), tmp_path)
    cmds = promoted.processes[0].build_commands
    assert cmds == [
        [
            "uv",
            "--no-config",
            "venv",
            "--allow-existing",
            "--python",
            "python3.12",
            ".venv",
        ],
        [
            "uv",
            "--no-config",
            "pip",
            "install",
            "--no-cache",
            "--python",
            ".venv/bin/python",
            ".[livekit]",
        ],
        livekit_dl,
    ]

    # Requirements.txt PY_NEXT_VERSION replaces both old venv step and pip step, keeping post-install.
    req_proc = SourceProcess(
        name="req",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=[
            ["python3.12", "-m", "venv", ".venv"],
            [
                ".venv/bin/python",
                "-m",
                "pip",
                "install",
                "--requirement",
                "requirements.txt",
            ],
            ["uv", "pip", "check", "--python", ".venv/bin/python"],
        ],
        run_command=[".venv/bin/python", "agent.py"],
    )
    tiers_file.write_text(
        json.dumps(
            {
                "req": {
                    "tier": TierId.PY_NEXT_VERSION.value,
                    "failed_step": [
                        ".venv/bin/python",
                        "-m",
                        "pip",
                        "install",
                        "--requirement",
                        "requirements.txt",
                    ],
                    "python": "python3.11",
                }
            }
        ),
        encoding="utf-8",
    )
    promoted_req = promote(_plan(req_proc), tmp_path)
    assert promoted_req.processes[0].build_commands == [
        ["python3.11", "-m", "venv", ".venv"],
        [
            ".venv/bin/python",
            "-m",
            "pip",
            "install",
            "--requirement",
            "requirements.txt",
        ],
        ["uv", "pip", "check", "--python", ".venv/bin/python"],
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {"agent": {"tier": "bogus_tier", "failed_step": list(_NPM_INSTALL)}},
        {"unknown_proc": {"tier": "bogus_tier", "failed_step": list(_NPM_INSTALL)}},
        {
            "agent": {
                "tier": "py_next_version",
                "failed_step": list(_NPM_INSTALL),
                "python": "python3.9",
            }
        },
        {"agent": {"tier": "npm_unlocked", "failed_step": []}},
        {"agent": "not_a_dict"},
        ["not", "a", "dict"],
    ],
)
def test_promote_refuses_unknown_tier_or_malformed_entry(
    tmp_path: Path, payload: object
) -> None:
    proc = _node_proc(_NPM_INSTALL)
    tiers_file = tmp_path / "generic-harness" / TIERS
    tiers_file.parent.mkdir(parents=True, exist_ok=True)
    tiers_file.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(BundleAuthorError, match="install_tier_invalid"):
        promote(_plan(proc), tmp_path)


def test_promote_skips_stale_absent_process_and_mismatched_failed_step_with_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """P1-13 regression: well-formed stale entries whose process disappeared or whose
    failed_step changed (e.g. after an ALK-2 override) log a warning and are skipped
    instead of breaking later compiles."""
    proc = _node_proc(_NPM_INSTALL)
    plan = _plan(proc)
    tiers_file = tmp_path / "generic-harness" / TIERS
    tiers_file.parent.mkdir(parents=True, exist_ok=True)

    # (a) Absent source process -> skipped with warning, plan unchanged.
    tiers_file.write_text(
        json.dumps(
            {
                "removed_worker": {
                    "tier": TierId.NPM_UNLOCKED.value,
                    "failed_step": list(_NPM_INSTALL),
                }
            }
        ),
        encoding="utf-8",
    )
    caplog.clear()
    with caplog.at_level("WARNING"):
        promoted = promote(plan, tmp_path)
    assert promoted is plan
    assert "skipping stale tier entry for absent source process" in caplog.text

    # (b) failed_step no longer present after ALK-2 override -> skipped with warning, plan unchanged.
    overridden_plan = _plan(_node_proc(_NPM_INSTALL_PINNED_UNLOCKED))
    tiers_file.write_text(
        json.dumps(
            {
                "agent": {
                    "tier": TierId.NPM_UNLOCKED.value,
                    "failed_step": list(_NPM_INSTALL),
                }
            }
        ),
        encoding="utf-8",
    )
    caplog.clear()
    with caplog.at_level("WARNING"):
        promoted_override = promote(overridden_plan, tmp_path)
    assert promoted_override is overridden_plan
    assert "recorded failed_step no longer matches tier-0 plan" in caplog.text


def test_promote_replaces_entire_venv_slice_on_later_pip_step_and_keeps_uv_retry_wrapper(
    tmp_path: Path,
) -> None:
    venv_step = ["python3.12", "-m", "venv", ".venv"]
    req_step = [
        ".venv/bin/python",
        "-m",
        "pip",
        "install",
        "--requirement",
        "requirements.txt",
    ]
    editable_step = [".venv/bin/python", "-m", "pip", "install", "-e", "."]
    post_step = ["uv", "pip", "check", "--python", ".venv/bin/python"]
    proc = SourceProcess(
        name="app",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=[venv_step, req_step, editable_step, post_step],
        run_command=[".venv/bin/python", "agent.py"],
    )
    tiers_file = tmp_path / "generic-harness" / TIERS
    tiers_file.parent.mkdir(parents=True, exist_ok=True)
    tiers_file.write_text(
        json.dumps(
            {
                "app": {
                    "tier": TierId.PY_NEXT_VERSION.value,
                    "failed_step": editable_step,
                    "python": "python3.13",
                }
            }
        ),
        encoding="utf-8",
    )

    promoted = promote(_plan(proc), tmp_path)
    assert promoted.processes[0].build_commands == [
        ["python3.13", "-m", "venv", ".venv"],
        req_step,
        editable_step,
        post_step,
    ]

    # Locked _uv_sync_retry_command preserves wrapper on promote
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    locked_t0 = _uv_sync_build_command(repo, "python3.12")
    uv_proc = SourceProcess(
        name="uvapp",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=[locked_t0, post_step],
        run_command=["uv", "run", "--no-sync", "python", "agent.py"],
    )
    tiers_file.write_text(
        json.dumps(
            {
                "uvapp": {
                    "tier": TierId.PY_NEXT_VERSION.value,
                    "failed_step": locked_t0,
                    "python": "python3.11",
                }
            }
        ),
        encoding="utf-8",
    )
    promoted_uv = promote(_plan(uv_proc), tmp_path)
    assert promoted_uv.processes[0].build_commands == [
        _uv_sync_build_command(repo, "python3.11"),
        post_step,
    ]


def test_promote_poetry_export_respects_install_root_flag(tmp_path: Path) -> None:
    uv_step = ["uv", "sync", "--no-cache", "--python", "python3.12", "--no-dev"]
    proc = SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=[uv_step],
        run_command=["uv", "run", "--no-sync", "python", "agent.py"],
    )
    tiers_file = tmp_path / "generic-harness" / TIERS
    tiers_file.parent.mkdir(parents=True, exist_ok=True)

    # Flat app repo: install_root=False omits the final --no-deps . step.
    tiers_file.write_text(
        json.dumps(
            {
                "agent": {
                    "tier": TierId.POETRY_EXPORT.value,
                    "failed_step": uv_step,
                    "install_root": False,
                }
            }
        ),
        encoding="utf-8",
    )
    promoted_app = promote(_plan(proc), tmp_path)
    app_cmds = promoted_app.processes[0].build_commands
    assert len(app_cmds) == 3
    assert all(cmd[-1] != "." for cmd in app_cmds)

    # Package repo: install_root=True (default) includes --no-deps .
    tiers_file.write_text(
        json.dumps(
            {
                "agent": {
                    "tier": TierId.POETRY_EXPORT.value,
                    "failed_step": uv_step,
                    "install_root": True,
                }
            }
        ),
        encoding="utf-8",
    )
    promoted_pkg = promote(_plan(proc), tmp_path)
    pkg_cmds = promoted_pkg.processes[0].build_commands
    assert len(pkg_cmds) == 4
    assert pkg_cmds[-1][-1] == "."

    # Non-boolean install_root is refused.
    tiers_file.write_text(
        json.dumps(
            {
                "agent": {
                    "tier": TierId.POETRY_EXPORT.value,
                    "failed_step": uv_step,
                    "install_root": "no",
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(BundleAuthorError, match="install_tier_invalid"):
        promote(_plan(proc), tmp_path)
