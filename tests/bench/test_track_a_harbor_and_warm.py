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
    TEMPLATE_DIR_PREFIX,
    WorkspaceTemplateCache,
)
from fi.alk.bench.runners.container_shell import (
    ContainerShellTaskRunner,
    _ShellTaskDefinition,
)
from fi.alk.bench.runners.harbor_bundle import (
    UNSERVED_IMAGE_REQUIRED,
    UNSERVED_VERIFIER_CREDENTIALS,
    HarborBundleTaskRunner,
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
    (tdir / "solution" / "patch.diff").write_text("--- a\n+++ b\n", encoding="utf-8")
    return tdir


# --- Warm Workspace Cache (W-1..W-7) -------------------------------------------------


def test_warm_workspace_cache_hit_isolation_lru_oversize_and_fail_open(tmp_path: Path) -> None:
    cache = WorkspaceTemplateCache(max_tasks=2, max_bytes=128 * 1024)
    try:
        assert cache.root is not None
        assert stat.S_IMODE(cache.root.stat().st_mode) == 0o700
        assert TEMPLATE_DIR_PREFIX in cache.root.name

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
        # Mutate ws1 like an agent would
        (ws1 / "agent_dirty.txt").write_text("dirty", encoding="utf-8")

        # Second episode gets fresh dir & template hit with zero re-hydration (W-1)
        ws2 = tmp_path / "ws2"
        ws2.mkdir()
        assert cache.materialize(ws2, task_id="t1", world_init={"a": 1}, hydrate=_hydrate) is True
        assert hydrate_calls == 1
        assert (ws2 / "hello.txt").read_text(encoding="utf-8") == "clean-state"
        assert not (ws2 / "agent_dirty.txt").exists()

        # Corrupt cached tar -> fail open to cold hydration (W-5)
        cached_tar = next(cache.root.glob("*.tar.gz"))
        cached_tar.write_bytes(b"corrupted-tar-data")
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
        small_cache = WorkspaceTemplateCache(max_tasks=4, max_bytes=1024)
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
        root_before = cache.root
        cache.close()
        assert root_before is not None and not root_before.exists()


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

        # S-7: bash blocks referencing the warm template cache prefix!
        blocked = runner.call_tool("bash", {"command": "ls /tmp/alk_bench_wstmpl_abc"})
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
    )
    # Task 2: Dockerfile WITHOUT setup.tar.gz -> unserved (bench_image_required, S-18)
    _make_harbor_task(
        suite_dir,
        "needs-image",
        dockerfile="FROM leanprover/lean4:latest\n",
        test_sh="#!/bin/sh\necho 1 > /logs/verifier/reward.txt\n",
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
