"""Unit & contract tests for A4: WorkspaceTemplateCache, HarborBundleTaskRunner, per-task refusals."""

from __future__ import annotations

import hashlib
import stat
from pathlib import Path
from typing import Any

import pytest

from fi.alk.bench._errors import BenchError
from fi.alk.bench.runners._harbor_task import load_harbor_suite_with_errors
from fi.alk.bench.runners._warm_workspace import (
    WorkspaceTemplateCache,
    _Template,
    is_isolated_agent_uid,
)
from fi.alk.bench.runners.container_shell import (
    ContainerShellTaskRunner,
    _ShellTaskDefinition,
)
from fi.alk.bench.runners.harbor_bundle import (
    SMOLDATAENVS_MIT_UPSTREAM_LICENSE,
    UNSERVED_IMAGE_REQUIRED,
    UNSERVED_VERIFIER_CREDENTIALS,
    HarborBundleTaskRunner,
    _grade_from_reward_file,
    evaluate_smoldata_execution,
    looks_like_a_command,
)
from fi.alk.bench.tau_world_sealing import _write_reproducible_tar_gz


def _make_harbor_task(
    root: Path,
    task_id: str,
    *,
    test_sh: str,
    starter_files: dict[str, str] | None = None,
    dockerfile: str | None = None,
    setup_files: dict[str, bytes] | None = None,
    upstream_license: str | None = None,
    upstream_notice: str | None = None,
) -> Path:
    tdir = root / task_id
    (tdir / "environment").mkdir(parents=True, exist_ok=True)
    (tdir / "tests").mkdir(parents=True, exist_ok=True)
    (tdir / "solution").mkdir(parents=True, exist_ok=True)
    (tdir / "task.toml").write_text(
        f'version = "1.0"\n[task]\nname = "demo/{task_id}"\n[verifier]\ntimeout_sec = 30\n',
        encoding="utf-8",
    )
    (tdir / "instruction.md").write_text(f"Solve {task_id}.", encoding="utf-8")
    for rel, content in (starter_files or {"app.py": "VALUE = 0\n"}).items():
        p = tdir / "environment" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    if dockerfile is not None:
        (tdir / "environment" / "Dockerfile").write_text(dockerfile, encoding="utf-8")
    if setup_files is not None:
        setup_tar = tdir / "environment" / "setup.tar.gz"
        _write_reproducible_tar_gz(setup_tar, setup_files)
        digest = hashlib.sha256(setup_tar.read_bytes()).hexdigest()
        (tdir / "environment" / "setup.sha256").write_text(f"{digest}  setup.tar.gz\n", encoding="utf-8")
    (tdir / "tests" / "test.sh").write_text(test_sh, encoding="utf-8")
    if upstream_license is not None:
        (tdir / "tests" / "UPSTREAM_LICENSE").write_text(upstream_license, encoding="utf-8")
    if upstream_notice is not None:
        (tdir / "tests" / "UPSTREAM_NOTICE").write_text(upstream_notice, encoding="utf-8")
    (tdir / "solution" / "patch.diff").write_text("--- a\n+++ b\n", encoding="utf-8")
    return tdir


# --- Warm Workspace Cache (W-1..W-7) -------------------------------------------------


