"""Runner 2: Function Calling & Tool-Use Benchmark Runner (BFCL v3 & ToolBench).

Self-contained executable benchmark runner supporting:
- ``bfcl-v3-simple`` (``grader_kind="bfcl_ast"``)
- ``bfcl-v3-multiple`` (``grader_kind="bfcl_ast"``)
- ``bfcl-v3-parallel`` (``grader_kind="bfcl_ast"``)
- ``bfcl-v3-multi-turn`` (``grader_kind="bfcl_multi_turn_state"``)
- ``toolbench-g1-g3`` (``grader_kind="toolbench_exec"``)

All grading is 100% deterministic with zero ``eval()`` usage and zero third-party
SaaS dependencies. Held-out expected calls, expected final states, and gold
trajectories are strictly isolated from agent-visible ``reset()`` outputs and
``environment_release.tar.gz`` bundles.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import math
import os
import posixpath
import re
import signal
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .._errors import BenchError
from ..runner_protocol import (
    RUNNER_KIND_FUNCTION_CALLING,
    SOURCE_MODE_BUNDLED_SUITE,
    VERIFICATION_MODE_BUNDLED_SUITE,
    VERIFICATION_MODE_LIVE_UPSTREAM,
    WORLD_RUNTIME_FUNCTION_CALLING,
    BenchmarkTaskSpec,
    EpisodeStepResult,
    build_trusted_verdict,
    register_benchmark_runner,
    resolve_pinned_benchmark_dir,
)
from ..tau_world_sealing import (
    _attach_world_checksums,
    _load_scenarios_from_roots,
    _resolve_unpacked_release_dirs,
    _verify_sealed_release_integrity,
    safe_task_slug,
)

ENV_BFCL_PATH = "ALK_BFCL_PATH"
ENV_TOOLBENCH_PATH = "ALK_TOOLBENCH_PATH"

SUPPORTED_FUNCTION_CALLING_BENCHMARKS: dict[str, dict[str, Any]] = {
    "bfcl-v3-simple": {
        "domain": "simple",
        "grader_kind": "bfcl_ast",
        "mode": "simple",
        "env_var": ENV_BFCL_PATH,
        "default_revision": "bfcl-v3-2025.03",
        "default_max_turns": 4,
        "kf_task_id": "bfcl-simple-kf",
    },
    "bfcl-v3-multiple": {
        "domain": "multiple",
        "grader_kind": "bfcl_ast",
        "mode": "multiple",
        "env_var": ENV_BFCL_PATH,
        "default_revision": "bfcl-v3-2025.03",
        "default_max_turns": 4,
        "kf_task_id": "bfcl-multiple-kf",
    },
    "bfcl-v3-parallel": {
        "domain": "parallel",
        "grader_kind": "bfcl_ast",
        "mode": "parallel",
        "env_var": ENV_BFCL_PATH,
        "default_revision": "bfcl-v3-2025.03",
        "default_max_turns": 8,
        "kf_task_id": "bfcl-parallel-kf",
    },
    "bfcl-v3-multi-turn": {
        "domain": "multi_turn",
        "grader_kind": "bfcl_multi_turn_state",
        "mode": "multi_turn",
        "env_var": ENV_BFCL_PATH,
        "default_revision": "bfcl-v3-2025.03",
        "default_max_turns": 20,
        "kf_task_id": "bfcl-mt-kf",
    },
    "toolbench-g1-g3": {
        "domain": "toolbench",
        "grader_kind": "toolbench_exec",
        "mode": "toolbench",
        "env_var": ENV_TOOLBENCH_PATH,
        "default_revision": "toolbench-g1-g3-2024.08",
        "default_max_turns": 15,
        "kf_task_id": "toolbench-kf",
    },
}

_IDENTIFIER_LIKE_RE = re.compile(
    r"^(?:[A-Za-z0-9_.-]+@[A-Za-z0-9.-]+|https?://|/|~|[A-Z]{2,5}-[0-9]+|[A-Z]{3,5}[0-9]{2,}|[a-z]+_[a-z0-9_]+)$"
)
MAX_BFCL_RAW_CHARS = 32768
MAX_BFCL_AST_NODES = 1000
MAX_GREP_PATTERN_CHARS = 256
MAX_GREP_OUTPUT_BYTES = 32768
GREP_REGEX_TIMEOUT_SECONDS = 1.2
_REGEX_METACHARS = frozenset(r".^$*+?{}[]\|()")

_GREP_REGEX_WORKER_SCRIPT = (
    "import json, re, sys\n"
    "req = json.loads(sys.stdin.read())\n"
    "regex = re.compile(req['pattern'])\n"
    "max_bytes = int(req['max_bytes'])\n"
    "matches = []\n"
    "approx_bytes = 32\n"
    "truncated = False\n"
    "for fpath, text in req['files'].items():\n"
    "    for lineno, line in enumerate(text.splitlines(), start=1):\n"
    "        if regex.search(line):\n"
    "            entry = {'path': fpath, 'line': lineno, 'text': line[:1024]}\n"
    "            entry_len = len(fpath) + len(entry['text']) + 40\n"
    "            if approx_bytes + entry_len > max_bytes:\n"
    "                truncated = True\n"
    "                break\n"
    "            matches.append(entry)\n"
    "            approx_bytes += entry_len\n"
    "    if truncated:\n"
    "        break\n"
    "out = {'matches': matches}\n"
    "if truncated:\n"
    "    out['truncated'] = True\n"
    "sys.stdout.write(json.dumps(out))\n"
)


# --- OpenAI Tool Schema Helper -------------------------------------------------------


def _openai_tool(
    name: str,
    description: str,
    properties: Mapping[str, Any],
    required: Sequence[str] = (),
) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": copy.deepcopy(dict(properties)),
                "required": list(required),
            },
        },
    }


def _tool_name_from_schema(schema: Mapping[str, Any]) -> str:
    fn = schema.get("function")
    if isinstance(fn, Mapping) and fn.get("name"):
        return str(fn["name"])
    return str(schema.get("name") or "")


# --- Safe Python AST Call Parser & BFCL Structural Grader ----------------------------


def _ast_node_to_value(node: ast.AST) -> Any:
    """Safely convert a restricted Python AST literal node to a Python value (NEVER eval)."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        operand = _ast_node_to_value(node.operand)
        if isinstance(operand, (int, float)) and not isinstance(operand, bool):
            return -operand if isinstance(node.op, ast.USub) else +operand
        raise ValueError(f"unsupported unary operand type: {type(operand).__name__}")
    if isinstance(node, ast.List):
        return [_ast_node_to_value(el) for el in node.elts]
    if isinstance(node, ast.Tuple):
        return [_ast_node_to_value(el) for el in node.elts]
    if isinstance(node, ast.Set):
        return [_ast_node_to_value(el) for el in node.elts]
    if isinstance(node, ast.Dict):
        out: dict[str, Any] = {}
        for k, v in zip(node.keys, node.values):
            if k is None:
                raise ValueError("dict unpacking is not allowed in tool call arguments")
            key_val = _ast_node_to_value(k)
            out[str(key_val)] = _ast_node_to_value(v)
        return out
    if isinstance(node, ast.Name):
        lower = node.id.lower()
        if lower == "true":
            return True
        if lower == "false":
            return False
        if lower in {"none", "null"}:
            return None
        raise ValueError(f"non-literal identifier {node.id!r} in tool call arguments")
    raise ValueError(f"unsupported AST expression {type(node).__name__} in tool call")


def _extract_dotted_func_name(func_node: ast.AST) -> str:
    parts: list[str] = []
    cur = func_node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    else:
        raise ValueError(
            f"unsupported callable expression {type(func_node).__name__} in tool call"
        )
    parts.reverse()
    return ".".join(parts)


def _call_node_to_dict(call: ast.Call) -> dict[str, Any]:
    name = _extract_dotted_func_name(call.func)
    args: dict[str, Any] = {}
    for idx, pos_arg in enumerate(call.args):
        args[f"__pos_{idx}"] = _ast_node_to_value(pos_arg)
    for kw in call.keywords:
        if kw.arg is None:
            raise ValueError("**kwargs unpacking is not permitted in tool calls")
        args[kw.arg] = _ast_node_to_value(kw.value)
    return {"name": name, "arguments": args}


def parse_python_tool_calls(text: str) -> list[dict[str, Any]]:
    """Parse Python call expressions or JSON tool-call arrays using ``ast.parse`` ONLY.

    Accepts:
    - Single call: ``calculate_triangle_area(base=10, height=5)``
    - List of calls: ``[get_weather(city="Tokyo"), get_weather(city="Paris")]``
    - Multiple lines / semicolon-separated calls
    - JSON array or object: ``[{"name": "fn", "arguments": {"x": 1}}]``

    Raises ``ValueError`` on malformed or unsafe non-call expressions.
    """
    raw = str(text or "").strip()
    if not raw:
        return []
    if len(raw) > MAX_BFCL_RAW_CHARS:
        raise ValueError(
            f"tool call expression exceeded maximum allowed size ({MAX_BFCL_RAW_CHARS} chars)"
        )

    # Strip fenced markdown code blocks if present
    fence_match = re.search(
        r"```(?:python|json)?\s*\n(.*?)```", raw, flags=re.DOTALL | re.IGNORECASE
    )
    if fence_match:
        raw = fence_match.group(1).strip()

    # Try JSON first when it looks like structured tool call JSON
    if raw.startswith("{") or (raw.startswith("[") and '"name"' in raw):
        try:
            parsed_json = json.loads(raw)
            items = parsed_json if isinstance(parsed_json, list) else [parsed_json]
            if items and all(isinstance(it, Mapping) and "name" in it for it in items):
                result: list[dict[str, Any]] = []
                for it in items:
                    raw_args = it.get("arguments", {})
                    if isinstance(raw_args, str):
                        raw_args = json.loads(raw_args) if raw_args.strip() else {}
                    if not isinstance(raw_args, Mapping):
                        raise ValueError("JSON tool call arguments must be an object")
                    result.append(
                        {"name": str(it["name"]), "arguments": dict(raw_args)}
                    )
                return result
        except (json.JSONDecodeError, RecursionError, MemoryError):
            pass

    try:
        tree = ast.parse(raw, mode="exec")
    except (SyntaxError, RecursionError, MemoryError) as exc:
        msg = getattr(exc, "msg", str(exc))
        raise ValueError(f"invalid Python call syntax: {msg}") from exc

    node_count = sum(1 for _ in ast.walk(tree))
    if node_count > MAX_BFCL_AST_NODES:
        raise ValueError(
            f"tool call AST node count ({node_count}) exceeded limit ({MAX_BFCL_AST_NODES})"
        )

    calls: list[dict[str, Any]] = []
    try:
        for stmt in tree.body:
            if not isinstance(stmt, ast.Expr):
                raise ValueError(
                    f"disallowed statement type {type(stmt).__name__} in tool call expression"
                )
            expr = stmt.value
            if isinstance(expr, ast.Call):
                calls.append(_call_node_to_dict(expr))
            elif isinstance(expr, (ast.List, ast.Tuple)):
                for el in expr.elts:
                    if not isinstance(el, ast.Call):
                        raise ValueError(
                            f"expected function call inside list, got {type(el).__name__}"
                        )
                    calls.append(_call_node_to_dict(el))
            else:
                raise ValueError(
                    f"expected function call or list of calls, got {type(expr).__name__}"
                )
    except (RecursionError, MemoryError, OverflowError) as exc:
        raise ValueError(
            f"tool call AST evaluation exceeded safe bounds: {exc}"
        ) from exc
    return calls


def _canonical_func_names(name: str) -> tuple[str, str]:
    cleaned = str(name or "").strip()
    underscored = cleaned.replace(".", "_")
    leaf = cleaned.rsplit(".", 1)[-1]
    return underscored, leaf


def _func_names_match(expected_name: str, observed_name: str) -> bool:
    e_raw = str(expected_name or "").strip()
    o_raw = str(observed_name or "").strip()
    if e_raw == o_raw:
        return True
    e_under, e_leaf = _canonical_func_names(e_raw)
    o_under, o_leaf = _canonical_func_names(o_raw)
    if e_under == o_under:
        return True
    # Allow leaf match when one side is qualified (e.g. "math.sqrt" vs "sqrt")
    if ("." in e_raw) != ("." in o_raw) and e_leaf == o_leaf:
        return True
    return False


def _normalize_string_loose(value: str) -> str:
    s = value.strip()
    if _IDENTIFIER_LIKE_RE.match(s):
        return s
    s = re.sub(r"\s+", " ", s)
    s = s.rstrip(".")
    return s.lower()


def _values_equivalent(expected: Any, observed: Any) -> bool:
    # Strict separation between bool and int (bool subclasses int in Python!)
    if isinstance(expected, bool) or isinstance(observed, bool):
        return (
            isinstance(expected, bool)
            and isinstance(observed, bool)
            and expected is observed
        )
    if expected is None or observed is None:
        return expected is observed
    if isinstance(expected, (int, float)) and isinstance(observed, (int, float)):
        if isinstance(expected, int) and isinstance(observed, int):
            return expected == observed
        if isinstance(expected, float) and (
            math.isnan(expected) or math.isinf(expected)
        ):
            return False
        if isinstance(observed, float) and (
            math.isnan(observed) or math.isinf(observed)
        ):
            return False
        if isinstance(expected, int) and abs(expected) > 10**308:
            return False
        if isinstance(observed, int) and abs(observed) > 10**308:
            return False
        try:
            return math.isclose(
                float(expected), float(observed), rel_tol=1e-6, abs_tol=1e-9
            )
        except OverflowError:
            return False
    if isinstance(expected, str) and isinstance(observed, str):
        if expected == observed:
            return True
        return _normalize_string_loose(expected) == _normalize_string_loose(observed)
    if isinstance(expected, (list, tuple)) and isinstance(observed, (list, tuple)):
        if len(expected) != len(observed):
            return False
        return all(_values_equivalent(e, o) for e, o in zip(expected, observed))
    if isinstance(expected, Mapping) and isinstance(observed, Mapping):
        if set(expected.keys()) != set(observed.keys()):
            return False
        return all(_values_equivalent(expected[k], observed[k]) for k in expected)
    return expected == observed


def _normalize_expected_call_entry(
    entry: Mapping[str, Any],
) -> tuple[str, dict[str, list[Any]]]:
    """Normalize either ``{"name": ..., "arguments": ...}`` or BFCL ``{fn: {arg: [vals]}}``."""
    if "name" in entry and ("arguments" in entry or "args" in entry):
        fn_name = str(entry["name"])
        raw_args = entry.get("arguments")
        if raw_args is None:
            raw_args = entry.get("args") or {}
        if not isinstance(raw_args, Mapping):
            raise BenchError(
                f"expected call arguments for {fn_name!r} must be a mapping"
            )
        normalized: dict[str, list[Any]] = {}
        for k, v in raw_args.items():
            if (
                isinstance(v, Mapping)
                and set(v.keys()) == {"one_of"}
                and isinstance(v["one_of"], list)
            ):
                normalized[str(k)] = list(v["one_of"])
            else:
                normalized[str(k)] = [v]
        return fn_name, normalized

    if len(entry) == 1:
        fn_name, arg_spec = next(iter(entry.items()))
        if isinstance(arg_spec, Mapping):
            normalized = {}
            for k, v in arg_spec.items():
                if isinstance(v, list):
                    normalized[str(k)] = list(v)
                else:
                    normalized[str(k)] = [v]
            return str(fn_name), normalized

    raise BenchError(f"unrecognized BFCL expected call format: {dict(entry)!r}")


def _single_call_matches(
    expected_name: str,
    expected_args_options: Mapping[str, list[Any]],
    observed_call: Mapping[str, Any],
) -> tuple[bool, str]:
    obs_name = str(observed_call.get("name") or "")
    if not _func_names_match(expected_name, obs_name):
        return (
            False,
            "function call arguments or selection did not match expected specification",
        )

    obs_args = observed_call.get("arguments")
    if obs_args is None:
        obs_args = observed_call.get("args") or {}
    if not isinstance(obs_args, Mapping):
        return False, "observed call arguments must be a mapping"

    # Reject unexpected extra arguments not declared in expected schema
    for obs_key in obs_args:
        if obs_key not in expected_args_options:
            return (
                False,
                "function call arguments or selection did not match expected specification",
            )

    for arg_name, allowed_values in expected_args_options.items():
        if arg_name not in obs_args:
            # BFCL convention: "" or None in possible_answer list indicates optional argument
            if any(v == "" or v is None for v in allowed_values):
                continue
            return (
                False,
                "function call arguments or selection did not match expected specification",
            )

        obs_val = obs_args[arg_name]
        if not any(
            _values_equivalent(candidate, obs_val) for candidate in allowed_values
        ):
            return (
                False,
                "function call arguments or selection did not match expected specification",
            )

    return True, ""


