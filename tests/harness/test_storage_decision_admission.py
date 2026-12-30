import json

import pytest

from fi.alk.harness.tools import accept_contract


def payload(**fields):
    return {
        "agent": "chat",
        "modality": "chat",
        "real_use_cases": ["Answer questions"],
        **fields,
    }


@pytest.mark.parametrize("store", [None, {}, {"kind": " "}])
def test_autonomous_discovery_requires_explicit_storage_decision(tmp_path, store):
    result = accept_contract(
        payload(data_store=store), tmp_path, require_setup_contract=True
    )
    assert result["is_error"]
    message = result["content"][0]["text"]
    assert "missing-storage-decision" in message
    assert "none" in message and "inspect the source" in message
    assert not (tmp_path / "contract.json").exists()


@pytest.mark.parametrize("kind", ["none", "filesystem", "in_process", "sqlite"])
def test_explicit_storage_decision_is_saved(tmp_path, kind):
    result = accept_contract(
        payload(data_store={"kind": kind}, runtime={"interface": {"kind": "callable"}}),
        tmp_path,
        require_setup_contract=True,
    )
    assert not result.get("is_error")
    assert (
        json.loads((tmp_path / "contract.json").read_text())["data_store"]["kind"]
        == kind
    )


def test_legacy_contracts_keep_optional_storage(tmp_path):
    assert not accept_contract(payload(), tmp_path).get("is_error")


def test_voice_contracts_keep_optional_storage(tmp_path):
    assert not accept_contract(
        payload(modality="voice"), tmp_path, require_setup_contract=True
    ).get("is_error")


@pytest.mark.parametrize("source_kind,required", [("repo", True), ("provider", False)])
def test_stage_scopes_setup_admission_to_repository_sources(
    tmp_path, monkeypatch, source_kind, required
):
    from types import SimpleNamespace
    from importlib import import_module

    understand = import_module("fi.alk.harness.understand")

    captured = {}

    def contract_tools(destination, available_evals, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(understand, "contract_tools", contract_tools)
    monkeypatch.setattr(
        understand,
        "read_only_session",
        lambda **kwargs: SimpleNamespace(builtins=(), workers={}),
    )
    monkeypatch.setattr(understand, "Stage", lambda *args, **kwargs: object())
    monkeypatch.setattr(understand, "load_skill", lambda _: "")
    source = SimpleNamespace(
        name="fixture",
        kind=source_kind,
        briefing=lambda: "",
        workdir=lambda: tmp_path,
        servers=lambda: {},
        builtin_tools=lambda: (),
        subfolder="",
    )
    understand.open_stage(source, out=tmp_path, require_setup_contract=True)
    assert captured["require_setup_contract"] is required


@pytest.mark.parametrize(
    "generic,interactive,required",
    [(True, False, True), (False, False, False), (True, True, False)],
)
def test_cli_requires_setup_only_for_autonomous_generic_discovery(
    tmp_path, monkeypatch, generic, interactive, required
):
    import asyncio
    from types import SimpleNamespace
    from fi.alk.harness import cli

    captured = {}

    def stage(source, **kwargs):
        captured.update(kwargs)
        return object(), tmp_path

    async def converse(*args, **kwargs):
        pass

    source = SimpleNamespace(name="fixture", kind="repo")
    monkeypatch.setattr(cli, "resolve", lambda *args, **kwargs: source)
    monkeypatch.setattr(cli, "open_stage", stage)
    monkeypatch.setattr(cli, "_converse", converse)
    monkeypatch.setattr(cli, "opening", lambda _: "")
    monkeypatch.setattr(cli, "_guidance", lambda _: "")
    monkeypatch.setattr(cli, "load", lambda _: None)
    args = SimpleNamespace(
        kind="repo",
        name="fixture",
        path=tmp_path,
        out=tmp_path,
        interactive=interactive,
        job=SimpleNamespace(metadata={"generic_harness_v1": generic}),
    )
    assert asyncio.run(cli._understand(args)) == 1
    assert captured["require_setup_contract"] is required
    assert captured["max_turns"] == (140 if required else 70)


@pytest.mark.parametrize(
    "runtime",
    [
        None,
        {},
        {"command": ["python", "-m", "agent_cli"]},
        {"interface": {}},
        {"interface": {"kind": " "}},
    ],
)
def test_autonomous_chat_requires_explicit_interface_before_saving(tmp_path, runtime):
    result = accept_contract(
        payload(data_store={"kind": "none"}, runtime=runtime),
        tmp_path,
        require_setup_contract=True,
    )
    assert result["is_error"]
    message = result["content"][0]["text"]
    assert "missing-chat-interface" in message
    assert "ALK_USER_MESSAGE" in message
    assert "interactive CLI" in message
    assert not (tmp_path / "contract.json").exists()


@pytest.mark.parametrize("kind", ["http", "callable", "command"])
def test_explicit_chat_interface_is_saved(tmp_path, kind):
    result = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={"interface": {"kind": kind, "port": 8000, "path": "/chat"}},
        ),
        tmp_path,
        require_setup_contract=True,
    )
    assert not result.get("is_error")
    saved = json.loads((tmp_path / "contract.json").read_text())
    assert saved["runtime"]["interface"]["kind"] == kind


ADK_WEB = ["adk", "web", "--port", "8080", "."]


def _adk_source(root, *apps):
    """A checkout holding one ADK app package for each name, as ``adk web`` finds them."""
    for app in apps:
        (root / app).mkdir(parents=True)
        (root / app / "__init__.py").write_text("from . import agent\n")
        (root / app / "agent.py").write_text("root_agent = None\n")
    return root


def test_adk_web_command_is_saved_without_a_written_interface(tmp_path):
    # The build writes ADK's own HTTP interface for this command, so the reading isn't asked
    # for one the source doesn't hold.
    source = _adk_source(tmp_path / "source", "support_agent")
    out = tmp_path / "out"
    result = accept_contract(
        payload(data_store={"kind": "none"}, runtime={"command": ADK_WEB}),
        out,
        source_root=source,
        require_setup_contract=True,
    )
    assert not result.get("is_error"), result["content"][0]["text"]
    saved = json.loads((out / "contract.json").read_text())
    assert saved["runtime"]["command"] == ADK_WEB
    assert not saved["runtime"].get("interface")


