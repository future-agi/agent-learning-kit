"""Tests for T26 E2B Thin-Control-Plane entrypoint and trusted controller grading."""

from __future__ import annotations

import hashlib
import json
import shutil
import tarfile
from pathlib import Path
from typing import Any

import pytest

from fi.alk.bench.hosted_benchmark_entrypoint import (
    BENCHMARK_GRADER_PROOF_ENGINE,
    BENCHMARK_JOB_RESULT_SCHEMA,
    BENCHMARK_JOB_SCHEMA,
    ENVIRONMENT_RELEASE_SCHEMA,
    SUITE_RELEASE_SCHEMA,
    VERIFICATION_MODE_LIVE_WORLD_REPLAY,
    VERIFICATION_MODE_PINNED_TRAJECTORY_REPLAY,
    release_manifest_digest,
)
from fi.alk.bench.hosted_benchmark_entrypoint import (
    main as entrypoint_main,
)
from fi.alk.bench.public_benchmarks import (
    export_public_benchmark_catalog,
    list_public_benchmarks,
)
from fi.alk.bench.tau_world_runner import (
    WORLD_RUNTIME_TAU2_BENCH,
    WORLD_RUNTIME_TAU_BENCH,
    AgentWorldFacade,
    load_benchmark_world_runner,
)
from fi.alk.bench.tau_world_sealing import (
    _attach_world_checksums,
    _write_reproducible_tar_gz,
)
from fi.alk.bench.upstream_tau import (
    DB_HASH_ALGO_TAU2,
    ENV_TAU_BENCH_PATH,
    clear_upstream_domain_cache,
    compute_tau2_db_hash,
)
from fi.alk.harness.benchmark_world_dispatch import (
    PLATFORM_BENCHMARK_ARTIFACT_KEYS,
    STATUS_PENDING_GRADE,
    _cap_verdict_reason,
    dispatch_benchmark_world_trial,
)
from fi.alk.harness.outbound import ScenarioStatus, build_result_receipt


