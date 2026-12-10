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
            (
                "from typing import Literal\n"
                "from pydantic_settings import BaseSettings\n"
                "class Settings(BaseSettings):\n"
                "    model_provider: Literal['bedrock', 'openai', 'anthropic'] = 'bedrock'\n"
            ),
            frozenset({"OPENAI_API_KEY", "ANTHROPIC_API_KEY"}),
            None,
            None,
        ),
        # Only AWS keys supplied (bedrock is excluded as failing)
        (None, frozenset({"AWS_ACCESS_KEY_ID"}), None, None),
        # Both default-provider (AWS) and fallback (OpenAI) keys supplied -> do not abandon default
        (
            None,
            frozenset({"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "OPENAI_API_KEY"}),
            None,
            None,
        ),
        # No alias supplied
        (None, frozenset(), None, None),
        # Alias-backed provider equals the default
        (
            (
                "from typing import Literal\n"
                "from pydantic_settings import BaseSettings\n"
                "class Settings(BaseSettings):\n"
                "    model_provider: Literal['openai', 'bedrock'] = 'openai'\n"
            ),
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # Selector already equals chosen provider in config_files -> no-op
        (
            None,
            frozenset({"OPENAI_API_KEY"}),
            None,
            {".env": {"format": "dotenv", "values": {"MODEL_PROVIDER": "openai"}, "secret_aliases": {}}},
        ),
        # Selector bound as a secret alias in config_files -> refuse
        (
            None,
            frozenset({"OPENAI_API_KEY"}),
            None,
            {
                ".env": {
                    "format": "dotenv",
                    "values": {},
                    "secret_aliases": {"MODEL_PROVIDER": "MODEL_PROVIDER"},
                }
            },
        ),
        # Selector name itself is in aliases (user supplies it)
        (None, frozenset({"OPENAI_API_KEY", "MODEL_PROVIDER"}), None, None),
        # GOOGLE_API_KEY tie when source declares both google and gemini
        (
            (
                "from typing import Literal\n"
                "from pydantic_settings import BaseSettings\n"
                "class Settings(BaseSettings):\n"
                "    model_provider: Literal['bedrock', 'google', 'gemini'] = 'bedrock'\n"
            ),
            frozenset({"GOOGLE_API_KEY"}),
            None,
            None,
        ),
        # Field(alias=...) skipped fail-closed
        (
            (
                "from typing import Literal\n"
                "from pydantic import Field\n"
                "from pydantic_settings import BaseSettings\n"
                "class Settings(BaseSettings):\n"
                "    model_provider: Literal['bedrock', 'openai'] = Field(default='bedrock', alias='PROVIDER_X')\n"
            ),
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # case_sensitive=True skipped fail-closed
        (
            (
                "from typing import Literal\n"
                "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
                "class Settings(BaseSettings):\n"
                "    model_config = SettingsConfigDict(case_sensitive=True)\n"
                "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n"
            ),
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # Non-constant env_prefix skipped fail-closed
        (
            (
                "from typing import Literal\n"
                "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
                "PREFIX = 'APP_'\n"
                "class Settings(BaseSettings):\n"
                "    model_config = SettingsConfigDict(env_prefix=PREFIX)\n"
                "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n"
            ),
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # Annotated model_config with case_sensitive=True fails closed
        (
            (
                "from typing import Literal\n"
                "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
                "class Settings(BaseSettings):\n"
                "    model_config: SettingsConfigDict = SettingsConfigDict(case_sensitive=True)\n"
                "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n"
            ),
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # Class keyword args with dynamic env_prefix fail closed
        (
            (
                "from typing import Literal\n"
                "from pydantic_settings import BaseSettings\n"
                "P = 'X_'\n"
                "class Settings(BaseSettings, env_prefix=P):\n"
                "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n"
            ),
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # Unpacked SettingsConfigDict(**BASE) fails closed
        (
            (
                "from typing import Literal\n"
                "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
                "BASE = {'env_prefix': 'X_'}\n"
                "class Settings(BaseSettings):\n"
                "    model_config = SettingsConfigDict(**BASE)\n"
                "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n"
            ),
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # Positional SettingsConfigDict(BASE) or helper call build_config() fail closed
        (
            (
                "from typing import Literal\n"
                "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
                "BASE = {'env_prefix': 'X_'}\n"
                "class Settings(BaseSettings):\n"
                "    model_config = SettingsConfigDict(BASE)\n"
                "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n"
            ),
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        (
            (
                "from typing import Literal\n"
                "from pydantic_settings import BaseSettings\n"
                "class Settings(BaseSettings):\n"
                "    model_config = build_config()\n"
                "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n"
            ),
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # alias_generator fails closed
        (
            (
                "from typing import Literal\n"
                "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
                "class Settings(BaseSettings):\n"
                "    model_config = SettingsConfigDict(alias_generator=str.upper)\n"
                "    model_provider: Literal['bedrock', 'openai'] = 'bedrock'\n"
            ),
            frozenset({"OPENAI_API_KEY"}),
            None,
            None,
        ),
        # interface.model names a different declared option (anthropic vs openai)
        (
            (
                "from typing import Literal\n"
                "from pydantic_settings import BaseSettings\n"
                "class Settings(BaseSettings):\n"
                "    model_provider: Literal['bedrock', 'openai', 'anthropic'] = 'bedrock'\n"
            ),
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


def test_provider_selector_overwrites_existing_planner_config_value(tmp_path: Path) -> None:
    # 1. Planner copied source default MODEL_PROVIDER=bedrock into .env -> overwrite in place
    p1 = tmp_path / "strands"
    _write_strands_repo(p1)
    for diag_code in ("chat_ingress_failed", "chat_tool_evidence_unverified"):
        contract = _strands_contract(
            config_files={
                ".env": {
                    "format": "dotenv",
                    "values": {"MODEL_PROVIDER": "bedrock", "KEEP": "1"},
                    "secret_aliases": {},
                }
            }
        )
        patch = rr._provider_selector_candidate(
            p1,
            contract,
            "",
            _strands_diag(),
            available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
            diagnostic_code=diag_code,
        )
        assert patch is not None
        assert patch.runtime.config_files[".env"].values == {
            "MODEL_PROVIDER": "openai",
            "KEEP": "1",
        }

    # 2. Existing planner value in a nested config file updates that same file
    contract_nested = _strands_contract(
        config_files={
            "app/.env": {
                "format": "dotenv",
                "values": {"MODEL_PROVIDER": "bedrock"},
                "secret_aliases": {},
            }
        }
    )
    patch_nested = rr._provider_selector_candidate(
        p1,
        contract_nested,
        "",
        _strands_diag(),
        available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
        diagnostic_code="chat_tool_evidence_unverified",
    )
    assert patch_nested is not None
    assert list(patch_nested.runtime.config_files) == ["app/.env"]
    assert patch_nested.runtime.config_files["app/.env"].values == {"MODEL_PROVIDER": "openai"}

    # 3. Regression for existing `unconfigured` repair when .env already holds AGENT_INFERENCE_PROVIDER=auto
    p2 = tmp_path / "unconfigured"
    (p2 / "app").mkdir(parents=True)
    (p2 / "app" / "provider.py").write_text(
        (
            "import os\n"
            "PROVIDERS = ('vertex', 'openai')\n"
            "provider = os.getenv('AGENT_INFERENCE_PROVIDER', 'auto')\n"
        ),
        encoding="utf-8",
    )
    guidance = (
        "<untrusted_current_target_process_logs>\n"
        f'  File "{p2 / "app" / "provider.py"}", line 3, in <module>\n'
        "RuntimeError: provider is not configured\n"
        "</untrusted_current_target_process_logs>"
    )
    for diag_code in ("chat_ingress_failed", "chat_tool_evidence_unverified"):
        contract_unconf = AgentContract.model_validate(
            {
                "agent": "unconf_agent",
                "runtime": {
                    "language": "python",
                    "execution": "native",
                    "command": ["python", "-m", "uvicorn", "app.main:app", "--port", "8080"],
                    "extras": ["vertex"],
                    "config_files": {
                        ".env": {
                            "format": "dotenv",
                            "values": {"AGENT_INFERENCE_PROVIDER": "auto"},
                            "secret_aliases": {},
                        }
                    },
                    "interface": {
                        "kind": "http",
                        "protocol": "json_template",
                        "port": 8080,
                        "path": "/chat",
                        "health_path": "/health",
                        "request_template": {"message": "{{new_message}}"},
                        "response_path": "response",
                    },
                },
            }
        )
        patch_unconf = rr._provider_selector_candidate(
            p2,
            contract_unconf,
            guidance,
            diagnostic_code=diag_code,
        )
        assert patch_unconf is not None
        assert patch_unconf.runtime.config_files[".env"].values == {
            "AGENT_INFERENCE_PROVIDER": "vertex"
        }

    # 4. Duplicate selector across multiple config_files fails closed
    contract_dup = _strands_contract(
        config_files={
            ".env": {"format": "dotenv", "values": {"MODEL_PROVIDER": "bedrock"}, "secret_aliases": {}},
            ".alk-runtime.env": {
                "format": "dotenv",
                "values": {"MODEL_PROVIDER": "bedrock"},
                "secret_aliases": {},
            },
        }
    )
    assert (
        rr._provider_selector_candidate(
            p1,
            contract_dup,
            "",
            _strands_diag(),
            available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
        )
        is None
    )


def test_credentials_missing_refuses_when_default_or_failing_provider_has_credentials(
    tmp_path: Path,
) -> None:
    # 1. Generic NoCredentialsError (no provider named in message) + default=bedrock + AWS & OpenAI keys -> None
    p1 = tmp_path / "generic_diag"
    _write_strands_repo(p1)
    generic_diag = (
        HarnessDiagnostic.create(
            stage=HarnessStage.CONNECTING_AGENT,
            component="chat_ingress",
            code="chat_ingress_failed",
            message="NoCredentialsError: Unable to locate credentials",
        ),
    )
    assert (
        rr._provider_selector_candidate(
            p1,
            _strands_contract(),
            "",
            generic_diag,
            available_secret_aliases=frozenset(
                {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "OPENAI_API_KEY"}
            ),
        )
        is None
    )

    # 2. JS/TS selector (default=None) where failing provider is bedrock + AWS & OpenAI keys -> None
    p2 = tmp_path / "ts_agent"
    (p2 / "src").mkdir(parents=True)
    (p2 / "dist").mkdir(parents=True)
    (p2 / "dist" / "index.js").write_text("console.log('ok')\n", encoding="utf-8")
    (p2 / "src" / "config.ts").write_text(
        "const p = process.env.MODEL_PROVIDER || 'bedrock';\n"
        "export const SUPPORTED = ['bedrock', 'openai'];\n",
        encoding="utf-8",
    )
    assert (
        rr._provider_selector_candidate(
            p2,
            _strands_contract(language="node", command=["node", "dist/index.js"]),
            "",
            _strands_diag(),
            available_secret_aliases=frozenset({"AWS_ACCESS_KEY_ID", "OPENAI_API_KEY"}),
        )
        is None
    )


def test_case_insensitive_default_comparison_prevents_noop_patch(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir(parents=True)
    (tmp_path / "app" / "config.py").write_text(
        (
            "import os\n"
            "SUPPORTED = ('openai', 'bedrock')\n"
            "provider = os.getenv('MODEL_PROVIDER', 'OpenAI')\n"
        ),
        encoding="utf-8",
    )

    # 1. credentials_missing with OPENAI_API_KEY -> canonical default is already openai -> None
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

    # 2. unconfigured with interface.model="openai/gpt-4o" -> canonical default is already openai -> None
    unconf_diag = (
        HarnessDiagnostic.create(
            stage=HarnessStage.CONNECTING_AGENT,
            component="chat_ingress",
            code="chat_ingress_failed",
            message="no_provider_configured",
        ),
    )
    assert (
        rr._provider_selector_candidate(
            tmp_path,
            _strands_contract(model="openai/gpt-4o"),
            "",
            unconf_diag,
        )
        is None
    )

    # 3. Validator rejects writing "openai" when default is "OpenAI"
    contract = _strands_contract()
    noop_patch = rr.RuntimePlanPatch(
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
        summary="No-op case difference",
    )
    with pytest.raises(ValueError, match="runtime_repair_only_tool_observation_allowed"):
        rr.validate_runtime_plan_patch(
            tmp_path,
            contract,
            noop_patch,
            allowed_diagnostic_codes={"chat_tool_evidence_unverified"},
            available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
        )


def _strands_workdir_contract(
    *,
    workdir: str,
    source_subfolder: str = "",
    config_files: dict[str, dict] | None = None,
    command: list[str] | None = None,
) -> AgentContract:
    return AgentContract.model_validate(
        {
            "agent": "strands_starter",
            "runtime": {
                "language": "python",
                "execution": "native",
                "workdir": workdir,
                "source_subfolder": source_subfolder,
                "command": command or ["python", "-m", "uvicorn", "app.main:app", "--port", "8080"],
                "config_files": config_files or {},
                "interface": {
                    "kind": "http",
                    "protocol": "json_template",
                    "port": 8080,
                    "path": "/chat",
                    "request_template": {"message": "{{new_message_content}}"},
                    "response_path": "reply",
                },
            },
        }
    )


@pytest.mark.parametrize(
    ("workdir", "source_subfolder", "diag_code", "preexisting_env", "expected_key"),
    [
        ("backend", "backend", "chat_ingress_failed", False, "backend/.env"),
        ("backend", "backend", "chat_tool_evidence_unverified", False, "backend/.env"),
        ("backend", "backend", "chat_ingress_failed", True, "backend/.alk-runtime.env"),
        ("", "", "chat_ingress_failed", False, ".env"),
        (".", "", "chat_ingress_failed", False, ".env"),
    ],
)
def test_provider_selector_scopes_config_path_under_workdir(
    tmp_path: Path,
    workdir: str,
    source_subfolder: str,
    diag_code: str,
    preexisting_env: bool,
    expected_key: str,
) -> None:
    target_dir = tmp_path / workdir if workdir not in ("", ".", "/") else tmp_path
    _write_strands_repo(target_dir)
    if preexisting_env:
        (target_dir / ".env").write_text("EXISTING=1\n")

    contract = _strands_workdir_contract(workdir=workdir, source_subfolder=source_subfolder)
    patch = rr._provider_selector_candidate(
        tmp_path,
        contract,
        "",
        _strands_diag(),
        available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
        diagnostic_code=diag_code,
    )
    assert patch is not None
    assert expected_key in patch.runtime.config_files
    assert patch.runtime.config_files[expected_key].values == {"MODEL_PROVIDER": "openai"}
    if workdir not in ("", ".", "/"):
        assert ".env" not in patch.runtime.config_files


def test_provider_selector_rejects_symlinked_or_escaping_workdir(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside"
    _write_strands_repo(outside)
    (repo / "ext_link").symlink_to(outside)

    in_repo_real = repo / "real_backend"
    _write_strands_repo(in_repo_real)
    (repo / "in_link").symlink_to(in_repo_real)

    nested_real = repo / "real_dir" / "sub"
    _write_strands_repo(nested_real)
    (repo / "mid_link").symlink_to(repo / "real_dir")
    (repo / "plain_file").write_text("not a dir\n")
    (repo / "x" / ".ssh").mkdir(parents=True)

    for bad_workdir in (
        "ext_link",
        "in_link",
        "mid_link/sub",
        "../outside",
        "back\\end",
        "$HOME",
        "bad\x00dir",
        ".git",
        ".aws",
        ".ssh",
        "x/.ssh",
        "/",
        "/backend",
        "plain_file",
    ):
        contract = _strands_workdir_contract(workdir=bad_workdir)
        assert rr._workdir_config_paths(repo, contract.runtime) == (), (
            f"expected () for unsafe workdir={bad_workdir!r}"
        )
        patch = rr._provider_selector_candidate(
            repo,
            contract,
            "",
            _strands_diag(),
            available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
        )
        assert patch is None, f"expected None for unsafe workdir={bad_workdir!r}"


def test_validate_runtime_plan_patch_enforces_workdir_scoped_selector_config_path(
    tmp_path: Path,
) -> None:
    backend = tmp_path / "backend"
    _write_strands_repo(backend)
    contract = _strands_workdir_contract(workdir="backend", source_subfolder="backend")
    assert contract.runtime is not None

    root_env_patch = rr.RuntimePlanPatch(
        base_contract_hash=rr._contract_hash(contract),
        runtime=contract.runtime.model_copy(
            update={
                "config_files": {
                    ".env": RuntimeConfigFile(values={"MODEL_PROVIDER": "openai"})
                }
            }
        ),
        evidence_paths=("backend/app/config.py",),
        diagnostic_codes=("chat_tool_evidence_unverified",),
        summary="Root .env must be refused when workdir is backend",
    )
    with pytest.raises(ValueError, match="runtime_repair_only_tool_observation_allowed"):
        rr.validate_runtime_plan_patch(
            tmp_path,
            contract,
            root_env_patch,
            allowed_diagnostic_codes={"chat_tool_evidence_unverified"},
            available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
        )

    scoped_env_patch = rr.RuntimePlanPatch(
        base_contract_hash=rr._contract_hash(contract),
        runtime=contract.runtime.model_copy(
            update={
                "config_files": {
                    "backend/.env": RuntimeConfigFile(values={"MODEL_PROVIDER": "openai"})
                }
            }
        ),
        evidence_paths=("backend/app/config.py",),
        diagnostic_codes=("chat_tool_evidence_unverified",),
        summary="Scoped backend/.env accepted when workdir is backend",
    )
    rr.validate_runtime_plan_patch(
        tmp_path,
        contract,
        scoped_env_patch,
        allowed_diagnostic_codes={"chat_tool_evidence_unverified"},
        available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
    )


def test_provider_selector_workdir_patch_builds_with_resolve_environment_plan(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import resolve_environment_plan
    from fi.alk.harness.job import HarnessJob

    backend = tmp_path / "backend"
    _write_strands_repo(backend)
    (backend / "pyproject.toml").write_text("[project]\nname='svc'\nversion='1'\n")
    (backend / "uv.lock").write_text("version = 1\n")

    contract = _strands_workdir_contract(workdir="backend", source_subfolder="backend")
    patch = rr._provider_selector_candidate(
        tmp_path,
        contract,
        "",
        _strands_diag(),
        available_secret_aliases=frozenset({"OPENAI_API_KEY"}),
    )
    assert patch is not None
    assert "backend/.env" in patch.runtime.config_files

    job = HarnessJob.model_validate(
        {
            "job_id": "job-a30",
            "run_id": "run-a30",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "source-a30"},
            "agent": {
                "connector": "auto",
                "secret_refs": {
                    "OPENAI_API_KEY": {
                        "manager": "platform-vault",
                        "key": "openai-api-key",
                        "purpose": "target_provider",
                    }
                },
            },
            "scenario_count": 1,
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )
    plan = resolve_environment_plan(
        tmp_path,
        job,
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime=patch.runtime.model_dump(mode="json"),
    )
    agent = next(process for process in plan.processes if process.name == "agent")
    assert agent.working_directory == "backend"
    assert ".env" in agent.config_files
    assert agent.config_files[".env"].values == {"MODEL_PROVIDER": "openai"}
