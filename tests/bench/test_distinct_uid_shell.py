"""Unit & regression tests for C13 distinct-UID bash executor and ``_shell_exec.py`` extraction."""

from __future__ import annotations

import ast
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.bench._errors import BenchError
from fi.alk.bench.runners import _shell_exec as se_mod
from fi.alk.bench.runners import container_shell as cs_mod
from fi.alk.bench.runners import repo_patch_swe as rps_mod
from fi.alk.bench.runners._shell_exec import (
    ENV_BENCH_AGENT_USER,
    _chown_tree,
    _chown_tree_for_grader,
    _kill_pgid,
    _make_rlimit_preexec,
    _resolve_configured_agent_user,
    _resolve_grader_uid_gid,
    _resolve_user_uid_gid,
    _run_subprocess_bounded,
    _scrubbed_env,
)
from fi.alk.bench.runners._warm_workspace import is_isolated_agent_uid
from fi.alk.bench.runners.container_shell import (
    ContainerShellTaskRunner,
    _grade_container_test_outputs,
    _ShellTaskDefinition,
)


def _sample_task(task_id: str = "uid-test-1") -> _ShellTaskDefinition:
    return _ShellTaskDefinition(
        task_id=task_id,
        benchmark_id="terminal-bench-2",
        split="test",
        domain="cli_systems",
        prompt="Verify workspace isolation.",
        starter_files={"app.py": "VALUE = 1\n"},
        test_outputs_py="def test_ok():\n    assert True\n",
    )


# --- _shell_exec unit tests ----------------------------------------------------------


def test_shell_exec_scrubbed_env_strips_canary_order_and_alk_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALK_VERIFIER_CANARY_ORDER", "first")
    monkeypatch.setenv("ALK_BENCH_AGENT_USER", "svc-agent-0")
    monkeypatch.setenv("VERIFIER_DIR", "/tmp/secret")

    env = _scrubbed_env(
        tmp_path,
        extra={
            "ALK_VERIFIER_CANARY_ORDER": "first",
            "ALK_CUSTOM_TOKEN": "secret",
            "PYTHONPATH": "/evil",
            "VERIFIER_DIR": "/tmp/v",
            "TEST_DIR": "/tmp/t",
            "ALLOWED_FLAG": "yes",
        },
    )
    assert "ALK_VERIFIER_CANARY_ORDER" not in env
    assert "ALK_BENCH_AGENT_USER" not in env
    assert "ALK_CUSTOM_TOKEN" not in env
    assert "PYTHONPATH" not in env
    assert "VERIFIER_DIR" not in env
    assert "TEST_DIR" not in env
    assert env["ALLOWED_FLAG"] == "yes"
    assert env["WORKSPACE"] == str(tmp_path)


def test_shell_exec_run_as_user_and_grader_user_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other_uid = os.geteuid() + 100
    other_gid = os.getegid() + 100
    monkeypatch.setattr(se_mod, "_resolve_user_uid_gid", lambda u: (other_uid, other_gid))

    recorded_kwargs: list[dict[str, Any]] = []
    orig_popen = subprocess.Popen

    def _spy_popen(argv: Any, **kwargs: Any) -> Any:
        recorded_kwargs.append(dict(kwargs))
        kwargs.pop("user", None)
        kwargs.pop("group", None)
        kwargs.pop("extra_groups", None)
        return orig_popen(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _spy_popen)

    # Primary run_as_user kwarg
    rc1, out1, _, to1 = _run_subprocess_bounded(
        [sys.executable, "-c", "print('ok1')"],
        cwd=tmp_path,
        env=_scrubbed_env(tmp_path),
        timeout_seconds=5.0,
        run_as_user="svc-agent-0",
    )
    assert rc1 == 0 and out1.strip() == "ok1" and to1 is False
    assert recorded_kwargs[-1]["user"] == other_uid
    assert recorded_kwargs[-1]["group"] == other_gid
    assert recorded_kwargs[-1]["extra_groups"] == []

    # Backward-compatible grader_user alias
    rc2, out2, _, to2 = _run_subprocess_bounded(
        [sys.executable, "-c", "print('ok2')"],
        cwd=tmp_path,
        env=_scrubbed_env(tmp_path),
        timeout_seconds=5.0,
        grader_user="svc-tools-0",
    )
    assert rc2 == 0 and out2.strip() == "ok2" and to2 is False
    assert recorded_kwargs[-1]["user"] == other_uid
    assert recorded_kwargs[-1]["group"] == other_gid
    assert recorded_kwargs[-1]["extra_groups"] == []

    # Conflicting run_as_user and grader_user raises ValueError
    with pytest.raises(ValueError, match="conflicting"):
        _run_subprocess_bounded(
            [sys.executable, "-c", "print('nope')"],
            cwd=tmp_path,
            env=_scrubbed_env(tmp_path),
            timeout_seconds=5.0,
            run_as_user="svc-agent-0",
            grader_user="svc-tools-0",
        )