def test_adk_web_command_in_a_subfolder_is_saved_without_a_written_interface(tmp_path):
    source = tmp_path / "source"
    _adk_source(source / "agents" / "support", "support_agent")
    _adk_source(source, "another_agent")
    out = tmp_path / "out"
    result = accept_contract(
        payload(data_store={"kind": "none"}, runtime={"command": ADK_WEB}),
        out,
        source_root=source,
        require_setup_contract=True,
        subfolder="agents/support",
    )
    assert not result.get("is_error"), result["content"][0]["text"]
    assert (out / "contract.json").exists()


@pytest.mark.parametrize(
    "apps,command",
    [
        # Two apps: the build can't tell which one `adk web` serves, so it writes nothing.
        (("support_agent", "billing_agent"), ADK_WEB),
        (("",), ADK_WEB),
        (("support_agent",), ["python", "-m", "agent_cli"]),
    ],
)
def test_a_command_the_build_writes_no_interface_for_still_needs_one(tmp_path, apps, command):
    source = _adk_source(tmp_path / "source", *[app for app in apps if app])
    source.mkdir(parents=True, exist_ok=True)
    out = tmp_path / "out"
    result = accept_contract(
        payload(data_store={"kind": "none"}, runtime={"command": command}),
        out,
        source_root=source,
        require_setup_contract=True,
    )
    assert result["is_error"]
    assert "missing-chat-interface" in result["content"][0]["text"]
    assert not (out / "contract.json").exists()


def test_adk_web_command_without_the_source_still_needs_an_interface(tmp_path):
    result = accept_contract(
        payload(data_store={"kind": "none"}, runtime={"command": ADK_WEB}),
        tmp_path,
        require_setup_contract=True,
    )
    assert result["is_error"]
    assert "missing-chat-interface" in result["content"][0]["text"]


@pytest.mark.parametrize(
    "runtime,subfolder",
    [
        ({"command": ADK_WEB}, "agents/missing"),
        ({"command": ADK_WEB, "workdir": "elsewhere"}, "agents/support"),
    ],
)
def test_adk_web_command_the_folder_cannot_hold_still_needs_an_interface(
    tmp_path, runtime, subfolder
):
    source = tmp_path / "source"
    _adk_source(source / "agents" / "support", "support_agent")
    _adk_source(source / "elsewhere", "support_agent")
    result = accept_contract(
        payload(data_store={"kind": "none"}, runtime=runtime),
        tmp_path / "out",
        source_root=source,
        require_setup_contract=True,
        subfolder=subfolder,
    )
    assert result["is_error"]
    assert "missing-chat-interface" in result["content"][0]["text"]
    assert not (tmp_path / "out" / "contract.json").exists()


def test_adk_web_command_with_an_unsupported_interface_is_still_refused(tmp_path):
    source = _adk_source(tmp_path / "source", "support_agent")
    result = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={
                "command": ADK_WEB,
                "interface": {"kind": "websocket", "port": 8000, "path": "/ws"},
            },
        ),
        tmp_path / "out",
        source_root=source,
        require_setup_contract=True,
    )
    assert result["is_error"]
    assert "unsupported-chat-interface" in result["content"][0]["text"]


def test_setup_admission_returns_both_missing_decisions(tmp_path):
    result = accept_contract(payload(), tmp_path, require_setup_contract=True)
    assert result["is_error"]
    message = result["content"][0]["text"]
    assert "missing-storage-decision" in message
    assert "missing-chat-interface" in message
    assert not (tmp_path / "contract.json").exists()


@pytest.mark.parametrize("interface", [
    {"kind": "", "protocol": "acp"},
    {"kind": "acp", "protocol": "acp"},
    {"kind": "websocket", "port": 8000, "path": "/ws"},
    {"kind": "command", "protocol": "acp"},
    {"kind": "callable", "protocol": "openai_chat"},
])
def test_generated_chat_rejects_unsupported_transport(tmp_path, interface):
    result = accept_contract(
        payload(data_store={"kind": "none"}, runtime={"interface": interface}),
        tmp_path,
        require_setup_contract=True,
    )
    assert result["is_error"]
    message = result["content"][0]["text"]
    assert "http" in message and "callable" in message and "command" in message
    assert "fi.alk" in message and "json_template" in message
    assert not (tmp_path / "contract.json").exists()


@pytest.mark.parametrize("modality,required", [("voice", True), ("chat", False)])
def test_legacy_and_voice_websocket_admission_unchanged(tmp_path, modality, required):
    result = accept_contract(
        payload(modality=modality, runtime={"interface": {
            "kind": "websocket", "port": 8000, "path": "/ws",
        }}),
        tmp_path,
        require_setup_contract=required,
    )
    assert not result.get("is_error")


@pytest.mark.parametrize("required", [False, True])
def test_chat_interface_schema_teaches_the_supported_bridge(tmp_path, required):
    from fi.alk.harness.contract import RuntimeInterface
    from fi.alk.harness.tools import contract_tools

    server = contract_tools(tmp_path, require_setup_contract=required)
    schema = server.tools[0].input_schema
    fields = schema["properties"]["runtime"]["properties"]["interface"]["properties"]
    assert "command" in fields["kind"]["enum"]
    assert "mcp" in fields["kind"]["enum"]
    assert "websocket" in fields["kind"]["enum"]
    assert "Generated chat supports http, callable, command, or mcp" in fields["kind"]["description"]
    assert "JSON stdin" in fields["kind"]["description"]
    assert "require fi.alk" in fields["protocol"]["description"]
    canonical = RuntimeInterface.model_json_schema()["properties"]
    assert canonical["kind"]["description"] == fields["kind"]["description"]
    assert canonical["protocol"]["description"] == fields["protocol"]["description"]


def test_understand_passes_subfolder(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from fi.alk.harness import cli

    captured = {}

    def resolve(*args, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(name="fixture", kind="repo")

    async def converse(*args, **kwargs):
        pass

    monkeypatch.setattr(cli, "resolve", resolve)
    monkeypatch.setattr(cli, "open_stage", lambda *args, **kwargs: (object(), tmp_path))
    monkeypatch.setattr(cli, "_converse", converse)
    monkeypatch.setattr(cli, "opening", lambda _: "")
    monkeypatch.setattr(cli, "_guidance", lambda _: "")
    monkeypatch.setattr(cli, "load", lambda _: None)
    args = SimpleNamespace(
        kind="repo",
        name="fixture",
        path=tmp_path,
        out=tmp_path,
        interactive=False,
        job=SimpleNamespace(
            metadata={}, source=SimpleNamespace(subfolder="agents/a")
        ),
    )

    asyncio.run(cli._understand(args))

    assert captured["subfolder"] == "agents/a"


def test_callable_rejected_early_when_repo_has_no_callback_or_langgraph(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "cli.py").write_text("def main():\n    print('ok')\n", encoding="utf-8")
    out = tmp_path / "out"

    result = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={"interface": {"kind": "callable", "protocol": "fi.alk"}},
        ),
        out,
        source_root=source,
        require_setup_contract=True,
    )

    assert result["is_error"]
    message = result["content"][0]["text"]
    assert "callable-entrypoint-missing" in message
    assert "agent_callback" in message
    assert "langgraph.json" in message
    assert "http" in message
    assert "command" in message
    assert "command_input" in message
    assert not (out / "contract.json").exists()


