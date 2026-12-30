from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from fi.alk.harness.bindings import AgentTool, agent_call_problems
from fi.alk.harness.contract import AgentContract
from fi.alk.providers.agent import AgentBuildError, build_authored_agent
from fi.alk.providers.setup_hash import compute_setup_hash

AUTHORED = Path(__file__).parent / "fixtures" / "authored"


def _contract(**fields: object) -> dict:
    return AgentContract.model_validate({"agent": "test-agent", **fields}).model_dump(
        mode="json"
    )


def _only_tool(
    *, spec: dict | None = None, entrypoints: list[dict] | None = None
) -> dict:
    contract = _contract(
        tools=[{"name": "lookup", **(spec or {})}], tool_entrypoints=entrypoints or []
    )
    return build_authored_agent(contract)["tools"][0]


@pytest.mark.parametrize(
    "case",
    [
        "chat_source",
        "voice_source",
        "no_prompt",
        "no_tools",
        "service_tool",
        "traceai_instrumented",
        "opentelemetry_instrumented",
    ],
)
def test_recorded_contracts_give_expected_agent(case: str) -> None:
    recorded = json.loads((AUTHORED / f"{case}.json").read_text())

    agent = build_authored_agent(recorded["contract"])

    assert agent == recorded["agent"]
    assert agent["kind"] == "source"
    assert agent["provider_ref"] is None
    assert [unit["shape"] for unit in agent["behaviour"]] == ["external"]


@pytest.mark.parametrize(
    ("entrypoints", "expected_kind"),
    [
        ([{"tool": "lookup", "mode": "service"}], "http"),
        ([{"tool": "lookup", "mode": "import"}], "builtin"),
        ([{"tool": "lookup", "mode": "construct"}], "builtin"),
        ([{"tool": "lookup", "mode": "unreachable"}], "unknown"),
        ([{"tool": "lookup", "mode": "grpc"}], "unknown"),
        ([{"tool": "other", "mode": "service"}], "unknown"),
        ([], "unknown"),
        (
            [
                {"tool": "lookup", "mode": "service"},
                {"tool": "lookup", "mode": "import"},
            ],
            "http",
        ),
    ],
    ids=[
        "service",
        "import",
        "construct",
        "unreachable",
        "unknown_word",
        "other_tool",
        "no_entry",
        "first_entry_wins",
    ],
)
def test_authored_tool_kind(entrypoints: list[dict], expected_kind: str) -> None:
    tool = _only_tool(
        entrypoints=[{**entry, "endpoint": "/lookup"} for entry in entrypoints]
    )

    assert tool["kind"] == expected_kind
    assert tool["endpoint"] is None


def test_authored_tool_parameters() -> None:
    assert _only_tool(spec={"args": []})["parameters"] is None
    assert _only_tool(
        spec={
            "args": ["order_id", "region"],
            "arg_values": {"region": ["eu", "us"], "order_id": "A-1"},
        }
    )["parameters"] == {
        "type": "object",
        "properties": {"order_id": {}, "region": {"enum": ["eu", "us"]}},
        "required": [],
    }
    assert _only_tool(
        spec={
            "args": ["order_id", "region"],
            "arg_required": ["order_id"],
            "arg_values": {"region": ["eu", "us"], "order_id": "A-1"},
        }
    )["parameters"] == {
        "type": "object",
        "properties": {"order_id": {}, "region": {"enum": ["eu", "us"]}},
        "required": ["order_id"],
    }


def test_a_call_leaving_out_unrecorded_arguments_is_not_refused() -> None:
    """When a contract records no arg_required for a tool, authored tool parameters must
    leave required empty so calls omitting optional parameters are not refused."""
    contract = _contract(
        tools=[
            {
                "name": "search_threads",
                "description": "Search email threads.",
                "args": ["query", "pageSize", "pageToken", "includeTrash", "view"],
            },
            {
                "name": "get_return_status",
                "description": "Look up a return by return_id or order_id.",
                "args": ["order_id", "return_id"],
            },
        ]
    )
    agent = build_authored_agent(contract)
    agent_tools = [
        AgentTool(
            name=tool["name"],
            description=tool["description"] or "",
            parameters=tool["parameters"],
            admission="routed",
        )
        for tool in agent["tools"]
    ]

    assert agent_call_problems(agent_tools, "search_threads", {"query": "O22"}) == []
    assert (
        agent_call_problems(agent_tools, "get_return_status", {"order_id": "O462"})
        == []
    )


@pytest.mark.parametrize("modality", ["sms", "", ["voice", "chat"]])
def test_authored_rejects_modality(modality: object) -> None:
    with pytest.raises(AgentBuildError) as raised:
        build_authored_agent(_contract(modality=modality))

    assert str(raised.value) == "agent_invalid"
    assert raised.value.detail == "modality"


def test_authored_is_pure_and_hash_is_stable_for_one_document() -> None:
    contract = json.loads((AUTHORED / "voice_source.json").read_text())["contract"]
    before = copy.deepcopy(contract)

    first = build_authored_agent(contract)
    second = build_authored_agent(contract)

    assert contract == before
    assert first == second
    assert first["setup_hash"] == compute_setup_hash(first)


def test_authored_reads_the_redacted_document() -> None:
    agent = build_authored_agent(
        _contract(
            tools=[
                {
                    "name": "login",
                    "args": ["user", "password"],
                    "arg_values": {"password": ["hunter2", "s3cret"]},
                }
            ],
            dependencies=[{"name": "db", "reached": {"dsn_env": "ORDERS_DSN"}}],
            data_schema={"accounts": {"api_key": "sk-live-1", "columns": ["id"]}},
            base_environment={"accounts": [{"id": 1}]},
        )
    )
    stored = agent["extension"]["contract"]

    assert agent["tools"][0]["parameters"]["properties"]["password"] == {}
    assert stored["tools"][0]["arg_values"]["password"] == "[redacted]"
    assert stored["dependencies"][0]["reached"]["dsn_env"] == "ORDERS_DSN"
    assert stored["data_schema"] == {
        "accounts": {"api_key": "[redacted]", "columns": ["id"]}
    }
    assert "base_environment" not in stored
    assert "hunter2" not in json.dumps(agent)


def test_authored_keeps_the_host_of_a_url_with_a_placeholder_port() -> None:
    agent = build_authored_agent(
        _contract(
            data_schema={
                "braces": "http://{HOST}:{PORT}/v1?token=abc",
                "shell": "http://localhost:${PORT}/v1#frag",
                "numeric": "http://localhost:8080/v1",
            }
        )
    )
    stored = agent["extension"]["contract"]["data_schema"]

    assert stored["braces"] == "http://{host}/v1"
    assert stored["shell"] == "http://localhost/v1"
    assert stored["numeric"] == "http://localhost:8080/v1"


def test_framework_written_beside_contract() -> None:
    contract = _contract()
    framework = {"name": "other", "version": "1.2", "label": "dspy"}

    agent = build_authored_agent(contract, framework=framework)

    assert set(agent["extension"]) == {"contract", "framework"}
    assert agent["extension"]["framework"] == framework
    assert agent["setup_hash"] == compute_setup_hash(agent)
    assert agent["setup_hash"] != build_authored_agent(contract)["setup_hash"]


def test_no_framework_leaves_extension_and_hash() -> None:
    recorded = json.loads((AUTHORED / "chat_source.json").read_text())

    agent = build_authored_agent(recorded["contract"], framework=None)

    assert agent == recorded["agent"]
    assert set(agent["extension"]) == {"contract"}


_ABSENT = object()


def _chat_contract() -> dict:
    # A raw dict, not through AgentContract, so a model of any shape reaches
    # build_authored_agent unchanged.
    return copy.deepcopy(
        json.loads((AUTHORED / "chat_source.json").read_text())["contract"]
    )


@pytest.mark.parametrize(
    "model",
    [_ABSENT, None, "gpt-4o", {"name": "  "}],
    ids=["absent", "none", "raw-string", "blank-name"],
)
def test_no_model_leaves_the_document_and_hash(model: object) -> None:
    recorded = json.loads((AUTHORED / "chat_source.json").read_text())
    contract = _chat_contract()
    expected = copy.deepcopy(recorded["agent"])
    if model is not _ABSENT:
        contract["model"] = model
        # The stored contract echoes the value whatever its shape, so only that
        # echo and the hash over it may differ from the recorded document.
        expected["extension"]["contract"]["model"] = model
        expected["setup_hash"] = compute_setup_hash(expected)

    agent = build_authored_agent(contract)

    assert agent["model"] is None
    assert agent == expected