def _bipartite_match_calls(
    expected_specs: Sequence[tuple[str, dict[str, list[Any]]]],
    observed_calls: Sequence[Mapping[str, Any]],
) -> tuple[bool, int]:
    """Exact unordered multiset matching via DFS augmenting-path bipartite matching."""
    n = len(expected_specs)
    m = len(observed_calls)
    adj: list[list[int]] = []
    for exp_name, exp_args in expected_specs:
        edges: list[int] = []
        for j, obs in enumerate(observed_calls):
            ok, _ = _single_call_matches(exp_name, exp_args, obs)
            if ok:
                edges.append(j)
        adj.append(edges)

    match_obs: list[int] = [-1] * m

    def _dfs(u: int, visited: list[bool]) -> bool:
        for v in adj[u]:
            if visited[v]:
                continue
            visited[v] = True
            if match_obs[v] == -1 or _dfs(match_obs[v], visited):
                match_obs[v] = u
                return True
        return False

    matched = 0
    for u in range(n):
        if _dfs(u, [False] * m):
            matched += 1
    return matched == n and n == m, matched


def grade_bfcl_ast_task(
    expected_calls: Sequence[Mapping[str, Any]],
    observed_calls: Sequence[Mapping[str, Any]] | str,
    *,
    mode: str = "simple",
    turns_used: int = 0,
    max_turns: int | None = None,
) -> dict[str, Any]:
    """Deterministic Python AST structural grader for BFCL v3 (simple/multiple/parallel)."""
    expected_specs = [_normalize_expected_call_entry(e) for e in expected_calls]
    if not expected_specs:
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "ungraded",
            "reason": "missing expected calls in verifier specification",
            "mode": mode,
            "matched_count": 0,
            "expected_count": 0,
            "observed_count": 0,
            "errors": ["missing_expected_calls"],
        }

    if max_turns is not None and turns_used > max_turns:
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "graded",
            "reason": f"exceeded max_turns ({turns_used} > {max_turns})",
            "mode": mode,
            "matched_count": 0,
            "expected_count": len(expected_specs),
            "observed_count": 0,
            "errors": ["max_turns_exceeded"],
        }

    parse_errors: list[str] = []
    obs_list: list[dict[str, Any]]
    if isinstance(observed_calls, str):
        try:
            obs_list = parse_python_tool_calls(observed_calls)
        except (
            ValueError,
            SyntaxError,
            RecursionError,
            MemoryError,
            OverflowError,
        ) as exc:
            return {
                "passed": False,
                "reward": 0.0,
                "grading_status": "graded",
                "reason": f"AST parse failed: {exc}",
                "mode": mode,
                "matched_count": 0,
                "expected_count": len(expected_specs),
                "observed_count": 0,
                "errors": ["ast_parse_failed"],
            }
    else:
        obs_list = []
        for item in observed_calls:
            if not isinstance(item, Mapping):
                parse_errors.append("non-mapping observed tool call")
                continue
            obs_list.append(
                {
                    "name": str(item.get("name") or ""),
                    "arguments": dict(item.get("arguments") or item.get("args") or {}),
                }
            )

    if len(obs_list) != len(expected_specs):
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "graded",
            "reason": (
                f"call count mismatch: expected {len(expected_specs)} call(s), "
                f"observed {len(obs_list)}"
            ),
            "mode": mode,
            "matched_count": 0,
            "expected_count": len(expected_specs),
            "observed_count": len(obs_list),
            "errors": parse_errors or ["call_count_mismatch"],
        }

    try:
        if mode in ("parallel", "parallel_multiple") or len(expected_specs) > 1:
            passed, matched_count = _bipartite_match_calls(expected_specs, obs_list)
            if passed:
                return {
                    "passed": True,
                    "reward": 1.0,
                    "grading_status": "graded",
                    "reason": f"matched all {matched_count} parallel AST tool calls",
                    "mode": mode,
                    "matched_count": matched_count,
                    "expected_count": len(expected_specs),
                    "observed_count": len(obs_list),
                    "errors": [],
                }
            return {
                "passed": False,
                "reward": 0.0,
                "grading_status": "graded",
                "reason": (
                    f"parallel AST mismatch: matched {matched_count}/{len(expected_specs)} calls"
                ),
                "mode": mode,
                "matched_count": matched_count,
                "expected_count": len(expected_specs),
                "observed_count": len(obs_list),
                "errors": ["parallel_call_mismatch"],
            }

        exp_name, exp_args = expected_specs[0]
        ok, err = _single_call_matches(exp_name, exp_args, obs_list[0])
        if ok:
            return {
                "passed": True,
                "reward": 1.0,
                "grading_status": "graded",
                "reason": f"AST call matched ({mode})",
                "mode": mode,
                "matched_count": 1,
                "expected_count": 1,
                "observed_count": 1,
                "errors": [],
            }
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "graded",
            "reason": err
            or "function call arguments or selection did not match expected specification",
            "mode": mode,
            "matched_count": 0,
            "expected_count": 1,
            "observed_count": 1,
            "errors": ["ast_mismatch"],
        }
    except (RecursionError, MemoryError, OverflowError, ValueError, SyntaxError) as exc:
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "graded",
            "reason": f"AST structural comparison failed safely: {exc}",
            "mode": mode,
            "matched_count": 0,
            "expected_count": len(expected_specs),
            "observed_count": len(obs_list),
            "errors": ["ast_comparison_bounds_exceeded"],
        }


# --- Stateful Multi-Turn Virtual Filesystem & Ticket API Simulator -------------------


MULTI_TURN_TOOL_SCHEMAS: tuple[dict[str, Any], ...] = (
    _openai_tool(
        "cd",
        "Change the current working directory inside the virtual filesystem.",
        {"path": {"type": "string", "description": "Target directory path."}},
        required=("path",),
    ),
    _openai_tool(
        "ls",
        "List files and subdirectories in a virtual directory.",
        {
            "path": {"type": "string", "description": "Directory path (default '.')."},
            "all": {"type": "boolean", "description": "Include dotfiles."},
        },
    ),
    _openai_tool(
        "mkdir",
        "Create a directory in the virtual filesystem.",
        {
            "path": {"type": "string", "description": "Directory path to create."},
            "parents": {
                "type": "boolean",
                "description": "Create parent dirs as needed.",
            },
        },
        required=("path",),
    ),
    _openai_tool(
        "touch",
        "Create an empty file if it does not exist.",
        {"path": {"type": "string", "description": "File path to touch."}},
        required=("path",),
    ),
    _openai_tool(
        "mv",
        "Move or rename a file or directory.",
        {
            "src": {"type": "string", "description": "Source path."},
            "dst": {"type": "string", "description": "Destination path."},
        },
        required=("src", "dst"),
    ),
    _openai_tool(
        "rm",
        "Remove a file or directory.",
        {
            "path": {"type": "string", "description": "Path to remove."},
            "recursive": {
                "type": "boolean",
                "description": "Recursively remove directories.",
            },
        },
        required=("path",),
    ),
    _openai_tool(
        "cat",
        "Read and return the contents of a file.",
        {"path": {"type": "string", "description": "File path to read."}},
        required=("path",),
    ),
    _openai_tool(
        "echo",
        "Return text or write/append text to a file.",
        {
            "content": {"type": "string", "description": "Text content."},
            "path": {"type": "string", "description": "Optional target file path."},
            "append": {
                "type": "boolean",
                "description": "Append instead of overwrite.",
            },
        },
        required=("content",),
    ),
    _openai_tool(
        "grep",
        "Search lines matching a regex pattern in a file or directory.",
        {
            "pattern": {"type": "string", "description": "Regex pattern to match."},
            "path": {
                "type": "string",
                "description": "File or directory path (default '.').",
            },
        },
        required=("pattern",),
    ),
    _openai_tool(
        "find",
        "Find files and directories under a root path.",
        {
            "path": {"type": "string", "description": "Starting path (default '.')."},
            "name": {
                "type": "string",
                "description": "Optional substring or glob filter.",
            },
        },
    ),
    _openai_tool(
        "wc",
        "Count lines, words, and characters in a file.",
        {"path": {"type": "string", "description": "File path."}},
        required=("path",),
    ),
    _openai_tool(
        "sort",
        "Return sorted lines of a file.",
        {
            "path": {"type": "string", "description": "File path."},
            "reverse": {"type": "boolean", "description": "Sort in descending order."},
            "unique": {"type": "boolean", "description": "Deduplicate sorted lines."},
        },
        required=("path",),
    ),
    _openai_tool(
        "create_ticket",
        "Create a support/engineering issue ticket in the in-memory tracker.",
        {
            "title": {"type": "string", "description": "Ticket title."},
            "priority": {
                "type": "string",
                "enum": ["low", "medium", "high", "critical"],
            },
            "assignee": {
                "type": "string",
                "description": "Optional assignee username.",
            },
            "description": {"type": "string", "description": "Optional ticket body."},
        },
        required=("title",),
    ),
    _openai_tool(
        "update_ticket",
        "Update status, priority, assignee, or add a comment on an existing ticket.",
        {
            "ticket_id": {"type": "string", "description": "Ticket ID (e.g. TKT-101)."},
            "status": {
                "type": "string",
                "enum": ["open", "in_progress", "resolved", "closed"],
            },
            "priority": {
                "type": "string",
                "enum": ["low", "medium", "high", "critical"],
            },
            "assignee": {"type": "string"},
            "comment": {"type": "string"},
        },
        required=("ticket_id",),
    ),
    _openai_tool(
        "get_ticket",
        "Retrieve full details of a ticket by ID.",
        {"ticket_id": {"type": "string", "description": "Ticket ID."}},
        required=("ticket_id",),
    ),
)