@pytest.mark.parametrize(
    "definition",
    [
        "def agent_callback(messages):\n    return 'hi'\n",
        "async def agent_callback(messages):\n    return 'hi'\n",
    ],
)
def test_callable_accepted_with_module_level_agent_callback(tmp_path, definition):
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text(definition, encoding="utf-8")
    out = tmp_path / "out"

    result = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={"interface": {"kind": "callable", "protocol": "fi.alk"}},
        ),
        out,
        source_root=source,
        require_setup_contract=True,
    )

    assert not result.get("is_error"), result["content"][0]["text"]
    assert (out / "contract.json").is_file()


def test_callable_accepted_with_valid_langgraph_json_and_empty_command(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "graph.py").write_text("graph = object()\n", encoding="utf-8")
    (source / "langgraph.json").write_text(
        json.dumps({"graphs": {"agent": "./graph.py:graph"}}), encoding="utf-8"
    )
    out = tmp_path / "out"

    result = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={"interface": {"kind": "callable", "protocol": "fi.alk"}},
        ),
        out,
        source_root=source,
        require_setup_contract=True,
    )

    assert not result.get("is_error"), result["content"][0]["text"]
    assert (out / "contract.json").is_file()


def test_callable_rejected_when_command_set_without_agent_callback(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "graph.py").write_text("graph = object()\n", encoding="utf-8")
    (source / "langgraph.json").write_text(
        json.dumps({"graphs": {"agent": "./graph.py:graph"}}), encoding="utf-8"
    )
    out = tmp_path / "out"

    result = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={
                "command": ["python", "graph.py"],
                "interface": {"kind": "callable", "protocol": "fi.alk"},
            },
        ),
        out,
        source_root=source,
        require_setup_contract=True,
    )

    assert result["is_error"]
    message = result["content"][0]["text"]
    assert "callable-entrypoint-missing" in message
    assert "runtime.command" in message
    assert not (out / "contract.json").exists()


@pytest.mark.parametrize(
    ("config_text", "expected_code"),
    [
        ("{not-json", "langgraph_config_invalid"),
        (
            json.dumps({"graphs": {"first": "./graph.py:first", "second": "./graph.py:second"}}),
            "langgraph_graph_ambiguous",
        ),
        (
            json.dumps({"graphs": {"agent": "./missing.py:graph"}}),
            "langgraph_graph_invalid",
        ),
    ],
)
def test_callable_rejected_with_invalid_langgraph_json(
    tmp_path, config_text, expected_code
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "graph.py").write_text("first = second = object()\n", encoding="utf-8")
    (source / "langgraph.json").write_text(config_text, encoding="utf-8")
    out = tmp_path / "out"

    result = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={"interface": {"kind": "callable", "protocol": "fi.alk"}},
        ),
        out,
        source_root=source,
        require_setup_contract=True,
    )

    assert result["is_error"]
    message = result["content"][0]["text"]
    assert "callable-entrypoint-invalid" in message
    assert expected_code in message
    assert not (out / "contract.json").exists()


def test_callable_rejected_when_multiple_agent_callbacks_exist(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "first.py").write_text(
        "def agent_callback(messages):\n    return messages\n", encoding="utf-8"
    )
    (source / "second.py").write_text(
        "def agent_callback(messages):\n    return messages\n", encoding="utf-8"
    )
    out = tmp_path / "out"

    result = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={"interface": {"kind": "callable", "protocol": "fi.alk"}},
        ),
        out,
        source_root=source,
        require_setup_contract=True,
    )

    assert result["is_error"]
    message = result["content"][0]["text"]
    assert "callable-entrypoint-invalid" in message
    assert "callback_entrypoint_ambiguous" in message
    assert not (out / "contract.json").exists()


def test_callable_validation_respects_subfolder_scope(tmp_path):
    source = tmp_path / "source"
    (source / "agents" / "cli_only").mkdir(parents=True)
    (source / "agents" / "cli_only" / "cli.py").write_text("value = 1\n", encoding="utf-8")
    (source / "agents" / "callback_agent").mkdir(parents=True)
    (source / "agents" / "callback_agent" / "agent.py").write_text(
        "def agent_callback(messages):\n    return 'ok'\n", encoding="utf-8"
    )

    rejected = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={"interface": {"kind": "callable", "protocol": "fi.alk"}},
        ),
        tmp_path / "out-cli",
        source_root=source,
        require_setup_contract=True,
        subfolder="agents/cli_only",
    )
    assert rejected["is_error"]
    assert "callable-entrypoint-missing" in rejected["content"][0]["text"]

    accepted = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={"interface": {"kind": "callable", "protocol": "fi.alk"}},
        ),
        tmp_path / "out-cb",
        source_root=source,
        require_setup_contract=True,
        subfolder="agents/callback_agent",
    )
    assert not accepted.get("is_error"), accepted["content"][0]["text"]
    assert (tmp_path / "out-cb" / "contract.json").is_file()


def test_callable_accepted_when_submitted_without_source_root(tmp_path):
    out = tmp_path / "out"

    result = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={"interface": {"kind": "callable", "protocol": "fi.alk"}},
        ),
        out,
        source_root=None,
        require_setup_contract=True,
    )

    assert not result.get("is_error"), result["content"][0]["text"]
    assert (out / "contract.json").is_file()


def test_callable_validation_applies_only_when_setup_contract_required(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("def lookup(x):\n    return x\n", encoding="utf-8")

    non_setup = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={"interface": {"kind": "callable", "protocol": "fi.alk"}},
        ),
        tmp_path / "out-non-setup",
        source_root=source,
        require_setup_contract=False,
    )
    assert not non_setup.get("is_error"), non_setup["content"][0]["text"]
    assert (tmp_path / "out-non-setup" / "contract.json").is_file()

    setup_required = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={"interface": {"kind": "callable", "protocol": "fi.alk"}},
        ),
        tmp_path / "out-setup",
        source_root=source,
        require_setup_contract=True,
    )
    assert setup_required["is_error"]
    assert "callable-entrypoint-missing" in setup_required["content"][0]["text"]
    assert not (tmp_path / "out-setup" / "contract.json").exists()