def test_model_goes_to_the_document() -> None:
    def built(model: dict) -> dict:
        return build_authored_agent({**_chat_contract(), "model": model})

    without = build_authored_agent(_chat_contract())
    saved = {"provider": "  openai ", "name": " gpt-4o ", "path": "agent.py", "line": 9}
    agent = built(saved)

    assert agent["model"] == {
        "provider": "openai",
        "name": "gpt-4o",
        "temperature": None,
        "max_tokens": None,
    }
    assert agent["extension"]["contract"]["model"] == saved
    assert set(agent["extension"]) == {"contract"}
    assert agent["setup_hash"] == compute_setup_hash(agent)
    assert agent["setup_hash"] != without["setup_hash"]

    for provider in ("", "   ", None):
        assert built({"provider": provider, "name": "gpt-4o"})["model"] == {
            "provider": None,
            "name": "gpt-4o",
            "temperature": None,
            "max_tokens": None,
        }

    long = built({"provider": "p" * 300, "name": "m" * 300, "path": "a.py", "line": 1})
    assert long["model"]["provider"] == "p" * 255
    assert long["model"]["name"] == "m" * 255

    with_url = built(
        {
            "provider": "openai",
            "name": "https://u:p@host.example:8443/v1/m?token=abc",
            "path": "agent.py",
            "line": 9,
        }
    )
    assert with_url["model"]["name"] == "https://host.example:8443/v1/m"
    assert with_url["extension"]["contract"]["model"] == {
        "provider": "openai",
        "name": "https://host.example:8443/v1/m",
        "path": "agent.py",
        "line": 9,
    }
    assert "token=abc" not in json.dumps(with_url)
    assert "u:p@" not in json.dumps(with_url)


def test_model_source_is_written_only_with_a_setting() -> None:
    def built(model: dict) -> dict:
        return build_authored_agent({**_chat_contract(), "model": model})

    named = {
        "provider": "anthropic",
        "name": "vertex_ai/gemini-3.7-flash",
        "path": "agent.py",
        "line": 19,
    }
    without = built(named)
    agent = built({**named, "setting": "ANTHROPIC_MODEL"})

    # The document's model is as before: the default, when the line gives one, with four keys.
    assert (
        agent["model"]
        == without["model"]
        == {
            "provider": "anthropic",
            "name": "vertex_ai/gemini-3.7-flash",
            "temperature": None,
            "max_tokens": None,
        }
    )
    assert "model_source" not in without["extension"]
    assert agent["extension"]["model_source"] == {
        "setting": "ANTHROPIC_MODEL",
        "path": "agent.py",
        "line": 19,
    }
    assert agent["schema_version"] == without["schema_version"] == "1.0"
    assert agent["setup_hash"] == compute_setup_hash(agent)
    assert agent["setup_hash"] != without["setup_hash"]

    # A blank setting is no setting.
    assert "model_source" not in built({**named, "setting": "  "})["extension"]


def test_a_setting_with_no_default_has_no_document_model() -> None:
    agent = build_authored_agent(
        {
            **_chat_contract(),
            "model": {
                "name": "",
                "setting": "OPENAI_MODEL",
                "path": "agent.py",
                "line": 6,
            },
        }
    )

    assert agent["model"] is None
    assert agent["extension"]["model_source"] == {
        "setting": "OPENAI_MODEL",
        "path": "agent.py",
        "line": 6,
    }


def test_the_setup_hash_covers_model_source() -> None:
    from fi.alk.providers.agent import Agent

    agent = build_authored_agent(
        {
            **_chat_contract(),
            "model": {
                "name": "gpt-4o",
                "setting": "OPENAI_MODEL",
                "path": "agent.py",
                "line": 6,
            },
        }
    )
    tampered = copy.deepcopy(agent)
    tampered["extension"]["model_source"]["setting"] = "OTHER_MODEL"

    with pytest.raises(ValueError, match="setup_hash_mismatch"):
        Agent.model_validate(tampered)


@pytest.mark.parametrize(
    "setting",
    [
        "ANTHROPIC_MODEL",
        "AZURE_OPENAI_DEPLOYMENT_NAME_FOR_THE_PRODUCTION_CHAT_ASSISTANT_V2",
        "AKIA_MODEL",
        "GHP_MODEL",
        "SK_MODEL",
        "EYJ_MODEL",
    ],
)
def test_the_redaction_pass_keeps_a_setting_as_written(setting: str) -> None:
    agent = build_authored_agent(
        {
            **_chat_contract(),
            "model": {"name": "gpt-4o", "setting": setting, "path": "a.py", "line": 1},
        }
    )

    assert agent["extension"]["model_source"]["setting"] == setting
    assert agent["extension"]["contract"]["model"]["setting"] == setting


def test_a_setting_the_redaction_pass_masks_is_not_written() -> None:
    # Only an environment name is written: a setting that is not one (here a URL with a
    # password, which the save would have refused) is never passed on masked.
    agent = build_authored_agent(
        {
            **_chat_contract(),
            "model": {
                "name": "gpt-4o",
                "setting": "https://u:p@h/x",
                "path": "a.py",
                "line": 1,
            },
        }
    )

    assert "model_source" not in agent["extension"]


def test_a_setting_not_in_capitals_is_not_written() -> None:
    # The save refuses it; the document applies the same rule to whatever it is handed.
    agent = build_authored_agent(
        {
            **_chat_contract(),
            "model": {
                "name": "gpt-4o",
                "setting": "model_name",
                "path": "a.py",
                "line": 1,
            },
        }
    )

    assert "model_source" not in agent["extension"]


def test_the_document_and_the_save_share_one_setting_rule() -> None:
    from fi.alk.harness import model_citation
    from fi.alk.providers import agent

    assert model_citation.is_a_setting_name is agent.is_a_setting_name


def test_python_prompt_assignment_wrapper_is_stripped() -> None:
    raw = 'SYSTEM_PROMPT = """You are the Order Support Agent.\n\nKeep replies concise.\n"""'
    agent = build_authored_agent(_contract(system_prompt_excerpt=raw))

    assert agent["behaviour"] == [
        {
            "id": "main",
            "shape": "external",
            "instructions": "You are the Order Support Agent.\n\nKeep replies concise.",
            "tools": [],
            "transitions": [],
        }
    ]
    assert agent["setup_hash"] == compute_setup_hash(agent)

    kwarg_raw = '    instructions="""You are a flight modification agent.""",'
    kwarg_agent = build_authored_agent(_contract(system_prompt_excerpt=kwarg_raw))
    assert kwarg_agent["behaviour"][0]["instructions"] == (
        "You are a flight modification agent."
    )

    fstr_raw = 'PROMPT = f"""Today is {today}. Help the user."""'
    fstr_agent = build_authored_agent(_contract(system_prompt_excerpt=fstr_raw))
    assert fstr_agent["behaviour"][0]["instructions"] == "Today is {today}. Help the user."

    truncated_raw = 'PLANNING_AGENT_INSTR = """\nYou are a planning agent.\nHelp with flights.'
    truncated_agent = build_authored_agent(_contract(system_prompt_excerpt=truncated_raw))
    assert truncated_agent["behaviour"][0]["instructions"] == (
        "You are a planning agent.\nHelp with flights."
    )


def test_multi_agent_workers_emit_ordered_behaviour_chain() -> None:
    contract = _contract(
        system_prompt_excerpt='COORDINATOR = """Route customer requests to specialists."""',
        tools=[
            {"name": "lookup_order"},
            {"name": "issue_refund"},
            {"name": "escalate_ticket"},
        ],
        workers=[
            {
                "id": "order_lookup",
                "name": "Order Lookup",
                "tools": ["lookup_order"],
                "instructions": 'PROMPT = """Look up orders by ID."""',
                "transitions": ["refund"],
            },
            {
                "id": "refund",
                "name": "Refund Specialist",
                "tools": ["issue_refund"],
                "instructions": "Process eligible refunds.",
            },
            {
                "id": "refund_escalation",
                "name": "Refund Escalation",
                "parent": "refund",
                "tools": ["escalate_ticket"],
                "instructions": "Escalate disputed refunds.",
            },
        ],
    )

    agent = build_authored_agent(contract)

    assert agent["gaps"] == []
    assert agent["behaviour"] == [
        {
            "id": "main",
            "shape": "flow_node",
            "instructions": "Route customer requests to specialists.",
            "tools": [],
            "transitions": ["order_lookup", "refund"],
        },
        {
            "id": "order_lookup",
            "shape": "flow_node",
            "instructions": "Look up orders by ID.",
            "tools": ["lookup_order"],
            "transitions": ["refund"],
        },
        {
            "id": "refund",
            "shape": "flow_node",
            "instructions": "Process eligible refunds.",
            "tools": ["issue_refund"],
            "transitions": ["refund_escalation"],
        },
        {
            "id": "refund_escalation",
            "shape": "flow_node",
            "instructions": "Escalate disputed refunds.",
            "tools": ["escalate_ticket"],
            "transitions": [],
        },
    ]
    assert agent["setup_hash"] == compute_setup_hash(agent)


