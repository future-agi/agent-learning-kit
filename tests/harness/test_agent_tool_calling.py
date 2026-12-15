"""An adopted binding calls the agent's own tool function the way its signature expects."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from fi.alk.harness.world.runtime import Db, GeneratedWorld, call_agent_tool
from fi.alk.harness.world.tools import _binding


def _module(tmp_path: Path, name: str, source: str) -> None:
    (tmp_path / f"{name}.py").write_text(source, encoding="utf-8")
    sys.path.insert(0, str(tmp_path))


def _world_with_deal() -> GeneratedWorld:
    world = GeneratedWorld()
    world.store.connection.execute(
        "CREATE TABLE deals (id INTEGER PRIMARY KEY, name TEXT, discount INTEGER)"
    )
    world.store.connection.execute("INSERT INTO deals VALUES (8, 'Acme', 0)")
    world.store.connection.commit()
    return world


def test_a_route_style_tool_taking_db_and_args_is_called_with_the_world_connection(
    tmp_path,
):
    _module(
        tmp_path,
        "routes_app",
        "def get_deal(db, args):\n"
        "    row = db.execute('SELECT name FROM deals WHERE id = ?', (args.get('deal_id'),)).fetchone()\n"
        "    return {'name': row[0]} if row else {'error': 'no such deal'}\n",
    )
    world = _world_with_deal()
    world.handlers["get_deal"] = _binding(
        module="routes_app",
        called="get_deal",
        style="function",
        first_arg="",
        factory="",
    )
    call = world.call("get_deal", {"deal_id": 8})
    assert call.ok, call.error
    assert call.result == {"name": "Acme"}


def test_a_keyword_tool_and_an_args_dict_tool_still_get_what_they_take(tmp_path):
    _module(
        tmp_path,
        "kw_app",
        "def by_keyword(deal_id, note=''):\n    return {'deal': deal_id, 'note': note}\n"
        "def by_dict(args):\n    return {'deal': args['deal_id']}\n",
    )
    world = _world_with_deal()
    for name in ("by_keyword", "by_dict"):
        world.handlers[name] = _binding(
            module="kw_app", called=name, style="function", first_arg="", factory=""
        )
    assert world.call("by_keyword", {"deal_id": 8, "note": "x"}).result == {
        "deal": 8,
        "note": "x",
    }
    assert world.call("by_dict", {"deal_id": 8}).result == {"deal": 8}


def test_a_keyword_tool_given_a_wrong_argument_is_refused_as_the_caller_s_mistake():
    def tool(deal_id):
        return deal_id

    # Never silently reshaped, and never the tool falling over: the caller's arguments do not fit it.
    with pytest.raises(Exception, match="invalid_input: .*deal_id") as refused:
        call_agent_tool(tool, {"deal": 1}, Db(store=None))
    assert type(refused.value).__name__ == "ToolError" and refused.value.category == "invalid_input"


def test_state_first_tools_keep_their_convention():
    def tool(state, deal_id):
        return (state, deal_id)

    assert call_agent_tool(
        tool, {"deal_id": 3}, Db(store=None, state="S"), state=True
    ) == ("S", 3)


# -- framework tool objects --------------------------------------------------------------
#
# A handler binds the agent's own tool by name, and a framework-decorated tool is an object, not
# a function: LangChain's `@tool` gives a StructuredTool, ADK passes its ToolContext to a parameter
# called `tool_context`. Each must run the way its framework runs it, or every sealed handler for
# that agent crashes and the environment cannot be played.


def _bound(tmp_path: Path, module: str, source: str, *names: str) -> GeneratedWorld:
    _module(tmp_path, module, source)
    world = _world_with_deal()
    for name in names:
        world.handlers[name] = _binding(
            module=module, called=name, style="function", first_arg="", factory=""
        )
    return world


def test_a_sealed_handler_runs_a_langchain_tool_through_its_own_invoke(tmp_path):
    # The Ava lock's handlers: `call_agent_tool(get_policy, args, db)` on a LangChain @tool.
    pytest.importorskip("langchain_core")
    world = _bound(
        tmp_path,
        "lc_tools",
        "from langchain_core.tools import tool\n"
        "@tool\n"
        "def get_policy(topic: str) -> dict:\n"
        "    '''The firm's policy on a topic.'''\n"
        "    return {'topic': topic, 'policy': 'no advice'}\n"
        "@tool\n"
        "async def get_quote(symbol: str) -> dict:\n"
        "    '''A quote, from an async-only tool.'''\n"
        "    return {'symbol': symbol, 'price': 10}\n",
        "get_policy",
        "get_quote",
    )
    call = world.call("get_policy", {"topic": "advice"})
    assert call.ok, call.error
    assert call.result == {"topic": "advice", "policy": "no advice"}
    quote = world.call("get_quote", {"symbol": "ACME"})
    assert quote.ok, quote.error
    assert quote.result == {"symbol": "ACME", "price": 10}


def test_a_langchain_tool_s_schema_rejecting_the_arguments_is_a_refusal_and_its_body_failing_is_a_crash(tmp_path):
    """LangChain checks a call's arguments against the tool's schema before the tool runs: what it rejects is the
    caller's mistake (`invalid_input`). A validation error the tool's own body raises is the tool falling over."""
    pytest.importorskip("langchain_core")
    world = _bound(
        tmp_path,
        "lc_strict",
        "from langchain_core.tools import tool\n"
        "from pydantic import BaseModel\n"
        "class Quote(BaseModel):\n"
        "    price: int\n"
        "@tool\n"
        "def get_quote(symbol: str) -> dict:\n"
        "    '''A quote.'''\n"
        "    return Quote(price=symbol).model_dump()\n",
        "get_quote",
    )
    for arguments in ({}, {"symbol": {"not": "text"}}):
        refused = world.call("get_quote", arguments)
        assert (refused.ok, refused.refused, refused.refusal_code) == (False, True, "world_rule"), refused
        assert refused.error.startswith("invalid_input: ") and "symbol" in refused.error, refused.error
    crashed = world.call("get_quote", {"symbol": "ACME"})
    assert (crashed.ok, crashed.refused) == (False, False) and "ValidationError" in crashed.error, crashed


_ADK_MEMORY = (
    "from google.adk.tools import FunctionTool, ToolContext\n"
    "def memorize(key: str, value: str, tool_context: ToolContext):\n"
    "    tool_context.state[key] = value\n"
    "    return {'status': f'Stored {key}'}\n"
    "async def recall(key: str, tool_context: ToolContext):\n"
    "    return {'value': tool_context.state.get(key)}\n"
    "remember = FunctionTool(memorize)\n"
)


def test_an_adk_tool_gets_a_tool_context_whose_state_lasts_for_the_world(tmp_path):
    # The travel concierge's `memorize(key, value, tool_context)`, and the FunctionTool wrapping it.
    world = _bound(tmp_path, "adk_memory", _ADK_MEMORY, "memorize", "recall", "remember")
    stored = world.call("memorize", {"key": "seat", "value": "aisle"})
    assert stored.ok, stored.error
    assert world.call("recall", {"key": "seat"}).result == {"value": "aisle"}
    assert world.call("remember", {"key": "meal", "value": "veg"}).ok
    assert world.call("recall", {"key": "meal"}).result == {"value": "veg"}

    fresh = _bound(tmp_path, "adk_memory", _ADK_MEMORY, "recall")
    assert fresh.call("recall", {"key": "seat"}).result == {"value": None}


def test_reverting_a_world_reverts_what_an_adk_tool_remembered(tmp_path):
    world = _bound(tmp_path, "adk_memory_revert", _ADK_MEMORY, "memorize", "recall")
    mark = world.checkpoint()
    assert world.call("memorize", {"key": "seat", "value": "aisle"}).ok
    world.revert(mark)
    assert world.call("recall", {"key": "seat"}).result == {"value": None}


# -- binding against what is really called ----------------------------------------------------


def _injects_user(fn):
    """A decorator like an auth wrapper: the tool's own `user` parameter is filled by the wrapper, never the caller."""
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return fn(*args, user="u-1", **kwargs)

    return wrapper