def _langgraph_source(root, graphs: dict[str, str]):
    root.mkdir(parents=True, exist_ok=True)
    (root / "langgraph.json").write_text(
        json.dumps({"graphs": graphs}), encoding="utf-8"
    )
    return root


@pytest.mark.parametrize("generic", [True, False])
def test_conversational_build_refuses_a_command_without_an_interface(tmp_path, generic):
    import asyncio
    from types import SimpleNamespace
    from fi.alk.harness.builder import open_for_building
    from fi.alk.harness.sources import RepoSource
    from fi.alk.harness.tools import CONTRACT_SERVER

    src = tmp_path / "source"
    src.mkdir()
    (src / "agent.py").write_text("def respond(x): return x\n", encoding="utf-8")
    out = tmp_path / "out"
    stage = open_for_building(
        None,
        out=out,
        source=RepoSource(name="fixture", root=src),
        job=SimpleNamespace(metadata={"generic_harness_v1": generic}),
    )
    submit = stage.spec.servers[CONTRACT_SERVER].tools[0].handler
    result = asyncio.run(
        submit(
            payload(
                hard_constraints=["Never fabricate data"],
                data_store={"kind": "none"},
                runtime={
                    "command": [
                        "uv",
                        "run",
                        "uvicorn",
                        "app.fast_api_app:app",
                        "--port",
                        "8080",
                    ],
                    # The settings question is answered, so this test is about the interface only.
                    "required_environment": {"agent": []},
                },
            )
        )
    )
    if generic:
        assert result.get("is_error")
        assert "missing-chat-interface" in result["content"][0]["text"]
        assert not (out / "contract.json").exists()
    else:
        assert not result.get("is_error"), result["content"][0]["text"]
        assert (out / "contract.json").exists()


def test_conversational_build_briefs_runtime_capabilities(tmp_path):
    from types import SimpleNamespace
    from fi.alk.harness.builder import open_for_building
    from fi.alk.harness.compose_integration import runtime_capability_briefing
    from fi.alk.harness.sources import RepoSource

    src = tmp_path / "source"
    src.mkdir()
    stage = open_for_building(
        None,
        out=tmp_path / "out",
        source=RepoSource(name="fixture", root=src),
        job=SimpleNamespace(metadata={"generic_harness_v1": True}),
    )
    assert runtime_capability_briefing() in stage.spec.system_prompt


def test_langgraph_dev_command_is_saved_without_a_written_interface(tmp_path):
    source = _langgraph_source(tmp_path / "source", {"agent": "./agent.py:graph"})
    out = tmp_path / "out"
    result = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={"command": ["langgraph", "dev", "--config", "langgraph.json"]},
        ),
        out,
        source_root=source,
        require_setup_contract=True,
    )
    assert not result.get("is_error"), result["content"][0]["text"]
    assert (out / "contract.json").exists()


def test_langgraph_dev_with_two_graphs_and_no_model_still_needs_an_interface(tmp_path):
    source = _langgraph_source(
        tmp_path / "source",
        {"agent": "./agent.py:graph", "other": "./other.py:graph"},
    )
    out = tmp_path / "out"
    result = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={"command": ["langgraph", "dev", "--config", "langgraph.json"]},
        ),
        out,
        source_root=source,
        require_setup_contract=True,
    )
    assert result.get("is_error")
    assert "missing-chat-interface" in result["content"][0]["text"]
    assert not (out / "contract.json").exists()


@pytest.mark.parametrize(
    "kind,expected_ok",
    [
        ("adk_one", True),
        ("adk_two", False),
        ("langgraph_one", True),
        ("langgraph_two", False),
    ],
)
def test_save_and_seal_agree_on_framework_servers(tmp_path, kind, expected_ok):
    from fi.alk.harness.framework_servers import server_runtime

    source = tmp_path / "source"
    if kind == "adk_one":
        _adk_source(source, "support_agent")
        runtime = {"command": ADK_WEB}
    elif kind == "adk_two":
        _adk_source(source, "support_agent", "billing_agent")
        runtime = {"command": ADK_WEB}
    elif kind == "langgraph_one":
        _langgraph_source(source, {"agent": "./agent.py:graph"})
        runtime = {"command": ["langgraph", "dev", "--config", "langgraph.json"]}
    else:
        _langgraph_source(
            source, {"agent": "./agent.py:graph", "other": "./other.py:graph"}
        )
        runtime = {"command": ["langgraph", "dev", "--config", "langgraph.json"]}

    seal_accepts = server_runtime(source, runtime) is not None
    save_result = accept_contract(
        payload(data_store={"kind": "none"}, runtime=runtime),
        tmp_path / "out",
        source_root=source,
        require_setup_contract=True,
    )
    save_accepts = not save_result.get("is_error")
    assert save_accepts is expected_ok
    assert save_accepts is seal_accepts


@pytest.mark.parametrize(
    ("command", "include_interface"),
    [
        (["adk", "run", "llm_auditor"], True),
        (["adk", "run", "llm_auditor"], False),
        (["poetry", "run", "adk", "run", "llm_auditor"], True),
        (["uvx", "--from", "google-adk", "adk", "run", "llm_auditor"], True),
        (["python", "-m", "google.adk.cli", "eval", "llm_auditor"], True),
    ],
)
def test_adk_run_and_eval_refused_at_contract_save(tmp_path, command, include_interface):
    source = tmp_path / "source"
    _adk_source(source, "llm_auditor")
    out = tmp_path / "out"
    runtime: dict[str, object] = {"command": command}
    if include_interface:
        runtime["interface"] = {
            "kind": "command",
            "protocol": "fi.alk",
            "command_input": {"mode": "stdin_text"},
        }
    result = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime=runtime,
        ),
        out,
        source_root=source,
        require_setup_contract=True,
    )
    assert result.get("is_error")
    text = result["content"][0]["text"]
    assert "adk-interactive-cli-unsupported" in text
    assert "adk api_server" in text
    assert not (out / "contract.json").exists()