def test_multi_part_system_prompt_from_emits_prompt_chain(tmp_path: Path) -> None:
    from fi.alk.harness.tools import _copy_prompt

    (tmp_path / "prompts.py").write_text(
        'GREETING = """Greet the caller warmly."""\n'
        'POLICY = """Verify the order ID before refunding."""\n',
        encoding="utf-8",
    )
    (tmp_path / "worker.py").write_text(
        'WORKER_PROMPT = """Handle refund approvals."""\n',
        encoding="utf-8",
    )

    # 1. Single agent with multi-part prompt chain (no workers).
    single = AgentContract.model_validate(
        {
            "agent": "chained-agent",
            "tools": [{"name": "lookup_order"}],
            "system_prompt_from": [
                {"path": "prompts.py", "start_line": 1, "end_line": 1, "label": "greeting"},
                {"path": "prompts.py", "start_line": 2, "end_line": 2, "label": "policy"},
            ],
        }
    )
    assert _copy_prompt(single, tmp_path) == []
    single_agent = build_authored_agent(single.model_dump(mode="json"))

    assert single_agent["gaps"] == []
    assert single_agent["behaviour"] == [
        {
            "id": "greeting",
            "shape": "flow_node",
            "instructions": "Greet the caller warmly.",
            "tools": ["lookup_order"],
            "transitions": ["policy"],
        },
        {
            "id": "policy",
            "shape": "flow_node",
            "instructions": "Verify the order ID before refunding.",
            "tools": [],
            "transitions": [],
        },
    ]

    # 2. Multi-agent with worker.prompt_from copied automatically from source.
    multi = AgentContract.model_validate(
        {
            "agent": "parent-agent",
            "tools": [{"name": "issue_refund"}],
            "system_prompt_from": [
                {"path": "prompts.py", "start_line": 1, "end_line": 1},
            ],
            "workers": [
                {
                    "id": "refund",
                    "name": "Refund Worker",
                    "tools": ["issue_refund"],
                    "prompt_from": [
                        {"path": "worker.py", "start_line": 1, "end_line": 1}
                    ],
                }
            ],
        }
    )
    assert _copy_prompt(multi, tmp_path) == []
    multi_agent = build_authored_agent(multi.model_dump(mode="json"))

    assert [u["id"] for u in multi_agent["behaviour"]] == ["main", "refund"]
    assert multi_agent["behaviour"][0]["instructions"] == "Greet the caller warmly."
    assert multi_agent["behaviour"][0]["transitions"] == ["refund"]
    assert multi_agent["behaviour"][1]["instructions"] == "Handle refund approvals."
    assert multi_agent["behaviour"][1]["tools"] == ["issue_refund"]


def test_workers_omit_duplicate_main_when_root_and_peers_are_in_workers(
    tmp_path: Path,
) -> None:
    """OpenAI Agents SDK / handoff pattern: every agent is listed in `workers`, and
    `system_prompt_from` also cites their lines — do not emit a duplicate `main` unit."""
    from fi.alk.harness.tools import _copy_prompt

    (tmp_path / "main.py").write_text(
        'TRIAGE = """You are a helpful triaging agent that delegates requests."""\n'
        'FAQ = """You are an FAQ agent answering baggage and Wi-Fi questions."""\n'
        'SEAT = """You are a seat booking agent updating customer seat assignments."""\n',
        encoding="utf-8",
    )
    contract = AgentContract.model_validate(
        {
            "agent": "customer_service",
            "tools": [{"name": "faq_lookup_tool"}, {"name": "update_seat"}],
            "system_prompt_from": [
                {"path": "main.py", "start_line": 1, "end_line": 1, "label": "triage"},
                {"path": "main.py", "start_line": 2, "end_line": 2, "label": "faq"},
                {"path": "main.py", "start_line": 3, "end_line": 3, "label": "seat"},
            ],
            "workers": [
                {
                    "id": "triage_agent",
                    "prompt_from": [{"path": "main.py", "start_line": 1, "end_line": 1}],
                    "transitions": ["faq_agent", "seat_booking_agent"],
                },
                {
                    "id": "faq_agent",
                    "tools": ["faq_lookup_tool"],
                    "prompt_from": [{"path": "main.py", "start_line": 2, "end_line": 2}],
                    "transitions": ["triage_agent"],
                },
                {
                    "id": "seat_booking_agent",
                    "tools": ["update_seat"],
                    "prompt_from": [{"path": "main.py", "start_line": 3, "end_line": 3}],
                    "transitions": ["triage_agent"],
                },
            ],
        }
    )
    assert _copy_prompt(contract, tmp_path) == []
    agent = build_authored_agent(contract.model_dump(mode="json"))

    assert agent["gaps"] == []
    assert [u["id"] for u in agent["behaviour"]] == [
        "triage_agent",
        "faq_agent",
        "seat_booking_agent",
    ]
    assert agent["behaviour"][0]["transitions"] == ["faq_agent", "seat_booking_agent"]
    assert agent["behaviour"][1]["transitions"] == ["triage_agent"]
    assert agent["behaviour"][1]["tools"] == ["faq_lookup_tool"]
    assert agent["behaviour"][2]["tools"] == ["update_seat"]
    assert agent["setup_hash"] == compute_setup_hash(agent)


def test_single_llm_worker_does_not_duplicate_into_main(tmp_path: Path) -> None:
    """Google ADK deterministic workflow + 1 LLM sub-agent: `system_prompt_from` cites
    the exact same lines as the sole worker — keep only the worker unit."""
    from fi.alk.harness.tools import _copy_prompt

    (tmp_path / "agent.py").write_text(
        'REVIEW = """You are an expense review agent checking reports over $100."""\n',
        encoding="utf-8",
    )
    contract = AgentContract.model_validate(
        {
            "agent": "ambient_expense_agent",
            "tools": [{"name": "emit_expense_alert"}],
            "system_prompt_from": [{"path": "agent.py", "start_line": 1, "end_line": 1}],
            "workers": [
                {
                    "id": "review_agent",
                    "tools": ["emit_expense_alert"],
                    "prompt_from": [{"path": "agent.py", "start_line": 1, "end_line": 1}],
                }
            ],
        }
    )
    assert _copy_prompt(contract, tmp_path) == []
    agent = build_authored_agent(contract.model_dump(mode="json"))

    assert agent["behaviour"] == [
        {
            "id": "review_agent",
            "shape": "flow_node",
            "instructions": "You are an expense review agent checking reports over $100.",
            "tools": ["emit_expense_alert"],
            "transitions": [],
        }
    ]
    assert agent["gaps"] == ["flow_not_described"]


def test_crew_strips_duplicated_agents_yaml_and_keeps_distinct_tasks_yaml(
    tmp_path: Path,
) -> None:
    """CrewAI pattern: `system_prompt_from` cites whole `agents.yaml` + `tasks.yaml`
    while workers cite individual entries in `agents.yaml` — drop the duplicate
    `agents.yaml` slice from `main` while keeping `tasks.yaml`."""
    from fi.alk.harness.tools import _copy_prompt

    (tmp_path / "agents.yaml").write_text(
        "analyst:\n  role: Financial Analyst analyzing quarterly filings.\n"
        "advisor:\n  role: Investment Advisor writing stock recommendations.\n",
        encoding="utf-8",
    )
    (tmp_path / "tasks.yaml").write_text(
        "analyze:\n  description: Analyze the latest 10-K report thoroughly.\n",
        encoding="utf-8",
    )
    contract = AgentContract.model_validate(
        {
            "agent": "stock_analysis",
            "system_prompt_from": [
                {"path": "agents.yaml", "start_line": 1, "end_line": 4, "label": "agents"},
                {"path": "tasks.yaml", "start_line": 1, "end_line": 2, "label": "tasks"},
            ],
            "workers": [
                {
                    "id": "analyst",
                    "prompt_from": [{"path": "agents.yaml", "start_line": 1, "end_line": 2}],
                    "transitions": ["advisor"],
                },
                {
                    "id": "advisor",
                    "prompt_from": [{"path": "agents.yaml", "start_line": 3, "end_line": 4}],
                },
            ],
        }
    )
    assert _copy_prompt(contract, tmp_path) == []
    agent = build_authored_agent(contract.model_dump(mode="json"))

    assert [u["id"] for u in agent["behaviour"]] == ["main", "analyst", "advisor"]
    assert "Financial Analyst" not in (agent["behaviour"][0]["instructions"] or "")
    assert "Analyze the latest 10-K" in (agent["behaviour"][0]["instructions"] or "")
    assert "Financial Analyst" in (agent["behaviour"][1]["instructions"] or "")
    assert "Investment Advisor" in (agent["behaviour"][2]["instructions"] or "")
    assert agent["gaps"] == []


