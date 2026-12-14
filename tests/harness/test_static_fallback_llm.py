from __future__ import annotations

import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import static_fallback_llm as sfl


def _write_files(root: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _sample_borderline_static() -> dict[str, Any]:
    return {
        "agent_found": True,
        "agent_confidence": "low",
        "has_llm_or_agent_signals": True,
        "structural_negative_reason": "",
        "entrypoints": ["agent.py"],
        "candidate_entrypoints": ["agent.py"],
        "framework": "custom_loop",
        "framework_version": None,
        "framework_confidence": "low",
        "secondary_frameworks": [],
        "framework_legacy": {"name": "custom_loop", "version": None, "label": None},
        "tools": [],
        "tool_names": [],
        "tools_confidence": "low",
        "prompt": {
            "has_prompt": False,
            "prompt_text": "",
            "prompt_files": [],
            "prompt_source": "",
            "evidence": [],
            "confidence": "low",
        },
        "env_vars": {
            "required": [],
            "optional": [],
            "either_or_groups": [],
            "all_names": ["OPENAI_API_KEY"],
            "evidence": {"OPENAI_API_KEY": ["agent.py:3:getenv"]},
            "confidence": "low",
        },
        "run_mode": {
            "mode": "cli",
            "install_command": "pip install -r requirements.txt",
            "install_family": "pip",
            "start_command": "python agent.py",
            "language": "python",
            "runtime_version": None,
            "port": None,
            "has_dockerfile": False,
            "has_compose": False,
            "runtime_supported": True,
            "runtime_warnings": [],
            "runtime_blocks": [],
            "confidence": "low",
        },
        "install_command": "pip install -r requirements.txt",
        "install_family": "pip",
        "start_command": "python agent.py",
        "evidence": [],
        "confidence": "low",
        "truncated": False,
        "borderline_agent": True,
        "walk_meta": {},
    }


def _sample_repo(tmp_path: Path) -> Path:
    return _write_files(
        tmp_path,
        {
            "requirements.txt": "langgraph>=0.2\nlangchain-openai>=0.2\n",
            "agent.py": (
                "import os\n"
                "from langchain_core.tools import tool\n"
                "from langchain_openai import ChatOpenAI\n"
                "from langgraph.graph import StateGraph\n\n"
                'SYSTEM_PROMPT = "You are a helpful billing agent."\n'
                'KEY = os.environ["OPENAI_API_KEY"]\n\n'
                "@tool\n"
                "def get_balance(account_id: str) -> str:\n"
                '    """Return the account balance."""\n'
                "    return account_id\n\n"
                "llm = ChatOpenAI(model='gpt-4o-mini', api_key=KEY).bind_tools([get_balance])\n"
                "graph = StateGraph(dict).compile()\n"
            ),
        },
    )


def test_maybe_refine_with_llm_defaults_to_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sig = inspect.signature(sfl.maybe_refine_with_llm)
    assert sig.parameters["enabled"].default is False
    assert sig.parameters["allow_llm"].default is None

    repo = _sample_repo(tmp_path)
    static_result = _sample_borderline_static()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-trigger")

    called = False

    def _boom(*args: Any, **kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError(
            "Anthropic must never be called when enabled defaults to False"
        )

    monkeypatch.setattr(sfl, "_call_anthropic_model", _boom)

    refined, meta = sfl.maybe_refine_with_llm(repo, static_result)

    assert called is False
    assert meta["triggered"] is False
    assert meta["skipped_reason"] == "disabled"
    assert meta["error"] is None
    assert refined == static_result
    assert refined is not static_result


def test_maybe_refine_with_llm_skips_when_api_key_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _sample_repo(tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    refined, meta = sfl.maybe_refine_with_llm(
        repo, _sample_borderline_static(), enabled=True
    )

    assert meta["triggered"] is False
    assert meta["skipped_reason"] == "missing_anthropic_api_key"
    assert meta["error"] is None
    assert refined["framework"] == "custom_loop"


def test_maybe_refine_with_llm_skips_unreadable_or_missing_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    missing = tmp_path / "missing_dir"

    _, meta = sfl.maybe_refine_with_llm(
        missing, _sample_borderline_static(), enabled=True
    )

    assert meta["triggered"] is False
    assert meta["skipped_reason"] == "target_unreadable"

    repo = _sample_repo(tmp_path)
    errored = {**_sample_borderline_static(), "error": "target_not_found: /nope"}
    _, meta2 = sfl.maybe_refine_with_llm(repo, errored, enabled=True)

    assert meta2["triggered"] is False
    assert meta2["skipped_reason"] == "target_unreadable"


def test_maybe_refine_with_llm_graceful_when_anthropic_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _sample_repo(tmp_path)
    static_result = _sample_borderline_static()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    monkeypatch.setattr(sfl, "anthropic", None)

    refined, meta = sfl.maybe_refine_with_llm(repo, static_result, enabled=True)

    assert meta["triggered"] is False
    assert meta["skipped_reason"] == "anthropic_package_missing"
    assert meta["error"] == "anthropic_package_missing"
    assert meta["total_tokens"] == 0
    assert meta["cost_usd"] == 0.0
    assert refined == static_result


def test_call_anthropic_model_graceful_when_anthropic_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sfl, "anthropic", None)
    data, model, in_tok, out_tok, cw_tok, cr_tok, err = sfl._call_anthropic_model(
        "sk-ant-test-key", "dossier text", None
    )

    assert data is None
    assert model == ""
    assert (in_tok, out_tok, cw_tok, cr_tok) == (0, 0, 0, 0)
    assert err == "anthropic_package_missing"


def test_maybe_refine_with_llm_mocked_anthropic_refines_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _sample_repo(tmp_path)
    static_result = _sample_borderline_static()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")

    captured_calls: list[dict[str, Any]] = []
    llm_payload = {
        "agent_found": True,
        "agent_confidence": "high",
        "non_agent_reason": "none",
        "entrypoints": ["agent.py"],
        "framework": "langgraph",
        "tools": ["get_balance"],
        "has_prompt": True,
        "prompt_files": ["agent.py"],
        "prompt_excerpt": "You are a helpful billing agent.",
        "required_env_vars": ["OPENAI_API_KEY"],
        "optional_env_vars": [],
        "either_or_env_groups": [],
        "run_mode": "cli",
        "install_family": "pip",
        "install_command": "pip install -r requirements.txt",
        "start_command": "python agent.py",
    }

    class _FakeMessages:
        def create(self, **kwargs: Any) -> Any:
            captured_calls.append(kwargs)
            return SimpleNamespace(
                model=kwargs["model"],
                usage=SimpleNamespace(
                    input_tokens=1200,
                    output_tokens=250,
                    cache_creation_input_tokens=100,
                    cache_read_input_tokens=50,
                ),
                content=[SimpleNamespace(type="text", text=json.dumps(llm_payload))],
            )

    class _FakeAnthropicClient:
        def __init__(self, *, api_key: str, timeout: float) -> None:
            self.api_key = api_key
            self.timeout = timeout
            self.messages = _FakeMessages()

    class _FakeAPIError(Exception):
        pass

    fake_module = SimpleNamespace(
        Anthropic=_FakeAnthropicClient,
        APIError=_FakeAPIError,
    )
    monkeypatch.setattr(sfl, "anthropic", fake_module)

    refined, meta = sfl.maybe_refine_with_llm(
        repo,
        static_result,
        allow_llm=True,
        model="claude-haiku-5-5",
    )

    assert len(captured_calls) == 1
    assert captured_calls[0]["model"] == "claude-haiku-5-5"
    assert meta["triggered"] is True
    assert meta["error"] is None
    assert meta["model"] == "claude-haiku-5-5"
    assert meta["input_tokens"] == 1200
    assert meta["output_tokens"] == 250
    assert meta["total_tokens"] == 1600
    assert meta["cost_usd"] > 0.0
    assert refined["framework"] == "langgraph"
    assert refined["entrypoints"] == ["agent.py"]
    assert "get_balance" in refined["tool_names"]
    assert refined["prompt"]["has_prompt"] is True
    assert "OPENAI_API_KEY" in refined["env_vars"]["required"]
    assert "framework" in meta["fields_refined"]


def test_maybe_refine_with_llm_handles_api_error_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _sample_repo(tmp_path)
    static_result = _sample_borderline_static()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")

    class _FakeAPIError(Exception):
        status_code = 400

    class _FailingMessages:
        def create(self, **kwargs: Any) -> Any:
            raise _FakeAPIError("bad request")

    class _FailingClient:
        def __init__(self, *, api_key: str, timeout: float) -> None:
            self.messages = _FailingMessages()

    monkeypatch.setattr(
        sfl,
        "anthropic",
        SimpleNamespace(Anthropic=_FailingClient, APIError=_FakeAPIError),
    )

    refined, meta = sfl.maybe_refine_with_llm(repo, static_result, enabled=True)

    assert meta["triggered"] is True
    assert meta["error"] is not None
    assert "_FakeAPIError" in meta["error"]
    assert refined == static_result


def test_maybe_refine_with_llm_handles_non_dict_json_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _sample_repo(tmp_path)
    static_result = _sample_borderline_static()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")

    class _BadJsonMessages:
        def create(self, **kwargs: Any) -> Any:
            return SimpleNamespace(
                model=kwargs["model"],
                usage=SimpleNamespace(
                    input_tokens=10,
                    output_tokens=5,
                    cache_creation_input_tokens=0,
                    cache_read_input_tokens=0,
                ),
                content=[SimpleNamespace(type="text", text='["not", "a", "dict"]')],
            )

    class _Client:
        def __init__(self, *, api_key: str, timeout: float) -> None:
            self.messages = _BadJsonMessages()

    monkeypatch.setattr(
        sfl,
        "anthropic",
        SimpleNamespace(Anthropic=_Client, APIError=RuntimeError),
    )

    refined, meta = sfl.maybe_refine_with_llm(repo, static_result, enabled=True)

    assert meta["triggered"] is True
    assert meta["error"] == "non_dict_json"
    assert refined == static_result


def test_should_trigger_llm_decision_boundaries(tmp_path: Path) -> None:
    _write_files(tmp_path, {"agent.py": "print('hi')\n"})

    trig, reasons, skipped = sfl._should_trigger_llm(
        tmp_path,
        {
            "agent_found": False,
            "has_llm_or_agent_signals": False,
            "agent_confidence": "high",
        },
    )
    assert (trig, reasons, skipped) == (False, [], "clear_negative_no_signals")

    trig, reasons, skipped = sfl._should_trigger_llm(
        tmp_path,
        {
            "agent_found": False,
            "has_llm_or_agent_signals": True,
            "structural_negative_reason": "published_library_sdk",
            "agent_confidence": "high",
            "borderline_agent": False,
        },
    )
    assert (trig, reasons, skipped) == (False, [], "clear_structural_negative")

    trig, reasons, skipped = sfl._should_trigger_llm(
        tmp_path,
        {
            "agent_found": False,
            "has_llm_or_agent_signals": True,
            "structural_negative_reason": "",
            "agent_confidence": "low",
            "borderline_agent": True,
        },
    )
    assert trig is True
    assert reasons == ["borderline_negative_agent"]
    assert skipped == ""

    trig, reasons, skipped = sfl._should_trigger_llm(
        tmp_path,
        {
            "agent_found": True,
            "agent_confidence": "high",
            "borderline_agent": False,
            "entrypoints": ["agent.py"],
            "framework": "langgraph",
            "framework_confidence": "high",
            "tools_confidence": "high",
            "prompt": {"confidence": "high"},
            "env_vars": {"confidence": "high"},
            "run_mode": {"confidence": "high"},
            "walk_meta": {"is_library_like_manifest": False},
        },
    )
    assert (trig, reasons, skipped) == (False, [], "simple_high_confidence_agent")


def test_redact_text_and_estimate_cost() -> None:
    text = "OPENAI_API_KEY=sk-1234567890abcdef1234567890 GH=ghp_1234567890abcdefghij"
    redacted = sfl._redact_text(text)
    assert "sk-1234567890abcdef1234567890" not in redacted
    assert "ghp_1234567890abcdefghij" not in redacted
    assert "<REDACTED>" in redacted

    cost = sfl._estimate_cost_usd(
        "claude-haiku-5-5",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_write_tokens=0,
        cache_read_tokens=0,
    )
    assert cost == pytest.approx(0.6)