def test_callable_accepted_with_explicit_interface_entrypoint_and_empty_command(
    tmp_path,
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text(
        "def setup_tracing():\n    pass\n\n"
        "setup_tracing()\n\n"
        "def run_agent(message: str) -> str:\n"
        "    return f'echo:{message}'\n",
        encoding="utf-8",
    )
    (source / "star_mod.py").write_text("from agent import *\n", encoding="utf-8")
    (source / "dyn_mod.py").write_text(
        "def __getattr__(name):\n    return lambda msg: msg\n", encoding="utf-8"
    )
    (source / "backend").mkdir()
    (source / "backend" / "svc.py").write_text(
        "def run_agent(message: str) -> str:\n    return message\n", encoding="utf-8"
    )

    # 1. Explicit entrypoint + execution='auto' + command=[] succeeds
    ok = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={
                "execution": "auto",
                "command": [],
                "interface": {
                    "kind": "callable",
                    "protocol": "fi.alk",
                    "entrypoint": "agent:run_agent",
                },
            },
        ),
        tmp_path / "out_ok",
        source_root=source,
        require_setup_contract=True,
    )
    assert not ok.get("is_error"), ok["content"][0]["text"]

    # 2. Wildcard re-export and __getattr__ modules accepted
    for mod in ("star_mod:run_agent", "dyn_mod:dynamic_fn"):
        res = accept_contract(
            payload(
                data_store={"kind": "none"},
                runtime={
                    "execution": "auto",
                    "command": [],
                    "interface": {
                        "kind": "callable",
                        "protocol": "fi.alk",
                        "entrypoint": mod,
                    },
                },
            ),
            tmp_path / f"out_{mod.replace(':', '_')}",
            source_root=source,
            require_setup_contract=True,
        )
        assert not res.get("is_error"), res["content"][0]["text"]

    # 3. Backward-compatible execution='native' + non-empty command + explicit entrypoint accepted
    ok_native = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={
                "execution": "native",
                "command": ["python", "agent.py"],
                "interface": {
                    "kind": "callable",
                    "protocol": "fi.alk",
                    "entrypoint": "agent:run_agent",
                },
            },
        ),
        tmp_path / "out_native",
        source_root=source,
        require_setup_contract=True,
    )
    assert not ok_native.get("is_error"), ok_native["content"][0]["text"]

    # 4. Rejects non-existent symbol or module
    for bad_ep in ("agent:does_not_exist", "missing_mod:run_agent"):
        bad = accept_contract(
            payload(
                data_store={"kind": "none"},
                runtime={
                    "execution": "auto",
                    "command": [],
                    "interface": {
                        "kind": "callable",
                        "protocol": "fi.alk",
                        "entrypoint": bad_ep,
                    },
                },
            ),
            tmp_path / f"out_bad_{bad_ep.replace(':', '_')}",
            source_root=source,
            require_setup_contract=True,
        )
        assert bad.get("is_error")
        assert "callable-entrypoint-invalid" in bad["content"][0]["text"]

    # 5. Rejects workdir='backend' without subfolder (matches bundle import root at repo root)
    bad_wd = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={
                "execution": "auto",
                "workdir": "backend",
                "command": [],
                "interface": {
                    "kind": "callable",
                    "protocol": "fi.alk",
                    "entrypoint": "svc:run_agent",
                },
            },
        ),
        tmp_path / "out_bad_wd",
        source_root=source,
        require_setup_contract=True,
    )
    assert bad_wd.get("is_error")
    assert "callable-entrypoint-invalid" in bad_wd["content"][0]["text"]

    # 6. Rejects execution='compose', non-empty dockerfile, and execution='auto' with docker-compose.yml
    (source / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
    bad_df = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={
                "execution": "auto",
                "dockerfile": "Dockerfile",
                "command": [],
                "interface": {
                    "kind": "callable",
                    "protocol": "fi.alk",
                    "entrypoint": "agent:run_agent",
                },
            },
        ),
        tmp_path / "out_bad_df",
        source_root=source,
        require_setup_contract=True,
    )
    assert bad_df.get("is_error")
    assert "callable-entrypoint-invalid" in bad_df["content"][0]["text"]

    (source / "docker-compose.yml").write_text(
        "services:\n  agent:\n    build: .\n", encoding="utf-8"
    )
    for rt_override in (
        {"execution": "compose", "compose_file": "docker-compose.yml", "service": "agent"},
        {"execution": "auto"},
    ):
        bad_topo = accept_contract(
            payload(
                data_store={"kind": "none"},
                runtime={
                    **rt_override,
                    "command": [],
                    "interface": {
                        "kind": "callable",
                        "protocol": "fi.alk",
                        "entrypoint": "agent:run_agent",
                    },
                },
            ),
            tmp_path / f"out_bad_topo_{rt_override['execution']}",
            source_root=source,
            require_setup_contract=True,
        )
        assert bad_topo.get("is_error")
        assert "callable-entrypoint-invalid" in bad_topo["content"][0]["text"]