def test_worker_back_transition_to_root_agent_resolves_to_main() -> None:
    """OpenAI Swarm pattern: coordinator is `main`, workers list root agent name in
    `transitions` (e.g. `transfer_back_to_triage`)."""
    contract = _contract(
        agent="triage_agent",
        system_prompt_excerpt="Determine which specialist handles the user request.",
        tools=[
            {"name": "transfer_to_sales"},
            {"name": "transfer_back_to_triage"},
        ],
        workers=[
            {
                "id": "sales_agent",
                "tools": ["transfer_back_to_triage"],
                "instructions": "Be enthusiastic about selling products.",
                "transitions": ["triage_agent"],
            }
        ],
    )
    agent = build_authored_agent(contract)

    assert [u["id"] for u in agent["behaviour"]] == ["main", "sales_agent"]
    assert agent["behaviour"][0]["tools"] == ["transfer_to_sales"]
    assert agent["behaviour"][0]["transitions"] == ["sales_agent"]
    assert agent["behaviour"][1]["transitions"] == ["main"]


def _part(text: str, **fields: object) -> dict:
    return {"path": "prompts.py", "start_line": 1, "end_line": 1, "text": text, **fields}


def test_unlabelled_parts_of_one_prompt_stay_one_unit() -> None:
    agent = build_authored_agent(
        _contract(
            system_prompt_excerpt="You are polite.\n\nNever refund without an order ID.",
            system_prompt_from=[
                _part("You are polite."),
                _part("Never refund without an order ID."),
            ],
            tools=[{"name": "lookup_order"}],
        )
    )
    assert [unit["id"] for unit in agent["behaviour"]] == ["main"]
    assert agent["behaviour"][0]["tools"] == ["lookup_order"]
    assert agent["gaps"] == ["flow_not_described"]


def test_workers_with_no_flow_information_keep_the_flow_gap() -> None:
    agent = build_authored_agent(
        _contract(
            tools=[{"name": "refund"}, {"name": "ship"}],
            workers=[
                {"id": "billing", "tools": ["refund"]},
                {"id": "shipping", "tools": ["ship"]},
            ],
        )
    )
    assert agent["gaps"] == ["flow_not_described"]
    assert agent["behaviour"][0]["transitions"] == ["billing", "shipping"]


def test_parent_cycle_keeps_every_worker_reachable_from_main() -> None:
    agent = build_authored_agent(
        _contract(
            workers=[{"id": "a", "parent": "b"}, {"id": "b", "parent": "a"}],
        )
    )
    units = {unit["id"]: unit for unit in agent["behaviour"]}
    assert units["main"]["transitions"] == ["a", "b"]
    assert agent["gaps"] == ["flow_not_described"]


def test_worker_that_hands_back_to_main_keeps_that_transition() -> None:
    agent = build_authored_agent(
        _contract(workers=[{"id": "triage", "transitions": ["main"]}])
    )
    units = {unit["id"]: unit for unit in agent["behaviour"]}
    assert units["triage"]["transitions"] == ["main"]
    assert agent["gaps"] == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('instruction: "You are a billing helper."', "You are a billing helper."),
        ("instruction: 'It''s your turn.'", "It's your turn."),
        ("instructions: |\n  You help.\n  Be brief.\n", "You help.\nBe brief."),
        ("instructions: >\n  You help\n  briefly.\n", "You help briefly."),
        ('PROMPT = """\n    You help.\n""".strip()', "You help."),
        ('PROMPT = dedent("""\n    You help.\n    """)', "You help."),
        ('PROMPT = "You are a billing agent. " + "Be brief."', "You are a billing agent. Be brief."),
    ],
)
def test_prompt_wrappers_are_unwrapped(raw: str, expected: str) -> None:
    agent = build_authored_agent(_contract(system_prompt_excerpt=raw))
    assert agent["behaviour"][0]["instructions"] == expected


def test_prompt_text_the_parser_cannot_hold_is_kept_as_written() -> None:
    raw = "x = " + "-" * 200_000 + "1"
    agent = build_authored_agent(_contract(system_prompt_excerpt=raw))
    assert agent["behaviour"][0]["instructions"] == raw


def test_repeated_unit_labels_take_linear_lookups() -> None:
    from fi.alk.providers import agent as agent_module

    class Counting(set):
        lookups = 0

        def __contains__(self, item: object) -> bool:
            Counting.lookups += 1
            return super().__contains__(item)

    ids = agent_module._UnitIds()
    ids.taken = Counting()
    taken = [ids.take("step") for _ in range(2000)]
    assert len(set(taken)) == 2000
    assert taken[-1] == "step_2000"
    assert Counting.lookups < 3 * 2000