def test_a_decorator_that_fills_a_parameter_of_the_tool_s_is_called_not_refused():
    ran = []

    @_injects_user
    def tool(order_id, user):
        ran.append((order_id, user))
        return {"order": order_id, "user": user}

    assert call_agent_tool(tool, {"order_id": "o1"}, Db(store=None)) == {"order": "o1", "user": "u-1"}
    assert ran == [("o1", "u-1")]


def test_a_decorated_route_style_tool_is_still_called_with_db_and_args():
    def plain(db, args):
        return {"order": args["order_id"]}

    import functools

    wrapped = functools.wraps(plain)(lambda *a, **kw: plain(*a, **kw))
    assert call_agent_tool(wrapped, {"order_id": "o1"}, Db(store=None)) == {"order": "o1"}


def test_a_type_error_inside_the_body_is_a_crash_and_the_body_runs_once():
    ran = []

    def tool(order_id):
        ran.append(order_id)
        return order_id + 1

    with pytest.raises(TypeError):
        call_agent_tool(tool, {"order_id": "o1"}, Db(store=None))
    assert ran == ["o1"]


def test_a_state_first_tool_given_a_wrong_argument_is_refused_as_the_caller_s_mistake():
    def tool(state, deal_id):
        return (state, deal_id)

    with pytest.raises(Exception, match="invalid_input: ") as refused:
        call_agent_tool(tool, {"deal": 3}, Db(store=None, state="S"), state=True)
    assert type(refused.value).__name__ == "ToolError" and refused.value.category == "invalid_input"


