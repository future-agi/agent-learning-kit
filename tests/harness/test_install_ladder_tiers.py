"""Tests for install_ladder.tiers_for trigger matching, overrides, and Python selection."""

from __future__ import annotations

from pathlib import Path

import pytest

from fi.alk.harness.bundle_author_v2 import (
    _NPM_INSTALL,
    _NPM_INSTALL_PINNED_UNLOCKED,
    _NPM_INSTALL_UNLOCKED,
    _NPM_INSTALL_UNPINNED,
    _PNPM_INSTALL,
    _YARN1_INSTALL,
    _YARN_BERRY_INSTALL,
    _uv_sync_build_command,
)
from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
from fi.alk.harness.install_ladder import (
    TRIGGERS,
    TierId,
    tiers_for,
    validate,
)


def _proc(build_commands: list[list[str]]) -> SourceProcess:
    return SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=build_commands,
        run_command=["python3", "agent.py"],
    )


@pytest.mark.parametrize(
    ("tier_id", "failed_step", "sample_evidence"),
    [
        (
            TierId.NPM_UNLOCKED,
            _NPM_INSTALL,
            "npm error `npm ci` can only install packages when your package.json and package-lock.json are in sync.\nnpm error code EUSAGE",
        ),
        (
            TierId.NPM_UNLOCKED_LEGACY_PEERS,
            _NPM_INSTALL,
            "npm error code ERESOLVE\nnpm error ERESOLVE unable to resolve dependency tree",
        ),
        (
            TierId.PNPM_UNFROZEN,
            _PNPM_INSTALL,
            "ERR_PNPM_OUTDATED_LOCKFILE Cannot install with frozen-lockfile",
        ),
        (
            TierId.YARN1_UNFROZEN,
            _YARN1_INSTALL,
            "error Your lockfile needs to be updated, but yarn was run with `--frozen-lockfile`.",
        ),
        (
            TierId.YARN_BERRY_MUTABLE,
            _YARN_BERRY_INSTALL,
            "YN0028: The lockfile would have been modified by this install, which is explicitly forbidden.",
        ),
        (
            TierId.UV_PIP_PROJECT,
            ["uv", "sync", "--no-cache", "--python", "python3.12", "--no-dev"],
            "error: No `project` table found in: `pyproject.toml`",
        ),
        (
            TierId.PY_NEXT_VERSION,
            ["uv", "sync", "--no-cache", "--python", "python3.12", "--no-dev"],
            "ERROR: No matching distribution found for foo==1.0",
        ),
    ],
)
def test_each_trigger_maps_to_its_tier_and_nothing_else(
    tmp_path: Path,
    tier_id: TierId,
    failed_step: list[str],
    sample_evidence: str,
) -> None:
    # Restrict requires-python for PY_NEXT_VERSION so we test exact 1-to-1 tier mapping.
    if tier_id is TierId.PY_NEXT_VERSION:
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "demo"\nrequires-python = ">=3.12,<3.14"\n',
            encoding="utf-8",
        )
    proc = _proc([failed_step])
    tiers = tiers_for(failed_step, sample_evidence, tmp_path, proc)
    assert [t.id for t in tiers] == [tier_id]
    for tier in tiers:
        validate(tier)

    # Verify the sample matches ONLY its own TRIGGERS entry.
    matched = [tid for tid, pat in TRIGGERS.items() if pat.search(sample_evidence)]
    assert matched == [tier_id]


def test_unmatched_evidence_yields_nothing(tmp_path: Path) -> None:
    proc = _proc([_NPM_INSTALL])
    assert (
        tiers_for(
            _NPM_INSTALL,
            "SyntaxError: unexpected token in user code",
            tmp_path,
            proc,
        )
        == []
    )
    assert tiers_for(_NPM_INSTALL, "", tmp_path, proc) == []


