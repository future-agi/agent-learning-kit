"""Tests for build_process_tree install ladder execution, reset, retries, and budget."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness.bundle_author_v2 import (
    _NPM_INSTALL,
    _NPM_INSTALL_PINNED_UNLOCKED,
)
from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
from fi.alk.harness.install_ladder import Ladder, Tier, TierId
from fi.alk.harness.process_runtime import ProcessRuntimeError, build_process_tree


def _completed(
    args: list[str], *, returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=args, returncode=returncode, stdout=stdout, stderr=stderr
    )


def _node_process(*, post_install: list[list[str]] | None = None) -> SourceProcess:
    return SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=[
            ["python3", "-I", "-c", "print('node probe')"],
            list(_NPM_INSTALL),
            *(post_install or []),
        ],
        run_command=["node", "index.js"],
    )


def _fake_user_resolver(username: str) -> SimpleNamespace:
    return SimpleNamespace(
        pw_name=username,
        pw_uid=2001,
        pw_gid=2001,
        pw_dir="/nonexistent",
    )


def test_tier0_succeeds_and_ladder_is_never_consulted(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "index.js").write_text("console.log('ok')\n", encoding="utf-8")

    class _BoomLadder:
        def next(self, *_args: Any, **_kwargs: Any):
            pytest.fail("ladder.next must not be called when tier 0 succeeds")

        def record(self, *_args: Any, **_kwargs: Any) -> None:
            pytest.fail("ladder.record must not be called when tier 0 succeeds")

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess:
        calls.append(list(cmd))
        return _completed(cmd, returncode=0)

    build_process_tree(
        _node_process(post_install=[["node", "--version"]]),
        source_root=source,
        build_root=tmp_path / "build",
        run=fake_run,
        ladder=_BoomLadder(),
    )

    assert calls == [
        ["python3", "-I", "-c", "print('node probe')"],
        list(_NPM_INSTALL),
        ["node", "--version"],
    ]


def test_tier1_succeeds_records_winner_resets_as_process_user_and_runs_post_install(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "index.js").write_text("console.log('ok')\n", encoding="utf-8")

    recorded: list[tuple[str, Tier, tuple[str, ...]]] = []
    ladder = Ladder(
        record=lambda proc_name, tier, failed: recorded.append(
            (proc_name, tier, tuple(failed))
        )
    )

    calls: list[tuple[list[str], int | None, int | None]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        calls.append((list(cmd), kwargs.get("user"), kwargs.get("group")))
        if list(cmd) == list(_NPM_INSTALL):
            return _completed(
                cmd,
                returncode=1,
                stderr="npm error `npm ci` can only install packages when your package.json and package-lock.json are in sync.\nnpm error code EUSAGE",
            )
        return _completed(cmd, returncode=0)

    build_process_tree(
        _node_process(post_install=[["./node_modules/.bin/tsc", "-b"]]),
        source_root=source,
        build_root=tmp_path / "build",
        run=fake_run,
        user_resolver=_fake_user_resolver,
        chown=lambda *_a, **_kw: None,
        ladder=ladder,
    )

    assert [cmd for cmd, _, _ in calls] == [
        ["python3", "-I", "-c", "print('node probe')"],
        list(_NPM_INSTALL),
        ["rm", "-rf", "--one-file-system", "node_modules"],
        list(_NPM_INSTALL_PINNED_UNLOCKED),
        ["./node_modules/.bin/tsc", "-b"],
    ]
    # Reset and tier command both run as the declared process user (uid=2001, gid=2001).
    reset_call = calls[2]
    assert reset_call == (
        ["rm", "-rf", "--one-file-system", "node_modules"],
        2001,
        2001,
    )
    tier_call = calls[3]
    assert tier_call == (list(_NPM_INSTALL_PINNED_UNLOCKED), 2001, 2001)

    assert len(recorded) == 1
    proc_name, winning_tier, failed_step = recorded[0]
    assert proc_name == "agent"
    assert winning_tier.id is TierId.NPM_UNLOCKED
    assert failed_step == tuple(_NPM_INSTALL)


def test_timeout_on_tier0_raises_without_consulting_ladder(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "index.js").write_text("console.log('ok')\n", encoding="utf-8")

    class _BoomLadder:
        def next(self, *_args: Any, **_kwargs: Any):
            pytest.fail("timeout must never consult the install ladder")

        def record(self, *_args: Any, **_kwargs: Any) -> None:
            pytest.fail("timeout must never record a tier")

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess:
        if list(cmd) == list(_NPM_INSTALL):
            raise subprocess.TimeoutExpired(
                cmd=cmd,
                timeout=30.0,
                output="",
                stderr="npm error code EUSAGE",
            )
        return _completed(cmd, returncode=0)

    with pytest.raises(ProcessRuntimeError, match="exceeded the 30.0s timeout"):
        build_process_tree(
            _node_process(),
            source_root=source,
            build_root=tmp_path / "build",
            run=fake_run,
            build_step_timeout_seconds=30.0,
            ladder=_BoomLadder(),
        )


def test_transient_network_failure_uses_existing_retry_not_ladder(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "index.js").write_text("console.log('ok')\n", encoding="utf-8")

    class _BoomLadder:
        def next(self, *_args: Any, **_kwargs: Any):
            pytest.fail("transient network failure must never consult the ladder")

        def record(self, *_args: Any, **_kwargs: Any) -> None:
            pytest.fail("transient network failure must never record a tier")

    attempts = [0]
    sleeps: list[float] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess:
        if list(cmd) == list(_NPM_INSTALL):
            attempts[0] += 1
            if attempts[0] == 1:
                return _completed(
                    cmd,
                    returncode=1,
                    stderr="npm error connection reset (EUSAGE)",
                )
        return _completed(cmd, returncode=0)

    build_process_tree(
        _node_process(),
        source_root=source,
        build_root=tmp_path / "build",
        run=fake_run,
        build_step_network_retries=2,
        sleep=sleeps.append,
        ladder=_BoomLadder(),
    )
    assert attempts[0] == 2
    assert sleeps == [1.0]

    # Even when retries are exhausted, a transient network error never enters the ladder.
    def always_network_fail(
        cmd: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess:
        if list(cmd) == list(_NPM_INSTALL):
            return _completed(
                cmd,
                returncode=1,
                stderr="npm error TLS handshake timeout; code EUSAGE",
            )
        return _completed(cmd, returncode=0)

    with pytest.raises(ProcessRuntimeError, match="build step exited 1"):
        build_process_tree(
            _node_process(),
            source_root=source,
            build_root=tmp_path / "build",
            run=always_network_fail,
            build_step_network_retries=1,
            sleep=lambda _d: None,
            ladder=_BoomLadder(),
        )


def test_budget_stops_further_tiers(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "poetry.lock").write_text("# lock\n", encoding="utf-8")
    uv_step = ["uv", "sync", "--no-cache", "--python", "python3.12", "--no-dev"]
    proc = SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=[uv_step],
        run_command=["uv", "run", "--no-sync", "python", "agent.py"],
    )

    now = [100.0]
    recorded: list[Any] = []
    ladder = Ladder(
        record=lambda *a: recorded.append(a),
        budget_s=10.0,
        clock=lambda: now[0],
    )

    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess:
        seen_cmds.append(list(cmd))
        if list(cmd) == uv_step:
            return _completed(
                cmd, returncode=1, stderr="error: No `project` table found"
            )
        # First tier (UV_PIP_PROJECT) consumes 15s -> budget exhausted before POETRY_EXPORT.
        if cmd[:4] == ["uv", "--no-config", "pip", "install"]:
            now[0] += 15.0
            return _completed(cmd, returncode=1, stderr="pep517 backend error")
        return _completed(cmd, returncode=0)

    with pytest.raises(ProcessRuntimeError, match="No `project` table found"):
        build_process_tree(
            proc,
            source_root=source,
            build_root=tmp_path / "build",
            run=fake_run,
            secret_values={},
            ladder=ladder,
        )

    assert recorded == []
    # UV_PIP_PROJECT ran, but POETRY_EXPORT (`uvx`) never started because budget ran out.
    assert any(cmd[:4] == ["uv", "--no-config", "pip", "install"] for cmd in seen_cmds)
    assert not any(cmd and cmd[0] == "uvx" for cmd in seen_cmds)


def test_ladder_none_produces_byte_identical_exception_text(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "index.js").write_text("console.log('ok')\n", encoding="utf-8")

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess:
        if list(cmd) == list(_NPM_INSTALL):
            return _completed(
                cmd,
                returncode=1,
                stderr="npm error `npm ci` can only install packages when your package.json and package-lock.json are in sync.\nnpm error code EUSAGE",
            )
        return _completed(cmd, returncode=0)

    with pytest.raises(ProcessRuntimeError) as exc_default:
        build_process_tree(
            _node_process(),
            source_root=source,
            build_root=tmp_path / "build-default",
            run=fake_run,
        )

    with pytest.raises(ProcessRuntimeError) as exc_none:
        build_process_tree(
            _node_process(),
            source_root=source,
            build_root=tmp_path / "build-none",
            run=fake_run,
            ladder=None,
        )

    assert str(exc_default.value) == str(exc_none.value)
    assert exc_default.value.stage == exc_none.value.stage == "build"
    assert exc_default.value.code == exc_none.value.code == "build_failed"
    assert exc_default.value.reason == exc_none.value.reason


def test_budget_caps_command_timeout_and_stops_mid_tier(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    uv_step = ["uv", "sync", "--no-cache", "--python", "python3.12", "--no-dev"]
    proc = SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=[uv_step],
        run_command=["uv", "run", "--no-sync", "python", "agent.py"],
    )

    now = [500.0]
    ladder = Ladder(record=lambda *_a: None, budget_s=12.0, clock=lambda: now[0])
    observed_timeouts: list[tuple[list[str], float]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        observed_timeouts.append((list(cmd), kwargs["timeout"]))
        if list(cmd) == uv_step:
            return _completed(
                cmd, returncode=1, stderr="error: No `project` table found"
            )
        if cmd[:2] == ["rm", "-rf"]:
            now[0] += 2.0
            return _completed(cmd, returncode=0)
        if cmd[:3] == ["uv", "--no-config", "venv"]:
            # Exhaust remaining 10s budget during the first command of UV_PIP_PROJECT.
            now[0] += 10.0
            return _completed(cmd, returncode=0)
        pytest.fail(f"command {cmd!r} must not start after budget is exhausted")

    with pytest.raises(ProcessRuntimeError, match="build step exited 1"):
        build_process_tree(
            proc,
            source_root=source,
            build_root=tmp_path / "build",
            run=fake_run,
            build_step_timeout_seconds=600.0,
            secret_values={},
            ladder=ladder,
        )

    # Reset got min(600, 12) = 12s; uv venv got min(600, 10) = 10s; uv pip install never ran!
    assert observed_timeouts == [
        (uv_step, 600.0),
        (["rm", "-rf", "--one-file-system", ".venv"], 12.0),
        (
            [
                "uv",
                "--no-config",
                "venv",
                "--allow-existing",
                "--python",
                "python3.12",
                ".venv",
            ],
            10.0,
        ),
    ]


def test_silent_empty_venv_uv_sync_on_poetry1_triggers_uv_pip_and_poetry_export_fallback(
    tmp_path: Path,
) -> None:
    """Live E2B V-5b regression: when uv 0.13+ exits 0 with an empty .venv on a Poetry 1.x
    pyproject.toml, ladder=None stays untouched while an armed ladder runs UV_PIP_PROJECT
    and falls back to POETRY_EXPORT."""
    poetry_toml = (
        '[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n'
        '[tool.poetry.dependencies]\npython = "^3.12"\nuvicorn = "^0.30"\n'
        '[build-system]\nrequires = ["poetry-core"]\n'
        'build-backend = "poetry.core.masonry.api"\n'
    )
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text(poetry_toml, encoding="utf-8")
    (source / "poetry.lock").write_text("# poetry lock\n", encoding="utf-8")

    uv_step = ["uv", "sync", "--no-cache", "--python", "python3.12", "--no-dev"]
    proc = SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=[uv_step],
        run_command=["uv", "run", "--no-sync", "python", "agent.py"],
    )

    # 1. With ladder=None, uv sync exiting 0 returns immediately (100% monotonic).
    no_ladder_calls: list[list[str]] = []

    def ok_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess:
        no_ladder_calls.append(list(cmd))
        return _completed(cmd, returncode=0)

    build_process_tree(
        proc,
        source_root=source,
        build_root=tmp_path / "build-no-ladder",
        run=ok_run,
        ladder=None,
    )
    assert no_ladder_calls == [uv_step]

    # 2. With ladder armed and UV_PIP_PROJECT succeeding -> records UV_PIP_PROJECT.
    rec_uv_pip: list[tuple[str, TierId, tuple[str, ...]]] = []
    uv_pip_calls: list[list[str]] = []

    def uv_pip_ok(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess:
        uv_pip_calls.append(list(cmd))
        return _completed(cmd, returncode=0)

    build_process_tree(
        proc,
        source_root=source,
        build_root=tmp_path / "build-uv-pip",
        run=uv_pip_ok,
        ladder=Ladder(
            record=lambda name, tier, failed: rec_uv_pip.append(
                (name, tier.id, tuple(failed))
            )
        ),
    )
    assert uv_pip_calls == [
        uv_step,
        ["rm", "-rf", "--one-file-system", ".venv"],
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
            ".",
        ],
    ]
    assert rec_uv_pip == [("agent", TierId.UV_PIP_PROJECT, tuple(uv_step))]

    # 3. Flat Poetry "app" repo (no demo/ package folder): UV_PIP_PROJECT fails AND
    #    --no-deps . would also fail -> POETRY_EXPORT omits --no-deps . and succeeds!
    rec_poetry: list[tuple[str, Tier, tuple[str, ...]]] = []
    poetry_calls: list[list[str]] = []

    def poetry_fallback_run(
        cmd: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess:
        poetry_calls.append(list(cmd))
        if cmd[:4] == ["uv", "--no-config", "pip", "install"] and cmd[-1] == ".":
            return _completed(
                cmd, returncode=1, stderr="No file/folder found for package demo"
            )
        return _completed(cmd, returncode=0)

    build_process_tree(
        proc,
        source_root=source,
        build_root=tmp_path / "build-poetry-export",
        run=poetry_fallback_run,
        ladder=Ladder(
            record=lambda name, tier, failed: rec_poetry.append(
                (name, tier, tuple(failed))
            )
        ),
    )
    assert any(
        cmd[:2] == ["uvx", "--no-config"] and "poetry" in cmd for cmd in poetry_calls
    )
    assert len(rec_poetry) == 1
    assert rec_poetry[0][1].id is TierId.POETRY_EXPORT
    assert all(cmd[-1] != "." for cmd in rec_poetry[0][1].commands)

    # 3b. Installable Poetry package repo (demo/ exists) -> POETRY_EXPORT includes --no-deps .
    pkg_source = tmp_path / "pkg-source"
    pkg_source.mkdir()
    (pkg_source / "pyproject.toml").write_text(poetry_toml, encoding="utf-8")
    (pkg_source / "poetry.lock").write_text("# poetry lock\n", encoding="utf-8")
    (pkg_source / "demo").mkdir()
    (pkg_source / "demo" / "__init__.py").write_text("", encoding="utf-8")
    rec_pkg_poetry: list[tuple[str, Tier, tuple[str, ...]]] = []

    def pkg_poetry_fallback_run(
        cmd: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess:
        if cmd == [
            "uv",
            "--no-config",
            "pip",
            "install",
            "--no-cache",
            "--python",
            ".venv/bin/python",
            ".",
        ]:
            return _completed(cmd, returncode=1, stderr="pep517 resolution error")
        return _completed(cmd, returncode=0)

    build_process_tree(
        proc,
        source_root=pkg_source,
        build_root=tmp_path / "build-pkg-poetry-export",
        run=pkg_poetry_fallback_run,
        ladder=Ladder(
            record=lambda name, tier, failed: rec_pkg_poetry.append(
                (name, tier, tuple(failed))
            )
        ),
    )
    assert len(rec_pkg_poetry) == 1
    assert rec_pkg_poetry[0][1].id is TierId.POETRY_EXPORT
    assert rec_pkg_poetry[0][1].commands[-1] == (
        "uv",
        "--no-config",
        "pip",
        "install",
        "--no-cache",
        "--no-deps",
        "--python",
        ".venv/bin/python",
        ".",
    )

    # 4. Normal PEP 621 pyproject.toml with [project] -> armed ladder does NOT fire on rc=0.
    pep621_source = tmp_path / "pep621-source"
    pep621_source.mkdir()
    (pep621_source / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    pep621_calls: list[list[str]] = []
    pep621_rec: list[Any] = []
    build_process_tree(
        proc,
        source_root=pep621_source,
        build_root=tmp_path / "build-pep621",
        run=lambda cmd, **_kw: (
            pep621_calls.append(list(cmd)) or _completed(cmd, returncode=0)
        ),
        ladder=Ladder(record=lambda *a: pep621_rec.append(a)),
    )
    assert pep621_calls == [uv_step]
    assert pep621_rec == []

    # 5. If both UV_PIP_PROJECT and POETRY_EXPORT fail after empty uv sync -> raises build_failed.
    def all_tiers_fail(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess:
        if list(cmd) == uv_step or cmd[:2] == ["rm", "-rf"]:
            return _completed(cmd, returncode=0)
        return _completed(cmd, returncode=1, stderr="install failed")

    with pytest.raises(
        ProcessRuntimeError,
        match="install ladder exhausted after empty uv sync",
    ):
        build_process_tree(
            proc,
            source_root=source,
            build_root=tmp_path / "build-exhausted",
            run=all_tiers_fail,
            ladder=Ladder(record=lambda *_a: pytest.fail("must not record on failure")),
        )


def test_build_process_tree_sets_uv_dynamic_versioning_bypass_for_workspace_member(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / ".git").mkdir()
    (source / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (source / "pyproject.toml").write_text(
        '[project]\nname = "root-pkg"\nversion = "0.1.0"\n'
        '[tool.uv.workspace]\nmembers = ["clai"]\n',
        encoding="utf-8",
    )
    (source / "clai").mkdir()
    (source / "clai" / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling", "uv-dynamic-versioning>=0.7.0"]\n'
        'build-backend = "hatchling.build"\n'
        '[project]\nname = "clai"\ndynamic = ["version"]\n'
        '[tool.hatch.version]\nsource = "uv-dynamic-versioning"\n',
        encoding="utf-8",
    )

    proc = SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=[["uv", "sync", "--locked"]],
        run_command=["uv", "run", "--no-sync", "python", "app.py"],
    )
    captured_envs: list[dict[str, str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        captured_envs.append(dict(kwargs["env"]))
        return _completed(cmd, returncode=0)

    build_dir = build_process_tree(
        proc,
        source_root=source,
        build_root=tmp_path / "build",
        run=fake_run,
    )
    assert not (build_dir / ".git").exists()
    assert len(captured_envs) == 1
    assert captured_envs[0]["UV_DYNAMIC_VERSIONING_BYPASS"] == "0.0.0"
    assert captured_envs[0]["UV_PYTHON_DOWNLOADS"] == "never"
    assert "SETUPTOOLS_SCM_PRETEND_VERSION" not in captured_envs[0]


def test_build_process_tree_forces_uv_python_downloads_never(tmp_path: Path) -> None:
    """Bug #36: build_process_tree always forces UV_PYTHON_DOWNLOADS=never even if build_environment
    asks for automatic downloads, preventing egress-blocked CPython download attempts."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text("print('ok')\n", encoding="utf-8")

    proc = SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=[["uv", "sync", "--no-cache"]],
        build_environment={"UV_PYTHON_DOWNLOADS": "automatic"},
        run_command=["python", "app.py"],
    )
    captured_envs: list[dict[str, str]] = []
    build_process_tree(
        proc,
        source_root=source,
        build_root=tmp_path / "build",
        run=lambda cmd, **kw: captured_envs.append(dict(kw["env"])) or _completed(cmd, returncode=0),
    )
    assert len(captured_envs) == 1
    assert captured_envs[0]["UV_PYTHON_DOWNLOADS"] == "never"