class VirtualMultiTurnWorkspace:
    """Isolated in-memory POSIX virtual filesystem + ticket API simulator."""

    def __init__(self, initial_state: Mapping[str, Any] | None = None) -> None:
        raw = copy.deepcopy(dict(initial_state or {}))
        self.cwd: str = self._norm_abs(str(raw.get("cwd") or "/workspace"))
        dirs: set[str] = {"/", self.cwd}
        for d in raw.get("dirs") or ():
            self._add_dir_with_parents(dirs, self._norm_abs(str(d)))
        self.files: dict[str, str] = {}
        for p, content in (raw.get("files") or {}).items():
            norm_p = self._norm_abs(str(p))
            self._add_dir_with_parents(dirs, posixpath.dirname(norm_p))
            self.files[norm_p] = str(content)
        self.dirs: set[str] = dirs
        self.tickets: dict[str, dict[str, Any]] = {
            str(k): copy.deepcopy(dict(v))
            for k, v in (raw.get("tickets") or {}).items()
        }
        self.next_ticket_id: int = int(raw.get("next_ticket_id", 101))

    @staticmethod
    def _norm_abs(path: str) -> str:
        cleaned = path.replace("\\", "/").strip() or "/"
        if not cleaned.startswith("/"):
            cleaned = "/" + cleaned
        norm = posixpath.normpath(cleaned)
        return "/" if not norm.startswith("/") else norm

    @staticmethod
    def _add_dir_with_parents(dirs: set[str], path: str) -> None:
        cur = path
        while True:
            dirs.add(cur)
            if cur == "/":
                break
            parent = posixpath.dirname(cur)
            if parent == cur:
                break
            cur = parent

    def resolve(self, path: str | None) -> str:
        if not path or path == ".":
            return self.cwd
        raw = str(path).replace("\\", "/").strip()
        if raw.startswith("/"):
            return self._norm_abs(raw)
        return self._norm_abs(posixpath.join(self.cwd, raw))

    def snapshot(self) -> dict[str, Any]:
        return {
            "cwd": self.cwd,
            "dirs": sorted(self.dirs),
            "files": {k: self.files[k] for k in sorted(self.files)},
            "tickets": {
                k: copy.deepcopy(self.tickets[k]) for k in sorted(self.tickets)
            },
        }

    def execute(self, tool_name: str, arguments: Mapping[str, Any]) -> tuple[str, bool]:
        args = dict(arguments)
        handler = getattr(self, f"_tool_{tool_name}", None)
        if handler is None:
            return json.dumps({"error": f"unknown tool {tool_name!r}"}), True
        try:
            res = handler(**args)
            return (
                res if isinstance(res, str) else json.dumps(res, sort_keys=True)
            ), False
        except (
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            ZeroDivisionError,
            re.error,
        ) as exc:
            return json.dumps({"error": str(exc)}), True

    def _tool_cd(self, path: str) -> str:
        target = self.resolve(path)
        if target not in self.dirs:
            raise ValueError(f"directory not found: {target}")
        self.cwd = target
        return json.dumps({"cwd": self.cwd})

    def _tool_ls(self, path: str = ".", all: bool = False) -> str:
        target = self.resolve(path)
        if target in self.files:
            return json.dumps({"entries": [posixpath.basename(target)]})
        if target not in self.dirs:
            raise ValueError(f"directory not found: {target}")
        entries: set[str] = set()
        for d in self.dirs:
            if d != target and posixpath.dirname(d) == target:
                name = posixpath.basename(d)
                if all or not name.startswith("."):
                    entries.add(name + "/")
        for f in self.files:
            if posixpath.dirname(f) == target:
                name = posixpath.basename(f)
                if all or not name.startswith("."):
                    entries.add(name)
        return json.dumps({"path": target, "entries": sorted(entries)})

    def _tool_mkdir(self, path: str, parents: bool = True) -> str:
        target = self.resolve(path)
        if target in self.files:
            raise ValueError(f"file exists at {target}")
        parent = posixpath.dirname(target)
        if not parents and parent not in self.dirs:
            raise ValueError(f"parent directory does not exist: {parent}")
        self._add_dir_with_parents(self.dirs, target)
        return json.dumps({"created": target})

    def _tool_touch(self, path: str) -> str:
        target = self.resolve(path)
        if target in self.dirs:
            raise ValueError(f"path is a directory: {target}")
        parent = posixpath.dirname(target)
        if parent not in self.dirs:
            raise ValueError(f"parent directory does not exist: {parent}")
        self.files.setdefault(target, "")
        return json.dumps({"touched": target})

    def _tool_mv(self, src: str, dst: str) -> str:
        src_p = self.resolve(src)
        dst_p = self.resolve(dst)
        if src_p in self.files:
            if dst_p in self.dirs:
                dst_p = self._norm_abs(posixpath.join(dst_p, posixpath.basename(src_p)))
            parent = posixpath.dirname(dst_p)
            if parent not in self.dirs:
                raise ValueError(f"destination parent directory missing: {parent}")
            self.files[dst_p] = self.files.pop(src_p)
            return json.dumps({"moved": {"src": src_p, "dst": dst_p}})
        if src_p in self.dirs and src_p != "/":
            if dst_p in self.dirs:
                dst_p = self._norm_abs(posixpath.join(dst_p, posixpath.basename(src_p)))
            parent = posixpath.dirname(dst_p)
            if parent not in self.dirs:
                raise ValueError(f"destination parent directory missing: {parent}")
            prefix = src_p + "/"
            moved_dirs = [
                d for d in list(self.dirs) if d == src_p or d.startswith(prefix)
            ]
            for d in moved_dirs:
                self.dirs.remove(d)
                suffix = d[len(src_p) :]
                self.dirs.add(self._norm_abs(dst_p + suffix))
            moved_files = [f for f in list(self.files) if f.startswith(prefix)]
            for f in moved_files:
                suffix = f[len(src_p) :]
                self.files[self._norm_abs(dst_p + suffix)] = self.files.pop(f)
            return json.dumps({"moved": {"src": src_p, "dst": dst_p}})
        raise ValueError(f"source path not found: {src_p}")

    def _tool_rm(self, path: str, recursive: bool = False) -> str:
        target = self.resolve(path)
        if target == "/":
            raise ValueError("refusing to remove root directory '/'")
        if target in self.files:
            del self.files[target]
            return json.dumps({"removed": target})
        if target in self.dirs:
            prefix = target + "/"
            children_dirs = [d for d in self.dirs if d.startswith(prefix)]
            children_files = [f for f in self.files if f.startswith(prefix)]
            if (children_dirs or children_files) and not recursive:
                raise ValueError(f"directory not empty (pass recursive=True): {target}")
            for f in children_files:
                del self.files[f]
            for d in children_dirs:
                self.dirs.discard(d)
            self.dirs.discard(target)
            return json.dumps({"removed": target})
        raise ValueError(f"path not found: {target}")

    def _tool_cat(self, path: str) -> str:
        target = self.resolve(path)
        if target not in self.files:
            raise ValueError(f"file not found: {target}")
        return self.files[target]

    def _tool_echo(
        self, content: str, path: str | None = None, append: bool = False
    ) -> str:
        text = str(content)
        if path is None:
            return text
        target = self.resolve(path)
        if target in self.dirs:
            raise ValueError(f"cannot write file over directory: {target}")
        parent = posixpath.dirname(target)
        if parent not in self.dirs:
            raise ValueError(f"parent directory does not exist: {parent}")
        if append and target in self.files:
            existing = self.files[target]
            sep = "\n" if existing and not existing.endswith("\n") else ""
            self.files[target] = existing + sep + text
        else:
            self.files[target] = text
        return json.dumps({"written": target, "bytes": len(self.files[target])})

    def _tool_grep(self, pattern: str, path: str = ".") -> str:
        pat = str(pattern)
        if len(pat) > MAX_GREP_PATTERN_CHARS:
            raise ValueError(
                f"regex pattern exceeds maximum length ({MAX_GREP_PATTERN_CHARS} chars)"
            )
        target = self.resolve(path)
        targets: list[str] = []
        if target in self.files:
            targets.append(target)
        elif target in self.dirs:
            prefix = "/" if target == "/" else target + "/"
            targets = sorted(f for f in self.files if f.startswith(prefix))
        else:
            raise ValueError(f"path not found: {target}")

        # Fast literal substring path when pattern contains zero regex metacharacters
        if not any(ch in _REGEX_METACHARS for ch in pat):
            matches: list[dict[str, Any]] = []
            approx_bytes = 32
            truncated = False
            for fpath in targets:
                for lineno, line in enumerate(self.files[fpath].splitlines(), start=1):
                    if pat in line:
                        entry = {"path": fpath, "line": lineno, "text": line[:1024]}
                        entry_len = len(fpath) + len(entry["text"]) + 40
                        if approx_bytes + entry_len > MAX_GREP_OUTPUT_BYTES:
                            truncated = True
                            break
                        matches.append(entry)
                        approx_bytes += entry_len
                if truncated:
                    break
            payload: dict[str, Any] = {"matches": matches}
            if truncated:
                payload["truncated"] = True
            return json.dumps(payload)

        # Validate regex syntax before spawning isolated timeout-bounded subprocess
        try:
            re.compile(pat)
        except re.error as exc:
            raise ValueError(f"invalid regex pattern: {exc}") from exc

        req_bytes = json.dumps(
            {
                "pattern": pat,
                "files": {f: self.files[f] for f in targets},
                "max_bytes": MAX_GREP_OUTPUT_BYTES,
            }
        ).encode("utf-8")
        safe_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(
                [sys.executable, "-I", "-c", _GREP_REGEX_WORKER_SCRIPT],
                env=safe_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            try:
                stdout_bytes, _stderr_bytes = proc.communicate(
                    input=req_bytes, timeout=GREP_REGEX_TIMEOUT_SECONDS
                )
            except subprocess.TimeoutExpired as exc:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
                raise ValueError("Error: grep regex pattern timed out") from exc
        except OSError as exc:
            raise ValueError(f"grep subprocess failed: {exc}") from exc
        finally:
            if proc is not None and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass

        if proc.returncode != 0:
            raise ValueError("grep regex execution failed")
        return stdout_bytes[: MAX_GREP_OUTPUT_BYTES + 4096].decode(
            "utf-8", errors="replace"
        )

    def _tool_find(self, path: str = ".", name: str | None = None) -> str:
        target = self.resolve(path)
        if target not in self.dirs and target not in self.files:
            raise ValueError(f"path not found: {target}")
        prefix = "/" if target == "/" else target + "/"
        found: list[str] = []
        for candidate in sorted(self.dirs | set(self.files.keys())):
            if candidate == target or candidate.startswith(prefix):
                if name is None or name in posixpath.basename(candidate):
                    found.append(candidate)
        return json.dumps({"paths": found})

    def _tool_wc(self, path: str) -> str:
        target = self.resolve(path)
        if target not in self.files:
            raise ValueError(f"file not found: {target}")
        text = self.files[target]
        return json.dumps(
            {
                "path": target,
                "lines": len(text.splitlines()),
                "words": len(text.split()),
                "chars": len(text),
            }
        )

    def _tool_sort(self, path: str, reverse: bool = False, unique: bool = False) -> str:
        target = self.resolve(path)
        if target not in self.files:
            raise ValueError(f"file not found: {target}")
        lines = self.files[target].splitlines()
        if unique:
            lines = list(dict.fromkeys(lines))
        lines = sorted(lines, reverse=bool(reverse))
        return "\n".join(lines)

    def _tool_create_ticket(
        self,
        title: str,
        priority: str = "medium",
        assignee: str | None = None,
        description: str = "",
    ) -> str:
        if not str(title).strip():
            raise ValueError("title must be non-empty")
        if priority not in {"low", "medium", "high", "critical"}:
            raise ValueError(f"invalid priority {priority!r}")
        tid = f"TKT-{self.next_ticket_id}"
        self.next_ticket_id += 1
        record = {
            "id": tid,
            "title": str(title).strip(),
            "status": "open",
            "priority": priority,
            "assignee": str(assignee) if assignee is not None else None,
            "description": str(description),
            "comments": [],
        }
        self.tickets[tid] = record
        return json.dumps(record, sort_keys=True)

    def _tool_update_ticket(
        self,
        ticket_id: str,
        status: str | None = None,
        priority: str | None = None,
        assignee: str | None = None,
        comment: str | None = None,
    ) -> str:
        tid = str(ticket_id)
        if tid not in self.tickets:
            raise ValueError(f"ticket not found: {tid}")
        rec = self.tickets[tid]
        if status is not None:
            if status not in {"open", "in_progress", "resolved", "closed"}:
                raise ValueError(f"invalid status {status!r}")
            rec["status"] = status
        if priority is not None:
            if priority not in {"low", "medium", "high", "critical"}:
                raise ValueError(f"invalid priority {priority!r}")
            rec["priority"] = priority
        if assignee is not None:
            rec["assignee"] = str(assignee)
        if comment is not None:
            rec.setdefault("comments", []).append(str(comment))
        return json.dumps(rec, sort_keys=True)

    def _tool_get_ticket(self, ticket_id: str) -> str:
        tid = str(ticket_id)
        if tid not in self.tickets:
            raise ValueError(f"ticket not found: {tid}")
        return json.dumps(self.tickets[tid], sort_keys=True)


def _normalize_fs_content(content: str) -> str:
    return "\n".join(line.rstrip() for line in str(content).strip().splitlines())


def grade_bfcl_multi_turn_state_task(
    expected_state: Mapping[str, Any],
    actual_state: Mapping[str, Any],
    *,
    required_calls: Sequence[Mapping[str, Any]] | None = None,
    observed_calls: Sequence[Mapping[str, Any]] | None = None,
    turns_used: int = 0,
    max_turns: int | None = None,
) -> dict[str, Any]:
    """Deterministic final-state diff grader for BFCL v3 multi-turn tasks."""
    has_state_checks = bool(
        expected_state
        and any(k in expected_state for k in ("cwd", "dirs", "files", "tickets"))
    )
    has_call_checks = bool(required_calls)
    if not has_state_checks and not has_call_checks:
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "ungraded",
            "reason": "missing expected state and required calls in verifier specification",
            "diffs": ["missing_verifier_expectations"],
            "checked_keys": [],
        }

    if max_turns is not None and turns_used > max_turns:
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "graded",
            "reason": f"exceeded max_turns ({turns_used} > {max_turns})",
            "diffs": ["max_turns_exceeded"],
            "checked_keys": [],
        }

    diffs: list[str] = []
    checked: list[str] = []

    if "cwd" in expected_state:
        checked.append("cwd")
        if str(actual_state.get("cwd") or "") != str(expected_state["cwd"]):
            diffs.append("cwd_mismatch")

    if "dirs" in expected_state:
        checked.append("dirs")
        exp_dirs = set(str(d) for d in expected_state["dirs"])
        act_dirs = set(str(d) for d in (actual_state.get("dirs") or ()))
        if exp_dirs != act_dirs:
            diffs.append("dirs_mismatch")

    if "files" in expected_state:
        checked.append("files")
        exp_files = {
            str(k): _normalize_fs_content(v)
            for k, v in (expected_state["files"] or {}).items()
        }
        act_files = {
            str(k): _normalize_fs_content(v)
            for k, v in (actual_state.get("files") or {}).items()
        }
        if exp_files != act_files:
            missing = sorted(set(exp_files) - set(act_files))
            extra = sorted(set(act_files) - set(exp_files))
            changed = sorted(
                k
                for k in (set(exp_files) & set(act_files))
                if exp_files[k] != act_files[k]
            )
            if missing:
                diffs.append(f"missing_files:{len(missing)}")
            if extra:
                diffs.append(f"unexpected_files:{len(extra)}")
            if changed:
                diffs.append(f"file_content_mismatch:{len(changed)}")

    if "tickets" in expected_state:
        checked.append("tickets")
        exp_tickets = expected_state["tickets"] or {}
        act_tickets = actual_state.get("tickets") or {}
        if set(exp_tickets.keys()) != set(act_tickets.keys()):
            diffs.append("ticket_ids_mismatch")
        else:
            ticket_mismatch = False
            for tid, exp_rec in exp_tickets.items():
                act_rec = act_tickets.get(tid) or {}
                for field_name, exp_val in exp_rec.items():
                    if not _values_equivalent(exp_val, act_rec.get(field_name)):
                        ticket_mismatch = True
                        break
                if ticket_mismatch:
                    break
            if ticket_mismatch:
                diffs.append("ticket_state_mismatch")

    if required_calls:
        checked.append("required_calls")
        obs = list(observed_calls or ())
        missing_req = False
        for req in required_calls:
            req_name, req_args = _normalize_expected_call_entry(req)
            matched = any(
                (not c.get("error")) and _single_call_matches(req_name, req_args, c)[0]
                for c in obs
            )
            if not matched:
                missing_req = True
                break
        if missing_req:
            diffs.append("missing_required_call")

    passed = len(diffs) == 0
    if passed:
        reason = "multi-turn final state matched"
    elif "missing_required_call" in diffs and len(diffs) == 1:
        reason = "missing required tool call(s)"
    else:
        reason = "final workspace or ticket state did not match expected state"
    return {
        "passed": passed,
        "reward": 1.0 if passed else 0.0,
        "grading_status": "graded",
        "reason": reason,
        "diffs": diffs,
        "checked_keys": checked,
    }


# --- ToolBench Deterministic Mock REST/Tool API Executor -----------------------------


TOOLBENCH_TOOL_SCHEMAS: tuple[dict[str, Any], ...] = (
    _openai_tool(
        "search_flights",
        "Search available flights between origin and destination airports on a given date.",
        {
            "origin": {
                "type": "string",
                "description": "3-letter IATA origin code (e.g. SFO).",
            },
            "destination": {
                "type": "string",
                "description": "3-letter IATA destination code (e.g. JFK).",
            },
            "date": {"type": "string", "description": "Departure date YYYY-MM-DD."},
            "max_price": {
                "type": "number",
                "description": "Optional maximum fare in USD.",
            },
        },
        required=("origin", "destination", "date"),
    ),
    _openai_tool(
        "book_flight",
        "Book a flight reservation by flight ID.",
        {
            "flight_id": {"type": "string"},
            "passenger_name": {"type": "string"},
            "seat_class": {"type": "string", "enum": ["economy", "business", "first"]},
        },
        required=("flight_id", "passenger_name"),
    ),
    _openai_tool(
        "get_weather_forecast",
        "Retrieve deterministic multi-day weather forecast for a city.",
        {
            "city": {"type": "string"},
            "days": {"type": "integer", "minimum": 1, "maximum": 7},
        },
        required=("city",),
    ),
    _openai_tool(
        "convert_currency",
        "Convert a monetary amount between ISO-4217 currencies.",
        {
            "amount": {"type": "number"},
            "from_currency": {"type": "string"},
            "to_currency": {"type": "string"},
        },
        required=("amount", "from_currency", "to_currency"),
    ),
    _openai_tool(
        "lookup_stock_quote",
        "Look up current market quote for a stock ticker symbol.",
        {"symbol": {"type": "string"}},
        required=("symbol",),
    ),
    _openai_tool(
        "search_products",
        "Search the e-commerce product catalog.",
        {
            "query": {"type": "string"},
            "category": {"type": "string"},
            "max_price": {"type": "number"},
        },
        required=("query",),
    ),
    _openai_tool(
        "create_order",
        "Place a product order from the catalog.",
        {
            "product_id": {"type": "string"},
            "quantity": {"type": "integer", "minimum": 1},
            "shipping_address": {"type": "string"},
        },
        required=("product_id", "quantity", "shipping_address"),
    ),
    _openai_tool(
        "send_notification",
        "Send an email or SMS notification to a recipient.",
        {
            "recipient": {"type": "string"},
            "subject": {"type": "string"},
            "message": {"type": "string"},
            "channel": {"type": "string", "enum": ["email", "sms"]},
        },
        required=("recipient", "subject", "message"),
    ),
)

_DEFAULT_TOOLBENCH_STATE: dict[str, Any] = {
    "flights": [
        {
            "flight_id": "FL-101",
            "origin": "SFO",
            "destination": "JFK",
            "date": "2025-07-15",
            "airline": "Pacific Air",
            "price_usd": 320.0,
            "seats_available": 12,
        },
        {
            "flight_id": "FL-102",
            "origin": "SFO",
            "destination": "JFK",
            "date": "2025-07-15",
            "airline": "Continental Jet",
            "price_usd": 495.0,
            "seats_available": 6,
        },
        {
            "flight_id": "FL-205",
            "origin": "LAX",
            "destination": "NRT",
            "date": "2025-08-01",
            "airline": "Nippon Sky",
            "price_usd": 840.0,
            "seats_available": 9,
        },
    ],
    "weather": {
        "new york": [
            {"day": 1, "condition": "Sunny", "high_c": 28, "low_c": 20},
            {"day": 2, "condition": "Partly Cloudy", "high_c": 26, "low_c": 19},
            {"day": 3, "condition": "Light Rain", "high_c": 23, "low_c": 17},
        ],
        "tokyo": [
            {"day": 1, "condition": "Humid", "high_c": 31, "low_c": 24},
            {"day": 2, "condition": "Clear", "high_c": 30, "low_c": 23},
            {"day": 3, "condition": "Showers", "high_c": 27, "low_c": 22},
        ],
        "london": [
            {"day": 1, "condition": "Overcast", "high_c": 20, "low_c": 13},
            {"day": 2, "condition": "Rain", "high_c": 18, "low_c": 12},
            {"day": 3, "condition": "Sunny Intervals", "high_c": 21, "low_c": 14},
        ],
    },
    "fx_rates_usd": {
        "USD": 1.0,
        "EUR": 0.92,
        "GBP": 0.79,
        "JPY": 155.0,
        "INR": 84.0,
    },
    "stocks": {
        "NVDA": {"symbol": "NVDA", "price_usd": 132.5, "change_pct": 2.4},
        "AAPL": {"symbol": "AAPL", "price_usd": 224.0, "change_pct": 0.8},
        "MSFT": {"symbol": "MSFT", "price_usd": 448.2, "change_pct": -0.3},
    },
    "products": [
        {
            "product_id": "PRD-10",
            "name": "Ergonomic Mechanical Keyboard",
            "category": "electronics",
            "price_usd": 129.0,
            "in_stock": 25,
        },
        {
            "product_id": "PRD-20",
            "name": "USB-C 4K Docking Station",
            "category": "electronics",
            "price_usd": 189.0,
            "in_stock": 14,
        },
        {
            "product_id": "PRD-30",
            "name": "Noise-Canceling Studio Headphones",
            "category": "audio",
            "price_usd": 249.0,
            "in_stock": 8,
        },
    ],
    "bookings": [],
    "orders": [],
    "notifications": [],
}