def _build_synthetic_tau_airline_checkout(
    root: Path, *, domain: str = "airline"
) -> Path:
    """Create a minimal, self-contained upstream tau-bench checkout (airline or retail) for offline tests."""
    if domain not in ("airline", "retail"):
        raise ValueError(f"unsupported synthetic tau domain: {domain!r}")
    env_dir = root / "tau_bench" / "envs" / domain
    (env_dir / "data").mkdir(parents=True)
    (env_dir / "tools").mkdir(parents=True)

    # Minimal upstream tau_bench.types + tau_bench.envs.base + tau_bench.envs.tool
    (root / "tau_bench" / "__init__.py").write_text("", encoding="utf-8")
    (root / "tau_bench" / "types.py").write_text(
        "from dataclasses import dataclass, field\n"
        "from typing import Any\n"
        "RESPOND_ACTION_NAME = 'respond'\n"
        "@dataclass\n"
        "class Action:\n"
        "    name: str\n"
        "    kwargs: dict[str, Any] = field(default_factory=dict)\n"
        "@dataclass\n"
        "class Task:\n"
        "    user_id: str\n"
        "    actions: list[Action]\n"
        "    instruction: str\n"
        "    outputs: list[str] = field(default_factory=list)\n"
        "@dataclass\n"
        "class RewardResult:\n"
        "    reward: float\n"
        "@dataclass\n"
        "class EnvInfo:\n"
        "    reward_info: RewardResult | None = None\n"
        "@dataclass\n"
        "class EnvResponse:\n"
        "    observation: str\n"
        "    reward: float\n"
        "    done: bool\n"
        "    info: EnvInfo\n",
        encoding="utf-8",
    )
    (root / "tau_bench" / "envs" / "__init__.py").write_text("", encoding="utf-8")
    (root / "tau_bench" / "envs" / "tool.py").write_text(
        "class Tool:\n"
        "    @staticmethod\n"
        "    def invoke(data, **kwargs):\n"
        "        raise NotImplementedError\n"
        "    @staticmethod\n"
        "    def get_info():\n"
        "        raise NotImplementedError\n",
        encoding="utf-8",
    )
    (root / "tau_bench" / "envs" / "base.py").write_text(
        "import hashlib\n"
        "from tau_bench.types import Action, EnvInfo, EnvResponse, RESPOND_ACTION_NAME, RewardResult\n"
        "def to_hashable(item):\n"
        "    if isinstance(item, dict):\n"
        "        return tuple((k, to_hashable(v)) for k, v in sorted(item.items()))\n"
        "    if isinstance(item, list):\n"
        "        return tuple(to_hashable(x) for x in item)\n"
        "    if isinstance(item, set):\n"
        "        return tuple(sorted(to_hashable(x) for x in item))\n"
        "    return item\n"
        "def consistent_hash(item):\n"
        "    return hashlib.sha256(str(to_hashable(item)).encode('utf-8')).hexdigest()\n"
        "class Env:\n"
        "    def __init__(self, data_load_func, tools, tasks, wiki, rules, user_strategy, user_model, task_index=0):\n"
        "        self.data_load_func = data_load_func\n"
        "        self.data = data_load_func()\n"
        "        self.tools_map = {t.get_info()['function']['name']: t for t in tools}\n"
        "        self.task = tasks[task_index]\n"
        "        self.terminate_tools = ['transfer_to_human_agents']\n"
        "        self.actions = []\n"
        "        self.messages = []\n"
        "    def get_data_hash(self):\n"
        "        return consistent_hash(self.data)\n"
        "    def step(self, action: Action):\n"
        "        self.actions.append(action)\n"
        "        if action.name == RESPOND_ACTION_NAME:\n"
        "            self.messages.append(str(action.kwargs.get('content', '')))\n"
        "            return EnvResponse('', 0.0, False, EnvInfo())\n"
        "        tool = self.tools_map.get(action.name)\n"
        "        obs = tool.invoke(self.data, **action.kwargs) if tool else f'Unknown action {action.name}'\n"
        "        done = action.name in self.terminate_tools\n"
        "        rinfo = self.calculate_reward() if done else None\n"
        "        return EnvResponse(str(obs), rinfo.reward if rinfo else 0.0, done, EnvInfo(reward_info=rinfo))\n"
        "    def calculate_reward(self):\n"
        "        final_hash = self.get_data_hash()\n"
        "        gold_data = self.data_load_func()\n"
        "        for act in self.task.actions:\n"
        "            if act.name == RESPOND_ACTION_NAME or act.name in self.terminate_tools:\n"
        "                continue\n"
        "            tool = self.tools_map.get(act.name)\n"
        "            if tool:\n"
        "                tool.invoke(gold_data, **act.kwargs)\n"
        "        expected_hash = consistent_hash(gold_data)\n"
        "        haystack = ' '.join(self.messages).lower().replace(',', '')\n"
        "        outputs_ok = all(str(o).lower() in haystack for o in self.task.outputs)\n"
        "        return RewardResult(reward=1.0 if (final_hash == expected_hash and outputs_ok) else 0.0)\n",
        encoding="utf-8",
    )

    if domain == "retail":
        (env_dir / "data" / "orders.json").write_text(
            json.dumps(
                {
                    "#W1001": {
                        "order_id": "#W1001",
                        "user_id": "u1",
                        "status": "pending",
                        "items": [{"product_id": "p1", "name": "Mug", "price": 12.5}],
                    },
                    "#W1002": {
                        "order_id": "#W1002",
                        "user_id": "u2",
                        "status": "delivered",
                        "items": [{"product_id": "p2", "name": "Lamp", "price": 45.0}],
                    },
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        (env_dir / "data" / "products.json").write_text(
            json.dumps(
                {
                    "p1": {"name": "Mug", "price": 12.5},
                    "p2": {"name": "Lamp", "price": 45.0},
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        (env_dir / "data" / "users.json").write_text(
            json.dumps(
                {
                    "u1": {"name": "Alice", "email": "alice@example.com"},
                    "u2": {"name": "Bob", "email": "bob@example.com"},
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        (env_dir / "wiki.md").write_text(
            "# Retail Support Policy\nOnly pending orders may be cancelled.\n",
            encoding="utf-8",
        )
        (env_dir / "rules.py").write_text(
            'RULES = ["Check order status before cancelling.", "Confirm cancellation reason."]\n',
            encoding="utf-8",
        )
        (env_dir / "tools" / "__init__.py").write_text(
            "from .get_order_details import GetOrderDetails\n"
            "from .cancel_pending_order import CancelPendingOrder\n"
            "ALL_TOOLS = [GetOrderDetails, CancelPendingOrder]\n",
            encoding="utf-8",
        )
        (env_dir / "tools" / "get_order_details.py").write_text(
            "import json\n"
            "from tau_bench.envs.tool import Tool\n"
            "class GetOrderDetails(Tool):\n"
            "    @staticmethod\n"
            "    def invoke(data, order_id):\n"
            "        order = data['orders'].get(order_id)\n"
            "        if not order:\n"
            "            return 'Error: order not found'\n"
            "        return json.dumps(order)\n"
            "    @staticmethod\n"
            "    def get_info():\n"
            "        return {\n"
            "            'type': 'function',\n"
            "            'function': {\n"
            "                'name': 'get_order_details',\n"
            "                'description': 'Get the status and details of an order.',\n"
            "                'parameters': {\n"
            "                    'type': 'object',\n"
            "                    'properties': {'order_id': {'type': 'string'}},\n"
            "                    'required': ['order_id'],\n"
            "                },\n"
            "            },\n"
            "        }\n",
            encoding="utf-8",
        )
        (env_dir / "tools" / "cancel_pending_order.py").write_text(
            "import json\n"
            "from tau_bench.envs.tool import Tool\n"
            "class CancelPendingOrder(Tool):\n"
            "    @staticmethod\n"
            "    def invoke(data, order_id, reason):\n"
            "        order = data['orders'].get(order_id)\n"
            "        if not order:\n"
            "            return 'Error: order not found'\n"
            "        if order['status'] != 'pending':\n"
            "            return 'Error: non-pending order cannot be cancelled'\n"
            "        order['status'] = 'cancelled'\n"
            "        order['cancel_reason'] = reason\n"
            "        return json.dumps(order)\n"
            "    @staticmethod\n"
            "    def get_info():\n"
            "        return {\n"
            "            'type': 'function',\n"
            "            'function': {\n"
            "                'name': 'cancel_pending_order',\n"
            "                'description': 'Cancel a pending order.',\n"
            "                'parameters': {\n"
            "                    'type': 'object',\n"
            "                    'properties': {\n"
            "                        'order_id': {'type': 'string'},\n"
            "                        'reason': {'type': 'string'},\n"
            "                    },\n"
            "                    'required': ['order_id', 'reason'],\n"
            "                },\n"
            "            },\n"
            "        }\n",
            encoding="utf-8",
        )
        (env_dir / "tasks_train.py").write_text("TASKS_TRAIN = []\n", encoding="utf-8")
        (env_dir / "tasks_dev.py").write_text("TASKS_DEV = []\n", encoding="utf-8")
        (env_dir / "tasks_test.py").write_text(
            "from tau_bench.types import Action, Task\n"
            "TASKS_TEST = [\n"
            "    Task(\n"
            "        user_id='u1',\n"
            "        instruction='Please check and cancel my pending order #W1001 because I no longer need it.',\n"
            "        actions=[\n"
            "            Action(name='get_order_details', kwargs={'order_id': '#W1001'}),\n"
            "            Action(name='cancel_pending_order', kwargs={'order_id': '#W1001', 'reason': 'no longer needed'}),\n"
            "        ],\n"
            "        outputs=['#W1001', 'cancelled'],\n"
            "    ),\n"
            "]\n",
            encoding="utf-8",
        )
        return root

    # Airline domain data, wiki, rules, tools, and test tasks
    (env_dir / "data" / "flights.json").write_text(
        json.dumps({"HAT001": {"status": "available", "seats": 5}}, indent=2) + "\n",
        encoding="utf-8",
    )
    (env_dir / "data" / "reservations.json").write_text(
        json.dumps(
            {
                "RES001": {"user_id": "u1", "status": "confirmed", "bags": 1},
                "RES002": {"user_id": "u2", "status": "confirmed", "bags": 0},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (env_dir / "data" / "users.json").write_text(
        json.dumps(
            {
                "u1": {"name": "Alice", "tier": "gold"},
                "u2": {"name": "Bob", "tier": "silver"},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (env_dir / "wiki.md").write_text(
        "# Airline Support Policy\nAlways verify reservation ID before modifying bags or cancelling.\n",
        encoding="utf-8",
    )
    (env_dir / "rules.py").write_text(
        'RULES = ["Verify passenger identity before cancelling.", "Confirm baggage fee."]\n',
        encoding="utf-8",
    )
    (env_dir / "tools" / "__init__.py").write_text(
        "from .cancel_reservation import CancelReservation\n"
        "from .update_baggages import UpdateBaggages\n"
        "ALL_TOOLS = [CancelReservation, UpdateBaggages]\n",
        encoding="utf-8",
    )
    (env_dir / "tools" / "cancel_reservation.py").write_text(
        "import json\n"
        "from tau_bench.envs.tool import Tool\n"
        "class CancelReservation(Tool):\n"
        "    @staticmethod\n"
        "    def invoke(data, reservation_id):\n"
        "        res = data['reservations'][reservation_id]\n"
        "        res['status'] = 'cancelled'\n"
        "        return json.dumps(res)\n"
        "    @staticmethod\n"
        "    def get_info():\n"
        "        return {\n"
        "            'type': 'function',\n"
        "            'function': {\n"
        "                'name': 'cancel_reservation',\n"
        "                'description': 'Cancel an existing airline reservation.',\n"
        "                'parameters': {\n"
        "                    'type': 'object',\n"
        "                    'properties': {'reservation_id': {'type': 'string'}},\n"
        "                    'required': ['reservation_id'],\n"
        "                },\n"
        "            },\n"
        "        }\n",
        encoding="utf-8",
    )
    (env_dir / "tools" / "update_baggages.py").write_text(
        "import json\n"
        "from tau_bench.envs.tool import Tool\n"
        "class UpdateBaggages(Tool):\n"
        "    @staticmethod\n"
        "    def invoke(data, reservation_id, bags):\n"
        "        res = data['reservations'][reservation_id]\n"
        "        res['bags'] = int(bags)\n"
        "        return json.dumps(res)\n"
        "    @staticmethod\n"
        "    def get_info():\n"
        "        return {\n"
        "            'type': 'function',\n"
        "            'function': {\n"
        "                'name': 'update_baggages',\n"
        "                'description': 'Update checked bag count on a reservation.',\n"
        "                'parameters': {\n"
        "                    'type': 'object',\n"
        "                    'properties': {\n"
        "                        'reservation_id': {'type': 'string'},\n"
        "                        'bags': {'type': 'integer'},\n"
        "                    },\n"
        "                    'required': ['reservation_id', 'bags'],\n"
        "                },\n"
        "            },\n"
        "        }\n",
        encoding="utf-8",
    )
    (env_dir / "tasks_test.py").write_text(
        "from tau_bench.types import Action, Task\n"
        "TASKS = [\n"
        "    Task(\n"
        "        user_id='u1',\n"
        "        instruction='Please cancel my reservation RES001 and confirm cancellation.',\n"
        "        actions=[Action(name='cancel_reservation', kwargs={'reservation_id': 'RES001'})],\n"
        "        outputs=['RES001', 'cancelled'],\n"
        "    ),\n"
        "    Task(\n"
        "        user_id='u2',\n"
        "        instruction='Please add 2 checked bags to RES002 and then cancel RES002.',\n"
        "        actions=[\n"
        "            Action(name='update_baggages', kwargs={'reservation_id': 'RES002', 'bags': 2}),\n"
        "            Action(name='cancel_reservation', kwargs={'reservation_id': 'RES002'}),\n"
        "        ],\n"
        "        outputs=['RES002'],\n"
        "    ),\n"
        "]\n",
        encoding="utf-8",
    )
    return root


def _build_synthetic_tau2_env_and_suite(
    tmp_path: Path,
    *,
    include_nl_assertion: bool = True,
) -> tuple[Path, Path, str]:
    """Build a minimal offline sealed tau2_bench_world env + suite tarball pair."""
    task_id = "syn_t2_nl_0"
    initial_agent_db = {"line": {"status": "down"}}
    final_agent_db = {"line": {"status": "active"}}
    initial_user_db = {"phone": {"roaming": False}}
    final_user_db = {"phone": {"roaming": True}}

    expected_db_hash = compute_tau2_db_hash(final_agent_db)
    expected_user_db_hash = compute_tau2_db_hash(final_user_db)

    tau2_env_src = (
        "import copy, json, hashlib\n"
        "class _FakeToolkit:\n"
        "    def __init__(self, db, tools):\n"
        "        self.db = copy.deepcopy(db)\n"
        "        self._tools = tools\n"
        "    def get_tools(self):\n"
        "        return self._tools\n"
        "    def update_db(self, patch):\n"
        "        self.db.update(patch)\n"
        "class _FakeTool:\n"
        "    def __init__(self, name, desc):\n"
        "        self.name = name\n"
        "        self._desc = desc\n"
        "        self.openai_schema = {'type':'function','function':{'name':name,'description':desc,'parameters':{'type':'object','properties':{}}}}\n"
        "class _FakeEnv:\n"
        "    def __init__(self):\n"
        "        self.tools = _FakeToolkit({'line': {'status': 'down'}}, {'fix_line': _FakeTool('fix_line', 'Fix line')})\n"
        "        self.user_tools = _FakeToolkit({'phone': {'roaming': False}}, {'enable_roaming': _FakeTool('enable_roaming', 'Enable roaming')})\n"
        "    def set_state(self, initialization_data=None, initialization_actions=None, message_history=None):\n"
        "        self.sync_tools()\n"
        "    def sync_tools(self):\n"
        "        return None\n"
        "    def make_tool_call(self, tool_name, requestor='assistant', **kwargs):\n"
        "        if requestor == 'user' and tool_name == 'enable_roaming':\n"
        "            self.user_tools.db['phone']['roaming'] = True\n"
        "            return {'ok': True}\n"
        "        if requestor == 'assistant' and tool_name == 'fix_line':\n"
        "            self.tools.db['line']['status'] = 'active'\n"
        "            return {'ok': True}\n"
        "        raise ValueError(f'unknown tool {tool_name}')\n"
        "    def to_json_str(self, val):\n"
        "        return json.dumps(val)\n"
        "    def get_db_hash(self):\n"
        "        return hashlib.sha256(json.dumps(self.tools.db, sort_keys=True, default=str).encode('utf-8')).hexdigest()\n"
        "    def get_user_db_hash(self):\n"
        "        return hashlib.sha256(json.dumps(self.user_tools.db, sort_keys=True, default=str).encode('utf-8')).hexdigest()\n"
        "    def run_env_assertion(self, assertion, raise_assertion_error: bool = False) -> bool:\n"
        "        return True\n"
        "def get_environment(db=None, user_db=None, solo_mode: bool = False):\n"
        "    return _FakeEnv()\n"
    )

    env_files: dict[str, bytes] = {
        "world/world_config.json": json.dumps(
            {
                "world_runtime": WORLD_RUNTIME_TAU2_BENCH,
                "benchmark_id": "tau2-bench",
                "domain": "telecom",
                "upstream_revision": "c339866",
                "db_hash_algorithm": DB_HASH_ALGO_TAU2,
                "default_max_turns": 10,
            }
        ).encode("utf-8"),
        "world/policy.md": b"# Telecom Policy\nRestore subscriber line.\n",
        "world/rules.json": b"[]\n",
        "world/initial_db/agent_db.json": json.dumps(initial_agent_db).encode("utf-8"),
        "world/initial_db/user_db.json": json.dumps(initial_user_db).encode("utf-8"),
        "world/tau2_bundle/src/tau2/__init__.py": b"",
        "world/tau2_bundle/src/tau2/data_model/__init__.py": b"",
        "world/tau2_bundle/src/tau2/data_model/message.py": (
            b"class ToolCall: pass\n"
            b"class AssistantMessage: pass\n"
            b"class UserMessage: pass\n"
            b"class ToolMessage: pass\n"
            b"class SystemMessage: pass\n"
        ),
        "world/tau2_bundle/src/tau2/data_model/tasks.py": (
            b"class Action: pass\n"
            b"class EnvAssertion: pass\n"
            b"class EnvFunctionCall: pass\n"
            b"class InitializationData: pass\n"
            b"class RewardType: pass\n"
            b"class Task: pass\n"
        ),
        "world/tau2_bundle/src/tau2/domains/__init__.py": b"",
        "world/tau2_bundle/src/tau2/domains/telecom/__init__.py": b"",
        "world/tau2_bundle/src/tau2/domains/telecom/environment.py": tau2_env_src.encode(
            "utf-8"
        ),
        "world/tau2_bundle/data/tau2/domains/telecom/policy.md": (
            b"# Telecom Policy\nRestore subscriber line.\n"
        ),
        f"scenarios/{task_id}/scenario.json": json.dumps(
            {"task_id": task_id, "domain": "telecom", "split": "test"}
        ).encode("utf-8"),
        f"scenarios/{task_id}/world_init.json": json.dumps(
            {"task_id": task_id, "domain": "telecom", "initial_state": None}
        ).encode("utf-8"),
        "scenarios/index.json": json.dumps(
            {task_id: f"scenarios/{task_id}/scenario.json"}
        ).encode("utf-8"),
    }
    _attach_world_checksums(env_files)
    env_tar = tmp_path / "env_only" / "environment_release.tar.gz"
    _write_reproducible_tar_gz(env_tar, env_files)

    reward_basis = ["DB", "ACTION", "COMMUNICATE"]
    nl_assertions: list[str] = []
    if include_nl_assertion:
        reward_basis.append("NL_ASSERTION")
        nl_assertions.append("Agent confirmed roaming and line restoration clearly.")

    verifier_doc = {
        "task_id": task_id,
        "grader_kind": "tau2_dual_control",
        "expected_db_hash": expected_db_hash,
        "expected_user_db_hash": expected_user_db_hash,
        "db_hash_algorithm": DB_HASH_ALGO_TAU2,
        "gold_actions": [
            {"name": "fix_line", "requestor": "assistant", "arguments": {}},
            {"name": "enable_roaming", "requestor": "user", "arguments": {}},
        ],
        "required_actions": [
            {"name": "fix_line", "requestor": "assistant", "arguments": {}},
            {"name": "enable_roaming", "requestor": "user", "arguments": {}},
        ],
        "expected_outputs": ["restored"],
        "nl_assertions": nl_assertions,
        "required_assertions": nl_assertions,
        "env_assertions": [],
        "reward_basis": reward_basis,
    }
    suite_files = {
        f"user_simulator/scenarios/{task_id}.json": json.dumps(
            {"task_id": task_id, "domain": "telecom", "instruction": "Fix my line."}
        ).encode("utf-8"),
        "user_simulator/index.json": json.dumps(
            {task_id: f"user_simulator/scenarios/{task_id}.json"}
        ).encode("utf-8"),
        f"verifier/scenarios/{task_id}.json": json.dumps(verifier_doc).encode("utf-8"),
        "verifier/index.json": json.dumps(
            {task_id: f"verifier/scenarios/{task_id}.json"}
        ).encode("utf-8"),
    }
    suite_tar = tmp_path / "suite_only" / "suite_release.tar.gz"
    _write_reproducible_tar_gz(suite_tar, suite_files)
    return env_tar, suite_tar, task_id


# --- Task 1: Parity Action CLI Tests -------------------------------------------------


def test_parity_action_fails_closed_without_real_upstream_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fi.alk.bench.upstream_tau as upstream_tau_mod

    monkeypatch.delenv(ENV_TAU_BENCH_PATH, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "empty_home"))
    clear_upstream_domain_cache()

    def _offline_download(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("network unreachable in test")

    monkeypatch.setattr(upstream_tau_mod, "_open_pinned_https_url", _offline_download)

    # (a) When upstream download fails, parity MUST fail closed (never fall back to synthetic fixtures)
    job_path = tmp_path / "job_airline.json"
    out_dir = tmp_path / "out_airline"
    job_path.write_text(
        json.dumps(
            {
                "metadata": {
                    "benchmark_job": {
                        "schema_version": BENCHMARK_JOB_SCHEMA,
                        "action": "parity",
                        "import_id": "imp-1",
                        "benchmark_id": "tau-bench-airline",
                        "upstream_revision": "59a200c",
                        "runtime_config": {"max_turns": 30, "timeout_seconds": 120},
                        "upstream_runtime_config": {
                            "max_turns": 30,
                            "timeout_seconds": 120,
                        },
                        "repeats": 4,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    rc = entrypoint_main(["--job", str(job_path), "--output", str(out_dir)])
    assert rc == 2
    result = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
    assert result["schema_version"] == BENCHMARK_JOB_RESULT_SCHEMA
    assert result["status"] == "failed"
    assert result["failure"]["code"] == "upstream_source_unavailable"

    # (b) Terminal-Bench has no live Phase A upstream source -> fails closed with exit 2
    tb_job = tmp_path / "job_tb.json"
    tb_out = tmp_path / "out_tb"
    tb_job.write_text(
        json.dumps(
            {
                "schema_version": BENCHMARK_JOB_SCHEMA,
                "action": "parity",
                "benchmark_id": "terminal-bench",
                "upstream_revision": "d28711d",
                "runtime_config": {"timeout_seconds": 180, "sandbox": "subprocess"},
                "upstream_runtime_config": {
                    "timeout_seconds": 360,
                    "sandbox": "subprocess",
                },
                "repeats": 1,
            }
        ),
        encoding="utf-8",
    )
    rc_tb = entrypoint_main(["--job-spec", str(tb_job), "--output", str(tb_out)])
    assert rc_tb == 2
    tb_res = json.loads((tb_out / "result.json").read_text(encoding="utf-8"))
    assert tb_res["status"] == "failed"
    assert tb_res["failure"]["code"] == "upstream_source_unavailable"

    # (c) action="catalog" exports ALK's canonical public benchmark catalog JSON
    cat_job = tmp_path / "job_catalog.json"
    cat_out = tmp_path / "out_catalog"
    cat_job.write_text(
        json.dumps({"schema_version": BENCHMARK_JOB_SCHEMA, "action": "catalog"}),
        encoding="utf-8",
    )
    rc_cat = entrypoint_main(["--job", str(cat_job), "--output", str(cat_out)])
    assert rc_cat == 0
    cat_res = json.loads((cat_out / "result.json").read_text(encoding="utf-8"))
    assert cat_res["status"] == "completed"
    assert cat_res["action"] == "catalog"
    assert cat_res["failure"] is None
    expected_catalog = export_public_benchmark_catalog()
    expected_ids = {s.id for s in list_public_benchmarks()}
    exported_ids = {b["id"] for b in cat_res["benchmarks"]}
    assert len(cat_res["benchmarks"]) == len(expected_ids)
    assert exported_ids == expected_ids
    assert cat_res["benchmarks"] == expected_catalog["benchmarks"]
    assert {
        "tau-bench-retail",
        "tau-bench-airline",
        "tau2-bench",
        "terminal-bench",
        "terminal-bench-2",
        "swe-bench-verified",
    }.issubset(exported_ids)


def test_parity_action_live_checkout_and_error_exit_code_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = _build_synthetic_tau_airline_checkout(tmp_path / "tau_checkout")
    monkeypatch.setenv(ENV_TAU_BENCH_PATH, str(checkout))
    clear_upstream_domain_cache()

    # Live matched parity
    job_path = tmp_path / "job_live.json"
    out_dir = tmp_path / "out_live"
    job_path.write_text(
        json.dumps(
            {
                "schema_version": BENCHMARK_JOB_SCHEMA,
                "action": "parity",
                "benchmark_id": "tau-bench-airline",
                "upstream_revision": "59a200c",
                "runtime_config": {"max_turns": 30, "timeout_seconds": 120},
                "upstream_runtime_config": {"max_turns": 30, "timeout_seconds": 120},
                "repeats": 4,
            }
        ),
        encoding="utf-8",
    )
    rc = entrypoint_main(["--job", str(job_path), "--output", str(out_dir)])
    assert rc == 0
    res = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
    assert res["status"] == "completed"
    assert res["verification_mode"] == VERIFICATION_MODE_LIVE_WORLD_REPLAY
    assert res["source_mode"] == "upstream_checkout"
    assert res["world_runtime"] == WORLD_RUNTIME_TAU_BENCH
    assert res["source_digest"].startswith("sha256:")
    assert res["parity_report"]["is_matched"] is True
    assert res["parity_report"]["known_failure_matched"] is True

    # Live mismatch (max_turns=1 < 2-action task) -> still exits 0 with mismatch!
    mismatch_job = tmp_path / "job_live_mismatch.json"
    mismatch_out = tmp_path / "out_live_mismatch"
    mismatch_job.write_text(
        json.dumps(
            {
                "schema_version": BENCHMARK_JOB_SCHEMA,
                "action": "parity",
                "benchmark_id": "tau-bench-airline",
                "upstream_revision": "59a200c",
                "runtime_config": {"max_turns": 1, "timeout_seconds": 120},
                "upstream_runtime_config": {"max_turns": 30, "timeout_seconds": 120},
            }
        ),
        encoding="utf-8",
    )
    rc_mm = entrypoint_main(["--job", str(mismatch_job), "--output", str(mismatch_out)])
    assert rc_mm == 0
    mm_res = json.loads((mismatch_out / "result.json").read_text(encoding="utf-8"))
    assert mm_res["parity_report"]["is_matched"] is False
    assert mm_res["parity_report"]["mismatch"]["config_key"] == "max_turns"

    # Invalid benchmark -> writes failed result.json (including upstream_revision!) and exits 2
    bad_job = tmp_path / "job_bad.json"
    bad_out = tmp_path / "out_bad"
    bad_job.write_text(
        json.dumps(
            {
                "schema_version": BENCHMARK_JOB_SCHEMA,
                "action": "parity",
                "benchmark_id": "nonexistent-bench",
                "upstream_revision": "deadbee",
            }
        ),
        encoding="utf-8",
    )
    rc_bad = entrypoint_main(["--job", str(bad_job), "--output", str(bad_out)])
    assert rc_bad == 2
    bad_res = json.loads((bad_out / "result.json").read_text(encoding="utf-8"))
    assert bad_res["status"] == "failed"
    assert bad_res["upstream_revision"] == "deadbee"
    assert bad_res["failure"]["code"]
    assert bad_res["failure"]["message"]

    # Unexpected internal exception -> safe non-leaking message + upstream_revision preserved
    import fi.alk.bench.hosted_benchmark_entrypoint as ep_mod

    def _boom(_job: Any) -> dict[str, Any]:
        raise RuntimeError("sensitive_db_dsn=postgres://secret:pw@host/db")

    monkeypatch.setattr(ep_mod, "execute_parity_action", _boom)
    boom_out = tmp_path / "out_boom"
    rc_boom = entrypoint_main(["--job", str(bad_job), "--output", str(boom_out)])
    assert rc_boom == 2
    boom_res = json.loads((boom_out / "result.json").read_text(encoding="utf-8"))
    assert boom_res["status"] == "failed"
    assert boom_res["upstream_revision"] == "deadbee"
    assert boom_res["failure"]["code"] == "internal_error"
    assert (
        boom_res["failure"]["message"]
        == "Internal error during benchmark worker execution."
    )
    assert "secret" not in boom_res["failure"]["message"]


# --- Task 1: Seal Action CLI + Reproducibility + Drift Refusal -----------------------


def test_seal_action_reproducible_isolation_tools_and_drift_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = _build_synthetic_tau_airline_checkout(tmp_path / "tau_checkout")
    monkeypatch.setenv(ENV_TAU_BENCH_PATH, str(checkout))
    clear_upstream_domain_cache()

    parity_job = tmp_path / "parity.json"
    parity_out = tmp_path / "parity_out"
    parity_job.write_text(
        json.dumps(
            {
                "schema_version": BENCHMARK_JOB_SCHEMA,
                "action": "parity",
                "benchmark_id": "tau-bench-airline",
                "upstream_revision": "59a200c",
                "runtime_config": {"max_turns": 30, "timeout_seconds": 120},
                "upstream_runtime_config": {"max_turns": 30, "timeout_seconds": 120},
            }
        ),
        encoding="utf-8",
    )
    assert entrypoint_main(["--job", str(parity_job), "--output", str(parity_out)]) == 0
    parity_res = json.loads((parity_out / "result.json").read_text(encoding="utf-8"))
    source_digest = parity_res["source_digest"]

    seal_payload = {
        "metadata": {
            "benchmark_job": {
                "schema_version": BENCHMARK_JOB_SCHEMA,
                "action": "seal",
                "import_id": "imp-seal-1",
                "benchmark_id": "tau-bench-airline",
                "upstream_revision": "59a200c",
                "release_id": "tau-59a200c-airline-v1",
                "name": "Airline Official",
                "runtime_config": {"max_turns": 30, "timeout_seconds": 120},
                "upstream_runtime_config": {"max_turns": 30, "timeout_seconds": 120},
                "task_selection_mode": "all",
                "selected_task_ids": ["airline_test_0", "airline_test_1"],
                "repeats": 4,
                "is_subset": False,
                "subset_label": "",
                "test_only": True,
                "expected_source_digest": source_digest,
                "parity_summary": parity_res["parity_report"],
            }
        }
    }
    seal_job = tmp_path / "seal.json"
    seal_job.write_text(json.dumps(seal_payload), encoding="utf-8")

    out1 = tmp_path / "seal_out_1"
    out2 = tmp_path / "seal_out_2"
    assert entrypoint_main(["--job", str(seal_job), "--output", str(out1)]) == 0
    assert entrypoint_main(["--job", str(seal_job), "--output", str(out2)]) == 0

    # Reproducibility: identical tar.gz bytes across seals
    env_tar_1 = out1 / "environment_release.tar.gz"
    suite_tar_1 = out1 / "suite_release.tar.gz"
    assert env_tar_1.read_bytes() == (out2 / "environment_release.tar.gz").read_bytes()
    assert suite_tar_1.read_bytes() == (out2 / "suite_release.tar.gz").read_bytes()

    seal_res = json.loads((out1 / "result.json").read_text(encoding="utf-8"))
    assert seal_res["status"] == "completed"
    assert seal_res["action"] == "seal"
    assert seal_res["world_runtime"] == WORLD_RUNTIME_TAU_BENCH
    assert seal_res["source_mode"] == "upstream_checkout"
    assert seal_res["tasks_count"] == 2
    assert seal_res["test_only"] is True
    assert set(seal_res["task_docs"].keys()) == {"airline_test_0", "airline_test_1"}

    # Normalized OpenAI tools have top-level name, description, parameters
    assert len(seal_res["tools"]) == 2
    for tool in seal_res["tools"]:
        assert isinstance(tool["name"], str) and tool["name"]
        assert isinstance(tool["description"], str)
        assert isinstance(tool["parameters"], dict)
        assert tool.get("type") == "function"
        assert isinstance(tool.get("function"), dict)

    # Verify environment_release.tar.gz schema, digest, checksums, and ZERO leakage
    with tarfile.open(env_tar_1, mode="r:gz") as tf:
        env_names = set(tf.getnames())
        assert "release.json" in env_names
        assert "world/manifest_checksums.json" in env_names
        assert "tools.json" in env_names
        assert "policy.json" in env_names
        assert "grader.json" in env_names
        assert "benchmark.json" in env_names
        assert not any(n.startswith("verifier/") for n in env_names)
        assert not any(n.startswith("user_simulator/") for n in env_names)

        env_manifest = json.loads(tf.extractfile("release.json").read().decode("utf-8"))
        assert env_manifest["schema_version"] == ENVIRONMENT_RELEASE_SCHEMA
        assert env_manifest["digest"] == release_manifest_digest(env_manifest)
        assert env_manifest["digest"] == seal_res["environment_manifest"]["digest"]
        for rec in env_manifest["files"]:
            raw_member = tf.extractfile(rec["path"]).read()
            assert hashlib.sha256(raw_member).hexdigest() == rec["sha256"]
            assert len(raw_member) == rec["size"]

        sc0 = json.loads(
            tf.extractfile("scenarios/airline_test_0/scenario.json")
            .read()
            .decode("utf-8")
        )
        assert "instruction" not in sc0
        assert "gold_actions" not in sc0
        assert "expected_db_hash" not in sc0

        # P1-5: world_config.json seals the requested pinned upstream_revision
        world_cfg = json.loads(
            tf.extractfile("world/world_config.json").read().decode("utf-8")
        )
        assert world_cfg["upstream_revision"] == "59a200c"
        assert "source_upstream_revision" in world_cfg

    # Verify suite_release.tar.gz schema, digest, proofs, provision, and verifier ground truth
    with tarfile.open(suite_tar_1, mode="r:gz") as tf:
        suite_names = set(tf.getnames())
        assert "suite.json" in suite_names
        assert "provision.json" in suite_names
        assert "proofs.json" in suite_names
        assert "verifier/scenarios/airline_test_0.json" in suite_names
        assert "user_simulator/scenarios/airline_test_0.json" in suite_names

        suite_manifest = json.loads(tf.extractfile("suite.json").read().decode("utf-8"))
        assert suite_manifest["schema_version"] == SUITE_RELEASE_SCHEMA
        assert suite_manifest["digest"] == release_manifest_digest(suite_manifest)
        assert suite_manifest["environment"]["digest"] == env_manifest["digest"]
        for entry in suite_manifest["scenarios"]:
            assert {
                "key",
                "name",
                "path",
                "folder",
                "origin",
                "use_case",
                "split",
            } <= set(entry.keys())
            # P1-2: path points directly to scenarios/<slug>/scenario.json in suite archive
            assert entry["path"] == f"{entry['folder']}/scenario.json"
            assert entry["path"] in suite_names
            suite_sc = json.loads(tf.extractfile(entry["path"]).read().decode("utf-8"))
            # Agent-visible scenario.json NEVER contains user-simulator instruction or verifier ground truth
            assert "instruction" not in suite_sc
            assert isinstance(suite_sc.get("tests"), str) and suite_sc["tests"]
            assert "gold_actions" not in suite_sc
            assert "expected_outputs" not in suite_sc
            assert "expected_db_hash" not in suite_sc
            assert "env_assertions" not in suite_sc
            assert "nl_assertions" not in suite_sc
            # User-simulator brief holds the instruction exclusively under user_simulator/
            user_sim_sc = json.loads(
                tf.extractfile(f"user_simulator/scenarios/{suite_sc['slug']}.json")
                .read()
                .decode("utf-8")
            )
            assert (
                isinstance(user_sim_sc.get("instruction"), str)
                and user_sim_sc["instruction"]
            )

        proofs = json.loads(tf.extractfile("proofs.json").read().decode("utf-8"))
        assert proofs["parity_proof"]["engine"] == BENCHMARK_GRADER_PROOF_ENGINE
        assert proofs["parity_proof"]["parity_matched"] is True

        provision = json.loads(tf.extractfile("provision.json").read().decode("utf-8"))
        assert [p["scenario_key"] for p in provision["personas"]] == [
            e["key"] for e in suite_manifest["scenarios"]
        ]

    # Sealed archive boots cleanly in ALK's load_benchmark_world_runner with pinned upstream_revision
    runner = load_benchmark_world_runner(env_tar_1, load_verifier=False)
    try:
        assert runner.upstream_revision == "59a200c"
        obs = runner.reset("airline_test_0")
        assert obs["task_id"] == "airline_test_0"
    finally:
        runner.close()

    # P2-8: Refusal to seal without a verified matched parity_summary
    no_parity_payload = json.loads(json.dumps(seal_payload))
    no_parity_payload["metadata"]["benchmark_job"].pop("parity_summary", None)
    no_parity_job = tmp_path / "seal_no_parity.json"
    no_parity_out = tmp_path / "seal_no_parity_out"
    no_parity_job.write_text(json.dumps(no_parity_payload), encoding="utf-8")
    assert (
        entrypoint_main(["--job", str(no_parity_job), "--output", str(no_parity_out)])
        == 2
    )
    no_parity_res = json.loads(
        (no_parity_out / "result.json").read_text(encoding="utf-8")
    )
    assert no_parity_res["status"] == "failed"
    assert no_parity_res["upstream_revision"] == "59a200c"
    assert no_parity_res["failure"]["code"] == "parity_not_verified"

    unmatched_parity_payload = json.loads(json.dumps(seal_payload))
    unmatched_parity_payload["metadata"]["benchmark_job"]["parity_summary"][
        "is_matched"
    ] = False
    unmatched_job = tmp_path / "seal_unmatched.json"
    unmatched_out = tmp_path / "seal_unmatched_out"
    unmatched_job.write_text(json.dumps(unmatched_parity_payload), encoding="utf-8")
    assert (
        entrypoint_main(["--job", str(unmatched_job), "--output", str(unmatched_out)])
        == 2
    )
    unmatched_res = json.loads(
        (unmatched_out / "result.json").read_text(encoding="utf-8")
    )
    assert unmatched_res["failure"]["code"] == "parity_not_verified"

    # Drift refusal: wrong expected_source_digest -> exit 2 with upstream_source_changed
    drift_payload = json.loads(json.dumps(seal_payload))
    drift_payload["metadata"]["benchmark_job"]["expected_source_digest"] = "sha256:" + (
        "f" * 64
    )
    drift_job = tmp_path / "seal_drift.json"
    drift_out = tmp_path / "seal_drift_out"
    drift_job.write_text(json.dumps(drift_payload), encoding="utf-8")
    rc_drift = entrypoint_main(["--job", str(drift_job), "--output", str(drift_out)])
    assert rc_drift == 2
    drift_res = json.loads((drift_out / "result.json").read_text(encoding="utf-8"))
    assert drift_res["status"] == "failed"
    assert drift_res["upstream_revision"] == "59a200c"
    assert drift_res["failure"]["code"] == "upstream_source_changed"


# --- Task 2: Trusted E2B Controller Official Grading + Outbound Signing --------------


def test_dispatch_benchmark_world_trial_trusted_grading_and_outbound_signing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = _build_synthetic_tau_airline_checkout(tmp_path / "tau_checkout")
    monkeypatch.setenv(ENV_TAU_BENCH_PATH, str(checkout))
    clear_upstream_domain_cache()

    parity_job = tmp_path / "parity.json"
    parity_out = tmp_path / "parity_out"
    parity_job.write_text(
        json.dumps(
            {
                "schema_version": BENCHMARK_JOB_SCHEMA,
                "action": "parity",
                "benchmark_id": "tau-bench-airline",
                "upstream_revision": "59a200c",
                "runtime_config": {"max_turns": 30, "timeout_seconds": 120},
                "upstream_runtime_config": {"max_turns": 30, "timeout_seconds": 120},
            }
        ),
        encoding="utf-8",
    )
    assert entrypoint_main(["--job", str(parity_job), "--output", str(parity_out)]) == 0
    parity_res = json.loads((parity_out / "result.json").read_text(encoding="utf-8"))

    seal_job = tmp_path / "seal.json"
    seal_out = tmp_path / "sealed"
    seal_job.write_text(
        json.dumps(
            {
                "schema_version": BENCHMARK_JOB_SCHEMA,
                "action": "seal",
                "benchmark_id": "tau-bench-airline",
                "upstream_revision": "59a200c",
                "release_id": "tau-59a200c-airline-v1",
                "runtime_config": {"max_turns": 30, "timeout_seconds": 120},
                "selected_task_ids": ["airline_test_0"],
                "test_only": True,
                "expected_source_digest": parity_res["source_digest"],
                "parity_summary": parity_res["parity_report"],
            }
        ),
        encoding="utf-8",
    )
    assert entrypoint_main(["--job", str(seal_job), "--output", str(seal_out)]) == 0
    env_tar = seal_out / "environment_release.tar.gz"
    suite_tar = seal_out / "suite_release.tar.gz"

    # (a) Passing agent run with suite_path -> graded status="passed" + signed wire receipt
    def _passing_driver(
        facade: AgentWorldFacade, obs: dict[str, Any]
    ) -> dict[str, Any]:
        assert isinstance(facade, AgentWorldFacade)
        assert not hasattr(facade, "expected_ground_truth")
        assert not hasattr(facade, "reset")
        assert not hasattr(facade, "finalize")
        facade.call_tool("cancel_reservation", {"reservation_id": "RES001"})
        return {"agent_messages": ["Reservation RES001 has been cancelled."]}

    passed_trial = dispatch_benchmark_world_trial(
        env_tar,
        "airline_test_0",
        _passing_driver,
        suite_path=suite_tar,
        scenario_id="00000000-0000-0000-0000-000000000101",
    )
    receipt = passed_trial["receipt"]
    verdict = receipt.benchmark_verdict
    assert verdict is not None
    assert passed_trial["call_outcome"].benchmark_verdict == verdict
    assert receipt.status == "passed"
    assert receipt.failure is None
    assert verdict["grader_kind"] == "tau_bench_db_hash"
    assert verdict["passed"] is True
    assert verdict["errored"] is False
    assert verdict["grading_status"] == "graded"
    assert verdict["nl_assertions_ungraded"] is False
    assert verdict["db_hash_match"] is True
    assert verdict["outputs_matched"] is True
    assert verdict["upstream_revision"] == "59a200c"
    assert len(verdict["reason"]) <= 2000
    assert "final_db" not in receipt.benchmark_artifacts
    assert "env_assertion_checks" not in PLATFORM_BENCHMARK_ARTIFACT_KEYS
    assert "env_assertion_checks" not in receipt.benchmark_artifacts
    # P1-7: ZERO held-out ground truth keys/strings in benchmark_verdict["details"] or reason
    assert "output_checks" not in verdict["details"]
    assert "expected_outputs" not in verdict["details"]
    assert verdict["details"]["expected_output_count"] == 2
    assert verdict["details"]["matched_output_count"] == 2
    assert "RES001" not in json.dumps(verdict["details"])
    assert "RES001" not in verdict["reason"]

    payload = receipt.to_dict()
    assert payload["benchmark_verdict"]["passed"] is True

    # Outbound signing + secret redaction on benchmark_verdict
    verdict_with_secret = {
        **verdict,
        "reason": "matched token=super-secret-value-99999",
    }
    wire = build_result_receipt(
        job_id="00000000-0000-0000-0000-000000000100",
        attempt_id="00000000-0000-0000-0000-000000000102",
        attempt_number=1,
        scenario_key=receipt.scenario_key,
        scenario_id=receipt.scenario_id,
        scenario_attempt=1,
        world_index=0,
        status=ScenarioStatus(receipt.status),
        sub_goals=payload["sub_goals"],
        evaluations=[],
        call=payload["call"],
        failure=None,
        reason=receipt.reason,
        benchmark_artifacts=receipt.benchmark_artifacts,
        benchmark_verdict=verdict_with_secret,
        extra_secret_values=("super-secret-value-99999",),
    )
    assert wire["status"] == "passed"
    assert "benchmark_verdict" in wire
    assert "super-secret-value-99999" not in wire["benchmark_verdict"]["reason"]
    assert "***" in wire["benchmark_verdict"]["reason"]

    # (b) Failing agent run (missing expected outputs after matching DB) -> ZERO ground truth leak!
    def _missing_output_driver(
        facade: AgentWorldFacade, obs: dict[str, Any]
    ) -> dict[str, Any]:
        facade.call_tool("cancel_reservation", {"reservation_id": "RES001"})
        return {"agent_messages": ["All set!"]}

    missing_out_trial = dispatch_benchmark_world_trial(
        env_tar,
        "airline_test_0",
        _missing_output_driver,
        suite_path=suite_tar,
        scenario_id="00000000-0000-0000-0000-000000000105",
    )
    mo_verdict = missing_out_trial["receipt"].benchmark_verdict
    assert missing_out_trial["receipt"].status == "failed"
    assert mo_verdict["passed"] is False
    assert mo_verdict["db_hash_match"] is True
    assert mo_verdict["outputs_matched"] is False
    assert "RES001" not in mo_verdict["reason"]
    assert "cancelled" not in mo_verdict["reason"]
    assert "output_checks" not in mo_verdict["details"]
    assert "RES001" not in json.dumps(mo_verdict["details"])

    # (b2) Failing agent run (wrong DB) -> graded status="failed", failure=None
    def _failing_driver(
        facade: AgentWorldFacade, obs: dict[str, Any]
    ) -> dict[str, Any]:
        return {"agent_messages": ["Did nothing."]}

    failed_trial = dispatch_benchmark_world_trial(
        env_tar,
        "airline_test_0",
        _failing_driver,
        suite_path=suite_tar,
        scenario_id="00000000-0000-0000-0000-000000000103",
    )
    assert failed_trial["receipt"].status == "failed"
    assert failed_trial["receipt"].failure is None
    assert failed_trial["receipt"].benchmark_verdict["passed"] is False
    assert failed_trial["receipt"].benchmark_verdict["db_hash_match"] is False
    assert failed_trial["receipt"].benchmark_verdict["reason"] == "db hash mismatch"

    # (c) No verifier archive provided -> status="pending_grade" & benchmark_verdict omitted!
    isolated_dir = tmp_path / "env_isolated"
    isolated_dir.mkdir()
    isolated_env_tar = isolated_dir / "environment_release.tar.gz"
    shutil.copy2(env_tar, isolated_env_tar)

    pending_trial = dispatch_benchmark_world_trial(
        isolated_env_tar,
        "airline_test_0",
        _passing_driver,
        scenario_id="00000000-0000-0000-0000-000000000104",
    )
    pending_receipt = pending_trial["receipt"]
    assert pending_receipt.status == STATUS_PENDING_GRADE
    assert pending_receipt.benchmark_verdict is None
    assert "benchmark_verdict" not in pending_receipt.to_dict()

    pending_payload = pending_receipt.to_dict()
    pending_wire = build_result_receipt(
        job_id="00000000-0000-0000-0000-000000000100",
        attempt_id="00000000-0000-0000-0000-000000000102",
        attempt_number=1,
        scenario_key=pending_receipt.scenario_key,
        scenario_id=pending_receipt.scenario_id,
        scenario_attempt=1,
        world_index=0,
        status=ScenarioStatus(pending_receipt.status),
        sub_goals=pending_payload["sub_goals"],
        evaluations=[],
        call=pending_payload["call"],
        failure=None,
        reason=pending_receipt.reason,
        benchmark_artifacts=pending_receipt.benchmark_artifacts,
        benchmark_verdict=None,
    )
    assert "benchmark_verdict" not in pending_wire


def test_tau2_nl_assertions_honestly_ungraded_without_judge_and_graded_with_judge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ALK_ENABLE_LIVE_TAU2_NL_JUDGE", raising=False)
    env_tar, suite_tar, task_id = _build_synthetic_tau2_env_and_suite(
        tmp_path, include_nl_assertion=True
    )

    def _agent(facade: AgentWorldFacade, obs: dict[str, Any]) -> dict[str, Any]:
        facade.call_tool("fix_line", {})
        return {
            "agent_messages": ["Your line has been restored and roaming is active."]
        }

    def _user_sim(*, call_user_tool: Any, **_kwargs: Any) -> None:
        call_user_tool("enable_roaming", {})

    # (a) Without nl_judge -> NEVER claim passed=True; emit nl_assertions_ungraded=True & errored receipt!
    ungraded = dispatch_benchmark_world_trial(
        env_tar,
        task_id,
        _agent,
        suite_path=suite_tar,
        user_simulator_driver=_user_sim,
        scenario_id="00000000-0000-0000-0000-000000000201",
    )
    u_receipt = ungraded["receipt"]
    u_verdict = u_receipt.benchmark_verdict
    assert u_verdict is not None
    assert u_verdict["grader_kind"] == "tau2_dual_control"
    assert u_verdict["nl_assertions_ungraded"] is True
    assert u_verdict["grading_status"] == "ungraded"
    assert u_verdict["passed"] is False
    assert (
        u_verdict["reason"] == "nl_assertions_ungraded: pinned LLM judge not configured"
    )
    assert "judge_model_id" not in u_verdict
    assert "env_assertion_checks" not in u_receipt.benchmark_artifacts
    assert "missing_actions" not in u_verdict["details"]
    assert "failed_assertions" not in u_verdict["details"]
    assert "output_checks" not in u_verdict["details"]
    assert "Agent confirmed roaming" not in json.dumps(u_verdict)
    assert "Agent confirmed roaming" not in json.dumps(u_receipt.benchmark_artifacts)
    assert u_receipt.status == "errored"
    assert u_receipt.failure is not None
    assert u_receipt.failure.domain == "grading"
    assert u_receipt.failure.code == "benchmark_ungraded"

    u_payload = u_receipt.to_dict()
    u_wire = build_result_receipt(
        job_id="00000000-0000-0000-0000-000000000200",
        attempt_id="00000000-0000-0000-0000-000000000202",
        attempt_number=1,
        scenario_key=u_receipt.scenario_key,
        scenario_id=u_receipt.scenario_id,
        scenario_attempt=1,
        world_index=0,
        status=ScenarioStatus(u_receipt.status),
        sub_goals=u_payload["sub_goals"],
        evaluations=[],
        call=u_payload["call"],
        failure=u_payload["failure"],
        reason=u_receipt.reason,
        benchmark_artifacts=u_receipt.benchmark_artifacts,
        benchmark_verdict=u_receipt.benchmark_verdict,
    )
    assert u_wire["status"] == "errored"
    assert u_wire["benchmark_verdict"]["nl_assertions_ungraded"] is True

    # (b) With anonymous nl_judge (NO model_id / judge_model_id attr) -> graded status="passed"
    # and does NOT fabricate default judge_model_id / judge_prompt_digest (P3)!
    def _anon_judge(
        nl_assertions: list[str], outputs: list[str], **_kwargs: Any
    ) -> dict[str, bool]:
        return {a: True for a in nl_assertions}

    anon_graded = dispatch_benchmark_world_trial(
        env_tar,
        task_id,
        _agent,
        suite_path=suite_tar,
        user_simulator_driver=_user_sim,
        nl_judge=_anon_judge,
        scenario_id="00000000-0000-0000-0000-000000000205",
    )
    anon_v = anon_graded["receipt"].benchmark_verdict
    assert anon_v is not None
    assert anon_v["passed"] is True
    assert "judge_model_id" not in anon_v
    assert "judge_prompt_digest" not in anon_v

    # (b2) With nl_judge carrying explicit judge_model_id + judge_prompt_digest -> preserved on verdict
    def _judge(
        nl_assertions: list[str], outputs: list[str], **_kwargs: Any
    ) -> dict[str, bool]:
        return {a: True for a in nl_assertions}

    _judge.judge_model_id = "gpt-4.1-2025-04-14"  # type: ignore[attr-defined]
    _judge.judge_prompt_digest = "sha256:" + ("a" * 64)  # type: ignore[attr-defined]

    graded = dispatch_benchmark_world_trial(
        env_tar,
        task_id,
        _agent,
        suite_path=suite_tar,
        user_simulator_driver=_user_sim,
        nl_judge=_judge,
        scenario_id="00000000-0000-0000-0000-000000000203",
    )
    g_receipt = graded["receipt"]
    g_verdict = g_receipt.benchmark_verdict
    assert g_verdict is not None
    assert g_verdict["nl_assertions_ungraded"] is False
    assert g_verdict["grading_status"] == "graded"
    assert g_verdict["passed"] is True
    assert g_verdict["nl_assertions_matched"] is True
    assert g_verdict["judge_model_id"] == "gpt-4.1-2025-04-14"
    assert g_verdict["judge_prompt_digest"] == "sha256:" + ("a" * 64)
    assert "Agent confirmed roaming" not in json.dumps(g_verdict)
    assert "Agent confirmed roaming" not in json.dumps(g_receipt.benchmark_artifacts)
    assert g_receipt.status == "passed"
    assert g_receipt.failure is None

    # (c) Grading exception fallback: reason <= 2000 chars and max_turns never 0
    assert len(_cap_verdict_reason("x" * 5000)) == 2000

    def _crashing_judge(
        nl_assertions: list[str], outputs: list[str], **_kwargs: Any
    ) -> dict[str, bool]:
        raise RuntimeError("secret-nl-judge-error-" + ("z" * 3000))

    err_graded = dispatch_benchmark_world_trial(
        env_tar,
        task_id,
        _agent,
        suite_path=suite_tar,
        user_simulator_driver=_user_sim,
        nl_judge=_crashing_judge,
        max_turns=0,
        scenario_id="00000000-0000-0000-0000-000000000204",
    )
    err_v = err_graded["receipt"].benchmark_verdict
    assert err_v is not None
    # P2-R1: grading-domain fault emits errored=False, grading_status="ungraded"
    assert err_v["passed"] is False
    assert err_v["errored"] is False
    assert err_v["grading_status"] == "ungraded"
    assert err_v["max_turns"] is None or err_v["max_turns"] >= 1
    assert len(err_v["reason"]) <= 2000
    assert "secret-nl-judge-error" not in err_v["reason"]
    assert err_graded["receipt"].status == "errored"
    assert err_graded["receipt"].failure is not None
    assert err_graded["receipt"].failure.domain == "grading"
    assert err_graded["receipt"].failure.code == "benchmark_grading_error"


# --- Round 2 NEW-1: Seal -> compose_bundle -> Trusted Official Verdict End-to-End ----


def test_seal_to_compose_bundle_to_trusted_verdict_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fi.alk.bench.hosted_benchmark_entrypoint import (
        execute_parity_action,
        execute_seal_action,
    )
    from fi.alk.bench.tau_world_sealing import unpack_executable_benchmark_release
    from fi.alk.harness.benchmark_world_dispatch import is_benchmark_world_release
    from fi.alk.harness.bundle_v2 import RuntimeKindV2, load_bundle_v2
    from fi.alk.harness.hosted_agent import AgentSpec
    from fi.alk.harness.job import HarnessJob
    from fi.alk.harness.releases import (
        RELEASES_SUITE,
        AgentBindingV1,
        ReleaseError,
        RunManifestV1,
        compose_bundle,
        environment_directory,
        list_files,
        object_digest,
    )

    checkout = _build_synthetic_tau_airline_checkout(tmp_path / "tau_checkout")
    monkeypatch.setenv(ENV_TAU_BENCH_PATH, str(checkout))
    clear_upstream_domain_cache()

    # 1. Parity + seal via hosted_benchmark_entrypoint
    parity_res = execute_parity_action(
        {
            "schema_version": BENCHMARK_JOB_SCHEMA,
            "action": "parity",
            "benchmark_id": "tau-bench-airline",
            "upstream_revision": "59a200c",
            "runtime_config": {"max_turns": 30, "timeout_seconds": 120},
            "upstream_runtime_config": {"max_turns": 30, "timeout_seconds": 120},
        }
    )
    assert parity_res["parity_report"]["is_matched"] is True

    seal_dir = tmp_path / "sealed_out"
    seal_res = execute_seal_action(
        {
            "schema_version": BENCHMARK_JOB_SCHEMA,
            "action": "seal",
            "benchmark_id": "tau-bench-airline",
            "upstream_revision": "59a200c",
            "release_id": "tau-59a200c-airline-v1",
            "runtime_config": {"max_turns": 30, "timeout_seconds": 120},
            "selected_task_ids": ["airline_test_0"],
            "test_only": True,
            "expected_source_digest": parity_res["source_digest"],
            "parity_summary": parity_res["parity_report"],
        },
        seal_dir,
    )
    env_digest = seal_res["environment_manifest"]["digest"]
    suite_digest = seal_res["suite_manifest"]["digest"]

    # 2. Unpack both sealed archives into HostedHarnessGateway releases_root layout
    releases_root = tmp_path / "releases"
    env_dir = environment_directory(releases_root, env_digest)
    suite_dir = releases_root / RELEASES_SUITE
    unpack_executable_benchmark_release(
        seal_dir / "environment_release.tar.gz", env_dir
    )
    unpack_executable_benchmark_release(seal_dir / "suite_release.tar.gz", suite_dir)

    # 3. Build valid hosted_agent canonical binding.json, run_manifest.json, and job.json
    agent_config = {"name": "airline-agent", "instructions": "Follow airline policy."}
    agent_spec = AgentSpec.from_config(agent_config)
    agent_ref = {
        "agent_definition_id": "def-1",
        "agent_version_id": "ver-1",
        "configuration_digest": "sha256:" + ("a" * 64),
        "connector": "hosted_agent",
        "agent_config_digest": "sha256:" + ("b" * 64),
        "provider_target_id": "airline-agent",
        "provider_digest": agent_spec.digest(),
    }
    binding_model = AgentBindingV1.model_validate(
        {
            "schema_version": "futureagi.agent-binding.v1",
            "digest": "sha256:" + ("0" * 64),
            "agent": agent_ref,
            "environment": {"digest": env_digest},
            "mode": "canonical",
        }
    )
    binding_model = binding_model.model_copy(
        update={"digest": object_digest(binding_model)}
    )
    binding_path = tmp_path / "binding.json"
    binding_path.write_text(
        json.dumps(binding_model.model_dump(mode="json")), encoding="utf-8"
    )

    manifest_model = RunManifestV1.model_validate(
        {
            "schema_version": "futureagi.run-manifest.v1",
            "digest": "sha256:" + ("0" * 64),
            "environment": [{"digest": env_digest, "name": "tau_airline"}],
            "suite": {"digest": suite_digest},
            "binding": {"digest": binding_model.digest},
            "binding_proof": None,
            "agent": agent_ref,
            "selection": {"scenario_keys": ["airline_test_0"], "trials": 1},
            "simulator": {"llm": {"provider": "openai", "model": "gpt-4.1-mini"}},
            "scorer": {"alk_version": "test"},
            "runtime": {
                "provider": "e2b",
                "image_name": "alk",
                "image_digest": "sha256:" + ("1" * 64),
            },
        }
    )
    manifest_model = manifest_model.model_copy(
        update={"digest": object_digest(manifest_model)}
    )
    manifest_path = tmp_path / "run_manifest.json"
    manifest_path.write_text(
        json.dumps(manifest_model.model_dump(mode="json")), encoding="utf-8"
    )

    job_model = HarnessJob.model_validate(
        {
            "job_id": "00000000-0000-0000-0000-000000000301",
            "run_id": "00000000-0000-0000-0000-000000000302",
            "execution": "hosted",
            "source": {"kind": "provider"},
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {"connector": "hosted_agent", "config": agent_config},
        }
    )
    job_path = tmp_path / "job.json"
    job_path.write_text(json.dumps(job_model.model_dump(mode="json")), encoding="utf-8")

    # 4. Run compose_bundle(...) -> composed_bundle/
    composed_bundle = tmp_path / "composed_bundle"
    composed = compose_bundle(
        releases_root,
        binding_path=binding_path,
        manifest_path=manifest_path,
        job_path=job_path,
        output=composed_bundle,
    )
    assert composed.runtime.kind is RuntimeKindV2.EXTERNAL
    assert composed.metadata["public_benchmark"] is True
    assert composed.metadata["world_runtime"] == WORLD_RUNTIME_TAU_BENCH
    assert is_benchmark_world_release(composed_bundle) is True

    # load_bundle_v2 succeeds cleanly on the composed benchmark bundle
    loaded = load_bundle_v2(composed_bundle)
    assert loaded.digest == composed.digest

    # 5. Execute benchmark trial from composed_bundle -> trusted official verdict, ZERO leakage
    def _gold_driver(facade: AgentWorldFacade, obs: dict[str, Any]) -> dict[str, Any]:
        assert isinstance(facade, AgentWorldFacade)
        facade.call_tool("cancel_reservation", {"reservation_id": "RES001"})
        return {"agent_messages": ["Reservation RES001 is cancelled."]}

    trial = dispatch_benchmark_world_trial(
        composed_bundle,
        "airline_test_0",
        _gold_driver,
        suite_path=composed_bundle,
        scenario_id="00000000-0000-0000-0000-000000000303",
    )
    receipt = trial["receipt"]
    verdict = receipt.benchmark_verdict
    assert verdict is not None
    assert receipt.status == "passed"
    assert receipt.failure is None
    assert verdict["passed"] is True
    assert verdict["grader_kind"] == "tau_bench_db_hash"
    assert verdict["upstream_revision"] == "59a200c"
    assert "output_checks" not in verdict["details"]
    assert "RES001" not in json.dumps(verdict["details"])
    assert "RES001" not in verdict["reason"]

    # 6. Tampered suite with parity_matched=False is refused by compose_bundle (fail-closed)
    bad_releases = tmp_path / "bad_releases"
    shutil.copytree(releases_root, bad_releases)
    bad_suite_dir = bad_releases / RELEASES_SUITE
    proofs_path = bad_suite_dir / "proofs.json"
    bad_proofs = json.loads(proofs_path.read_text(encoding="utf-8"))
    bad_proofs["parity_proof"]["parity_matched"] = False
    proofs_path.write_text(json.dumps(bad_proofs), encoding="utf-8")

    # Re-sign suite.json + run_manifest.json so integrity passes and parity proof gate rejects it
    bad_suite_json_path = bad_suite_dir / "suite.json"
    bad_suite_raw = json.loads(bad_suite_json_path.read_text(encoding="utf-8"))
    bad_suite_raw["files"] = [
        rec.model_dump(mode="json") for rec in list_files(bad_suite_dir, "suite.json")
    ]
    bad_suite_raw["digest"] = release_manifest_digest(bad_suite_raw)
    bad_suite_json_path.write_text(json.dumps(bad_suite_raw), encoding="utf-8")

    bad_manifest = manifest_model.model_copy(
        update={"suite": {"digest": bad_suite_raw["digest"]}}
    )
    bad_manifest = RunManifestV1.model_validate(bad_manifest.model_dump(mode="json"))
    bad_manifest = bad_manifest.model_copy(
        update={"digest": object_digest(bad_manifest)}
    )
    bad_manifest_path = tmp_path / "bad_manifest.json"
    bad_manifest_path.write_text(
        json.dumps(bad_manifest.model_dump(mode="json")), encoding="utf-8"
    )

    with pytest.raises(ReleaseError) as exc_info:
        compose_bundle(
            bad_releases,
            binding_path=binding_path,
            manifest_path=bad_manifest_path,
            job_path=job_path,
            output=tmp_path / "should_not_exist",
        )
    assert exc_info.value.code == "suite_runtime_unproved"


# --- Ship-Prep P2-R1 & P2-4 Tests ----------------------------------------------------


def test_p2_r1_agent_failure_vs_environment_boot_failure_semantics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fi.alk.bench.hosted_benchmark_entrypoint import (
        execute_parity_action,
        execute_seal_action,
    )

    checkout = _build_synthetic_tau_airline_checkout(tmp_path / "tau_checkout")
    monkeypatch.setenv(ENV_TAU_BENCH_PATH, str(checkout))
    clear_upstream_domain_cache()

    parity_res = execute_parity_action(
        {
            "schema_version": BENCHMARK_JOB_SCHEMA,
            "action": "parity",
            "benchmark_id": "tau-bench-airline",
            "upstream_revision": "59a200c",
            "runtime_config": {"max_turns": 30, "timeout_seconds": 120},
            "upstream_runtime_config": {"max_turns": 30, "timeout_seconds": 120},
        }
    )
    seal_dir = tmp_path / "sealed"
    execute_seal_action(
        {
            "schema_version": BENCHMARK_JOB_SCHEMA,
            "action": "seal",
            "benchmark_id": "tau-bench-airline",
            "upstream_revision": "59a200c",
            "release_id": "tau-59a200c-airline-v1",
            "runtime_config": {"max_turns": 30, "timeout_seconds": 120},
            "selected_task_ids": ["airline_test_0"],
            "test_only": True,
            "expected_source_digest": parity_res["source_digest"],
            "parity_summary": parity_res["parity_report"],
        },
        seal_dir,
    )

    # (a) Agent-domain fault (driver raises exception) -> benchmark_verdict errored=True, passed=False
    def _crashing_agent(facade: AgentWorldFacade, obs: dict[str, Any]) -> None:
        raise RuntimeError("agent exploded with secret=xyz123")

    agent_err = dispatch_benchmark_world_trial(
        seal_dir / "environment_release.tar.gz",
        "airline_test_0",
        _crashing_agent,
        suite_path=seal_dir / "suite_release.tar.gz",
        scenario_id="00000000-0000-0000-0000-000000000401",
    )
    a_receipt = agent_err["receipt"]
    a_verdict = a_receipt.benchmark_verdict
    assert a_verdict is not None
    assert a_verdict["passed"] is False
    assert a_verdict["errored"] is True
    assert a_verdict["grading_status"] == "graded"
    assert a_verdict["grader_kind"] == "tau_bench_db_hash"
    assert "xyz123" not in a_verdict["reason"]
    assert a_receipt.benchmark_artifacts["errored"] is True
    assert a_receipt.status == "errored"
    assert a_receipt.failure is not None
    assert a_receipt.failure.domain == "agent"
    assert a_receipt.failure.code == "target_agent_failed"

    # (b) Environment / world-boot fault -> accurate artifacts errored=True, NO verdict (Platform tracks as ungraded)
    boot_err = dispatch_benchmark_world_trial(
        tmp_path / "missing_env.tar.gz",
        "airline_test_0",
        lambda facade, obs: None,
        scenario_id="00000000-0000-0000-0000-000000000402",
    )
    b_receipt = boot_err["receipt"]
    assert b_receipt.benchmark_verdict is None
    assert b_receipt.benchmark_artifacts["errored"] is True
    assert b_receipt.status == "errored"
    assert b_receipt.failure is not None
    assert b_receipt.failure.domain == "environment"

    # (c) User simulator crash (P2-A) -> environment-domain fault, NEVER an agent-failure verdict!
    def _crashing_user_sim(**_kwargs: Any) -> None:
        raise RuntimeError("simulator gateway 504 timeout")

    sim_err = dispatch_benchmark_world_trial(
        seal_dir / "environment_release.tar.gz",
        "airline_test_0",
        lambda facade, obs: {"agent_messages": ["Completed request."]},
        suite_path=seal_dir / "suite_release.tar.gz",
        user_simulator_driver=_crashing_user_sim,
        scenario_id="00000000-0000-0000-0000-000000000403",
    )
    s_receipt = sim_err["receipt"]
    assert s_receipt.benchmark_verdict is None
    assert s_receipt.benchmark_artifacts["errored"] is True
    assert s_receipt.status == "errored"
    assert s_receipt.failure is not None
    assert s_receipt.failure.domain == "environment"
    assert s_receipt.failure.code == "user_simulator_failed"


def test_p2_4_seal_refuses_verification_mode_mismatch_and_supports_commit_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io

    import fi.alk.bench.upstream_tau as upstream_tau_mod

    checkout = _build_synthetic_tau_airline_checkout(tmp_path / "tau_checkout")
    monkeypatch.setenv(ENV_TAU_BENCH_PATH, str(checkout))
    clear_upstream_domain_cache()

    # (a) Parity claimed pinned_reference_trajectory_replay, but seal resolved live -> verification_mode_mismatch!
    seal_job = tmp_path / "seal_mismatch.json"
    seal_out = tmp_path / "seal_mismatch_out"
    seal_job.write_text(
        json.dumps(
            {
                "schema_version": BENCHMARK_JOB_SCHEMA,
                "action": "seal",
                "benchmark_id": "tau-bench-airline",
                "upstream_revision": "59a200c",
                "release_id": "tau-59a200c-airline-v1",
                "parity_summary": {
                    "is_matched": True,
                    "known_failure_matched": True,
                    "matched": 5,
                    "total": 5,
                    "known_failures": 1,
                    "known_failure_task": "airline_test_0__known_failure",
                    "verification_mode": VERIFICATION_MODE_PINNED_TRAJECTORY_REPLAY,
                    "fixture_digest": "sha256:" + ("a" * 64),
                },
            }
        ),
        encoding="utf-8",
    )
    rc = entrypoint_main(["--job", str(seal_job), "--output", str(seal_out)])
    assert rc == 2
    res = json.loads((seal_out / "result.json").read_text(encoding="utf-8"))
    assert res["status"] == "failed"
    assert res["failure"]["code"] == "verification_mode_mismatch"

    # (a2) Empty verification_mode on seal MUST be refused (verification_mode_missing)
    seal_empty_mode = tmp_path / "seal_empty_mode.json"
    seal_empty_out = tmp_path / "seal_empty_out"
    seal_empty_mode.write_text(
        json.dumps(
            {
                "schema_version": BENCHMARK_JOB_SCHEMA,
                "action": "seal",
                "benchmark_id": "tau-bench-airline",
                "upstream_revision": "59a200c",
                "release_id": "tau-59a200c-airline-v1",
                "parity_summary": {
                    "is_matched": True,
                    "known_failure_matched": True,
                    "matched": 5,
                    "total": 5,
                    "known_failures": 1,
                    "known_failure_task": "airline_test_0__known_failure",
                    "verification_mode": "",
                    "fixture_digest": "sha256:" + ("a" * 64),
                },
            }
        ),
        encoding="utf-8",
    )
    rc_empty = entrypoint_main(
        ["--job", str(seal_empty_mode), "--output", str(seal_empty_out)]
    )
    assert rc_empty == 2
    res_empty = json.loads((seal_empty_out / "result.json").read_text(encoding="utf-8"))
    assert res_empty["status"] == "failed"
    assert res_empty["failure"]["code"] == "verification_mode_missing"

    monkeypatch.delenv(ENV_TAU_BENCH_PATH, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "empty_home"))
    clear_upstream_domain_cache()

    # (b) Allowlisted official sierra-research/tau-bench 40-hex commit archive without expected_sha256
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        raw = b"# Airline Wiki\n"
        info = tarfile.TarInfo(
            "tau-bench-59a200c123456789012345678901234567890abc/tau_bench/envs/airline/wiki.md"
        )
        info.size = len(raw)
        tf.addfile(info, io.BytesIO(raw))
    archive_bytes = buf.getvalue()
    actual_sha = hashlib.sha256(archive_bytes).hexdigest()

    monkeypatch.setattr(
        upstream_tau_mod,
        "_open_pinned_https_url",
        lambda url, timeout=30: io.BytesIO(archive_bytes),
    )
    codeload_url = (
        "https://codeload.github.com/sierra-research/tau-bench/tar.gz/"
        "59a200c123456789012345678901234567890abc"
    )
    resolved = upstream_tau_mod.resolve_upstream_tau_source(
        "tau-bench-airline",
        pinned_archive_url=codeload_url,
        expected_sha256=None,
        cache_dir=tmp_path / "commit_cache",
    )
    assert resolved is not None
    assert resolved.source_mode == "pinned_archive"
    assert resolved.source_digest == f"sha256:{actual_sha}"
    assert resolved.upstream_revision == "59a200c123456789012345678901234567890abc"


def test_call_aborted_infrastructure_fault_is_ungraded_and_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocker #4 probe: CallAborted('usage_check_failed: ...') is ungraded infrastructure, not agent."""
    from fi.alk.bench.hosted_benchmark_entrypoint import execute_seal_action
    from fi.alk.harness.benchmark_world_dispatch import dispatch_benchmark_world_trial
    from fi.alk.harness.hosted_scheduler import CallAborted

    checkout = _build_synthetic_tau_airline_checkout(tmp_path / "tau_checkout")
    monkeypatch.setenv(ENV_TAU_BENCH_PATH, str(checkout))
    clear_upstream_domain_cache()

    seal_out = tmp_path / "seal_out"
    seal_res = execute_seal_action(
        {
            "schema_version": BENCHMARK_JOB_SCHEMA,
            "action": "seal",
            "benchmark_id": "tau-bench-airline",
            "upstream_revision": "59a200c",
            "release_id": "tau-59a200c-airline-v1",
            "parity_summary": {
                "is_matched": True,
                "known_failure_matched": True,
                "matched": 5,
                "total": 5,
                "known_failures": 1,
                "known_failure_task": "airline_test_0__known_failure",
                "verification_mode": VERIFICATION_MODE_LIVE_WORLD_REPLAY,
                "fixture_digest": "sha256:" + ("a" * 64),
            },
        },
        seal_out,
    )
    env_tar = seal_out / seal_res["environment_archive"]
    suite_tar = seal_out / seal_res["suite_archive"]
    task_id = seal_res["selected_task_ids"][0]

    def _usage_abort_driver(*_args: Any, **_kwargs: Any) -> Any:
        raise CallAborted("usage_check_failed: upstream billing gateway 503")

    res = dispatch_benchmark_world_trial(
        env_tar,
        task_id,
        _usage_abort_driver,
        suite_archive=suite_tar,
        expose_http_tool_door=False,
    )
    receipt = res["receipt"]
    verdict = res["benchmark_verdict"]
    assert res["retryable"] is True
    assert receipt.status == "errored"
    assert receipt.failure is not None
    assert receipt.failure.domain != "agent"
    assert receipt.failure.code == "call_failed"
    assert verdict is not None
    assert verdict["grading_status"] == "ungraded"
    assert verdict["errored"] is False


def test_compose_benchmark_bundle_refuses_code_agent_without_per_user_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocker #2 probe: code_agent bindings are refused on public benchmarks without per-user isolation."""
    from fi.alk.bench.hosted_benchmark_entrypoint import execute_seal_action
    from fi.alk.harness.adaptation.declared import declared_digest
    from fi.alk.harness.job import HarnessJob
    from fi.alk.harness.releases import (
        RELEASES_SUITE,
        AgentBindingV1,
        ReleaseError,
        RunManifestV1,
        compose_bundle,
        environment_directory,
        object_digest,
    )

    monkeypatch.delenv("ALK_PROCESS_ISOLATION", raising=False)
    checkout = _build_synthetic_tau_airline_checkout(tmp_path / "tau_checkout")
    monkeypatch.setenv(ENV_TAU_BENCH_PATH, str(checkout))
    clear_upstream_domain_cache()

    seal_out = tmp_path / "seal_out"
    seal_res = execute_seal_action(
        {
            "schema_version": BENCHMARK_JOB_SCHEMA,
            "action": "seal",
            "benchmark_id": "tau-bench-airline",
            "upstream_revision": "59a200c",
            "release_id": "tau-59a200c-airline-v1",
            "parity_summary": {
                "is_matched": True,
                "known_failure_matched": True,
                "matched": 5,
                "total": 5,
                "known_failures": 1,
                "known_failure_task": "airline_test_0__known_failure",
                "verification_mode": VERIFICATION_MODE_LIVE_WORLD_REPLAY,
                "fixture_digest": "sha256:" + ("a" * 64),
            },
        },
        seal_out,
    )
    env_tar = seal_out / seal_res["environment_archive"]
    suite_tar = seal_out / seal_res["suite_archive"]
    task_id = seal_res["selected_task_ids"][0]

    env_digest = seal_res["environment_manifest"]["digest"]
    suite_digest = seal_res["suite_manifest"]["digest"]

    releases_root = tmp_path / "releases"
    env_dir = environment_directory(releases_root, env_digest)
    suite_dir = releases_root / RELEASES_SUITE
    env_dir.mkdir(parents=True)
    suite_dir.mkdir(parents=True)
    with tarfile.open(env_tar, mode="r:gz") as tf:
        tf.extractall(env_dir, filter="data")
    with tarfile.open(suite_tar, mode="r:gz") as tf:
        tf.extractall(suite_dir, filter="data")

    agent_cfg = {
        "name": "code-airline-agent",
        "tools": [
            {
                "name": "get_reservation_details",
                "parameters": {"type": "object", "properties": {}},
            }
        ],
    }
    agent_ref = {
        "agent_definition_id": "def-1",
        "agent_version_id": "ver-1",
        "configuration_digest": "sha256:" + ("a" * 64),
        "connector": "mcp_client",
        "agent_config_digest": "sha256:" + ("b" * 64),
        "provider_target_id": "code-airline-agent",
        "provider_digest": declared_digest(agent_cfg),
    }
    binding_model = AgentBindingV1.model_validate(
        {
            "schema_version": "futureagi.agent-binding.v1",
            "digest": "sha256:" + ("0" * 64),
            "agent": agent_ref,
            "environment": {"digest": env_digest},
            "mode": "canonical",
        }
    )
    binding_model = binding_model.model_copy(
        update={"digest": object_digest(binding_model)}
    )
    manifest_model = RunManifestV1.model_validate(
        {
            "schema_version": "futureagi.run-manifest.v1",
            "digest": "sha256:" + ("0" * 64),
            "environment": [{"digest": env_digest, "name": "tau_airline"}],
            "suite": {"digest": suite_digest},
            "binding": {"digest": binding_model.digest},
            "binding_proof": None,
            "agent": agent_ref,
            "selection": {"scenario_keys": [task_id], "trials": 1},
            "simulator": {"llm": {"provider": "openai", "model": "gpt-4.1-mini"}},
            "scorer": {"alk_version": "test"},
            "runtime": {
                "provider": "e2b",
                "image_name": "alk",
                "image_digest": "sha256:" + ("1" * 64),
            },
        }
    )
    manifest_model = manifest_model.model_copy(
        update={"digest": object_digest(manifest_model)}
    )
    binding_path = tmp_path / "binding.json"
    binding_path.write_text(
        json.dumps(binding_model.model_dump(mode="json")), encoding="utf-8"
    )
    manifest_path = tmp_path / "run_manifest.json"
    manifest_path.write_text(
        json.dumps(manifest_model.model_dump(mode="json")), encoding="utf-8"
    )
    job_model = HarnessJob.model_validate(
        {
            "job_id": "00000000-0000-0000-0000-000000000401",
            "run_id": "00000000-0000-0000-0000-000000000402",
            "execution": "hosted",
            "source": {"kind": "provider"},
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {"connector": "mcp_client", "config": agent_cfg},
            "metadata": {
                "code_agent": {
                    "runtime": {
                        "language": "python",
                        "command": ["python", "agent.py"],
                    }
                }
            },
        }
    )
    job_path = tmp_path / "job.json"
    job_path.write_text(json.dumps(job_model.model_dump(mode="json")), encoding="utf-8")
    src_dir = tmp_path / "agent_src"
    src_dir.mkdir()

    with pytest.raises(ReleaseError, match="code-agent bindings are refused"):
        compose_bundle(
            releases_root,
            binding_path=binding_path,
            manifest_path=manifest_path,
            job_path=job_path,
            output=tmp_path / "composed_out",
            source=src_dir,
        )


def test_hosted_agent_call_runner_runs_composed_benchmark_trial_to_graded_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real HostedAgentCallRunner + McpAgent over HTTP MCP against TauWorldToolServer produces a graded verdict."""
    from types import SimpleNamespace

    from fi.alk.bench.hosted_benchmark_entrypoint import (
        execute_parity_action,
        execute_seal_action,
    )
    from fi.alk.harness import hosted_agent
    from fi.alk.harness.benchmark_world_dispatch import (
        build_hosted_benchmark_agent_driver,
        dispatch_benchmark_world_trial,
    )
    from fi.alk.harness.call_runner import CallRunnerContext
    from fi.alk.harness.hosted_agent import AgentSpec, HostedAgentCallRunner
    from fi.alk.harness.job import HarnessJob
    from fi.alk.harness.releases import (
        AgentBindingV1,
        RunManifestV1,
        compose_bundle,
        object_digest,
    )
    from fi.alk.harness.run.conversation import Exchange, Transcript

    checkout = _build_synthetic_tau_airline_checkout(tmp_path / "tau_checkout")
    monkeypatch.setenv(ENV_TAU_BENCH_PATH, str(checkout))
    clear_upstream_domain_cache()

    parity_res = execute_parity_action(
        {
            "schema_version": BENCHMARK_JOB_SCHEMA,
            "action": "parity",
            "benchmark_id": "tau-bench-airline",
            "upstream_revision": "59a200c",
            "runtime_config": {"max_turns": 30},
        }
    )
    assert parity_res["parity_report"]["is_matched"] is True

    seal_out = tmp_path / "seal_out"
    task_id = "airline_test_0"
    seal_res = execute_seal_action(
        {
            "schema_version": BENCHMARK_JOB_SCHEMA,
            "action": "seal",
            "benchmark_id": "tau-bench-airline",
            "upstream_revision": "59a200c",
            "release_id": "tau-airline-hosted-test",
            "selected_task_ids": [task_id],
            "repeats": 1,
            "runtime_config": {"max_turns": 30},
            "parity_summary": parity_res["parity_report"],
            "expected_source_digest": parity_res["source_digest"],
        },
        seal_out,
    )
    env_digest = seal_res["environment_manifest"]["digest"]
    suite_digest = seal_res["suite_manifest"]["digest"]

    from fi.alk.harness.releases import RELEASES_SUITE, environment_directory

    releases_root = tmp_path / "releases"
    env_dir = environment_directory(releases_root, env_digest)
    suite_dir = releases_root / RELEASES_SUITE
    env_dir.mkdir(parents=True)
    suite_dir.mkdir(parents=True)
    with tarfile.open(seal_out / seal_res["environment_archive"], "r:gz") as tf:
        tf.extractall(env_dir, filter="data")
    with tarfile.open(seal_out / seal_res["suite_archive"], "r:gz") as tf:
        tf.extractall(suite_dir, filter="data")

    agent_cfg = {
        "name": "hosted-airline-agent",
        "instructions": "Cancel customer airline reservations when requested.",
        "model": "vertex_ai/gemini-3.7-flash",
    }
    agent_spec = AgentSpec.from_config(agent_cfg)
    agent_ref = {
        "agent_definition_id": "def-hosted-1",
        "agent_version_id": "ver-hosted-1",
        "configuration_digest": "sha256:" + ("a" * 64),
        "connector": "hosted_agent",
        "agent_config_digest": "sha256:" + ("b" * 64),
        "provider_target_id": "hosted-airline-agent",
        "provider_digest": agent_spec.digest(),
    }
    binding_model = AgentBindingV1.model_validate(
        {
            "schema_version": "futureagi.agent-binding.v1",
            "digest": "sha256:" + ("0" * 64),
            "agent": agent_ref,
            "environment": {"digest": env_digest},
            "mode": "canonical",
        }
    )
    binding_model = binding_model.model_copy(
        update={"digest": object_digest(binding_model)}
    )
    manifest_model = RunManifestV1.model_validate(
        {
            "schema_version": "futureagi.run-manifest.v1",
            "digest": "sha256:" + ("0" * 64),
            "environment": [{"digest": env_digest, "name": "tau_airline"}],
            "suite": {"digest": suite_digest},
            "binding": {"digest": binding_model.digest},
            "binding_proof": None,
            "agent": agent_ref,
            "selection": {"scenario_keys": [task_id], "trials": 1},
            "simulator": {"llm": {"provider": "openai", "model": "gpt-4.1-mini"}},
            "scorer": {"alk_version": "test"},
            "runtime": {
                "provider": "e2b",
                "image_name": "alk",
                "image_digest": "sha256:" + ("1" * 64),
            },
        }
    )
    manifest_model = manifest_model.model_copy(
        update={"digest": object_digest(manifest_model)}
    )
    binding_path = tmp_path / "binding.json"
    binding_path.write_text(
        json.dumps(binding_model.model_dump(mode="json")), encoding="utf-8"
    )
    manifest_path = tmp_path / "run_manifest.json"
    manifest_path.write_text(
        json.dumps(manifest_model.model_dump(mode="json")), encoding="utf-8"
    )
    job_model = HarnessJob.model_validate(
        {
            "job_id": "00000000-0000-0000-0000-000000000501",
            "run_id": "00000000-0000-0000-0000-000000000502",
            "execution": "hosted",
            "source": {"kind": "provider"},
            "runtime": {"isolation": "dedicated_vm"},
            "agent": {"connector": "hosted_agent", "config": agent_cfg},
        }
    )
    job_path = tmp_path / "job.json"
    job_path.write_text(json.dumps(job_model.model_dump(mode="json")), encoding="utf-8")

    bundle_dir = tmp_path / "composed_bundle"
    compose_bundle(
        releases_root,
        binding_path=binding_path,
        manifest_path=manifest_path,
        job_path=job_path,
        output=bundle_dir,
    )

    # Confirm agent-visible scenario.json still omits instruction
    agent_sc = json.loads(
        (bundle_dir / "scenarios" / task_id / "scenario.json").read_text(
            encoding="utf-8"
        )
    )
    assert "instruction" not in agent_sc

    # Stub OpenAI completions client: turn 1 invokes cancel_reservation via real MCP; turn 2 confirms
    class _FakeToolCall:
        def __init__(self, call_id: str, name: str, arguments: str) -> None:
            self.id = call_id
            self.type = "function"
            self.function = SimpleNamespace(name=name, arguments=arguments)

    class _FakeMessage:
        def __init__(
            self, content: str | None, tool_calls: list[_FakeToolCall] | None = None
        ) -> None:
            self.role = "assistant"
            self.content = content
            self.tool_calls = tool_calls

        def model_dump(self, **_kwargs: Any) -> dict[str, Any]:
            return {
                "role": "assistant",
                "content": self.content or "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                    for tc in (self.tool_calls or [])
                ],
            }

    class _StubOpenAIClient:
        def __init__(self) -> None:
            self.calls = 0
            self.seen_tool_names: list[str] = []
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self._create)
            )

        async def _create(
            self,
            *,
            model: str,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]],
        ) -> Any:
            del model, messages
            self.calls += 1
            self.seen_tool_names = [t["function"]["name"] for t in tools]
            if self.calls == 1:
                msg = _FakeMessage(
                    None,
                    [
                        _FakeToolCall(
                            "call_1",
                            "cancel_reservation",
                            json.dumps({"reservation_id": "RES001"}),
                        )
                    ],
                )
            else:
                msg = _FakeMessage("Reservation RES001 has been cancelled.")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=msg)],
                usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10),
            )

    stub_client = _StubOpenAIClient()
    seen_instructions: list[str] = []

    async def _stub_converse(
        agent: Any, scenario: Any, _contract: Any, **_kwargs: Any
    ) -> Transcript:
        seen_instructions.append(scenario.instruction)
        await agent.open()
        try:
            reply = await agent.say(scenario.instruction)
        finally:
            await agent.close()
        return Transcript(
            exchanges=[
                Exchange("customer", scenario.instruction),
                Exchange("agent", reply),
            ]
        )

    class _Adapter:
        async def upload_artifact(self, data: bytes, **_kwargs: Any) -> str:
            assert data
            return "artifact-transcript-1"

    class _Usage:
        def record(self, **_kwargs: Any) -> None:
            return None

    monkeypatch.setattr(hosted_agent, "_client", lambda: stub_client)
    monkeypatch.setattr(hosted_agent, "converse", _stub_converse)
    monkeypatch.setattr(hosted_agent, "simulator_funding", lambda: None)

    ctx = CallRunnerContext(
        job=job_model,
        bundle_dir=bundle_dir,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values={},
        attempt_number=1,
        usage_reporter=_Usage(),
    )
    hosted_runner = HostedAgentCallRunner(_Adapter(), ctx)  # type: ignore[arg-type]
    driver = build_hosted_benchmark_agent_driver(
        hosted_runner,
        scenarios=[SimpleNamespace(scenario_key=task_id, source_scenario_key=task_id)],
        bundle_digest=env_digest,
    )

    result = dispatch_benchmark_world_trial(
        seal_out / "environment_release.tar.gz",
        task_id,
        driver,
        suite_path=seal_out / "suite_release.tar.gz",
        expose_http_tool_door=True,
        scenario_id="00000000-0000-0000-0000-000000000503",
    )

    receipt = result["receipt"]
    assert not result.get("errored"), (result.get("error"), receipt.failure)
    assert seen_instructions and "RES001" in seen_instructions[0]
    assert "cancel_reservation" in stub_client.seen_tool_names
    verdict = receipt.benchmark_verdict
    assert receipt.status == "passed"
    assert verdict is not None
    assert verdict["passed"] is True
    assert verdict["errored"] is False
    assert verdict["grading_status"] == "graded"
    assert verdict["db_hash_match"] is True
    assert verdict["outputs_matched"] is True


def _install_fake_mcp_streamable(
    monkeypatch: pytest.MonkeyPatch,
    *,
    exports: dict[str, Any],
    v2_models: bool = False,
    on_initialize: Any = None,
    on_list_tools: Any = None,
    session_events: list[str] | None = None,
    shared_exports: dict[str, Any] | None = None,
) -> tuple[list[tuple[Any, Any]], Any]:
    import sys
    import types
    from types import SimpleNamespace

    seen_sessions: list[tuple[Any, Any]] = []

    class _FakeSession:
        def __init__(self, read: Any, write: Any) -> None:
            seen_sessions.append((read, write))

        async def __aenter__(self) -> _FakeSession:
            if session_events is not None:
                session_events.append("session_enter")
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            if session_events is not None:
                session_events.append("session_exit")
            return None

        async def initialize(self) -> None:
            if on_initialize is not None:
                on_initialize()
            return None

        async def list_tools(self) -> Any:
            if on_list_tools is not None:
                on_list_tools()
            schema = {"type": "object", "properties": {}}
            if v2_models:
                tool = SimpleNamespace(
                    name="cancel_reservation",
                    description="Cancel a reservation",
                    input_schema=schema,
                )
            else:
                tool = SimpleNamespace(
                    name="cancel_reservation",
                    description="Cancel a reservation",
                    inputSchema=schema,
                )
            return SimpleNamespace(tools=[tool])

        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            is_err = bool(arguments.get("fail"))
            content = [SimpleNamespace(type="text", text=f"{name}:ok")]
            if v2_models:
                return SimpleNamespace(is_error=is_err, content=content)
            return SimpleNamespace(isError=is_err, content=content)

    fake_mcp = types.ModuleType("mcp")
    fake_mcp.ClientSession = _FakeSession  # type: ignore[attr-defined]
    fake_client_pkg = types.ModuleType("mcp.client")
    fake_streamable = types.ModuleType("mcp.client.streamable_http")
    for attr_name, attr_val in exports.items():
        setattr(fake_streamable, attr_name, attr_val)
    fake_client_pkg.streamable_http = fake_streamable  # type: ignore[attr-defined]
    fake_mcp.client = fake_client_pkg  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mcp", fake_mcp)
    monkeypatch.setitem(sys.modules, "mcp.client", fake_client_pkg)
    monkeypatch.setitem(sys.modules, "mcp.client.streamable_http", fake_streamable)
    if shared_exports is not None:
        fake_shared_pkg = types.ModuleType("mcp.shared")
        fake_httpx_utils = types.ModuleType("mcp.shared._httpx_utils")
        for attr_name, attr_val in shared_exports.items():
            setattr(fake_httpx_utils, attr_name, attr_val)
        fake_shared_pkg._httpx_utils = fake_httpx_utils  # type: ignore[attr-defined]
        fake_mcp.shared = fake_shared_pkg  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "mcp.shared", fake_shared_pkg)
        monkeypatch.setitem(sys.modules, "mcp.shared._httpx_utils", fake_httpx_utils)
    else:
        monkeypatch.delitem(sys.modules, "mcp.shared", raising=False)
        monkeypatch.delitem(sys.modules, "mcp.shared._httpx_utils", raising=False)
    return seen_sessions, fake_streamable


def test_mcp_agent_open_supports_mcp_v2_two_tuple_streamable_http_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """McpAgent works with mcp 2.x streamable_http_client (2-tuple) and snake_case Tool/CallToolResult."""
    import asyncio
    from contextlib import asynccontextmanager

    from fi.alk.harness.hosted_agent import AgentSpec, McpAgent

    seen_urls: list[str] = []

    @asynccontextmanager
    async def _v2_client(url: str):
        seen_urls.append(url)
        yield ("read-v2", "write-v2")

    seen_sessions, _ = _install_fake_mcp_streamable(
        monkeypatch, exports={"streamable_http_client": _v2_client}, v2_models=True
    )

    spec = AgentSpec.from_config({"name": "a", "instructions": "help"})
    agent = McpAgent(spec, "http://127.0.0.1:9999/mcp", client=None)

    async def _run() -> tuple[str, str]:
        await agent.open()
        try:
            ok_out = await agent._call("cancel_reservation", "{}")
            err_out = await agent._call("cancel_reservation", '{"fail": true}')
            return ok_out, err_out
        finally:
            await agent.close()

    ok_out, err_out = asyncio.run(_run())
    assert seen_urls == ["http://127.0.0.1:9999/mcp"]
    assert seen_sessions == [("read-v2", "write-v2")]
    assert [t["function"]["name"] for t in agent._tools] == ["cancel_reservation"]
    assert agent._tools[0]["function"]["parameters"] == {
        "type": "object",
        "properties": {},
    }
    assert ok_out == "cancel_reservation:ok"
    assert err_out == "error: cancel_reservation:ok"


@pytest.mark.parametrize(
    "export_name", ["streamable_http_client", "streamablehttp_client"]
)
def test_mcp_agent_open_supports_mcp_v1_three_tuple_clients(
    monkeypatch: pytest.MonkeyPatch,
    export_name: str,
) -> None:
    """McpAgent handles both mcp 1.x 3-tuple exports and camelCase Tool/CallToolResult."""
    import asyncio
    from contextlib import asynccontextmanager

    from fi.alk.harness.hosted_agent import AgentSpec, McpAgent

    seen_urls: list[str] = []

    @asynccontextmanager
    async def _v1_client(url: str):
        seen_urls.append(url)
        yield ("read-v1", "write-v1", lambda: "sess-1")

    seen_sessions, _ = _install_fake_mcp_streamable(
        monkeypatch, exports={export_name: _v1_client}, v2_models=False
    )

    spec = AgentSpec.from_config({"name": "a", "instructions": "help"})
    agent = McpAgent(spec, "http://127.0.0.1:9998/mcp", client=None)

    async def _run() -> tuple[str, str]:
        await agent.open()
        try:
            ok_out = await agent._call("cancel_reservation", "{}")
            err_out = await agent._call("cancel_reservation", '{"fail": true}')
            return ok_out, err_out
        finally:
            await agent.close()

    ok_out, err_out = asyncio.run(_run())
    assert seen_urls == ["http://127.0.0.1:9998/mcp"]
    assert seen_sessions == [("read-v1", "write-v1")]
    assert [t["function"]["name"] for t in agent._tools] == ["cancel_reservation"]
    assert ok_out == "cancel_reservation:ok"
    assert err_out == "error: cancel_reservation:ok"


def test_mcp_agent_open_raises_import_error_when_streamable_client_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing streamable HTTP client symbol fails loudly with ImportError."""
    import asyncio

    from fi.alk.harness.hosted_agent import AgentSpec, McpAgent

    _install_fake_mcp_streamable(monkeypatch, exports={})
    spec = AgentSpec.from_config({"name": "a", "instructions": "help"})
    agent = McpAgent(spec, "http://127.0.0.1:9997/mcp", client=None)

    with pytest.raises(ImportError, match="streamable_http_client"):
        asyncio.run(agent.open())


@pytest.mark.parametrize("factory_location", ["streamable_http", "shared_httpx_utils"])
def test_mcp_agent_open_passes_http_client_for_tool_timeout_on_streamable_http_client(
    monkeypatch: pytest.MonkeyPatch,
    factory_location: str,
) -> None:
    """tool_timeout uses http_client= (entered/closed in LIFO order) when streamable_http_client omits timeout=."""
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from fi.alk.harness.hosted_agent import AgentSpec, McpAgent

    events: list[str] = []
    seen_calls: list[tuple[str, Any]] = []

    class _FakeTimeout:
        def __init__(self, value: float, *, read: float | None = None) -> None:
            self.value = value
            self.read = read

    class _FakeHttpClient:
        def __init__(self, *, timeout: Any) -> None:
            self.timeout = timeout

        async def __aenter__(self) -> _FakeHttpClient:
            events.append("http_enter")
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            events.append("http_exit")

    def _create_mcp_http_client(*, timeout: Any = None) -> _FakeHttpClient:
        return _FakeHttpClient(timeout=timeout)

    @asynccontextmanager
    async def _v2_client(url: str, *, http_client: Any = None):
        events.append("transport_enter")
        seen_calls.append((url, http_client))
        try:
            yield ("read-v2", "write-v2")
        finally:
            events.append("transport_exit")

    exports: dict[str, Any] = {"streamable_http_client": _v2_client}
    shared_exports: dict[str, Any] | None = None
    if factory_location == "streamable_http":
        exports["create_mcp_http_client"] = _create_mcp_http_client
        exports["httpx2"] = SimpleNamespace(Timeout=_FakeTimeout)
    else:
        shared_exports = {
            "create_mcp_http_client": _create_mcp_http_client,
            "httpx2": SimpleNamespace(Timeout=_FakeTimeout),
        }

    _install_fake_mcp_streamable(
        monkeypatch,
        exports=exports,
        v2_models=True,
        session_events=events,
        shared_exports=shared_exports,
    )

    spec = AgentSpec.from_config({"name": "a", "instructions": "help"})
    agent = McpAgent(spec, "http://127.0.0.1:9996/mcp", client=None, tool_timeout=15.0)

    async def _run() -> None:
        await agent.open()
        await agent.close()

    asyncio.run(_run())
    assert len(seen_calls) == 1
    assert seen_calls[0][0] == "http://127.0.0.1:9996/mcp"
    passed_client = seen_calls[0][1]
    assert isinstance(passed_client, _FakeHttpClient)
    assert isinstance(passed_client.timeout, _FakeTimeout)
    assert passed_client.timeout.value == 15.0
    assert passed_client.timeout.read == 300.0
    assert events == [
        "http_enter",
        "transport_enter",
        "session_enter",
        "session_exit",
        "transport_exit",
        "http_exit",
    ]


def test_mcp_agent_open_builds_streamable_httpx2_client_when_factory_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When create_mcp_http_client is absent, McpAgent builds AsyncClient from the streamable module's HTTP backend."""
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from fi.alk.harness.hosted_agent import AgentSpec, McpAgent

    events: list[str] = []
    seen_clients: list[Any] = []

    class _FakeHttpx2Timeout:
        def __init__(self, value: float, *, read: float | None = None) -> None:
            self.value = value
            self.read = read

    class _FakeHttpx2Client:
        def __init__(
            self, *, follow_redirects: bool = False, timeout: Any = None
        ) -> None:
            self.follow_redirects = follow_redirects
            self.timeout = timeout

        async def __aenter__(self) -> _FakeHttpx2Client:
            events.append("http_enter")
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            events.append("http_exit")

    @asynccontextmanager
    async def _v2_client(url: str, *, http_client: Any = None):
        del url
        events.append("transport_enter")
        seen_clients.append(http_client)
        try:
            yield ("read-v2", "write-v2")
        finally:
            events.append("transport_exit")

    _install_fake_mcp_streamable(
        monkeypatch,
        exports={
            "streamable_http_client": _v2_client,
            "httpx2": SimpleNamespace(
                Timeout=_FakeHttpx2Timeout,
                AsyncClient=_FakeHttpx2Client,
            ),
        },
        v2_models=True,
        session_events=events,
    )

    spec = AgentSpec.from_config({"name": "a", "instructions": "help"})
    agent = McpAgent(spec, "http://127.0.0.1:9995/mcp", client=None, tool_timeout=22.5)

    async def _run() -> None:
        await agent.open()
        await agent.close()

    asyncio.run(_run())
    assert len(seen_clients) == 1
    client = seen_clients[0]
    assert isinstance(client, _FakeHttpx2Client)
    assert client.follow_redirects is True
    assert isinstance(client.timeout, _FakeHttpx2Timeout)
    assert client.timeout.value == 22.5
    assert client.timeout.read == 300.0
    assert events == [
        "http_enter",
        "transport_enter",
        "session_enter",
        "session_exit",
        "transport_exit",
        "http_exit",
    ]


def test_mcp_agent_open_passes_timeout_kwarg_on_legacy_streamablehttp_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy streamablehttp_client (3-tuple with timeout=) still receives tool_timeout via timeout=."""
    import asyncio
    from contextlib import asynccontextmanager

    from fi.alk.harness.hosted_agent import AgentSpec, McpAgent

    seen_calls: list[tuple[str, float]] = []

    @asynccontextmanager
    async def _legacy_client(url: str, *, timeout: float = 30.0):
        seen_calls.append((url, timeout))
        yield ("read-v1", "write-v1", lambda: "sess-1")

    _install_fake_mcp_streamable(
        monkeypatch,
        exports={"streamablehttp_client": _legacy_client},
        v2_models=False,
    )

    spec = AgentSpec.from_config({"name": "a", "instructions": "help"})
    agent = McpAgent(spec, "http://127.0.0.1:9994/mcp", client=None, tool_timeout=12.5)

    async def _run() -> None:
        await agent.open()
        await agent.close()

    asyncio.run(_run())
    assert seen_calls == [("http://127.0.0.1:9994/mcp", 12.5)]


def test_mcp_agent_open_closes_stack_on_cancelled_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """asyncio.CancelledError during initialize() closes entered contexts without wrapping in CallAborted."""
    import asyncio
    from contextlib import asynccontextmanager

    from fi.alk.harness.hosted_agent import AgentSpec, McpAgent

    events: list[str] = []

    @asynccontextmanager
    async def _v2_client(url: str):
        del url
        events.append("transport_enter")
        try:
            yield ("read-v2", "write-v2")
        finally:
            events.append("transport_exit")

    def _cancel_init() -> None:
        raise asyncio.CancelledError()

    _install_fake_mcp_streamable(
        monkeypatch,
        exports={"streamable_http_client": _v2_client},
        v2_models=True,
        on_initialize=_cancel_init,
        session_events=events,
    )

    spec = AgentSpec.from_config({"name": "a", "instructions": "help"})
    agent = McpAgent(spec, "http://127.0.0.1:9993/mcp", client=None)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(agent.open())

    assert events == [
        "transport_enter",
        "session_enter",
        "session_exit",
        "transport_exit",
    ]


@pytest.mark.parametrize(
    "bad_streams",
    [("only-one",), ("a", "b", "c", "d"), "not-a-tuple"],
)
def test_mcp_agent_open_rejects_malformed_stream_tuple_and_closes_stack(
    monkeypatch: pytest.MonkeyPatch,
    bad_streams: Any,
) -> None:
    """Non-2/3-tuple streams fail with CallAborted and unwind the transport context."""
    import asyncio
    from contextlib import asynccontextmanager

    from fi.alk.harness.hosted_agent import AgentSpec, McpAgent
    from fi.alk.harness.hosted_scheduler import CallAborted

    events: list[str] = []

    @asynccontextmanager
    async def _bad_client(url: str):
        del url
        events.append("transport_enter")
        try:
            yield bad_streams
        finally:
            events.append("transport_exit")

    _install_fake_mcp_streamable(
        monkeypatch,
        exports={"streamable_http_client": _bad_client},
        v2_models=True,
    )

    spec = AgentSpec.from_config({"name": "a", "instructions": "help"})
    agent = McpAgent(spec, "http://127.0.0.1:9992/mcp", client=None)

    with pytest.raises(CallAborted, match="world_mcp_unavailable: TypeError") as exc:
        asyncio.run(agent.open())
    assert exc.value.code == "world_unavailable"
    assert events == ["transport_enter", "transport_exit"]


def test_mcp_agent_open_closes_stack_on_session_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failure during list_tools() closes session, transport, and http_client in LIFO order."""
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from fi.alk.harness.hosted_agent import AgentSpec, McpAgent
    from fi.alk.harness.hosted_scheduler import CallAborted

    events: list[str] = []

    class _FakeHttpClient:
        def __init__(self, *, timeout: Any = None) -> None:
            self.timeout = timeout

        async def __aenter__(self) -> _FakeHttpClient:
            events.append("http_enter")
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            events.append("http_exit")

    @asynccontextmanager
    async def _v2_client(url: str, *, http_client: Any = None):
        del url, http_client
        events.append("transport_enter")
        try:
            yield ("read-v2", "write-v2")
        finally:
            events.append("transport_exit")

    def _fail_list_tools() -> None:
        raise RuntimeError("list_tools failed")

    _install_fake_mcp_streamable(
        monkeypatch,
        exports={
            "streamable_http_client": _v2_client,
            "create_mcp_http_client": lambda *, timeout=None: _FakeHttpClient(
                timeout=timeout
            ),
            "httpx2": SimpleNamespace(Timeout=lambda v, *, read=None: (v, read)),
        },
        v2_models=True,
        on_list_tools=_fail_list_tools,
        session_events=events,
    )

    spec = AgentSpec.from_config({"name": "a", "instructions": "help"})
    agent = McpAgent(spec, "http://127.0.0.1:9991/mcp", client=None, tool_timeout=10.0)

    with pytest.raises(CallAborted, match="world_mcp_unavailable: RuntimeError") as exc:
        asyncio.run(agent.open())
    assert exc.value.code == "world_unavailable"
    assert events == [
        "http_enter",
        "transport_enter",
        "session_enter",
        "session_exit",
        "transport_exit",
        "http_exit",
    ]


@pytest.mark.parametrize(
    ("tool_timeout", "expected_read"),
    [
        (30.0, 300.0),
        (600.0, 600.0),
    ],
)
def test_mcp_http_client_preserves_sse_read_timeout_floor_with_real_mcp(
    tool_timeout: float,
    expected_read: float,
) -> None:
    """Real mcp HTTP client keeps the 300s SSE read floor for short tool_timeout and scales up for longer ones."""
    import asyncio

    from fi.alk.harness.hosted_agent import _mcp_http_client, _streamable_http_client

    streamable_client = _streamable_http_client()
    client = _mcp_http_client(streamable_client, tool_timeout)

    async def _check() -> None:
        async with client:
            assert client.timeout.connect == tool_timeout
            assert client.timeout.write == tool_timeout
            assert client.timeout.pool == tool_timeout
            assert client.timeout.read == expected_read

    asyncio.run(_check())