def test_chown_tree_handles_dirs_files_and_skips_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _chown_tree_for_grader is _chown_tree
    assert _resolve_grader_uid_gid is _resolve_user_uid_gid

    target_uid = os.geteuid() + 50
    target_gid = os.getegid() + 50

    sub = tmp_path / "tree"
    (sub / "nested").mkdir(parents=True)
    f1 = sub / "nested" / "a.txt"
    f1.write_text("hi", encoding="utf-8")
    link = sub / "link.txt"
    os.symlink("nested/a.txt", link)

    chowned: list[tuple[Path, int, int]] = []
    monkeypatch.setattr(os, "lchown", lambda p, u, g: chowned.append((Path(p), u, g)))

    _chown_tree(sub, target_uid, target_gid)
    chowned_paths = {p for p, _, _ in chowned}
    assert sub in chowned_paths
    assert (sub / "nested") in chowned_paths
    assert f1 in chowned_paths
    assert link not in chowned_paths

    # Single file path works too
    chowned.clear()
    _chown_tree(f1, target_uid, target_gid)
    assert chowned == [(f1, target_uid, target_gid)]

    # Same UID/GID is a no-op
    chowned.clear()
    _chown_tree(sub, os.geteuid(), os.getegid())
    assert chowned == []


def test_is_isolated_agent_uid_logic() -> None:
    cur = os.getuid()
    assert is_isolated_agent_uid() is False
    assert is_isolated_agent_uid(None) is False
    assert is_isolated_agent_uid(cur) is False
    assert is_isolated_agent_uid(cur + 1) is True
    assert is_isolated_agent_uid(-1) is False
    # Booleans must never be coerced into UID 1
    assert is_isolated_agent_uid(True) is False  # type: ignore[arg-type]
    assert is_isolated_agent_uid(False) is False  # type: ignore[arg-type]


def test_resolve_configured_agent_user_defaults_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV_BENCH_AGENT_USER, raising=False)
    assert _resolve_configured_agent_user() == (None, None, None)

    monkeypatch.setenv(ENV_BENCH_AGENT_USER, "   ")
    assert _resolve_configured_agent_user() == (None, None, None)

    monkeypatch.setattr(
        se_mod,
        "_resolve_user_uid_gid",
        lambda u: (2100, 2100) if u == "svc-agent-0" else (_ for _ in ()).throw(KeyError(u)),
    )
    monkeypatch.setenv(ENV_BENCH_AGENT_USER, "svc-agent-0")
    assert _resolve_configured_agent_user() == ("svc-agent-0", 2100, 2100)

    monkeypatch.setenv(ENV_BENCH_AGENT_USER, "no-such-user-xyz")
    with pytest.raises(BenchError, match="ALK_BENCH_AGENT_USER"):
        _resolve_configured_agent_user()


# --- ContainerShellTaskRunner distinct-UID wiring ------------------------------------