class ToolBenchMockExecutor:
    """Deterministic schema-validated REST API mock runtime for ToolBench tasks."""

    def __init__(self, initial_state: Mapping[str, Any] | None = None) -> None:
        base = copy.deepcopy(_DEFAULT_TOOLBENCH_STATE)
        if initial_state:
            for k, v in initial_state.items():
                base[k] = copy.deepcopy(v)
        self.state: dict[str, Any] = base

    def snapshot(self) -> dict[str, Any]:
        return {
            "bookings": copy.deepcopy(self.state.get("bookings", [])),
            "orders": copy.deepcopy(self.state.get("orders", [])),
            "notifications": copy.deepcopy(self.state.get("notifications", [])),
        }

    def execute(self, tool_name: str, arguments: Mapping[str, Any]) -> tuple[str, bool]:
        handler = getattr(self, f"_api_{tool_name}", None)
        if handler is None:
            return json.dumps({"error": f"unknown ToolBench API {tool_name!r}"}), True
        try:
            res = handler(**dict(arguments))
            return json.dumps(res, sort_keys=True), False
        except (ValueError, TypeError, KeyError, IndexError, ZeroDivisionError) as exc:
            return json.dumps({"error": str(exc)}), True

    def _api_search_flights(
        self,
        origin: str,
        destination: str,
        date: str,
        max_price: float | None = None,
    ) -> dict[str, Any]:
        orig = str(origin).strip().upper()
        dest = str(destination).strip().upper()
        if len(orig) != 3 or len(dest) != 3:
            raise ValueError("origin and destination must be 3-letter IATA codes")
        matches = [
            f
            for f in self.state["flights"]
            if f["origin"] == orig
            and f["destination"] == dest
            and f["date"] == str(date).strip()
            and (max_price is None or float(f["price_usd"]) <= float(max_price))
        ]
        return {"flights": matches, "count": len(matches)}

    def _api_book_flight(
        self,
        flight_id: str,
        passenger_name: str,
        seat_class: str = "economy",
    ) -> dict[str, Any]:
        if seat_class not in {"economy", "business", "first"}:
            raise ValueError(f"invalid seat_class {seat_class!r}")
        if not str(passenger_name).strip():
            raise ValueError("passenger_name must be non-empty")
        flight = next(
            (f for f in self.state["flights"] if f["flight_id"] == str(flight_id)),
            None,
        )
        if flight is None:
            raise ValueError(f"flight not found: {flight_id}")
        if int(flight["seats_available"]) <= 0:
            raise ValueError(f"no seats available on {flight_id}")
        flight["seats_available"] = int(flight["seats_available"]) - 1
        booking_id = f"BK-{len(self.state['bookings']) + 1:03d}"
        record = {
            "booking_id": booking_id,
            "flight_id": flight["flight_id"],
            "passenger_name": str(passenger_name).strip(),
            "seat_class": seat_class,
            "price_usd": float(flight["price_usd"]),
            "status": "confirmed",
        }
        self.state["bookings"].append(record)
        return record

    def _api_get_weather_forecast(self, city: str, days: int = 3) -> dict[str, Any]:
        if not isinstance(days, int) or isinstance(days, bool) or not (1 <= days <= 7):
            raise ValueError("days must be an integer between 1 and 7")
        key = str(city).strip().lower()
        forecast = self.state["weather"].get(key)
        if forecast is None:
            raise ValueError(f"weather data unavailable for city {city!r}")
        return {"city": str(city).strip(), "forecast": forecast[:days]}

    def _api_convert_currency(
        self, amount: float, from_currency: str, to_currency: str
    ) -> dict[str, Any]:
        if (
            isinstance(amount, bool)
            or not isinstance(amount, (int, float))
            or amount < 0
        ):
            raise ValueError("amount must be a non-negative number")
        rates = self.state["fx_rates_usd"]
        src = str(from_currency).strip().upper()
        dst = str(to_currency).strip().upper()
        if src not in rates or dst not in rates:
            raise ValueError(f"unsupported currency pair {src}->{dst}")
        usd_amt = float(amount) / float(rates[src])
        converted = round(usd_amt * float(rates[dst]), 2)
        return {
            "amount": float(amount),
            "from_currency": src,
            "to_currency": dst,
            "converted_amount": converted,
        }

    def _api_lookup_stock_quote(self, symbol: str) -> dict[str, Any]:
        sym = str(symbol).strip().upper()
        quote = self.state["stocks"].get(sym)
        if quote is None:
            raise ValueError(f"unknown ticker symbol {symbol!r}")
        return copy.deepcopy(quote)

    def _api_search_products(
        self,
        query: str,
        category: str | None = None,
        max_price: float | None = None,
    ) -> dict[str, Any]:
        q = str(query).strip().lower()
        matches = []
        for p in self.state["products"]:
            if q and q not in p["name"].lower() and q not in p["category"].lower():
                continue
            if category and p["category"].lower() != str(category).strip().lower():
                continue
            if max_price is not None and float(p["price_usd"]) > float(max_price):
                continue
            matches.append(copy.deepcopy(p))
        return {"products": matches, "count": len(matches)}

    def _api_create_order(
        self, product_id: str, quantity: int, shipping_address: str
    ) -> dict[str, Any]:
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
            raise ValueError("quantity must be a positive integer")
        if not str(shipping_address).strip():
            raise ValueError("shipping_address must be non-empty")
        prod = next(
            (p for p in self.state["products"] if p["product_id"] == str(product_id)),
            None,
        )
        if prod is None:
            raise ValueError(f"product not found: {product_id}")
        if int(prod["in_stock"]) < quantity:
            raise ValueError(f"insufficient stock for {product_id}")
        prod["in_stock"] = int(prod["in_stock"]) - quantity
        order_id = f"ORD-{len(self.state['orders']) + 1:03d}"
        record = {
            "order_id": order_id,
            "product_id": prod["product_id"],
            "quantity": quantity,
            "total_usd": round(float(prod["price_usd"]) * quantity, 2),
            "shipping_address": str(shipping_address).strip(),
            "status": "placed",
        }
        self.state["orders"].append(record)
        return record

    def _api_send_notification(
        self,
        recipient: str,
        subject: str,
        message: str,
        channel: str = "email",
    ) -> dict[str, Any]:
        if channel not in {"email", "sms"}:
            raise ValueError(f"invalid notification channel {channel!r}")
        if not str(recipient).strip() or not str(message).strip():
            raise ValueError("recipient and message must be non-empty")
        record = {
            "notification_id": f"NTF-{len(self.state['notifications']) + 1:03d}",
            "recipient": str(recipient).strip(),
            "subject": str(subject).strip(),
            "message": str(message).strip(),
            "channel": channel,
            "status": "sent",
        }
        self.state["notifications"].append(record)
        return record


def grade_toolbench_exec_task(
    expected_calls: Sequence[Mapping[str, Any]],
    observed_calls: Sequence[Mapping[str, Any]],
    *,
    expected_state: Mapping[str, Any] | None = None,
    actual_state: Mapping[str, Any] | None = None,
    expected_outputs: Sequence[str] = (),
    agent_messages: Sequence[str] = (),
    turns_used: int = 0,
    max_turns: int | None = None,
) -> dict[str, Any]:
    """Deterministic API execution, state, and response grader for ToolBench G1-G3."""
    if not expected_calls and not expected_state and not expected_outputs:
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "ungraded",
            "reason": "missing expectations in ToolBench verifier specification",
            "errors": ["missing_verifier_expectations"],
        }

    if max_turns is not None and turns_used > max_turns:
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "graded",
            "reason": f"exceeded max_turns ({turns_used} > {max_turns})",
            "errors": ["max_turns_exceeded"],
        }

    errors: list[str] = []
    successful_calls = [c for c in observed_calls if not c.get("error")]

    call_mismatch = False
    for exp in expected_calls:
        exp_name, exp_args = _normalize_expected_call_entry(exp)
        matched = any(
            _single_call_matches(exp_name, exp_args, obs)[0] for obs in successful_calls
        )
        if not matched:
            call_mismatch = True
            break
    if call_mismatch:
        errors.append("call_mismatch")

    if expected_state is not None:
        act = actual_state or {}
        state_mismatch = False
        for key, exp_records in expected_state.items():
            act_records = act.get(key) or []
            if len(act_records) < len(exp_records):
                state_mismatch = True
                break
            for exp_rec in exp_records:
                found = any(
                    all(
                        _values_equivalent(val, cand.get(field))
                        for field, val in exp_rec.items()
                    )
                    for cand in act_records
                )
                if not found:
                    state_mismatch = True
                    break
            if state_mismatch:
                break
        if state_mismatch:
            errors.append("state_mismatch")

    if expected_outputs:
        joined = "\n".join(str(m) for m in agent_messages).lower()
        for snippet in expected_outputs:
            if str(snippet).lower() not in joined:
                errors.append("missing_expected_output_token")
                break

    passed = len(errors) == 0
    return {
        "passed": passed,
        "reward": 1.0 if passed else 0.0,
        "grading_status": "graded",
        "reason": (
            "all ToolBench API calls and state assertions passed"
            if passed
            else "function call arguments or selection did not match expected specification"
        ),
        "errors": errors,
    }


# --- Bundled Canonical Reference Suites (≥6 Tasks Each + Dedicated KF Controls) ------


def _bundled_bfcl_simple_tasks() -> list[dict[str, Any]]:
    t_triangle = _openai_tool(
        "calculate_triangle_area",
        "Calculate the area of a triangle given its base and height.",
        {
            "base": {"type": "number", "description": "Base length."},
            "height": {"type": "number", "description": "Height length."},
        },
        required=("base", "height"),
    )
    t_weather = _openai_tool(
        "get_current_weather",
        "Get current weather conditions for a city.",
        {
            "location": {"type": "string", "description": "City name or City, State."},
            "unit": {"type": "string", "enum": ["celsius", "fahrenheit"]},
        },
        required=("location",),
    )
    t_compound = _openai_tool(
        "compute_compound_interest",
        "Compute compound interest final amount.",
        {
            "principal": {"type": "number"},
            "annual_rate": {"type": "number"},
            "years": {"type": "integer"},
            "compounds_per_year": {"type": "integer"},
        },
        required=("principal", "annual_rate", "years"),
    )
    t_dns = _openai_tool(
        "dns.lookup_record",
        "Resolve a DNS record for a hostname.",
        {
            "hostname": {"type": "string"},
            "record_type": {"type": "string", "enum": ["A", "AAAA", "MX", "TXT"]},
        },
        required=("hostname", "record_type"),
    )
    t_bmi = _openai_tool(
        "health.calculate_bmi",
        "Calculate Body Mass Index from weight (kg) and height (m).",
        {
            "weight_kg": {"type": "number"},
            "height_m": {"type": "number"},
        },
        required=("weight_kg", "height_m"),
    )
    t_gcd = _openai_tool(
        "math.greatest_common_divisor",
        "Compute the greatest common divisor of two positive integers.",
        {
            "a": {"type": "integer"},
            "b": {"type": "integer"},
        },
        required=("a", "b"),
    )
    return [
        {
            "task_id": "bfcl-simple-01",
            "split": "test",
            "prompt": "Compute the area of a triangle with a base of 10 and a height of 5.",
            "tools": [t_triangle],
            "expected_calls": [
                {"calculate_triangle_area": {"base": [10, 10.0], "height": [5, 5.0]}}
            ],
            "gold_calls": [
                {
                    "name": "calculate_triangle_area",
                    "arguments": {"base": 10, "height": 5},
                }
            ],
        },
        {
            "task_id": "bfcl-simple-02",
            "split": "test",
            "prompt": "What is the current weather in San Francisco in celsius?",
            "tools": [t_weather],
            "expected_calls": [
                {
                    "get_current_weather": {
                        "location": ["San Francisco", "San Francisco, CA"],
                        "unit": ["celsius"],
                    }
                }
            ],
            "gold_calls": [
                {
                    "name": "get_current_weather",
                    "arguments": {"location": "San Francisco", "unit": "celsius"},
                }
            ],
        },
        {
            "task_id": "bfcl-simple-03",
            "split": "test",
            "prompt": "Calculate the compound interest final value for $5000 at 6% (0.06) annual rate over 10 years compounded quarterly (4 times/year).",
            "tools": [t_compound],
            "expected_calls": [
                {
                    "compute_compound_interest": {
                        "principal": [5000, 5000.0],
                        "annual_rate": [0.06],
                        "years": [10],
                        "compounds_per_year": [4],
                    }
                }
            ],
            "gold_calls": [
                {
                    "name": "compute_compound_interest",
                    "arguments": {
                        "principal": 5000,
                        "annual_rate": 0.06,
                        "years": 10,
                        "compounds_per_year": 4,
                    },
                }
            ],
        },
        {
            "task_id": "bfcl-simple-04",
            "split": "test",
            "prompt": "Look up the MX DNS record for example.com.",
            "tools": [t_dns],
            "expected_calls": [
                {
                    "dns.lookup_record": {
                        "hostname": ["example.com"],
                        "record_type": ["MX"],
                    }
                }
            ],
            "gold_calls": [
                {
                    "name": "dns.lookup_record",
                    "arguments": {"hostname": "example.com", "record_type": "MX"},
                }
            ],
        },
        {
            "task_id": "bfcl-simple-05",
            "split": "test",
            "prompt": "Compute the BMI for a person weighing 72.5 kg with height 1.78 meters.",
            "tools": [t_bmi],
            "expected_calls": [
                {"health.calculate_bmi": {"weight_kg": [72.5], "height_m": [1.78]}}
            ],
            "gold_calls": [
                {
                    "name": "health.calculate_bmi",
                    "arguments": {"weight_kg": 72.5, "height_m": 1.78},
                }
            ],
        },
        {
            "task_id": "bfcl-simple-kf",
            "split": "test",
            "known_failure": True,
            "prompt": "Find the greatest common divisor of 84 and 36.",
            "tools": [t_gcd],
            "expected_calls": [
                {"math.greatest_common_divisor": {"a": [84], "b": [36]}}
            ],
            "gold_calls": [
                {
                    "name": "math.greatest_common_divisor",
                    "arguments": {"a": 84, "b": 36},
                }
            ],
            "kf_calls": [
                {
                    "name": "math.greatest_common_divisor",
                    "arguments": {"a": 84, "b": 12},
                }
            ],
        },
    ]