def test_tool_binding_extension_is_included_with_source_omitted_without_and_covered_by_hash(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.scenario_source import authored_agent_document
    from fi.alk.providers.agent import Agent

    source = tmp_path / "source"
    tools_file = source / "src" / "tools.ts"
    tools_file.parent.mkdir(parents=True, exist_ok=True)
    tools_file.write_text(
        """export function createTools(backend: unknown) {
  return [{ name: "verify_requester" }];
}
""",
        encoding="utf-8",
    )
    contract_text = json.dumps(
        _contract(
            modality="chat",
            runtime={"language": "node", "command": ["node", "index.js"]},
            tools=[{"name": "verify_requester", "args": ["employee_id"]}],
            tool_entrypoints=[
                {
                    "tool": "verify_requester",
                    "mode": "unreachable",
                    "module": "src/tools.ts",
                    "callable": "createTools",
                }
            ],
        )
    )

    without_source = authored_agent_document(
        contract_text, subfolder=None, framework=None, source=None
    )["agent"]
    with_source = authored_agent_document(
        contract_text, subfolder=None, framework=None, source=source
    )["agent"]

    assert "tool_binding" not in without_source["extension"]
    assert with_source["extension"]["tool_binding"] == {
        "tools": [
            {
                "name": "verify_requester",
                "binding": "factory_created",
                "path": "src/tools.ts",
                "line": 1,
            }
        ]
    }
    assert with_source["setup_hash"] == compute_setup_hash(with_source)
    assert with_source["setup_hash"] != without_source["setup_hash"]
    Agent.model_validate(with_source)

    tampered = copy.deepcopy(with_source)
    tampered["extension"]["tool_binding"]["tools"][0]["binding"] = "bound"
    with pytest.raises(ValueError, match="setup_hash_mismatch"):
        Agent.model_validate(tampered)


def test_bug31_error_path_and_safe_agent_build_detail_closed_allowlist() -> None:
    """Bug #31: _error_path surfaces closed validator tokens when loc==(), and allowlist blocks customer keys."""
    from pydantic import ValidationError

    from fi.alk.providers.agent import Agent, _error_path, safe_agent_build_detail

    # Closed allowlist accepts declared Agent schema paths & validator tokens.
    assert safe_agent_build_detail("subfolder_mismatch") == "subfolder_mismatch"
    assert safe_agent_build_detail("modality") == "modality"
    assert safe_agent_build_detail("unit_id_repeated") == "unit_id_repeated"
    assert safe_agent_build_detail("unit_tool_unknown") == "unit_tool_unknown"
    assert safe_agent_build_detail("behaviour/0/id") == "behaviour/0/id"
    assert safe_agent_build_detail("tools/1/kind") == "tools/1/kind"
    assert safe_agent_build_detail("instrumentation") == "instrumentation"

    # Closed allowlist rejects undeclared/customer keys and Unicode digits.
    assert safe_agent_build_detail("tools/0/private_detail") == ""
    assert safe_agent_build_detail("extension/contract/sk-secret") == ""
    assert safe_agent_build_detail("tools/\u0660/name") == ""
    assert safe_agent_build_detail("arbitrary prose with spaces") == ""

    # _error_path extracts closed @model_validator tokens when Pydantic loc is empty.
    valid = build_authored_agent(_contract())
    dup = copy.deepcopy(valid)
    dup["behaviour"].append(copy.deepcopy(dup["behaviour"][0]))
    dup["setup_hash"] = compute_setup_hash(dup)
    with pytest.raises(ValidationError) as verr:
        Agent.model_validate(dup)
    assert _error_path(verr.value) == "unit_id_repeated"

    bad_tool = copy.deepcopy(valid)
    bad_tool["behaviour"][0]["tools"] = ["nonexistent_tool"]
    bad_tool["setup_hash"] = compute_setup_hash(bad_tool)
    with pytest.raises(ValidationError) as terr:
        Agent.model_validate(bad_tool)
    assert _error_path(terr.value) == "unit_tool_unknown"


# ---------------------------------------------------------------------------
# Deterministic router graph topologies and dev behaviour/setup_hash parity
# ---------------------------------------------------------------------------


def _four_node_router_source(tmp_path: Path) -> Path:
    (tmp_path / "graph.py").write_text(
        'BILLING_PROMPT = (\n'
        '    "You are a senior Billing & Revenue Operations specialist.\\n"\n'
        '    + _load_skill("refund-policy")\n'
        '    + "\\nAlways check account status and 90-day credit limits before issuing credits."\n'
        ')\n'
        'INCIDENT_PROMPT = """You are an Incident Commander triaging P1 outages."""\n'
        'COMPLIANCE_PROMPT = """You are a Compliance Reviewer auditing final responses."""\n',
        encoding="utf-8",
    )
    return tmp_path


def _nine_tools() -> list[dict]:
    return [
        {"name": f"billing_tool_{i}"} for i in range(1, 4)
    ] + [
        {"name": f"incident_tool_{i}"} for i in range(1, 4)
    ] + [
        {"name": f"compliance_tool_{i}"} for i in range(1, 4)
    ]


def test_explicit_promptless_router_worker_preserves_four_nodes(tmp_path: Path) -> None:
    """An explicit promptless/toolless router worker spanning all downstream workers keeps
    all 4 nodes with no duplicate main unit when the root prompt is covered."""
    from fi.alk.harness.tools import _copy_prompt

    _four_node_router_source(tmp_path)
    contract = AgentContract.model_validate(
        {
            "agent": "ops_graph",
            "tools": _nine_tools(),
            "system_prompt_from": [
                {"path": "graph.py", "start_line": 1, "end_line": 5, "label": "billing"},
                {"path": "graph.py", "start_line": 6, "end_line": 6, "label": "incident"},
                {"path": "graph.py", "start_line": 7, "end_line": 7, "label": "compliance"},
            ],
            "workers": [
                {
                    "id": "supervisor",
                    "name": "supervisor",
                    "tools": [],
                    "transitions": ["billing", "incident"],
                },
                {
                    "id": "billing",
                    "name": "billing",
                    "tools": ["billing_tool_1", "billing_tool_2", "billing_tool_3"],
                    "prompt_from": [{"path": "graph.py", "start_line": 1, "end_line": 5}],
                    "transitions": ["compliance"],
                },
                {
                    "id": "incident",
                    "name": "incident",
                    "tools": ["incident_tool_1", "incident_tool_2", "incident_tool_3"],
                    "prompt_from": [{"path": "graph.py", "start_line": 6, "end_line": 6}],
                    "transitions": ["compliance"],
                },
                {
                    "id": "compliance",
                    "name": "compliance",
                    "tools": ["compliance_tool_1", "compliance_tool_2", "compliance_tool_3"],
                    "prompt_from": [{"path": "graph.py", "start_line": 7, "end_line": 7}],
                },
            ],
        }
    )
    as_text: list[str] = []
    assert _copy_prompt(contract, tmp_path, as_text=as_text) == []
    agent = build_authored_agent(contract.model_dump(mode="json"))

    assert agent["gaps"] == []
    assert [u["id"] for u in agent["behaviour"]] == [
        "supervisor",
        "billing",
        "incident",
        "compliance",
    ]
    assert agent["behaviour"][0] == {
        "id": "supervisor",
        "shape": "flow_node",
        "instructions": None,
        "tools": [],
        "transitions": ["billing", "incident"],
    }
    assert agent["behaviour"][1]["transitions"] == ["compliance"]
    assert agent["behaviour"][1]["instructions"] == (
        "You are a senior Billing & Revenue Operations specialist.\n"
        "[Dynamic: _load_skill(refund-policy)]\n"
        "Always check account status and 90-day credit limits before issuing credits."
    )
    assert agent["behaviour"][2]["transitions"] == ["compliance"]
    assert agent["behaviour"][3]["transitions"] == []
    assert agent["setup_hash"] == compute_setup_hash(agent)


def test_omitted_router_preserves_root_router_to_entry_workers(tmp_path: Path) -> None:
    """When workers form a multi-source DAG with covered root prompt and no explicit router,
    _worker_units synthesizes main transitioning only to the entry workers."""
    from fi.alk.harness.tools import _copy_prompt

    _four_node_router_source(tmp_path)
    contract = AgentContract.model_validate(
        {
            "agent": "ops_graph",
            "tools": _nine_tools(),
            "system_prompt_from": [
                {"path": "graph.py", "start_line": 1, "end_line": 5, "label": "billing"},
                {"path": "graph.py", "start_line": 6, "end_line": 6, "label": "incident"},
                {"path": "graph.py", "start_line": 7, "end_line": 7, "label": "compliance"},
            ],
            "workers": [
                {
                    "id": "billing",
                    "tools": ["billing_tool_1", "billing_tool_2", "billing_tool_3"],
                    "prompt_from": [{"path": "graph.py", "start_line": 1, "end_line": 5}],
                    "transitions": ["compliance"],
                },
                {
                    "id": "incident",
                    "tools": ["incident_tool_1", "incident_tool_2", "incident_tool_3"],
                    "prompt_from": [{"path": "graph.py", "start_line": 6, "end_line": 6}],
                    "transitions": ["compliance"],
                },
                {
                    "id": "compliance",
                    "tools": ["compliance_tool_1", "compliance_tool_2", "compliance_tool_3"],
                    "prompt_from": [{"path": "graph.py", "start_line": 7, "end_line": 7}],
                },
            ],
        }
    )
    assert _copy_prompt(contract, tmp_path, as_text=[]) == []
    agent = build_authored_agent(contract.model_dump(mode="json"))

    assert agent["gaps"] == []
    assert [u["id"] for u in agent["behaviour"]] == [
        "main",
        "billing",
        "incident",
        "compliance",
    ]
    assert agent["behaviour"][0] == {
        "id": "main",
        "shape": "flow_node",
        "instructions": None,
        "tools": [],
        "transitions": ["billing", "incident"],
    }
    assert agent["behaviour"][1]["transitions"] == ["compliance"]
    assert agent["behaviour"][2]["transitions"] == ["compliance"]
    assert agent["behaviour"][3]["transitions"] == []
    assert agent["setup_hash"] == compute_setup_hash(agent)


def test_handoff_back_to_main_with_covered_root_matches_dev_behaviour_and_hash() -> None:
    """Workers transitioning back to main keep dev's main -> top_level and setup_hash."""
    contract = _contract(
        tools=[{"name": "t1"}, {"name": "t2"}],
        system_prompt_from=[
            {"path": "app.py", "start_line": 1, "end_line": 1, "text": "You triage incoming requests."},
            {"path": "app.py", "start_line": 2, "end_line": 2, "text": "You process customer refunds."},
        ],
        workers=[
            {
                "id": "triage",
                "tools": ["t1"],
                "instructions": "You triage incoming requests.",
                "prompt_from": [{"path": "app.py", "start_line": 1, "end_line": 1}],
                "transitions": ["refund"],
            },
            {
                "id": "refund",
                "tools": ["t2"],
                "instructions": "You process customer refunds.",
                "prompt_from": [{"path": "app.py", "start_line": 2, "end_line": 2}],
                "transitions": ["main"],
            },
        ],
    )
    agent = build_authored_agent(contract)

    assert agent["gaps"] == []
    assert agent["behaviour"] == [
        {
            "id": "main",
            "shape": "flow_node",
            "instructions": None,
            "tools": [],
            "transitions": ["triage", "refund"],
        },
        {
            "id": "triage",
            "shape": "flow_node",
            "instructions": "You triage incoming requests.",
            "tools": ["t1"],
            "transitions": ["refund"],
        },
        {
            "id": "refund",
            "shape": "flow_node",
            "instructions": "You process customer refunds.",
            "tools": ["t2"],
            "transitions": ["main"],
        },
    ]
    assert (
        agent["setup_hash"]
        == "sh1:badcc42825a0e5623c7da185593af57a93f3caf7d1baee6467b7d002c862e615"
    )


@pytest.mark.parametrize(
    ("contract_kwargs", "expected_behaviour", "expected_gaps", "expected_hash"),
    [
        pytest.param(
            {
                "tools": [{"name": "search"}, {"name": "verify"}],
                "workers": [
                    {"id": "a", "tools": ["search"], "instructions": "Step A.", "transitions": ["b"]},
                    {"id": "b", "instructions": "Step B.", "transitions": ["c"]},
                    {"id": "c", "tools": ["verify"], "instructions": "Step C."},
                ],
            },
            [
                {"id": "main", "shape": "flow_node", "instructions": None, "tools": [], "transitions": ["a", "b", "c"]},
                {"id": "a", "shape": "flow_node", "instructions": "Step A.", "tools": ["search"], "transitions": ["b"]},
                {"id": "b", "shape": "flow_node", "instructions": "Step B.", "tools": [], "transitions": ["c"]},
                {"id": "c", "shape": "flow_node", "instructions": "Step C.", "tools": ["verify"], "transitions": []},
            ],
            [],
            "sh1:e79fd5ccc97e9af9a78e3de9b1f89b0908a4b94c218b908d1c9a712a9d2c288b",
            id="chain",
        ),
        pytest.param(
            {
                "tools": [{"name": "t1"}, {"name": "t2"}],
                "workers": [
                    {"id": "a", "tools": ["t1"], "instructions": "Agent A.", "transitions": ["b"]},
                    {"id": "b", "tools": ["t2"], "instructions": "Agent B.", "transitions": ["a"]},
                ],
            },
            [
                {"id": "main", "shape": "flow_node", "instructions": None, "tools": [], "transitions": ["a", "b"]},
                {"id": "a", "shape": "flow_node", "instructions": "Agent A.", "tools": ["t1"], "transitions": ["b"]},
                {"id": "b", "shape": "flow_node", "instructions": "Agent B.", "tools": ["t2"], "transitions": ["a"]},
            ],
            [],
            "sh1:7463ae693bfe41cc30951f2fda4e49e5674753cfae88ae3c743cea9724ec17df",
            id="mesh",
        ),
        pytest.param(
            {
                "tools": [{"name": "t1"}],
                "workers": [
                    {"id": "solo", "tools": ["t1"], "instructions": "Solo agent."},
                ],
            },
            [
                {"id": "main", "shape": "flow_node", "instructions": None, "tools": [], "transitions": ["solo"]},
                {"id": "solo", "shape": "flow_node", "instructions": "Solo agent.", "tools": ["t1"], "transitions": []},
            ],
            ["flow_not_described"],
            "sh1:db00dd3a4ce4c206f0ed31d667a2c8d159430a27935b8e7ae296ff67c4baefe6",
            id="single-worker",
        ),
        pytest.param(
            {
                "tools": [{"name": "t1"}, {"name": "t2"}],
                "workers": [
                    {"id": "lead", "tools": ["t1"], "instructions": "Lead agent."},
                    {"id": "helper", "parent": "lead", "tools": ["t2"], "instructions": "Helper agent."},
                ],
            },
            [
                {"id": "main", "shape": "flow_node", "instructions": None, "tools": [], "transitions": ["lead"]},
                {"id": "lead", "shape": "flow_node", "instructions": "Lead agent.", "tools": ["t1"], "transitions": ["helper"]},
                {"id": "helper", "shape": "flow_node", "instructions": "Helper agent.", "tools": ["t2"], "transitions": []},
            ],
            [],
            "sh1:fee60d9269b458eb0d99184ba9c564c6009ffe82e185672b11ba16c0e07e0954",
            id="parent-tree",
        ),
        pytest.param(
            {
                "workers": [
                    {"id": "a", "instructions": "Agent A.", "transitions": ["b"]},
                    {"id": "b", "instructions": "Agent B.", "transitions": ["a"]},
                    {"id": "c", "instructions": "Agent C.", "transitions": ["d"]},
                    {"id": "d", "instructions": "Agent D.", "transitions": ["c"]},
                ],
            },
            [
                {"id": "main", "shape": "flow_node", "instructions": None, "tools": [], "transitions": ["a", "b", "c", "d"]},
                {"id": "a", "shape": "flow_node", "instructions": "Agent A.", "tools": [], "transitions": ["b"]},
                {"id": "b", "shape": "flow_node", "instructions": "Agent B.", "tools": [], "transitions": ["a"]},
                {"id": "c", "shape": "flow_node", "instructions": "Agent C.", "tools": [], "transitions": ["d"]},
                {"id": "d", "shape": "flow_node", "instructions": "Agent D.", "tools": [], "transitions": ["c"]},
            ],
            [],
            "sh1:97e4328df9ce6aa0597fa17cd67678b74b643be786a2fb5173754427490fef21",
            id="disconnected-cycles",
        ),
    ],
)
def test_workers_without_root_prompt_keep_dev_main_behaviour_and_hash(
    contract_kwargs: dict,
    expected_behaviour: list[dict],
    expected_gaps: list[str],
    expected_hash: str,
) -> None:
    """Contracts with workers and no root prompt keep dev's prompt-less main -> top_level
    and exact setup_hash across chain, mesh, single worker, parent tree, and cycle shapes."""
    agent = build_authored_agent(_contract(**contract_kwargs))

    assert agent["gaps"] == expected_gaps
    assert agent["behaviour"] == expected_behaviour
    assert agent["setup_hash"] == expected_hash


def test_peers_without_transitions_and_covered_root_match_dev_behaviour_and_hash() -> None:
    """Peers with no transitions and a covered root prompt emit no main, matching dev."""
    contract = _contract(
        tools=[{"name": "t1"}, {"name": "t2"}, {"name": "t3"}],
        system_prompt_from=[
            {"path": "app.py", "start_line": 1, "end_line": 1, "text": "Billing specialist prompt text."},
            {"path": "app.py", "start_line": 2, "end_line": 2, "text": "Incident specialist prompt text."},
            {"path": "app.py", "start_line": 3, "end_line": 3, "text": "Compliance specialist prompt text."},
        ],
        workers=[
            {
                "id": "billing",
                "tools": ["t1"],
                "instructions": "Billing specialist prompt text.",
                "prompt_from": [{"path": "app.py", "start_line": 1, "end_line": 1}],
            },
            {
                "id": "incident",
                "tools": ["t2"],
                "instructions": "Incident specialist prompt text.",
                "prompt_from": [{"path": "app.py", "start_line": 2, "end_line": 2}],
            },
            {
                "id": "compliance",
                "tools": ["t3"],
                "instructions": "Compliance specialist prompt text.",
                "prompt_from": [{"path": "app.py", "start_line": 3, "end_line": 3}],
            },
        ],
    )
    agent = build_authored_agent(contract)

    assert agent["gaps"] == ["flow_not_described"]
    assert agent["behaviour"] == [
        {
            "id": "billing",
            "shape": "flow_node",
            "instructions": "Billing specialist prompt text.",
            "tools": ["t1"],
            "transitions": [],
        },
        {
            "id": "incident",
            "shape": "flow_node",
            "instructions": "Incident specialist prompt text.",
            "tools": ["t2"],
            "transitions": [],
        },
        {
            "id": "compliance",
            "shape": "flow_node",
            "instructions": "Compliance specialist prompt text.",
            "tools": ["t3"],
            "transitions": [],
        },
    ]
    assert (
        agent["setup_hash"]
        == "sh1:9293ae7e3bd114c837a978876ad999ddae7ada4f65cb4fdf6c2bc5b25bf12ee3"
    )


def test_chain_with_first_node_listed_last_preserves_dev_order_and_hash() -> None:
    """A chain whose entry node is not listed first keeps input order and exact dev hash."""
    contract = _contract(
        tools=[{"name": "t1"}, {"name": "t2"}, {"name": "t3"}],
        system_prompt_from=[
            {"path": "app.py", "start_line": 1, "end_line": 1, "text": "Step A prompt instructions."},
            {"path": "app.py", "start_line": 2, "end_line": 2, "text": "Step B prompt instructions."},
            {"path": "app.py", "start_line": 3, "end_line": 3, "text": "Step C prompt instructions."},
        ],
        workers=[
            {
                "id": "b",
                "tools": ["t2"],
                "instructions": "Step B prompt instructions.",
                "prompt_from": [{"path": "app.py", "start_line": 2, "end_line": 2}],
                "transitions": ["c"],
            },
            {
                "id": "c",
                "tools": ["t3"],
                "instructions": "Step C prompt instructions.",
                "prompt_from": [{"path": "app.py", "start_line": 3, "end_line": 3}],
            },
            {
                "id": "a",
                "tools": ["t1"],
                "instructions": "Step A prompt instructions.",
                "prompt_from": [{"path": "app.py", "start_line": 1, "end_line": 1}],
                "transitions": ["b"],
            },
        ],
    )
    agent = build_authored_agent(contract)

    assert agent["gaps"] == []
    assert agent["behaviour"] == [
        {
            "id": "b",
            "shape": "flow_node",
            "instructions": "Step B prompt instructions.",
            "tools": ["t2"],
            "transitions": ["c"],
        },
        {
            "id": "c",
            "shape": "flow_node",
            "instructions": "Step C prompt instructions.",
            "tools": ["t3"],
            "transitions": [],
        },
        {
            "id": "a",
            "shape": "flow_node",
            "instructions": "Step A prompt instructions.",
            "tools": ["t1"],
            "transitions": ["b"],
        },
    ]
    assert (
        agent["setup_hash"]
        == "sh1:7c4a172e0ddf5a0bc666660deeb4453e558744994ae266fa7e8dd54444cd6285"
    )


def test_sequential_pipeline_with_covered_root_emits_no_synthetic_main(tmp_path: Path) -> None:
    """A sequential chain with a covered root prompt has a single spanning root and emits no main."""
    from fi.alk.harness.tools import _copy_prompt

    (tmp_path / "chain.py").write_text(
        'A = "Step A: gather facts."\nB = "Step B: draft answer."\nC = "Step C: review."\n',
        encoding="utf-8",
    )
    contract = AgentContract.model_validate(
        {
            "agent": "pipeline",
            "tools": [{"name": "search"}, {"name": "verify"}],
            "system_prompt_from": [
                {"path": "chain.py", "start_line": 1, "end_line": 1},
                {"path": "chain.py", "start_line": 2, "end_line": 2},
                {"path": "chain.py", "start_line": 3, "end_line": 3},
            ],
            "workers": [
                {
                    "id": "researcher",
                    "tools": ["search"],
                    "prompt_from": [{"path": "chain.py", "start_line": 1, "end_line": 1}],
                    "transitions": ["writer"],
                },
                {
                    "id": "writer",
                    "prompt_from": [{"path": "chain.py", "start_line": 2, "end_line": 2}],
                    "transitions": ["reviewer"],
                },
                {
                    "id": "reviewer",
                    "tools": ["verify"],
                    "prompt_from": [{"path": "chain.py", "start_line": 3, "end_line": 3}],
                },
            ],
        }
    )
    assert _copy_prompt(contract, tmp_path, as_text=[]) == []
    agent = build_authored_agent(contract.model_dump(mode="json"))

    assert agent["gaps"] == []
    assert [u["id"] for u in agent["behaviour"]] == ["researcher", "writer", "reviewer"]
    assert agent["behaviour"][0]["transitions"] == ["writer"]
    assert agent["behaviour"][1]["transitions"] == ["reviewer"]
    assert agent["behaviour"][2]["transitions"] == []


# ---------------------------------------------------------------------------
# Clean extraction of Python string concatenations with dynamic calls
# ---------------------------------------------------------------------------


_EXPECTED_BILLING_PROMPT = (
    "You are a senior Billing & Revenue Operations specialist.\n"
    "[Dynamic: _load_skill(refund-policy)]\n"
    "Always check account status and 90-day credit limits before issuing credits."
)


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(
            '"You are a senior Billing & Revenue Operations specialist.\\n" '
            '+ _load_skill("refund-policy") '
            '+ "\\nAlways check account status and 90-day credit limits before issuing credits."',
            id="single-line-expr",
        ),
        pytest.param(
            'BILLING_PROMPT = (\n'
            '    "You are a senior Billing & Revenue Operations specialist.\\n"\n'
            '    + _load_skill("refund-policy")\n'
            '    + "\\nAlways check account status and 90-day credit limits before issuing credits."\n'
            ')',
            id="parenthesized-assignment",
        ),
        pytest.param(
            '    "You are a senior Billing & Revenue Operations specialist.\\n"\n'
            '    + _load_skill("refund-policy")\n'
            '    + "\\nAlways check account status and 90-day credit limits before issuing credits."',
            id="multiline-unparenthesized-leading-plus",
        ),
        pytest.param(
            '    "You are a senior Billing & Revenue Operations specialist.\\n" +\n'
            '    _load_skill("refund-policy") +\n'
            '    "\\nAlways check account status and 90-day credit limits before issuing credits."',
            id="multiline-unparenthesized-trailing-plus",
        ),
        pytest.param(
            '    instructions="You are a senior Billing & Revenue Operations specialist.\\n"\n'
            '    + _load_skill("refund-policy")\n'
            '    + "\\nAlways check account status and 90-day credit limits before issuing credits.",',
            id="multiline-unparenthesized-kwarg-with-comma",
        ),
        pytest.param(
            'PROMPT = "\\n".join([\n'
            '    "You are a senior Billing & Revenue Operations specialist.",\n'
            '    _load_skill("refund-policy"),\n'
            '    "Always check account status and 90-day credit limits before issuing credits.",\n'
            '])',
            id="newline-join-list",
        ),
        pytest.param(
            'PROMPT = f"""You are a senior Billing & Revenue Operations specialist.\n'
            '{_load_skill("refund-policy")}\n'
            'Always check account status and 90-day credit limits before issuing credits."""',
            id="fstring-with-call",
        ),
    ],
)
def test_mixed_python_concat_prompt_is_cleaned_and_idempotent(raw: str) -> None:
    from fi.alk.providers.agent import clean_prompt_text

    cleaned = clean_prompt_text(raw, from_source=True)
    assert cleaned == _EXPECTED_BILLING_PROMPT
    assert "\\n" not in cleaned
    assert clean_prompt_text(cleaned, from_source=True) == cleaned

    # Also verify through build_authored_agent on a source-backed worker unit.
    agent = build_authored_agent(
        _contract(
            workers=[
                {
                    "id": "billing",
                    "instructions": raw,
                    "prompt_from": [{"path": "graph.py", "start_line": 1, "end_line": 3}],
                }
            ]
        )
    )
    billing_unit = next(u for u in agent["behaviour"] if u["id"] == "billing")
    assert billing_unit["instructions"] == _EXPECTED_BILLING_PROMPT


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(
            'PROMPT = "You are a specialist." + _load_skill("refund-policy") + "Always verify."',
            "You are a specialist. [Dynamic: _load_skill(refund-policy)] Always verify.",
            id="spacing-inserted-when-abutting",
        ),
        pytest.param(
            'PROMPT = "You are a specialist." + get_skill("refund-policy") + "Always verify."',
            "You are a specialist. [Dynamic: get_skill(refund-policy)] Always verify.",
            id="uniform-placeholder-across-callee-names",
        ),
        pytest.param(
            'PROMPT = f"You are a specialist.\\n{_load_skill(\'refund-policy\')}\\nBe concise."',
            "You are a specialist.\n[Dynamic: _load_skill(refund-policy)]\nBe concise.",
            id="fstring-load-skill-uniform-placeholder",
        ),
        pytest.param(
            'PROMPT = f"You are a specialist.\\n{get_skill(\'refund-policy\')}\\nBe concise."',
            "You are a specialist.\n[Dynamic: get_skill(refund-policy)]\nBe concise.",
            id="fstring-get-skill-uniform-placeholder",
        ),
        pytest.param(
            'PROMPT = (\n'
            '    "You are a specialist.\\n"\n'
            '    + self._load_skill(name="refund-policy")\n'
            '    + "\\nBe concise."\n'
            ').strip()',
            "You are a specialist.\n[Dynamic: self._load_skill(refund-policy)]\nBe concise.",
            id="method-call-with-strip",
        ),
        pytest.param(
            'PROMPT = "You are a specialist.\\n" + get_policy("returns") + "\\nBe concise."',
            "You are a specialist.\n[Dynamic: get_policy(returns)]\nBe concise.",
            id="generic-helper-call-with-string-arg",
        ),
        pytest.param(
            'PROMPT = "You are a specialist.\\n" + load_runtime_rules() + "\\nBe concise."',
            "You are a specialist.\n[Dynamic: load_runtime_rules]\nBe concise.",
            id="generic-helper-call-no-args",
        ),
        pytest.param(
            'PROMPT = "You are a specialist.\\n" + EXTRA_RULES',
            "You are a specialist.\n[Dynamic: EXTRA_RULES]",
            id="concat-with-variable",
        ),
        pytest.param(
            'PROMPT = "You are a specialist.\\n" + config.prompts["billing"]',
            "You are a specialist.\n[Dynamic: config.prompts.billing]",
            id="concat-with-attribute-subscript",
        ),
        pytest.param(
            'PROMPT = "You are a specialist.\\n" + get_loader().load_skills("billing", "tax")',
            "You are a specialist.\n[Dynamic: get_loader().load_skills(billing, tax)]",
            id="chained-call-multiple-args",
        ),
        pytest.param(
            'PROMPT = "You are a specialist.\\n" + get_policy("refund-" + "policy")',
            "You are a specialist.\n[Dynamic: get_policy(refund-policy)]",
            id="call-with-static-plus-arg",
        ),
        pytest.param(
            'PROMPT = "You are a specialist.\\n" + get_policy("refund-" + DYNAMIC_SUFFIX)',
            "You are a specialist.\n[Dynamic: get_policy]",
            id="call-refuses-dynamic-arg-expression",
        ),
        pytest.param(
            'PROMPT = "You are a specialist.\\n" + get_policy(f"refund-{DYNAMIC_SUFFIX}")',
            "You are a specialist.\n[Dynamic: get_policy]",
            id="call-refuses-unresolved-fstring-arg",
        ),
        pytest.param(
            'PROMPT = (\n    "Line one.\\n"\n    "Line two."\n)',
            "Line one.\nLine two.",
            id="multiline-implicit-string-concat",
        ),
        pytest.param(
            'PROMPT = "You are a specialist." + _load_skill("refund-policy").strip() + "Always verify."',
            "You are a specialist. [Dynamic: _load_skill(refund-policy)] Always verify.",
            id="stripped-call-preserves-spacing",
        ),
        pytest.param(
            'PROMPT = "You are a specialist.\\n" + get_policy("returns").strip() + "\\nBe concise."',
            "You are a specialist.\n[Dynamic: get_policy(returns)]\nBe concise.",
            id="stripped-generic-call-in-concat",
        ),
        pytest.param(
            'PROMPT = "You are a specialist.\\n" + EXTRA_RULES.strip()',
            "You are a specialist.\n[Dynamic: EXTRA_RULES]",
            id="stripped-variable-in-concat",
        ),
    ],
)
def test_dynamic_concat_variants_clean_predictably(raw: str, expected: str) -> None:
    from fi.alk.providers.agent import clean_prompt_text

    assert clean_prompt_text(raw, from_source=True) == expected


