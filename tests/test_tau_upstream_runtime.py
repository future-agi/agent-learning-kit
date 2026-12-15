"""Comprehensive tests for T26 Phase A authentic upstream τ-bench & τ²-bench runtimes.

Verifies:
- Real upstream loading of τ-bench Retail (500 train / 20 dev / 115 test, 16 tools),
  τ-bench Airline (50 test, 14 tools), and τ²-bench Telecom (train=74 / test=40,
  full_total=2285, dual-control tools + env assertions) with ZERO ``litellm`` or
  ``tau_bench.envs.user`` imports.
- Strict HTTPS pinned archive allowlist, SHA-256 verification, decompression-bomb
  member/byte caps, traversal/symlink rejection, and per-user 0700 cache integrity.
- Cross-trial DB isolation, termination enforcement after ``transfer_to_human_agents``,
  raw JSON DB key-order preservation, and real wrong-action failure.
- Two-door ``TauWorldToolServer`` (Agent Door assistant-only, Controller Door
  Bearer-token authenticated for ``/reset``, ``/finalize``, ``/user/*``).
- Three-way isolation: ``reset()`` exposes NO user-simulator script or ground truth;
  ``AgentWorldFacade`` exposes NO verifier ground truth or user tools;
  ``user_simulator_brief()`` serves the user simulator separately.
- Two-archive ``(env_path, suite_path)`` boot with arbitrary MinIO-style filenames
  plus env-only boot using ``world/task_init/<slug>.json``.
- Exact ``tau2`` ``reward_basis`` gating, ``compare_with_tool_call``, no empty-evidence
  pass, hash-before-assertions capture order, and honest NL assertion grading.
- Independent upstream evaluator vs. hosted runner live parity + revision pinning +
  ``source_digest`` drift detection.
- Hosted dispatch (``AgentWorldFacade``, ``maybe_dispatch_benchmark_world``,
  ``STATUS_PENDING_GRADE``, ``error_reason``, and ``outbound.build_result_receipt``).
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import stat
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fi.alk.bench import (
    DB_HASH_ALGO_TAU2,
    DB_HASH_ALGO_TAU_BENCH,
    SOURCE_MODE_PINNED_ARCHIVE,
    SOURCE_MODE_UPSTREAM_CHECKOUT,
    TAU2_NL_JUDGE_PROMPT_DIGEST,
    VERIFICATION_MODE_LIVE_WORLD_REPLAY,
    VERIFICATION_MODE_PINNED_REPLAY,
    WORLD_RUNTIME_TAU2_BENCH,
    WORLD_RUNTIME_TAU_BENCH,
    AgentWorldFacade,
    BenchError,
    Tau2BenchWorldRunner,
    TauBenchWorldRunner,
    TauWorldToolServer,
    apply_parity_fix,
    clear_upstream_domain_cache,
    compute_official_benchmark_score,
    compute_tau2_db_hash,
    compute_tau_bench_expected_db_hash,
    compute_upstream_tau_bench_db_hash,
    grade_tau2_bench_task,
    grade_tau_bench_task,
    load_benchmark_world_runner,
    load_upstream_tau2_domain,
    load_upstream_tau_bench_domain,
    resolve_upstream_tau_source,
    safe_extract_tar_gz,
    safe_task_slug,
    seal_executable_benchmark_bundle,
    seal_public_benchmark_release,
    select_benchmark_tasks,
    unpack_executable_benchmark_release,
    verify_benchmark_parity,
)
from fi.alk.cli import main as cli_main
from fi.alk.harness.benchmark_world_dispatch import (
    dispatch_benchmark_world_trial,
    is_benchmark_world_release,
)
from fi.alk.harness.hosted_scheduler import (
    CallOutcome,
    ResultReceipt,
    maybe_dispatch_benchmark_world,
)
from fi.alk.harness.outbound import ScenarioStatus, build_result_receipt

# Exact allowlist of Platform HarnessBenchmarkTrialArtifactsSerializer fields (P0-1)
_PLATFORM_ALLOWED_ARTIFACT_KEYS = frozenset(
    {
        "final_db",
        "final_db_hash",
        "final_user_db",
        "user_db_hash",
        "db_hash_algorithm",
        "executed_actions",
        "actions_taken",
        "user_actions_taken",
        "tool_calls",
        "outputs",
        "assertion_results",
        "env_assertion_results",
        "nl_assertions_ungraded",
        "grading_status",
        "turns_used",
        "turns",
        "max_turns",
        "terminated",
        "task_id",
        "domain",
        "world_runtime",
        "upstream_revision",
        "pytest_exit_code",
        "failed_tests",
        "duration_seconds",
        "errored",
        "error_reason",
    }
)

_HELD_OUT_FORBIDDEN_KEYS = frozenset(
    {
        "expected_db_hash",
        "expected_user_db_hash",
        "gold_actions",
        "expected_outputs",
        "env_assertions",
        "nl_assertions",
    }
)
_USER_SIM_FORBIDDEN_IN_AGENT_KEYS = frozenset(
    {
        "instruction",
        "persona",
        "ticket",
        "user_tools",
    }
)


def _tau_bench_env_path() -> Path | None:
    raw = os.environ.get("ALK_TAU_BENCH_PATH", "").strip()
    if raw and Path(raw).is_dir():
        return Path(raw).resolve()
    return None


def _tau2_bench_env_path() -> Path | None:
    raw = os.environ.get("ALK_TAU2_BENCH_PATH", "").strip()
    if raw and Path(raw).is_dir():
        return Path(raw).resolve()
    return None


_SKIP_NO_TAU_BENCH = pytest.mark.skipif(
    _tau_bench_env_path() is None,
    reason="ALK_TAU_BENCH_PATH is not set to a local tau-bench checkout",
)
_SKIP_NO_TAU2_BENCH = pytest.mark.skipif(
    _tau2_bench_env_path() is None,
    reason="ALK_TAU2_BENCH_PATH is not set to a local tau2-bench checkout",
)


def _require_tau_bench() -> Path:
    path = _tau_bench_env_path()
    assert path is not None
    return path


def _require_tau2_bench() -> Path:
    path = _tau2_bench_env_path()
    assert path is not None
    return path


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    bearer_token: str | None = None,
) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers: dict[str, str] = {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if bearer_token is not None:
        headers["Authorization"] = f"Bearer {bearer_token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_status(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    bearer_token: str | None = None,
) -> int:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers: dict[str, str] = {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if bearer_token is not None:
        headers["Authorization"] = f"Bearer {bearer_token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def _assert_no_forbidden_keys(
    obj: Any,
    forbidden: frozenset[str],
    *,
    context: str,
) -> None:
    if isinstance(obj, dict):
        overlap = set(obj.keys()) & forbidden
        assert not overlap, f"forbidden keys {overlap} leaked in {context}"
        for k, v in obj.items():
            _assert_no_forbidden_keys(v, forbidden, context=f"{context}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_forbidden_keys(item, forbidden, context=f"{context}[{idx}]")


# --- 1. Security Tests: HTTPS Allowlist, Archive Caps & 0700 Cache Integrity ---------


def test_pinned_archive_strict_https_allowlist_sha256_and_secure_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unpinned branch URLs, HTTP URLs, query strings, and non-hex digests MUST fail closed
    for bad_url in (
        "http://github.com/sierra-research/tau-bench/archive/59a200c123456789012345678901234567890abc.tar.gz",
        "https://github.com/sierra-research/tau-bench/archive/refs/heads/main.tar.gz",
        "https://github.com/sierra-research/tau-bench/archive/refs/heads/master.tar.gz",
        "https://github.com/sierra-research/tau-bench/archive/main.tar.gz",
        "https://github.com/sierra-research/tau-bench/archive/master.zip",
        "https://github.com/sierra-research/tau-bench/archive/HEAD.tar.gz",
        "https://codeload.github.com/sierra-research/tau-bench/tar.gz/main",
        "https://codeload.github.com/sierra-research/tau-bench/zip/master",
        "https://codeload.github.com/sierra-research/tau-bench/tar.gz/HEAD",
        "https://github.com/sierra-research/tau-bench/archive/59a200c123456789012345678901234567890abc.tar.gz?token=abc",
    ):
        with pytest.raises(BenchError):
            resolve_upstream_tau_source(
                "tau-bench-retail",
                pinned_archive_url=bad_url,
                expected_sha256="a" * 64,
                cache_dir=tmp_path / "c1",
            )

    with pytest.raises(BenchError, match="expected_sha256"):
        resolve_upstream_tau_source(
            "tau-bench-retail",
            pinned_archive_url="https://github.com/sierra-research/tau-bench/archive/59a200c123456789012345678901234567890abc.tar.gz",
            expected_sha256="not-a-hex-digest",
            cache_dir=tmp_path / "c2",
        )

    # Build an in-memory valid pinned tarball and mock HTTPS urlopen
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        raw = b"# Retail Wiki\n"
        info = tarfile.TarInfo(
            "tau-bench-59a200c123456789012345678901234567890abc/tau_bench/envs/retail/wiki.md"
        )
        info.size = len(raw)
        tf.addfile(info, io.BytesIO(raw))
    archive_bytes = buf.getvalue()
    actual_sha = hashlib.sha256(archive_bytes).hexdigest()

    class _FakeResp(io.BytesIO):
        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            self.close()

    import fi.alk.bench.upstream_tau as _upstream_tau_mod

    monkeypatch.setattr(
        _upstream_tau_mod,
        "_open_pinned_https_url",
        lambda url, timeout=30: _FakeResp(archive_bytes),
    )
    pinned_url = (
        "https://github.com/sierra-research/tau-bench/archive/"
        "59a200c123456789012345678901234567890abc.tar.gz"
    )
    cache_dir = tmp_path / "secure_cache"

    # Wrong SHA-256 rejected
    with pytest.raises(BenchError, match="SHA-256 mismatch"):
        resolve_upstream_tau_source(
            "tau-bench-retail",
            pinned_archive_url=pinned_url,
            expected_sha256="0" * 64,
            cache_dir=cache_dir,
        )

    # Matching SHA-256 succeeds, creates 0700 cache, and verifies tree integrity on cache hit
    resolved = resolve_upstream_tau_source(
        "tau-bench-retail",
        pinned_archive_url=pinned_url,
        expected_sha256=f"sha256:{actual_sha}",
        cache_dir=cache_dir,
    )
    assert resolved is not None
    assert resolved.source_mode == SOURCE_MODE_PINNED_ARCHIVE
    assert resolved.source_digest == f"sha256:{actual_sha}"
    assert resolved.upstream_revision == "59a200c123456789012345678901234567890abc"
    assert stat.S_IMODE(os.lstat(cache_dir).st_mode) == 0o700

    # Tampering a cached file MUST fail closed on next cache hit!
    wiki_file = resolved.root_dir / "tau_bench" / "envs" / "retail" / "wiki.md"
    wiki_file.write_text("tampered", encoding="utf-8")
    with pytest.raises(BenchError, match="tree integrity mismatch"):
        resolve_upstream_tau_source(
            "tau-bench-retail",
            pinned_archive_url=pinned_url,
            expected_sha256=f"sha256:{actual_sha}",
            cache_dir=cache_dir,
        )

    # Pinned codeload.github.com 40-hex commit archive URL is allowed
    codeload_url = (
        "https://codeload.github.com/sierra-research/tau-bench/tar.gz/"
        "59a200c123456789012345678901234567890abc"
    )
    codeload_resolved = resolve_upstream_tau_source(
        "tau-bench-retail",
        pinned_archive_url=codeload_url,
        expected_sha256=f"sha256:{actual_sha}",
        cache_dir=tmp_path / "codeload_cache",
    )
    assert codeload_resolved is not None
    assert codeload_resolved.source_mode == SOURCE_MODE_PINNED_ARCHIVE
    assert (
        codeload_resolved.upstream_revision
        == "59a200c123456789012345678901234567890abc"
    )


def test_safe_extract_tar_rejects_traversal_symlinks_and_bomb_limits(
    tmp_path: Path,
) -> None:
    traversal_tar = tmp_path / "traversal.tar.gz"
    with tarfile.open(traversal_tar, "w:gz") as tf:
        raw = b"evil"
        info = tarfile.TarInfo("../evil.txt")
        info.size = len(raw)
        tf.addfile(info, io.BytesIO(raw))
    with pytest.raises(BenchError, match="traversal"):
        safe_extract_tar_gz(traversal_tar, tmp_path / "out_traversal")

    symlink_tar = tmp_path / "symlink.tar.gz"
    with tarfile.open(symlink_tar, "w:gz") as tf:
        info = tarfile.TarInfo("link_out")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    with pytest.raises(BenchError, match="symlink"):
        unpack_executable_benchmark_release(symlink_tar, tmp_path / "out_symlink")

    abs_tar = tmp_path / "abs.tar.gz"
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        with tarfile.open(fileobj=gz, mode="w") as tf:
            raw = b"abs"
            info = tarfile.TarInfo("/tmp/evil_abs.txt")
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    abs_tar.write_bytes(buf.getvalue())
    with pytest.raises(BenchError, match="absolute"):
        safe_extract_tar_gz(abs_tar, tmp_path / "out_abs")

    # Decompression-bomb member count & total-bytes caps
    bomb_tar = tmp_path / "bomb.tar.gz"
    with tarfile.open(bomb_tar, "w:gz") as tf:
        for i in range(5):
            raw = b"x" * 100
            info = tarfile.TarInfo(f"file_{i}.txt")
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    with pytest.raises(BenchError, match="member count"):
        safe_extract_tar_gz(bomb_tar, tmp_path / "out_members", max_members=3)
    with pytest.raises(BenchError, match="size"):
        safe_extract_tar_gz(bomb_tar, tmp_path / "out_bytes", max_total_bytes=200)


# --- 2. Pure Grader Tests: tau2 reward_basis, compare_with_tool_call & No Empty Pass -


def test_grade_tau2_exact_reward_basis_compare_args_and_no_empty_evidence_pass() -> (
    None
):
    # 1. ENV_ASSERTION-only task with NO expected env assertions matches upstream
    #    evaluator_env.py (c339866) and scores 1.0 (passed=True).
    empty_env = grade_tau2_bench_task(
        turns_used=2,
        max_turns=30,
        env_assertion_results={},
        reward_basis=("ENV_ASSERTION",),
    )
    assert empty_env.passed is True
    assert empty_env.reward == 1.0

    # 1b. With a matching DB hash and no env assertions, DB+ENV_ASSERTION passes
    db_plus_empty_env = grade_tau2_bench_task(
        expected_db_hash="abc123",
        final_db_hash="abc123",
        turns_used=2,
        max_turns=30,
        env_assertion_results={},
        reward_basis=("DB", "ENV_ASSERTION"),
    )
    assert db_plus_empty_env.passed is True
    assert db_plus_empty_env.reward == 1.0

    # 2. Expected env assertion keys AND expected count must ALL be present and True
    missing_key = grade_tau2_bench_task(
        turns_used=2,
        max_turns=30,
        env_assertion_results={"user:assert_speed#0": True},
        expected_env_assertion_keys=("user:assert_speed#0", "user:assert_mms#1"),
        reward_basis=("ENV_ASSERTION",),
    )
    assert missing_key.passed is False

    short_count = grade_tau2_bench_task(
        turns_used=2,
        max_turns=30,
        env_assertion_results={"user:assert_speed#0": True},
        expected_env_assertion_count=2,
        reward_basis=("ENV_ASSERTION",),
    )
    assert short_count.passed is False

    # 2b. Comma handling strips commas from haystack ONLY (matching upstream)
    comma_ok = grade_tau_bench_task(
        turns_used=1,
        max_turns=30,
        expected_db_hash="abc",
        final_db_hash="abc",
        db_hash_algorithm=DB_HASH_ALGO_TAU_BENCH,
        expected_outputs=("1000",),
        outputs=("Your total is $1,000 today.",),
    )
    assert comma_ok.passed is True
    comma_needle_strict = grade_tau_bench_task(
        turns_used=1,
        max_turns=30,
        expected_db_hash="abc",
        final_db_hash="abc",
        db_hash_algorithm=DB_HASH_ALGO_TAU_BENCH,
        expected_outputs=("1,000",),
        outputs=("Your total is $1,000 today.",),
    )
    assert comma_needle_strict.passed is False

    # 3. ACTION gating matches upstream tau2@c339866 Action.compare_with_tool_call
    #    (name + compare_args; no requestor filtering, no errored-call filtering!)
    req_action = {
        "name": "enable_roaming",
        "requestor": "assistant",
        "arguments": {"customer_id": "C1", "line_id": "L1", "note": "ignored"},
        "compare_args": ["customer_id", "line_id"],
    }
    # Errored tool call with matching compare_args matches upstream evaluator_action.py
    err_call = grade_tau2_bench_task(
        turns_used=1,
        max_turns=30,
        required_actions=(req_action,),
        executed_actions=(
            {
                "name": "enable_roaming",
                "requestor": "assistant",
                "arguments": {"customer_id": "C1", "line_id": "L1"},
                "error": True,
            },
        ),
        reward_basis=("ACTION",),
    )
    assert err_call.passed is True

    # Upstream compare_with_tool_call compares name + compare_args without requestor check
    other_req = grade_tau2_bench_task(
        turns_used=1,
        max_turns=30,
        required_actions=(req_action,),
        executed_actions=(
            {
                "name": "enable_roaming",
                "requestor": "user",
                "arguments": {"customer_id": "C1", "line_id": "L1"},
                "error": False,
            },
        ),
        reward_basis=("ACTION",),
    )
    assert other_req.passed is True

    # Mismatched compare_args MUST fail ACTION!
    wrong_args = grade_tau2_bench_task(
        turns_used=1,
        max_turns=30,
        required_actions=(req_action,),
        executed_actions=(
            {
                "name": "enable_roaming",
                "requestor": "assistant",
                "arguments": {"customer_id": "C1", "line_id": "L999"},
                "error": False,
            },
        ),
        reward_basis=("ACTION",),
    )
    assert wrong_args.passed is False

    # Matching requestor + compare_args (ignoring non-compared args) PASSES!
    ok_act = grade_tau2_bench_task(
        turns_used=1,
        max_turns=30,
        required_actions=(req_action,),
        executed_actions=(
            {
                "name": "enable_roaming",
                "requestor": "assistant",
                "arguments": {
                    "customer_id": "C1",
                    "line_id": "L1",
                    "note": "different",
                },
                "error": False,
            },
        ),
        reward_basis=("ACTION",),
    )
    assert ok_act.passed is True

    # 4. NL_ASSERTION NOT in reward_basis does NOT fail even if nl_assertions_ungraded=True
    no_nl_basis = grade_tau2_bench_task(
        turns_used=2,
        max_turns=30,
        env_assertion_results={"user:assert_speed#0": True},
        expected_env_assertion_keys=("user:assert_speed#0",),
        nl_assertions_ungraded=True,
        reward_basis=("ENV_ASSERTION",),
    )
    assert no_nl_basis.passed is True
    assert no_nl_basis.details["nl_assertions_ungraded"] is False


# --- 3. Authentic Upstream Loading + Zero litellm Dependency -------------------------


@_SKIP_NO_TAU_BENCH
def test_load_real_upstream_tau_bench_retail_and_airline_zero_litellm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tau_root = _require_tau_bench()
    # Block litellm imports completely during upstream loading (raises ModuleNotFoundError if imported)
    for mod_name in [
        k for k in list(sys.modules) if k == "litellm" or k.startswith("litellm.")
    ]:
        monkeypatch.delitem(sys.modules, mod_name, raising=False)
    monkeypatch.setitem(sys.modules, "litellm", None)  # type: ignore[arg-type]

    retail = load_upstream_tau_bench_domain(tau_root, "retail")
    assert retail.benchmark_id == "tau-bench-retail"
    assert retail.domain == "retail"
    assert retail.source.source_mode == SOURCE_MODE_UPSTREAM_CHECKOUT
    assert retail.split_counts == {"train": 500, "validation": 20, "test": 115}
    assert len(retail.tasks) == 635
    assert "retail_train_0" in retail.tasks_by_id
    assert "retail_dev_0" in retail.tasks_by_id
    assert "retail_test_0" in retail.tasks_by_id
    assert retail.task_aliases["retail-1"] == "retail_test_0"
    assert len(retail.tools) == 16
    assert set(retail.initial_db.keys()) == {"orders", "products", "users"}
    assert set(retail.initial_db_raw_files.keys()) == {
        "orders.json",
        "products.json",
        "users.json",
    }
    assert retail.initial_db_hash == compute_upstream_tau_bench_db_hash(
        retail.initial_db
    )

    airline = load_upstream_tau_bench_domain(tau_root, "airline")
    assert airline.benchmark_id == "tau-bench-airline"
    assert airline.split_counts == {"train": 0, "validation": 0, "test": 50}
    assert len(airline.tasks) == 50
    assert "airline_test_0" in airline.tasks_by_id
    assert airline.task_aliases["airline-1"] == "airline_test_0"
    assert len(airline.tools) == 14

    assert sys.modules.get("litellm") is None
    assert "tau_bench.envs.user" not in sys.modules


@_SKIP_NO_TAU2_BENCH
def test_load_real_upstream_tau2_telecom_splits_and_zero_litellm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tau2_root = _require_tau2_bench()
    # Block litellm imports completely during upstream loading (raises ModuleNotFoundError if imported)
    for mod_name in [
        k for k in list(sys.modules) if k == "litellm" or k.startswith("litellm.")
    ]:
        monkeypatch.delitem(sys.modules, mod_name, raising=False)
    monkeypatch.setitem(sys.modules, "litellm", None)  # type: ignore[arg-type]

    telecom = load_upstream_tau2_domain(tau2_root, "telecom")
    assert telecom.benchmark_id == "tau2-bench"
    assert telecom.domain == "telecom"
    assert telecom.split_counts == {"train": 74, "validation": 0, "test": 40}
    assert telecom.full_total == 2285
    assert len(telecom.base_task_ids) == 114
    assert len(telecom.agent_tools) >= 10
    assert len(telecom.user_tools) >= 10
    assert telecom.initial_user_db is not None
    assert telecom.initial_user_db_hash is not None
    assert telecom.initial_agent_db_hash == compute_tau2_db_hash(
        telecom.initial_agent_db
    )
    assert telecom.initial_user_db_hash == compute_tau2_db_hash(telecom.initial_user_db)
    assert all("tasks.json" not in k for k in telecom.bundle_files)
    assert sys.modules.get("litellm") is None


# --- 4. Isolation, Termination Enforcement, Mutations & Wrong-Action Failure -----------


@_SKIP_NO_TAU_BENCH
def test_tau_bench_reset_isolation_termination_enforcement_and_grading() -> None:
    tau_root = _require_tau_bench()
    retail = load_upstream_tau_bench_domain(tau_root, "retail")
    runner = TauBenchWorldRunner(retail, max_turns=30)

    mutating_names = {t.name for t in retail.tools if t.mutates_state}
    mut_task = next(
        t
        for t in retail.tasks
        if t.split == "test"
        and any(a["name"] in mutating_names for a in t.gold_actions)
        and compute_tau_bench_expected_db_hash(retail, t) != retail.initial_db_hash
    )
    expected_hash = compute_tau_bench_expected_db_hash(retail, mut_task)

    # Agent reset() MUST NOT expose user-simulator script OR held-out ground truth!
    obs1 = runner.reset(mut_task.task_id)
    _assert_no_forbidden_keys(
        obs1,
        _HELD_OUT_FORBIDDEN_KEYS | _USER_SIM_FORBIDDEN_IN_AGENT_KEYS,
        context="tau_bench.reset",
    )
    brief = runner.user_simulator_brief(mut_task.task_id)
    assert brief["instruction"] == mut_task.instruction

    # Execute gold actions -> exact DB hash match
    for action in mut_task.gold_actions:
        if action["name"] in ("respond", "transfer_to_human_agents"):
            continue
        res = runner.call_tool(action["name"], action["kwargs"])
        assert res["error"] is False
    artifacts1 = runner.finalize(agent_messages=mut_task.expected_outputs)
    assert artifacts1["final_db_hash"] == expected_hash
    assert artifacts1["final_db_hash"] != retail.initial_db_hash

    ok = grade_tau_bench_task(
        turns_used=artifacts1["turns_used"],
        max_turns=30,
        expected_db_hash=expected_hash,
        final_db_hash=artifacts1["final_db_hash"],
        db_hash_algorithm=DB_HASH_ALGO_TAU_BENCH,
        expected_outputs=mut_task.expected_outputs,
        outputs=artifacts1["outputs"],
    )
    assert ok.passed is True

    # Reset restores exact initial DB hash; transfer_to_human_agents terminates and blocks further calls!
    runner.reset(mut_task.task_id)
    assert runner.get_db_hash() == retail.initial_db_hash

    term_res = runner.call_tool(
        "transfer_to_human_agents", {"summary": "Escalating to specialist"}
    )
    assert term_res["done"] is True
    hash_at_term = runner.get_db_hash()
    mut_act = next(a for a in mut_task.gold_actions if a["name"] in mutating_names)
    refused = runner.call_tool(mut_act["name"], mut_act["kwargs"])
    assert refused["error"] is True
    assert refused["done"] is True
    assert runner.get_db_hash() == hash_at_term


# --- 5. Two-Door TauWorldToolServer Security & Dual-Control Separation ---------------


@_SKIP_NO_TAU2_BENCH
def test_two_door_tool_server_agent_isolation_and_controller_auth() -> None:
    tau2_root = _require_tau2_bench()
    telecom = load_upstream_tau2_domain(tau2_root, "telecom")
    runner = Tau2BenchWorldRunner(telecom, max_turns=30)

    # Default list_tools() is assistant-only; call_tool refuses user:* without requestor='user'
    agent_names = [t["function"]["name"] for t in runner.list_tools()]
    assert all(not n.startswith("user:") for n in agent_names)
    dual_task = telecom.tasks_by_id[telecom.base_task_ids[0]]
    runner.reset(dual_task.task_id)
    with pytest.raises(BenchError, match="refused"):
        runner.call_tool("user:check_status_bar", {})
    with pytest.raises(BenchError, match="agent cannot invoke"):
        runner.call_agent_tool("user:check_status_bar", {})

    with TauWorldToolServer(runner) as server:
        # Agent Door exposes assistant tools ONLY and rejects /reset, /finalize, /user/*, and user:* calls
        assert _http_json(f"{server.agent_base_url}/health")["door"] == "agent"
        tools_payload = _http_json(f"{server.agent_base_url}/tools")
        assert all(
            not t["function"]["name"].startswith("user:")
            for t in tools_payload["tools"]
        )
        assert (
            _http_status(
                f"{server.agent_base_url}/reset",
                method="POST",
                payload={"task_id": dual_task.task_id},
            )
            == 404
        )
        assert (
            _http_status(f"{server.agent_base_url}/finalize", method="POST", payload={})
            == 404
        )
        assert (
            _http_status(
                f"{server.agent_base_url}/tools/user:check_status_bar",
                method="POST",
                payload={"arguments": {}},
            )
            == 403
        )
        assert (
            _http_status(
                f"{server.agent_base_url}/tools/check_status_bar",
                method="POST",
                payload={"arguments": {}, "requestor": "user"},
            )
            == 403
        )
        assert (
            _http_status(
                f"{server.agent_base_url}/tools/check_status_bar",
                method="POST",
                payload={"arguments": {}, "requestor": "assistant"},
            )
            == 403
        )
        respond_ok = _http_json(
            f"{server.agent_base_url}/respond",
            method="POST",
            payload={"content": "Checking your status bar now."},
        )
        assert respond_ok["recorded"] is True
        assert respond_ok["done"] is False
        mcp_forbidden = _http_json(
            f"{server.agent_base_url}/mcp",
            method="POST",
            payload={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "user:check_status_bar", "arguments": {}},
            },
        )
        assert "error" in mcp_forbidden

        # Controller Door requires Bearer token (401 without, 200 with)
        assert (
            _http_status(
                f"{server.controller_base_url}/reset",
                method="POST",
                payload={"task_id": dual_task.task_id},
            )
            == 401
        )
        reset_obs = _http_json(
            f"{server.controller_base_url}/reset",
            method="POST",
            payload={"task_id": dual_task.task_id},
            bearer_token=server.controller_token,
        )
        _assert_no_forbidden_keys(
            reset_obs,
            _HELD_OUT_FORBIDDEN_KEYS | _USER_SIM_FORBIDDEN_IN_AGENT_KEYS,
            context="controller.reset",
        )
        user_tools = _http_json(
            f"{server.controller_base_url}/user/tools",
            bearer_token=server.controller_token,
        )
        assert any(
            t["function"]["name"].startswith("user:") for t in user_tools["tools"]
        )
        user_call = _http_json(
            f"{server.controller_base_url}/user/tools/check_status_bar",
            method="POST",
            payload={"arguments": {}},
            bearer_token=server.controller_token,
        )
        assert user_call["error"] is False
        brief = _http_json(
            f"{server.controller_base_url}/user/brief/{urllib.parse.quote(dual_task.task_id, safe='')}",
            bearer_token=server.controller_token,
        )
        assert brief["task_id"] == dual_task.task_id
        assert brief["instruction"]
        finalized = _http_json(
            f"{server.controller_base_url}/finalize",
            method="POST",
            payload={"agent_messages": []},
            bearer_token=server.controller_token,
        )
        assert "final_db_hash" in finalized
        assert isinstance(finalized["env_assertion_results"], dict)
        assert "env_assertion_checks" not in finalized
        # P0-1: finalize() MUST ONLY emit keys accepted by Platform HarnessBenchmarkTrialArtifactsSerializer!
        assert set(finalized.keys()) <= _PLATFORM_ALLOWED_ARTIFACT_KEYS
        assert "reward_basis" not in finalized

        # P1-9: ###STOP### in step_respond terminates episode and blocks subsequent tool calls
        runner.reset(dual_task.task_id)
        stop_resp = runner.step_respond("Issue resolved. ###STOP###")
        assert stop_resp["done"] is True
        after_stop = runner.call_agent_tool(
            "get_customer_by_phone", {"phone_number": "555-123-2002"}
        )
        assert after_stop["error"] is True
        assert after_stop["done"] is True


# --- 6. Two-Archive Boot, Env-Only Init, Revision Pinning & Hosted Dispatch ----------


@_SKIP_NO_TAU_BENCH
@_SKIP_NO_TAU2_BENCH
def test_two_archive_boot_env_only_tau2_and_revision_pinning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tau_root = _require_tau_bench()
    tau2_root = _require_tau2_bench()

    # P2-12: verify_benchmark_parity without explicit use_live_upstream or path MUST NOT silently switch via env var
    monkeypatch.setenv("ALK_TAU_BENCH_PATH", str(tau_root))
    pinned_only = verify_benchmark_parity("tau-bench-retail")
    assert pinned_only.verification_mode == VERIFICATION_MODE_PINNED_REPLAY

    # P1-11: thread-safe domain bundle cache returns cached instance until cleared
    clear_upstream_domain_cache()
    c1 = load_upstream_tau_bench_domain(tau_root, "retail")
    c2 = load_upstream_tau_bench_domain(tau_root, "retail")
    assert c1 is c2
    clear_upstream_domain_cache()

    # Revision mismatch fails closed unless allow_revision_mismatch=True
    with pytest.raises(BenchError, match="does not match requested revision"):
        verify_benchmark_parity(
            "tau-bench-retail",
            upstream_revision="14bf0ef",
            upstream_source_path=tau_root,
            sample_size=3,
        )

    # Matching pinned checkout revision succeeds with live parity!
    retail_parity = verify_benchmark_parity(
        "tau-bench-retail",
        upstream_revision="59a200c",
        upstream_source_path=tau_root,
        sample_size=4,
    )
    assert retail_parity.verification_mode == VERIFICATION_MODE_LIVE_WORLD_REPLAY
    assert retail_parity.is_matched is True

    # Low max_turns mismatch -> Raise limit to match -> 100% live parity
    low_parity = verify_benchmark_parity(
        "tau-bench-retail",
        upstream_revision="59a200c",
        runtime_config={"max_turns": 2},
        upstream_source_path=tau_root,
        sample_size=4,
    )
    assert low_parity.is_matched is False
    assert low_parity.mismatch is not None
    assert low_parity.mismatch.fix_action == "raise_limit_to_match"
    fixed_cfg = apply_parity_fix(
        "tau-bench-retail", {"max_turns": 2}, low_parity.mismatch
    )
    assert fixed_cfg["max_turns"] == 30

    # Seal tau2-bench Telecom two-archive bundle and rename archives to MinIO-style <digest>.tar.gz
    tau2_bundle = load_upstream_tau2_domain(tau2_root, "telecom")
    tau2_parity = verify_benchmark_parity(
        "tau2-bench",
        upstream_revision="c339866",
        upstream_source_path=tau2_root,
        sample_size=3,
    )
    assert tau2_parity.is_matched is True
    tau2_sel = select_benchmark_tasks(
        "tau2-bench",
        mode="subset",
        selected_task_ids=["telecom-1", "telecom-2"],
    )
    tau2_release = seal_public_benchmark_release(
        "tau2-bench",
        parity_report=tau2_parity,
        upstream_revision="c339866",
        task_selection=tau2_sel,
        upstream_source_path=tau2_root,
    )
    assert tau2_release.world_runtime == WORLD_RUNTIME_TAU2_BENCH
    sealed_dir = tmp_path / "sealed_tau2"
    meta = seal_executable_benchmark_bundle(
        tau2_release,
        tau2_bundle,
        sealed_dir,
        parity_proof=tau2_parity.to_dict(),
    )

    # Verify exact P0-2 sealed archive layout separation
    with tarfile.open(meta["environment_release"], "r:gz") as env_tf:
        env_names = set(env_tf.getnames())
    assert "scenarios/index.json" in env_names
    assert any(n.endswith("/scenario.json") for n in env_names)
    assert any(n.endswith("/world_init.json") for n in env_names)
    assert not any(n.startswith("user_simulator/") for n in env_names)
    assert not any(n.startswith("verifier/") for n in env_names)

    with tarfile.open(meta["suite_release"], "r:gz") as suite_tf:
        suite_names = set(suite_tf.getnames())
    assert "user_simulator/index.json" in suite_names
    assert any(n.startswith("user_simulator/scenarios/") for n in suite_names)
    assert "verifier/index.json" in suite_names
    assert any(n.startswith("verifier/scenarios/") for n in suite_names)

    # Rename to arbitrary MinIO-style digest filenames to prove two-archive boot works anywhere
    env_minio = tmp_path / "sha256_env_abc123.tar.gz"
    suite_minio = tmp_path / "sha256_suite_def456.tar.gz"
    env_minio.write_bytes(Path(meta["environment_release"]).read_bytes())
    suite_minio.write_bytes(Path(meta["suite_release"]).read_bytes())

    # Clear env vars so ZERO external repo checkout is reachable
    monkeypatch.delenv("ALK_TAU_BENCH_PATH", raising=False)
    monkeypatch.delenv("ALK_TAU2_BENCH_PATH", raising=False)

    # 1) Env-only boot (NO suite archive / NO verifier ground truth!) initializes task via scenarios/<slug>/world_init.json
    env_only_runner = load_benchmark_world_runner(env_minio)
    assert isinstance(env_only_runner, Tau2BenchWorldRunner)
    try:
        obs = env_only_runner.reset("telecom-1")
        _assert_no_forbidden_keys(
            obs,
            _HELD_OUT_FORBIDDEN_KEYS | _USER_SIM_FORBIDDEN_IN_AGENT_KEYS,
            context="tau2.env_only.reset",
        )
        assert env_only_runner.call_user_tool("check_status_bar", {})["error"] is False
    finally:
        env_only_runner.close()

    # 2) Two-archive boot (supporting BOTH suite_archive= and suite_path= alias!)
    two_arch_runner = load_benchmark_world_runner(env_minio, suite_archive=suite_minio)
    assert isinstance(two_arch_runner, Tau2BenchWorldRunner)
    try:
        tid = "telecom-1"
        two_arch_runner.reset(tid)
        gt = two_arch_runner.expected_ground_truth(tid)
        for act in gt["gold_actions"]:
            if act["requestor"] == "user":
                two_arch_runner.call_user_tool(act["name"], act["arguments"])
            else:
                two_arch_runner.call_agent_tool(act["name"], act["arguments"])
        art = two_arch_runner.finalize()
        assert set(art.keys()) <= _PLATFORM_ALLOWED_ARTIFACT_KEYS
        assert isinstance(art["env_assertion_results"], dict)
        assert "env_assertion_checks" not in art
        grade = grade_tau2_bench_task(
            turns_used=art["turns_used"],
            max_turns=30,
            expected_db_hash=gt["expected_db_hash"],
            final_db_hash=art["final_db_hash"],
            expected_user_db_hash=gt["expected_user_db_hash"],
            final_user_db_hash=art["user_db_hash"],
            db_hash_algorithm=DB_HASH_ALGO_TAU2,
            required_actions=gt["gold_actions"],
            executed_actions=art["tool_calls"],
            env_assertion_results=art["env_assertion_results"],
            expected_env_assertion_keys=gt["expected_env_assertion_keys"],
            reward_basis=gt["reward_basis"],
        )
        assert grade.passed is True
        score = compute_official_benchmark_score(
            tau2_release, {"telecom-1": [grade] * 4}
        )
        assert score.score == 1.0
    finally:
        two_arch_runner.close()

    # 2b) tau2 Airline tasks have nl_assertions but NL_ASSERTION is NOT in reward_basis -> MUST be "graded" (NOT "partial"!)
    t2_airline = load_upstream_tau2_domain(tau2_root, "airline")
    airline_task = next(
        t
        for t in t2_airline.tasks
        if t.nl_assertions and "NL_ASSERTION" not in t.reward_basis
    )
    airline_runner = Tau2BenchWorldRunner(t2_airline, max_turns=30)
    airline_runner.reset(airline_task.task_id)
    airline_art = airline_runner.finalize(agent_messages=("Done.",))
    assert airline_art["nl_assertions_ungraded"] is False
    assert airline_art["grading_status"] == "graded"

    # 3) Honest NL assertion grading on real tau2 retail task with NL_ASSERTION in reward_basis
    t2_retail = load_upstream_tau2_domain(tau2_root, "retail")
    nl_task = next(
        t
        for t in t2_retail.tasks
        if "NL_ASSERTION" in t.reward_basis and len(t.nl_assertions) >= 1
    )
    no_judge_runner = Tau2BenchWorldRunner(t2_retail, max_turns=30)
    no_judge_runner.reset(nl_task.task_id)
    ungraded_art = no_judge_runner.finalize(agent_messages=("Done.",))
    assert ungraded_art["nl_assertions_ungraded"] is True
    assert ungraded_art["grading_status"] == "partial"

    seen_judge: dict[str, Any] = {}

    def _stub_nl_judge(**kwargs: Any) -> dict[str, bool]:
        seen_judge.update(kwargs)
        return {a: True for a in kwargs["nl_assertions"]}

    judged_runner = Tau2BenchWorldRunner(
        t2_retail, max_turns=30, nl_judge=_stub_nl_judge
    )
    judged_runner.reset(nl_task.task_id)
    judged_art = judged_runner.finalize(agent_messages=("All completed.",))
    assert judged_art["nl_assertions_ungraded"] is False
    assert judged_art["grading_status"] == "graded"
    assert seen_judge["judge_model_id"] == "gpt-4.1-2025-04-14"
    assert seen_judge["temperature"] == 0.0
    assert seen_judge["seed"] == 42
    assert seen_judge["judge_prompt_digest"] == TAU2_NL_JUDGE_PROMPT_DIGEST


# --- 7. Hosted Dispatch (AgentWorldFacade, Pending Grading, Outbound Receipt) --------


@_SKIP_NO_TAU_BENCH
def test_hosted_dispatch_facade_isolation_and_outbound_receipt_forwarding(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tau_root = _require_tau_bench()
    assert safe_task_slug("[mobile_data]a|b").startswith("mobile_data")

    # Verify outbound build_result_receipt byte-for-byte omission vs inclusion of benchmark_artifacts
    plain_wire = build_result_receipt(
        job_id="job-1",
        attempt_id="att-1",
        attempt_number=1,
        scenario_key="sc-1",
        scenario_id="sid-1",
        scenario_attempt=1,
        world_index=0,
        status=ScenarioStatus.PASSED,
        sub_goals=[],
        evaluations=[],
        call=None,
        failure=None,
    )
    assert "benchmark_artifacts" not in plain_wire

    bench_wire = build_result_receipt(
        job_id="job-1",
        attempt_id="att-1",
        attempt_number=1,
        scenario_key="retail_test_0",
        scenario_id="sid-1",
        scenario_attempt=1,
        world_index=0,
        status=ScenarioStatus.PASSED,
        sub_goals=[],
        evaluations=[],
        call=None,
        failure=None,
        benchmark_artifacts={"task_id": "retail_test_0", "final_db_hash": "a" * 64},
    )
    assert bench_wire["benchmark_artifacts"]["task_id"] == "retail_test_0"

    bundle_dir = tmp_path / "cli_bundle"
    rc = cli_main(
        [
            "bench",
            "import-public",
            "tau-bench-retail",
            "--revision",
            "59a200c",
            "--upstream-source",
            str(tau_root),
            "--bundle-dir",
            str(bundle_dir),
            "--mode",
            "subset",
            "--subset-size",
            "3",
            "--json",
        ]
    )
    assert rc == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload["world_runtime"] == WORLD_RUNTIME_TAU_BENCH
    assert is_benchmark_world_release(bundle_dir) is True

    # Verify driver receives AgentWorldFacade (NEVER raw runner!) and neutral pending_grading status
    def _driver(
        world: Any,
        observation: dict[str, Any],
        *,
        tool_server_url: str | None = None,
    ) -> dict[str, Any]:
        assert isinstance(world, AgentWorldFacade)
        assert not hasattr(world, "expected_ground_truth")
        assert not hasattr(world, "reset")
        assert not hasattr(world, "finalize")
        assert not hasattr(world, "user_simulator_brief")
        assert tool_server_url is not None
        _assert_no_forbidden_keys(
            observation,
            _HELD_OUT_FORBIDDEN_KEYS | _USER_SIM_FORBIDDEN_IN_AGENT_KEYS,
            context="dispatch.observation",
        )
        res = world.call_tool("calculate", {"expression": "10 + 5"})
        assert res["error"] is False
        return {"agent_messages": [f"Computed {res['result']}"]}

    trial = maybe_dispatch_benchmark_world(
        bundle_dir,
        "retail_test_0",
        _driver,
        expose_http_tool_door=True,
    )
    assert trial is not None
    assert trial["errored"] is False
    assert trial["error_reason"] is None
    assert isinstance(trial["call_outcome"], CallOutcome)
    assert isinstance(trial["receipt"], ResultReceipt)
    # With sibling suite_release.tar.gz present, trusted controller grades post-exit and emits
    # official benchmark_verdict (NEVER hardcoded "passed"!) compatible with outbound.build_result_receipt!
    receipt = trial["receipt"]
    assert receipt.benchmark_verdict is not None
    assert receipt.benchmark_verdict["grader_kind"] == "tau_bench_db_hash"
    assert receipt.status in ("passed", "failed")
    assert len(receipt.sub_goals) == 1
    assert receipt.sub_goals[0].name == "benchmark_grade"
    assert receipt.sub_goals[0].judged is True
    assert receipt.sub_goals[0].held is receipt.benchmark_verdict["passed"]
    payload = receipt.to_payload()
    assert payload["status"] == receipt.status
    assert payload["benchmark_verdict"] == receipt.benchmark_verdict
    assert payload["benchmark_artifacts"]["task_id"] == "retail_test_0"
    assert "final_db" not in payload["benchmark_artifacts"]
    assert set(payload["benchmark_artifacts"].keys()) <= _PLATFORM_ALLOWED_ARTIFACT_KEYS

    wire = build_result_receipt(
        job_id="00000000-0000-0000-0000-000000000001",
        attempt_id="00000000-0000-0000-0000-000000000002",
        attempt_number=1,
        scenario_key=receipt.scenario_key,
        scenario_id="00000000-0000-0000-0000-000000000003",
        scenario_attempt=1,
        world_index=receipt.world_index,
        status=ScenarioStatus(receipt.status),
        sub_goals=payload["sub_goals"],
        evaluations=[],
        call=payload["call"],
        failure=payload["failure"],
        reason=receipt.reason,
        benchmark_artifacts=receipt.benchmark_artifacts,
        benchmark_verdict=receipt.benchmark_verdict,
    )
    assert wire["status"] == receipt.status
    assert wire["benchmark_artifacts"]["task_id"] == "retail_test_0"
    assert wire["benchmark_verdict"]["grader_kind"] == "tau_bench_db_hash"

    # Driver exception -> errored receipt with error_reason (not "error") & non-null failure
    def _crashing_driver(world: Any, observation: dict[str, Any]) -> None:
        raise RuntimeError("agent crashed")

    err_trial = dispatch_benchmark_world_trial(
        bundle_dir,
        "retail_test_0",
        _crashing_driver,
    )
    assert err_trial["errored"] is True
    assert err_trial["error_reason"] == "agent crashed"
    assert err_trial["benchmark_artifacts"]["error_reason"] == "agent crashed"
    assert "error" not in err_trial["benchmark_artifacts"]
    assert (
        set(err_trial["benchmark_artifacts"].keys()) <= _PLATFORM_ALLOWED_ARTIFACT_KEYS
    )
    assert err_trial["receipt"].status == "errored"
    assert err_trial["receipt"].failure is not None
    assert err_trial["receipt"].failure.domain == "agent"
    assert err_trial["receipt"].failure.stage == "running"


def test_driver_missing_receipt_validates_in_outbound() -> None:
    """P0-B: Driver-missing receipt uses valid HarnessStage ('running') and validates in outbound."""
    from fi.alk.harness.hosted_scheduler import ReceiptFailure, ResultReceipt
    from fi.alk.harness.outbound import ScenarioStatus, build_result_receipt

    receipt = ResultReceipt(
        scenario_key="retail_test_0",
        scenario_id="00000000-0000-0000-0000-000000000003",
        scenario_attempt=1,
        world_index=0,
        status="errored",
        sub_goals=(),
        evaluations=(),
        call=None,
        failure=ReceiptFailure(
            domain="environment",
            stage="running",
            code="benchmark_agent_driver_missing",
            message="benchmark_agent_driver is required to execute benchmark world releases",
        ),
        reason="benchmark_agent_driver not configured",
        benchmark_artifacts={
            "task_id": "retail_test_0",
            "errored": True,
            "error_reason": "benchmark_agent_driver not configured",
            "turns_used": 0,
            "turns": 0,
            "outputs": [],
            "tool_calls": [],
        },
    )
    payload = receipt.to_payload()
    wire = build_result_receipt(
        job_id="00000000-0000-0000-0000-000000000001",
        attempt_id="00000000-0000-0000-0000-000000000002",
        attempt_number=1,
        scenario_key=receipt.scenario_key,
        scenario_id=receipt.scenario_id,
        scenario_attempt=1,
        world_index=0,
        status=ScenarioStatus(receipt.status),
        sub_goals=[],
        evaluations=[],
        call=None,
        failure=payload["failure"],
        reason=receipt.reason,
        benchmark_artifacts=receipt.benchmark_artifacts,
    )
    assert wire["status"] == "errored"
    assert wire["failure"]["stage"] == "running"


def test_tool_exception_returns_error_without_marking_trial_errored() -> None:
    """P1-9: Unexpected tool exceptions return 'Error: ...' without setting errored=True."""
    from fi.alk.bench.upstream_tau import (
        LoadedTauBenchDomain,
        ResolvedUpstreamSource,
        UpstreamTaskSpec,
        UpstreamToolSpec,
    )

    def _boom_tool(data: dict[str, Any], **kwargs: Any) -> str:
        raise RuntimeError("boom inside tool")

    task = UpstreamTaskSpec(
        task_id="synthetic_0",
        upstream_index=0,
        split="test",
        user_id="u1",
        instruction="Call boom.",
        domain="retail",
        gold_actions=(),
        expected_outputs=(),
    )
    bundle = LoadedTauBenchDomain(
        benchmark_id="tau-bench-retail",
        domain="retail",
        source=ResolvedUpstreamSource(
            root_dir=Path("."),
            source_mode="upstream_checkout",
            upstream_revision="59a200c",
            source_digest="sha256:" + "a" * 64,
            repo_kind="tau_bench",
        ),
        wiki="wiki",
        rules=(),
        initial_db={"orders": {}},
        initial_db_hash="0" * 64,
        tools=(
            UpstreamToolSpec(
                name="boom_tool",
                description="boom",
                parameters={"type": "object", "properties": {}},
                openai_schema={
                    "type": "function",
                    "function": {"name": "boom_tool", "parameters": {"type": "object"}},
                },
                mutates_state=False,
            ),
        ),
        tool_handlers={"boom_tool": _boom_tool},
        terminate_tools=("transfer_to_human_agents",),
        tasks=(task,),
        tasks_by_id={"synthetic_0": task},
        split_counts={"train": 0, "validation": 0, "test": 1},
    )
    runner = TauBenchWorldRunner(bundle, max_turns=5)
    runner.reset("synthetic_0")
    res = runner.call_tool("boom_tool", {})
    assert res["error"] is True
    assert "Error: boom inside tool" in res["result"]
    artifacts = runner.finalize()
    assert artifacts["errored"] is False


def test_hosted_benchmark_agent_driver_valid_runtime_and_call_outcome(
    tmp_path: Path,
) -> None:
    """P0-A + P1-new (non-skipped): dispatch_benchmark_world_trial + build_hosted_benchmark_agent_driver
    end-to-end on a synthetic sealed bundle, plus fail-closed tau2 user_simulator check."""
    import hashlib

    from fi.alk.harness.benchmark_world_dispatch import (
        build_hosted_benchmark_agent_driver,
        dispatch_benchmark_world_trial,
    )
    from fi.alk.harness.hosted_scheduler import CallOutcome
    from fi.alk.harness.outbound import ScenarioStatus, build_result_receipt
    from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeEndpoint

    # Build a minimal sealed tau_bench_world directory with valid manifest_checksums.json
    bundle_dir = tmp_path / "synthetic_tau_bundle"
    (bundle_dir / "world" / "initial_db").mkdir(parents=True)
    (bundle_dir / "world" / "tools").mkdir(parents=True)
    (bundle_dir / "scenarios" / "synthetic_0").mkdir(parents=True)

    tool_src = (
        "from tau_bench.envs.tool import Tool\n"
        "class PingTool(Tool):\n"
        "    @staticmethod\n"
        "    def invoke(data, order_id='1'):\n"
        "        data['orders'][order_id] = 'cancelled'\n"
        "        return 'ok'\n"
        "    @staticmethod\n"
        "    def get_info():\n"
        "        return {'type':'function','function':{'name':'ping_tool','parameters':{'type':'object','properties':{'order_id':{'type':'string'}}}}}\n"
    )
    (bundle_dir / "world" / "wiki.md").write_text("# Wiki\n", encoding="utf-8")
    (bundle_dir / "world" / "rules.json").write_text("[]\n", encoding="utf-8")
    (bundle_dir / "world" / "initial_db" / "orders.json").write_text(
        '{"1": "pending"}\n', encoding="utf-8"
    )
    (bundle_dir / "world" / "tools" / "ping_tool.py").write_text(
        tool_src, encoding="utf-8"
    )
    (bundle_dir / "world" / "world_config.json").write_text(
        json.dumps(
            {
                "world_runtime": "tau_bench_world",
                "domain": "retail",
                "upstream_revision": "59a200c",
                "db_hash_algorithm": "tau_bench_consistent_hash",
                "terminate_tools": ["transfer_to_human_agents"],
                "max_turns": 10,
            }
        ),
        encoding="utf-8",
    )
    checksums = {}
    for fpath in sorted((bundle_dir / "world").rglob("*")):
        if fpath.is_file():
            rel = fpath.relative_to(bundle_dir).as_posix()
            checksums[rel] = "sha256:" + hashlib.sha256(fpath.read_bytes()).hexdigest()
    (bundle_dir / "world" / "manifest_checksums.json").write_text(
        json.dumps(checksums, indent=2, sort_keys=True), encoding="utf-8"
    )
    (bundle_dir / "release.json").write_text(
        json.dumps(
            {
                "world_runtime": "tau_bench_world",
                "benchmark_id": "tau-bench-retail",
                "upstream_revision": "59a200c",
            }
        ),
        encoding="utf-8",
    )
    (bundle_dir / "scenarios" / "synthetic_0" / "scenario.json").write_text(
        json.dumps({"task_id": "synthetic_0", "domain": "retail", "split": "test"}),
        encoding="utf-8",
    )

    captured: dict[str, Any] = {}

    class _FakeHostedCallRunner:
        async def run(self, scenario: Any, runtime: EnvironmentRuntime) -> CallOutcome:
            assert isinstance(runtime, EnvironmentRuntime)
            assert isinstance(runtime.endpoints["world_mcp"], RuntimeEndpoint)
            assert isinstance(runtime.endpoints["world_door"], RuntimeEndpoint)
            assert isinstance(runtime.endpoints["tool_proxy"], RuntimeEndpoint)
            captured["world_mcp"] = runtime.endpoints["world_mcp"].address
            captured["world_door"] = runtime.endpoints["world_door"].address
            return CallOutcome(
                calls=(),
                turns=1,
                started_at="2026-12-03T00:00:00Z",
                ended_at="2026-12-03T00:00:01Z",
                duration_ms=1000,
                messages=("Order #W123 cancelled.",),
            )

    driver = build_hosted_benchmark_agent_driver(
        _FakeHostedCallRunner(), agent_instructions="Be helpful."
    )
    dispatched = dispatch_benchmark_world_trial(
        bundle_dir,
        "synthetic_0",
        driver,
        expose_http_tool_door=True,
    )
    assert dispatched["errored"] is False
    assert captured["world_mcp"].startswith("http://127.0.0.1:")
    assert captured["world_mcp"].endswith("/mcp")
    assert captured["world_door"].startswith("http://127.0.0.1:")
    assert dispatched["benchmark_artifacts"]["outputs"] == ["Order #W123 cancelled."]
    receipt = dispatched["receipt"]
    payload = receipt.to_payload()
    wire = build_result_receipt(
        job_id="00000000-0000-0000-0000-000000000020",
        attempt_id="00000000-0000-0000-0000-000000000021",
        attempt_number=1,
        scenario_key=receipt.scenario_key,
        scenario_id="00000000-0000-0000-0000-000000000022",
        scenario_attempt=1,
        world_index=0,
        status=ScenarioStatus(receipt.status),
        sub_goals=payload["sub_goals"],
        evaluations=[],
        call=payload["call"],
        failure=None,
        reason=receipt.reason,
        benchmark_artifacts=receipt.benchmark_artifacts,
    )
    assert wire["status"] == "pending_grade"


@_SKIP_NO_TAU2_BENCH
def test_hosted_driver_bridge_and_tau2_user_simulator_channel(
    tmp_path: Path,
) -> None:
    """P0-A + P1-new: build_hosted_benchmark_agent_driver + Controller Door user_simulator_driver."""
    from fi.alk.harness.benchmark_world_dispatch import (
        build_hosted_benchmark_agent_driver,
        dispatch_benchmark_world_trial,
    )
    from fi.alk.harness.outbound import ScenarioStatus, build_result_receipt

    tau2_root = _require_tau2_bench()
    bundle = load_upstream_tau2_domain(tau2_root, "telecom")
    task = bundle.tasks_by_id[bundle.base_task_ids[0]]
    parity = verify_benchmark_parity(
        "tau2-bench",
        upstream_revision="c339866",
        upstream_source_path=tau2_root,
        sample_size=2,
    )
    bundle_dir = tmp_path / "tau2_hosted_bundle"
    selection = select_benchmark_tasks(
        "tau2-bench", mode="subset", selected_task_ids=["telecom-1"]
    )
    seal_public_benchmark_release(
        "tau2-bench",
        parity_report=parity,
        upstream_revision="c339866",
        task_selection=selection,
        bundle_output_dir=bundle_dir,
        upstream_source_path=tau2_root,
    )

    seen_agent_endpoints: dict[str, Any] = {}
    seen_user_channel: dict[str, Any] = {}

    class _FakeHostedCallRunner:
        async def run(self, scenario: Any, runtime: Any) -> dict[str, Any]:
            seen_agent_endpoints.update(runtime.endpoints)
            return {"outputs": ["Please toggle roaming on your phone."]}

    agent_driver = build_hosted_benchmark_agent_driver(_FakeHostedCallRunner())

    def _user_sim(
        *,
        controller_base_url: str | None,
        controller_token: str | None,
        user_brief: dict[str, Any] | None,
        user_tools: list[dict[str, Any]],
        call_user_tool: Any,
        agent_messages: list[str],
    ) -> None:
        seen_user_channel["has_token"] = bool(controller_token)
        seen_user_channel["has_url"] = bool(controller_base_url)
        seen_user_channel["brief_task_id"] = (user_brief or {}).get("task_id")
        seen_user_channel["user_tools_count"] = len(user_tools)
        seen_user_channel["agent_messages"] = agent_messages
        call_user_tool("check_status_bar", {})

    dispatched = dispatch_benchmark_world_trial(
        bundle_dir / "environment_release.tar.gz",
        task.task_id,
        agent_driver,
        suite_path=bundle_dir / "suite_release.tar.gz",
        user_simulator_driver=_user_sim,
        expose_http_tool_door=True,
    )
    assert dispatched["errored"] is False
    assert seen_agent_endpoints["world_door"].address.startswith("http://127.0.0.1:")
    assert seen_agent_endpoints["world_mcp"].address.endswith("/mcp")
    assert seen_user_channel["has_token"] is True
    assert seen_user_channel["has_url"] is True
    assert seen_user_channel["brief_task_id"] == task.task_id
    assert seen_user_channel["user_tools_count"] > 0

    # Fail-closed check: hosted tau2 run without user_simulator_driver MUST fail closed!
    no_sim = dispatch_benchmark_world_trial(
        bundle_dir / "environment_release.tar.gz",
        task.task_id,
        agent_driver,
        suite_path=bundle_dir / "suite_release.tar.gz",
        user_simulator_driver=None,
        require_user_simulator_for_tau2=True,
    )
    assert no_sim["errored"] is True
    assert no_sim["receipt"].failure is not None
    assert no_sim["receipt"].failure.code == "tau2_user_simulator_not_configured"
    receipt = dispatched["receipt"]
    assert receipt.benchmark_verdict is not None
    assert receipt.benchmark_verdict["grader_kind"] == "tau2_dual_control"
    assert receipt.status in ("passed", "failed", "errored")
    payload = receipt.to_payload()
    wire = build_result_receipt(
        job_id="00000000-0000-0000-0000-000000000010",
        attempt_id="00000000-0000-0000-0000-000000000011",
        attempt_number=1,
        scenario_key=receipt.scenario_key,
        scenario_id="00000000-0000-0000-0000-000000000012",
        scenario_attempt=1,
        world_index=0,
        status=ScenarioStatus(receipt.status),
        sub_goals=payload["sub_goals"],
        evaluations=[],
        call=payload["call"],
        failure=payload["failure"],
        reason=receipt.reason,
        benchmark_artifacts=receipt.benchmark_artifacts,
        benchmark_verdict=receipt.benchmark_verdict,
    )
    assert wire["status"] == receipt.status
    assert wire["benchmark_verdict"]["grader_kind"] == "tau2_dual_control"


def _write_synthetic_tau2_sealed_env(tmp_path: Path) -> tuple[Path, str]:
    """Build a minimal offline tau2 sealed environment tarball with manifest_checksums."""
    from fi.alk.bench.tau_world_sealing import (
        _attach_world_checksums,
        _write_reproducible_tar_gz,
    )

    files: dict[str, bytes] = {
        "world/world_config.json": json.dumps(
            {
                "world_runtime": WORLD_RUNTIME_TAU2_BENCH,
                "benchmark_id": "tau2-bench",
                "domain": "telecom",
                "upstream_revision": "c339866",
                "db_hash_algorithm": "tau2_dict_hash",
                "default_max_turns": 15,
            }
        ).encode("utf-8"),
        "world/policy.md": b"Synthetic telecom policy.",
        "world/tau2_bundle/src/tau2/data_model/tasks.py": (
            "from dataclasses import dataclass, field\n"
            "from enum import Enum\n"
            "from typing import Any\n"
            "class RewardType(str, Enum):\n"
            "    DB = 'DB'\n"
            "    COMMUNICATE = 'COMMUNICATE'\n"
            "@dataclass\n"
            "class Action:\n"
            "    action_id: str = ''\n"
            "    requestor: str = 'assistant'\n"
            "    name: str = ''\n"
            "    arguments: dict[str, Any] = field(default_factory=dict)\n"
            "    @classmethod\n"
            "    def model_validate(cls, data: dict[str, Any]) -> 'Action':\n"
            "        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})\n"
            "@dataclass\n"
            "class EnvFunctionCall:\n"
            "    env_type: str = 'assistant'\n"
            "    func_name: str = ''\n"
            "    arguments: dict[str, Any] = field(default_factory=dict)\n"
            "    @classmethod\n"
            "    def model_validate(cls, data: dict[str, Any]) -> 'EnvFunctionCall':\n"
            "        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})\n"
            "@dataclass\n"
            "class EnvAssertion:\n"
            "    env_type: str = 'assistant'\n"
            "    func_name: str = ''\n"
            "    arguments: dict[str, Any] = field(default_factory=dict)\n"
            "    @classmethod\n"
            "    def model_validate(cls, data: dict[str, Any]) -> 'EnvAssertion':\n"
            "        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})\n"
            "@dataclass\n"
            "class InitializationData:\n"
            "    agent_data: dict[str, Any] | None = None\n"
            "    user_data: dict[str, Any] | None = None\n"
            "    @classmethod\n"
            "    def model_validate(cls, data: dict[str, Any]) -> 'InitializationData':\n"
            "        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})\n"
            "@dataclass\n"
            "class Task:\n"
            "    id: str = ''\n"
        ).encode("utf-8"),
        "world/tau2_bundle/src/tau2/data_model/message.py": (
            "from dataclasses import dataclass, field\n"
            "from typing import Any\n"
            "@dataclass\n"
            "class ToolCall:\n"
            "    id: str = ''\n"
            "    name: str = ''\n"
            "    arguments: dict[str, Any] = field(default_factory=dict)\n"
            "    requestor: str = 'assistant'\n"
            "@dataclass\n"
            "class AssistantMessage:\n"
            "    role: str = 'assistant'\n"
            "    content: str | None = None\n"
            "    tool_calls: list[ToolCall] | None = None\n"
            "@dataclass\n"
            "class UserMessage:\n"
            "    role: str = 'user'\n"
            "    content: str | None = None\n"
            "    tool_calls: list[ToolCall] | None = None\n"
            "@dataclass\n"
            "class ToolMessage:\n"
            "    id: str = ''\n"
            "    role: str = 'tool'\n"
            "    content: str = ''\n"
            "    requestor: str = 'assistant'\n"
            "    error: bool = False\n"
            "@dataclass\n"
            "class SystemMessage:\n"
            "    role: str = 'system'\n"
            "    content: str = ''\n"
        ).encode("utf-8"),
        "world/tau2_bundle/src/tau2/domains/telecom/environment.py": (
            "import copy\n"
            "import hashlib\n"
            "import json\n"
            "class _FakeTool:\n"
            "    def __init__(self, name: str):\n"
            "        self.name = name\n"
            "        self.short_desc = f'tool {name}'\n"
            "        self.openai_schema = {\n"
            "            'type': 'function',\n"
            "            'function': {\n"
            "                'name': name,\n"
            "                'description': f'tool {name}',\n"
            "                'parameters': {'type': 'object', 'properties': {}},\n"
            "            },\n"
            "        }\n"
            "class _FakeToolkit:\n"
            "    def __init__(self, db: dict, tool_name: str):\n"
            "        self.db = db\n"
            "        self._tools = {tool_name: _FakeTool(tool_name)}\n"
            "    def get_tools(self):\n"
            "        return dict(self._tools)\n"
            "    def tool_mutates_state(self, name: str) -> bool:\n"
            "        return name != 'check_line'\n"
            "class _FakeEnv:\n"
            "    def __init__(self, db: dict, user_db: dict, solo_mode: bool = False):\n"
            "        self.tools = _FakeToolkit(db, 'check_line')\n"
            "        self.user_tools = _FakeToolkit(user_db, 'toggle_roaming')\n"
            "        self.solo_mode = solo_mode\n"
            "    def get_policy(self) -> str:\n"
            "        return 'Synthetic telecom policy.'\n"
            "    def set_state(self, initialization_data=None, initialization_actions=None, message_history=None):\n"
            "        if initialization_data and initialization_data.agent_data:\n"
            "            self.tools.db.update(initialization_data.agent_data)\n"
            "    def make_tool_call(self, name: str, requestor: str = 'assistant', **kwargs):\n"
            "        if requestor == 'user' and name == 'toggle_roaming':\n"
            "            self.user_tools.db['roaming'] = bool(kwargs.get('enabled', True))\n"
            "            return {'roaming': self.user_tools.db['roaming']}\n"
            "        if requestor == 'assistant' and name == 'check_line':\n"
            "            return {'status': self.tools.db.get('line_status', 'ok')}\n"
            "        raise ValueError(f'unknown tool {requestor}:{name}')\n"
            "    def sync_tools(self):\n"
            "        return None\n"
            "    def to_json_str(self, obj) -> str:\n"
            "        return json.dumps(obj, sort_keys=True)\n"
            "    def get_db_hash(self) -> str:\n"
            "        return hashlib.sha256(json.dumps(self.tools.db, sort_keys=True).encode()).hexdigest()\n"
            "    def get_user_db_hash(self) -> str:\n"
            "        return hashlib.sha256(json.dumps(self.user_tools.db, sort_keys=True).encode()).hexdigest()\n"
            "    def run_env_assertion(self, assertion, raise_assertion_error: bool = False) -> bool:\n"
            "        return True\n"
            "def get_environment(db=None, user_db=None, solo_mode: bool = False):\n"
            "    return _FakeEnv(\n"
            "        copy.deepcopy(db) if db is not None else {'line_status': 'active'},\n"
            "        copy.deepcopy(user_db) if user_db is not None else {'roaming': False},\n"
            "        solo_mode=solo_mode,\n"
            "    )\n"
        ).encode("utf-8"),
        "world/tau2_bundle/data/tau2/domains/telecom/policy.md": b"Synthetic telecom policy.",
        "scenarios/index.json": json.dumps({"tasks": ["syn_t2_0"]}).encode("utf-8"),
        "scenarios/syn_t2_0/scenario.json": json.dumps(
            {"task_id": "syn_t2_0", "domain": "telecom", "split": "test"}
        ).encode("utf-8"),
        "scenarios/syn_t2_0/world_init.json": json.dumps(
            {
                "task_id": "syn_t2_0",
                "initial_state": {
                    "initialization_data": {"agent_data": {"line_status": "ready"}}
                },
            }
        ).encode("utf-8"),
    }
    _attach_world_checksums(files)
    env_tar = tmp_path / "tau2_env_release.tar.gz"
    digest = _write_reproducible_tar_gz(env_tar, files)
    return env_tar, digest


def test_tau2_runtime_handles_and_standalone_sealed_boot_offline(
    tmp_path: Path,
) -> None:
    """P0-A + P2-2 (NON-skipped offline): _load_tau2_runtime_handles returns Action,
    Tau2BenchWorldRunner boots standalone from env tarball with expected_env_digest,
    unlisted .pyc/.so fail closed, and dispatch contains boot failures cleanly."""
    from fi.alk.bench.tau_world_runner import (
        Tau2BenchWorldRunner,
        _verify_sealed_release_integrity,
    )
    from fi.alk.bench.tau_world_sealing import unpack_executable_benchmark_release
    from fi.alk.harness.benchmark_world_dispatch import dispatch_benchmark_world_trial

    env_tar, env_digest = _write_synthetic_tau2_sealed_env(tmp_path)

    # 1. Exact digest passes and boots standalone without any suite archive
    runner = Tau2BenchWorldRunner.from_sealed_release(
        env_tar, expected_env_digest=env_digest, load_verifier=False
    )
    try:
        obs = runner.reset("syn_t2_0")
        assert obs["task_id"] == "syn_t2_0"
        assert "Action" in runner._tau2_models
        res = runner.call_tool("check_line", {})
        assert res["error"] is False
        assert '"ready"' in res["result"]
        user_res = runner.call_user_tool("toggle_roaming", {"enabled": True})
        assert user_res["error"] is False
        artifacts = runner.finalize(agent_messages=["Done."])
        assert artifacts["errored"] is False
        assert artifacts["final_db_hash"]
    finally:
        runner.close()

    # 2. Wrong expected_env_digest fails closed BEFORE unpacking
    with pytest.raises(BenchError, match="digest mismatch"):
        Tau2BenchWorldRunner.from_sealed_release(
            env_tar,
            expected_env_digest="sha256:" + "0" * 64,
            load_verifier=False,
        )

    # 3. Unlisted .pyc or .so inside world/ fails closed
    unpacked = tmp_path / "unpacked_tamper"
    unpack_executable_benchmark_release(env_tar, unpacked)
    (unpacked / "world" / "evil.pyc").write_bytes(b"\x00\x00")
    with pytest.raises(BenchError, match="unlisted executable/code file"):
        _verify_sealed_release_integrity(unpacked)
    (unpacked / "world" / "evil.pyc").unlink()
    (unpacked / "world" / "evil.so").write_bytes(b"\x7fELF")
    with pytest.raises(BenchError, match="unlisted executable/code file"):
        _verify_sealed_release_integrity(unpacked)

    # 4. Boot failure inside dispatch_benchmark_world_trial returns contained errored receipt
    bad_tar = tmp_path / "missing_env.tar.gz"
    boot_err = dispatch_benchmark_world_trial(
        bad_tar, "syn_t2_0", lambda facade, obs: None
    )
    assert boot_err["errored"] is True
    assert boot_err["receipt"].status == "errored"
    assert boot_err["receipt"].failure is not None
    assert boot_err["receipt"].failure.stage == "running"


def test_non_object_arguments_rejected_cleanly_on_runner_and_http_server() -> None:
    """P2-8 (NON-skipped offline): non-object arguments raise BenchError on runner
    and return HTTP 400 / JSON-RPC -32602 on TauWorldToolServer without dropping connections."""
    from fi.alk.bench.upstream_tau import (
        LoadedTauBenchDomain,
        ResolvedUpstreamSource,
        UpstreamTaskSpec,
        UpstreamToolSpec,
    )

    def _echo_tool(data: dict[str, Any], value: str = "") -> str:
        return value

    task = UpstreamTaskSpec(
        task_id="arg_check_0",
        upstream_index=0,
        split="test",
        user_id="u1",
        instruction="Echo.",
        domain="retail",
        gold_actions=(),
        expected_outputs=(),
    )
    bundle = LoadedTauBenchDomain(
        benchmark_id="tau-bench-retail",
        domain="retail",
        source=ResolvedUpstreamSource(
            root_dir=Path("."),
            source_mode="upstream_checkout",
            upstream_revision="59a200c",
            source_digest="sha256:" + "b" * 64,
            repo_kind="tau_bench",
        ),
        wiki="wiki",
        rules=(),
        initial_db={"orders": {}},
        initial_db_hash="0" * 64,
        tools=(
            UpstreamToolSpec(
                name="echo",
                description="echo",
                parameters={"type": "object", "properties": {}},
                openai_schema={
                    "type": "function",
                    "function": {"name": "echo", "parameters": {"type": "object"}},
                },
                mutates_state=False,
            ),
        ),
        tool_handlers={"echo": _echo_tool},
        terminate_tools=("transfer_to_human_agents",),
        tasks=(task,),
        tasks_by_id={"arg_check_0": task},
        split_counts={"train": 0, "validation": 0, "test": 1},
    )
    runner = TauBenchWorldRunner(bundle, max_turns=5)
    runner.reset("arg_check_0")

    with pytest.raises(BenchError, match="must be a JSON object/mapping"):
        runner.call_tool("echo", ["not", "a", "dict"])  # type: ignore[arg-type]

    with TauWorldToolServer(runner) as server:
        # HTTP /tools/echo with list arguments -> clean HTTP 400
        req = urllib.request.Request(
            f"{server.agent_base_url}/tools/echo",
            data=json.dumps({"arguments": ["bad"]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=5)
        assert exc_info.value.code == 400

        # MCP tools/call with list arguments -> clean JSON-RPC -32602
        mcp_req = urllib.request.Request(
            f"{server.agent_base_url}/mcp",
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "echo", "arguments": ["bad"]},
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(mcp_req, timeout=5) as resp:
            mcp_payload = json.loads(resp.read().decode("utf-8"))
        assert mcp_payload["error"]["code"] == -32602


def test_dirty_git_checkout_fails_closed_and_ignores_ds_store(tmp_path: Path) -> None:
    """P1-C (NON-skipped offline): dirty benchmark git checkout fails closed unless allow_dirty=True."""
    import subprocess

    repo = tmp_path / "tau_repo"
    retail_dir = repo / "tau_bench" / "envs" / "retail"
    (retail_dir / "data").mkdir(parents=True)
    (retail_dir / "tools").mkdir(parents=True)
    (retail_dir / "wiki.md").write_text("clean wiki\n", encoding="utf-8")
    (retail_dir / "tasks_test.py").write_text("TASKS_TEST = []\n", encoding="utf-8")
    (retail_dir / "data" / "orders.json").write_text("{}", encoding="utf-8")
    (retail_dir / "data" / "products.json").write_text("{}", encoding="utf-8")
    (retail_dir / "data" / "users.json").write_text("{}", encoding="utf-8")

    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Test"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "add", "."], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )

    # Ignored .DS_Store must NOT fail closed
    (retail_dir / ".DS_Store").write_bytes(b"mac")
    clean = resolve_upstream_tau_source("tau-bench-retail", upstream_source_path=repo)
    assert clean is not None
    assert clean.is_dirty is False
    assert clean.dirty_files == ()

    # Real benchmark edit MUST fail closed when allow_dirty=False
    (retail_dir / "wiki.md").write_text("tampered wiki\n", encoding="utf-8")
    with pytest.raises(BenchError, match="uncommitted benchmark changes"):
        resolve_upstream_tau_source("tau-bench-retail", upstream_source_path=repo)

    allowed = resolve_upstream_tau_source(
        "tau-bench-retail", upstream_source_path=repo, allow_dirty=True
    )
    assert allowed is not None
    assert allowed.is_dirty is True
    assert "tau_bench/envs/retail/wiki.md" in allowed.dirty_files


def test_outbound_benchmark_artifacts_narrow_redaction_preserves_replay_data() -> None:
    """P2-4 (NON-skipped offline): outbound redacts real secrets in benchmark_artifacts
    WITHOUT corrupting URL query strings or ordinary benchmark tool arguments/outputs."""
    from fi.alk.harness.outbound import ScenarioStatus, build_result_receipt

    wire = build_result_receipt(
        job_id="00000000-0000-0000-0000-000000000030",
        attempt_id="00000000-0000-0000-0000-000000000031",
        attempt_number=1,
        scenario_key="retail_test_0",
        scenario_id="00000000-0000-0000-0000-000000000032",
        scenario_attempt=1,
        world_index=0,
        status=ScenarioStatus.PENDING_GRADE,
        sub_goals=[],
        evaluations=[],
        call=None,
        failure=None,
        reason="pending_platform_grading",
        extra_secret_values=("super_vault_secret_12345",),
        benchmark_artifacts={
            "task_id": "retail_test_0",
            "tool_calls": [
                {
                    "name": "fetch_order",
                    "arguments": {
                        "url": "https://shop.example/orders?order_id=W123&page=2",
                        "note": "customer requested password reset confirmation",
                        "leaked_key": "sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz",
                        "leaked_bearer": "Authorization: Bearer tok_1234567890abcdef",
                        "leaked_vault": "val=super_vault_secret_12345",
                    },
                    "result": "ok",
                }
            ],
            "outputs": [
                "Track at https://shop.example/track?code=ABC99&lang=en",
            ],
        },
    )
    args = wire["benchmark_artifacts"]["tool_calls"][0]["arguments"]
    assert args["url"] == "https://shop.example/orders?order_id=W123&page=2"
    assert args["note"] == "customer requested password reset confirmation"
    assert "sk-proj-" not in args["leaked_key"]
    assert "tok_1234567890abcdef" not in args["leaked_bearer"]
    assert "super_vault_secret_12345" not in args["leaked_vault"]
    assert (
        wire["benchmark_artifacts"]["outputs"][0]
        == "Track at https://shop.example/track?code=ABC99&lang=en"
    )


def test_hosted_scheduler_benchmark_world_e2e_happy_and_missing_driver(
    tmp_path: Path,
) -> None:
    """P1-A (NON-skipped offline): End-to-end HostedScheduler -> dispatch_benchmark_world_trial
    -> OutboundAdapter.receipt (build_result_receipt) for both happy path (agent + user sim)
    and missing-driver failure path."""
    import asyncio

    from fi.alk.harness.hosted_scheduler import (
        HostedScheduler,
        Scenario,
        _ScenarioContext,
    )
    from fi.alk.harness.outbound import ScenarioStatus, build_result_receipt

    env_tar, _ = _write_synthetic_tau2_sealed_env(tmp_path)

    emitted_wires: list[dict[str, Any]] = []

    class _RecordingOutbound:
        def scenario_started(self, **kwargs: Any) -> dict[str, Any]:
            return {"type": "scenario_started", **kwargs}

        def receipt(self, rec: Any) -> dict[str, Any]:
            payload = rec.to_payload()
            wire = build_result_receipt(
                job_id="00000000-0000-0000-0000-000000000040",
                attempt_id="00000000-0000-0000-0000-000000000041",
                attempt_number=1,
                scenario_key=rec.scenario_key,
                scenario_id=rec.scenario_id,
                scenario_attempt=rec.scenario_attempt,
                world_index=rec.world_index,
                status=ScenarioStatus(rec.status),
                sub_goals=payload["sub_goals"],
                evaluations=payload["evaluations"],
                call=payload["call"],
                failure=payload["failure"],
                reason=rec.reason,
                benchmark_artifacts=rec.benchmark_artifacts,
            )
            emitted_wires.append(wire)
            return wire

        async def emit(self, event: Any) -> None:
            return None

    class _FakeScenario:
        scenario_key = "syn_t2_0"
        scenario_id = "00000000-0000-0000-0000-000000000042"
        prompt = "Check my line."
        sub_goals: tuple[Any, ...] = ()
        requires_tool_evidence = False
        call_execution_id: str | None = None

        def setup(self, world: Any) -> object:
            return None

        def ready(self, world: Any) -> object:
            return None

    scenario: Scenario = _FakeScenario()

    seen_sim: dict[str, Any] = {}

    def _agent_driver(facade: AgentWorldFacade, obs: dict[str, Any]) -> dict[str, Any]:
        assert isinstance(facade, AgentWorldFacade)
        facade.call_tool("check_line", {})
        return {"agent_messages": ["Your line is ready."]}

    def _user_sim(
        *,
        controller_base_url: str | None,
        controller_token: str | None,
        call_user_tool: Any,
    ) -> None:
        seen_sim["url"] = controller_base_url
        seen_sim["token"] = controller_token
        call_user_tool("toggle_roaming", {"enabled": True})

    # (a) Happy path through HostedScheduler -> build_result_receipt
    outbound = _RecordingOutbound()
    scheduler = HostedScheduler(
        pool=None,  # type: ignore[arg-type]
        world_factory=None,  # type: ignore[arg-type]
        call_runner=None,  # type: ignore[arg-type]
        outbound=outbound,  # type: ignore[arg-type]
        job_seed=1,
        benchmark_release_path=env_tar,
        benchmark_agent_driver=_agent_driver,
        benchmark_user_simulator_driver=_user_sim,
    )
    happy_abort_holder: list[Any] = [None]
    happy_receipt = asyncio.run(
        scheduler._run_benchmark_world_scenario(
            scenario,
            attempt=1,
            abort_holder=happy_abort_holder,
            context=_ScenarioContext(),
        )
    )
    assert happy_abort_holder == [None]
    assert happy_receipt is not None
    assert happy_receipt.status == "pending_grade"
    assert seen_sim["url"] and seen_sim["url"].startswith("http://127.0.0.1:")
    assert seen_sim["token"]
    assert len(emitted_wires) == 1
    assert emitted_wires[0]["status"] == "pending_grade"
    assert emitted_wires[0]["benchmark_artifacts"]["task_id"] == "syn_t2_0"

    # (b) Missing-driver failure path -> valid errored wire receipt with stage="running"
    emitted_wires.clear()
    scheduler_missing = HostedScheduler(
        pool=None,  # type: ignore[arg-type]
        world_factory=None,  # type: ignore[arg-type]
        call_runner=None,  # type: ignore[arg-type]
        outbound=outbound,  # type: ignore[arg-type]
        job_seed=1,
        benchmark_release_path=env_tar,
        benchmark_agent_driver=None,
    )
    err_receipt = asyncio.run(
        scheduler_missing._run_benchmark_world_scenario(
            scenario,
            attempt=1,
            abort_holder=[None],
            context=_ScenarioContext(),
        )
    )
    assert err_receipt is not None
    assert err_receipt.status == "errored"
    assert err_receipt.failure is not None
    assert err_receipt.failure.stage == "running"
    assert len(emitted_wires) == 1
    assert emitted_wires[0]["status"] == "errored"
    assert emitted_wires[0]["failure"]["stage"] == "running"


def _local_tau2_extended_checkout() -> Path | None:
    env_path = _tau2_bench_env_path()
    if env_path is not None:
        return env_path
    parents = Path(__file__).resolve().parents
    for idx in (2, 3):
        if idx < len(parents):
            candidate = parents[idx] / "tau2-bench"
            if (candidate / "data" / "tau2" / "domains" / "banking_knowledge").is_dir():
                return candidate.resolve()
    return None


_SKIP_NO_TAU2_EXTENDED = pytest.mark.skipif(
    _local_tau2_extended_checkout() is None,
    reason="local tau2-bench checkout (c339866) not present",
)


@_SKIP_NO_TAU2_EXTENDED
@pytest.mark.parametrize(
    ("benchmark_id", "domain", "expected_total", "expected_train", "expected_test"),
    [
        ("tau2-bench-retail", "retail", 114, 74, 40),
        ("tau2-bench-airline", "airline", 50, 30, 20),
        ("tau2-bench-banking-knowledge", "banking_knowledge", 97, 0, 97),
    ],
)
def test_tau2_extended_domains_live_parity_seal_and_trusted_dispatch(
    tmp_path: Path,
    benchmark_id: str,
    domain: str,
    expected_total: int,
    expected_train: int,
    expected_test: int,
) -> None:
    """Real upstream τ²-bench retail, airline, and banking_knowledge (grep_only) end-to-end test."""
    from fi.alk.bench import execute_parity_action, execute_seal_action

    tau2_path = _local_tau2_extended_checkout()
    assert tau2_path is not None
    clear_upstream_domain_cache()

    bundle = load_upstream_tau2_domain(tau2_path, domain=domain)  # type: ignore[arg-type]
    assert bundle.benchmark_id == benchmark_id
    assert bundle.domain == domain
    assert len(bundle.tasks) >= expected_total
    if expected_train > 0:
        assert bundle.split_counts.get("train", 0) == expected_train
        assert bundle.split_counts.get("test", 0) == expected_test
    else:
        assert len(bundle.base_task_ids) == expected_test

    # 1. Live upstream parity verification against real tau2.evaluator
    parity_res = execute_parity_action(
        {
            "action": "parity",
            "benchmark_id": benchmark_id,
            "upstream_source_path": str(tau2_path),
            "sample_size": 2,
            "allow_revision_mismatch": True,
        }
    )
    assert parity_res["status"] == "completed"
    assert parity_res["verification_mode"] == VERIFICATION_MODE_LIVE_WORLD_REPLAY
    assert parity_res["world_runtime"] == WORLD_RUNTIME_TAU2_BENCH
    report = parity_res["parity_report"]
    assert report["is_matched"] is True
    assert report["known_failure_matched"] is True
    assert report["matched"] == report["total"] >= 2

    # Pick a task that has concrete gold actions for real tool execution verification
    sample_task = next(
        (
            t
            for t in bundle.tasks
            if t.gold_actions
            and (not bundle.base_task_ids or t.task_id in bundle.base_task_ids)
        ),
        bundle.tasks[0],
    )

    # 2. Seal reproducible environment_release.tar.gz + suite_release.tar.gz
    seal_dir = tmp_path / f"sealed_{domain}"
    seal_res = execute_seal_action(
        {
            "action": "seal",
            "benchmark_id": benchmark_id,
            "upstream_source_path": str(tau2_path),
            "expected_source_digest": parity_res["source_digest"],
            "parity_summary": report,
            "selected_task_ids": [sample_task.task_id],
            "allow_revision_mismatch": True,
        },
        seal_dir,
    )
    assert seal_res["status"] == "completed"
    env_tar = seal_dir / seal_res["environment_archive"]
    suite_tar = seal_dir / seal_res["suite_archive"]
    assert env_tar.is_file()
    assert suite_tar.is_file()

    # Verify strict archive isolation: zero verifier/ files inside environment_release.tar.gz
    with tarfile.open(env_tar, mode="r:*") as tf:
        env_names = set(tf.getnames())
    assert not any(n.startswith("verifier/") for n in env_names)
    assert "world/manifest_checksums.json" in env_names

    # 3. Boot runner purely from env_tar with load_verifier=False (ZERO checkout needed!)
    runner = load_benchmark_world_runner(env_tar, load_verifier=False)
    try:
        assert isinstance(runner, Tau2BenchWorldRunner)
        assert runner.domain == domain
        assert runner.benchmark_id == benchmark_id
        obs = runner.reset(sample_task.task_id)
        assert obs["task_id"] == sample_task.task_id
        assert obs["tools"]
        with pytest.raises(BenchError, match="not loaded"):
            runner.expected_ground_truth(sample_task.task_id)
    finally:
        runner.close()

    # 4. Run full trusted controller dispatch with real gold tool calls -> trusted verdict
    gold_actions = list(sample_task.gold_actions)
    expected_outputs = list(sample_task.expected_outputs)
    nl_assertions = list(sample_task.nl_assertions)

    def _gold_driver(facade: AgentWorldFacade, obs: dict[str, Any]) -> dict[str, Any]:
        assert not hasattr(facade, "_runner")
        for act in gold_actions:
            if str(act.get("requestor") or "assistant") != "user":
                facade.call_tool(str(act["name"]), dict(act.get("arguments") or {}))
        return {"agent_messages": expected_outputs}

    def _user_sim(
        *,
        call_user_tool: Any,
        **_: Any,
    ) -> None:
        for act in gold_actions:
            if str(act.get("requestor") or "assistant") == "user":
                call_user_tool(str(act["name"]), dict(act.get("arguments") or {}))

    def _stub_nl_judge(nl_assertions: Any, outputs: Any, **_: Any) -> dict[str, bool]:
        return {str(a): True for a in nl_assertions}

    trial = dispatch_benchmark_world_trial(
        env_tar,
        sample_task.task_id,
        _gold_driver,
        suite_archive=suite_tar,
        user_simulator_driver=_user_sim
        if any(str(a.get("requestor") or "assistant") == "user" for a in gold_actions)
        else None,
        nl_judge=_stub_nl_judge if nl_assertions else None,
    )
    verdict = trial["benchmark_verdict"]
    assert verdict is not None
    assert verdict["grader_kind"] == "tau2_dual_control"
    assert verdict["benchmark_id"] == benchmark_id
    assert verdict["errored"] is False
    assert verdict["grading_status"] == "graded"
    assert verdict["passed"] is True
    assert trial["receipt"].status == "passed"