def test_container_shell_distinct_agent_user_wires_bash_chown_and_warm_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_uid = os.getuid() + 100
    agent_gid = os.getgid() + 100
    monkeypatch.setenv(ENV_BENCH_AGENT_USER, "svc-agent-0")
    monkeypatch.setattr(
        se_mod,
        "_resolve_user_uid_gid",
        lambda u: (agent_uid, agent_gid) if u == "svc-agent-0" else (_ for _ in ()).throw(KeyError(u)),
    )

    chown_calls: list[tuple[Path, int, int]] = []
    monkeypatch.setattr(
        cs_mod,
        "_chown_tree",
        lambda root, uid, gid: chown_calls.append((Path(root), uid, gid)),
    )

    seen_run_as_users: list[str | None] = []
    orig_run = cs_mod._run_subprocess_bounded

    def _spy_run(argv: Any, **kwargs: Any) -> Any:
        seen_run_as_users.append(kwargs.get("run_as_user"))
        kwargs["run_as_user"] = None  # execute as current user on dev/macOS host
        return orig_run(argv, **kwargs)

    monkeypatch.setattr(cs_mod, "_run_subprocess_bounded", _spy_run)

    runner = ContainerShellTaskRunner(benchmark_id="terminal-bench-2", _tasks=[_sample_task()])
    try:
        assert runner._agent_user == "svc-agent-0"
        assert runner._agent_uid == agent_uid
        assert runner._agent_gid == agent_gid
        assert runner._warm_cache.isolated_agent_uid is True
        assert runner._warm_cache.enabled is True

        # Episode 1: cold hydration -> template cached -> workspace chowned to agent uid
        runner.reset("uid-test-1")
        ws1 = runner.workspace_dir
        assert ws1 is not None
        assert chown_calls[-1] == (ws1, agent_uid, agent_gid)
        assert len(runner._warm_cache) == 1

        # Bash tool passes run_as_user="svc-agent-0"
        res = runner.call_tool("bash", {"command": "echo hello"})
        assert res["error"] is False
        assert "hello" in res["result"]
        assert seen_run_as_users[-1] == "svc-agent-0"

        # write_file chowns newly written file to agent uid
        chown_before_write = len(chown_calls)
        wres = runner.call_tool("write_file", {"path": "sub/out.txt", "content": "dirty\n"})
        assert wres["error"] is False
        assert len(chown_calls) == chown_before_write + 1
        assert chown_calls[-1] == (ws1.resolve() / "sub", agent_uid, agent_gid)

        # Episode 2: warm cache HIT -> fresh workspace chowned -> planted file absent
        runner.reset("uid-test-1")
        ws2 = runner.workspace_dir
        assert ws2 is not None and ws2 != ws1
        assert runner._warm_cache.hits == 1
        assert chown_calls[-1] == (ws2, agent_uid, agent_gid)
        assert not (ws2 / "sub" / "out.txt").exists()
        assert (ws2 / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"

        # set_warm_workspaces preserves resolved _agent_uid isolation
        runner.set_warm_workspaces(True)
        assert runner._warm_cache.isolated_agent_uid is True
        assert runner._warm_cache.enabled is True
    finally:
        runner.close()


def test_agent_uid_cannot_read_verifier_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifier dirs stay control-owned ``0o700`` (files ``0o600``) so agent UID cannot read them."""
    ws = tmp_path / "ws"
    ws.mkdir()
    os.chmod(ws, 0o700)

    observed_verifier_modes: list[tuple[Path, int, int]] = []
    orig_run = cs_mod._run_subprocess_bounded

    def _inspect_verifier(argv: Any, **kwargs: Any) -> Any:
        # Locate the active alk_shell_verifier_* dir while grading is running
        import tempfile as _tempfile

        tmp_root = Path(_tempfile.gettempdir())
        for vdir in tmp_root.glob("alk_shell_verifier_*"):
            tfile = vdir / "verifier" / "tests" / "test_outputs.py"
            if tfile.is_file():
                for p in (vdir, vdir / "verifier", vdir / "verifier" / "tests", tfile):
                    st = p.stat()
                    observed_verifier_modes.append((p, stat.S_IMODE(st.st_mode), st.st_uid))
        return orig_run(argv, **kwargs)

    monkeypatch.setattr(cs_mod, "_run_subprocess_bounded", _inspect_verifier)

    passed, timed_out, gstatus, _reason, _details = _grade_container_test_outputs(
        workspace_dir=ws,
        test_outputs_py="def test_pass():\n    assert True\n",
        test_command=None,
        timeout_seconds=10.0,
        grader_user=None,
    )
    assert passed is True and timed_out is False and gstatus == "graded"
    assert len(observed_verifier_modes) >= 4
    control_uid = os.getuid()
    for path, mode, owner_uid in observed_verifier_modes:
        assert owner_uid == control_uid
        if path.name == "test_outputs.py":
            assert mode == 0o600
        else:
            assert mode == 0o700
        # Group and world bits MUST be 0 so no other non-root UID (e.g. svc-agent-0 uid 2100) can read/traverse
        assert (mode & 0o077) == 0

    # If running as root on Linux with svc-agent-0 present, also prove live PermissionError as uid 2100
    if sys.platform.startswith("linux") and os.geteuid() == 0:
        import pwd

        try:
            pw = pwd.getpwnam("svc-agent-0")
        except KeyError:
            pw = None
        if pw is not None:
            vdir = tmp_path / "alk_shell_verifier_live"
            tdir = vdir / "verifier" / "tests"
            tdir.mkdir(parents=True)
            tfile = tdir / "test_outputs.py"
            tfile.write_text("SECRET = 1\n", encoding="utf-8")
            os.chmod(vdir, 0o700)
            os.chmod(vdir / "verifier", 0o700)
            os.chmod(tdir, 0o700)
            os.chmod(tfile, 0o600)
            rc, _out, err, _to = _run_subprocess_bounded(
                [sys.executable, "-c", f"open({str(tfile)!r}).read()"],
                cwd=tmp_path,
                env=_scrubbed_env(tmp_path),
                timeout_seconds=5.0,
                run_as_user="svc-agent-0",
            )
            assert rc != 0
            assert "PermissionError" in err


def test_reexports_and_line_count_regression() -> None:
    """Verify backward-compatible re-exports and strictly reduced line counts after extraction."""
    # Backward-compatible re-exports on container_shell.py & repo_patch_swe.py
    assert cs_mod._run_subprocess_bounded is _run_subprocess_bounded
    assert cs_mod._scrubbed_env is _scrubbed_env
    assert cs_mod._resolve_grader_uid_gid is _resolve_grader_uid_gid
    assert cs_mod._chown_tree_for_grader is _chown_tree_for_grader
    assert cs_mod._make_rlimit_preexec is _make_rlimit_preexec
    assert cs_mod._kill_pgid is _kill_pgid

    assert rps_mod._run_subprocess_bounded is _run_subprocess_bounded
    assert rps_mod._make_rlimit_preexec is _make_rlimit_preexec
    assert rps_mod._kill_pgid is _kill_pgid
    assert rps_mod._resolve_grader_uid_gid is _resolve_grader_uid_gid
    assert rps_mod._chown_tree_for_grader is _chown_tree_for_grader

    repo_root = Path(__file__).resolve().parents[2]
    cs_path = repo_root / "src" / "fi" / "alk" / "bench" / "runners" / "container_shell.py"
    rps_path = repo_root / "src" / "fi" / "alk" / "bench" / "runners" / "repo_patch_swe.py"

    cs_src = cs_path.read_text(encoding="utf-8")
    rps_src = rps_path.read_text(encoding="utf-8")

    # Line count invariants (P2-0.8 C13)
    assert len(cs_src.splitlines()) < 3866, f"container_shell.py must be < 3866 lines, got {len(cs_src.splitlines())}"
    assert len(rps_src.splitlines()) < 4761, f"repo_patch_swe.py must be < 4761 lines, got {len(rps_src.splitlines())}"

    # No duplicate top-level definitions of extracted helpers in either runner
    for label, src in (("container_shell.py", cs_src), ("repo_patch_swe.py", rps_src)):
        tree = ast.parse(src, filename=label)
        top_defs = {
            node.name
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
        }
        for extracted in (
            "_run_subprocess_bounded",
            "_make_rlimit_preexec",
            "_kill_pgid",
            "_resolve_grader_uid_gid",
            "_chown_tree_for_grader",
        ):
            assert extracted not in top_defs, f"{label} must import {extracted} from _shell_exec, not redefine it"


def test_agent_user_defaults_to_none_locally(monkeypatch: pytest.MonkeyPatch) -> None:
    """When ``ALK_BENCH_AGENT_USER`` is unset, local behavior stays same-UID and warm cache stays OFF."""
    monkeypatch.delenv(ENV_BENCH_AGENT_USER, raising=False)
    runner = ContainerShellTaskRunner(benchmark_id="terminal-bench-2", _tasks=[_sample_task()])
    try:
        assert runner._agent_user is None
        assert runner._agent_uid is None
        assert runner._warm_cache.isolated_agent_uid is False
        assert runner._warm_cache.enabled is False
    finally:
        runner.close()


def test_resolve_user_uid_gid_uses_pwd_getpwnam(monkeypatch: pytest.MonkeyPatch) -> None:
    import pwd

    monkeypatch.setattr(
        pwd,
        "getpwnam",
        lambda name: SimpleNamespace(pw_uid=2100, pw_gid=2100) if name == "svc-agent-0" else (_ for _ in ()).throw(KeyError(name)),
    )
    assert _resolve_user_uid_gid("svc-agent-0") == (2100, 2100)


def test_harbor_bundle_distinct_agent_user_sets_uid_gid_chowns_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-2: HarborBundleTaskRunner uses _resolve_configured_agent_user, sets uid+gid, chowns, and fails closed."""
    from fi.alk.bench.runners import harbor_bundle as hb_mod
    from fi.alk.bench.runners.harbor_bundle import HarborBundleTaskRunner

    # Build a minimal Harbor task directory
    tdir = tmp_path / "suite" / "h-uid-1"
    (tdir / "environment").mkdir(parents=True)
    (tdir / "tests").mkdir(parents=True)
    (tdir / "task.toml").write_text(
        'schema_version = "1.4"\n[task]\nname = "demo/h-uid-1"\n', encoding="utf-8"
    )
    (tdir / "instruction.md").write_text("Verify Harbor UID isolation.\n", encoding="utf-8")
    (tdir / "environment" / "app.txt").write_text("hello\n", encoding="utf-8")
    (tdir / "tests" / "test.sh").write_text(
        "#!/bin/sh\necho 1.0 > /logs/verifier/reward.txt\n", encoding="utf-8"
    )

    # No duplicate _resolve_agent_user_uid helper in harbor_bundle
    assert not hasattr(hb_mod, "_resolve_agent_user_uid")
    assert hb_mod.ENV_BENCH_AGENT_USER is ENV_BENCH_AGENT_USER

    # Unknown ALK_BENCH_AGENT_USER fails closed with BenchError (never returns (user, None))
    monkeypatch.setattr(
        se_mod,
        "_resolve_user_uid_gid",
        lambda u: (_ for _ in ()).throw(KeyError(u)),
    )
    monkeypatch.setenv(ENV_BENCH_AGENT_USER, "no-such-harbor-agent")
    with pytest.raises(BenchError, match="ALK_BENCH_AGENT_USER"):
        HarborBundleTaskRunner(
            benchmark_id="custom-harbor-uid",
            upstream_source_path=tmp_path / "suite",
        )

    # Configured distinct user sets all three (_agent_user, _agent_uid, _agent_gid),
    # invokes workspace chown on reset + write_file, and passes run_as_user on bash.
    agent_uid = os.getuid() + 101
    agent_gid = os.getgid() + 101
    monkeypatch.setenv(ENV_BENCH_AGENT_USER, "svc-agent-0")
    monkeypatch.setattr(
        se_mod,
        "_resolve_user_uid_gid",
        lambda u: (agent_uid, agent_gid) if u == "svc-agent-0" else (_ for _ in ()).throw(KeyError(u)),
    )

    chown_calls: list[tuple[Path, int, int]] = []
    monkeypatch.setattr(
        cs_mod,
        "_chown_tree",
        lambda root, uid, gid: chown_calls.append((Path(root), uid, gid)),
    )

    seen_run_as_users: list[str | None] = []
    orig_run = cs_mod._run_subprocess_bounded

    def _spy_run(argv: Any, **kwargs: Any) -> Any:
        seen_run_as_users.append(kwargs.get("run_as_user"))
        kwargs["run_as_user"] = None
        return orig_run(argv, **kwargs)

    monkeypatch.setattr(cs_mod, "_run_subprocess_bounded", _spy_run)

    runner = HarborBundleTaskRunner(
        benchmark_id="custom-harbor-uid",
        upstream_source_path=tmp_path / "suite",
    )
    try:
        assert runner._agent_user == "svc-agent-0"
        assert runner._agent_uid == agent_uid
        assert runner._agent_gid == agent_gid
        assert runner._warm_cache.isolated_agent_uid is True
        assert runner._warm_cache.enabled is True

        runner.reset("h-uid-1")
        ws = runner.workspace_dir
        assert ws is not None
        assert chown_calls[-1] == (ws, agent_uid, agent_gid)

        bash_res = runner.call_tool("bash", {"command": "echo harbor-ok"})
        assert bash_res["error"] is False
        assert "harbor-ok" in bash_res["result"]
        assert seen_run_as_users[-1] == "svc-agent-0"

        chown_before_write = len(chown_calls)
        wres = runner.call_tool("write_file", {"path": "out/result.txt", "content": "ok\n"})
        assert wres["error"] is False
        assert len(chown_calls) == chown_before_write + 1
        assert chown_calls[-1] == (ws.resolve() / "out", agent_uid, agent_gid)
    finally:
        runner.close()


def test_dockerfile_hosted_sets_default_bench_agent_user_for_warm_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N4: Dockerfile.hosted defaults ALK_BENCH_AGENT_USER=svc-agent-0 (UID 2100) for warm cache."""
    repo_root = Path(__file__).resolve().parents[2]
    dockerfile_text = (repo_root / "Dockerfile.hosted").read_text(encoding="utf-8")
    assert "ALK_BENCH_AGENT_USER=svc-agent-0" in dockerfile_text
    assert "useradd --uid $((2100 + i))" in dockerfile_text
    assert "svc-agent-$i" in dockerfile_text

    # Simulated hosted container env resolves svc-agent-0 -> UID/GID 2100 cleanly
    monkeypatch.setattr(
        se_mod,
        "_resolve_user_uid_gid",
        lambda u: (2100, 2100) if u == "svc-agent-0" else (_ for _ in ()).throw(KeyError(u)),
    )
    user, uid, gid = _resolve_configured_agent_user({"ALK_BENCH_AGENT_USER": "svc-agent-0"})
    assert (user, uid, gid) == ("svc-agent-0", 2100, 2100)
    if os.getuid() != 2100:
        assert is_isolated_agent_uid(uid) is True

    # Outside Docker (e.g., macOS dev/CI where env var is unset), returns (None, None, None)
    assert _resolve_configured_agent_user({}) == (None, None, None)