def test_command_rejected_at_save_contract_for_callable_only_python_module(tmp_path):
    rejected_sources = {
        "setup_tracing": (
            "def setup_tracing():\n    pass\n\n"
            "setup_tracing()\n\n"
            "def run_agent(message: str) -> str:\n    return message\n"
        ),
        "otel_instrumentor": (
            "from openinference import OpenAIInstrumentor\n"
            "from opentelemetry import trace\n"
            "import logging\n\n"
            "tp = object()\n"
            "trace.set_tracer_provider(tp)\n"
            "tp.add_span_processor(object())\n"
            "logging.getLogger().setLevel('INFO')\n"
            "OpenAIInstrumentor().instrument(tracer_provider=tp)\n\n"
            "def run_agent(message: str) -> str:\n    return message\n"
        ),
        "nest_asyncio": (
            "import nest_asyncio\n"
            "nest_asyncio.apply()\n\n"
            "def run_agent(message: str) -> str:\n    return message\n"
        ),
        "direct_print": (
            "print('Store loaded')\n\n"
            "def run_agent(message: str) -> str:\n    return message\n"
        ),
        "openai_ctor_and_register": (
            "import os\n"
            "import logging\n"
            "from openai import OpenAI\n"
            "from fi_instrumentation import register\n\n"
            "API_KEY = os.getenv('OPENAI_API_KEY')\n"
            "logger = logging.getLogger(__name__)\n"
            "client = OpenAI()\n"
            "tracer_provider = register(project_name='travel')\n\n"
            "def run_agent(message: str) -> str:\n    return message\n"
        ),
    }
    for case_name, code in rejected_sources.items():
        src = tmp_path / f"rej_{case_name}"
        src.mkdir()
        (src / "agent.py").write_text(code, encoding="utf-8")
        res = accept_contract(
            payload(
                data_store={"kind": "none"},
                runtime={
                    "execution": "native",
                    "command": ["python", "agent.py"],
                    "interface": {
                        "kind": "command",
                        "protocol": "fi.alk",
                        "command_input": {"mode": "stdin_text"},
                    },
                },
            ),
            tmp_path / f"out_rej_{case_name}",
            source_root=src,
            require_setup_contract=True,
        )
        assert res.get("is_error"), case_name
        text = res["content"][0]["text"]
        assert "command-entrypoint-not-cli" in text, case_name
        assert "agent:run_agent" in text, case_name

    allowed_sources = {
        "main_guard": (
            "def run_agent(message: str) -> str:\n    return message\n"
            "if __name__ == '__main__':\n    print(run_agent('hi'))\n"
        ),
        "sys_stdin": (
            "import sys\n"
            "def run_agent(message: str) -> str:\n    return message\n"
            "print(run_agent(sys.stdin.read()))\n"
        ),
        "open_fd0": (
            "def run_agent(message: str) -> str:\n    return message\n"
            "print(run_agent(open(0).read()))\n"
        ),
        "dev_stdin": (
            "def run_agent(message: str) -> str:\n    return message\n"
            "print(run_agent(open('/dev/stdin').read()))\n"
        ),
        "os_read_fd0": (
            "import os\n"
            "def run_agent(message: str) -> str:\n    return message\n"
            "print(run_agent(os.read(0, 4096).decode()))\n"
        ),
        "argparse_cli": (
            "import argparse\n"
            "def run_agent(message: str) -> str:\n    return message\n"
            "argparse.ArgumentParser()\n"
        ),
        "fileinput_cli": (
            "import fileinput\n"
            "def run_agent(message: str) -> str:\n    return message\n"
        ),
        "thin_wrapper": (
            "from app.cli import chat_loop\n"
            "def run_agent(message: str) -> str:\n    return message\n"
            "chat_loop()\n"
        ),
        "nested_prompt_reader": (
            "def read_prompt():\n    return input()\n"
            "def run_agent(message: str) -> str:\n    return message\n"
            "print(run_agent(read_prompt()))\n"
        ),
        "synthetic_no_callable": "print('ready')\n",
        "assigned_imported_reader": (
            "from app.io import read_message\n"
            "def respond(msg):\n    return msg\n"
            "msg = read_message()\n"
            "print(respond(msg))\n"
        ),
        "for_loop_imported_reader": (
            "from app.io import read_lines\n"
            "def respond(msg):\n    return msg\n"
            "for line in read_lines():\n    print(line)\n"
        ),
        "with_imported_session": (
            "from app.cli import session\n"
            "def respond(msg):\n    return msg\n"
            "with session():\n    pass\n"
        ),
        "compound_main_guard": (
            "def run_agent(message: str) -> str:\n    return message\n"
            "if __name__ == '__main__' and True:\n    print('ok')\n"
        ),
        "aliased_sys_stdin": (
            "import sys as _sys\n"
            "def run_agent(message: str) -> str:\n    return message\n"
            "data = _sys.stdin.read()\n"
        ),
        "private_local_runner": (
            "from app.io import read_stdin_json, write_stdout\n"
            "def respond(message):\n    return message\n"
            "def _run():\n    write_stdout(respond(read_stdin_json()))\n"
            "_run()\n"
        ),
        "zero_arg_public_runner": (
            "from app.io import read_stdin_json\n"
            "def respond(message):\n    return message\n"
            "def run_cli():\n    print(respond(read_stdin_json()))\n"
            "run_cli()\n"
        ),
        "module_bound_object_method": (
            "from app.bot import ChatBot\n"
            "def respond(message):\n    return message\n"
            "bot = ChatBot(respond)\n"
            "bot.interact()\n"
        ),
    }
    for case_name, code in allowed_sources.items():
        src = tmp_path / f"ok_{case_name}"
        src.mkdir()
        (src / "agent.py").write_text(code, encoding="utf-8")
        res = accept_contract(
            payload(
                data_store={"kind": "none"},
                runtime={
                    "execution": "native",
                    "command": ["python", "agent.py"],
                    "interface": {
                        "kind": "command",
                        "protocol": "fi.alk",
                        "command_input": {"mode": "stdin_text"},
                    },
                },
            ),
            tmp_path / f"out_ok_{case_name}",
            source_root=src,
            require_setup_contract=True,
        )
        assert not res.get("is_error"), f"{case_name}: {res['content'][0]['text']}"

    # Console script from [project.scripts] is never rejected
    src_script = tmp_path / "ok_console_script"
    src_script.mkdir()
    (src_script / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n'
        '[project.scripts]\ndemo-cli = "agent:run_agent"\n',
        encoding="utf-8",
    )
    (src_script / "agent.py").write_text(
        "def run_agent(message: str) -> str:\n    return message\n", encoding="utf-8"
    )
    res_script = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={
                "execution": "native",
                "command": ["demo-cli"],
                "interface": {
                    "kind": "command",
                    "protocol": "fi.alk",
                    "command_input": {"mode": "stdin_text"},
                },
            },
        ),
        tmp_path / "out_ok_script",
        source_root=src_script,
        require_setup_contract=True,
    )
    assert not res_script.get("is_error"), res_script["content"][0]["text"]


