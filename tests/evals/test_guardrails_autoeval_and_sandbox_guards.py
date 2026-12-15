"""Unit tests for sandbox root init, RegexScanner validation, AutoEval fail-closed behavior, APIKeyAuth isolation, and guardrail backends."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from fi._alk_internal.api.auth import APIKeyAuth
from fi.alk.harness.sandbox_server import LocalSandbox
from fi.evals.autoeval.config import AutoEvalConfig, EvalConfig, ScannerConfig
from fi.evals.autoeval.pipeline import AutoEvalPipeline, register_eval_class
from fi.evals.guardrails.backends.generic_llm import (
    SAFETY_SYSTEM_PROMPT,
    GenericLLMGuardBackend,
)
from fi.evals.guardrails.config import GuardrailModel, RailType
from fi.evals.guardrails.scanners.regex import RegexScanner


def test_local_sandbox_allows_concurrent_start_on_same_secret_root(tmp_path):
    secret_root = tmp_path / "secret-files"
    s1 = LocalSandbox(root=tmp_path / "r1", secret_file_root=secret_root)
    # Pre-create pending/jobs to simulate concurrent worker initialization
    (secret_root / "pending").mkdir(parents=True, exist_ok=True)
    (secret_root / "jobs").mkdir(parents=True, exist_ok=True)
    s2 = LocalSandbox(root=tmp_path / "r2", secret_file_root=secret_root)
    assert s1.secret_files_root == s2.secret_files_root
    assert (secret_root / "pending").is_dir()
    assert (secret_root / "jobs").is_dir()


def test_regex_scanner_rejects_unknown_pattern_name_and_blocks_valid_patterns():
    with pytest.raises(ValueError, match="Unknown regex pattern"):
        RegexScanner(patterns=["phone", "credit_card_number"])

    # Empty builder via RegexScanner() + add_pattern() remains supported
    builder = RegexScanner()
    assert builder.patterns == []

    scanner = RegexScanner(patterns=["credit_card", "phone_us"])
    res = scanner.scan("Call me at 415-555-0199")
    assert res.passed is False


def test_autoeval_rejects_empty_regex_scanner_unknown_eval_and_raising_eval():
    cfg_empty_regex = AutoEvalConfig(
        name="empty-regex",
        scanners=[ScannerConfig(name="RegexScanner", action="block", params={})],
    )
    pipe_empty = AutoEvalPipeline(cfg_empty_regex)
    with pytest.raises(ValueError, match="RegexScanner"):
        pipe_empty._build_scanner_pipeline()

    cfg_unknown_eval = AutoEvalConfig(
        name="unknown-eval",
        evaluations=[EvalConfig(name="faithfullness_typo_xyz", threshold=0.9)],
    )
    pipe_unknown = AutoEvalPipeline(cfg_unknown_eval)
    with pytest.raises(ValueError, match="unknown evaluation"):
        pipe_unknown._build_evaluator()

    class _BoomEval:
        def __init__(self, **_kwargs):
            raise RuntimeError("boom")

    register_eval_class("_TestBoomEval", _BoomEval)
    cfg_boom = AutoEvalConfig(
        name="boom-eval",
        evaluations=[EvalConfig(name="_TestBoomEval", threshold=0.9)],
    )
    pipe_boom = AutoEvalPipeline(cfg_boom)
    with pytest.raises(ValueError, match="could not be built"):
        pipe_boom._build_evaluator()


def test_autoeval_treats_errored_metric_with_none_score_as_failed():
    cfg = AutoEvalConfig(
        name="metric-fail",
        evaluations=[EvalConfig(name="faithfulness", threshold=0.5)],
    )
    pipe = AutoEvalPipeline(cfg)
    with (
        patch.object(pipe, "_is_core_metric", return_value=True),
        patch("fi.evals.evaluate", side_effect=RuntimeError("upstream failure")),
    ):
        result = pipe.evaluate({"response": "hello"})
    assert result.passed is False
    assert len(result.metric_results) == 1
    assert getattr(result.metric_results[0], "score", "missing") is None


def test_api_key_auth_stores_credentials_per_instance():
    auth_a = APIKeyAuth(
        fi_api_key="key-a", fi_secret_key="secret-a", fi_base_url="https://a.example"
    )
    auth_b = APIKeyAuth(
        fi_api_key="key-b", fi_secret_key="secret-b", fi_base_url="https://b.example"
    )
    assert auth_a._fi_api_key == "key-a"
    assert auth_a._fi_secret_key == "secret-a"
    assert auth_b._fi_api_key == "key-b"
    assert auth_b._fi_secret_key == "secret-b"
    assert auth_a._default_headers["X-Api-Key"] == "key-a"
    assert auth_b._default_headers["X-Api-Key"] == "key-b"


def test_generic_llm_sync_and_async_send_identical_safety_system_messages():
    backend = object.__new__(GenericLLMGuardBackend)
    backend.model = GuardrailModel.LLAMA_3_2_3B
    backend._use_vllm = True
    vllm = MagicMock()
    vllm.chat.return_value = SimpleNamespace(text="safe")
    vllm.chat_async = AsyncMock(return_value=SimpleNamespace(text="safe"))
    backend._vllm_client = vllm

    sync_res = backend.classify("test content", RailType.INPUT)
    async_res = asyncio.run(backend.classify_async("test content", RailType.INPUT))

    assert sync_res[0].passed is True
    assert async_res[0].passed is True
    sync_messages = vllm.chat.call_args.kwargs["messages"]
    async_messages = vllm.chat_async.call_args.kwargs["messages"]
    assert sync_messages == async_messages
    assert sync_messages[0] == {"role": "system", "content": SAFETY_SYSTEM_PROMPT}
