from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import authoring_entrypoint, cli
from fi.alk.harness.job import HarnessJob


def _job(source: Path, *, required: bool = True) -> HarnessJob:
    return HarnessJob(
        job_id="workflow",
        run_id="workflow",
        execution="local",
        source={"kind": "local_repository", "local_path": str(source)},
        agent={
            "connector": "auto",
            "config": {"target_model": "vertex_ai/gemini-3.7-flash"},
            "secret_refs": {
                "GOOGLE_APPLICATION_CREDENTIALS_JSON": {
                    "manager": "platform-vault",
                    "key": "private-vault-reference",
                    "purpose": "target_provider",
                },
                "SIMULATOR_OPENAI_API_KEY": {
                    "manager": "platform-config",
                    "key": "private-simulator-reference",
                    "purpose": "simulator_provider",
                },
            },
        },
        scenario_count=2,
        require_tool_workflow=required,
        guidance=["Test a failed lookup followed by recovery."],
    )


def _contract(*, executable: bool) -> dict:
    return {
        "agent": "example",
        "conversational": True,
        "tools": [{"name": "lookup", "args": []}] if executable else [],
        "tool_entrypoints": [
            {"tool": "lookup", "mode": "import", "module": "api", "callable": "lookup"}
        ]
        if executable
        else [],
    }


@pytest.mark.parametrize(
    "required,executable,expected",
    [(True, False, 1), (True, True, 0), (False, False, 0)],
)
def test_job_entrypoint_keeps_intent_through_stages_and_count_repair(
    tmp_path, monkeypatch, required, executable, expected
):
    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "output"
    job = _job(source, required=required)
    job_path = tmp_path / "job.json"
    job_path.write_text(job.model_dump_json())
    observed = []
    saved = []

    async def understand(args):
        observed.append(("understand", tuple(args.guidance)))
        (output / "contract.json").write_text(
            json.dumps(_contract(executable=executable))
        )
        return 0

    async def build(args):
        observed.append(("environment", tuple(args.guidance)))
        return 0

    async def scenarios(args):
        observed.append(("scenarios", tuple(args.guidance)))
        saved.append(object())
        return 0

    monkeypatch.setattr(cli, "_understand", understand)
    monkeypatch.setattr(cli, "_build", build)
    monkeypatch.setattr(cli, "_scenarios", scenarios)
    monkeypatch.setattr(cli, "load_written", lambda _: saved)
    monkeypatch.setattr(authoring_entrypoint, "load_written", lambda _: saved)
    monkeypatch.setattr("fi.alk.harness.provision.stop", lambda _: False)
    assert (
        authoring_entrypoint.main(
            [str(job_path), "--source", str(source), "--output", str(output)]
        )
        == expected
    )
    assert [label for label, _ in observed] == [
        "understand",
        "environment",
        "scenarios",
        "scenarios",
    ]
    for _, guidance in observed:
        assert "Test a failed lookup followed by recovery." in guidance
        assert any("require_tool_workflow" in item for item in guidance) is required
        briefing = "\n".join(guidance)
        assert "vertex_ai/gemini-3.7-flash" in briefing
        assert "GOOGLE_APPLICATION_CREDENTIALS" in briefing
        assert "GOOGLE_APPLICATION_CREDENTIALS_JSON" not in briefing
        assert "private-vault-reference" not in briefing
        assert "SIMULATOR_OPENAI_API_KEY" not in briefing
        assert "private-simulator-reference" not in briefing


def test_declared_tool_without_executable_entry_is_rejected(tmp_path):
    from fi.alk.harness.contract import AgentContract, validate_tool_workflow

    contract = AgentContract.model_validate(
        {"agent": "example", "tools": [{"name": "lookup"}]}
    )
    with pytest.raises(ValueError, match="required_tool_workflow_unavailable"):
        validate_tool_workflow(contract)