def test_build_process_tree_ignores_examples_and_survives_malformed_workspace_toml(
    tmp_path: Path,
) -> None:
    # (a) Non-workspace examples/demo/pyproject.toml using unnamed setuptools-scm must emit ZERO bypass vars.
    src_examples = tmp_path / "src-examples"
    src_examples.mkdir()
    (src_examples / "pyproject.toml").write_text(
        '[project]\nname = "plain"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    (src_examples / "examples" / "demo").mkdir(parents=True)
    (src_examples / "examples" / "demo" / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools", "setuptools-scm"]\n',
        encoding="utf-8",
    )

    proc = SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=[["uv", "sync"]],
        run_command=["uv", "run", "--no-sync", "python", "app.py"],
    )
    envs_a: list[dict[str, str]] = []
    build_process_tree(
        proc,
        source_root=src_examples,
        build_root=tmp_path / "build-a",
        run=lambda cmd, **kw: envs_a.append(dict(kw["env"])) or _completed(cmd, returncode=0),
    )
    for var in (
        "UV_DYNAMIC_VERSIONING_BYPASS",
        "POETRY_DYNAMIC_VERSIONING_BYPASS",
        "PDM_BUILD_SCM_VERSION",
        "SETUPTOOLS_SCM_PRETEND_VERSION",
    ):
        assert var not in envs_a[0]

    # (b) Malformed workspace/tool TOML shapes must never crash build_process_tree.
    for idx, bad_toml in enumerate(
        (
            '[tool]\nuv = "not-a-dict"\n',
            '[tool.uv.workspace]\nmembers = [1]\n',
            '[tool.pdm]\nversion = "x"\n[tool.hatch]\nversion = "y"\n[build-system]\nrequires = "bad"\n',
        )
    ):
        src_bad = tmp_path / f"src-bad-{idx}"
        src_bad.mkdir()
        (src_bad / "pyproject.toml").write_text(bad_toml, encoding="utf-8")
        envs_b: list[dict[str, str]] = []
        build_process_tree(
            proc,
            source_root=src_bad,
            build_root=tmp_path / f"build-bad-{idx}",
            run=lambda cmd, **kw: envs_b.append(dict(kw["env"])) or _completed(cmd, returncode=0),
        )
        assert len(envs_b) == 1


