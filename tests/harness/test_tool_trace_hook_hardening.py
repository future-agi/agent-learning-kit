"""Regression tests for tool-trace hook bounding, list recursion, and depth/budget guards."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

BOOTSTRAP = (
    Path(__file__).resolve().parents[2]
    / "src/fi/alk/harness/livekit_tool_trace_bootstrap.py"
)


def _load_bootstrap():
    spec = importlib.util.spec_from_file_location("alk_tool_trace_bootstrap_test", BOOTSTRAP)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_bounded_recurses_into_nested_lists_without_flattening_to_string() -> None:
    mod = _load_bootstrap()
    huge = "x" * (mod._MAX_VALUE_CHARS + 500)
    payload = {"items": [huge, "small", {"note": huge, "count": 3}]}

    result = mod._bounded(payload)

    assert isinstance(result["items"], list)
    assert len(result["items"]) == 3
    assert "[cut from " in result["items"][0]
    assert result["items"][1] == "small"
    assert isinstance(result["items"][2], dict)
    assert "[cut from " in result["items"][2]["note"]
    assert result["items"][2]["count"] == 3
    json.dumps(result, default=mod._text)


def test_bounded_caps_large_lists_and_shared_node_budget() -> None:
    mod = _load_bootstrap()
    many = list(range(mod._MAX_LIST_ITEMS + 20))

    result = mod._bounded(many)

    assert isinstance(result, list)
    assert len(result) == mod._MAX_LIST_ITEMS + 1
    assert result[0] == 0
    assert "[20 more items cut]" in result[-1]

    wide = {f"k{i}": [1, 2, 3] for i in range(mod._MAX_NODES)}
    bounded_wide = mod._bounded(wide)
    assert isinstance(bounded_wide, dict)
    assert "..." in bounded_wide


def test_bounded_and_entry_value_survive_deep_nesting_and_cycles() -> None:
    mod = _load_bootstrap()
    deep_dict: dict[str, object] = {}
    cursor = deep_dict
    for _ in range(1200):
        nxt: dict[str, object] = {}
        cursor["n"] = nxt
        cursor = nxt

    bounded_deep = mod._bounded(deep_dict)
    assert isinstance(bounded_deep, dict)
    json.dumps(bounded_deep, default=mod._text)

    entry_deep = mod._entry_value(deep_dict)
    assert isinstance(entry_deep, dict)

    cyclic: list[object] = []
    cyclic.append(cyclic)
    bounded_cycle = mod._bounded(cyclic)
    assert isinstance(bounded_cycle, list)
    json.dumps(bounded_cycle, default=mod._text)


def test_bounded_handles_object_whose_str_raises() -> None:
    mod = _load_bootstrap()

    class _ExplodingStr:
        def __str__(self) -> str:
            raise RuntimeError("boom")

    result = mod._bounded({"bad": [_ExplodingStr()]})
    assert isinstance(result["bad"], list)
    serialized = json.dumps(result, default=mod._text)
    assert "<unprintable _ExplodingStr>" in serialized