def test_hayhooks_single_turn_run_api_rejected_when_multiturn_chat_exists(tmp_path):
    """Pinning .run_api/.run_api_async on a Hayhooks wrapper with fillable chat is refused."""
    # 1. Subfolder vision-agent shape: run_api + async run_chat_completion_async
    cookbook = tmp_path / "cookbook"
    sub = cookbook / "multimodal_agent" / "vision-enabled-agent"
    sub.mkdir(parents=True)
    (sub / "pipeline_wrapper.py").write_text(
        "from typing import Optional\n"
        "from hayhooks import BasePipelineWrapper\n\n"
        "class PipelineWrapper(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.ready = True\n\n"
        "    def run_api(self, query: str, image_path: Optional[str] = None) -> str:\n"
        "        return f'api:{query}'\n\n"
        "    async def run_api_async(self, query: str) -> str:\n"
        "        return f'api-async:{query}'\n\n"
        "    async def run_chat_completion_async(\n"
        "        self, model: str, messages: list[dict], body: dict\n"
        "    ):\n"
        "        return '|'.join(m['content'] for m in messages)\n",
        encoding="utf-8",
    )

    for pinned in (
        "pipeline_wrapper:PipelineWrapper.run_api",
        "pipeline_wrapper:PipelineWrapper.run_api_async",
    ):
        rejected = accept_contract(
            payload(
                data_store={"kind": "none"},
                runtime={
                    "execution": "auto",
                    "workdir": "multimodal_agent/vision-enabled-agent",
                    "command": [],
                    "interface": {
                        "kind": "callable",
                        "protocol": "fi.alk",
                        "entrypoint": pinned,
                    },
                },
            ),
            tmp_path / f"out_rej_{pinned.split('.')[-1]}",
            source_root=cookbook,
            subfolder="multimodal_agent/vision-enabled-agent",
            require_setup_contract=True,
        )
        assert rejected.get("is_error"), pinned
        text = rejected["content"][0]["text"]
        assert "callable-entrypoint-invalid" in text
        assert "pipeline_wrapper:PipelineWrapper" in text
        assert "run_chat_completion_async" in text

    # Class entrypoint and explicit multi-turn chat method are both accepted.
    for allowed_ep in (
        "pipeline_wrapper:PipelineWrapper",
        "pipeline_wrapper:PipelineWrapper.run_chat_completion_async",
    ):
        accepted = accept_contract(
            payload(
                data_store={"kind": "none"},
                runtime={
                    "execution": "auto",
                    "workdir": "multimodal_agent/vision-enabled-agent",
                    "command": [],
                    "interface": {
                        "kind": "callable",
                        "protocol": "fi.alk",
                        "entrypoint": allowed_ep,
                    },
                },
            ),
            tmp_path / f"out_ok_{allowed_ep.replace(':', '_').replace('.', '_')}",
            source_root=cookbook,
            subfolder="multimodal_agent/vision-enabled-agent",
            require_setup_contract=True,
        )
        assert not accepted.get("is_error"), accepted["content"][0]["text"]

    # 2. Aliased import, module-attribute base, local intermediate base, and __call__ class
    variants = {
        "sync_chat_aliased_base": (
            "from hayhooks.server.pipelines.base import BasePipelineWrapper as BPW\n"
            "class PipelineWrapper(BPW):\n"
            "    def run_api(self, question: str) -> str:\n"
            "        return question\n"
            "    def run_chat_completion(self, model: str, messages: list[dict], body: dict) -> str:\n"
            "        return messages[-1]['content']\n",
            "pipeline_wrapper:PipelineWrapper",
        ),
        "module_attr_and_transitive_base": (
            "import hayhooks as hh\n"
            "class BaseWrapper(hh.BasePipelineWrapper):\n"
            "    def setup(self): pass\n"
            "class PipelineWrapper(BaseWrapper):\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    def run_chat_completion(self, messages: list[dict], model: str = 'default') -> str:\n"
            "        return messages[-1]['content']\n",
            "pipeline_wrapper:PipelineWrapper",
        ),
        "callable_class_prefers_chat_method": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def __call__(self, x): return x\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    async def run_chat_completion_async(self, model: str, messages: list[dict], body: dict):\n"
            "        return messages[-1]['content']\n",
            "pipeline_wrapper:PipelineWrapper.run_chat_completion_async",
        ),
        "stub_sync_chat_with_real_async_chat": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    def run_chat_completion(self, model: str, messages: list[dict], body: dict):\n"
            "        raise NotImplementedError('use async')\n"
            "    async def run_chat_completion_async(self, model: str, messages: list[dict], body: dict):\n"
            "        return messages[-1]['content']\n",
            "pipeline_wrapper:PipelineWrapper.run_chat_completion_async",
        ),
        "prompt_sync_chat_with_real_async_chat": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    def run_chat_completion(self, prompt: str) -> str:\n"
            "        return prompt\n"
            "    async def run_chat_completion_async(self, model: str, messages: list[dict], body: dict):\n"
            "        return messages[-1]['content']\n",
            "pipeline_wrapper:PipelineWrapper.run_chat_completion_async",
        ),
    }
    for name, (code, expected_suggestion) in variants.items():
        src = tmp_path / f"src_{name}"
        src.mkdir()
        (src / "pipeline_wrapper.py").write_text(code, encoding="utf-8")
        res = accept_contract(
            payload(
                data_store={"kind": "none"},
                runtime={
                    "execution": "auto",
                    "command": [],
                    "interface": {
                        "kind": "callable",
                        "protocol": "fi.alk",
                        "entrypoint": "pipeline_wrapper:PipelineWrapper.run_api",
                    },
                },
            ),
            tmp_path / f"out_{name}",
            source_root=src,
            require_setup_contract=True,
        )
        assert res.get("is_error"), name
        text = res["content"][0]["text"]
        assert "callable-entrypoint-invalid" in text, name
        assert f"'{expected_suggestion}'" in text, f"{name}: {text}"


