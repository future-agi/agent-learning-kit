"""Multi-framework, multi-agent, multi-folder, script-rejection, and reserved-env scan tests."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from fi.alk.harness import framework_detection, scan_ai, scan_walk

FOREVER = math.inf


def _write(root: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _walk(root: Path, *, upload: bool = False) -> scan_walk.WalkResult:
    return scan_walk.walk_repo(root, deadline=FOREVER, upload=upload)


def _entries(result: scan_walk.WalkResult) -> list[str]:
    return [agent.entry for agent in result.agents]


ALL_FRAMEWORK_AGENTS = {
    "deepagents": (
        "from deepagents import create_deep_agent\n"
        "agent = create_deep_agent(model='gpt-4o')\n",
        "deepagents",
        None,
    ),
    "langgraph": (
        "from langgraph.graph import StateGraph\n"
        "graph = StateGraph(dict)\n",
        "langgraph",
        None,
    ),
    "langchain": (
        "from langchain.agents import create_agent\n"
        "agent = create_agent(model='gpt-4o', tools=[])\n",
        "langchain",
        None,
    ),
    "livekit": (
        "from livekit.agents import Agent, AgentSession\n"
        "session = AgentSession()\n",
        "livekit",
        None,
    ),
    "livekit_server": (
        "from livekit.agents import AgentServer\n"
        "server = AgentServer()\n",
        "livekit",
        None,
    ),
    "pipecat": (
        "from pipecat.pipeline.pipeline import Pipeline\n"
        "pipe = Pipeline([])\n",
        "pipecat",
        None,
    ),
    "pipecat_flows": (
        "from pipecat_flows import FlowManager\n"
        "flow = FlowManager()\n",
        "pipecat",
        None,
    ),
    "claude_agent_sdk": (
        "from claude_agent_sdk import ClaudeSDKClient\n"
        "client = ClaudeSDKClient()\n",
        "claude_agent_sdk",
        None,
    ),
    "openai_agents": (
        "from agents import Agent\n"
        "agent = Agent(name='support')\n",
        "openai_agents",
        None,
    ),
    "pydantic_ai": (
        "from pydantic_ai import Agent\n"
        "agent = Agent('openai:gpt-4o')\n",
        "pydantic_ai",
        None,
    ),
    "pydantic_graph": (
        "from pydantic_graph import Graph\n"
        "g = Graph(nodes=[])\n",
        "pydantic_ai",
        None,
    ),
    "google_adk": (
        "from google.adk.agents import LlmAgent\n"
        "root_agent = LlmAgent(name='support', model='gemini-2.5-flash')\n",
        "google_adk",
        None,
    ),
    "crewai": (
        "from crewai import Crew, Agent\n"
        "crew = Crew(agents=[Agent(role='a', goal='b', backstory='c')])\n",
        "crewai",
        None,
    ),
    "llama_index": (
        "from llama_index.core.agent.workflow import FunctionAgent\n"
        "agent = FunctionAgent(name='a', tools=[])\n",
        "other",
        "llama_index",
    ),
    "autogen": (
        "from autogen_agentchat.agents import AssistantAgent\n"
        "agent = AssistantAgent('coder')\n",
        "other",
        "autogen",
    ),
    "autogen_graphflow": (
        "from autogen_agentchat.teams import GraphFlow\n"
        "team = GraphFlow(participants=[])\n",
        "other",
        "autogen",
    ),
    "semantic_kernel": (
        "from semantic_kernel.agents import ChatCompletionAgent\n"
        "agent = ChatCompletionAgent(name='writer')\n",
        "other",
        "semantic_kernel",
    ),
    "semantic_kernel_orchestration": (
        "from semantic_kernel.agents import MagenticOrchestration\n"
        "orch = MagenticOrchestration(members=[])\n",
        "other",
        "semantic_kernel",
    ),
    "haystack": (
        "from haystack.components.agents import Agent\n"
        "agent = Agent()\n",
        "other",
        "haystack",
    ),
    "agno": (
        "from agno.agent import Agent\n"
        "agent = Agent(name='helper')\n",
        "other",
        "agno",
    ),
    "beeai_framework": (
        "from beeai_framework.agents.requirement import RequirementAgent\n"
        "agent = RequirementAgent()\n",
        "other",
        "beeai_framework",
    ),
    "dspy": (
        "import dspy\n"
        "agent = dspy.ReAct('q -> a', tools=[])\n",
        "other",
        "dspy",
    ),
    "smolagents": (
        "from smolagents import CodeAgent\n"
        "agent = CodeAgent(tools=[], model=None)\n",
        "other",
        "smolagents",
    ),
    "strands": (
        "from strands import Agent\n"
        "agent = Agent()\n",
        "other",
        "strands",
    ),
}


@pytest.mark.parametrize("key", sorted(ALL_FRAMEWORK_AGENTS))
def test_every_framework_single_agent_is_detected(tmp_path: Path, key: str) -> None:
    source, expected_name, expected_label = ALL_FRAMEWORK_AGENTS[key]
    repo = _write(tmp_path / key, {"agent.py": source})

    result = _walk(repo)
    assert _entries(result) == ["agent.py"]
    assert result.agents[0].sign == "framework"
    detected = framework_detection.detect_framework(repo)
    assert detected["name"] == expected_name
    assert detected.get("label") == expected_label


MULTI_AGENT_CASES = {
    "langgraph_supervisor": {
        "requirements.txt": "langgraph\n",
        "supervisor.py": (
            "from langgraph_supervisor import create_supervisor\n"
            "from sub_agents.billing import billing\n"
            "from sub_agents.refund import refund\n"
            "app = create_supervisor([billing, refund])\n"
        ),
        "sub_agents/billing.py": "from langgraph.graph import StateGraph\nbilling = StateGraph(dict)\n",
        "sub_agents/refund.py": "from langgraph.graph import StateGraph\nrefund = StateGraph(dict)\n",
    },
    "crewai_crew": {
        "requirements.txt": "crewai\n",
        "crew.py": (
            "from crewai import Crew\n"
            "from workers.researcher import researcher\n"
            "from workers.writer import writer\n"
            "crew = Crew(agents=[researcher, writer])\n"
        ),
        "workers/researcher.py": "from crewai import Agent\nresearcher = Agent(role='r', goal='g', backstory='b')\n",
        "workers/writer.py": "from crewai import Agent\nwriter = Agent(role='w', goal='g', backstory='b')\n",
    },
    "google_adk_sub_agents": {
        "requirements.txt": "google-adk\n",
        "agent.py": (
            "from google.adk.agents import LlmAgent\n"
            "from sub_agents.billing import billing_agent\n"
            "from sub_agents.shipping import shipping_agent\n"
            "root_agent = LlmAgent(name='coord', sub_agents=[billing_agent, shipping_agent])\n"
        ),
        "sub_agents/billing.py": "from google.adk.agents import LlmAgent\nbilling_agent = LlmAgent(name='b')\n",
        "sub_agents/shipping.py": "from google.adk.agents import LlmAgent\nshipping_agent = LlmAgent(name='s')\n",
    },
    "openai_agents_handoffs": {
        "requirements.txt": "openai-agents\n",
        "triage.py": (
            "from agents import Agent\n"
            "from specialists.billing import billing\n"
            "from specialists.tech import tech\n"
            "triage = Agent(name='triage', handoffs=[billing, tech])\n"
        ),
        "specialists/billing.py": "from agents import Agent\nbilling = Agent(name='billing')\n",
        "specialists/tech.py": "from agents import Agent\ntech = Agent(name='tech')\n",
    },
    "autogen_group_chat": {
        "requirements.txt": "autogen-agentchat\n",
        "team.py": (
            "from autogen_agentchat.teams import RoundRobinGroupChat\n"
            "from participants.coder import coder\n"
            "from participants.reviewer import reviewer\n"
            "team = RoundRobinGroupChat(participants=[coder, reviewer])\n"
        ),
        "participants/coder.py": "from autogen_agentchat.agents import AssistantAgent\ncoder = AssistantAgent('coder')\n",
        "participants/reviewer.py": "from autogen_agentchat.agents import AssistantAgent\nreviewer = AssistantAgent('reviewer')\n",
    },
    "agno_team": {
        "requirements.txt": "agno\n",
        "team.py": (
            "from agno.team import Team\n"
            "from members.web import web\n"
            "from members.finance import finance\n"
            "team = Team(name='desk', members=[web, finance])\n"
        ),
        "members/web.py": "from agno.agent import Agent\nweb = Agent(name='web')\n",
        "members/finance.py": "from agno.agent import Agent\nfinance = Agent(name='finance')\n",
    },
    "llamaindex_agent_workflow": {
        "requirements.txt": "llama-index-core\n",
        "workflow.py": (
            "from llama_index.core.agent.workflow import AgentWorkflow\n"
            "from workers.search import search_agent\n"
            "from workers.write import write_agent\n"
            "wf = AgentWorkflow(agents=[search_agent, write_agent])\n"
        ),
        "workers/search.py": "from llama_index.core.agent.workflow import FunctionAgent\nsearch_agent = FunctionAgent(name='s')\n",
        "workers/write.py": "from llama_index.core.agent.workflow import FunctionAgent\nwrite_agent = FunctionAgent(name='w')\n",
    },
    "semantic_kernel_orchestration": {
        "requirements.txt": "semantic-kernel\n",
        "orchestrator.py": (
            "from semantic_kernel.agents import MagenticOrchestration\n"
            "from workers.writer import writer\n"
            "from workers.critic import critic\n"
            "orch = MagenticOrchestration(members=[writer, critic])\n"
        ),
        "workers/writer.py": "from semantic_kernel.agents import ChatCompletionAgent\nwriter = ChatCompletionAgent(name='w')\n",
        "workers/critic.py": "from semantic_kernel.agents import ChatCompletionAgent\ncritic = ChatCompletionAgent(name='c')\n",
    },
    "smolagents_managed": {
        "requirements.txt": "smolagents\n",
        "manager.py": (
            "from smolagents import CodeAgent\n"
            "from workers.web import web_agent\n"
            "from workers.math import math_agent\n"
            "mgr = CodeAgent(tools=[], model=None, managed_agents=[web_agent, math_agent])\n"
        ),
        "workers/web.py": "from smolagents import ToolCallingAgent\nweb_agent = ToolCallingAgent(tools=[], model=None)\n",
        "workers/math.py": "from smolagents import ToolCallingAgent\nmath_agent = ToolCallingAgent(tools=[], model=None)\n",
    },
    "strands_swarm": {
        "requirements.txt": "strands-agents\n",
        "swarm.py": (
            "from strands.multiagent import Swarm\n"
            "from workers.research import research\n"
            "from workers.code import code\n"
            "swarm = Swarm([research, code])\n"
        ),
        "workers/research.py": "from strands import Agent\nresearch = Agent()\n",
        "workers/code.py": "from strands import Agent\ncode = Agent()\n",
    },
    "pydantic_ai_delegation": {
        "requirements.txt": "pydantic-ai\n",
        "orchestrator.py": (
            "from pydantic_ai import Agent\n"
            "from sub_agents.sql import sql_agent\n"
            "from sub_agents.docs import docs_agent\n"
            "parent = Agent('openai:gpt-4o')\n"
        ),
        "sub_agents/sql.py": "from pydantic_ai import Agent\nsql_agent = Agent('openai:gpt-4o')\n",
        "sub_agents/docs.py": "from pydantic_ai import Agent\ndocs_agent = Agent('openai:gpt-4o')\n",
    },
    "livekit_handoff": {
        "requirements.txt": "livekit-agents\n",
        "agent.py": (
            "from livekit.agents import AgentSession\n"
            "from sub_agents.intake import IntakeAgent\n"
            "from sub_agents.billing import BillingAgent\n"
            "session = AgentSession()\n"
        ),
        "sub_agents/intake.py": "from livekit.agents import Agent\nclass IntakeAgent(Agent): pass\n",
        "sub_agents/billing.py": "from livekit.agents import Agent\nclass BillingAgent(Agent): pass\n",
    },
    "claude_agent_sdk_subagents": {
        "requirements.txt": "claude-agent-sdk\n",
        "main.py": (
            "from claude_agent_sdk import query, ClaudeAgentOptions\n"
            "from sub_agents.reviewer import reviewer_def\n"
            "from sub_agents.tester import tester_def\n"
            "opts = ClaudeAgentOptions(agents={'reviewer': reviewer_def, 'tester': tester_def})\n"
            "query(prompt='hi', options=opts)\n"
        ),
        "sub_agents/reviewer.py": "from claude_agent_sdk import AgentDefinition\nreviewer_def = AgentDefinition(description='r', prompt='p')\n",
        "sub_agents/tester.py": "from claude_agent_sdk import AgentDefinition\ntester_def = AgentDefinition(description='t', prompt='p')\n",
    },
}


@pytest.mark.parametrize("case", sorted(MULTI_AGENT_CASES))
def test_multi_agent_system_collapses_to_single_parent_across_frameworks(
    tmp_path: Path, case: str
) -> None:
    files = MULTI_AGENT_CASES[case]
    expected_parent = next(path for path in files if "/" not in path and path.endswith(".py"))
    repo = _write(tmp_path / case, files)

    result = _walk(repo)
    assert _entries(result) == [expected_parent]
    assert result.agents[0].subfolder == ""


def test_multiple_agents_and_multi_agent_systems_in_different_folders(tmp_path: Path) -> None:
    """A monorepo with a shared root requirements.txt holding:
    1. a LangGraph multi-agent system in `support_team/` (with `sub_agents/`),
    2. a CrewAI multi-agent system in `research_crew/` (with local `agents/` folder),
    3. an independent OpenAI Agents SDK agent in `triage_bot/` (must NOT be shadowed by
       sibling `research_crew/agents/`), and
    4. an independent Pydantic AI agent in `billing_bot/` with its own pyproject.toml.
    """
    repo = _write(
        tmp_path,
        {
            "requirements.txt": "langgraph\ncrewai\nopenai-agents\npydantic-ai\n",
            # 1. Multi-agent LangGraph in subfolder (local subfolder import without own pyproject)
            "support_team/supervisor.py": (
                "import os\n"
                "from langgraph_supervisor import create_supervisor\n"
                "from sub_agents.triage import triage\n"
                "from sub_agents.refund import refund\n"
                "os.getenv('SUPPORT_DB_URL')\n"
                "app = create_supervisor([triage, refund])\n"
            ),
            "support_team/sub_agents/triage.py": (
                "from langgraph.graph import StateGraph\ntriage = StateGraph(dict)\n"
            ),
            "support_team/sub_agents/refund.py": (
                "from langgraph.graph import StateGraph\nrefund = StateGraph(dict)\n"
            ),
            # 2. Multi-agent CrewAI in sibling folder with its own `agents/` folder
            "research_crew/crew.py": (
                "from crewai import Crew\n"
                "from agents.researcher import researcher\n"
                "from agents.writer import writer\n"
                "crew = Crew(agents=[researcher, writer])\n"
            ),
            "research_crew/agents/researcher.py": (
                "from crewai import Agent\nresearcher = Agent(role='r', goal='g', backstory='b')\n"
            ),
            "research_crew/agents/writer.py": (
                "from crewai import Agent\nwriter = Agent(role='w', goal='g', backstory='b')\n"
            ),
            # 3. Independent OpenAI Agents SDK agent in sibling folder
            "triage_bot/agent.py": (
                "from agents import Agent\n"
                "triage_bot = Agent(name='triage')\n"
            ),
            # 4. Independent Pydantic AI agent with its own pyproject.toml
            "billing_bot/pyproject.toml": "[project]\nname = 'billing'\n",
            "billing_bot/src/agent.py": (
                "import os\n"
                "from pydantic_ai import Agent\n"
                "os.getenv('STRIPE_API_KEY')\n"
                "billing = Agent('openai:gpt-4o')\n"
            ),
        },
    )

    result = _walk(repo)
    by_entry = {agent.entry: agent for agent in result.agents}

    assert sorted(by_entry) == [
        "billing_bot/src/agent.py",
        "research_crew/crew.py",
        "support_team/supervisor.py",
        "triage_bot/agent.py",
    ]
    assert by_entry["support_team/supervisor.py"].subfolder == "support_team"
    assert by_entry["research_crew/crew.py"].subfolder == "research_crew"
    assert by_entry["triage_bot/agent.py"].subfolder == "triage_bot"
    assert by_entry["billing_bot/src/agent.py"].subfolder == "billing_bot"

    # Env isolation across sibling folders
    assert "SUPPORT_DB_URL" in by_entry["support_team/supervisor.py"].env_names
    assert "STRIPE_API_KEY" not in by_entry["support_team/supervisor.py"].env_names
    assert "STRIPE_API_KEY" in by_entry["billing_bot/src/agent.py"].env_names
    assert "SUPPORT_DB_URL" not in by_entry["billing_bot/src/agent.py"].env_names


def test_plain_scripts_utilities_and_shadowed_agents_are_rejected(tmp_path: Path) -> None:
    repo = _write(
        tmp_path,
        {
            "embed.py": (
                "from openai import OpenAI\n"
                "OpenAI().embeddings.create(model='text-embedding-3-small', input=['hi'])\n"
            ),
            "transcribe.py": (
                "from openai import OpenAI\n"
                "OpenAI().audio.transcriptions.create(model='whisper-1', file=None)\n"
            ),
            "summarize.py": (
                "from openai import OpenAI\n"
                "OpenAI().chat.completions.create(model='gpt-4o', messages=[{'role':'user','content':'hi'}])\n"
            ),
            "cli_tool.py": (
                "import argparse\n"
                "from openai import OpenAI\n"
                "parser = argparse.ArgumentParser()\n"
                "OpenAI().chat.completions.create(model='gpt-4o', messages=[{'role':'system','content':'x'}])\n"
            ),
            "client_factory.py": (
                "from openai import OpenAI\n"
                "def get_client():\n"
                "    return OpenAI()\n"
            ),
            "vector_index.py": (
                "from llama_index.core import SimpleDirectoryReader, VectorStoreIndex\n"
                "idx = VectorStoreIndex.from_documents(SimpleDirectoryReader('docs').load_data())\n"
            ),
            "setup.py": (
                "from openai import OpenAI\n"
                "OpenAI()\n"
            ),
        },
    )

    result = _walk(repo)
    assert result.agents == ()
    assert not result.candidate_outside_side


def test_custom_tool_calling_agent_loop_is_detected(tmp_path: Path) -> None:
    repo = _write(
        tmp_path,
        {
            "bot.py": (
                "from openai import OpenAI\n"
                "client = OpenAI()\n"
                "TOOLS = [{'type': 'function', 'function': {'name': 'lookup'}}]\n"
                "def run_agent(messages):\n"
                "    while True:\n"
                "        resp = client.chat.completions.create(model='gpt-4o', messages=messages, tools=TOOLS)\n"
                "        msg = resp.choices[0].message\n"
                "        if not msg.tool_calls:\n"
                "            return msg.content\n"
            ),
        },
    )

    result = _walk(repo)
    assert _entries(result) == ["bot.py"]
    assert result.agents[0].sign == "custom_agent"


def test_eval_runner_and_judge_do_not_swallow_real_agents(tmp_path: Path) -> None:
    repo = _write(
        tmp_path,
        {
            "pyproject.toml": "[project]\nname = 'multi'\n",
            "my_agent/agent.py": (
                "from google.adk.agents import LlmAgent\n"
                "root_agent = LlmAgent(name='booking', model='gemini-2.5-flash')\n"
            ),
            "run_eval.py": (
                "from google.adk.runners import InMemoryRunner\n"
                "from my_agent.agent import root_agent\n"
                "runner = InMemoryRunner(agent=root_agent)\n"
            ),
            "sales/agent.py": "from langgraph.graph import StateGraph\ngraph = StateGraph(dict)\n",
            "support/agent.py": "from langgraph.graph import StateGraph\ngraph = StateGraph(dict)\n",
            "compare.py": (
                "from langchain_openai import ChatOpenAI\n"
                "from sales.agent import graph as g1\n"
                "from support.agent import graph as g2\n"
                "ChatOpenAI().invoke('compare')\n"
            ),
        },
    )

    result = _walk(repo)
    assert sorted(_entries(result)) == [
        "my_agent/agent.py",
        "sales/agent.py",
        "support/agent.py",
    ]


def test_reserved_env_names_are_stripped_from_scan_env_names(tmp_path: Path) -> None:
    repo = _write(
        tmp_path,
        {
            "agent.py": (
                "import os\n"
                "from langgraph.graph import StateGraph\n"
                "os.getenv('OPENAI_API_KEY')\n"
                "os.getenv('CUSTOM_API_KEY')\n"
                "os.getenv('FI_API_KEY')\n"
                "os.environ['FI_SECRET_KEY']\n"
                "os.getenv('FI_BASE_URL')\n"
                "os.getenv('HARNESS_OBSERVABILITY')\n"
                "os.getenv('HARNESS_OBSERVABILITY_API_KEY')\n"
                "os.getenv('HARNESS_OBSERVABILITY_SECRET_KEY')\n"
                "os.getenv('HARNESS_OBSERVABILITY_URL')\n"
                "os.getenv('HARNESS_OBSERVABILITY_PROJECT')\n"
                "os.getenv('HARNESS_PLATFORM_API_KEY')\n"
                "os.getenv('HARNESS_PLATFORM_WORKSPACE_ID')\n"
                "os.getenv('SIMULATOR_URL')\n"
                "os.getenv('ALK_HARNESS_MODEL')\n"
                "os.getenv('DOCKER_HOST')\n"
                "os.getenv('HARNESS_WEBHOOK_HOST')\n"
                "os.getenv('HARNESS_WEBHOOK_PORT')\n"
                "g = StateGraph(dict)\n"
            ),
        },
    )

    result = _walk(repo)
    [agent] = result.agents
    for allowed in (
        "OPENAI_API_KEY",
        "CUSTOM_API_KEY",
        "FI_API_KEY",
        "FI_SECRET_KEY",
        "FI_BASE_URL",
    ):
        assert allowed in agent.env_names
    for reserved in (
        "HARNESS_OBSERVABILITY",
        "HARNESS_OBSERVABILITY_API_KEY",
        "HARNESS_OBSERVABILITY_SECRET_KEY",
        "HARNESS_OBSERVABILITY_URL",
        "HARNESS_OBSERVABILITY_PROJECT",
        "HARNESS_PLATFORM_API_KEY",
        "HARNESS_PLATFORM_WORKSPACE_ID",
        "SIMULATOR_URL",
        "ALK_HARNESS_MODEL",
        "DOCKER_HOST",
        "HARNESS_WEBHOOK_HOST",
        "HARNESS_WEBHOOK_PORT",
    ):
        assert reserved not in agent.env_names


def test_root_agent_yaml_triggers_source_and_script_signals(tmp_path: Path) -> None:
    repo = _write(
        tmp_path,
        {
            "support/root_agent.yaml": "name: support\nmodel: gemini-2.5-flash\n",
        },
    )
    result = _walk(repo)
    assert result.source_outside_side is True
    assert result.script_outside_side is True


def test_scan_ai_refuses_test_and_setup_paths(tmp_path: Path) -> None:
    repo = _write(
        tmp_path,
        {
            "tests/test_bot.py": "print('x')\n",
            "setup.py": "print('x')\n",
            "src/agent.py": "print('x')\n",
        },
    )
    kept, refused, _ = scan_ai._checked_pairs(
        str(repo.resolve()),
        ("./",),
        [
            {"folder": "tests", "entry": "tests/test_bot.py"},
            {"folder": "", "entry": "setup.py"},
            {"folder": "src", "entry": "src/agent.py"},
        ],
    )
    assert kept == (("src", "src/agent.py"),)
    assert refused == 2


LIVEKIT_AGENT = (
    "from livekit.agents import Agent, AgentSession, WorkerOptions, cli\n"
    "class Assistant(Agent):\n"
    "    def __init__(self):\n"
    "        super().__init__(instructions='You help callers.')\n"
    "async def entrypoint(ctx):\n"
    "    session = AgentSession()\n"
    "    await session.start(agent=Assistant(), room=ctx.room)\n"
    "if __name__ == '__main__':\n"
    "    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))\n"
)
LIVE_CALL_SIM = (
    "import asyncio\n"
    "from livekit.agents import AgentSession\n"
    "from agent import Assistant\n"
    "async def main():\n"
    "    async with AgentSession() as session:\n"
    "        await session.start(Assistant())\n"
    "        await session.run(user_input='hello')\n"
    "asyncio.run(main())\n"
)


@pytest.mark.parametrize("folder", ["scripts", "evals", "bin", "notebooks"])
def test_a_helper_that_runs_the_agent_from_a_non_agent_folder_is_not_a_second_agent(
    tmp_path: Path, folder: str
) -> None:
    repo = _write(
        tmp_path,
        {
            "requirements.txt": "livekit-agents\n",
            "agent.py": LIVEKIT_AGENT,
            f"{folder}/run_live_call_sim.py": LIVE_CALL_SIM,
        },
    )

    result = _walk(repo)

    assert _entries(result) == ["agent.py"]
    assert result.agents[0].builds == ("livekit",)


def test_an_agent_only_inside_a_scripts_folder_is_never_a_candidate(
    tmp_path: Path,
) -> None:
    repo = _write(
        tmp_path,
        {
            "requirements.txt": "livekit-agents\n",
            "scripts/voice_agent.py": LIVEKIT_AGENT,
        },
    )

    result = _walk(repo)

    assert result.agents == ()
    assert not result.candidate_outside_side
    kept, refused, _ = scan_ai._checked_pairs(
        str(repo.resolve()),
        ("./",),
        [{"folder": "scripts", "entry": "scripts/voice_agent.py"}],
    )
    assert (kept, refused) == ((), 1)


def test_an_examples_folder_stays_a_side_fallback(tmp_path: Path) -> None:
    repo = _write(tmp_path, {"examples/voice_agent.py": LIVEKIT_AGENT})

    [agent] = _walk(repo).agents

    assert (agent.entry, agent.side) == ("examples/voice_agent.py", True)


OPENAI_AGENTS_SDK_AGENT = (
    "from agents import Agent, Runner\n"
    "a = Agent(name='x', instructions='hi')\n"
    "def run(q):\n"
    "    return Runner.run_sync(a, q)\n"
)


def test_an_agents_folder_without_init_does_not_hide_the_openai_agents_sdk(
    tmp_path: Path,
) -> None:
    repo = _write(
        tmp_path,
        {
            "requirements.txt": "openai-agents\n",
            "agents/support/agent.py": OPENAI_AGENTS_SDK_AGENT,
            "agents/billing/agent.py": OPENAI_AGENTS_SDK_AGENT,
        },
    )

    result = _walk(repo)

    assert _entries(result) == ["agents/billing/agent.py", "agents/support/agent.py"]
    assert all(agent.builds == ("openai_agents",) for agent in result.agents)


def test_an_agents_package_still_hides_the_openai_agents_sdk(tmp_path: Path) -> None:
    repo = _write(
        tmp_path,
        {
            "requirements.txt": "openai-agents\n",
            "agents/__init__.py": "",
            "agents/support/agent.py": OPENAI_AGENTS_SDK_AGENT,
            "agents/billing/agent.py": OPENAI_AGENTS_SDK_AGENT,
        },
    )

    assert _walk(repo).agents == ()


TOOL_LOOP_AGENT = (
    "from openai import OpenAI\n"
    "client = OpenAI()\n"
    "SYSTEM = 'You are a helpful agent'\n"
    "def run():\n"
    "    messages = [{'role': 'system', 'content': SYSTEM}]\n"
    "    while True:\n"
    "        r = client.chat.completions.create(\n"
    "            model='gpt-4o', messages=messages, tools=[{'type': 'function'}]\n"
    "        )\n"
    "        for call in r.choices[0].message.tool_calls or []:\n"
    "            messages.append({'role': 'tool', 'content': 'x'})\n"
    "run()\n"
)


def test_an_expression_too_deep_to_walk_does_not_hide_the_agent(tmp_path: Path) -> None:
    chain = " + ".join(["1"] * 1500)
    repo = _write(tmp_path, {"agent.py": TOOL_LOOP_AGENT + f"X = {chain}\n"})

    result = _walk(repo)

    assert _entries(result) == ["agent.py"]
    assert result.unread_files == 0


ARGPARSE_AGENT = (
    "import argparse\n"
    "from openai import OpenAI\n"
    "client = OpenAI()\n"
    "SYSTEM = 'You are a support agent'\n"
    "def respond(history):\n"
    "    return client.chat.completions.create(\n"
    "        model='gpt-4o', messages=[{'role': 'system', 'content': SYSTEM}] + history\n"
    "    )\n"
    "if __name__ == '__main__':\n"
    "    p = argparse.ArgumentParser()\n"
    "    p.add_argument('--q')\n"
    "    a = p.parse_args()\n"
    "    print(respond([{'role': 'user', 'content': a.q}]))\n"
)
SERVES_AGENT = (
    "from agent import respond\n"
    "from fastapi import FastAPI\n"
    "app = FastAPI()\n"
    "@app.post('/chat')\n"
    "def chat(m: dict):\n"
    "    return respond(m['history'])\n"
)


def test_an_agent_with_a_command_line_main_that_a_server_imports_is_listed(
    tmp_path: Path,
) -> None:
    repo = _write(
        tmp_path,
        {
            "requirements.txt": "openai\n",
            "agent.py": ARGPARSE_AGENT,
            "server.py": SERVES_AGENT,
        },
    )

    assert _entries(_walk(repo)) == ["agent.py"]


def test_a_command_line_script_nothing_imports_is_still_rejected(
    tmp_path: Path,
) -> None:
    repo = _write(
        tmp_path, {"requirements.txt": "openai\n", "agent.py": ARGPARSE_AGENT}
    )

    assert _walk(repo).agents == ()


def test_a_command_line_script_only_a_test_imports_is_still_rejected(
    tmp_path: Path,
) -> None:
    repo = _write(
        tmp_path,
        {
            "requirements.txt": "openai\n",
            "agent.py": ARGPARSE_AGENT,
            "tests/test_agent.py": "from agent import respond\n",
        },
    )

    assert _walk(repo).agents == ()


ONE_CALL_PER_TURN = (
    "from openai import OpenAI\n"
    "client = OpenAI()\n"
    "def reply(history):\n"
    "    resp = client.chat.completions.create(model='gpt-4o', messages=history)\n"
    "    return resp.choices[0].message.content\n"
)


def test_an_agent_py_making_one_provider_call_per_turn_is_found(
    tmp_path: Path,
) -> None:
    repo = _write(
        tmp_path, {"requirements.txt": "openai\n", "agent.py": ONE_CALL_PER_TURN}
    )

    result = _walk(repo)

    assert _entries(result) == ["agent.py"]
    assert result.agents[0].sign == "agent_py"


def test_a_one_shot_script_not_named_agent_py_is_still_dropped(
    tmp_path: Path,
) -> None:
    repo = _write(
        tmp_path, {"requirements.txt": "openai\n", "reply.py": ONE_CALL_PER_TURN}
    )

    assert _walk(repo).agents == ()


def test_names_the_platform_refuses_are_never_listed_in_any_case(
    tmp_path: Path,
) -> None:
    repo = _write(
        tmp_path,
        {
            "agent.py": (
                "import os\n"
                "from langgraph.graph import StateGraph\n"
                "os.getenv('CUSTOM_API_KEY')\n"
                "os.getenv('ld_preload')\n"
                "os.getenv('LD_PRELOAD')\n"
                "os.getenv('PYTHONSTARTUP')\n"
                "os.getenv('NODE_OPTIONS')\n"
                "os.getenv('HARNESS_WEBHOOK_URL')\n"
                "os.getenv('harness_observability_api_key')\n"
                "os.getenv('harness_platform_workspace_id')\n"
                "os.getenv('alk_harness_model')\n"
                "os.getenv('HTTPS_PROXY')\n"
                "os.getenv('GIT_TOKEN')\n"
                "g = StateGraph(dict)\n"
            ),
        },
    )

    [agent] = _walk(repo).agents

    assert set(agent.env_names) == {"CUSTOM_API_KEY", "HTTPS_PROXY", "GIT_TOKEN"}
    assert scan_walk.sanitize_required_env_names(
        ["node_options", "Ld_Preload", "DB_URL"]
    ) == ("DB_URL",)