def test_adjustment_rewind_preserves_original_requirements(tmp_path, monkeypatch):
    import asyncio

    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "output"
    inbox = tmp_path / "adjustments.jsonl"
    observed = []

    async def understand(args):
        observed.append(tuple(args.guidance))
        (output / "contract.json").write_text(json.dumps(_contract(executable=True)))
        if len(observed) == 1:
            inbox.write_text(
                json.dumps(
                    {
                        "adjustment_id": "recheck",
                        "target_stage": "understand",
                        "instruction": "Recheck the configured endpoint.",
                    }
                )
                + "\n"
            )
        return 0

    async def ok(args):
        return 0

    monkeypatch.setattr(cli, "_understand", understand)
    monkeypatch.setattr(cli, "_build", ok)
    monkeypatch.setattr(cli, "_scenarios", ok)
    monkeypatch.setattr(cli, "load_written", lambda _: [object(), object()])
    monkeypatch.setattr("fi.alk.harness.provision.stop", lambda _: False)
    assert (
        asyncio.run(
            cli._auto(
                SimpleNamespace(
                    path=str(source),
                    name="example",
                    kind="repo",
                    out=str(output),
                    count=2,
                    model=None,
                    authoring_only=True,
                    job=_job(source),
                    adjustments_path=str(inbox),
                    guidance=["Keep existing lookup identifiers."],
                )
            )
        )
        == 0
    )
    assert len(observed) == 2
    for guidance in observed:
        assert "Test a failed lookup followed by recovery." in guidance
        assert "Keep existing lookup identifiers." in guidance
        assert any("require_tool_workflow" in item for item in guidance)
    assert "Recheck the configured endpoint." in observed[1]