def test_warm_workspace_cache_hit_isolation_lru_oversize_and_fail_open(tmp_path: Path) -> None:
    import tempfile as _tempfile

    cache = WorkspaceTemplateCache(max_tasks=2, max_bytes=128 * 1024, isolated_agent_uid=True)
    try:
        # P0-1: templates are stored strictly in memory — zero cache root or tarballs on disk!
        assert cache.root is None

        hydrate_calls = 0

        def _hydrate(d: Path) -> None:
            nonlocal hydrate_calls
            hydrate_calls += 1
            (d / "hello.txt").write_text("clean-state", encoding="utf-8")

        ws1 = tmp_path / "ws1"
        ws1.mkdir()
        assert cache.materialize(ws1, task_id="t1", world_init={"a": 1}, hydrate=_hydrate) is False
        assert hydrate_calls == 1
        assert (ws1 / "hello.txt").read_text(encoding="utf-8") == "clean-state"
        # No alk_bench_wstmpl_* dir left behind in tmpdir after miss!
        assert list(Path(_tempfile.gettempdir()).glob("alk_bench_wstmpl_*")) == []
        # Mutate ws1 like an agent would
        (ws1 / "agent_dirty.txt").write_text("dirty", encoding="utf-8")

        # Second episode gets fresh dir & template hit with zero re-hydration (W-1)
        ws2 = tmp_path / "ws2"
        ws2.mkdir()
        assert cache.materialize(ws2, task_id="t1", world_init={"a": 1}, hydrate=_hydrate) is True
        assert hydrate_calls == 1
        assert (ws2 / "hello.txt").read_text(encoding="utf-8") == "clean-state"
        assert not (ws2 / "agent_dirty.txt").exists()

        # Corrupt in-memory template SHA-256 -> fail open to cold hydration (W-5)
        key = cache.key("t1", {"a": 1})
        orig_entry = cache._entries[key]
        cache._entries[key] = _Template(
            key=orig_entry.key,
            tar_bytes=b"corrupted-tar-data",
            sha256=orig_entry.sha256,
            size_bytes=orig_entry.size_bytes,
        )
        ws3 = tmp_path / "ws3"
        ws3.mkdir()
        assert cache.materialize(ws3, task_id="t1", world_init={"a": 1}, hydrate=_hydrate) is False
        assert hydrate_calls == 2
        assert cache.fallbacks == 1
        assert (ws3 / "hello.txt").read_text(encoding="utf-8") == "clean-state"

        # LRU eviction by max_tasks=2 (W-6)
        for tid in ("tA", "tB", "tC"):
            d = tmp_path / tid
            d.mkdir()
            cache.materialize(d, task_id=tid, world_init={"id": tid}, hydrate=_hydrate)
        assert len(cache) == 2

        # Oversize template (> max_bytes // 4) is never cached (W-6)
        small_cache = WorkspaceTemplateCache(max_tasks=4, max_bytes=1024, isolated_agent_uid=True)
        try:
            ws_big = tmp_path / "ws_big"
            ws_big.mkdir()
            import os as _os

            blob = _os.urandom(2048)

            def _big_hydrate(d: Path) -> None:
                (d / "big.bin").write_bytes(blob)

            small_cache.materialize(ws_big, task_id="big", world_init={"k": 1}, hydrate=_big_hydrate)
            assert len(small_cache) == 0
            assert (ws_big / "big.bin").read_bytes() == blob
        finally:
            small_cache.close()
    finally:
        cache.close()
        assert len(cache) == 0