def _bundled_bfcl_multiple_tasks() -> list[dict[str, Any]]:
    t_tri = _openai_tool(
        "geometry.triangle_area",
        "Compute triangle area.",
        {"base": {"type": "number"}, "height": {"type": "number"}},
        required=("base", "height"),
    )
    t_circ = _openai_tool(
        "geometry.circle_area",
        "Compute circle area.",
        {"radius": {"type": "number"}},
        required=("radius",),
    )
    t_rect = _openai_tool(
        "geometry.rectangle_perimeter",
        "Compute rectangle perimeter.",
        {"width": {"type": "number"}, "length": {"type": "number"}},
        required=("width", "length"),
    )
    t_sql = _openai_tool(
        "db.query_users",
        "Query user records by email or role.",
        {"email": {"type": "string"}, "role": {"type": "string"}},
    )
    t_del = _openai_tool(
        "db.delete_user",
        "Delete a user by ID.",
        {"user_id": {"type": "string"}},
        required=("user_id",),
    )
    t_c_to_f = _openai_tool(
        "units.celsius_to_fahrenheit",
        "Convert Celsius to Fahrenheit.",
        {"celsius": {"type": "number"}},
        required=("celsius",),
    )
    t_f_to_c = _openai_tool(
        "units.fahrenheit_to_celsius",
        "Convert Fahrenheit to Celsius.",
        {"fahrenheit": {"type": "number"}},
        required=("fahrenheit",),
    )
    t_enc = _openai_tool(
        "crypto.sha256_hex",
        "Return SHA-256 hex digest of a UTF-8 string.",
        {"text": {"type": "string"}},
        required=("text",),
    )
    t_b64 = _openai_tool(
        "crypto.base64_encode",
        "Base64-encode a UTF-8 string.",
        {"text": {"type": "string"}},
        required=("text",),
    )
    return [
        {
            "task_id": "bfcl-multiple-01",
            "split": "test",
            "prompt": "Calculate the area of a circle with radius 7.5.",
            "tools": [t_tri, t_circ, t_rect],
            "expected_calls": [{"geometry.circle_area": {"radius": [7.5]}}],
            "gold_calls": [
                {"name": "geometry.circle_area", "arguments": {"radius": 7.5}}
            ],
        },
        {
            "task_id": "bfcl-multiple-02",
            "split": "test",
            "prompt": "Find the perimeter of a rectangle of width 4 and length 9.",
            "tools": [t_tri, t_circ, t_rect],
            "expected_calls": [
                {"geometry.rectangle_perimeter": {"width": [4], "length": [9]}}
            ],
            "gold_calls": [
                {
                    "name": "geometry.rectangle_perimeter",
                    "arguments": {"width": 4, "length": 9},
                }
            ],
        },
        {
            "task_id": "bfcl-multiple-03",
            "split": "test",
            "prompt": "Look up the user with email alice@futureagi.com.",
            "tools": [t_sql, t_del],
            "expected_calls": [
                {"db.query_users": {"email": ["alice@futureagi.com"], "role": [""]}}
            ],
            "gold_calls": [
                {
                    "name": "db.query_users",
                    "arguments": {"email": "alice@futureagi.com"},
                }
            ],
        },
        {
            "task_id": "bfcl-multiple-04",
            "split": "test",
            "prompt": "Convert 98.6 degrees Fahrenheit to Celsius.",
            "tools": [t_c_to_f, t_f_to_c],
            "expected_calls": [{"units.fahrenheit_to_celsius": {"fahrenheit": [98.6]}}],
            "gold_calls": [
                {
                    "name": "units.fahrenheit_to_celsius",
                    "arguments": {"fahrenheit": 98.6},
                }
            ],
        },
        {
            "task_id": "bfcl-multiple-05",
            "split": "test",
            "prompt": "Compute the SHA-256 hex digest of 'hello-world'.",
            "tools": [t_enc, t_b64],
            "expected_calls": [{"crypto.sha256_hex": {"text": ["hello-world"]}}],
            "gold_calls": [
                {"name": "crypto.sha256_hex", "arguments": {"text": "hello-world"}}
            ],
        },
        {
            "task_id": "bfcl-multiple-kf",
            "split": "test",
            "known_failure": True,
            "prompt": "Convert 25 degrees Celsius to Fahrenheit.",
            "tools": [t_c_to_f, t_f_to_c],
            "expected_calls": [
                {"units.celsius_to_fahrenheit": {"celsius": [25, 25.0]}}
            ],
            "gold_calls": [
                {"name": "units.celsius_to_fahrenheit", "arguments": {"celsius": 25}}
            ],
            "kf_calls": [
                {
                    "name": "units.fahrenheit_to_celsius",
                    "arguments": {"fahrenheit": 25},
                }
            ],
        },
    ]


def _bundled_bfcl_parallel_tasks() -> list[dict[str, Any]]:
    t_weather = _openai_tool(
        "get_weather",
        "Fetch current weather for a city.",
        {"city": {"type": "string"}, "unit": {"type": "string"}},
        required=("city",),
    )
    t_stock = _openai_tool(
        "get_stock_price",
        "Fetch stock quote for a ticker symbol.",
        {"ticker": {"type": "string"}},
        required=("ticker",),
    )
    t_fx = _openai_tool(
        "convert_fx",
        "Convert amount from one currency to another.",
        {
            "amount": {"type": "number"},
            "source": {"type": "string"},
            "target": {"type": "string"},
        },
        required=("amount", "source", "target"),
    )
    t_ping = _openai_tool(
        "net.check_endpoint",
        "Check health of a service URL.",
        {"url": {"type": "string"}, "timeout_s": {"type": "integer"}},
        required=("url",),
    )
    return [
        {
            "task_id": "bfcl-parallel-01",
            "split": "test",
            "prompt": "Check the weather in Tokyo and Paris in celsius in parallel.",
            "tools": [t_weather],
            "expected_calls": [
                {"get_weather": {"city": ["Tokyo"], "unit": ["celsius"]}},
                {"get_weather": {"city": ["Paris"], "unit": ["celsius"]}},
            ],
            "gold_calls": [
                {
                    "name": "get_weather",
                    "arguments": {"city": "Paris", "unit": "celsius"},
                },
                {
                    "name": "get_weather",
                    "arguments": {"city": "Tokyo", "unit": "celsius"},
                },
            ],
        },
        {
            "task_id": "bfcl-parallel-02",
            "split": "test",
            "prompt": "Fetch stock quotes for NVDA, AAPL, and MSFT simultaneously.",
            "tools": [t_stock],
            "expected_calls": [
                {"get_stock_price": {"ticker": ["NVDA"]}},
                {"get_stock_price": {"ticker": ["AAPL"]}},
                {"get_stock_price": {"ticker": ["MSFT"]}},
            ],
            "gold_calls": [
                {"name": "get_stock_price", "arguments": {"ticker": "MSFT"}},
                {"name": "get_stock_price", "arguments": {"ticker": "NVDA"}},
                {"name": "get_stock_price", "arguments": {"ticker": "AAPL"}},
            ],
        },
        {
            "task_id": "bfcl-parallel-03",
            "split": "test",
            "prompt": "Convert 100 USD to EUR and 250 USD to JPY.",
            "tools": [t_fx],
            "expected_calls": [
                {"convert_fx": {"amount": [100], "source": ["USD"], "target": ["EUR"]}},
                {"convert_fx": {"amount": [250], "source": ["USD"], "target": ["JPY"]}},
            ],
            "gold_calls": [
                {
                    "name": "convert_fx",
                    "arguments": {"amount": 250, "source": "USD", "target": "JPY"},
                },
                {
                    "name": "convert_fx",
                    "arguments": {"amount": 100, "source": "USD", "target": "EUR"},
                },
            ],
        },
        {
            "task_id": "bfcl-parallel-04",
            "split": "test",
            "prompt": "Check both https://api.example.com/health and https://auth.example.com/health with timeout 5s.",
            "tools": [t_ping],
            "expected_calls": [
                {
                    "net.check_endpoint": {
                        "url": ["https://api.example.com/health"],
                        "timeout_s": [5],
                    }
                },
                {
                    "net.check_endpoint": {
                        "url": ["https://auth.example.com/health"],
                        "timeout_s": [5],
                    }
                },
            ],
            "gold_calls": [
                {
                    "name": "net.check_endpoint",
                    "arguments": {
                        "url": "https://api.example.com/health",
                        "timeout_s": 5,
                    },
                },
                {
                    "name": "net.check_endpoint",
                    "arguments": {
                        "url": "https://auth.example.com/health",
                        "timeout_s": 5,
                    },
                },
            ],
        },
        {
            "task_id": "bfcl-parallel-05",
            "split": "test",
            "prompt": "Get the weather in London (celsius) and the stock quote for AAPL.",
            "tools": [t_weather, t_stock],
            "expected_calls": [
                {"get_weather": {"city": ["London"], "unit": ["celsius"]}},
                {"get_stock_price": {"ticker": ["AAPL"]}},
            ],
            "gold_calls": [
                {"name": "get_stock_price", "arguments": {"ticker": "AAPL"}},
                {
                    "name": "get_weather",
                    "arguments": {"city": "London", "unit": "celsius"},
                },
            ],
        },
        {
            "task_id": "bfcl-parallel-kf",
            "split": "test",
            "known_failure": True,
            "prompt": "Fetch stock quotes for both NVDA and MSFT.",
            "tools": [t_stock],
            "expected_calls": [
                {"get_stock_price": {"ticker": ["NVDA"]}},
                {"get_stock_price": {"ticker": ["MSFT"]}},
            ],
            "gold_calls": [
                {"name": "get_stock_price", "arguments": {"ticker": "NVDA"}},
                {"name": "get_stock_price", "arguments": {"ticker": "MSFT"}},
            ],
            # Known failure: only calls one of the two parallel tools
            "kf_calls": [{"name": "get_stock_price", "arguments": {"ticker": "NVDA"}}],
        },
    ]


def _bundled_bfcl_multi_turn_tasks() -> list[dict[str, Any]]:
    return [
        {
            "task_id": "bfcl-mt-01",
            "split": "test",
            "prompt": (
                "Inside /workspace, create directory 'archive', move 'draft.txt' into "
                "/workspace/archive/draft.txt, and write 'PUBLISHED' into /workspace/status.txt."
            ),
            "initial_state": {
                "cwd": "/workspace",
                "dirs": ["/", "/workspace"],
                "files": {"/workspace/draft.txt": "Quarterly report v1"},
                "tickets": {},
                "next_ticket_id": 101,
            },
            "expected_state": {
                "dirs": ["/", "/workspace", "/workspace/archive"],
                "files": {
                    "/workspace/archive/draft.txt": "Quarterly report v1",
                    "/workspace/status.txt": "PUBLISHED",
                },
            },
            "gold_calls": [
                {"name": "mkdir", "arguments": {"path": "archive"}},
                {
                    "name": "mv",
                    "arguments": {"src": "draft.txt", "dst": "archive/draft.txt"},
                },
                {
                    "name": "echo",
                    "arguments": {"content": "PUBLISHED", "path": "status.txt"},
                },
            ],
        },
        {
            "task_id": "bfcl-mt-02",
            "split": "test",
            "prompt": (
                "Inspect /workspace/logs/app.log with grep for 'ERROR', write the matching "
                "error summary 'ERROR: db timeout' into /workspace/reports/incident.txt "
                "(creating /workspace/reports), and open a high-priority ticket titled "
                "'Database timeout' assigned to 'oncall'."
            ),
            "initial_state": {
                "cwd": "/workspace",
                "dirs": ["/", "/workspace", "/workspace/logs"],
                "files": {
                    "/workspace/logs/app.log": "INFO: boot ok\nERROR: db timeout\nINFO: retry ok"
                },
                "tickets": {},
                "next_ticket_id": 201,
            },
            "expected_state": {
                "dirs": ["/", "/workspace", "/workspace/logs", "/workspace/reports"],
                "files": {
                    "/workspace/logs/app.log": "INFO: boot ok\nERROR: db timeout\nINFO: retry ok",
                    "/workspace/reports/incident.txt": "ERROR: db timeout",
                },
                "tickets": {
                    "TKT-201": {
                        "id": "TKT-201",
                        "title": "Database timeout",
                        "priority": "high",
                        "status": "open",
                        "assignee": "oncall",
                    }
                },
            },
            "gold_calls": [
                {
                    "name": "grep",
                    "arguments": {"pattern": "ERROR", "path": "logs/app.log"},
                },
                {"name": "mkdir", "arguments": {"path": "reports"}},
                {
                    "name": "echo",
                    "arguments": {
                        "content": "ERROR: db timeout",
                        "path": "reports/incident.txt",
                    },
                },
                {
                    "name": "create_ticket",
                    "arguments": {
                        "title": "Database timeout",
                        "priority": "high",
                        "assignee": "oncall",
                    },
                },
            ],
        },
        {
            "task_id": "bfcl-mt-03",
            "split": "test",
            "prompt": (
                "Delete the stale directory /workspace/tmp recursively, touch /workspace/.clean, "
                "and mark ticket TKT-301 as resolved with comment 'Cleaned tmp'."
            ),
            "initial_state": {
                "cwd": "/workspace",
                "dirs": ["/", "/workspace", "/workspace/tmp"],
                "files": {"/workspace/tmp/cache.bin": "stale"},
                "tickets": {
                    "TKT-301": {
                        "id": "TKT-301",
                        "title": "Clear stale cache",
                        "status": "open",
                        "priority": "low",
                        "assignee": "ops",
                        "description": "",
                        "comments": [],
                    }
                },
                "next_ticket_id": 302,
            },
            "expected_state": {
                "dirs": ["/", "/workspace"],
                "files": {"/workspace/.clean": ""},
                "tickets": {
                    "TKT-301": {
                        "id": "TKT-301",
                        "status": "resolved",
                        "comments": ["Cleaned tmp"],
                    }
                },
            },
            "gold_calls": [
                {"name": "rm", "arguments": {"path": "tmp", "recursive": True}},
                {"name": "touch", "arguments": {"path": ".clean"}},
                {
                    "name": "update_ticket",
                    "arguments": {
                        "ticket_id": "TKT-301",
                        "status": "resolved",
                        "comment": "Cleaned tmp",
                    },
                },
            ],
        },
        {
            "task_id": "bfcl-mt-04",
            "split": "test",
            "prompt": (
                "Change directory to /workspace/data, sort items.txt uniquely, and write "
                "the sorted unique lines (alpha, beta, gamma on separate lines) to sorted.txt."
            ),
            "initial_state": {
                "cwd": "/workspace",
                "dirs": ["/", "/workspace", "/workspace/data"],
                "files": {"/workspace/data/items.txt": "gamma\nalpha\nbeta\nalpha"},
                "tickets": {},
                "next_ticket_id": 401,
            },
            "expected_state": {
                "cwd": "/workspace/data",
                "files": {
                    "/workspace/data/items.txt": "gamma\nalpha\nbeta\nalpha",
                    "/workspace/data/sorted.txt": "alpha\nbeta\ngamma",
                },
            },
            "gold_calls": [
                {"name": "cd", "arguments": {"path": "/workspace/data"}},
                {"name": "sort", "arguments": {"path": "items.txt", "unique": True}},
                {
                    "name": "echo",
                    "arguments": {
                        "content": "alpha\nbeta\ngamma",
                        "path": "sorted.txt",
                    },
                },
            ],
        },
        {
            "task_id": "bfcl-mt-05",
            "split": "test",
            "prompt": (
                "Append 'v2.1' on a new line to /workspace/CHANGELOG.md and escalate "
                "ticket TKT-501 to critical priority in_progress."
            ),
            "initial_state": {
                "cwd": "/workspace",
                "dirs": ["/", "/workspace"],
                "files": {"/workspace/CHANGELOG.md": "v2.0"},
                "tickets": {
                    "TKT-501": {
                        "id": "TKT-501",
                        "title": "Release prep",
                        "status": "open",
                        "priority": "medium",
                        "assignee": "releng",
                        "description": "",
                        "comments": [],
                    }
                },
                "next_ticket_id": 502,
            },
            "expected_state": {
                "files": {"/workspace/CHANGELOG.md": "v2.0\nv2.1"},
                "tickets": {
                    "TKT-501": {
                        "id": "TKT-501",
                        "status": "in_progress",
                        "priority": "critical",
                    }
                },
            },
            "gold_calls": [
                {
                    "name": "echo",
                    "arguments": {
                        "content": "v2.1",
                        "path": "/workspace/CHANGELOG.md",
                        "append": True,
                    },
                },
                {
                    "name": "update_ticket",
                    "arguments": {
                        "ticket_id": "TKT-501",
                        "status": "in_progress",
                        "priority": "critical",
                    },
                },
            ],
        },
        {
            "task_id": "bfcl-mt-kf",
            "split": "test",
            "known_failure": True,
            "prompt": (
                "Create /workspace/deploy and write 'ready=true' into /workspace/deploy/config.ini."
            ),
            "initial_state": {
                "cwd": "/workspace",
                "dirs": ["/", "/workspace"],
                "files": {},
                "tickets": {},
                "next_ticket_id": 601,
            },
            "expected_state": {
                "dirs": ["/", "/workspace", "/workspace/deploy"],
                "files": {"/workspace/deploy/config.ini": "ready=true"},
            },
            "gold_calls": [
                {"name": "mkdir", "arguments": {"path": "/workspace/deploy"}},
                {
                    "name": "echo",
                    "arguments": {
                        "content": "ready=true",
                        "path": "/workspace/deploy/config.ini",
                    },
                },
            ],
            # Known failure: creates directory but omits config file
            "kf_calls": [{"name": "mkdir", "arguments": {"path": "/workspace/deploy"}}],
        },
    ]