def test_cross_family_triggers_yield_nothing(tmp_path: Path) -> None:
    uv_step = ["uv", "sync", "--no-cache", "--python", "python3.12", "--no-dev"]
    assert (
        tiers_for(uv_step, "npm error code ERESOLVE", tmp_path, _proc([uv_step])) == []
    )
    assert (
        tiers_for(
            _NPM_INSTALL,
            "No matching distribution found for wheel",
            tmp_path,
            _proc([_NPM_INSTALL]),
        )
        == []
    )


def test_py_next_version_respects_requires_python(tmp_path: Path) -> None:
    uv_step = ["uv", "sync", "--no-cache", "--python", "python3.12", "--no-dev"]
    proc = _proc([uv_step])
    evidence = "error: Because demo has no wheels with a matching Python ABI tag"

    # Only 3.11 and 3.12 allowed -> next must be python3.11 only.
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11,<3.13"\n',
        encoding="utf-8",
    )
    tiers = tiers_for(uv_step, evidence, tmp_path, proc)
    assert [t.id for t in tiers] == [TierId.PY_NEXT_VERSION]
    assert tiers[0].reset == (".venv",)
    assert tiers[0].commands == (
        (
            "uv",
            "--no-config",
            "sync",
            "--no-cache",
            "--python",
            "python3.11",
            "--no-dev",
        ),
    )

    # Pin exclusively to 3.12 -> no next version allowed.
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = "==3.12.*"\n',
        encoding="utf-8",
    )
    assert tiers_for(uv_step, evidence, tmp_path, proc) == []

    # Allow 3.11..3.14 -> follows _NATIVE_PYTHONS order excluding current 3.12: 3.13, 3.11, 3.14.
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    tiers = tiers_for(uv_step, evidence, tmp_path, proc)
    assert [t.commands[0][5] for t in tiers] == [
        "python3.13",
        "python3.11",
        "python3.14",
    ]


def test_use_committed_disables_all_node_tiers(tmp_path: Path) -> None:
    node_cases = [
        (_NPM_INSTALL, "npm error code EUSAGE\nnpm error code ERESOLVE"),
        (_NPM_INSTALL_UNPINNED, "npm error code EUSAGE"),
        (_NPM_INSTALL_UNLOCKED, "npm error code ERESOLVE"),
        (_PNPM_INSTALL, "ERR_PNPM_OUTDATED_LOCKFILE"),
        (_YARN1_INSTALL, "Your lockfile needs to be updated"),
        (_YARN_BERRY_INSTALL, "YN0028: The lockfile would have been modified"),
    ]
    for step, evidence in node_cases:
        assert (
            tiers_for(
                step,
                evidence,
                tmp_path,
                _proc([step]),
                build_overrides={"node_lockfile": "use_committed"},
            )
            == []
        )

    # Python tiers remain unaffected by node_lockfile=use_committed.
    uv_step = ["uv", "sync", "--no-cache", "--python", "python3.12", "--no-dev"]
    py_tiers = tiers_for(
        uv_step,
        "No `project` table found",
        tmp_path,
        _proc([uv_step]),
        build_overrides={"node_lockfile": "use_committed"},
    )
    assert [t.id for t in py_tiers] == [TierId.UV_PIP_PROJECT]


def test_ignore_and_resolve_skips_npm_unlocked_but_keeps_legacy_peers(
    tmp_path: Path,
) -> None:
    proc = _proc([_NPM_INSTALL])
    assert (
        tiers_for(
            _NPM_INSTALL,
            "npm error code EUSAGE",
            tmp_path,
            proc,
            build_overrides={"node_lockfile": "ignore_and_resolve"},
        )
        == []
    )
    tiers = tiers_for(
        _NPM_INSTALL_PINNED_UNLOCKED,
        "npm error code ERESOLVE",
        tmp_path,
        _proc([_NPM_INSTALL_PINNED_UNLOCKED]),
        build_overrides={"node_lockfile": "ignore_and_resolve"},
    )
    assert [t.id for t in tiers] == [TierId.NPM_UNLOCKED_LEGACY_PEERS]
    assert tiers[0].commands == ((*_NPM_INSTALL_PINNED_UNLOCKED, "--legacy-peer-deps"),)