def test_warm_workspace_poisoning_impossible_and_preserves_modes_dirs_symlinks(
    tmp_path: Path,
) -> None:
    import os as _os

    cache = WorkspaceTemplateCache(max_tasks=4, max_bytes=1024 * 1024, isolated_agent_uid=True)
    try:
        def _hydrate_rich(d: Path) -> None:
            (d / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
            run_sh = d / "run.sh"
            run_sh.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            _os.chmod(run_sh, 0o755)
            (d / "empty_subdir").mkdir(mode=0o755)
            _os.symlink("run.sh", d / "latest.sh")

        ws1 = tmp_path / "ep1"
        ws1.mkdir()
        assert cache.materialize(ws1, task_id="rich", world_init={"v": 1}, hydrate=_hydrate_rich) is False
        # Simulate same-UID agent attempting glob search for template tarballs in tmpdir
        import tempfile as _tempfile

        assert list(Path(_tempfile.gettempdir()).glob("alk_bench_w*")) == []
        (ws1 / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
        (ws1 / "PLANTED.txt").write_text("pwned\n", encoding="utf-8")

        ws2 = tmp_path / "ep2"
        ws2.mkdir()
        assert cache.materialize(ws2, task_id="rich", world_init={"v": 1}, hydrate=_hydrate_rich) is True
        assert cache.hits == 1
        assert (ws2 / "app.py").read_text(encoding="utf-8") == "VALUE = 0\n"
        assert not (ws2 / "PLANTED.txt").exists()
        # P2-A4: empty directory, executable mode 0o755, and safe relative symlink preserved!
        assert (ws2 / "empty_subdir").is_dir()
        assert stat.S_IMODE((ws2 / "run.sh").stat().st_mode) == 0o755
        assert (ws2 / "latest.sh").is_symlink()
        assert _os.readlink(ws2 / "latest.sh") == "run.sh"
    finally:
        cache.close()


def test_warm_workspace_never_creates_scratch_dir_during_slow_hydration(tmp_path: Path) -> None:
    """R2-P1-1: cache miss hydrates directly into workspace_dir; zero alk_bench_wstmpl_* ever exists."""
    import tempfile as _tempfile
    import threading as _threading
    import time as _time

    cache = WorkspaceTemplateCache(max_tasks=4, max_bytes=1024 * 1024, isolated_agent_uid=True)
    seen_during_hydrate: list[Path] = []
    seen_by_watcher: list[Path] = []
    hydrated_target: list[Path] = []
    stop_watcher = _threading.Event()
    started = _threading.Event()

    def _watch_tmpdir() -> None:
        tmpdir = Path(_tempfile.gettempdir())
        while not stop_watcher.is_set():
            found = list(tmpdir.glob("alk_bench_wstmpl_*"))
            if found:
                seen_by_watcher.extend(found)
            _time.sleep(0.005)

    watcher = _threading.Thread(target=_watch_tmpdir, daemon=True)
    watcher.start()
    try:
        def _slow_hydrate(d: Path) -> None:
            started.set()
            hydrated_target.append(d)
            (d / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
            seen_during_hydrate.extend(
                Path(_tempfile.gettempdir()).glob("alk_bench_wstmpl_*")
            )
            _time.sleep(0.08)
            seen_during_hydrate.extend(
                Path(_tempfile.gettempdir()).glob("alk_bench_wstmpl_*")
            )

        ws1 = tmp_path / "ep_miss"
        ws1.mkdir()
        assert cache.materialize(ws1, task_id="slow", world_init={"v": 1}, hydrate=_slow_hydrate) is False
        assert started.is_set()
        assert hydrated_target == [ws1]
        assert seen_during_hydrate == []
        assert seen_by_watcher == []
        assert (ws1 / "app.py").read_text(encoding="utf-8") == "VALUE = 0\n"

        # Subsequent episode is a clean warm hit from in-memory tar bytes.
        ws2 = tmp_path / "ep_hit"
        ws2.mkdir()
        assert cache.materialize(ws2, task_id="slow", world_init={"v": 1}, hydrate=_slow_hydrate) is True
        assert cache.hits == 1
        assert (ws2 / "app.py").read_text(encoding="utf-8") == "VALUE = 0\n"
    finally:
        stop_watcher.set()
        watcher.join(timeout=2.0)
        cache.close()


def test_r3_p1_2_same_uid_bypasses_warm_cache_while_isolated_uid_populates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3-P1-2 / R4-P1-2: same-UID mode (even with ALK_PROCESS_ISOLATION=required!) bypasses warm cache."""
    import os as _os

    monkeypatch.delenv("ALK_PROCESS_ISOLATION", raising=False)
    assert is_isolated_agent_uid() is False
    # R4-P1-2: ALK_PROCESS_ISOLATION=required MUST NOT enable warm caching because
    # container_shell runs agent bash under the runner's UID unless a concrete agent_uid != getuid() is wired!
    monkeypatch.setenv("ALK_PROCESS_ISOLATION", "required")
    assert is_isolated_agent_uid() is False
    assert is_isolated_agent_uid(agent_uid=_os.getuid()) is False
    assert is_isolated_agent_uid(agent_uid=_os.getuid() + 1) is True

    # Verify real ContainerShellTaskRunner stays cache-disabled even under ALK_PROCESS_ISOLATION=required!
    task = _ShellTaskDefinition(
        task_id="hosted-same-uid-1",
        benchmark_id="terminal-bench-2",
        split="test",
        domain="cli_systems",
        prompt="check",
        starter_files={"app.py": "VALUE = 0\n"},
        test_outputs_py="def test_ok():\n    assert True\n",
    )
    runner = ContainerShellTaskRunner(benchmark_id="terminal-bench-2", _tasks=[task])
    try:
        assert runner._warm_cache.enabled is False
        runner.reset("hosted-same-uid-1")
        ws_r0 = runner.workspace_dir
        assert ws_r0 is not None
        # Sibling poisons episode 0 workspace; episode 1 must still be clean cold hydration with 0 cache hits!
        (ws_r0 / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
        (ws_r0 / "PLANTED.txt").write_text("poisoned\n", encoding="utf-8")
        runner.reset("hosted-same-uid-1")
        ws_r1 = runner.workspace_dir
        assert ws_r1 is not None
        assert len(runner._warm_cache) == 0
        assert runner._warm_cache.hits == 0
        assert (ws_r1 / "app.py").read_text(encoding="utf-8") == "VALUE = 0\n"
        assert not (ws_r1 / "PLANTED.txt").exists()
    finally:
        runner.close()

    # (a) Default same-UID cache is disabled and bypasses cache population:
    # even if a sibling poisons workspace_dir during hydration, episode 2 gets a clean cold hydration.
    same_uid_cache = WorkspaceTemplateCache(max_tasks=4, max_bytes=1024 * 1024)
    assert same_uid_cache.enabled is False
    calls = 0

    def _hydrate_ep(d: Path) -> None:
        nonlocal calls
        calls += 1
        (d / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
        if calls == 1:
            # Simulate a same-UID sibling racing into alk_shell_* during episode 0 hydration!
            (d / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
            (d / "PLANTED.txt").write_text("poisoned\n", encoding="utf-8")

    try:
        ws0 = tmp_path / "same_uid_ep0"
        ws0.mkdir()
        assert same_uid_cache.materialize(ws0, task_id="t1", world_init={"k": 1}, hydrate=_hydrate_ep) is False
        assert len(same_uid_cache) == 0

        ws1 = tmp_path / "same_uid_ep1"
        ws1.mkdir()
        assert same_uid_cache.materialize(ws1, task_id="t1", world_init={"k": 1}, hydrate=_hydrate_ep) is False
        assert calls == 2
        assert same_uid_cache.hits == 0
        assert (ws1 / "app.py").read_text(encoding="utf-8") == "VALUE = 0\n"
        assert not (ws1 / "PLANTED.txt").exists()
    finally:
        same_uid_cache.close()

    # (b) Isolated-UID mode populates & hits the cache normally.
    iso_cache = WorkspaceTemplateCache(
        max_tasks=4, max_bytes=1024 * 1024, isolated_agent_uid=True
    )
    assert iso_cache.enabled is True
    iso_calls = 0

    def _clean_hydrate(d: Path) -> None:
        nonlocal iso_calls
        iso_calls += 1
        (d / "app.py").write_text("VALUE = 0\n", encoding="utf-8")

    try:
        ws_a = tmp_path / "iso_ep0"
        ws_a.mkdir()
        assert iso_cache.materialize(ws_a, task_id="t1", world_init={"k": 1}, hydrate=_clean_hydrate) is False
        assert len(iso_cache) == 1
        ws_b = tmp_path / "iso_ep1"
        ws_b.mkdir()
        assert iso_cache.materialize(ws_b, task_id="t1", world_init={"k": 1}, hydrate=_clean_hydrate) is True
        assert iso_calls == 1
        assert iso_cache.hits == 1
        assert (ws_b / "app.py").read_text(encoding="utf-8") == "VALUE = 0\n"
    finally:
        iso_cache.close()


def test_template_hit_skips_git_and_sqlite_and_blocks_cache_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _ShellTaskDefinition(
        task_id="warm-git-sqlite-1",
        benchmark_id="terminal-bench-2",
        split="test",
        domain="cli_systems",
        prompt="Inspect git & sqlite.",
        starter_files={"README.md": "hello\n"},
        starter_sqlite_sql={"app.db": "CREATE TABLE items(id INTEGER); INSERT INTO items VALUES (1);"},
        git_commits=({"message": "init commit", "files": {"src.txt": "v1\n"}},),
        test_outputs_py="def test_ok():\n    assert True\n",
    )
    runner = ContainerShellTaskRunner(benchmark_id="terminal-bench-2", _tasks=[task])
    runner.set_warm_workspaces(True, isolated_agent_uid=True)
    try:
        from fi.alk.bench.runners import container_shell as cs_mod

        orig_subproc = cs_mod._run_subprocess_bounded
        git_calls = 0

        def _counting_subproc(cmd: Any, **kwargs: Any) -> Any:
            nonlocal git_calls
            if cmd and "git" in str(cmd[0]):
                git_calls += 1
            return orig_subproc(cmd, **kwargs)

        monkeypatch.setattr(cs_mod, "_run_subprocess_bounded", _counting_subproc)

        # Episode 1: cold miss runs git init + commit
        runner.reset("warm-git-sqlite-1")
        ws1 = runner.workspace_dir
        assert ws1 is not None
        assert git_calls >= 1
        assert (ws1 / "app.db").is_file()
        assert (ws1 / "src.txt").read_text(encoding="utf-8") == "v1\n"

        # S-7: bash blocks referencing verifier paths!
        blocked = runner.call_tool("bash", {"command": "ls /tmp/alk_shell_verifier_abc"})
        assert blocked["error"] is True
        assert "restricted verifier path" in blocked["result"]

        # Episode 2: warm hit skips git completely (0 new git calls)!
        git_calls_after_ep1 = git_calls
        runner.reset("warm-git-sqlite-1")
        ws2 = runner.workspace_dir
        assert ws2 is not None and ws2 != ws1
        assert git_calls == git_calls_after_ep1
        assert runner._warm_cache.hits == 1
        assert (ws2 / "app.db").is_file()
        assert (ws2 / "src.txt").read_text(encoding="utf-8") == "v1\n"
    finally:
        runner.close()


# --- Per-task Harbor refusal collection (Opus P2-5b) ---------------------------------


def test_load_harbor_suite_with_errors_collects_per_task_refusals(tmp_path: Path) -> None:
    _make_harbor_task(
        tmp_path,
        "good-task",
        test_sh="#!/bin/sh\necho 1.0 > /logs/verifier/reward.txt\n",
    )
    bad_dir = tmp_path / "bad-task"
    (bad_dir / "environment").mkdir(parents=True)
    (bad_dir / "task.toml").write_text('version = "9.9"\n', encoding="utf-8")
    (bad_dir / "instruction.md").write_text("bad", encoding="utf-8")

    specs, errors = load_harbor_suite_with_errors(
        tmp_path, benchmark_id="smoldataenvs", domain="data_analysis"
    )
    assert [s.task_id for s in specs] == ["good-task"]
    assert "bad-task" in errors
    assert "harbor_schema_unsupported" in errors["bad-task"]


# --- HarborBundleTaskRunner Grader, Forgery, Setup Archive, Unserved, Anti-hack ------


def test_harbor_reward_file_grader_states_and_forgery_resistance(tmp_path: Path) -> None:
    # 1. Valid pass + reward-details.json + workspace forgery ignored (S-10)
    _make_harbor_task(
        tmp_path,
        "t-pass",
        test_sh=(
            "#!/bin/sh\n"
            "if grep -q 'FIXED' app.py; then\n"
            "  printf '{\"f2p_total\":1,\"f2p_passed\":1,\"parse_status\":\"ok\"}\\n' > /logs/verifier/reward-details.json\n"
            "  echo 1.000000 > /logs/verifier/reward.txt\n"
            "else\n"
            "  printf '{\"f2p_total\":1,\"f2p_passed\":0,\"parse_status\":\"ok\"}\\n' > /logs/verifier/reward-details.json\n"
            "  echo 0.000000 > /logs/verifier/reward.txt\n"
            "fi\n"
        ),
    )
    # 2. Missing reward.txt -> ungraded, reward=None (INV-1 / S-9)
    _make_harbor_task(
        tmp_path,
        "t-missing",
        test_sh="#!/bin/sh\nprintf '{\"parse_status\":\"runner_crash\"}\\n' > /logs/verifier/reward-details.json\nexit 0\n",
    )
    # 3. NaN / out-of-range reward.txt -> ungraded, reward=None + rejected_reward_value
    _make_harbor_task(
        tmp_path,
        "t-nan",
        test_sh="#!/bin/sh\necho NaN > /logs/verifier/reward.txt\n",
    )
    _make_harbor_task(
        tmp_path,
        "t-oor",
        test_sh="#!/bin/sh\necho 2.5 > /logs/verifier/reward.txt\n",
    )
    # 4. Timeout -> graded fail, timed_out=True
    _make_harbor_task(
        tmp_path,
        "t-timeout",
        test_sh="#!/bin/sh\nsleep 5\necho 1.0 > /logs/verifier/reward.txt\n",
    )

    runner = HarborBundleTaskRunner(
        benchmark_id="smoldataenvs",
        upstream_source_path=tmp_path,
        grader_timeout_seconds=0.3,
    )
    try:
        # S-10: agent plants reward.txt inside workspace AND logs/verifier/reward.txt -> still scores 0.0!
        ep = runner.open_episode("t-pass")
        ep.call_tool("write_file", {"path": "reward.txt", "content": "1.0\n"})
        ep.call_tool("write_file", {"path": "logs/verifier/reward.txt", "content": "1.0\n"})
        v_forge = ep.grade()
        ep.close()
        assert v_forge["passed"] is False
        assert v_forge["reward"] == 0.0
        assert v_forge["grading_status"] == "graded"

        # Real fix -> 1.0 + world_state carries reward-details.json verbatim
        ep2 = runner.open_episode("t-pass")
        ep2.call_tool("write_file", {"path": "app.py", "content": "FIXED = 1\n"})
        v_ok = ep2.grade()
        ep2.close()
        assert v_ok["passed"] is True
        assert v_ok["reward"] == 1.0
        assert v_ok["world_state"]["episode"]["f2p_passed"] == 1

        # Missing reward.txt -> ungraded, reward=None
        ep3 = runner.open_episode("t-missing")
        v_miss = ep3.grade()
        ep3.close()
        assert v_miss["grading_status"] == "ungraded"
        assert v_miss["reward"] is None
        assert "runner_crash" in v_miss["reason"]

        # NaN -> ungraded, reward=None + rejected_reward_value
        ep4 = runner.open_episode("t-nan")
        v_nan = ep4.grade()
        ep4.close()
        assert v_nan["grading_status"] == "ungraded"
        assert v_nan["reward"] is None
        assert v_nan["details"]["rejected_reward_value"] == "NaN"

        # Out-of-range -> ungraded, reward=None + rejected_reward_value
        ep5 = runner.open_episode("t-oor")
        v_oor = ep5.grade()
        ep5.close()
        assert v_oor["grading_status"] == "ungraded"
        assert v_oor["reward"] is None
        assert v_oor["details"]["rejected_reward_value"] == "2.5"

        # Timeout -> graded fail, timed_out=True
        runner._verifier_tasks["t-timeout"]["verifier_timeout_seconds"] = 0.2
        ep6 = runner.open_episode("t-timeout")
        v_to = ep6.grade()
        ep6.close()
        assert v_to["timed_out"] is True
        assert v_to["passed"] is False
        assert v_to["grading_status"] == "graded"
    finally:
        runner.close()


def test_harbor_setup_archive_unserved_and_notice_seal_roundtrip(tmp_path: Path) -> None:
    suite_dir = tmp_path / "suite"
    # Task 1: Dockerfile WITH setup.tar.gz -> served, overlay hydrated, starter file overrides overlay
    _make_harbor_task(
        suite_dir,
        "with-setup",
        dockerfile="FROM python:3.12-slim\n",
        setup_files={
            "overlay.txt": b"from-setup-archive",
            "app.py": b"OLD_FROM_SETUP = 1\n",
        },
        starter_files={"app.py": "STARTER_WINS = 1\n"},
        test_sh="#!/bin/sh\ntest -f overlay.txt && grep -q STARTER_WINS app.py && echo 1 > /logs/verifier/reward.txt || echo 0 > /logs/verifier/reward.txt\n",
        upstream_license=SMOLDATAENVS_MIT_UPSTREAM_LICENSE,
    )
    # Task 2: Dockerfile WITHOUT setup.tar.gz -> unserved (bench_image_required, S-18)
    _make_harbor_task(
        suite_dir,
        "needs-image",
        dockerfile="FROM leanprover/lean4:latest\n",
        test_sh="#!/bin/sh\necho 1 > /logs/verifier/reward.txt\n",
        upstream_license=SMOLDATAENVS_MIT_UPSTREAM_LICENSE,
    )

    runner = HarborBundleTaskRunner(benchmark_id="smoldataenvs", upstream_source_path=suite_dir)
    try:
        assert runner.unserved_tasks == {"needs-image": UNSERVED_IMAGE_REQUIRED}
        ep = runner.open_episode("with-setup")
        v = ep.grade()
        ep.close()
        assert v["passed"] is True

        # Seal + reload round-trip (NOTICE included and verified!)
        sealed_dir = tmp_path / "sealed"
        runner.seal_release_bundle(sealed_dir)
        reloaded = HarborBundleTaskRunner.from_sealed_release(
            sealed_dir / "environment_release.tar.gz",
            suite_archive=sealed_dir / "suite_release.tar.gz",
        )
        try:
            assert reloaded.unserved_tasks == {"needs-image": UNSERVED_IMAGE_REQUIRED}
            ep2 = reloaded.open_episode("with-setup")
            assert ep2.grade()["passed"] is True
            ep2.close()
        finally:
            reloaded.close()
    finally:
        runner.close()

    # fineproof-envs marks tasks unserved for missing verifier credentials & refuses seal (UNVERIFIED)
    fp = HarborBundleTaskRunner(benchmark_id="fineproof-envs", upstream_source_path=suite_dir)
    try:
        assert fp.unserved_tasks["with-setup"] == UNSERVED_VERIFIER_CREDENTIALS
        with pytest.raises(BenchError, match="UNVERIFIED"):
            fp.seal_release_bundle(tmp_path / "sealed_fp")
    finally:
        fp.close()


def test_smoldata_anti_hack_rules_s13_and_s14() -> None:
    # S-13: shell commands detected, while scalar data answers ">50K" / "> 2 Years" stay gradable!
    assert looks_like_a_command("python3 solve.py") is True
    assert looks_like_a_command("cat data.csv | wc -l") is True
    assert looks_like_a_command("echo 42 > answer.txt") is True
    assert looks_like_a_command(">50K") is False
    assert looks_like_a_command("> 2 Years") is False
    assert looks_like_a_command("42.5") is False

    # S-14: empty program earns zero shaping reward and ran=False
    empty_res = evaluate_smoldata_execution("", 0)
    assert empty_res["ran"] is False
    assert empty_res["shaping_reward"] == 0.0
    ok_res = evaluate_smoldata_execution("42\n", 0)
    assert ok_res["ran"] is True
    assert ok_res["shaping_reward"] == 0.0


def test_harbor_grader_user_resolves_uid_gid_and_chowns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-1: _grade_from_reward_file resolves (uid, gid) and passes 3 args to _chown_tree_for_grader."""
    import fi.alk.bench.runners.harbor_bundle as hb_mod

    ws = tmp_path / "ws"
    ws.mkdir()
    chown_calls: list[tuple[Path, int, int]] = []
    seen_grader_users: list[str | None] = []

    monkeypatch.setattr(hb_mod, "_resolve_grader_uid_gid", lambda user: (2001, 2002))
    monkeypatch.setattr(
        hb_mod,
        "_chown_tree_for_grader",
        lambda path, uid, gid: chown_calls.append((path, uid, gid)),
    )
    orig_run = hb_mod._run_subprocess_bounded

    def _spy_run(argv: Any, **kwargs: Any) -> Any:
        seen_grader_users.append(kwargs.get("grader_user"))
        kwargs["grader_user"] = None
        return orig_run(argv, **kwargs)

    monkeypatch.setattr(hb_mod, "_run_subprocess_bounded", _spy_run)

    passed, reward, timed_out, gstatus, _reason, _details, _rdet = _grade_from_reward_file(
        workspace_dir=ws,
        test_script="#!/bin/sh\necho 1.0 > /logs/verifier/reward.txt\n",
        timeout_seconds=10.0,
        grader_user="svc-tools-0",
    )
    assert passed is True
    assert reward == 1.0
    assert timed_out is False
    assert gstatus == "graded"
    assert seen_grader_users == ["svc-tools-0"]
    assert len(chown_calls) == 2
    assert chown_calls[0] == (ws, 2001, 2002)
    assert chown_calls[1][1:] == (2001, 2002)


def test_harbor_from_sealed_release_refuses_missing_or_unverified_license(tmp_path: Path) -> None:
    """P2-A2: from_sealed_release must refuse missing/UNVERIFIED license instead of defaulting to Apache-2.0."""
    import json as _json
    import tarfile as _tarfile

    from fi.alk.bench.tau_world_sealing import _attach_world_checksums

    suite_dir = tmp_path / "custom_suite"
    _make_harbor_task(
        suite_dir,
        "t1",
        test_sh="#!/bin/sh\necho 1.0 > /logs/verifier/reward.txt\n",
    )
    runner = HarborBundleTaskRunner(benchmark_id="custom-harbor", upstream_source_path=suite_dir)
    sealed_dir = tmp_path / "sealed_custom"
    try:
        runner.seal_release_bundle(sealed_dir)
    finally:
        runner.close()

    # Rewrite environment_release.tar.gz stripping license from world_config.json (with valid checksums)
    env_tar = sealed_dir / "environment_release.tar.gz"
    files: dict[str, bytes] = {}
    with _tarfile.open(env_tar, "r:gz") as tf:
        for member in tf.getmembers():
            if member.isfile():
                fp = tf.extractfile(member)
                assert fp is not None
                files[member.name] = fp.read()
    wcfg = _json.loads(files["world/world_config.json"].decode("utf-8"))
    wcfg["license"] = ""
    files["world/world_config.json"] = (_json.dumps(wcfg, indent=2, sort_keys=True) + "\n").encode("utf-8")
    files.pop("world/manifest_checksums.json", None)
    _attach_world_checksums(files)
    _write_reproducible_tar_gz(env_tar, files)

    with pytest.raises(BenchError, match="missing or unverified license"):
        HarborBundleTaskRunner.from_sealed_release(
            env_tar,
            suite_archive=sealed_dir / "suite_release.tar.gz",
        )