def test_dynamic_prompt_cleaning_applies_only_to_worker_prompt_from() -> None:
    """Dynamic call placeholders, join(), and multiline parsing run only for worker
    instructions backed by prompt_from; main prompts and reader-written worker instructions
    keep exact dev text and setup_hash."""
    cases = [
        (
            'PROMPT = f"You are {get_name()}."',
            "You are {get_name()}.",
            "You are [Dynamic: get_name].",
            "sh1:58134a10c81f8958d5996a8057761d6865e9859516169761323769172228515d",
            "sh1:07a2c2f566fbe119eb729154fbd5eb29b364659cc2e8db3a676f3eb274e657e4",
            "sh1:05ce4a5932d25485d1d4a4e01d204a8833433399f48a7d945d397ea189a21249",
        ),
        (
            'PROMPT = "You are a bot. " + load_rules("refund")',
            'PROMPT = "You are a bot. " + load_rules("refund")',
            "You are a bot. [Dynamic: load_rules(refund)]",
            "sh1:1b955c089f0df537a05dace57f7bd633a57ff1b40d7867ae90c6f51cca5030e5",
            "sh1:b39f54d0ae1347dca176ce68d51d76ac049f190abe48eef183c40447badb6059",
            "sh1:ad7198c488ac13ccf56b42d44ae239aa4491a44bdbc42ead5ba39c27343ea511",
        ),
        (
            'PROMPT = "\\n".join(["You are a bot.", "Be kind."])',
            'PROMPT = "\\n".join(["You are a bot.", "Be kind."])',
            "You are a bot.\nBe kind.",
            "sh1:84f168d69d6e17107b8a8f077a7f6e4632443dca67a900e3fdc65daf2c25717e",
            "sh1:484fdbb1e4404096f45209d8146d79a5763f00daad9953ba989dce1ecc95ab84",
            "sh1:28841c9a9955c54d37ac7dbafa4cce82da95cf64767774177cb06e1d8b5454ac",
        ),
    ]
    for raw, dev_text, cleaned_text, hash_no_src, hash_with_src, hash_worker_no_src in cases:
        excerpt_only = build_authored_agent(_contract(system_prompt_excerpt=raw))
        assert excerpt_only["behaviour"][0]["instructions"] == dev_text
        assert excerpt_only["setup_hash"] == hash_no_src

        excerpt_with_src = build_authored_agent(
            _contract(
                system_prompt_excerpt=raw,
                system_prompt_from=[{"path": "app.py", "start_line": 1, "end_line": 3}],
            )
        )
        assert excerpt_with_src["behaviour"][0]["instructions"] == dev_text
        assert excerpt_with_src["setup_hash"] == hash_with_src

        worker_reader_text = build_authored_agent(
            _contract(
                tools=[{"name": "t1"}],
                workers=[{"id": "helper", "tools": ["t1"], "instructions": raw}],
            )
        )
        assert worker_reader_text["behaviour"][1]["instructions"] == dev_text
        assert worker_reader_text["setup_hash"] == hash_worker_no_src

        worker_from_source = build_authored_agent(
            _contract(
                tools=[{"name": "t1"}],
                workers=[
                    {
                        "id": "helper",
                        "tools": ["t1"],
                        "instructions": raw,
                        "prompt_from": [{"path": "app.py", "start_line": 1, "end_line": 3}],
                    }
                ],
            )
        )
        assert worker_from_source["behaviour"][1]["instructions"] == cleaned_text

    # Bare adjacent quoted lines ("A"\n"B") are separate statements, not one string, so they
    # stay untouched in every position including worker instructions backed by prompt_from.
    quoted_lines = '"Be polite."\n"Never share account data."'
    assert build_authored_agent(_contract(system_prompt_excerpt=quoted_lines))["setup_hash"] == (
        "sh1:a9144f007a43b591e0f6555aff37b9da95660cd0ce2985119ccc2829811cdbcf"
    )
    assert (
        build_authored_agent(
            _contract(
                system_prompt_excerpt=quoted_lines,
                system_prompt_from=[{"path": "app.py", "start_line": 1, "end_line": 3}],
            )
        )["setup_hash"]
        == "sh1:c7cb0dbcc92f039e1f7882119029fc74c1529aacd950cc8e5a2f08b07e0fe97e"
    )
    assert (
        build_authored_agent(
            _contract(
                tools=[{"name": "t1"}],
                workers=[{"id": "helper", "tools": ["t1"], "instructions": quoted_lines}],
            )
        )["setup_hash"]
        == "sh1:8c7b459b6e6c84fed9fb0e9b587d26d4785ed0cc83d21d8ff4f6d7e27cb1166b"
    )
    quoted_with_src = build_authored_agent(
        _contract(
            tools=[{"name": "t1"}],
            workers=[
                {
                    "id": "helper",
                    "tools": ["t1"],
                    "instructions": quoted_lines,
                    "prompt_from": [{"path": "app.py", "start_line": 1, "end_line": 3}],
                }
            ],
        )
    )
    assert quoted_with_src["behaviour"][1]["instructions"] == quoted_lines
    assert (
        quoted_with_src["setup_hash"]
        == "sh1:b96c1c2773ed6f8953989f12aac20627c6884eef7250ecde557798fe7eed6863"
    )