def test_runtime_repair_keeps_job_intent(tmp_path):
    import asyncio
    from fi.alk.harness.authoring_runtime_validation import (
        RuntimeValidationError,
        validate_and_repair,
    )

    attempts = 0
    observed = []

    async def validate(*args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeValidationError("environment", "startup failed")
        return 2

    async def repair(phase, guidance):
        observed.append(guidance)
        return 0

    asyncio.run(
        validate_and_repair(
            _job(tmp_path), tmp_path, tmp_path, validate=validate, repair=repair
        )
    )
    assert len(observed) == 1
    assert "Test a failed lookup followed by recovery." in observed[0]
    assert "require_tool_workflow" in observed[0]
    assert "vertex_ai/gemini-3.7-flash" in observed[0]
    assert "GOOGLE_APPLICATION_CREDENTIALS" in observed[0]
    assert "GOOGLE_APPLICATION_CREDENTIALS_JSON" not in observed[0]
    assert "private-vault-reference" not in observed[0]
    assert "SIMULATOR_OPENAI_API_KEY" not in observed[0]


@pytest.mark.parametrize(
    "mode,fields,accepted",
    [
        ("unreachable", {}, False),
        ("import", {"module": "api"}, False),
        ("construct", {"module": "api", "callable": "lookup"}, False),
        (
            "construct",
            {"module": "api", "callable": "lookup", "factory": "Client()"},
            True,
        ),
        ("service", {"service": "catalog"}, False),
        ("service", {"service": "catalog", "endpoint": "/lookup"}, True),
    ],
)
def test_executable_tool_seams(mode, fields, accepted):
    from fi.alk.harness.contract import AgentContract, validate_tool_workflow

    contract = AgentContract.model_validate(
        {
            "agent": "example",
            "tools": [{"name": "lookup"}],
            "tool_entrypoints": [{"tool": "lookup", "mode": mode, **fields}],
        }
    )
    if accepted:
        validate_tool_workflow(contract)
    else:
        with pytest.raises(ValueError, match="required_tool_workflow_unavailable"):
            validate_tool_workflow(contract)


def test_runtime_validation_rechecks_tool_requirement(tmp_path):
    import asyncio
    from fi.alk.harness.authoring_runtime_validation import (
        RuntimeValidationError,
        validate_once,
    )

    (tmp_path / "contract.json").write_text(json.dumps(_contract(executable=False)))
    with pytest.raises(
        RuntimeValidationError, match="required_tool_workflow_unavailable"
    ):
        asyncio.run(validate_once(_job(tmp_path), tmp_path, tmp_path))


def test_job_requirement_is_in_serialized_schema(tmp_path):
    job = _job(tmp_path)
    restored = HarnessJob.model_validate_json(job.model_dump_json())
    assert restored.require_tool_workflow is True
    assert restored.guidance == ["Test a failed lookup followed by recovery."]
    assert (
        HarnessJob.model_json_schema()["properties"]["require_tool_workflow"]["default"]
        is False
    )


def test_authoring_context_does_not_expose_arbitrary_config_or_simulator_names(
    tmp_path,
):
    job = _job(tmp_path)
    job.agent.config.update(
        OPENAI_API_KEY="private-config-value",
        headers={"X-API-Key": "private-header-value"},
    )
    job.metadata["environment_value_names"] = [
        "LOCAL_MODEL_PROJECT",
        "SIMULATOR_OPENAI_API_KEY",
        "invalid=value",
        None,
    ]
    restored = HarnessJob.model_validate_json(job.model_dump_json())
    briefing = "\n".join(restored.authoring_guidance())
    assert "LOCAL_MODEL_PROJECT" in briefing
    assert "LOCAL_MODEL_PROJECT" in restored.available_target_environment_names()
    assert "GOOGLE_APPLICATION_CREDENTIALS" in restored.available_target_environment_names()
    assert "SIMULATOR_OPENAI_API_KEY" not in restored.available_target_environment_names()
    assert "invalid=value" not in restored.available_target_environment_names()
    assert "GOOGLE_APPLICATION_CREDENTIALS" in briefing
    assert "vertex_ai/gemini-3.7-flash" in briefing
    for excluded in (
        "private-config-value",
        "private-header-value",
        "SIMULATOR_OPENAI_API_KEY",
        "invalid=value",
        "private-vault-reference",
        "private-simulator-reference",
    ):
        assert excluded not in briefing


@pytest.mark.parametrize("model", ["", "  ", 42, {"name": "model"}])
def test_authoring_rejects_invalid_target_model(tmp_path, model):
    job = _job(tmp_path)
    job.agent.config["target_model"] = model
    with pytest.raises(ValueError, match="target_model_must_be_nonempty_string"):
        job.authoring_guidance()


def test_generic_job_briefs_authoring_on_its_execution_limit(tmp_path):
    job = _job(tmp_path)
    assert "standalone Dockerfile" not in "\n".join(job.authoring_guidance())
    job.metadata["generic_harness_v1"] = True
    briefing = "\n".join(job.authoring_guidance())
    assert "A standalone Dockerfile cannot be built or run" in briefing
    assert "does not prohibit source-owned Compose deployment when enabled" in briefing
    assert "Do not invent a replacement agent" in briefing


@pytest.mark.parametrize(
    ("target_model", "routed"),
    [
        ("vertex_ai/gemini-3.7-flash", True),
        ("litellm/x", True),
        ("OpenAI/gpt-4o", True),
        ("/x", True),
        # OpenAI's own model families stay on OpenAI's endpoint.
        ("gpt-4o", False),
        ("GPT-4o", False),
        ("o1", False),
        ("o1-pro", False),
        ("o3-mini", False),
        ("o4-mini", False),
        ("chatgpt-4o-latest", False),
        ("text-embedding-3-small", False),
        ("codex-mini-latest", False),
        ("gpt-oss-120b", False),
        ("davinci-002", False),
        ("babbage-002", False),
        ("whisper-1", False),
        ("tts-1", False),
        ("dall-e-3", False),
        ("omni-moderation-latest", False),
        ("computer-use-preview", False),
        ("gpt-image-1", False),
        ("ft:gpt-4o-mini-2024-07-18:acme::abc123", False),
        # Every other bare name is routed by the gateway, which serves the SDK's default
        # request style only for OpenAI's own models.
        ("gemini-2.0-flash", True),
        ("claude-sonnet-4-20250514", True),
        ("Llama-3.1-8B-Instruct", True),
        ("mistral-large-latest", True),
        ("deepseek-chat", True),
        ("pixtral-large-latest", True),
        ("kimi-k2-0905-preview", True),
        ("glm-4.6", True),
        ("sonar-pro", True),
        ("yi-large", True),
        ("qwq-32b", True),
        ("anthropic.claude-3-5-sonnet-20240620-v1:0", True),
        ("us.anthropic.claude-sonnet-4-20250514-v1:0", True),
        ("some-new-model", True),
        # Surrounding whitespace doesn't change the answer.
        (" gemini-2.0-flash", True),
        ("\tclaude-3", True),
        (" gpt-4o ", False),
        # The SDK strips openai/ and sends the rest, so the rest decides.
        ("openai/gpt-4o", False),
        ("openai/gemini-2.0-flash", True),
        ("openai/vertex_ai/x", True),
        ("", False),
        ("   ", False),
        (None, False),
        (42, False),
    ],
)
def test_routed_through_gateway_reads_the_first_segment_case_sensitively(
    target_model, routed
):
    from fi.alk.harness.job import routed_through_gateway

    assert routed_through_gateway(target_model) is routed


@pytest.mark.parametrize(
    "target_model", ["vertex_ai/gemini-3.7-flash", "litellm/x", "OpenAI/gpt-4o"]
)
def test_routed_target_model_is_briefed_to_use_the_openai_prefix(tmp_path, target_model):
    job = _job(tmp_path)
    job.agent.config["target_model"] = target_model
    briefing = "\n".join(job.authoring_guidance())
    assert f"openai/{target_model}" in briefing
    assert briefing.count("OpenAI Agents SDK") == 1
    assert "Agent(model=...) or RunConfig(model=...)" in briefing
    assert "OpenAIChatCompletionsModel(model=...) is sent unchanged" in briefing
    assert "takes its model as a name" not in briefing
    # A Compose project run as is gets no kit hook: the reading names the one line to add.
    assert "write in the contract's notes" in briefing
    assert 'set_default_openai_api("chat_completions")' in briefing
    # Whether a Compose project runs as is depends on the deployment, not the source.
    assert "when the kit runs this Compose project as is" in briefing


@pytest.mark.parametrize(
    ("target_model", "direct_names", "routed"),
    [
        ("prod-gpt4o", (), True),
        ("prod-gpt4o", ("prod-gpt4o",), False),
        (" prod-gpt4o ", ("prod-gpt4o",), False),
        ("openai/prod-gpt4o", ("prod-gpt4o",), False),
        ("prod-gpt4o", ("other-deployment",), True),
        ("vertex_ai/gemini-3.7-flash", ("vertex_ai/gemini-3.7-flash",), True),
    ],
)
def test_a_bare_name_the_job_lists_as_direct_is_not_routed(target_model, direct_names, routed):
    from fi.alk.harness.job import routed_through_gateway

    assert routed_through_gateway(target_model, direct_names) is routed


def test_a_job_listing_its_azure_deployment_name_gets_no_gateway_briefing(tmp_path):
    job = _job(tmp_path)
    job.agent.config["target_model"] = "prod-gpt4o"
    assert job.routes_target_model_through_gateway()
    assert "OpenAI Agents SDK" in "\n".join(job.authoring_guidance())
    job.agent.config["direct_model_names"] = ["prod-gpt4o"]
    assert not job.routes_target_model_through_gateway()
    assert "OpenAI Agents SDK" not in "\n".join(job.authoring_guidance())


@pytest.mark.parametrize("direct_model_names", ["prod-gpt4o", [""], ["ok", 3], {"a": 1}])
def test_direct_model_names_must_be_a_list_of_names(tmp_path, direct_model_names):
    from pydantic import ValidationError

    job = _job(tmp_path)
    data = job.model_dump(mode="json")
    data["agent"]["config"]["direct_model_names"] = direct_model_names
    with pytest.raises(ValidationError, match="direct_model_names_must_be_a_list_of_names"):
        HarnessJob.model_validate(data)


def test_a_routed_openai_prefixed_name_is_briefed_without_a_second_prefix(tmp_path):
    job = _job(tmp_path)
    job.agent.config["target_model"] = "openai/gemini-2.0-flash"
    briefing = "\n".join(job.authoring_guidance())
    assert "the requested model written as openai/gemini-2.0-flash:" in briefing
    assert "openai/openai/" not in briefing


@pytest.mark.parametrize("target_model", ["gpt-4o", "openai/gpt-4o", None])
def test_unrouted_target_model_gets_no_openai_prefix_briefing(tmp_path, target_model):
    job = _job(tmp_path)
    if target_model is None:
        del job.agent.config["target_model"]
    else:
        job.agent.config["target_model"] = target_model
    assert "OpenAI Agents SDK" not in "\n".join(job.authoring_guidance())


@pytest.mark.parametrize(
    ("entry", "kept"),
    [
        ("src/server.ts", "src/server.ts"),
        (" src/server.ts ", "src/server.ts"),
        ("/srv/app/server.ts", None),
        ("../server.ts", None),
        ("src/../server.ts", None),
        ("./server.ts", None),
        ("src\\server.ts", None),
        ("", None),
        (7, None),
    ],
)
def test_a_job_keeps_only_a_relative_entry_inside_its_source(tmp_path, entry, kept):
    data = _job(tmp_path).model_dump(mode="json")
    data["source"]["entry"] = entry

    assert HarnessJob.model_validate(data).source.entry == kept


@pytest.mark.parametrize(
    ("entry", "kept"),
    [("agents/a/server.py", "agents/a/server.py"), ("agents/b/server.py", None)],
)
def test_a_jobs_entry_must_sit_in_its_folder(tmp_path, entry, kept):
    data = _job(tmp_path).model_dump(mode="json")
    data["source"] = {
        "kind": "github",
        "repository": "acme/agents",
        "visibility": "public",
        "subfolder": "agents/a",
        "entry": entry,
    }

    assert HarnessJob.model_validate(data).source.entry == kept


def test_the_jobs_entry_is_named_to_the_reading_and_the_build(tmp_path):
    assert "picked" not in "\n".join(_job(tmp_path).authoring_guidance())
    data = _job(tmp_path).model_dump(mode="json")
    data["source"]["entry"] = "src/server.ts"

    briefing = "\n".join(HarnessJob.model_validate(data).authoring_guidance())

    assert "The person picked src/server.ts" in briefing
    assert "must start this file" in briefing