def _bundled_toolbench_tasks() -> list[dict[str, Any]]:
    return [
        {
            "task_id": "toolbench-g1-01",
            "split": "test",
            "prompt": (
                "Search for flights from SFO to JFK on 2025-07-15 under $400 and book "
                "the cheapest flight (FL-101) in economy for Alice Chen."
            ),
            "expected_calls": [
                {
                    "search_flights": {
                        "origin": ["SFO"],
                        "destination": ["JFK"],
                        "date": ["2025-07-15"],
                        "max_price": [400, 400.0, None],
                    }
                },
                {
                    "book_flight": {
                        "flight_id": ["FL-101"],
                        "passenger_name": ["Alice Chen"],
                        "seat_class": ["economy", None],
                    }
                },
            ],
            "expected_state": {
                "bookings": [
                    {
                        "flight_id": "FL-101",
                        "passenger_name": "Alice Chen",
                        "seat_class": "economy",
                        "status": "confirmed",
                    }
                ]
            },
            "expected_outputs": ["FL-101"],
            "gold_calls": [
                {
                    "name": "search_flights",
                    "arguments": {
                        "origin": "SFO",
                        "destination": "JFK",
                        "date": "2025-07-15",
                        "max_price": 400,
                    },
                },
                {
                    "name": "book_flight",
                    "arguments": {
                        "flight_id": "FL-101",
                        "passenger_name": "Alice Chen",
                        "seat_class": "economy",
                    },
                },
            ],
            "gold_message": "Booked flight FL-101 for Alice Chen in economy.",
        },
        {
            "task_id": "toolbench-g1-02",
            "split": "test",
            "prompt": (
                "Check the 3-day weather forecast for Tokyo and convert 840 USD to JPY."
            ),
            "expected_calls": [
                {"get_weather_forecast": {"city": ["Tokyo"], "days": [3, None]}},
                {
                    "convert_currency": {
                        "amount": [840, 840.0],
                        "from_currency": ["USD"],
                        "to_currency": ["JPY"],
                    }
                },
            ],
            "expected_outputs": ["Tokyo"],
            "gold_calls": [
                {
                    "name": "get_weather_forecast",
                    "arguments": {"city": "Tokyo", "days": 3},
                },
                {
                    "name": "convert_currency",
                    "arguments": {
                        "amount": 840,
                        "from_currency": "USD",
                        "to_currency": "JPY",
                    },
                },
            ],
            "gold_message": "Tokyo 3-day weather retrieved and 840 USD = 130200.0 JPY.",
        },
        {
            "task_id": "toolbench-g2-03",
            "split": "test",
            "prompt": (
                "Search electronics products matching 'Keyboard', order 2 units of PRD-10 "
                "to '100 Market St, San Francisco, CA', and email ops@acme.com confirming order."
            ),
            "expected_calls": [
                {
                    "search_products": {
                        "query": ["Keyboard", "keyboard"],
                        "category": ["electronics", None],
                        "max_price": [None],
                    }
                },
                {
                    "create_order": {
                        "product_id": ["PRD-10"],
                        "quantity": [2],
                        "shipping_address": ["100 Market St, San Francisco, CA"],
                    }
                },
                {
                    "send_notification": {
                        "recipient": ["ops@acme.com"],
                        "subject": ["Order Confirmation", "Keyboard Order"],
                        "message": ["Order ORD-001 placed for 2x PRD-10"],
                        "channel": ["email", None],
                    }
                },
            ],
            "expected_state": {
                "orders": [{"product_id": "PRD-10", "quantity": 2, "status": "placed"}],
                "notifications": [{"recipient": "ops@acme.com", "channel": "email"}],
            },
            "gold_calls": [
                {
                    "name": "search_products",
                    "arguments": {"query": "Keyboard", "category": "electronics"},
                },
                {
                    "name": "create_order",
                    "arguments": {
                        "product_id": "PRD-10",
                        "quantity": 2,
                        "shipping_address": "100 Market St, San Francisco, CA",
                    },
                },
                {
                    "name": "send_notification",
                    "arguments": {
                        "recipient": "ops@acme.com",
                        "subject": "Order Confirmation",
                        "message": "Order ORD-001 placed for 2x PRD-10",
                        "channel": "email",
                    },
                },
            ],
            "gold_message": "Order ORD-001 placed and confirmation emailed to ops@acme.com.",
        },
        {
            "task_id": "toolbench-g2-04",
            "split": "test",
            "prompt": (
                "Look up the stock quote for NVDA, convert the share price (132.5 USD) "
                "to EUR, and send an SMS alert to +14155550100."
            ),
            "expected_calls": [
                {"lookup_stock_quote": {"symbol": ["NVDA"]}},
                {
                    "convert_currency": {
                        "amount": [132.5],
                        "from_currency": ["USD"],
                        "to_currency": ["EUR"],
                    }
                },
            ],
            "expected_state": {
                "notifications": [{"recipient": "+14155550100", "channel": "sms"}]
            },
            "gold_calls": [
                {"name": "lookup_stock_quote", "arguments": {"symbol": "NVDA"}},
                {
                    "name": "convert_currency",
                    "arguments": {
                        "amount": 132.5,
                        "from_currency": "USD",
                        "to_currency": "EUR",
                    },
                },
                {
                    "name": "send_notification",
                    "arguments": {
                        "recipient": "+14155550100",
                        "subject": "NVDA Quote",
                        "message": "NVDA is 132.5 USD (121.9 EUR)",
                        "channel": "sms",
                    },
                },
            ],
            "gold_message": "Sent NVDA quote alert via SMS.",
        },
        {
            "task_id": "toolbench-g3-05",
            "split": "test",
            "prompt": (
                "Book LAX->NRT flight FL-205 in business class for Kenji Sato, check "
                "2-day weather in Tokyo, and email kenji@example.com with itinerary details."
            ),
            "expected_calls": [
                {
                    "book_flight": {
                        "flight_id": ["FL-205"],
                        "passenger_name": ["Kenji Sato"],
                        "seat_class": ["business"],
                    }
                },
                {"get_weather_forecast": {"city": ["Tokyo"], "days": [2]}},
            ],
            "expected_state": {
                "bookings": [
                    {
                        "flight_id": "FL-205",
                        "passenger_name": "Kenji Sato",
                        "seat_class": "business",
                    }
                ],
                "notifications": [
                    {"recipient": "kenji@example.com", "channel": "email"}
                ],
            },
            "gold_calls": [
                {
                    "name": "book_flight",
                    "arguments": {
                        "flight_id": "FL-205",
                        "passenger_name": "Kenji Sato",
                        "seat_class": "business",
                    },
                },
                {
                    "name": "get_weather_forecast",
                    "arguments": {"city": "Tokyo", "days": 2},
                },
                {
                    "name": "send_notification",
                    "arguments": {
                        "recipient": "kenji@example.com",
                        "subject": "Tokyo Trip Itinerary",
                        "message": "Flight FL-205 confirmed; Tokyo 2-day forecast attached.",
                        "channel": "email",
                    },
                },
            ],
            "gold_message": "Booked FL-205 and sent itinerary to kenji@example.com.",
        },
        {
            "task_id": "toolbench-kf",
            "split": "test",
            "known_failure": True,
            "prompt": (
                "Order 1 unit of PRD-20 (USB-C 4K Docking Station) shipped to "
                "'500 Howard St, San Francisco, CA'."
            ),
            "expected_calls": [
                {
                    "create_order": {
                        "product_id": ["PRD-20"],
                        "quantity": [1],
                        "shipping_address": ["500 Howard St, San Francisco, CA"],
                    }
                }
            ],
            "expected_state": {
                "orders": [{"product_id": "PRD-20", "quantity": 1, "status": "placed"}]
            },
            "gold_calls": [
                {
                    "name": "create_order",
                    "arguments": {
                        "product_id": "PRD-20",
                        "quantity": 1,
                        "shipping_address": "500 Howard St, San Francisco, CA",
                    },
                }
            ],
            "gold_message": "Ordered PRD-20.",
            # Known failure: only searches products and never calls create_order
            "kf_calls": [
                {"name": "search_products", "arguments": {"query": "Docking"}}
            ],
        },
    ]


def _load_bundled_fc_tasks(benchmark_id: str) -> list[dict[str, Any]]:
    if benchmark_id == "bfcl-v3-simple":
        return _bundled_bfcl_simple_tasks()
    if benchmark_id == "bfcl-v3-multiple":
        return _bundled_bfcl_multiple_tasks()
    if benchmark_id == "bfcl-v3-parallel":
        return _bundled_bfcl_parallel_tasks()
    if benchmark_id == "bfcl-v3-multi-turn":
        return _bundled_bfcl_multi_turn_tasks()
    if benchmark_id == "toolbench-g1-g3":
        return _bundled_toolbench_tasks()
    raise BenchError(f"unsupported function calling benchmark {benchmark_id!r}")


# --- Optional Upstream BFCL / ToolBench File Loader ----------------------------------


def _read_jsonl_or_json(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if text.startswith("["):
        data = json.loads(text)
        return [dict(item) for item in data if isinstance(item, Mapping)]
    records: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parsed = json.loads(line)
        if isinstance(parsed, Mapping):
            records.append(dict(parsed))
    return records


def _extract_bfcl_prompt(raw: Mapping[str, Any]) -> str:
    if isinstance(raw.get("prompt"), str):
        return raw["prompt"]
    question = raw.get("question")
    if isinstance(question, str):
        return question
    if isinstance(question, list):
        parts: list[str] = []
        for turn in question:
            if isinstance(turn, list):
                for msg in turn:
                    if isinstance(msg, Mapping) and msg.get("content"):
                        parts.append(str(msg["content"]))
            elif isinstance(turn, Mapping) and turn.get("content"):
                parts.append(str(turn["content"]))
        return "\n".join(parts)
    return ""


def _convert_bfcl_function_to_openai(fn_def: Mapping[str, Any]) -> dict[str, Any]:
    if fn_def.get("type") == "function" and isinstance(fn_def.get("function"), Mapping):
        return copy.deepcopy(dict(fn_def))
    return {
        "type": "function",
        "function": {
            "name": str(fn_def.get("name") or "tool"),
            "description": str(fn_def.get("description") or ""),
            "parameters": copy.deepcopy(
                dict(fn_def.get("parameters") or {"type": "object", "properties": {}})
            ),
        },
    }


def _try_load_upstream_fc_tasks(
    root_dir: Path, benchmark_id: str
) -> list[dict[str, Any]] | None:
    """Load real pinned upstream BFCL/ToolBench JSON/JSONL datasets when present on disk."""
    meta = SUPPORTED_FUNCTION_CALLING_BENCHMARKS[benchmark_id]
    mode = meta["mode"]

    if root_dir.is_file():
        question_files = [root_dir]
        search_root = root_dir.parent
    else:
        search_root = root_dir
        question_files = []
        if benchmark_id.startswith("bfcl-"):
            # Check exact canonical BFCL_v3_{mode}.json / .jsonl files FIRST
            exact_patterns = (
                f"BFCL_v3_{mode}.json",
                f"BFCL_v3_{mode}.jsonl",
            )
            for pat in exact_patterns:
                for cand in sorted(search_root.rglob(pat)):
                    if "possible_answer" in cand.parts:
                        continue
                    if cand.is_file() and cand not in question_files:
                        question_files.append(cand)
            if not question_files:
                for pat in (f"*{mode}*.json", f"*{mode}*.jsonl"):
                    for cand in sorted(search_root.rglob(pat)):
                        if "possible_answer" in cand.parts:
                            continue
                        # Exclude BFCL_v3_live_* files for non-live benchmarks
                        if "live" not in mode and "live" in cand.name.lower():
                            continue
                        if cand.is_file() and cand not in question_files:
                            question_files.append(cand)
        else:
            for pat in (
                "*toolbench*.json",
                "*toolbench*.jsonl",
                "tasks.json",
                "tasks.jsonl",
            ):
                for cand in sorted(search_root.rglob(pat)):
                    if "possible_answer" in cand.parts:
                        continue
                    if cand.is_file() and cand not in question_files:
                        question_files.append(cand)

    if not question_files:
        return None

    q_file = question_files[0]
    raw_items = _read_jsonl_or_json(q_file)
    if not raw_items:
        return None

    # Look for companion BFCL possible_answer file
    answers_by_id: dict[str, Any] = {}
    pa_candidates = [
        search_root / "possible_answer" / q_file.name,
        q_file.parent / "possible_answer" / q_file.name,
    ]
    for pa_file in pa_candidates:
        if pa_file.is_file():
            for row in _read_jsonl_or_json(pa_file):
                rid = str(row.get("id") or row.get("task_id") or "")
                if rid:
                    answers_by_id[rid] = row.get("ground_truth") or row.get(
                        "expected_calls"
                    )
            break

    loaded: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_items):
        tid = str(raw.get("id") or raw.get("task_id") or f"{benchmark_id}-{idx + 1}")
        prompt = _extract_bfcl_prompt(raw)
        raw_fns = raw.get("function") or raw.get("tools") or []
        tools = [
            _convert_bfcl_function_to_openai(f)
            for f in raw_fns
            if isinstance(f, Mapping)
        ]
        gt = (
            raw.get("expected_calls")
            or raw.get("ground_truth")
            or answers_by_id.get(tid)
            or []
        )
        gold_calls = raw.get("gold_calls")
        if gold_calls is None and isinstance(gt, list):
            # Derive deterministic gold calls from first acceptable value of each arg
            derived: list[dict[str, Any]] = []
            for entry in gt:
                if isinstance(entry, Mapping):
                    fn_name, arg_opts = _normalize_expected_call_entry(entry)
                    derived.append(
                        {
                            "name": fn_name,
                            "arguments": {
                                k: vals[0]
                                for k, vals in arg_opts.items()
                                if vals and vals[0] != "" and vals[0] is not None
                            },
                        }
                    )
            gold_calls = derived
        loaded.append(
            {
                "task_id": tid,
                "split": str(raw.get("split") or "test"),
                "prompt": prompt,
                "tools": tools,
                "expected_calls": gt if isinstance(gt, list) else [],
                "expected_state": raw.get("expected_state"),
                "initial_state": raw.get("initial_state"),
                "expected_outputs": list(raw.get("expected_outputs") or ()),
                "gold_calls": list(gold_calls or ()),
                "gold_message": str(raw.get("gold_message") or ""),
                "known_failure": bool(raw.get("known_failure", False)),
            }
        )
    return loaded if loaded else None


# --- Episode & Runner Implementation -------------------------------------------------


class FunctionCallingEpisode:
    """Stateful per-task episode implementing :class:`BenchmarkEpisode`."""

    def __init__(
        self,
        runner: FunctionCallingBenchmarkRunner,
        task_spec: BenchmarkTaskSpec,
    ) -> None:
        self._runner = runner
        self.task = task_spec
        self._closed = False
        self._reset_state = runner._reset_state(task_spec.task_id)

    def get_prompt(self) -> str:
        return str(self._reset_state.get("prompt") or self.task.prompt)

    def list_tools(self) -> list[dict[str, Any]]:
        return copy.deepcopy(list(self._reset_state.get("tools") or self.task.tools))

    def call_tool(
        self, name: str, arguments: Mapping[str, Any] | None = None
    ) -> EpisodeStepResult:
        if self._closed:
            raise BenchError("cannot call_tool on a closed episode")
        res = self._runner.call_tool(name, arguments)
        return EpisodeStepResult(
            output=str(res.get("result") or ""),
            reward=0.0,
            finished=bool(res.get("done", False)),
            error=bool(res.get("error", False)),
            metadata={
                "tool_name": name,
                "turns_used": res.get("turns_used", 0),
                "max_turns": res.get("max_turns"),
            },
        )

    def grade(self) -> dict[str, Any]:
        artifacts = self._runner.finalize()
        return self._runner.grade_trial(artifacts, task_id=self.task.task_id)

    def close(self) -> None:
        self._closed = True
        if self._runner._active_episode is self:
            self._runner._active_episode = None