def test_long_plus_chains_evaluate_iteratively_without_recursion_error() -> None:
    import ast

    from fi.alk.providers.agent import clean_prompt_text, string_value

    # Left-nested 2000-term chain parsed directly from Python AST.
    left_node: ast.AST = ast.Constant(value="a")
    for _ in range(1999):
        left_node = ast.BinOp(left=left_node, op=ast.Add(), right=ast.Constant(value="b"))
    left_result = string_value(left_node)
    assert left_result == "a" + "b" * 1999

    # Right-nested 2000-term chain mixed with a call (would blow a left-only loop).
    right_node: ast.AST = ast.Constant(value="z")
    for _ in range(1999):
        right_node = ast.BinOp(left=ast.Constant(value="x"), op=ast.Add(), right=right_node)
    skill_call = ast.Call(
        func=ast.Name(id="_load_skill", ctx=ast.Load()),
        args=[ast.Constant(value="refund-policy")],
        keywords=[],
    )
    mixed_right = ast.BinOp(
        left=ast.BinOp(left=ast.Constant(value="Start\n"), op=ast.Add(), right=skill_call),
        op=ast.Add(),
        right=ast.BinOp(left=ast.Constant(value="\n"), op=ast.Add(), right=right_node),
    )
    mixed_result = string_value(mixed_right, allow_dynamic=True)
    assert mixed_result == "Start\n[Dynamic: _load_skill(refund-policy)]\n" + "x" * 1999 + "z"

    # Also verify a long parsed snippet via clean_prompt_text(from_source=True).
    parsed_chain = "PROMPT = " + " + ".join(['"a"'] * 500) + ' + _load_skill("p")'
    assert (
        clean_prompt_text(parsed_chain, from_source=True)
        == "a" * 500 + " [Dynamic: _load_skill(p)]"
    )


