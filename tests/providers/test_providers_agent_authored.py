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