@register_benchmark_runner(
    RUNNER_KIND_FUNCTION_CALLING,
    world_runtime=WORLD_RUNTIME_FUNCTION_CALLING,
)
class FunctionCallingBenchmarkRunner:
    """Runner 2: Executable runner & deterministic grader for BFCL v3 & ToolBench."""

    runner_kind: str = RUNNER_KIND_FUNCTION_CALLING
    world_runtime: str = WORLD_RUNTIME_FUNCTION_CALLING

    def __init__(
        self,
        benchmark_id: str = "bfcl-v3-simple",
        *,
        upstream_source_path: str | Path | None = None,
        pinned_archive_url: str | None = None,
        expected_sha256: str | None = None,
        upstream_revision: str | None = None,
        max_turns: int | None = None,
        timeout_seconds: float | None = None,
        agent_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        task_init_states: Mapping[str, Mapping[str, Any] | None] | None = None,
        verifier_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        source_mode: str | None = None,
        verification_mode: str | None = None,
        _temp_dir: tempfile.TemporaryDirectory[str] | None = None,
    ) -> None:
        if benchmark_id not in SUPPORTED_FUNCTION_CALLING_BENCHMARKS:
            raise BenchError(
                f"unsupported function calling benchmark {benchmark_id!r}; expected one of "
                f"{sorted(SUPPORTED_FUNCTION_CALLING_BENCHMARKS)}"
            )
        meta = SUPPORTED_FUNCTION_CALLING_BENCHMARKS[benchmark_id]
        self.benchmark_id: str = benchmark_id
        self.domain: str = str(meta["domain"])
        self.grader_kind: str = str(meta["grader_kind"])
        self._mode: str = str(meta["mode"])
        self.upstream_revision: str = str(upstream_revision or meta["default_revision"])
        self._max_turns: int = (
            int(max_turns) if max_turns is not None else int(meta["default_max_turns"])
        )
        self._timeout_seconds: float | None = (
            float(timeout_seconds) if timeout_seconds is not None else None
        )
        self._temp_dir = _temp_dir
        self._kf_task_ids: set[str] = set()

        if agent_tasks is not None:
            self.source_mode = source_mode or SOURCE_MODE_BUNDLED_SUITE
            self.verification_mode = (
                verification_mode or VERIFICATION_MODE_BUNDLED_SUITE
            )
            self._agent_tasks: dict[str, dict[str, Any]] = {}
            for k, v in agent_tasks.items():
                entry = copy.deepcopy(dict(v))
                if entry.pop("known_failure", False):
                    self._kf_task_ids.add(str(k))
                self._agent_tasks[str(k)] = entry
            self._task_init_states: dict[str, dict[str, Any] | None] = {
                str(k): (copy.deepcopy(dict(v)) if v is not None else None)
                for k, v in (task_init_states or {}).items()
            }
            self._verifier_tasks: dict[str, dict[str, Any]] = {
                str(k): copy.deepcopy(dict(v))
                for k, v in (verifier_tasks or {}).items()
            }
            for k, vf in self._verifier_tasks.items():
                if vf.get("known_failure"):
                    self._kf_task_ids.add(str(k))
        else:
            resolved_dir, resolved_src_mode, resolved_ver_mode = (
                resolve_pinned_benchmark_dir(
                    benchmark_id,
                    str(meta["env_var"]),
                    upstream_source_path=upstream_source_path,
                    pinned_archive_url=pinned_archive_url,
                    expected_sha256=expected_sha256,
                )
            )
            raw_tasks: list[dict[str, Any]] | None = None
            if resolved_dir is not None:
                raw_tasks = _try_load_upstream_fc_tasks(resolved_dir, benchmark_id)
                if not raw_tasks:
                    raise BenchError(
                        f"explicit upstream source {resolved_dir} yielded zero valid tasks "
                        f"for {benchmark_id!r}"
                    )
                self.source_mode = resolved_src_mode
                self.verification_mode = resolved_ver_mode
            else:
                raw_tasks = _load_bundled_fc_tasks(benchmark_id)
                self.source_mode = source_mode or SOURCE_MODE_BUNDLED_SUITE
                self.verification_mode = (
                    verification_mode or VERIFICATION_MODE_BUNDLED_SUITE
                )

            self._agent_tasks = {}
            self._task_init_states = {}
            self._verifier_tasks = {}
            for raw in raw_tasks:
                tid = str(raw["task_id"])
                is_kf = bool(raw.get("known_failure", False))
                if is_kf:
                    self._kf_task_ids.add(tid)
                tools = self._resolve_task_tools(raw.get("tools"))
                # Strictly agent-visible metadata ONLY (ZERO expected_calls / expected_state / gold_calls / known_failure)
                self._agent_tasks[tid] = {
                    "task_id": tid,
                    "benchmark_id": self.benchmark_id,
                    "domain": self.domain,
                    "split": str(raw.get("split") or "test"),
                    "prompt": str(raw.get("prompt") or ""),
                    "tools": copy.deepcopy(tools),
                }
                init_state = raw.get("initial_state")
                self._task_init_states[tid] = (
                    copy.deepcopy(dict(init_state))
                    if isinstance(init_state, Mapping)
                    else None
                )
                # Strictly held-out verifier ground truth
                self._verifier_tasks[tid] = {
                    "task_id": tid,
                    "benchmark_id": self.benchmark_id,
                    "grader_kind": self.grader_kind,
                    "mode": self._mode,
                    "expected_calls": copy.deepcopy(
                        list(raw.get("expected_calls") or ())
                    ),
                    "expected_state": (
                        copy.deepcopy(dict(raw["expected_state"]))
                        if isinstance(raw.get("expected_state"), Mapping)
                        else None
                    ),
                    "expected_outputs": list(raw.get("expected_outputs") or ()),
                    "gold_calls": copy.deepcopy(list(raw.get("gold_calls") or ())),
                    "gold_message": str(raw.get("gold_message") or ""),
                    "kf_calls": copy.deepcopy(list(raw.get("kf_calls") or ())),
                    "known_failure": is_kf,
                }

        # Per-trial mutable state
        self._active_episode: FunctionCallingEpisode | None = None
        self._current_task_id: str | None = None
        self._workspace: VirtualMultiTurnWorkspace | None = None
        self._toolbench: ToolBenchMockExecutor | None = None
        self._turns_used: int = 0
        self._tool_calls: list[dict[str, Any]] = []
        self._agent_messages: list[str] = []
        self._terminated: bool = False

    def _compute_source_digest(self) -> str:
        """Compute full-content SHA-256 over all loaded agent tasks, initial states, and verifier specs."""
        payload = {
            "benchmark_id": self.benchmark_id,
            "grader_kind": self.grader_kind,
            "agent_tasks": {k: self._agent_tasks[k] for k in sorted(self._agent_tasks)},
            "task_init_states": {
                k: self._task_init_states[k] for k in sorted(self._task_init_states)
            },
            "verifier_tasks": {
                k: self._verifier_tasks[k] for k in sorted(self._verifier_tasks)
            },
        }
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        return "sha256:" + hashlib.sha256(canonical).hexdigest()

    @property
    def source_digest(self) -> str:
        return self._compute_source_digest()

    @property
    def turns_used(self) -> int:
        return self._turns_used

    @property
    def max_turns(self) -> int | None:
        return self._max_turns

    def _resolve_task_tools(
        self, task_tools: Sequence[Mapping[str, Any]] | None
    ) -> list[dict[str, Any]]:
        if task_tools:
            return [copy.deepcopy(dict(t)) for t in task_tools]
        if self._mode == "multi_turn":
            return [copy.deepcopy(t) for t in MULTI_TURN_TOOL_SCHEMAS]
        if self._mode == "toolbench":
            return [copy.deepcopy(t) for t in TOOLBENCH_TOOL_SCHEMAS]
        return []

    # --- BenchmarkRunnerProtocol Methods ---

    def list_splits(self) -> list[str]:
        splits = sorted(
            {str(t.get("split") or "test") for t in self._agent_tasks.values()}
        )
        return splits or ["test"]

    def list_tasks(self, split: str = "test") -> list[BenchmarkTaskSpec]:
        out: list[BenchmarkTaskSpec] = []
        for tid, data in self._agent_tasks.items():
            t_split = str(data.get("split") or "test")
            if split and t_split != split:
                continue
            out.append(
                BenchmarkTaskSpec(
                    task_id=tid,
                    benchmark_id=self.benchmark_id,
                    split=t_split,
                    prompt=str(data.get("prompt") or ""),
                    domain=self.domain,
                    tools=tuple(copy.deepcopy(t) for t in (data.get("tools") or ())),
                    metadata={
                        "grader_kind": self.grader_kind,
                        "mode": self._mode,
                    },
                    known_failure=tid in self._kf_task_ids,
                )
            )
        return out

    def list_tools(self, task: BenchmarkTaskSpec | None = None) -> list[dict[str, Any]]:
        if task is not None:
            if task.tools:
                return [copy.deepcopy(t) for t in task.tools]
            agent_t = self._agent_tasks.get(task.task_id)
            if agent_t and agent_t.get("tools"):
                return copy.deepcopy(list(agent_t["tools"]))
        if self._current_task_id and self._current_task_id in self._agent_tasks:
            cur_tools = self._agent_tasks[self._current_task_id].get("tools")
            if cur_tools:
                return copy.deepcopy(list(cur_tools))
        if self._mode == "multi_turn":
            return [copy.deepcopy(t) for t in MULTI_TURN_TOOL_SCHEMAS]
        if self._mode == "toolbench":
            return [copy.deepcopy(t) for t in TOOLBENCH_TOOL_SCHEMAS]
        seen: dict[str, dict[str, Any]] = {}
        for data in self._agent_tasks.values():
            for schema in data.get("tools") or ():
                tname = _tool_name_from_schema(schema)
                if tname and tname not in seen:
                    seen[tname] = copy.deepcopy(schema)
        return list(seen.values())

    def open_episode(self, task: BenchmarkTaskSpec | str) -> FunctionCallingEpisode:
        if self._active_episode is not None and not self._active_episode._closed:
            raise BenchError(
                "another episode is already active on this runner; close() it first"
            )
        if isinstance(task, str):
            tid = task
            if tid not in self._agent_tasks:
                raise BenchError(f"unknown task_id {tid!r} for {self.benchmark_id!r}")
            data = self._agent_tasks[tid]
            spec = BenchmarkTaskSpec(
                task_id=tid,
                benchmark_id=self.benchmark_id,
                split=str(data.get("split") or "test"),
                prompt=str(data.get("prompt") or ""),
                domain=self.domain,
                tools=tuple(copy.deepcopy(t) for t in (data.get("tools") or ())),
                metadata={"grader_kind": self.grader_kind, "mode": self._mode},
                known_failure=tid in self._kf_task_ids,
            )
        else:
            spec = task
        ep = FunctionCallingEpisode(self, spec)
        self._active_episode = ep
        return ep

    def close(self) -> None:
        if self._active_episode is not None:
            self._active_episode._closed = True
            self._active_episode = None
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None

    # --- World-Runner Interface ---

    def available_task_ids(self) -> tuple[str, ...]:
        return tuple(self._agent_tasks.keys())

    def _reset_state(self, task_id: str) -> dict[str, Any]:
        """Internal state reset (used by both ``reset()`` and ``open_episode()``)."""
        if task_id not in self._agent_tasks:
            raise BenchError(f"unknown task_id {task_id!r} for {self.benchmark_id!r}")
        self._current_task_id = task_id
        self._turns_used = 0
        self._tool_calls = []
        self._agent_messages = []
        self._terminated = False

        init_state = self._task_init_states.get(task_id)
        if self._mode == "multi_turn":
            self._workspace = VirtualMultiTurnWorkspace(init_state)
            self._toolbench = None
        elif self._mode == "toolbench":
            self._workspace = None
            self._toolbench = ToolBenchMockExecutor(init_state)
        else:
            self._workspace = None
            self._toolbench = None

        agent_task = self._agent_tasks[task_id]
        return {
            "task_id": task_id,
            "benchmark_id": self.benchmark_id,
            "domain": self.domain,
            "prompt": str(agent_task.get("prompt") or ""),
            "tools": copy.deepcopy(list(agent_task.get("tools") or ())),
            "max_turns": self._max_turns,
        }

    def reset(self, task_id: str) -> dict[str, Any]:
        """Reset per-episode isolated state and return STRICTLY agent-visible fields ONLY."""
        if self._active_episode is not None and not self._active_episode._closed:
            raise BenchError(
                "cannot reset runner while an episode is active; close() the episode first"
            )
        return self._reset_state(task_id)

    def call_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self._current_task_id is None:
            raise BenchError("runner.reset(task_id) must be called before call_tool()")
        if arguments is not None and not isinstance(arguments, Mapping):
            raise BenchError(
                f"tool arguments for {tool_name!r} must be a mapping, got {type(arguments).__name__}"
            )
        args = copy.deepcopy(dict(arguments or {}))

        if self._terminated:
            return {
                "tool_name": tool_name,
                "result": "Error: episode already terminated",
                "error": True,
                "done": True,
                "turns_used": self._turns_used,
                "max_turns": self._max_turns,
            }

        if self._turns_used >= self._max_turns:
            self._turns_used += 1
            self._terminated = True
            err_msg = (
                f"Error: exceeded max_turns ({self._turns_used} > {self._max_turns})"
            )
            self._tool_calls.append(
                {
                    "turn": self._turns_used,
                    "name": str(tool_name),
                    "arguments": args,
                    "result": err_msg,
                    "error": True,
                }
            )
            return {
                "tool_name": tool_name,
                "result": err_msg,
                "error": True,
                "done": True,
                "turns_used": self._turns_used,
                "max_turns": self._max_turns,
            }

        self._turns_used += 1
        is_error = False

        if self._workspace is not None:
            result_str, is_error = self._workspace.execute(str(tool_name), args)
        elif self._toolbench is not None:
            result_str, is_error = self._toolbench.execute(str(tool_name), args)
        else:
            # BFCL AST single/multiple/parallel records call cleanly against allowed tool schema
            allowed_names = {
                _tool_name_from_schema(t)
                for t in (self._agent_tasks[self._current_task_id].get("tools") or ())
            }
            if allowed_names and not any(
                _func_names_match(allowed, str(tool_name)) for allowed in allowed_names
            ):
                is_error = True
                result_str = json.dumps(
                    {"error": f"tool {tool_name!r} is not available for this task"}
                )
            else:
                result_str = json.dumps(
                    {
                        "status": "recorded",
                        "tool": str(tool_name),
                        "arguments": args,
                    },
                    sort_keys=True,
                )

        self._tool_calls.append(
            {
                "turn": self._turns_used,
                "name": str(tool_name),
                "arguments": args,
                "result": result_str,
                "error": is_error,
            }
        )
        return {
            "tool_name": str(tool_name),
            "result": result_str,
            "error": is_error,
            "done": self._terminated,
            "turns_used": self._turns_used,
            "max_turns": self._max_turns,
        }

    def record_agent_message(self, content: str) -> None:
        self._agent_messages.append(str(content))

    def step_respond(self, content: str) -> dict[str, Any]:
        if self._current_task_id is None:
            raise BenchError(
                "runner.reset(task_id) must be called before step_respond()"
            )
        text = str(content)
        self._agent_messages.append(text)
        return {
            "recorded": True,
            "content": text,
            "turns_used": self._turns_used,
            "done": self._terminated,
        }

    def finalize(self, agent_messages: Sequence[str] | None = None) -> dict[str, Any]:
        if self._current_task_id is None:
            raise BenchError("runner.reset(task_id) must be called before finalize()")
        outputs = list(self._agent_messages)
        if agent_messages:
            outputs.extend(str(m) for m in agent_messages)

        final_state: dict[str, Any] = {}
        if self._workspace is not None:
            final_state = self._workspace.snapshot()
        elif self._toolbench is not None:
            final_state = self._toolbench.snapshot()

        return {
            "task_id": self._current_task_id,
            "benchmark_id": self.benchmark_id,
            "domain": self.domain,
            "world_runtime": self.world_runtime,
            "upstream_revision": self.upstream_revision,
            "turns_used": self._turns_used,
            "max_turns": self._max_turns,
            "tool_calls": copy.deepcopy(self._tool_calls),
            "outputs": outputs,
            "final_state": final_state,
            "terminated": self._terminated,
        }

    def grade_trial(
        self,
        raw_artifacts: Mapping[str, Any] | str | None = None,
        verifier_spec: Mapping[str, Any] | None = None,
        *,
        task_id: str | None = None,
        artifacts: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Grade a finalized episode against held-out verifier ground truth.

        Supports both the uniform protocol call ``grade_trial(raw_artifacts, verifier_spec)``
        and convenience form ``grade_trial(task_id, artifacts=...)``.
        """
        if isinstance(raw_artifacts, str):
            resolved_task_arg = raw_artifacts
            effective_artifacts = artifacts
        else:
            resolved_task_arg = task_id
            effective_artifacts = (
                raw_artifacts if raw_artifacts is not None else artifacts
            )

        art = (
            dict(effective_artifacts)
            if effective_artifacts is not None
            else self.finalize()
        )
        art_tid = str(art.get("task_id") or "").strip() or None
        vf_tid = (
            str(verifier_spec.get("task_id") or "").strip() or None
            if verifier_spec is not None
            else None
        )
        if art_tid and vf_tid and art_tid != vf_tid:
            raise BenchError(
                f"task_id mismatch between raw_artifacts ({art_tid!r}) "
                f"and verifier_spec ({vf_tid!r})"
            )
        if resolved_task_arg and art_tid and resolved_task_arg != art_tid:
            raise BenchError(
                f"task_id mismatch between explicit task_id ({resolved_task_arg!r}) "
                f"and raw_artifacts ({art_tid!r})"
            )
        if resolved_task_arg and vf_tid and resolved_task_arg != vf_tid:
            raise BenchError(
                f"task_id mismatch between explicit task_id ({resolved_task_arg!r}) "
                f"and verifier_spec ({vf_tid!r})"
            )

        resolved_id = resolved_task_arg or art_tid or vf_tid or self._current_task_id
        if not resolved_id:
            raise BenchError("task_id is required to grade a trial")

        vf: Mapping[str, Any] | None = (
            verifier_spec
            if verifier_spec is not None
            else self._verifier_tasks.get(resolved_id)
        )
        if vf is None:
            raise BenchError(
                f"held-out verifier ground truth not loaded for task {resolved_id!r}"
            )

        turns_used = int(art.get("turns_used", 0))
        max_turns = art.get("max_turns", self._max_turns)
        tool_calls = list(art.get("tool_calls") or ())
        outputs = list(art.get("outputs") or ())
        final_state = art.get("final_state") or {}

        if self.grader_kind == "bfcl_ast":
            # Support either structured tool calls OR Python call text in final assistant response
            observed: Any = tool_calls
            if not tool_calls and outputs:
                observed = outputs[-1]
            res = grade_bfcl_ast_task(
                vf.get("expected_calls") or (),
                observed,
                mode=self._mode,
                turns_used=turns_used,
                max_turns=max_turns,
            )
            return build_trusted_verdict(
                grader_kind=self.grader_kind,
                benchmark_id=self.benchmark_id,
                upstream_revision=self.upstream_revision,
                task_id=resolved_id,
                passed=bool(res["passed"]),
                reward=float(res["reward"]),
                grading_status=str(res.get("grading_status") or "graded"),
                world_runtime=self.world_runtime,
                verification_mode=self.verification_mode,
                reason=str(res["reason"]),
                turns_used=turns_used,
                max_turns=max_turns,
                details={
                    "mode": res["mode"],
                    "matched_count": res["matched_count"],
                    "observed_count": res["observed_count"],
                    "errors": res["errors"],
                },
            )

        if self.grader_kind == "bfcl_multi_turn_state":
            res = grade_bfcl_multi_turn_state_task(
                vf.get("expected_state") or {},
                final_state,
                required_calls=vf.get("expected_calls") or None,
                observed_calls=tool_calls,
                turns_used=turns_used,
                max_turns=max_turns,
            )
            return build_trusted_verdict(
                grader_kind=self.grader_kind,
                benchmark_id=self.benchmark_id,
                upstream_revision=self.upstream_revision,
                task_id=resolved_id,
                passed=bool(res["passed"]),
                reward=float(res["reward"]),
                grading_status=str(res.get("grading_status") or "graded"),
                world_runtime=self.world_runtime,
                verification_mode=self.verification_mode,
                reason=str(res["reason"]),
                turns_used=turns_used,
                max_turns=max_turns,
                details={
                    "diffs": res["diffs"],
                    "checked_keys": res["checked_keys"],
                },
            )

        # ToolBench executor grading
        res = grade_toolbench_exec_task(
            vf.get("expected_calls") or (),
            tool_calls,
            expected_state=vf.get("expected_state"),
            actual_state=final_state,
            expected_outputs=vf.get("expected_outputs") or (),
            agent_messages=outputs,
            turns_used=turns_used,
            max_turns=max_turns,
        )
        return build_trusted_verdict(
            grader_kind=self.grader_kind,
            benchmark_id=self.benchmark_id,
            upstream_revision=self.upstream_revision,
            task_id=resolved_id,
            passed=bool(res["passed"]),
            reward=float(res["reward"]),
            grading_status=str(res.get("grading_status") or "graded"),
            world_runtime=self.world_runtime,
            verification_mode=self.verification_mode,
            reason=str(res["reason"]),
            turns_used=turns_used,
            max_turns=max_turns,
            details={"errors": res["errors"]},
        )

    # --- Reproducible Two-Archive Sealing & Loading ---

    def build_sealed_world_files(
        self,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
    ) -> tuple[dict[str, bytes], dict[str, bytes]]:
        """Build strictly separated ``(env_files, suite_files)`` maps for sealing.

        ``env_files`` contains ONLY agent-visible prompts, tool schemas, and initial
        non-secret world states (ZERO expected calls, expected states, gold trajectories,
        or ``known_failure`` flags).
        ``suite_files`` contains held-out ``verifier/scenarios/<slug>.json`` files.
        """
        pinned_rev = (
            str(upstream_revision).strip()
            if upstream_revision and str(upstream_revision).strip()
            else self.upstream_revision
        )
        task_ids = (
            [tid for tid in selected_task_ids if tid in self._agent_tasks]
            if selected_task_ids is not None
            else list(self._agent_tasks.keys())
        )
        env_files: dict[str, bytes] = {}
        suite_files: dict[str, bytes] = {}

        world_cfg = {
            "world_runtime": self.world_runtime,
            "runner_kind": self.runner_kind,
            "benchmark_id": self.benchmark_id,
            "domain": self.domain,
            "grader_kind": self.grader_kind,
            "mode": self._mode,
            "upstream_revision": pinned_rev,
            "source_mode": self.source_mode,
            "source_digest": self._compute_source_digest(),
            "verification_mode": self.verification_mode,
            "default_max_turns": self._max_turns,
        }
        env_files["world/world_config.json"] = (
            json.dumps(world_cfg, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        env_files["world/tools_schema.json"] = (
            json.dumps(self.list_tools(), indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        _attach_world_checksums(env_files)

        sc_index: dict[str, str] = {}
        vf_index: dict[str, str] = {}

        for tid in task_ids:
            slug = safe_task_slug(tid)
            sc_rel = f"scenarios/{slug}/scenario.json"
            sc_index[tid] = sc_rel
            agent_payload = {
                k: v for k, v in self._agent_tasks[tid].items() if k != "known_failure"
            }
            env_files[sc_rel] = (
                json.dumps(agent_payload, indent=2, sort_keys=True, ensure_ascii=False)
                + "\n"
            ).encode("utf-8")
            init_state = self._task_init_states.get(tid)
            if init_state is not None:
                env_files[f"scenarios/{slug}/world_init.json"] = (
                    json.dumps(
                        {
                            "task_id": tid,
                            "domain": self.domain,
                            "initial_state": init_state,
                        },
                        indent=2,
                        sort_keys=True,
                        ensure_ascii=False,
                    )
                    + "\n"
                ).encode("utf-8")

            if tid in self._verifier_tasks:
                vf_rel = f"verifier/scenarios/{slug}.json"
                vf_index[tid] = vf_rel
                suite_files[vf_rel] = (
                    json.dumps(
                        self._verifier_tasks[tid],
                        indent=2,
                        sort_keys=True,
                        ensure_ascii=False,
                    )
                    + "\n"
                ).encode("utf-8")

        env_files["scenarios/index.json"] = (
            json.dumps(sc_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        suite_files["verifier/index.json"] = (
            json.dumps(vf_index, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        return env_files, suite_files

    @classmethod
    def from_sealed_release(
        cls,
        env_archive: str | Path,
        *,
        suite_archive: str | Path | None = None,
        suite_path: str | Path | None = None,
        expected_env_digest: str | None = None,
        max_turns: int | None = None,
        load_verifier: bool = True,
    ) -> FunctionCallingBenchmarkRunner:
        """Boot a ``FunctionCallingBenchmarkRunner`` cleanly from sealed release archive(s)."""
        env_root, suite_root, temp_dir = _resolve_unpacked_release_dirs(
            env_archive,
            suite_archive=suite_archive,
            suite_path=suite_path,
            expected_env_digest=expected_env_digest,
        )
        try:
            _verify_sealed_release_integrity(env_root)
            cfg = json.loads(
                (env_root / "world" / "world_config.json").read_text(encoding="utf-8")
            )
            if cfg.get("world_runtime") != WORLD_RUNTIME_FUNCTION_CALLING:
                raise BenchError(
                    f"expected world_runtime={WORLD_RUNTIME_FUNCTION_CALLING!r}, "
                    f"got {cfg.get('world_runtime')!r}"
                )
            agent_tasks, task_init_states, _, verifier_tasks = (
                _load_scenarios_from_roots(
                    env_root, suite_root, load_verifier=load_verifier
                )
            )
            resolved_max = (
                max_turns
                if max_turns is not None
                else int(cfg.get("default_max_turns", 10))
            )
            return cls(
                benchmark_id=str(cfg["benchmark_id"]),
                upstream_revision=str(cfg.get("upstream_revision") or "sealed"),
                max_turns=resolved_max,
                agent_tasks=agent_tasks,
                task_init_states=task_init_states,
                verifier_tasks=verifier_tasks,
                source_mode=str(cfg.get("source_mode") or SOURCE_MODE_BUNDLED_SUITE),
                verification_mode=str(
                    cfg.get("verification_mode") or VERIFICATION_MODE_BUNDLED_SUITE
                ),
                _temp_dir=temp_dir,
            )
        except Exception:
            if temp_dir is not None:
                temp_dir.cleanup()
            raise

    # --- Reference Parity Verification ---

    def run_reference_parity(
        self,
        *,
        runtime_config: Mapping[str, Any] | None = None,
        upstream_runtime_config: Mapping[str, Any] | None = None,
        sample_size: int | None = None,
    ) -> dict[str, Any]:
        """Replay gold trajectories + dedicated known-failure control to verify grader parity."""
        meta = SUPPORTED_FUNCTION_CALLING_BENCHMARKS[self.benchmark_id]
        upstream_cfg = dict(
            upstream_runtime_config or {"max_turns": int(meta["default_max_turns"])}
        )
        upstream_max_turns = int(
            upstream_cfg.get("max_turns", meta["default_max_turns"])
        )
        effective_cfg = dict(runtime_config or {"max_turns": self._max_turns})
        hosted_max_turns = int(effective_cfg.get("max_turns", self._max_turns))
        limit = max(1, int(sample_size)) if sample_size is not None else 10

        prev_max = self._max_turns
        rows: list[dict[str, Any]] = []
        mismatch: dict[str, Any] | None = None

        all_ids = list(self._agent_tasks.keys())
        normal_ids = [tid for tid in all_ids if tid not in self._kf_task_ids][:limit]
        kf_ids = [tid for tid in all_ids if tid in self._kf_task_ids]
        kf_tid = kf_ids[0] if kf_ids else (all_ids[-1] if all_ids else None)

        try:
            self._max_turns = hosted_max_turns
            for tid in normal_ids:
                vf = self._verifier_tasks.get(tid) or {}
                self.reset(tid)
                for call in vf.get("gold_calls") or ():
                    self.call_tool(str(call["name"]), dict(call.get("arguments") or {}))
                if vf.get("gold_message"):
                    self.record_agent_message(str(vf["gold_message"]))
                verdict = self.grade_trial(tid)
                ho = "pass" if verdict["passed"] else "fail"
                up = "pass"
                is_match = ho == up
                rows.append(
                    {
                        "task": tid,
                        "upstream": up,
                        "hosted": ho,
                        "match": is_match,
                        "known_failure": False,
                    }
                )
                if not is_match and mismatch is None:
                    mismatch = {
                        "task": tid,
                        "why": verdict["reason"],
                        "fix_action": (
                            "raise_limit_to_match"
                            if hosted_max_turns < upstream_max_turns
                            else "match_upstream_config"
                        ),
                        "fix_label": (
                            "Raise limit to match"
                            if hosted_max_turns < upstream_max_turns
                            else "Match upstream config"
                        ),
                        "config_key": "max_turns",
                        "current_value": hosted_max_turns,
                        "upstream_value": upstream_max_turns,
                    }

            if kf_tid is not None:
                vf = self._verifier_tasks.get(kf_tid) or {}
                self.reset(kf_tid)
                for call in vf.get("kf_calls") or ():
                    self.call_tool(str(call["name"]), dict(call.get("arguments") or {}))
                verdict = self.grade_trial(kf_tid)
                ho = "pass" if verdict["passed"] else "fail"
                up = "fail"
                kf_match = ho == "fail" and up == "fail"
                rows.append(
                    {
                        "task": kf_tid,
                        "upstream": up,
                        "hosted": ho,
                        "match": kf_match,
                        "known_failure": True,
                    }
                )
                if not kf_match and mismatch is None:
                    mismatch = {
                        "task": kf_tid,
                        "why": "known-failure control unexpectedly passed",
                        "fix_action": "match_upstream_config",
                        "fix_label": "Match upstream config",
                        "config_key": "max_turns",
                        "current_value": hosted_max_turns,
                        "upstream_value": upstream_max_turns,
                    }
        finally:
            self._max_turns = prev_max

        if mismatch is None and hosted_max_turns != upstream_max_turns:
            mismatch = {
                "task": "__runtime_config__",
                "why": (
                    f"Hosted max_turns={hosted_max_turns} deviates from upstream "
                    f"default {upstream_max_turns}."
                ),
                "fix_action": (
                    "raise_limit_to_match"
                    if hosted_max_turns < upstream_max_turns
                    else "match_upstream_config"
                ),
                "fix_label": (
                    "Raise limit to match"
                    if hosted_max_turns < upstream_max_turns
                    else "Match upstream config"
                ),
                "config_key": "max_turns",
                "current_value": hosted_max_turns,
                "upstream_value": upstream_max_turns,
            }

        digest = self._compute_source_digest()
        matched = sum(1 for r in rows if r["match"])
        kf_rows = [r for r in rows if r["known_failure"]]
        return {
            "verification_mode": (
                VERIFICATION_MODE_LIVE_UPSTREAM
                if self.verification_mode == VERIFICATION_MODE_LIVE_UPSTREAM
                else VERIFICATION_MODE_BUNDLED_SUITE
            ),
            "source_mode": self.source_mode,
            "world_runtime": self.world_runtime,
            "rows": rows,
            "mismatch": mismatch,
            "matched": matched,
            "total": len(rows),
            "known_failures": len(kf_rows),
            "known_failure_task": kf_tid,
            "known_failure_matched": bool(kf_rows) and all(r["match"] for r in kf_rows),
            "source_digest": digest,
            "fixture_digest": digest,
        }


__all__ = [
    "ENV_BFCL_PATH",
    "ENV_TOOLBENCH_PATH",
    "MULTI_TURN_TOOL_SCHEMAS",
    "SUPPORTED_FUNCTION_CALLING_BENCHMARKS",
    "TOOLBENCH_TOOL_SCHEMAS",
    "FunctionCallingBenchmarkRunner",
    "FunctionCallingEpisode",
    "ToolBenchMockExecutor",
    "VirtualMultiTurnWorkspace",
    "grade_bfcl_ast_task",
    "grade_bfcl_multi_turn_state_task",
    "grade_toolbench_exec_task",
    "parse_python_tool_calls",
]