def test_hayhooks_run_api_accepted_when_chat_unfillable_stub_absent_or_plain_class(
    tmp_path,
):
    """Variant A/C, unfillable/stub chat, api-only wrappers, and plain classes stay unaffected."""
    cases = {
        "variant_a_thread_id_chat": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, question: str) -> str:\n"
            "        return question\n"
            "    def run_chat_completion(self, thread_id: str) -> str:\n"
            "        return thread_id\n"
        ),
        "variant_c_unfillable_api_and_thread_id": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, urls: list[str], question: str) -> str:\n"
            "        return question\n"
            "    def run_chat_completion(self, thread_id: str) -> str:\n"
            "        return thread_id\n"
        ),
        "extra_required_pos_param": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    def run_chat_completion(self, model, messages, body, tenant_id):\n"
            "        return tenant_id\n"
        ),
        "extra_required_kwonly_param": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    def run_chat_completion(self, model, messages, body, *, tenant_id):\n"
            "        return tenant_id\n"
        ),
        "posonly_messages": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    def run_chat_completion(self, model, messages, body, /):\n"
            "        return messages[-1]['content']\n"
        ),
        "stub_not_implemented": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    def run_chat_completion(self, model, messages, body):\n"
            "        '''Not supported.'''\n"
            "        raise NotImplementedError('no chat')\n"
        ),
        "stub_pass": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    def run_chat_completion(self, model, messages, body):\n"
            "        pass\n"
        ),
        "staticmethod_chat": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    @staticmethod\n"
            "    def run_chat_completion(model, messages, body):\n"
            "        return messages[-1]['content']\n"
        ),
        "classmethod_chat": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    @classmethod\n"
            "    def run_chat_completion(cls, model, messages, body):\n"
            "        return messages[-1]['content']\n"
        ),
        "decorated_chat": (
            "from hayhooks import BasePipelineWrapper\n"
            "def trace(fn): return fn\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    @trace\n"
            "    def run_chat_completion(self, model, messages, body):\n"
            "        return messages[-1]['content']\n"
        ),
        "non_self_param_with_stub_sync_chat": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    def run_chat_completion(self, model, messages, body):\n"
            "        raise NotImplementedError('use async')\n"
            "    async def run_chat_completion_async(this, model, messages, body):\n"
            "        return messages[-1]['content']\n"
        ),
        "api_only": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
        ),
        "plain_class_not_hayhooks": (
            "class PipelineWrapper:\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    def run_chat_completion(self, model, messages, body):\n"
            "        return messages[-1]['content']\n"
        ),
        "other_package_base_pipeline_wrapper": (
            "from other_pkg import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    def run_chat_completion(self, model, messages, body):\n"
            "        return messages[-1]['content']\n"
        ),
        "local_shadowed_base_pipeline_wrapper": (
            "class BasePipelineWrapper:\n"
            "    pass\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    def run_chat_completion(self, model, messages, body):\n"
            "        return messages[-1]['content']\n"
        ),
    }
    for name, code in cases.items():
        src = tmp_path / f"ok_{name}"
        src.mkdir()
        (src / "pipeline_wrapper.py").write_text(code, encoding="utf-8")
        res = accept_contract(
            payload(
                data_store={"kind": "none"},
                runtime={
                    "execution": "auto",
                    "command": [],
                    "interface": {
                        "kind": "callable",
                        "protocol": "fi.alk",
                        "entrypoint": "pipeline_wrapper:PipelineWrapper.run_api",
                    },
                },
            ),
            tmp_path / f"out_ok_{name}",
            source_root=src,
            require_setup_contract=True,
        )
        assert not res.get("is_error"), f"{name}: {res['content'][0]['text']}"


def test_command_not_cli_suggests_hayhooks_class_entrypoint(tmp_path):
    """When authoring tries kind='command' on pipeline_wrapper.py, suggest class entrypoint."""
    src = tmp_path / "hayhooks_repo"
    src.mkdir()
    (src / "pipeline_wrapper.py").write_text(
        "from hayhooks import BasePipelineWrapper\n\n"
        "class PipelineWrapper(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.ready = True\n\n"
        "    def run_api(self, query: str) -> str:\n"
        "        return query\n\n"
        "    async def run_chat_completion_async(self, model: str, messages: list[dict], body: dict):\n"
        "        return messages[-1]['content']\n",
        encoding="utf-8",
    )
    res = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={
                "execution": "native",
                "command": ["python", "pipeline_wrapper.py"],
                "interface": {
                    "kind": "command",
                    "protocol": "fi.alk",
                    "command_input": {"mode": "stdin_text"},
                },
            },
        ),
        tmp_path / "out_cmd",
        source_root=src,
        require_setup_contract=True,
    )
    assert res.get("is_error")
    text = res["content"][0]["text"]
    assert "command-entrypoint-not-cli" in text
    assert "'entrypoint': 'pipeline_wrapper:PipelineWrapper'" in text

    # Non-Hayhooks plain class keeps recommending Class.method.
    plain = tmp_path / "plain_repo"
    plain.mkdir()
    (plain / "agent.py").write_text(
        "class PlainAgent:\n"
        "    def run_api(self, query: str) -> str:\n"
        "        return query\n",
        encoding="utf-8",
    )
    res_plain = accept_contract(
        payload(
            data_store={"kind": "none"},
            runtime={
                "execution": "native",
                "command": ["python", "agent.py"],
                "interface": {
                    "kind": "command",
                    "protocol": "fi.alk",
                    "command_input": {"mode": "stdin_text"},
                },
            },
        ),
        tmp_path / "out_plain",
        source_root=plain,
        require_setup_contract=True,
    )
    assert res_plain.get("is_error")
    assert "'entrypoint': 'agent:PlainAgent.run_api'" in res_plain["content"][0]["text"]

    # Earlier stub/non-fillable chat shadowing real run_chat_completion_async or run_api emits concrete Class.method.
    shadowed_cases = {
        "stub_chat_before_async_chat": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_chat_completion(self, model, messages, body):\n"
            "        raise NotImplementedError('use async')\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    async def run_chat_completion_async(self, model, messages, body):\n"
            "        return messages[-1]['content']\n",
            "pipeline_wrapper:PipelineWrapper.run_chat_completion_async",
        ),
        "prompt_chat_before_async_chat": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_chat_completion(self, prompt: str) -> str:\n"
            "        return prompt\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n"
            "    async def run_chat_completion_async(self, model, messages, body):\n"
            "        return messages[-1]['content']\n",
            "pipeline_wrapper:PipelineWrapper.run_chat_completion_async",
        ),
        "stub_chat_before_api": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    def run_chat_completion(self, model, messages, body):\n"
            "        raise NotImplementedError('no chat')\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n",
            "pipeline_wrapper:PipelineWrapper.run_api",
        ),
        "staticmethod_chat_before_api": (
            "from hayhooks import BasePipelineWrapper\n"
            "class PipelineWrapper(BasePipelineWrapper):\n"
            "    @staticmethod\n"
            "    def run_chat_completion(model, messages, body):\n"
            "        return messages[-1]['content']\n"
            "    def run_api(self, query: str) -> str:\n"
            "        return query\n",
            "pipeline_wrapper:PipelineWrapper.run_api",
        ),
    }
    for name, (code, expected_ep) in shadowed_cases.items():
        sdir = tmp_path / f"shadow_{name}"
        sdir.mkdir()
        (sdir / "pipeline_wrapper.py").write_text(code, encoding="utf-8")
        res_s = accept_contract(
            payload(
                data_store={"kind": "none"},
                runtime={
                    "execution": "native",
                    "command": ["python", "pipeline_wrapper.py"],
                    "interface": {
                        "kind": "command",
                        "protocol": "fi.alk",
                        "command_input": {"mode": "stdin_text"},
                    },
                },
            ),
            tmp_path / f"out_shadow_{name}",
            source_root=sdir,
            require_setup_contract=True,
        )
        assert res_s.get("is_error"), name
        assert f"'entrypoint': '{expected_ep}'" in res_s["content"][0]["text"], (
            f"{name}: {res_s['content'][0]['text']}"
        )