def test_poetry_export_offered_only_after_uv_pip_project_when_poetry_lock_exists(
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
        "voice",
    ]
    proc = _proc([uv_step])
    evidence = "error: `project.name` is missing"

    # Without poetry.lock -> UV_PIP_PROJECT only (with extras preserved).
    tiers_no_lock = tiers_for(uv_step, evidence, tmp_path, proc)
    assert [t.id for t in tiers_no_lock] == [TierId.UV_PIP_PROJECT]
    assert tiers_no_lock[0].commands[1][-1] == ".[voice]"

    # With poetry.lock -> UV_PIP_PROJECT first, POETRY_EXPORT second.
    (tmp_path / "poetry.lock").write_text("# poetry lock\n", encoding="utf-8")
    tiers_with_lock = tiers_for(uv_step, evidence, tmp_path, proc)
    assert [t.id for t in tiers_with_lock] == [
        TierId.UV_PIP_PROJECT,
        TierId.POETRY_EXPORT,
    ]
    for tier in tiers_with_lock:
        validate(tier)

    # With poetry.lock but unrelated evidence -> neither offered.
    assert (
        tiers_for(uv_step, "No matching distribution found for x", tmp_path, proc) != []
    )
    py_only = tiers_for(uv_step, "No matching distribution found for x", tmp_path, proc)
    assert all(t.id is TierId.PY_NEXT_VERSION for t in py_only)
    assert TierId.POETRY_EXPORT not in [t.id for t in py_only]


def test_py_next_version_replays_all_steps_from_venv_through_failed_pip_step(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.12,<3.14"\n',
        encoding="utf-8",
    )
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
    proc = _proc([venv_step, req_step, editable_step])

    tiers = tiers_for(
        editable_step,
        "ERROR: Package requires a different Python: 3.12 not in >=3.13",
        tmp_path,
        proc,
    )
    assert [t.id for t in tiers] == [TierId.PY_NEXT_VERSION]
    assert tiers[0].reset == (".venv",)
    assert tiers[0].commands == (
        ("python3.13", "-m", "venv", ".venv"),
        tuple(req_step),
        tuple(editable_step),
    )


def test_py_next_version_preserves_uv_sync_retry_wrappers(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11,<3.13"\n[build-system]\nrequires = ["hatchling"]\n',
        encoding="utf-8",
    )
    # Unlocked _uv_sync_retry_command
    unlocked_t0 = _uv_sync_build_command(
        tmp_path, "python3.12", extra_arguments=["--extra", "api"]
    )
    tiers_unlocked = tiers_for(
        unlocked_t0,
        "ERROR: No matching distribution found for demo",
        tmp_path,
        _proc([unlocked_t0]),
    )
    assert [t.id for t in tiers_unlocked] == [TierId.PY_NEXT_VERSION]
    expected_unlocked = tuple(
        _uv_sync_build_command(
            tmp_path, "python3.11", extra_arguments=["--extra", "api"]
        )
    )
    assert tiers_unlocked[0].commands == (expected_unlocked,)

    # Locked _uv_sync_retry_command
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    locked_t0 = _uv_sync_build_command(
        tmp_path, "python3.12", extra_arguments=["--extra", "api"]
    )
    tiers_locked = tiers_for(
        locked_t0,
        "ERROR: No matching distribution found for demo",
        tmp_path,
        _proc([locked_t0]),
    )
    assert [t.id for t in tiers_locked] == [TierId.PY_NEXT_VERSION]
    expected_locked = tuple(
        _uv_sync_build_command(
            tmp_path, "python3.11", extra_arguments=["--extra", "api"]
        )
    )
    assert tiers_locked[0].commands == (expected_locked,)