def test_build_process_tree_scopes_setuptools_scm_and_handles_hatch_vcs_poetry_pdm_and_explicit_override(
    tmp_path: Path,
) -> None:
    # 1. Named setuptools-scm -> scoped SETUPTOOLS_SCM_PRETEND_VERSION_FOR_MY_PKG only (no global).
    src_scm = tmp_path / "src-scm"
    src_scm.mkdir()
    (src_scm / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools", "setuptools-scm>=8"]\n'
        '[project]\nname = "my-pkg"\ndynamic = ["version"]\n'
        '[tool.poetry-dynamic-versioning]\nenable = true\n'
        '[tool.pdm.version]\nsource = "scm"\n',
        encoding="utf-8",
    )
    proc_override = SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=[["uv", "sync"]],
        build_environment={"PDM_BUILD_SCM_VERSION": "9.9.9"},
        run_command=["uv", "run", "--no-sync", "python", "app.py"],
    )
    envs_scm: list[dict[str, str]] = []
    build_process_tree(
        proc_override,
        source_root=src_scm,
        build_root=tmp_path / "build-scm",
        run=lambda cmd, **kw: envs_scm.append(dict(kw["env"])) or _completed(cmd, returncode=0),
    )
    assert envs_scm[0]["SETUPTOOLS_SCM_PRETEND_VERSION_FOR_MY_PKG"] == "0.0.0"
    assert "SETUPTOOLS_SCM_PRETEND_VERSION" not in envs_scm[0]
    assert envs_scm[0]["POETRY_DYNAMIC_VERSIONING_BYPASS"] == "0.0.0"
    # Explicit build_environment override must win via setdefault.
    assert envs_scm[0]["PDM_BUILD_SCM_VERSION"] == "9.9.9"

    # 2. hatch-vcs -> emits global SETUPTOOLS_SCM_PRETEND_VERSION (verified empirically: hatch-vcs ignores per-dist var).
    src_hatch = tmp_path / "src-hatch"
    src_hatch.mkdir()
    (src_hatch / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling", "hatch-vcs"]\n'
        'build-backend = "hatchling.build"\n'
        '[project]\nname = "my-hatch-pkg"\ndynamic = ["version"]\n'
        '[tool.hatch.version]\nsource = "vcs"\n',
        encoding="utf-8",
    )
    proc_plain = SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=[["uv", "sync"]],
        run_command=["uv", "run", "--no-sync", "python", "app.py"],
    )
    envs_hatch: list[dict[str, str]] = []
    build_process_tree(
        proc_plain,
        source_root=src_hatch,
        build_root=tmp_path / "build-hatch",
        run=lambda cmd, **kw: envs_hatch.append(dict(kw["env"])) or _completed(cmd, returncode=0),
    )
    assert envs_hatch[0]["SETUPTOOLS_SCM_PRETEND_VERSION"] == "0.0.0"
