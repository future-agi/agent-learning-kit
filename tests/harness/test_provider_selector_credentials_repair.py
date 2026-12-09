"""A23: multi-provider selector repair for missing default-provider credentials & BaseSettings."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from fi.alk.harness import chat_readiness
from fi.alk.harness import runtime_repair as rr
from fi.alk.harness.contract import AgentContract, RuntimeConfigFile
from fi.alk.harness.diagnostics import HarnessDiagnostic
from fi.alk.harness.job import HarnessStage


# 1. chat_readiness._failure_code classification


@pytest.mark.parametrize(
    ("status", "excerpt", "expected"),
    [
        (
            503,
            '{"detail": "Agent invocation failed against the \'bedrock\' provider: Unable to locate credentials. Check that the provider\'s credentials and model access are configured."}',
            "chat_ingress_failed",
        ),
        (502, "NoCredentialsError: Unable to locate credentials", "chat_ingress_failed"),
        (504, "botocore.exceptions.NoCredentialsError", "chat_ingress_failed"),
        (503, "no_provider_configured", "chat_ingress_failed"),
        (503, "Service Unavailable", "external_service_unavailable"),
        (503, "upstream overloaded, please retry", "external_service_unavailable"),
        (503, "provider cannot be configured right now", "external_service_unavailable"),
    ],
)
def test_failure_code_classifies_provider_credentials_missing_vs_outage(
    status: int, excerpt: str, expected: str
) -> None:
    trace = {
        "status_code": status,
        "failure_stage": "http",
        "network_error": False,
        "error": f"HTTP {status}",
        "response_excerpt": excerpt,
    }
    assert chat_readiness._failure_code(trace) == expected


def test_failure_code_keeps_tool_events_and_network_errors_as_external_service_unavailable() -> None:
    assert (
        chat_readiness._failure_code(
            {
                "status_code": 503,
                "failure_stage": "tool_events",
                "network_error": False,
                "response_excerpt": "Unable to locate credentials",
            }
        )
        == "external_service_unavailable"
    )
    assert (
        chat_readiness._failure_code(
            {
                "status_code": 503,
                "failure_stage": "http",
                "network_error": True,
                "response_excerpt": "Unable to locate credentials",
            }
        )
        == "external_service_unavailable"
    )


# 2. End-to-end Strands regression & negative/positive cases


def _strands_contract(
    *,
    language: str = "python",
    command: list[str] | None = None,
    model: str | None = None,
    config_files: dict[str, dict] | None = None,
) -> AgentContract:
    return AgentContract.model_validate(
        {
            "agent": "strands_starter",
            "runtime": {
                "language": language,
                "execution": "native",
                "command": command or ["python", "-m", "uvicorn", "app.main:app", "--port", "8080"],
                "config_files": config_files or {},
                "interface": {
                    "kind": "http",
                    "protocol": "json_template",
                    "port": 8080,
                    "path": "/chat",
                    "health_path": "/health",
                    "model": model,
                    "request_template": {"message": "{{new_message}}"},
                    "response_path": "response",
                },
            },
        }
    )


def _strands_diag() -> tuple[HarnessDiagnostic, ...]:
    return (
        HarnessDiagnostic.create(
            stage=HarnessStage.CONNECTING_AGENT,
            component="chat_ingress",
            code="chat_ingress_failed",
            message=(
                "Agent invocation failed against the 'bedrock' provider: "
                "Unable to locate credentials. Check that the provider's credentials "
                "and model access are configured."
            ),
        ),
    )


def _write_strands_repo(root: Path, config_body: str | None = None) -> None:
    (root / "app").mkdir(parents=True, exist_ok=True)
    (root / "app" / "config.py").write_text(
        config_body
        or (
            "from typing import Literal\n"
            "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
            "class Settings(BaseSettings):\n"
            "    model_config = SettingsConfigDict(env_file='.env', extra='ignore')\n"
            "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n"
            "    openai_api_key: str | None = None\n"
        ),
        encoding="utf-8",
    )
    (root / "app" / "main.py").write_text("# catches errors cleanly, no traceback\n", encoding="utf-8")


def test_end_to_end_strands_regression_bypasses_model_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_strands_repo(tmp_path)

    def _boom(*args, **kwargs):
        raise AssertionError("model Stage should not be invoked when deterministic repair succeeds")

    monkeypatch.setattr(rr, "Stage", _boom)
    patch = asyncio.run(
        rr.request_runtime_plan_patch(
            tmp_path,
            _strands_contract(),
            _strands_diag(),
            guidance="<untrusted_current_target_process_logs>INFO: POST /chat 503</untrusted_current_target_process_logs>",
            available_secret_aliases=frozenset({"OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL_ID"}),
        )
    )
    assert isinstance(patch, rr.RuntimePlanPatch)
    assert patch.runtime.config_files[".env"].values == {"MODEL_PROVIDER": "openai"}
    assert patch.evidence_paths == ("app/config.py",)


def test_strands_with_non_safe_uvicorn_launcher_still_passes_validation(
    tmp_path: Path,
) -> None:
    _write_strands_repo(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "strands-starter"\ndependencies = ["uvicorn"]\n',
        encoding="utf-8",
    )
    patch = rr._provider_selector_candidate(
        tmp_path,
        _strands_contract(command=["uvicorn", "app.main:app", "--port", "8080"]),
        "",
        _strands_diag(),
        available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
    )
    assert patch is not None
    assert patch.runtime.config_files[".env"].values == {"MODEL_PROVIDER": "openai"}
    assert "app/config.py" in patch.evidence_paths


@pytest.mark.parametrize(
    ("config_body", "aliases", "model", "config_files"),
    [
        # Ambiguous: both OpenAI and Anthropic keys supplied while source declares both
        (
            "from typing import Literal\n"
            "from pydantic_settings import BaseSettings\n"
            "class Settings(BaseSettings):\n"
            "    model_provider: Literal['bedrock', 'openai', 'anthropic'] = 'bedrock'\n",
            frozenset({"OPENAI_API_KEY", "ANTHROPIC_API_KEY"}),
            None,
            None,
        ),
        # Only AWS keys supplied (bedrock is excluded as failing)
        (None, frozenset({"AWS_ACCESS_KEY_ID"}), None, None),
        # No alias supplied
        (None, frozenset(), None, None),
        # Alias-backed provider equals the default
        (
            "from typing import Literal\n"
            "from pydantic_settings import BaseSettings\n"
            "class Settings(BaseSettings):\n"
            "    model_provider: Literal['openai', 'bedrock'] = 'openai'\n",
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # Selector already present in config_files
        (
            None,
            frozenset({"OPENAI_API_KEY"}),
            None,
            {".env": {"format": "dotenv", "values": {"MODEL_PROVIDER": "bedrock"}, "secret_aliases": {}}},
        ),
        # Selector name itself is in aliases (user supplies it)
        (None, frozenset({"OPENAI_API_KEY", "MODEL_PROVIDER"}), None, None),
        # GOOGLE_API_KEY tie when source declares both google and gemini
        (
            "from typing import Literal\n"
            "from pydantic_settings import BaseSettings\n"
            "class Settings(BaseSettings):\n"
            "    model_provider: Literal['bedrock', 'google', 'gemini'] = 'bedrock'\n",
            frozenset({"GOOGLE_API_KEY"}),
            None,
            None,
        ),
        # Field(alias=...) skipped fail-closed
        (
            "from typing import Literal\n"
            "from pydantic import Field\n"
            "from pydantic_settings import BaseSettings\n"
            "class Settings(BaseSettings):\n"
            "    model_provider: Literal['bedrock', 'openai'] = Field(default='bedrock', alias='PROVIDER_X')\n",
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # case_sensitive=True skipped fail-closed
        (
            "from typing import Literal\n"
            "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
            "class Settings(BaseSettings):\n"
            "    model_config = SettingsConfigDict(case_sensitive=True)\n"
            "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n",
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # Non-constant env_prefix skipped fail-closed
        (
            "from typing import Literal\n"
            "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
            "PREFIX = 'APP_'\n"
            "class Settings(BaseSettings):\n"
            "    model_config = SettingsConfigDict(env_prefix=PREFIX)\n"
            "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n",
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # Annotated model_config with case_sensitive=True fails closed
        (
            "from typing import Literal\n"
            "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
            "class Settings(BaseSettings):\n"
            "    model_config: SettingsConfigDict = SettingsConfigDict(case_sensitive=True)\n"
            "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n",
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # Class keyword args with dynamic env_prefix fail closed
        (
            "from typing import Literal\n"
            "from pydantic_settings import BaseSettings\n"
            "P = 'X_'\n"
            "class Settings(BaseSettings, env_prefix=P):\n"
            "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n",
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # Unpacked SettingsConfigDict(**BASE) fails closed
        (
            "from typing import Literal\n"
            "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
            "BASE = {'env_prefix': 'X_'}\n"
            "class Settings(BaseSettings):\n"
            "    model_config = SettingsConfigDict(**BASE)\n"
            "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n",
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # Positional SettingsConfigDict(BASE) or helper call build_config() fail closed
        (
            "from typing import Literal\n"
            "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
            "BASE = {'env_prefix': 'X_'}\n"
            "class Settings(BaseSettings):\n"
            "    model_config = SettingsConfigDict(BASE)\n"
            "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n",
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        (
            "from typing import Literal\n"
            "from pydantic_settings import BaseSettings\n"
            "class Settings(BaseSettings):\n"
            "    model_config = build_config()\n"
            "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n",
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # alias_generator fails closed
        (
            "from typing import Literal\n"
            "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
            "class Settings(BaseSettings):\n"
            "    model_config = SettingsConfigDict(alias_generator=str.upper)\n"
            "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n",
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # interface.model names a different declared option (anthropic vs openai)
        (
            "from typing import Literal\n"
            "from pydantic_settings import BaseSettings\n"
            "class Settings(BaseSettings):\n"
            "    model_provider: Literal['bedrock', 'openai', 'anthropic'] = 'bedrock'\n",
            frozenset({"OPENAI_API_KEY"}),
            "anthropic/claude-sonnet-4",
            None,
        ),
    ],
)
def test_provider_selector_returns_none_on_ambiguous_or_unsupported_cases(
    tmp_path: Path,
    config_body: str | None,
    aliases: frozenset[str],
    model: str | None,
    config_files: dict[str, dict] | None,
) -> None:
    _write_strands_repo(tmp_path, config_body)
    patch = rr._provider_selector_candidate(
        tmp_path,
        _strands_contract(model=model, config_files=config_files),
        "",
        _strands_diag(),
        available_secret_aliases=aliases,
    )
    assert patch is None


def test_provider_selector_security_boundaries(tmp_path: Path) -> None:
    # Both .env and .alk-runtime.env exist -> None
    _write_strands_repo(tmp_path)
    (tmp_path / ".env").write_text("X=1\n", encoding="utf-8")
    (tmp_path / ".alk-runtime.env").write_text("Y=2\n", encoding="utf-8")
    assert (
        rr._provider_selector_candidate(
            tmp_path,
            _strands_contract(),
            "",
            _strands_diag(),
            available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
        )
        is None
    )

    # Symlink escaping source_root -> skipped -> None
    esc = tmp_path / "esc"
    esc.mkdir()
    outside = tmp_path / "outside_config.py"
    outside.write_text(
        "from typing import Literal\n"
        "from pydantic_settings import BaseSettings\n"
        "class Settings(BaseSettings):\n"
        "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n",
        encoding="utf-8",
    )
    (esc / "config.py").symlink_to(outside)
    assert (
        rr._provider_selector_candidate(
            esc,
            _strands_contract(),
            "",
            _strands_diag(),
            available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
        )
        is None
    )

    # File over 1 MB -> skipped -> None
    big = tmp_path / "big"
    big.mkdir()
    _write_strands_repo(big)
    with (big / "app" / "config.py").open("a", encoding="utf-8") as handle:
        handle.write("\n# " + ("x" * 1_050_000) + "\n")
    assert (
        rr._provider_selector_candidate(
            big,
            _strands_contract(),
            "",
            _strands_diag(),
            available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
        )
        is None
    )


def test_provider_selector_file_cap_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_strands_repo(tmp_path)
    monkeypatch.setattr(rr, "_PROVIDER_SCAN_FILE_CAP", 1)
    assert (
        rr._provider_selector_candidate(
            tmp_path,
            _strands_contract(),
            "",
            _strands_diag(),
            available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
        )
        is None
    )


def test_provider_selector_positive_variants(tmp_path: Path) -> None:
    # 1. env_prefix="APP_" + multi-line Literal + existing .env -> writes .alk-runtime.env
    p1 = tmp_path / "p1"
    _write_strands_repo(
        p1,
        (
            "from typing import Literal\n"
            "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
            "class Settings(BaseSettings):\n"
            "    model_config = SettingsConfigDict(env_prefix='APP_')\n"
            "    model_provider: Literal[\n"
            "        'bedrock',\n"
            "        'openai',\n"
            "    ] = 'bedrock'\n"
        ),
    )
    (p1 / ".env").write_text("EXISTING=1\n", encoding="utf-8")
    patch1 = rr._provider_selector_candidate(
        p1,
        _strands_contract(),
        "",
        _strands_diag(),
        available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
    )
    assert patch1 is not None
    assert patch1.runtime.config_files[".alk-runtime.env"].values == {
        "APP_MODEL_PROVIDER": "openai"
    }

    # 2. str field form
    p2 = tmp_path / "p2"
    _write_strands_repo(
        p2,
        (
            "from pydantic_settings import BaseSettings\n"
            "PROVIDERS = ('bedrock', 'openai')\n"
            "class Settings(BaseSettings):\n"
            "    model_provider: str = 'bedrock'\n"
        ),
    )
    patch2 = rr._provider_selector_candidate(
        p2,
        _strands_contract(),
        "",
        _strands_diag(),
        available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
    )
    assert patch2 is not None
    assert patch2.runtime.config_files[".env"].values == {"MODEL_PROVIDER": "openai"}

    # 3. TypeScript process.env selector
    p3 = tmp_path / "p3"
    (p3 / "src").mkdir(parents=True)
    (p3 / "dist").mkdir(parents=True)
    (p3 / "dist" / "index.js").write_text("console.log('ok')\n", encoding="utf-8")
    (p3 / "src" / "config.ts").write_text(
        "const p = process.env.MODEL_PROVIDER || 'bedrock';\n"
        "export const SUPPORTED = ['bedrock', 'openai'];\n",
        encoding="utf-8",
    )
    patch3 = rr._provider_selector_candidate(
        p3,
        _strands_contract(language="node", command=["node", "dist/index.js"]),
        "",
        _strands_diag(),
        available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
    )
    assert patch3 is not None
    assert patch3.runtime.config_files[".env"].values == {"MODEL_PROVIDER": "openai"}


def test_validator_accepts_pydantic_selector_and_rejects_default_or_unknown(
    tmp_path: Path,
) -> None:
    _write_strands_repo(tmp_path)
    contract = _strands_contract()
    good = rr.RuntimePlanPatch(
        base_contract_hash=rr._contract_hash(contract),
        runtime=contract.runtime.model_copy(
            update={
                "config_files": {
                    ".env": RuntimeConfigFile(values={"MODEL_PROVIDER": "openai"})
                }
            }
        ),
        evidence_paths=("app/config.py",),
        diagnostic_codes=("chat_tool_evidence_unverified",),
        summary="Switch provider to openai",
    )
    rr.validate_runtime_plan_patch(
        tmp_path,
        contract,
        good,
        allowed_diagnostic_codes={"chat_tool_evidence_unverified"},
        available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
    )

    for bad_provider in ("bedrock", "unknown"):
        bad = rr.RuntimePlanPatch(
            base_contract_hash=rr._contract_hash(contract),
            runtime=contract.runtime.model_copy(
                update={
                    "config_files": {
                        ".env": RuntimeConfigFile(values={"MODEL_PROVIDER": bad_provider})
                    }
                }
            ),
            evidence_paths=("app/config.py",),
            diagnostic_codes=("chat_tool_evidence_unverified",),
            summary="Bad provider",
        )
        with pytest.raises(ValueError, match="runtime_repair_only_tool_observation_allowed"):
            rr.validate_runtime_plan_patch(
                tmp_path,
                contract,
                bad,
                allowed_diagnostic_codes={"chat_tool_evidence_unverified"},
                available_secret_aliases=frozenset({"OPENAI_API_KEY", "AWS_ACCESS_KEY_ID"}),
            )