@pytest.mark.parametrize(
    "prose",
    [
        pytest.param(
            'You are a billing specialist. Always check "account status" + 90-day credit limits.',
            id="prose-with-quotes-and-plus",
        ),
        pytest.param(
            '+ "Always verify account status."\n+ "Never exceed 90-day credit limits."',
            id="markdown-plus-bullet-quoted-list",
        ),
        pytest.param(
            '"A"\n"B"',
            id="bare-adjacent-quoted-lines",
        ),
        pytest.param(
            '"First quoted paragraph."\n\n"Second quoted paragraph."',
            id="blank-line-separated-quoted-paragraphs",
        ),
        pytest.param("a + b", id="bare-identifier-sum"),
        pytest.param("1 + 2", id="arithmetic-sum"),
        pytest.param("PROMPT = a + b", id="assigned-identifier-sum"),
        pytest.param('PROMPT = "a" + 1', id="invalid-str-plus-int"),
        pytest.param("PROMPT = build_prompt()", id="standalone-call"),
        pytest.param('PROMPT = _load_skill("refund-policy")', id="standalone-load-skill-call"),
        pytest.param('PROMPT = get_skill("refund-policy")', id="standalone-get-skill-call"),
        pytest.param('PROMPT = _load_skill("refund-policy").strip()', id="standalone-stripped-call"),
        pytest.param('{"role": "billing", "rule": "verify"}', id="json-prompt"),
        pytest.param(
            'You are a Python tutor.\n```python\nx = "a" + "b"\n```',
            id="markdown-with-python-code-block",
        ),
    ],
)
def test_normal_prose_markdown_and_non_string_expressions_are_not_corrupted(
    prose: str,
) -> None:
    from fi.alk.providers.agent import clean_prompt_text

    assert clean_prompt_text(prose, from_source=True) == prose