def test_a_tool_whose_signature_cannot_be_read_is_refused_when_its_arguments_do_not_bind():
    class Opaque:
        __signature__ = "not a signature"

        def __call__(self, deal_id):
            return deal_id

    assert call_agent_tool(Opaque(), {"deal_id": 3}, Db(store=None)) == 3
    with pytest.raises(Exception, match="invalid_input: ") as refused:
        call_agent_tool(Opaque(), {"deal": 3}, Db(store=None))
    assert type(refused.value).__name__ == "ToolError" and refused.value.category == "invalid_input"


def test_a_langchain_schema_whose_own_validator_is_broken_is_a_crash_not_the_caller_s_mistake(tmp_path):
    pytest.importorskip("langchain_core")
    world = _bound(
        tmp_path,
        "lc_broken_validator",
        "from langchain_core.tools import StructuredTool\n"
        "from pydantic import BaseModel, field_validator\n"
        "class Args(BaseModel):\n"
        "    symbol: str\n"
        "    @field_validator('symbol')\n"
        "    @classmethod\n"
        "    def _broken(cls, value):\n"
        "        return value + 1\n"
        "def _quote(symbol: str) -> dict:\n"
        "    return {'symbol': symbol}\n"
        "get_quote = StructuredTool.from_function(_quote, name='get_quote', description='A quote.', args_schema=Args)\n",
        "get_quote",
    )
    crashed = world.call("get_quote", {"symbol": "ACME"})
    assert (crashed.ok, crashed.refused) == (False, False), crashed


@pytest.mark.parametrize("multi_line", [False, True])
def test_a_tool_a_factory_builds_is_called_through_the_method_its_entry_names(tmp_path, multi_line):
    # The LangChain SQL lock's entries: `construct`, callable `invoke`, a factory that builds the toolkit and picks a
    # tool. `invoke` is the built tool's method, not a name in the module: importing it failed every handler.
    pytest.importorskip("langchain_core")
    _module(
        tmp_path,
        "lc_toolkit",
        "from langchain_core.tools import tool\n"
        "class Toolkit:\n"
        "    def get_tools(self):\n"
        "        @tool\n"
        "        def list_tables(tool_input: str = '') -> str:\n"
        "            '''The tables.'''\n"
        "            return 'customers, orders'\n"
        "        return [list_tables]\n",
    )
    factory = (
        "from lc_toolkit import Toolkit\nkit = Toolkit()\nreturn kit.get_tools()[0]"
        if multi_line
        else "__import__('lc_toolkit').Toolkit().get_tools()[0]"
    )
    world = GeneratedWorld()
    world.handlers["list_tables"] = _binding(
        module="lc_toolkit", called="invoke", style="method", first_arg="", factory=factory
    )
    call = world.call("list_tables", {"tool_input": ""})
    assert call.ok, call.error
    assert call.result == "customers, orders"
