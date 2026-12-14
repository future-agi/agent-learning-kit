"""Runner 3: Verifiable Reasoning & Code Benchmark Runner.

Self-contained executable benchmark runner supporting:
- ``reasoning-core-symbolic`` (``grader_kind="symbolic_verifier"``)
- ``gsm8k`` (``grader_kind="numeric_exact"``)
- ``math-500`` (``grader_kind="math_symbolic"``)
- ``humaneval-plus`` (``grader_kind="code_sandbox_tests"``)
- ``mbpp-plus`` (``grader_kind="code_sandbox_tests"``)

All grading is 100% self-contained and deterministic (ZERO ``eval()``, ZERO
external benchmark SaaS APIs). Code execution runs strictly inside an isolated
``python -I`` subprocess in a fresh temporary directory with stripped env,
strict timeout, and bounded stdout/stderr. Held-out unit tests, expected
answers, verifier specs, and gold solutions are NEVER leaked into ``reset()``
or ``environment_release.tar.gz``.
"""

from __future__ import annotations

import ast
import builtins
import copy
import hashlib
import heapq
import json
import math
import os
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import Any

from .._errors import BenchError
from ..runner_protocol import (
    RUNNER_KIND_VERIFIABLE_REASONING,
    SOURCE_MODE_BUNDLED_SUITE,
    VERIFICATION_MODE_BUNDLED_SUITE,
    VERIFICATION_MODE_LIVE_UPSTREAM,
    WORLD_RUNTIME_VERIFIABLE_REASONING,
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

ENV_REASONING_CORE_PATH = "ALK_REASONING_CORE_PATH"
ENV_GSM8K_PATH = "ALK_GSM8K_PATH"
ENV_MATH500_PATH = "ALK_MATH500_PATH"
ENV_HUMANEVAL_PLUS_PATH = "ALK_HUMANEVAL_PLUS_PATH"
ENV_MBPP_PLUS_PATH = "ALK_MBPP_PLUS_PATH"

SUPPORTED_VERIFIABLE_REASONING_BENCHMARKS: dict[str, dict[str, Any]] = {
    "reasoning-core-symbolic": {
        "domain": "symbolic_reasoning",
        "grader_kind": "symbolic_verifier",
        "env_var": ENV_REASONING_CORE_PATH,
        "default_revision": "reasoning-core-2025.02",
        "default_max_turns": 4,
        "kf_task_id": "rc-symbolic-kf",
    },
    "gsm8k": {
        "domain": "grade_school_math",
        "grader_kind": "numeric_exact",
        "env_var": ENV_GSM8K_PATH,
        "default_revision": "gsm8k-main-2024",
        "default_max_turns": 4,
        "kf_task_id": "gsm8k-kf",
    },
    "math-500": {
        "domain": "competition_math",
        "grader_kind": "math_symbolic",
        "env_var": ENV_MATH500_PATH,
        "default_revision": "math-500-2024",
        "default_max_turns": 4,
        "kf_task_id": "math500-kf",
    },
    "humaneval-plus": {
        "domain": "code_generation",
        "grader_kind": "code_sandbox_tests",
        "env_var": ENV_HUMANEVAL_PLUS_PATH,
        "default_revision": "evalplus-humaneval-v0.1.10",
        "default_max_turns": 8,
        "kf_task_id": "humaneval-kf",
    },
    "mbpp-plus": {
        "domain": "code_generation",
        "grader_kind": "code_sandbox_tests",
        "env_var": ENV_MBPP_PLUS_PATH,
        "default_revision": "evalplus-mbpp-v0.2.0",
        "default_max_turns": 8,
        "kf_task_id": "mbpp-kf",
    },
}

MAX_SANDBOX_OUTPUT_BYTES = 65536
DEFAULT_CODE_TIMEOUT_SECONDS = 5.0
MAX_GSM8K_INPUT_CHARS = 2048
MAX_GSM8K_EXPONENT = 1000
MAX_MATH_EXPR_CHARS = 1024
MAX_MATH_AST_NODES = 256
MAX_RATIONAL_BITS = 4096
MAX_RATIONAL_EXPONENT = 64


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


SUBMIT_ANSWER_TOOL = _openai_tool(
    "submit_answer",
    "Submit your final answer for deterministic programmatic verification.",
    {"answer": {"type": "string", "description": "Final answer string."}},
    required=("answer",),
)

CODE_BENCHMARK_TOOLS: tuple[dict[str, Any], ...] = (
    _openai_tool(
        "run_sample_check",
        "Run ONLY the public smoke-test example(s) against candidate Python code in an isolated sandbox.",
        {"code": {"type": "string", "description": "Candidate Python source code."}},
        required=("code",),
    ),
    _openai_tool(
        "submit_code",
        "Submit final Python implementation for grading against held-out unit tests.",
        {"code": {"type": "string", "description": "Final Python source code."}},
        required=("code",),
    ),
)


# =====================================================================================
# 1. Programmatic Symbolic Verifiers (reasoning-core-symbolic)
# =====================================================================================

_PROP_TOKEN_RE = re.compile(
    r"\s*(?:(<->|↔|->|→|\(|\)|~|¬|&|∧|\||∨)|\b(AND|OR|NOT|IMPLIES|IFF|TRUE|FALSE)\b|([A-Za-z_][A-Za-z0-9_]*))"
)


class _PropParser:
    """Pure-Python recursive-descent parser for propositional logic formulas."""

    def __init__(self, expr: str) -> None:
        tokens: list[tuple[str, str]] = []
        pos = 0
        s = expr.strip()
        while pos < len(s):
            if s[pos].isspace():
                pos += 1
                continue
            m = _PROP_TOKEN_RE.match(s, pos)
            if not m:
                raise ValueError(f"unexpected character {s[pos]!r} at pos {pos}")
            pos = m.end()
            sym, kw, ident = m.groups()
            if sym:
                if sym in ("<->", "↔"):
                    tokens.append(("IFF", sym))
                elif sym in ("->", "→"):
                    tokens.append(("IMPLIES", sym))
                elif sym in ("~", "¬"):
                    tokens.append(("NOT", sym))
                elif sym in ("&", "∧"):
                    tokens.append(("AND", sym))
                elif sym in ("|", "∨"):
                    tokens.append(("OR", sym))
                elif sym == "(":
                    tokens.append(("LPAREN", sym))
                elif sym == ")":
                    tokens.append(("RPAREN", sym))
            elif kw:
                up = kw.upper()
                if up in ("TRUE", "FALSE"):
                    tokens.append(("CONST", up))
                else:
                    tokens.append((up, up))
            elif ident:
                up = ident.upper()
                if up in ("AND", "OR", "NOT", "IMPLIES", "IFF"):
                    tokens.append((up, up))
                elif up in ("TRUE", "FALSE"):
                    tokens.append(("CONST", up))
                else:
                    tokens.append(("VAR", ident))
        self.tokens = tokens
        self.idx = 0

    def _peek(self) -> tuple[str, str] | None:
        return self.tokens[self.idx] if self.idx < len(self.tokens) else None

    def _consume(self, expected: str | None = None) -> tuple[str, str]:
        tok = self._peek()
        if tok is None:
            raise ValueError("unexpected end of propositional formula")
        if expected is not None and tok[0] != expected:
            raise ValueError(f"expected {expected}, got {tok[0]}")
        self.idx += 1
        return tok

    def parse(self) -> Any:
        node = self._parse_iff()
        if self._peek() is not None:
            raise ValueError(f"unexpected trailing token {self._peek()}")
        return node

    def _parse_iff(self) -> Any:
        left = self._parse_implies()
        while self._peek() and self._peek()[0] == "IFF":  # type: ignore[index]
            self._consume("IFF")
            left = ("IFF", left, self._parse_implies())
        return left

    def _parse_implies(self) -> Any:
        left = self._parse_or()
        if self._peek() and self._peek()[0] == "IMPLIES":  # type: ignore[index]
            self._consume("IMPLIES")
            return ("IMPLIES", left, self._parse_implies())
        return left

    def _parse_or(self) -> Any:
        left = self._parse_and()
        while self._peek() and self._peek()[0] == "OR":  # type: ignore[index]
            self._consume("OR")
            left = ("OR", left, self._parse_and())
        return left

    def _parse_and(self) -> Any:
        left = self._parse_not()
        while self._peek() and self._peek()[0] == "AND":  # type: ignore[index]
            self._consume("AND")
            left = ("AND", left, self._parse_not())
        return left

    def _parse_not(self) -> Any:
        if self._peek() and self._peek()[0] == "NOT":  # type: ignore[index]
            self._consume("NOT")
            return ("NOT", self._parse_not())
        return self._parse_atom()

    def _parse_atom(self) -> Any:
        tok = self._peek()
        if tok is None:
            raise ValueError("unexpected end of formula")
        if tok[0] == "LPAREN":
            self._consume("LPAREN")
            inner = self._parse_iff()
            self._consume("RPAREN")
            return inner
        if tok[0] == "CONST":
            self._consume("CONST")
            return ("CONST", tok[1] == "TRUE")
        if tok[0] == "VAR":
            self._consume("VAR")
            return ("VAR", tok[1])
        raise ValueError(f"unexpected token {tok!r}")


def _eval_prop_ast(node: Any, env: Mapping[str, bool]) -> bool:
    op = node[0]
    if op == "CONST":
        return bool(node[1])
    if op == "VAR":
        if node[1] not in env:
            raise ValueError(f"missing truth assignment for variable {node[1]!r}")
        return bool(env[node[1]])
    if op == "NOT":
        return not _eval_prop_ast(node[1], env)
    if op == "AND":
        return _eval_prop_ast(node[1], env) and _eval_prop_ast(node[2], env)
    if op == "OR":
        return _eval_prop_ast(node[1], env) or _eval_prop_ast(node[2], env)
    if op == "IMPLIES":
        return (not _eval_prop_ast(node[1], env)) or _eval_prop_ast(node[2], env)
    if op == "IFF":
        return _eval_prop_ast(node[1], env) == _eval_prop_ast(node[2], env)
    raise ValueError(f"unknown AST node {op!r}")


def _collect_prop_vars(node: Any, out: set[str]) -> None:
    op = node[0]
    if op == "VAR":
        out.add(node[1])
    elif op == "NOT":
        _collect_prop_vars(node[1], out)
    elif op in ("AND", "OR", "IMPLIES", "IFF"):
        _collect_prop_vars(node[1], out)
        _collect_prop_vars(node[2], out)


def _parse_truth_assignment(text: str) -> dict[str, bool]:
    cleaned = str(text or "").strip()
    if cleaned.startswith("{"):
        parsed = json.loads(cleaned)
        if not isinstance(parsed, Mapping):
            raise ValueError("JSON truth assignment must be an object")
        out: dict[str, bool] = {}
        for k, v in parsed.items():
            if isinstance(v, bool):
                out[str(k).strip()] = v
            elif str(v).strip().lower() in ("true", "1", "t", "yes"):
                out[str(k).strip()] = True
            elif str(v).strip().lower() in ("false", "0", "f", "no"):
                out[str(k).strip()] = False
            else:
                raise ValueError(f"invalid boolean value {v!r} for {k!r}")
        return out

    pairs = re.findall(
        r"\b([A-Za-z_][A-Za-z0-9_]*)\s*(?:=|:)\s*(true|false|1|0|t|f)\b",
        cleaned,
        flags=re.IGNORECASE,
    )
    if not pairs:
        raise ValueError(
            "no variable truth assignments found (expected e.g. 'A=True, B=False')"
        )
    out = {}
    for var, val in pairs:
        out[var] = val.lower() in ("true", "1", "t")
    return out


def verify_propositional_logic(
    spec: Mapping[str, Any], submitted: str
) -> tuple[bool, str]:
    """Programmatic verifier for SAT assignment and propositional entailment tasks."""
    subtype = str(spec.get("subtype") or "sat_assignment")
    if subtype == "sat_assignment":
        formulas = [str(f) for f in (spec.get("formulas") or ())]
        if not formulas:
            raise BenchError("propositional SAT spec missing formulas")
        try:
            env = _parse_truth_assignment(submitted)
        except (ValueError, json.JSONDecodeError) as exc:
            return False, f"invalid truth assignment: {exc}"
        for idx, formula in enumerate(formulas):
            ast_node = _PropParser(formula).parse()
            try:
                satisfied = _eval_prop_ast(ast_node, env)
            except ValueError as exc:
                return False, str(exc)
            if not satisfied:
                return False, f"clause #{idx + 1} not satisfied by submitted assignment"
        return True, f"assignment satisfies all {len(formulas)} propositional clauses"

    if subtype == "entailment":
        premises = [_PropParser(str(p)).parse() for p in (spec.get("premises") or ())]
        conclusion = _PropParser(str(spec["conclusion"])).parse()
        variables: set[str] = set()
        for p in premises:
            _collect_prop_vars(p, variables)
        _collect_prop_vars(conclusion, variables)
        var_list = sorted(variables)
        if len(var_list) > 16:
            raise BenchError(
                "propositional entailment exceeds 16-variable truth table cap"
            )
        entailed = True
        for mask in range(1 << len(var_list)):
            env = {var_list[i]: bool((mask >> i) & 1) for i in range(len(var_list))}
            if all(_eval_prop_ast(p, env) for p in premises):
                if not _eval_prop_ast(conclusion, env):
                    entailed = False
                    break
        norm = str(submitted or "").strip().lower()
        # Accept explicit yes/no/true/false/entailed/not_entailed tokens
        if re.search(r"\b(not[_\s]+entailed|false|no|invalid|does not entail)\b", norm):
            agent_ans: bool | None = False
        elif re.search(r"\b(entailed|true|yes|valid)\b", norm):
            agent_ans = True
        else:
            return (
                False,
                "could not parse entailment verdict (expected entailed/not_entailed or true/false)",
            )
        if agent_ans == entailed:
            return True, "entailment verdict verified via exact truth table"
        return False, "entailment verdict does not match truth-table semantics"

    raise BenchError(f"unsupported propositional logic subtype {subtype!r}")


def _parse_action_sequence(submitted: str) -> list[tuple[str, tuple[str, ...]]]:
    cleaned = str(submitted or "").strip()
    raw_steps: list[str] = []
    if cleaned.startswith("["):
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, list):
                raw_steps = [str(s).strip() for s in parsed if str(s).strip()]
        except json.JSONDecodeError:
            pass
    if not raw_steps:
        # Match action(arg1, arg2) tokens in order
        matches = re.findall(r"[A-Za-z_][A-Za-z0-9_]*\([^()]*\)", cleaned)
        if matches:
            raw_steps = matches
        else:
            raw_steps = [
                part.strip() for part in re.split(r"[\n;]+", cleaned) if part.strip()
            ]

    actions: list[tuple[str, tuple[str, ...]]] = []
    for step in raw_steps:
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\(([^()]*)\)", step.strip())
        if not m:
            raise ValueError(f"malformed plan action {step!r}")
        act_name = m.group(1).strip().lower()
        args = tuple(a.strip().lower() for a in m.group(2).split(",") if a.strip())
        actions.append((act_name, args))
    return actions


def _blocks_world_transition(
    action: str, args: tuple[str, ...]
) -> tuple[set[str], set[str], set[str]]:
    """Return ``(preconditions, add_effects, del_effects)`` for classic STRIPS Blocks World."""
    if action == "pickup" and len(args) == 1:
        x = args[0]
        return (
            {f"on_table({x})", f"clear({x})", "hand_empty"},
            {f"holding({x})"},
            {f"on_table({x})", f"clear({x})", "hand_empty"},
        )
    if action == "putdown" and len(args) == 1:
        x = args[0]
        return (
            {f"holding({x})"},
            {f"on_table({x})", f"clear({x})", "hand_empty"},
            {f"holding({x})"},
        )
    if action == "unstack" and len(args) == 2:
        x, y = args
        return (
            {f"on({x},{y})", f"clear({x})", "hand_empty"},
            {f"holding({x})", f"clear({y})"},
            {f"on({x},{y})", f"clear({x})", "hand_empty"},
        )
    if action == "stack" and len(args) == 2:
        x, y = args
        return (
            {f"holding({x})", f"clear({y})"},
            {f"on({x},{y})", f"clear({x})", "hand_empty"},
            {f"holding({x})", f"clear({y})"},
        )
    raise ValueError(f"unknown blocks-world action {action}({', '.join(args)})")


def _norm_predicate(pred: str) -> str:
    return re.sub(r"\s+", "", str(pred).strip().lower())


def verify_strips_plan(spec: Mapping[str, Any], submitted: str) -> tuple[bool, str]:
    """Replay a STRIPS / Blocks-World plan step by step to verify preconditions and goal."""
    state = {_norm_predicate(p) for p in (spec.get("initial_state") or ())}
    goal = {_norm_predicate(p) for p in (spec.get("goal_state") or ())}
    custom_ops = spec.get("operators") or {}
    max_steps = spec.get("max_steps")

    try:
        actions = _parse_action_sequence(submitted)
    except ValueError as exc:
        return False, str(exc)

    if not actions:
        return False, "empty plan submitted"
    if max_steps is not None and len(actions) > int(max_steps):
        return False, f"plan length {len(actions)} exceeds max_steps={max_steps}"

    for step_idx, (act_name, args) in enumerate(actions, start=1):
        sig = f"{act_name}({','.join(args)})"
        if sig in custom_ops:
            op = custom_ops[sig]
            pre = {_norm_predicate(p) for p in (op.get("preconditions") or ())}
            add = {_norm_predicate(p) for p in (op.get("add") or ())}
            delete = {_norm_predicate(p) for p in (op.get("delete") or ())}
        else:
            try:
                pre, add, delete = _blocks_world_transition(act_name, args)
            except ValueError as exc:
                return False, f"step {step_idx}: {exc}"

        missing_pre = pre - state
        if missing_pre:
            return (
                False,
                f"step {step_idx} ({sig}) violated precondition(s): {sorted(missing_pre)}",
            )
        state = (state - delete) | add

    unmet_goal = goal - state
    if unmet_goal:
        return (
            False,
            f"plan finished without satisfying goal predicate(s): {len(unmet_goal)} unmet",
        )
    return True, f"STRIPS plan verified in {len(actions)} valid step(s)"


def verify_cfg_task(spec: Mapping[str, Any], submitted: str) -> tuple[bool, str]:
    """Programmatic verifier for Context-Free Grammar derivation and membership tasks."""
    start = str(spec.get("start") or "S")
    productions: dict[str, list[str]] = {
        str(lhs): [str(rhs) for rhs in rhss]
        for lhs, rhss in (spec.get("productions") or {}).items()
    }
    subtype = str(spec.get("subtype") or "derivation")

    if subtype == "derivation":
        target = str(spec["target"]).strip()
        raw = str(submitted or "").strip()
        steps = [s.strip() for s in re.split(r"=>|->|\n", raw) if s.strip()]
        if len(steps) < 2:
            return (
                False,
                "derivation must contain at least 2 sentential forms separated by '=>'",
            )
        if steps[0] != start:
            return False, f"derivation must start from {start!r}, got {steps[0]!r}"
        if steps[-1] != target:
            return False, f"derivation ended at {steps[-1]!r} instead of target string"
        for idx in range(len(steps) - 1):
            cur, nxt = steps[idx], steps[idx + 1]
            valid_step = False
            for lhs, rhss in productions.items():
                pos = 0
                while True:
                    found = cur.find(lhs, pos)
                    if found == -1:
                        break
                    for rhs in rhss:
                        replacement = "" if rhs in ("ε", "epsilon", "EPS") else rhs
                        cand = cur[:found] + replacement + cur[found + len(lhs) :]
                        if cand == nxt:
                            valid_step = True
                            break
                    if valid_step:
                        break
                    pos = found + 1
                if valid_step:
                    break
            if not valid_step:
                return (
                    False,
                    f"invalid CFG production step #{idx + 1}: {cur!r} => {nxt!r}",
                )
        return (
            True,
            f"CFG derivation verified across {len(steps) - 1} production step(s)",
        )

    if subtype == "membership":
        candidate = str(spec["candidate"])
        # Bounded memoized earley/DFS membership check for unambiguous/acyclic CFGs
        memo: dict[tuple[str, str], bool] = {}

        def _can_derive(sym: str, target_str: str, depth: int) -> bool:
            if depth > 40:
                return False
            key = (sym, target_str)
            if key in memo:
                return memo[key]
            if sym not in productions:
                res = sym == target_str
                memo[key] = res
                return res
            for rhs in productions[sym]:
                if rhs in ("ε", "epsilon", "EPS"):
                    if target_str == "":
                        memo[key] = True
                        return True
                    continue
                if _match_seq(rhs, target_str, depth + 1):
                    memo[key] = True
                    return True
            memo[key] = False
            return False

        def _match_seq(seq: str, target_str: str, depth: int) -> bool:
            if not seq:
                return target_str == ""
            first, rest = seq[0], seq[1:]
            if first not in productions:
                if target_str.startswith(first):
                    return _match_seq(rest, target_str[len(first) :], depth)
                return False
            for split_idx in range(len(target_str) + 1):
                if _can_derive(first, target_str[:split_idx], depth) and _match_seq(
                    rest, target_str[split_idx:], depth
                ):
                    return True
            return False

        is_member = _can_derive(start, candidate, 0)
        norm = str(submitted or "").strip().lower()
        if re.search(r"\b(no|false|not in|invalid|rejected)\b", norm):
            agent_ans = False
        elif re.search(r"\b(yes|true|in language|valid|accepted)\b", norm):
            agent_ans = True
        else:
            return False, "could not parse CFG membership verdict (expected yes/no)"
        if agent_ans == is_member:
            return True, "CFG membership verdict verified programmatically"
        return False, "CFG membership verdict incorrect"

    raise BenchError(f"unsupported CFG subtype {subtype!r}")


def verify_graph_path(spec: Mapping[str, Any], submitted: str) -> tuple[bool, str]:
    """Verify submitted node path is valid and achieves exact Dijkstra shortest-path cost."""
    graph: dict[str, dict[str, float]] = {
        str(u): {str(v): float(w) for v, w in nbrs.items()}
        for u, nbrs in (spec.get("graph") or {}).items()
    }
    start = str(spec["start"])
    target = str(spec["target"])

    # Compute exact optimal shortest-path cost via Dijkstra
    dist: dict[str, float] = {start: 0.0}
    pq: list[tuple[float, str]] = [(0.0, start)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist.get(u, math.inf):
            continue
        for v, w in graph.get(u, {}).items():
            nd = d + w
            if nd < dist.get(v, math.inf):
                dist[v] = nd
                heapq.heappush(pq, (nd, v))
    if target not in dist:
        raise BenchError(f"no path exists from {start!r} to {target!r} in graph spec")
    optimal_cost = dist[target]

    raw = str(submitted or "").strip()
    nodes: list[str] = []
    if raw.startswith("["):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                nodes = [str(n).strip() for n in parsed if str(n).strip()]
        except json.JSONDecodeError:
            pass
    if not nodes:
        nodes = [
            tok.strip() for tok in re.split(r"\s*(?:->|→|,|\s+)\s*", raw) if tok.strip()
        ]

    if len(nodes) < 2:
        return False, "submitted graph path must include at least 2 nodes"
    if nodes[0] != start or nodes[-1] != target:
        return False, f"path must start at {start!r} and end at {target!r}"

    total_cost = 0.0
    for u, v in zip(nodes, nodes[1:]):
        nbrs = graph.get(u) or {}
        if v not in nbrs:
            return False, f"invalid graph edge {u!r} -> {v!r}"
        total_cost += nbrs[v]

    if not math.isclose(total_cost, optimal_cost, rel_tol=1e-6, abs_tol=1e-9):
        return (
            False,
            f"path cost {total_cost:g} is suboptimal (does not achieve shortest path)",
        )
    return True, f"shortest graph path verified (cost={total_cost:g})"


def verify_modular_arithmetic(
    spec: Mapping[str, Any], submitted: str
) -> tuple[bool, str]:
    """Verify submitted integer satisfies every modular congruence and range constraint."""
    matches = re.findall(r"-?\d+", str(submitted or ""))
    if not matches:
        return False, "no integer found in submitted answer"
    x = int(matches[-1])
    min_val = spec.get("min_value")
    max_val = spec.get("max_value")
    if min_val is not None and x < int(min_val):
        return False, f"submitted value {x} is below allowed minimum {min_val}"
    if max_val is not None and x > int(max_val):
        return False, f"submitted value {x} exceeds allowed maximum {max_val}"
    congruences = spec.get("congruences") or ()
    for idx, cong in enumerate(congruences, start=1):
        mod = int(cong["mod"])
        rem = int(cong["rem"])
        if x % mod != rem % mod:
            return False, f"congruence #{idx} (mod {mod}) not satisfied"
    return True, f"integer solution satisfied all {len(congruences)} congruence(s)"


def grade_symbolic_reasoning_task(
    verifier_spec: Mapping[str, Any],
    submitted_text: str,
    *,
    turns_used: int = 0,
    max_turns: int | None = None,
) -> dict[str, Any]:
    """Dispatch programmatic symbolic verification for ``reasoning-core-symbolic``."""
    if not verifier_spec or not str(verifier_spec.get("type") or "").strip():
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "ungraded",
            "reason": "missing symbolic verifier specification",
            "verifier_type": "unknown",
        }
    if max_turns is not None and turns_used > max_turns:
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "graded",
            "reason": f"exceeded max_turns ({turns_used} > {max_turns})",
            "verifier_type": str(verifier_spec.get("type") or "unknown"),
        }
    vtype = str(verifier_spec.get("type") or "").strip().lower()
    if vtype == "propositional_logic":
        ok, reason = verify_propositional_logic(verifier_spec, submitted_text)
    elif vtype == "strips_plan":
        ok, reason = verify_strips_plan(verifier_spec, submitted_text)
    elif vtype == "cfg":
        ok, reason = verify_cfg_task(verifier_spec, submitted_text)
    elif vtype == "graph_path":
        ok, reason = verify_graph_path(verifier_spec, submitted_text)
    elif vtype == "modular_arithmetic":
        ok, reason = verify_modular_arithmetic(verifier_spec, submitted_text)
    else:
        raise BenchError(f"unsupported symbolic verifier type {vtype!r}")
    return {
        "passed": ok,
        "reward": 1.0 if ok else 0.0,
        "grading_status": "graded",
        "reason": reason,
        "verifier_type": vtype,
    }


# =====================================================================================
# 2. GSM8K Numeric Exact Equivalence Grader
# =====================================================================================


def extract_gsm8k_answer(text: str) -> str | None:
    """Extract numeric answer after ``####`` (or fallback final numeric token)."""
    raw = str(text or "").strip()
    if not raw or len(raw) > 65536:
        return None
    hash_matches = re.findall(r"####\s*([^\n]+)", raw)
    if hash_matches:
        cand = hash_matches[-1].strip()
        return cand if len(cand) <= MAX_GSM8K_INPUT_CHARS else None
    final_matches = re.findall(
        r"(?:final\s+answer|answer)\s*(?:is|:)\s*([^\n]+)", raw, flags=re.IGNORECASE
    )
    if final_matches:
        cand = final_matches[-1].strip()
        return cand if len(cand) <= MAX_GSM8K_INPUT_CHARS else None
    # Direct numeric/fraction submission
    if len(raw) <= MAX_GSM8K_INPUT_CHARS and normalize_numeric_value(raw) is not None:
        return raw
    # Last numeric token in response
    num_tokens = re.findall(r"-?\$?\d[\d,]*(?:\.\d+)?(?:[eE][+-]?\d+)?(?:/\d+)?%?", raw)
    if not num_tokens:
        return None
    cand = num_tokens[-1]
    return cand if len(cand) <= MAX_GSM8K_INPUT_CHARS else None


def _decimal_to_bounded_fraction(token: str) -> Fraction | None:
    if not token or len(token) > MAX_GSM8K_INPUT_CHARS:
        return None
    try:
        dec = Decimal(token)
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite():
        return None
    # Guard against Fraction(Decimal("1e999999999")) memory/CPU DoS hang!
    if abs(dec.adjusted()) > MAX_GSM8K_EXPONENT:
        return None
    try:
        frac = Fraction(dec)
    except (ValueError, OverflowError):
        return None
    if (
        frac.numerator.bit_length() > MAX_RATIONAL_BITS
        or frac.denominator.bit_length() > MAX_RATIONAL_BITS
    ):
        return None
    return frac


def normalize_numeric_value(raw: str) -> Fraction | None:
    """Convert numeric string (with ``$``, ``,``, ``%``, decimals, fractions) to exact ``Fraction``."""
    s = str(raw or "").strip()
    if not s or len(s) > MAX_GSM8K_INPUT_CHARS:
        return None
    s = s.rstrip(". ")
    s = s.replace(",", "").replace("$", "").replace("£", "").replace("€", "")
    s = s.strip()
    if s.endswith("%"):
        s = s[:-1].strip()
    # Extract leading numeric token if trailing unit word is attached (e.g. "42 apples")
    m = re.match(
        r"^([+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?(?:/[+-]?\d+)?)\b",
        s,
    )
    if m:
        s = m.group(1)
    if "/" in s:
        parts = s.split("/")
        if len(parts) != 2:
            return None
        num = _decimal_to_bounded_fraction(parts[0].strip())
        den = _decimal_to_bounded_fraction(parts[1].strip())
        if num is None or den is None or den == 0:
            return None
        res = num / den
        if (
            res.numerator.bit_length() > MAX_RATIONAL_BITS
            or res.denominator.bit_length() > MAX_RATIONAL_BITS
        ):
            return None
        return res
    return _decimal_to_bounded_fraction(s)


def grade_gsm8k_task(
    expected_answer: str,
    submitted_text: str,
    *,
    turns_used: int = 0,
    max_turns: int | None = None,
) -> dict[str, Any]:
    """Deterministic exact rational numeric equivalence grader for GSM8K."""
    if not str(expected_answer or "").strip():
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "ungraded",
            "reason": "missing expected numeric answer in verifier specification",
            "extracted": None,
        }
    if max_turns is not None and turns_used > max_turns:
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "graded",
            "reason": f"exceeded max_turns ({turns_used} > {max_turns})",
            "extracted": None,
        }
    exp_raw = extract_gsm8k_answer(expected_answer) or str(expected_answer)
    exp_val = normalize_numeric_value(exp_raw)
    if exp_val is None:
        raise BenchError(f"unparseable GSM8K expected answer {expected_answer!r}")

    obs_raw = extract_gsm8k_answer(submitted_text)
    if obs_raw is None:
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "graded",
            "reason": "no valid numeric answer found in submission",
            "extracted": None,
        }
    obs_val = normalize_numeric_value(obs_raw)
    if obs_val is None:
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "graded",
            "reason": "extracted numeric answer could not be parsed or exceeded numeric bounds",
            "extracted": obs_raw[:64],
        }
    passed = obs_val == exp_val
    return {
        "passed": passed,
        "reward": 1.0 if passed else 0.0,
        "grading_status": "graded",
        "reason": (
            "numeric answer matched exactly"
            if passed
            else "extracted numeric value did not match expected value"
        ),
        "extracted": obs_raw[:64],
    }


# =====================================================================================
# 3. MATH-500 Balanced \boxed{...} & Safe AST Symbolic Equivalence Grader
# =====================================================================================


def extract_boxed_answer(text: str) -> str | None:
    """Extract the LAST balanced ``\\boxed{...}`` (or ``\\fbox{...}``) span supporting nested braces."""
    raw = str(text or "")
    if not raw.strip():
        return None
    last_extracted: str | None = None
    idx = 0
    while idx < len(raw):
        found = -1
        prefix_len = 0
        for marker in ("\\boxed", "\\fbox"):
            pos = raw.find(marker, idx)
            if pos != -1 and (found == -1 or pos < found):
                found = pos
                prefix_len = len(marker)
        if found == -1:
            break
        cursor = found + prefix_len
        while cursor < len(raw) and raw[cursor].isspace():
            cursor += 1
        if cursor >= len(raw):
            break
        if raw[cursor] != "{":
            # Handle shorthand like \boxed 5
            m = re.match(r"([^\s$]+)", raw[cursor:])
            if m:
                last_extracted = m.group(1)
                idx = cursor + len(m.group(1))
            else:
                idx = cursor + 1
            continue
        depth = 0
        start_inner = cursor + 1
        end_inner = -1
        for j in range(cursor, len(raw)):
            ch = raw[j]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end_inner = j
                    break
        if end_inner == -1:
            break
        last_extracted = raw[start_inner:end_inner].strip()
        idx = end_inner + 1
    return last_extracted


def _read_balanced_group(s: str, pos: int) -> tuple[str, int] | None:
    while pos < len(s) and s[pos].isspace():
        pos += 1
    if pos >= len(s):
        return None
    if s[pos] != "{":
        # Single token (e.g. \frac12 -> '1', '2' or \sqrt2 -> '2')
        if s[pos] == "\\":
            m = re.match(r"\\[A-Za-z]+", s[pos:])
            if m:
                return m.group(0), pos + len(m.group(0))
        return s[pos], pos + 1
    depth = 0
    start = pos + 1
    for j in range(pos, len(s)):
        if s[j] == "{":
            depth += 1
        elif s[j] == "}":
            depth -= 1
            if depth == 0:
                return s[start:j], j + 1
    return None


def _replace_latex_fracs(s: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(s):
        matched_cmd = None
        for cmd in ("\\dfrac", "\\tfrac", "\\frac"):
            if s.startswith(cmd, i) and (
                i + len(cmd) >= len(s) or not s[i + len(cmd)].isalpha()
            ):
                matched_cmd = cmd
                break
        if matched_cmd:
            g1 = _read_balanced_group(s, i + len(matched_cmd))
            if g1 is not None:
                g2 = _read_balanced_group(s, g1[1])
                if g2 is not None:
                    num = _replace_latex_fracs(g1[0])
                    den = _replace_latex_fracs(g2[0])
                    out.append(f"(({num})/({den}))")
                    i = g2[1]
                    continue
        out.append(s[i])
        i += 1
    return "".join(out)


def _replace_latex_sqrts(s: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(s):
        if s.startswith("\\sqrt", i) and (i + 5 >= len(s) or not s[i + 5].isalpha()):
            pos = i + 5
            while pos < len(s) and s[pos].isspace():
                pos += 1
            root_idx: str | None = None
            if pos < len(s) and s[pos] == "[":
                close = s.find("]", pos + 1)
                if close != -1:
                    root_idx = s[pos + 1 : close].strip()
                    pos = close + 1
            grp = _read_balanced_group(s, pos)
            if grp is not None:
                inner = _replace_latex_sqrts(grp[0])
                if root_idx is not None:
                    out.append(f"(({inner})**(1/({root_idx})))")
                else:
                    out.append(f"sqrt({inner})")
                i = grp[1]
                continue
        out.append(s[i])
        i += 1
    return "".join(out)


def latex_to_safe_expr(latex: str) -> str:
    """Normalize a LaTeX math answer into a canonical arithmetic expression string."""
    s = str(latex or "").strip()
    # Strip math delimiters
    s = s.replace("\\[", "").replace("\\]", "").replace("\\(", "").replace("\\)", "")
    s = s.strip("$").strip()
    # Strip display modifiers & text wrappers
    for token in (
        "\\left",
        "\\right",
        "\\!",
        "\\,",
        "\\;",
        "\\:",
        "\\ ",
        "\\quad",
        "\\qquad",
    ):
        s = s.replace(token, "")
    s = re.sub(r"\\(?:text|mathrm|mathbf|operatorname)\{([^{}]*)\}", r"\1", s)
    s = s.replace("\\%", "").replace("%", "")
    s = s.replace("−", "-").replace("–", "-")
    s = _replace_latex_fracs(s)
    s = _replace_latex_sqrts(s)
    s = s.replace("\\pi", "pi")
    s = s.replace("\\infty", "inf")
    s = s.replace("\\cdot", "*").replace("\\times", "*")
    s = s.replace("\\div", "/")
    s = s.replace("{", "(").replace("}", ")")
    s = s.replace("^", "**")
    s = re.sub(r"\s+", "", s)
    # Insert implicit multiplication cleanly: 2pi -> 2*pi, 3sqrt(2) -> 3*sqrt(2), 2(x+1) -> 2*(x+1), )( -> )*(
    s = re.sub(r"(\d)(pi\b|sqrt\(|[a-zA-Z]\b|\()", r"\1*\2", s)
    s = re.sub(r"(\))(\d|pi\b|sqrt\(|[a-zA-Z]\b|\()", r"\1*\2", s)
    s = re.sub(r"(pi)(\d|sqrt\(|\()", r"\1*\2", s)
    return s


_SAFE_MATH_FUNCS: dict[str, Any] = {
    "sqrt": math.sqrt,
    "abs": abs,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "log": math.log,
    "exp": math.exp,
}


def _safe_eval_math_ast(
    expr: str, variables: Mapping[str, float] | None = None
) -> float | None:
    """Evaluate a restricted math AST with ZERO ``eval()``, node cap, and exponent bounds."""
    if not expr or len(expr) > MAX_MATH_EXPR_CHARS:
        return None
    try:
        tree = ast.parse(expr, mode="eval")
    except (SyntaxError, RecursionError, MemoryError):
        return None
    if sum(1 for _ in ast.walk(tree)) > MAX_MATH_AST_NODES:
        return None

    env: dict[str, float] = {"pi": math.pi, "e": math.e}
    if variables:
        env.update(variables)

    def _visit(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _visit(node.body)
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, (int, float))
            and not isinstance(node.value, bool)
        ):
            if isinstance(node.value, int) and node.value.bit_length() > 1024:
                raise OverflowError("integer literal exceeds float safe range")
            return float(node.value)
        if isinstance(node, ast.Name):
            if node.id in env:
                return float(env[node.id])
            raise ValueError(f"unknown symbol {node.id!r}")
        if isinstance(node, ast.UnaryOp):
            val = _visit(node.operand)
            if isinstance(node.op, ast.UAdd):
                return +val
            if isinstance(node.op, ast.USub):
                return -val
            raise ValueError("unsupported unary op")
        if isinstance(node, ast.BinOp):
            left = _visit(node.left)
            right = _visit(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                if right == 0:
                    raise ZeroDivisionError
                return left / right
            if isinstance(node.op, ast.Pow):
                if abs(right) > 1000 or abs(left) > 1e6:
                    raise OverflowError("exponent magnitude exceeds safe limit")
                return left**right
            raise ValueError("unsupported binary op")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            fn = _SAFE_MATH_FUNCS.get(node.func.id)
            if fn is None or node.keywords or len(node.args) != 1:
                raise ValueError("disallowed function call")
            return float(fn(_visit(node.args[0])))
        raise ValueError(f"disallowed AST node {type(node).__name__}")

    try:
        res = _visit(tree)
        if math.isnan(res) or math.isinf(res):
            return None
        return res
    except (ValueError, ZeroDivisionError, OverflowError, TypeError, RecursionError):
        return None


def _check_rational_bounds(value: Fraction) -> Fraction:
    if (
        value.numerator.bit_length() > MAX_RATIONAL_BITS
        or value.denominator.bit_length() > MAX_RATIONAL_BITS
    ):
        raise OverflowError("rational bit-length exceeded safe bound")
    return value


def _safe_eval_rational_ast(expr: str) -> Fraction | None:
    """Evaluate a purely rational AST expression to exact ``Fraction`` with bit-length bounds."""
    if not expr or len(expr) > MAX_MATH_EXPR_CHARS:
        return None
    try:
        tree = ast.parse(expr, mode="eval")
    except (SyntaxError, RecursionError, MemoryError):
        return None
    if sum(1 for _ in ast.walk(tree)) > MAX_MATH_AST_NODES:
        return None

    def _visit(node: ast.AST) -> Fraction:
        if isinstance(node, ast.Expression):
            return _visit(node.body)
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, (int, float))
            and not isinstance(node.value, bool)
        ):
            if (
                isinstance(node.value, int)
                and node.value.bit_length() > MAX_RATIONAL_BITS
            ):
                raise OverflowError("integer constant exceeds bit-length bound")
            frac = _decimal_to_bounded_fraction(str(node.value))
            if frac is None:
                raise OverflowError("numeric constant out of rational bounds")
            return _check_rational_bounds(frac)
        if isinstance(node, ast.UnaryOp):
            val = _visit(node.operand)
            if isinstance(node.op, ast.UAdd):
                return _check_rational_bounds(+val)
            if isinstance(node.op, ast.USub):
                return _check_rational_bounds(-val)
            raise ValueError("unsupported unary op")
        if isinstance(node, ast.BinOp):
            left = _visit(node.left)
            right = _visit(node.right)
            if isinstance(node.op, ast.Add):
                return _check_rational_bounds(left + right)
            if isinstance(node.op, ast.Sub):
                return _check_rational_bounds(left - right)
            if isinstance(node.op, ast.Mult):
                return _check_rational_bounds(left * right)
            if isinstance(node.op, ast.Div):
                if right == 0:
                    raise ZeroDivisionError
                return _check_rational_bounds(left / right)
            if isinstance(node.op, ast.Pow):
                if right.denominator != 1 or not (
                    0 <= abs(right.numerator) <= MAX_RATIONAL_EXPONENT
                ):
                    raise ValueError("non-integer or large rational exponent")
                exp = right.numerator
                base_bits = max(
                    left.numerator.bit_length(), left.denominator.bit_length()
                )
                if base_bits * abs(exp) > MAX_RATIONAL_BITS:
                    raise OverflowError(
                        "predicted rational power exceeds bit-length bound"
                    )
                return _check_rational_bounds(left**exp)
            raise ValueError("unsupported binary op")
        raise ValueError("non-rational AST node")

    try:
        return _visit(tree)
    except (
        ValueError,
        ZeroDivisionError,
        InvalidOperation,
        OverflowError,
        RecursionError,
        MemoryError,
    ):
        return None


def _extract_free_variables(expr: str) -> set[str]:
    if not expr or len(expr) > MAX_MATH_EXPR_CHARS:
        return set()
    try:
        tree = ast.parse(expr, mode="eval")
    except (SyntaxError, RecursionError, MemoryError):
        return set()
    if sum(1 for _ in ast.walk(tree)) > MAX_MATH_AST_NODES:
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Name)
            and node.id not in _SAFE_MATH_FUNCS
            and node.id not in ("pi", "e")
        ):
            names.add(node.id)
    return names


def _math_expressions_equivalent(expected_raw: str, observed_raw: str) -> bool:
    if (
        len(str(expected_raw or "")) > MAX_MATH_EXPR_CHARS
        or len(str(observed_raw or "")) > MAX_MATH_EXPR_CHARS
    ):
        return False
    exp_expr = latex_to_safe_expr(expected_raw)
    obs_expr = latex_to_safe_expr(observed_raw)
    if not exp_expr or not obs_expr or len(obs_expr) > MAX_MATH_EXPR_CHARS:
        return False
    if exp_expr.lower() == obs_expr.lower():
        return True

    # Handle interval / tuple expressions like (-inf,3] or (1,2)
    if (
        len(exp_expr) >= 2
        and len(obs_expr) >= 2
        and exp_expr[0] in "(["
        and exp_expr[-1] in ")]"
        and exp_expr[0] == obs_expr[0]
        and exp_expr[-1] == obs_expr[-1]
        and "," in exp_expr
        and "," in obs_expr
    ):
        exp_parts = [p.strip() for p in exp_expr[1:-1].split(",")]
        obs_parts = [p.strip() for p in obs_expr[1:-1].split(",")]
        if len(exp_parts) == len(obs_parts):
            return all(
                _math_expressions_equivalent(a, b) for a, b in zip(exp_parts, obs_parts)
            )

    # Handle comma-separated solution lists (e.g. "2, 5" == "5, 2")
    if (
        "," in exp_expr
        and "," in obs_expr
        and exp_expr[0] not in "(["
        and obs_expr[0] not in "(["
    ):
        exp_parts = [p.strip() for p in exp_expr.split(",")]
        obs_parts = [p.strip() for p in obs_expr.split(",")]
        if len(exp_parts) == len(obs_parts):
            used = [False] * len(obs_parts)
            for ep in exp_parts:
                found = False
                for j, op in enumerate(obs_parts):
                    if not used[j] and _math_expressions_equivalent(ep, op):
                        used[j] = True
                        found = True
                        break
                if not found:
                    return False
            return True

    # Exact rational equivalence
    exp_rat = _safe_eval_rational_ast(exp_expr)
    obs_rat = _safe_eval_rational_ast(obs_expr)
    if exp_rat is not None and obs_rat is not None:
        return exp_rat == obs_rat

    # Numeric float equivalence for radicals / pi / trig constants
    exp_flt = _safe_eval_math_ast(exp_expr)
    obs_flt = _safe_eval_math_ast(obs_expr)
    if exp_flt is not None and obs_flt is not None:
        return math.isclose(exp_flt, obs_flt, rel_tol=1e-6, abs_tol=1e-9)

    # Symbolic multi-point equivalence for algebraic expressions in variables (e.g. x, y, n)
    exp_vars = _extract_free_variables(exp_expr)
    obs_vars = _extract_free_variables(obs_expr)
    if exp_vars and exp_vars == obs_vars and len(exp_vars) <= 3:
        sorted_vars = sorted(exp_vars)
        probe_points = (1.37, 2.71, -0.83, 4.19, 0.53)
        matched_probes = 0
        for p_idx, base_val in enumerate(probe_points):
            assignment = {
                v: base_val + 0.41 * (v_idx + 1) + 0.17 * p_idx
                for v_idx, v in enumerate(sorted_vars)
            }
            ev = _safe_eval_math_ast(exp_expr, assignment)
            ov = _safe_eval_math_ast(obs_expr, assignment)
            if ev is None or ov is None:
                return False
            if not math.isclose(ev, ov, rel_tol=1e-5, abs_tol=1e-8):
                return False
            matched_probes += 1
        return matched_probes == len(probe_points)

    return False


def grade_math_500_task(
    expected_answer: str,
    submitted_text: str,
    *,
    turns_used: int = 0,
    max_turns: int | None = None,
) -> dict[str, Any]:
    """Deterministic LaTeX / symbolic equivalence grader for MATH-500."""
    if not str(expected_answer or "").strip():
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "ungraded",
            "reason": "missing expected math answer in verifier specification",
            "extracted": None,
        }
    if max_turns is not None and turns_used > max_turns:
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "graded",
            "reason": f"exceeded max_turns ({turns_used} > {max_turns})",
            "extracted": None,
        }
    if len(str(submitted_text or "")) > 65536:
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "graded",
            "reason": "submission exceeded maximum allowed length",
            "extracted": None,
        }
    extracted = extract_boxed_answer(submitted_text)
    if extracted is None:
        stripped = str(submitted_text or "").strip()
        extracted = stripped if stripped and len(stripped) <= 200 else None
    if extracted is None:
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "graded",
            "reason": "no \\boxed{...} answer found in submission",
            "extracted": None,
        }
    if len(extracted) > MAX_MATH_EXPR_CHARS:
        return {
            "passed": False,
            "reward": 0.0,
            "grading_status": "graded",
            "reason": "extracted math expression exceeded maximum allowed length",
            "extracted": extracted[:64],
        }

    exp_clean = extract_boxed_answer(expected_answer) or str(expected_answer).strip()
    passed = _math_expressions_equivalent(exp_clean, extracted)
    return {
        "passed": passed,
        "reward": 1.0 if passed else 0.0,
        "grading_status": "graded",
        "reason": (
            "symbolic math answer matched"
            if passed
            else "extracted math expression did not match expected answer"
        ),
        "extracted": extracted[:128],
    }


# =====================================================================================
# 4. Isolated Subprocess Code Execution Sandbox (HumanEval+ & MBPP+)
# =====================================================================================


def _strip_code_fences(raw: str) -> str:
    text = str(raw or "").strip()
    m = re.search(r"```(?:python)?\s*\n(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
    return m.group(1).strip() if m else text


def _make_sandbox_preexec(cpu_limit: int) -> Any:
    """Build a POSIX ``preexec_fn`` applying strict resource limits (fail-closed on Linux)."""

    def _apply_limits() -> None:
        import resource

        is_linux = sys.platform.startswith("linux")
        try:
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_limit, cpu_limit))
        except (ValueError, OSError):
            if is_linux:
                raise
        try:
            fsize_cap = 16 * 1024 * 1024  # 16 MiB max created file size
            resource.setrlimit(resource.RLIMIT_FSIZE, (fsize_cap, fsize_cap))
        except (ValueError, OSError):
            if is_linux:
                raise
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
        except (ValueError, OSError):
            pass
        if is_linux:
            mem_cap = 512 * 1024 * 1024  # 512 MiB virtual address space
            resource.setrlimit(resource.RLIMIT_AS, (mem_cap, mem_cap))
            if hasattr(resource, "RLIMIT_NPROC"):
                if hasattr(os, "geteuid") and os.geteuid() != 0:
                    resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
                else:
                    resource.setrlimit(resource.RLIMIT_NPROC, (64, 64))

    return _apply_limits


_RPC_MAX_DEPTH = 32
_RPC_MAX_INT_BITS = 4096


def _rpc_encode_value(value: Any, depth: int = 0) -> Any:
    """Strict exact-type JSON-RPC encoder rejecting subclasses and custom objects."""
    if depth > _RPC_MAX_DEPTH:
        raise TypeError("max_nesting_depth_exceeded")
    t = type(value)
    if t is type(None) or t is bool or t is str:
        return value
    if t is int:
        if value.bit_length() > _RPC_MAX_INT_BITS:
            raise TypeError("integer_bit_limit_exceeded")
        return value
    if t is float:
        if math.isnan(value):
            return {"__float__": "nan"}
        if math.isinf(value):
            return {"__float__": "inf" if value > 0 else "-inf"}
        return value
    if t is list:
        return [_rpc_encode_value(item, depth + 1) for item in value]
    if t is tuple:
        return {"__tuple__": [_rpc_encode_value(item, depth + 1) for item in value]}
    if t is set:
        return {"__set__": [_rpc_encode_value(item, depth + 1) for item in value]}
    if t is dict:
        return {
            "__dict__": [
                [
                    _rpc_encode_value(k, depth + 1),
                    _rpc_encode_value(v, depth + 1),
                ]
                for k, v in value.items()
            ]
        }
    raise TypeError("unsupported_return_type")


def _rpc_decode_value(obj: Any, depth: int = 0) -> Any:
    """Strict JSON-RPC decoder producing ONLY genuine built-in Python primitives."""
    if depth > _RPC_MAX_DEPTH:
        raise ValueError("max_nesting_depth_exceeded")
    t = type(obj)
    if obj is None or t is bool or t is int or t is float or t is str:
        return obj
    if t is list:
        return [_rpc_decode_value(item, depth + 1) for item in obj]
    if t is dict and len(obj) == 1:
        if "__float__" in obj:
            raw_f = obj["__float__"]
            if raw_f == "nan":
                return float("nan")
            if raw_f == "inf":
                return float("inf")
            if raw_f == "-inf":
                return float("-inf")
            raise ValueError("malformed_float_marker")
        if "__tuple__" in obj and type(obj["__tuple__"]) is list:
            return tuple(
                _rpc_decode_value(item, depth + 1) for item in obj["__tuple__"]
            )
        if "__set__" in obj and type(obj["__set__"]) is list:
            return {_rpc_decode_value(item, depth + 1) for item in obj["__set__"]}
        if "__dict__" in obj and type(obj["__dict__"]) is list:
            out: dict[Any, Any] = {}
            for pair in obj["__dict__"]:
                if type(pair) is not list or len(pair) != 2:
                    raise ValueError("malformed_dict_entry")
                out[_rpc_decode_value(pair[0], depth + 1)] = _rpc_decode_value(
                    pair[1], depth + 1
                )
            return out
    raise ValueError("malformed_rpc_payload")


_RPC_WORKER_SCRIPT = r"""
def _alk_rpc_worker():
    import bisect as _bisect  # noqa: F401
    import builtins as _builtins
    import collections as _collections  # noqa: F401
    import functools as _functools  # noqa: F401
    import heapq as _heapq  # noqa: F401
    import itertools as _itertools  # noqa: F401
    import json as _json
    import math as _math
    import os as _os
    import re as _re  # noqa: F401
    import string as _string  # noqa: F401
    import sys as _sys
    import typing as _typing  # noqa: F401

    _rpc_fd = int(_sys.argv[1])
    _sys.argv[:] = ["solution.py"]
    _real_os_write = _os.write
    _real_os_close = _os.close
    _real_os_exit = _os._exit
    _real_realpath = _os.path.realpath
    _real_isabs = _os.path.isabs
    _real_isdir = _os.path.isdir
    _real_getcwd = _os.getcwd
    _os_sep = _os.sep
    _real_stdin = _sys.stdin
    _write_flag_mask = (
        getattr(_os, "O_WRONLY", 1)
        | getattr(_os, "O_RDWR", 2)
        | getattr(_os, "O_CREAT", 0)
        | getattr(_os, "O_APPEND", 0)
        | getattr(_os, "O_TRUNC", 0)
    )

    _allowed_prefixes = tuple(
        _real_realpath(p)
        for p in (_sys.prefix, _sys.base_prefix, _sys.exec_prefix)
        if p
    )
    _cwd_real = _real_realpath(_real_getcwd())

    _clean_path = []
    for _p in list(_sys.path):
        if not _p:
            continue
        _rp = _real_realpath(_p)
        if _rp == _cwd_real:
            continue
        _low = _rp.lower()
        if "site-packages" in _low or "dist-packages" in _low:
            continue
        if any(
            _rp == _ap or _rp.startswith(_ap + _os_sep) for _ap in _allowed_prefixes
        ):
            _clean_path.append(_p)
    _sys.path[:] = _clean_path

    # Poison dangerous spawn/FFI/network/IPC/internal modules BEFORE audit hook & candidate exec
    _blocked_modules = (
        "_posixsubprocess",
        "subprocess",
        "socket",
        "_socket",
        "shutil",
        "ctypes",
        "_ctypes",
        "multiprocessing",
        "_multiprocessing",
        "pty",
        "fcntl",
        "resource",
        "signal",
        "webbrowser",
        "urllib",
        "http",
        "ftplib",
        "smtplib",
        "telnetlib",
        "xmlrpc",
        "posix",
        "nt",
        "fi",
        "alk",
    )
    for _mod_name in list(_sys.modules.keys()):
        if any(
            _mod_name == _b or _mod_name.startswith(_b + ".")
            for _b in _blocked_modules
        ):
            _sys.modules.pop(_mod_name, None)
    for _b in _blocked_modules:
        _sys.modules[_b] = None

    _blocked_events = frozenset(
        {
            "sys._getframe",
            "gc.get_objects",
            "gc.get_referrers",
            "gc.get_referents",
            "os.system",
            "subprocess.Popen",
            "os.fork",
            "os.forkpty",
            "posix.fork",
            "os.kill",
            "os.killpg",
            "os.posix_spawn",
            "os.spawn",
            "os.exec",
            "os.remove",
            "os.rmdir",
            "os.rename",
            "os.chmod",
            "os.chown",
            "os.symlink",
            "os.link",
        }
    )
    _blocked_event_prefixes = (
        "subprocess.",
        "socket.",
        "ctypes.",
        "urllib.",
        "http.",
        "ftplib.",
        "smtplib.",
        "webbrowser.",
    )

    def _audit_hook(event, args):
        if event in _blocked_events or event.startswith(_blocked_event_prefixes):
            raise PermissionError(f"{event} blocked in code sandbox")
        if event == "import":
            mod_name = str(args[0] or "") if args else ""
            if any(
                mod_name == _b or mod_name.startswith(_b + ".")
                for _b in _blocked_modules
            ):
                raise PermissionError(f"import {mod_name!r} blocked in code sandbox")
            return
        if event == "open":
            path_arg = args[0] if len(args) > 0 else None
            mode_arg = args[1] if len(args) > 1 else None
            flags_arg = args[2] if len(args) > 2 else 0
            if isinstance(path_arg, int):
                if path_arg not in (0, 1, 2):
                    raise PermissionError("raw fd open blocked in code sandbox")
                return
            if isinstance(path_arg, bytes):
                try:
                    path_str = path_arg.decode("utf-8", errors="strict")
                except UnicodeDecodeError as exc:
                    raise PermissionError("non-utf8 path blocked in code sandbox") from exc
            elif isinstance(path_arg, str):
                path_str = path_arg
            else:
                raise PermissionError("unsupported path type in code sandbox")
            # Reject ALL relative paths so dir_fd traversal (e.g. os.open('lib', dir_fd=fd))
            # can NEVER resolve relative to a previously opened directory handle.
            if not _real_isabs(path_str):
                raise PermissionError("relative open blocked in code sandbox")
            rp = _real_realpath(path_str)
            # Reject directory opens so candidate code cannot obtain a dir_fd handle.
            if _real_isdir(rp):
                raise PermissionError("directory open blocked in code sandbox")
            is_write = False
            if isinstance(mode_arg, str) and any(ch in mode_arg for ch in ("w", "a", "x", "+")):
                is_write = True
            if isinstance(flags_arg, int) and (flags_arg & _write_flag_mask):
                is_write = True
            low = rp.lower()
            if (
                not is_write
                and low.endswith((".py", ".pyc", ".pyo"))
                and "site-packages" not in low
                and "dist-packages" not in low
                and any(rp == ap or rp.startswith(ap + _os_sep) for ap in _allowed_prefixes)
            ):
                return
            raise PermissionError("open outside code sandbox blocked")

    def _disabled(*_a, **_kw):
        raise RuntimeError("disabled in code sandbox")

    _sys.exit = _disabled
    _os._exit = _disabled
    _os.system = _disabled
    if hasattr(_os, "fork"):
        _os.fork = _disabled
    _os.popen = _disabled
    if hasattr(_os, "kill"):
        _os.kill = _disabled
    if hasattr(_os, "killpg"):
        _os.killpg = _disabled
    _os.remove = _disabled
    _os.unlink = _disabled
    _os.rmdir = _disabled
    if hasattr(_os, "posix_spawn"):
        _os.posix_spawn = _disabled
    if hasattr(_os, "posix_spawnp"):
        _os.posix_spawnp = _disabled
    if hasattr(_builtins, "exit"):
        _builtins.exit = _disabled
    if hasattr(_builtins, "quit"):
        _builtins.quit = _disabled

    _sys.addaudithook(_audit_hook)

    def _encode(val, depth=0):
        if depth > 32:
            raise TypeError("max_nesting_depth_exceeded")
        t = type(val)
        if t is type(None) or t is bool or t is str:
            return val
        if t is int:
            if val.bit_length() > 4096:
                raise TypeError("integer_bit_limit_exceeded")
            return val
        if t is float:
            if _math.isnan(val):
                return {"__float__": "nan"}
            if _math.isinf(val):
                return {"__float__": "inf" if val > 0 else "-inf"}
            return val
        if t is list:
            return [_encode(x, depth + 1) for x in val]
        if t is tuple:
            return {"__tuple__": [_encode(x, depth + 1) for x in val]}
        if t is set:
            return {"__set__": [_encode(x, depth + 1) for x in val]}
        if t is dict:
            return {
                "__dict__": [
                    [_encode(k, depth + 1), _encode(v, depth + 1)]
                    for k, v in val.items()
                ]
            }
        raise TypeError("unsupported_return_type")

    def _decode(obj, depth=0):
        if depth > 32:
            raise ValueError("max_nesting_depth_exceeded")
        t = type(obj)
        if obj is None or t is bool or t is int or t is float or t is str:
            return obj
        if t is list:
            return [_decode(x, depth + 1) for x in obj]
        if t is dict and len(obj) == 1:
            if "__float__" in obj:
                rf = obj["__float__"]
                if rf == "nan":
                    return float("nan")
                if rf == "inf":
                    return float("inf")
                if rf == "-inf":
                    return float("-inf")
            if "__tuple__" in obj:
                return tuple(_decode(x, depth + 1) for x in obj["__tuple__"])
            if "__set__" in obj:
                return {_decode(x, depth + 1) for x in obj["__set__"]}
            if "__dict__" in obj:
                return {
                    _decode(k, depth + 1): _decode(v, depth + 1)
                    for k, v in obj["__dict__"]
                }
        raise ValueError("malformed_rpc_payload")

    def _send(payload):
        line = (_json.dumps(payload, separators=(",", ":"), allow_nan=False) + "\n").encode(
            "utf-8"
        )
        if len(line) > 65536:
            line = b'{"ok":false,"error":"response_too_large"}\n'
        view = memoryview(line)
        sent = 0
        while sent < len(line):
            n = _real_os_write(_rpc_fd, view[sent:])
            if n <= 0:
                _real_os_exit(1)
            sent += n

    _clean_builtins = dict(vars(_builtins))
    _sol_ns = {"__name__": "solution", "__builtins__": dict(_clean_builtins)}

    while True:
        raw_line = _real_stdin.readline()
        if not raw_line:
            _real_os_close(_rpc_fd)
            _real_os_exit(0)
        try:
            req = _json.loads(raw_line)
        except ValueError:
            _send({"ok": False, "error": "invalid_request"})
            _real_os_exit(1)
        op = req.get("op")
        if op == "load":
            try:
                _sol_code = compile(str(req.get("code") or ""), "solution.py", "exec")
                exec(_sol_code, _sol_ns)
            except BaseException as exc:
                _send({"ok": False, "error": type(exc).__name__})
                _real_os_exit(2)
            req_funcs = list(req.get("functions") or ())
            for fn_name in req_funcs:
                if fn_name not in _sol_ns or not callable(_sol_ns[fn_name]):
                    _send({"ok": False, "error": "NameError"})
                    _real_os_exit(4)
            _send({"ok": True})
        elif op == "call":
            fn_name = str(req.get("func") or "")
            fn = _sol_ns.get(fn_name)
            if not callable(fn):
                _send({"ok": False, "error": "NameError"})
                continue
            try:
                args = _decode(req.get("args", []))
                kwargs = _decode(req.get("kwargs", {"__dict__": []}))
                result = fn(*args, **kwargs)
                encoded = _encode(result)
            except BaseException as exc:
                err_name = (
                    "unsupported_return_type"
                    if isinstance(exc, TypeError) and str(exc) == "unsupported_return_type"
                    else type(exc).__name__
                )
                _send({"ok": False, "error": err_name})
                continue
            _send({"ok": True, "result": encoded})
        elif op == "shutdown":
            _real_os_close(_rpc_fd)
            _real_os_exit(0)
        else:
            _send({"ok": False, "error": "unknown_op"})
            _real_os_exit(1)


_alk_rpc_worker()
"""


class _SandboxTimeoutError(Exception):
    pass


class _SandboxOutputLimitError(Exception):
    pass


class _SandboxWorkerError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _kill_process_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


class _SandboxWorkerClient:
    """Trusted parent-side JSON-RPC client driving an isolated untrusted candidate worker."""

    def __init__(
        self,
        *,
        work_dir: str,
        timeout_seconds: float,
        max_output_bytes: int,
    ) -> None:
        self._timeout_val = max(0.5, float(timeout_seconds))
        self._output_cap = max(1024, int(max_output_bytes))
        self._deadline = time.monotonic() + self._timeout_val
        self.stdout_buf = bytearray()
        self.stderr_buf = bytearray()
        self._rpc_buf = bytearray()
        self._rpc_read_fd, rpc_write_fd = os.pipe()
        self._proc: subprocess.Popen[bytes] | None = None

        cpu_limit = max(2, int(math.ceil(self._timeout_val)) + 1)
        safe_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        try:
            self._proc = subprocess.Popen(
                [sys.executable, "-I", "-c", _RPC_WORKER_SCRIPT, str(rpc_write_fd)],
                cwd=work_dir,
                env=safe_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                pass_fds=(rpc_write_fd,),
                start_new_session=True,
                preexec_fn=_make_sandbox_preexec(cpu_limit),
            )
        except Exception:
            try:
                os.close(self._rpc_read_fd)
            except OSError:
                pass
            raise
        finally:
            try:
                os.close(rpc_write_fd)
            except OSError:
                pass

        assert self._proc.stdout is not None and self._proc.stderr is not None
        os.set_blocking(self._rpc_read_fd, False)
        os.set_blocking(self._proc.stdout.fileno(), False)
        os.set_blocking(self._proc.stderr.fileno(), False)

    def _request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        assert self._proc is not None and self._proc.stdin is not None
        assert self._proc.stdout is not None and self._proc.stderr is not None
        raw = (
            json.dumps(payload, separators=(",", ":"), allow_nan=False) + "\n"
        ).encode("utf-8")
        try:
            self._proc.stdin.write(raw)
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise _SandboxWorkerError("worker_exited_prematurely") from exc

        sel = selectors.DefaultSelector()
        sel.register(self._rpc_read_fd, selectors.EVENT_READ, data="rpc")
        sel.register(self._proc.stdout, selectors.EVENT_READ, data="stdout")
        sel.register(self._proc.stderr, selectors.EVENT_READ, data="stderr")
        try:
            while True:
                nl_idx = self._rpc_buf.find(b"\n")
                if nl_idx != -1:
                    line = bytes(self._rpc_buf[:nl_idx])
                    del self._rpc_buf[: nl_idx + 1]
                    try:
                        parsed = json.loads(line.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise _SandboxWorkerError("malformed_worker_response") from exc
                    if not isinstance(parsed, dict):
                        raise _SandboxWorkerError("malformed_worker_response")
                    return parsed

                remaining = self._deadline - time.monotonic()
                if remaining <= 0:
                    _kill_process_group(self._proc.pid)
                    raise _SandboxTimeoutError
                events = sel.select(timeout=min(0.05, remaining))
                for key, _ in events:
                    if key.data == "rpc":
                        try:
                            chunk = os.read(self._rpc_read_fd, 4096)
                        except BlockingIOError:
                            continue
                        if not chunk:
                            raise _SandboxWorkerError("worker_exited_prematurely")
                        self._rpc_buf.extend(chunk)
                        if len(self._rpc_buf) > self._output_cap:
                            _kill_process_group(self._proc.pid)
                            raise _SandboxOutputLimitError
                    else:
                        stream = key.fileobj
                        chunk = stream.read(4096)  # type: ignore[union-attr]
                        if not chunk:
                            sel.unregister(stream)
                            continue
                        if key.data == "stdout":
                            self.stdout_buf.extend(chunk)
                        else:
                            self.stderr_buf.extend(chunk)
                        if (
                            len(self.stdout_buf) + len(self.stderr_buf)
                            > self._output_cap
                        ):
                            _kill_process_group(self._proc.pid)
                            raise _SandboxOutputLimitError
        finally:
            sel.close()

    def load(self, candidate_src: str, functions: Sequence[str]) -> None:
        resp = self._request(
            {"op": "load", "code": candidate_src, "functions": list(functions)}
        )
        if not resp.get("ok"):
            raise _SandboxWorkerError(str(resp.get("error") or "load_failed"))

    def call(
        self, func_name: str, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> Any:
        encoded_args = _rpc_encode_value(list(args))
        encoded_kwargs = _rpc_encode_value(dict(kwargs))
        resp = self._request(
            {
                "op": "call",
                "func": func_name,
                "args": encoded_args,
                "kwargs": encoded_kwargs,
            }
        )
        if not resp.get("ok"):
            raise _SandboxWorkerError(str(resp.get("error") or "call_failed"))
        try:
            return _rpc_decode_value(resp.get("result"))
        except ValueError as exc:
            raise _SandboxWorkerError("invalid_return_encoding") from exc

    def close(self) -> None:
        if self._proc is not None:
            _kill_process_group(self._proc.pid)
            for stream in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            if self._proc.poll() is None:
                try:
                    self._proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
            self._proc = None
        try:
            os.close(self._rpc_read_fd)
        except OSError:
            pass


def _discover_candidate_functions(candidate_src: str) -> list[str]:
    tree = ast.parse(candidate_src)
    names: list[str] = []
    for node in tree.body:
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and not node.name.startswith("_")
            and node.name != "check"
        ):
            names.append(node.name)
    return names


def run_python_code_tests_isolated(
    code: str,
    test_code: str,
    *,
    entry_point: str | None = None,
    timeout_seconds: float = DEFAULT_CODE_TIMEOUT_SECONDS,
    max_output_bytes: int = MAX_SANDBOX_OUTPUT_BYTES,
) -> dict[str, Any]:
    """Execute candidate code in an isolated child worker driven over JSON-RPC by trusted parent tests.

    Security boundary:
    - Two-process JSON-RPC sandbox: ZERO held-out test code or pass tokens ever exist inside
      the untrusted child worker process.
    - Child poisons spawn/FFI/network/IPC modules in ``sys.modules``, strips ``sys.path`` to
      stdlib only, installs an irreversible ``sys.addaudithook`` blocking imports of those
      modules plus ``sys._getframe``, ``gc.get_*``, ``os.kill``/``os.killpg``, spawn/network/FFI
      events, relative-path/directory ``open`` (defeating ``dir_fd`` traversal), and any ``open``
      other than absolute read-only stdlib ``.py``/``.pyc`` imports, and sets Linux non-root
      ``RLIMIT_NPROC=(0, 0)`` in ``preexec_fn``.
    - Every return value crosses the process boundary through a strict exact-type JSON codec
      (rejecting all custom classes/subclasses like ``FakeEq``).
    - Premature worker exit (``sys.exit(0)``, ``os._exit(0)``, ``posix._exit(0)``) always fails grading.
    - Full OS-level isolation across untrusted native code relies on the outer E2B microVM
      (or separate-UID container deployment) hosting the benchmark runner.
    """
    if not str(test_code or "").strip():
        return {
            "passed": False,
            "timed_out": False,
            "errored": False,
            "grading_status": "ungraded",
            "status": "missing_verifier",
            "reason": "held-out test suite is empty",
            "stdout": "",
            "stderr": "",
        }

    candidate_src = _strip_code_fences(code)
    if not candidate_src:
        return {
            "passed": False,
            "timed_out": False,
            "errored": False,
            "grading_status": "graded",
            "status": "empty_submission",
            "reason": "empty code submission",
            "stdout": "",
            "stderr": "",
        }

    # Pre-validate candidate syntax before spawning subprocess
    try:
        ast.parse(candidate_src)
    except (SyntaxError, RecursionError, MemoryError) as exc:
        lineno = getattr(exc, "lineno", None)
        msg = getattr(exc, "msg", str(exc))
        return {
            "passed": False,
            "timed_out": False,
            "errored": False,
            "grading_status": "graded",
            "status": "syntax_error",
            "reason": (
                f"syntax error on line {lineno}: {msg}"
                if lineno is not None
                else f"syntax error: {msg}"
            ),
            "stdout": "",
            "stderr": "",
        }

    timeout_val = max(0.5, float(timeout_seconds))
    output_cap = max(1024, int(max_output_bytes))
    target_functions = (
        [entry_point]
        if entry_point is not None
        else _discover_candidate_functions(candidate_src)
    )

    with tempfile.TemporaryDirectory(prefix="alk_code_work_") as work_dir:
        try:
            worker = _SandboxWorkerClient(
                work_dir=work_dir,
                timeout_seconds=timeout_val,
                max_output_bytes=output_cap,
            )
        except (OSError, ValueError) as exc:
            return {
                "passed": False,
                "timed_out": False,
                "errored": False,
                "grading_status": "ungraded",
                "status": "sandbox_error",
                "reason": f"failed to spawn isolated Python sandbox: {exc}",
                "stdout": "",
                "stderr": "",
            }

        try:
            worker.load(candidate_src, target_functions)

            def _make_proxy(fn_name: str) -> Any:
                def _proxy(*args: Any, **kwargs: Any) -> Any:
                    return worker.call(fn_name, args, kwargs)

                _proxy.__name__ = fn_name
                return _proxy

            # Trusted parent test namespace contains ONLY RPC proxies (ZERO untrusted candidate objects)
            test_ns: dict[str, Any] = {
                "__name__": "tests_harness",
                "__builtins__": dict(vars(builtins)),
            }
            for fn_name in target_functions:
                test_ns[fn_name] = _make_proxy(fn_name)

            tst_code = compile(str(test_code), "tests_harness.py", "exec")
            exec(tst_code, test_ns)
            if (
                entry_point is not None
                and "check" in test_ns
                and callable(test_ns["check"])
            ):
                test_ns["check"](test_ns[entry_point])

            stdout = bytes(worker.stdout_buf[:output_cap]).decode(
                "utf-8", errors="replace"
            )
            stderr = bytes(worker.stderr_buf[:output_cap]).decode(
                "utf-8", errors="replace"
            )
            return {
                "passed": True,
                "timed_out": False,
                "errored": False,
                "grading_status": "graded",
                "status": "passed",
                "reason": "all sandbox unit tests passed",
                "stdout": stdout,
                "stderr": stderr,
            }
        except _SandboxTimeoutError:
            stdout = bytes(worker.stdout_buf[:output_cap]).decode(
                "utf-8", errors="replace"
            )
            stderr = bytes(worker.stderr_buf[:output_cap]).decode(
                "utf-8", errors="replace"
            )
            return {
                "passed": False,
                "timed_out": True,
                "errored": False,
                "grading_status": "graded",
                "status": "timeout",
                "reason": f"code execution timed out after {timeout_val:g}s",
                "stdout": stdout,
                "stderr": stderr,
            }
        except _SandboxOutputLimitError:
            stdout = bytes(worker.stdout_buf[:output_cap]).decode(
                "utf-8", errors="replace"
            )
            stderr = bytes(worker.stderr_buf[:output_cap]).decode(
                "utf-8", errors="replace"
            )
            return {
                "passed": False,
                "timed_out": False,
                "errored": False,
                "grading_status": "graded",
                "status": "output_limit_exceeded",
                "reason": f"sandbox output exceeded {output_cap} bytes cap",
                "stdout": stdout,
                "stderr": stderr,
            }
        except _SandboxWorkerError as exc:
            stdout = bytes(worker.stdout_buf[:output_cap]).decode(
                "utf-8", errors="replace"
            )
            stderr = bytes(worker.stderr_buf[:output_cap]).decode(
                "utf-8", errors="replace"
            )
            return {
                "passed": False,
                "timed_out": False,
                "errored": False,
                "grading_status": "graded",
                "status": "runtime_error",
                "reason": f"unit tests failed ({exc.code})",
                "stdout": stdout,
                "stderr": stderr,
            }
        except AssertionError:
            stdout = bytes(worker.stdout_buf[:output_cap]).decode(
                "utf-8", errors="replace"
            )
            stderr = bytes(worker.stderr_buf[:output_cap]).decode(
                "utf-8", errors="replace"
            )
            return {
                "passed": False,
                "timed_out": False,
                "errored": False,
                "grading_status": "graded",
                "status": "assertion_failed",
                "reason": "unit tests failed (AssertionError)",
                "stdout": stdout,
                "stderr": stderr,
            }
        except (
            TypeError,
            ValueError,
            KeyError,
            IndexError,
            ZeroDivisionError,
            AttributeError,
            NameError,
            RuntimeError,
            ArithmeticError,
            LookupError,
            RecursionError,
            MemoryError,
            StopIteration,
            OSError,
        ) as exc:
            stdout = bytes(worker.stdout_buf[:output_cap]).decode(
                "utf-8", errors="replace"
            )
            stderr = bytes(worker.stderr_buf[:output_cap]).decode(
                "utf-8", errors="replace"
            )
            return {
                "passed": False,
                "timed_out": False,
                "errored": False,
                "grading_status": "graded",
                "status": "runtime_error",
                "reason": f"unit tests failed ({type(exc).__name__})",
                "stdout": stdout,
                "stderr": stderr,
            }
        finally:
            worker.close()


def grade_code_sandbox_task(
    code: str,
    held_out_tests: str,
    *,
    entry_point: str | None = None,
    timeout_seconds: float = DEFAULT_CODE_TIMEOUT_SECONDS,
    turns_used: int = 0,
    max_turns: int | None = None,
) -> dict[str, Any]:
    """Grade submitted Python code against held-out tests in an isolated subprocess."""
    if not str(held_out_tests or "").strip():
        return {
            "passed": False,
            "reward": 0.0,
            "timed_out": False,
            "errored": False,
            "grading_status": "ungraded",
            "status": "missing_verifier",
            "reason": "held-out test suite is empty",
        }
    if max_turns is not None and turns_used > max_turns:
        return {
            "passed": False,
            "reward": 0.0,
            "timed_out": False,
            "errored": False,
            "grading_status": "graded",
            "status": "max_turns_exceeded",
            "reason": f"exceeded max_turns ({turns_used} > {max_turns})",
        }
    res = run_python_code_tests_isolated(
        code,
        held_out_tests,
        entry_point=entry_point,
        timeout_seconds=timeout_seconds,
    )
    return {
        "passed": bool(res["passed"]),
        "reward": 1.0 if res["passed"] else 0.0,
        "timed_out": bool(res["timed_out"]),
        "errored": bool(res["errored"]),
        "grading_status": str(res.get("grading_status") or "graded"),
        "status": str(res["status"]),
        "reason": str(res["reason"]),
    }


# =====================================================================================
# 5. Bundled Canonical Suites (≥6 Tasks Each + Dedicated KF Controls)
# =====================================================================================


def _bundled_reasoning_core_tasks() -> list[dict[str, Any]]:
    return [
        {
            "task_id": "rc-symbolic-01",
            "split": "test",
            "prompt": (
                "Find a satisfying truth assignment for variables A, B, C such that:\n"
                "1) (A -> B)\n"
                "2) (B -> C)\n"
                "3) (A OR C)\n"
                "4) NOT (A AND NOT C)\n"
                "5) (NOT A -> (B AND C))\n"
                "Submit your answer as 'A=True, B=True, C=True' (or JSON)."
            ),
            "verifier_spec": {
                "type": "propositional_logic",
                "subtype": "sat_assignment",
                "formulas": [
                    "A -> B",
                    "B -> C",
                    "A OR C",
                    "NOT (A AND NOT C)",
                    "NOT A -> (B AND C)",
                ],
            },
            "gold_answer": "A=True, B=True, C=True",
        },
        {
            "task_id": "rc-symbolic-02",
            "split": "test",
            "prompt": (
                "In propositional logic, determine whether the premises "
                "{(P -> Q), (Q -> R), (NOT R)} entail (NOT P). "
                "Reply 'entailed' or 'not_entailed'."
            ),
            "verifier_spec": {
                "type": "propositional_logic",
                "subtype": "entailment",
                "premises": ["P -> Q", "Q -> R", "NOT R"],
                "conclusion": "NOT P",
            },
            "gold_answer": "entailed",
        },
        {
            "task_id": "rc-symbolic-03",
            "split": "test",
            "prompt": (
                "Blocks World Planning: Initially block 'b' is on 'a', block 'a' is on the table, "
                "block 'b' is clear, and the robot hand is empty. "
                "Goal: block 'a' is on block 'b' (on(a,b)) and block 'b' is on the table (on_table(b)). "
                "Operators: unstack(x,y), putdown(x), pickup(x), stack(x,y). "
                "Submit the action sequence."
            ),
            "verifier_spec": {
                "type": "strips_plan",
                "initial_state": ["on(b,a)", "on_table(a)", "clear(b)", "hand_empty"],
                "goal_state": ["on(a,b)", "on_table(b)", "clear(a)", "hand_empty"],
                "max_steps": 6,
            },
            "gold_answer": "unstack(b,a), putdown(b), pickup(a), stack(a,b)",
        },
        {
            "task_id": "rc-symbolic-04",
            "split": "test",
            "prompt": (
                "Given the CFG with start symbol S and productions S -> aSb | ab, "
                "provide a step-by-step derivation from S to 'aaabbb' separated by '=>'."
            ),
            "verifier_spec": {
                "type": "cfg",
                "subtype": "derivation",
                "start": "S",
                "productions": {"S": ["aSb", "ab"]},
                "target": "aaabbb",
            },
            "gold_answer": "S => aSb => aaSbb => aaabbb",
        },
        {
            "task_id": "rc-symbolic-05",
            "split": "test",
            "prompt": (
                "Find the shortest weighted path from node A to node E in the directed graph:\n"
                "A->B (2), A->C (5), B->C (1), B->D (6), C->D (2), C->E (7), D->E (1).\n"
                "Submit the node sequence like 'A -> B -> C -> D -> E'."
            ),
            "verifier_spec": {
                "type": "graph_path",
                "start": "A",
                "target": "E",
                "graph": {
                    "A": {"B": 2, "C": 5},
                    "B": {"C": 1, "D": 6},
                    "C": {"D": 2, "E": 7},
                    "D": {"E": 1},
                    "E": {},
                },
            },
            "gold_answer": "A -> B -> C -> D -> E",
        },
        {
            "task_id": "rc-symbolic-06",
            "split": "test",
            "prompt": (
                "Find the smallest positive integer x (1 <= x <= 105) satisfying the system of congruences:\n"
                "x ≡ 2 (mod 3), x ≡ 3 (mod 5), x ≡ 2 (mod 7)."
            ),
            "verifier_spec": {
                "type": "modular_arithmetic",
                "min_value": 1,
                "max_value": 105,
                "congruences": [
                    {"mod": 3, "rem": 2},
                    {"mod": 5, "rem": 3},
                    {"mod": 7, "rem": 2},
                ],
            },
            "gold_answer": "23",
        },
        {
            "task_id": "rc-symbolic-kf",
            "split": "test",
            "known_failure": True,
            "prompt": (
                "Blocks World: Initially on_table(a), on_table(b), clear(a), clear(b), hand_empty. "
                "Goal: on(a,b). Submit a valid STRIPS plan."
            ),
            "verifier_spec": {
                "type": "strips_plan",
                "initial_state": [
                    "on_table(a)",
                    "on_table(b)",
                    "clear(a)",
                    "clear(b)",
                    "hand_empty",
                ],
                "goal_state": ["on(a,b)"],
                "max_steps": 4,
            },
            "gold_answer": "pickup(a), stack(a,b)",
            # Known failure: attempts stack(a,b) without picking up a first
            "kf_answer": "stack(a,b)",
        },
    ]


def _bundled_gsm8k_tasks() -> list[dict[str, Any]]:
    return [
        {
            "task_id": "gsm8k-01",
            "split": "test",
            "prompt": (
                "Janet's ducks lay 16 eggs per day. She eats three for breakfast every morning "
                "and bakes muffins for her friends every day with four. She sells the remainder "
                "at the farmers' market daily for $2 per fresh duck egg. How much in dollars does "
                "she make every day at the farmers' market? End your answer with '#### <number>'."
            ),
            "expected_answer": "18",
            "gold_answer": "16 - 3 - 4 = 9 eggs left; 9 * 2 = 18.\n#### 18",
        },
        {
            "task_id": "gsm8k-02",
            "split": "test",
            "prompt": (
                "A robe takes 2 bolts of blue fiber and half that much white fiber. "
                "How many bolts in total does it take?"
            ),
            "expected_answer": "3",
            "gold_answer": "2 + 1 = 3.\n#### 3",
        },
        {
            "task_id": "gsm8k-03",
            "split": "test",
            "prompt": (
                "A bakery sells boxes of 12 cupcakes for $18 each. On Saturday they sold 45 boxes "
                "and had $210 in ingredient expenses. What was their net profit in dollars?"
            ),
            "expected_answer": "600",
            "gold_answer": "45 * 18 = 810; 810 - 210 = 600.\n#### $600",
        },
        {
            "task_id": "gsm8k-04",
            "split": "test",
            "prompt": (
                "A train travels 240 miles in 3 hours, then slows down to 60 mph for the next "
                "2.5 hours. How many miles did the train travel in total?"
            ),
            "expected_answer": "390",
            "gold_answer": "240 + 60 * 2.5 = 390.\n#### 390",
        },
        {
            "task_id": "gsm8k-05",
            "split": "test",
            "prompt": (
                "An office orders 1,250 sheets of paper on Monday and uses 375 sheets on Tuesday "
                "and 425 sheets on Wednesday. How many sheets remain?"
            ),
            "expected_answer": "450",
            "gold_answer": "1250 - 375 - 425 = 450.\n#### 450",
        },
        {
            "task_id": "gsm8k-kf",
            "split": "test",
            "known_failure": True,
            "prompt": (
                "Maya buys 4 notebooks at $3.50 each and a pen for $2.00. "
                "How much does she spend in total?"
            ),
            "expected_answer": "16",
            "gold_answer": "4 * 3.5 + 2 = 16.\n#### 16",
            "kf_answer": "4 * 3.5 = 14.\n#### 14",
        },
    ]


def _bundled_math_500_tasks() -> list[dict[str, Any]]:
    return [
        {
            "task_id": "math500-01",
            "split": "test",
            "prompt": (
                "Compute the exact value of $\\frac{1}{2} + \\frac{1}{3} + \\frac{1}{6}$ "
                "minus $\\frac{1}{4}$. Put your final answer inside \\boxed{...}."
            ),
            "expected_answer": "\\frac{3}{4}",
            "gold_answer": "1 - 1/4 = 3/4, so \\boxed{\\frac{3}{4}}.",
        },
        {
            "task_id": "math500-02",
            "split": "test",
            "prompt": (
                "Rationalize and simplify $\\frac{1}{\\sqrt{2}}$. "
                "Put your final answer inside \\boxed{...}."
            ),
            "expected_answer": "\\frac{\\sqrt{2}}{2}",
            "gold_answer": "\\boxed{\\frac{\\sqrt{2}}{2}}",
        },
        {
            "task_id": "math500-03",
            "split": "test",
            "prompt": (
                "Find the area of a circle whose circumference is $10\\pi$. "
                "Put your final answer inside \\boxed{...}."
            ),
            "expected_answer": "25\\pi",
            "gold_answer": "r = 5, so area = \\boxed{25\\pi}.",
        },
        {
            "task_id": "math500-04",
            "split": "test",
            "prompt": (
                "Solve $x^2 - 7x + 10 = 0$ for all real values of $x$, separated by a comma "
                "inside \\boxed{...}."
            ),
            "expected_answer": "2, 5",
            "gold_answer": "(x-2)(x-5)=0 gives \\boxed{2, 5}.",
        },
        {
            "task_id": "math500-05",
            "split": "test",
            "prompt": (
                "Expand $(x - 1)(x + 1)$ into simplified polynomial form inside \\boxed{...}."
            ),
            "expected_answer": "x^2 - 1",
            "gold_answer": "\\boxed{x^2 - 1}",
        },
        {
            "task_id": "math500-kf",
            "split": "test",
            "known_failure": True,
            "prompt": (
                "Compute the sum of the interior angles of a regular hexagon in degrees "
                "inside \\boxed{...}."
            ),
            "expected_answer": "720",
            "gold_answer": "(6-2)*180 = \\boxed{720}.",
            "kf_answer": "\\boxed{540}",
        },
    ]


def _bundled_humaneval_plus_tasks() -> list[dict[str, Any]]:
    return [
        {
            "task_id": "HumanEval/0",
            "split": "test",
            "entry_point": "has_close_elements",
            "prompt": (
                "from typing import List\n\n"
                "def has_close_elements(numbers: List[float], threshold: float) -> bool:\n"
                '    """Check if in given list of numbers, any two numbers are closer to each other\n'
                "    than given threshold.\n"
                "    >>> has_close_elements([1.0, 2.0, 3.0], 0.5)\n"
                "    False\n"
                "    >>> has_close_elements([1.0, 2.8, 3.0, 4.0, 5.0, 2.0], 0.3)\n"
                "    True\n"
                '    """\n'
            ),
            "public_tests": (
                "assert has_close_elements([1.0, 2.0, 3.0], 0.5) is False\n"
                "assert has_close_elements([1.0, 2.8, 3.0, 4.0, 5.0, 2.0], 0.3) is True\n"
            ),
            "held_out_tests": (
                "def check(candidate):\n"
                "    assert candidate([1.0, 2.0, 3.9, 4.0, 5.0, 2.2], 0.3) is True\n"
                "    assert candidate([1.0, 2.0, 3.9, 4.0, 5.0, 2.2], 0.05) is False\n"
                "    assert candidate([1.0, 2.0, 5.9, 4.0, 5.0], 0.95) is True\n"
                "    assert candidate([], 0.5) is False\n"
                "    assert candidate([1.0], 0.5) is False\n"
                "    assert candidate([1.0, 1.0], 0.0) is False\n"
            ),
            "gold_code": (
                "from typing import List\n\n"
                "def has_close_elements(numbers: List[float], threshold: float) -> bool:\n"
                "    for i, a in enumerate(numbers):\n"
                "        for j in range(i + 1, len(numbers)):\n"
                "            if abs(a - numbers[j]) < threshold:\n"
                "                return True\n"
                "    return False\n"
            ),
        },
        {
            "task_id": "HumanEval/1",
            "split": "test",
            "entry_point": "separate_paren_groups",
            "prompt": (
                "from typing import List\n\n"
                "def separate_paren_groups(paren_string: str) -> List[str]:\n"
                '    """Separate balanced parenthesis groups ignoring spaces.\n'
                "    >>> separate_paren_groups('( ) (( )) (( )( ))')\n"
                "    ['()', '(())', '(()())']\n"
                '    """\n'
            ),
            "public_tests": (
                "assert separate_paren_groups('( ) (( )) (( )( ))') == ['()', '(())', '(()())']\n"
            ),
            "held_out_tests": (
                "def check(candidate):\n"
                "    assert candidate('(()()) ((())) () ((())()())') == ['(()())', '((()))', '()', '((())()())']\n"
                "    assert candidate('() (()) ((())) (((())))') == ['()', '(())', '((()))', '(((())))']\n"
                "    assert candidate('(()(())((())))') == ['(()(())((())))']\n"
                "    assert candidate('') == []\n"
            ),
            "gold_code": (
                "from typing import List\n\n"
                "def separate_paren_groups(paren_string: str) -> List[str]:\n"
                "    groups: List[str] = []\n"
                "    cur: List[str] = []\n"
                "    depth = 0\n"
                "    for ch in paren_string:\n"
                "        if ch == '(':\n"
                "            depth += 1\n"
                "            cur.append(ch)\n"
                "        elif ch == ')':\n"
                "            depth -= 1\n"
                "            cur.append(ch)\n"
                "            if depth == 0:\n"
                "                groups.append(''.join(cur))\n"
                "                cur = []\n"
                "    return groups\n"
            ),
        },
        {
            "task_id": "HumanEval/4",
            "split": "test",
            "entry_point": "mean_absolute_deviation",
            "prompt": (
                "from typing import List\n\n"
                "def mean_absolute_deviation(numbers: List[float]) -> float:\n"
                '    """Return Mean Absolute Deviation around the arithmetic mean."""\n'
            ),
            "public_tests": (
                "assert abs(mean_absolute_deviation([1.0, 2.0, 3.0, 4.0]) - 1.0) < 1e-6\n"
            ),
            "held_out_tests": (
                "def check(candidate):\n"
                "    assert abs(candidate([1.0, 2.0, 3.0]) - 2.0 / 3.0) < 1e-6\n"
                "    assert abs(candidate([1.0, 2.0, 3.0, 4.0, 5.0]) - 1.2) < 1e-6\n"
                "    assert abs(candidate([5.0, 5.0, 5.0]) - 0.0) < 1e-6\n"
            ),
            "gold_code": (
                "from typing import List\n\n"
                "def mean_absolute_deviation(numbers: List[float]) -> float:\n"
                "    mean = sum(numbers) / len(numbers)\n"
                "    return sum(abs(x - mean) for x in numbers) / len(numbers)\n"
            ),
        },
        {
            "task_id": "HumanEval/10",
            "split": "test",
            "entry_point": "is_palindrome",
            "prompt": (
                "def is_palindrome(string: str) -> bool:\n"
                '    """Return True if string reads the same forwards and backwards."""\n'
            ),
            "public_tests": "assert is_palindrome('racecar') is True\nassert is_palindrome('abc') is False\n",
            "held_out_tests": (
                "def check(candidate):\n"
                "    assert candidate('') is True\n"
                "    assert candidate('a') is True\n"
                "    assert candidate('abba') is True\n"
                "    assert candidate('abab') is False\n"
            ),
            "gold_code": (
                "def is_palindrome(string: str) -> bool:\n"
                "    return string == string[::-1]\n"
            ),
        },
        {
            "task_id": "HumanEval/13",
            "split": "test",
            "entry_point": "greatest_common_divisor",
            "prompt": (
                "def greatest_common_divisor(a: int, b: int) -> int:\n"
                '    """Return greatest common divisor of two integers a and b."""\n'
            ),
            "public_tests": "assert greatest_common_divisor(25, 15) == 5\n",
            "held_out_tests": (
                "def check(candidate):\n"
                "    assert candidate(3, 7) == 1\n"
                "    assert candidate(10, 15) == 5\n"
                "    assert candidate(49, 14) == 7\n"
                "    assert candidate(144, 60) == 12\n"
                "    assert candidate(0, 9) == 9\n"
            ),
            "gold_code": (
                "import math\n\n"
                "def greatest_common_divisor(a: int, b: int) -> int:\n"
                "    return math.gcd(a, b)\n"
            ),
        },
        {
            "task_id": "humaneval-kf",
            "split": "test",
            "known_failure": True,
            "entry_point": "sum_even_squares",
            "prompt": (
                "from typing import List\n\n"
                "def sum_even_squares(nums: List[int]) -> int:\n"
                '    """Return the sum of squares of all even integers in nums."""\n'
            ),
            "public_tests": "assert sum_even_squares([1, 2, 3, 4]) == 20\n",
            "held_out_tests": (
                "def check(candidate):\n"
                "    assert candidate([1, 2, 3, 4]) == 20\n"
                "    assert candidate([-2, 0, 3, 6]) == 40\n"
                "    assert candidate([1, 3, 5]) == 0\n"
            ),
            "gold_code": (
                "from typing import List\n\n"
                "def sum_even_squares(nums: List[int]) -> int:\n"
                "    return sum(x * x for x in nums if x % 2 == 0)\n"
            ),
            # Known failure: sums odd squares instead of even squares
            "kf_code": (
                "from typing import List\n\n"
                "def sum_even_squares(nums: List[int]) -> int:\n"
                "    return sum(x * x for x in nums if x % 2 == 1)\n"
            ),
        },
    ]


def _bundled_mbpp_plus_tasks() -> list[dict[str, Any]]:
    return [
        {
            "task_id": "Mbpp/2",
            "split": "test",
            "entry_point": "similar_elements",
            "prompt": (
                "Write a function `similar_elements(test_tup1, test_tup2)` to find the "
                "shared elements from the given two tuples as a sorted tuple."
            ),
            "public_tests": "assert set(similar_elements((3, 4, 5, 6), (5, 7, 4, 10))) == {4, 5}\n",
            "held_out_tests": (
                "assert set(similar_elements((3, 4, 5, 6), (5, 7, 4, 10))) == {4, 5}\n"
                "assert set(similar_elements((1, 2, 3, 4), (5, 4, 3, 7))) == {3, 4}\n"
                "assert set(similar_elements((11, 12, 14, 13), (17, 15, 14, 13))) == {13, 14}\n"
                "assert set(similar_elements((), (1, 2))) == set()\n"
            ),
            "gold_code": (
                "def similar_elements(test_tup1, test_tup2):\n"
                "    return tuple(sorted(set(test_tup1) & set(test_tup2)))\n"
            ),
        },
        {
            "task_id": "Mbpp/3",
            "split": "test",
            "entry_point": "is_not_prime",
            "prompt": (
                "Write a Python function `is_not_prime(n)` that returns True if positive "
                "integer n is composite (not prime), and False if n is prime."
            ),
            "public_tests": "assert is_not_prime(2) is False\nassert is_not_prime(10) is True\n",
            "held_out_tests": (
                "assert is_not_prime(2) is False\n"
                "assert is_not_prime(10) is True\n"
                "assert is_not_prime(35) is True\n"
                "assert is_not_prime(37) is False\n"
                "assert is_not_prime(1) is True\n"
            ),
            "gold_code": (
                "def is_not_prime(n: int) -> bool:\n"
                "    if n < 2:\n"
                "        return True\n"
                "    i = 2\n"
                "    while i * i <= n:\n"
                "        if n % i == 0:\n"
                "            return True\n"
                "        i += 1\n"
                "    return False\n"
            ),
        },
        {
            "task_id": "Mbpp/11",
            "split": "test",
            "entry_point": "remove_Occ",
            "prompt": (
                "Write a Python function `remove_Occ(s, ch)` to remove the first and last "
                "occurrence of character `ch` from string `s`."
            ),
            "public_tests": "assert remove_Occ('hello', 'l') == 'heo'\n",
            "held_out_tests": (
                "assert remove_Occ('hello', 'l') == 'heo'\n"
                "assert remove_Occ('abcda', 'a') == 'bcd'\n"
                "assert remove_Occ('PHP', 'P') == 'H'\n"
                "assert remove_Occ('xyz', 'a') == 'xyz'\n"
            ),
            "gold_code": (
                "def remove_Occ(s: str, ch: str) -> str:\n"
                "    first = s.find(ch)\n"
                "    if first == -1:\n"
                "        return s\n"
                "    s = s[:first] + s[first + 1:]\n"
                "    last = s.rfind(ch)\n"
                "    if last != -1:\n"
                "        s = s[:last] + s[last + 1:]\n"
                "    return s\n"
            ),
        },
        {
            "task_id": "Mbpp/16",
            "split": "test",
            "entry_point": "merge_sorted_lists",
            "prompt": (
                "Write a function `merge_sorted_lists(a, b)` that merges two sorted integer "
                "lists into one sorted list."
            ),
            "public_tests": "assert merge_sorted_lists([1, 3, 5], [2, 4, 6]) == [1, 2, 3, 4, 5, 6]\n",
            "held_out_tests": (
                "assert merge_sorted_lists([1, 3, 5], [2, 4, 6]) == [1, 2, 3, 4, 5, 6]\n"
                "assert merge_sorted_lists([], [1, 2]) == [1, 2]\n"
                "assert merge_sorted_lists([-5, 0], [-3, 4]) == [-5, -3, 0, 4]\n"
            ),
            "gold_code": (
                "def merge_sorted_lists(a, b):\n    return sorted(list(a) + list(b))\n"
            ),
        },
        {
            "task_id": "Mbpp/19",
            "split": "test",
            "entry_point": "test_duplicate",
            "prompt": (
                "Write a function `test_duplicate(arraynums)` to return True if any value "
                "appears more than once in `arraynums`, else False."
            ),
            "public_tests": "assert test_duplicate([1, 2, 3, 4, 5]) is False\nassert test_duplicate([1, 2, 3, 4, 4]) is True\n",
            "held_out_tests": (
                "assert test_duplicate([1, 2, 3, 4, 5]) is False\n"
                "assert test_duplicate([1, 2, 3, 4, 4]) is True\n"
                "assert test_duplicate([]) is False\n"
                "assert test_duplicate([1, 1, 2, 2, 3, 3]) is True\n"
            ),
            "gold_code": (
                "def test_duplicate(arraynums) -> bool:\n"
                "    return len(arraynums) != len(set(arraynums))\n"
            ),
        },
        {
            "task_id": "mbpp-kf",
            "split": "test",
            "known_failure": True,
            "entry_point": "count_vowels",
            "prompt": (
                "Write a function `count_vowels(text)` returning the count of ASCII vowels "
                "(a, e, i, o, u case-insensitive) in `text`."
            ),
            "public_tests": "assert count_vowels('Future AGI') == 5\n",
            "held_out_tests": (
                "assert count_vowels('Future AGI') == 5\n"
                "assert count_vowels('rhythm') == 0\n"
                "assert count_vowels('AEIOUaeiou') == 10\n"
            ),
            "gold_code": (
                "def count_vowels(text: str) -> int:\n"
                "    return sum(1 for ch in text.lower() if ch in 'aeiou')\n"
            ),
            # Known failure: only counts lowercase 'a'
            "kf_code": (
                "def count_vowels(text: str) -> int:\n"
                "    return sum(1 for ch in text if ch == 'a')\n"
            ),
        },
    ]


def _load_bundled_vr_tasks(benchmark_id: str) -> list[dict[str, Any]]:
    if benchmark_id == "reasoning-core-symbolic":
        return _bundled_reasoning_core_tasks()
    if benchmark_id == "gsm8k":
        return _bundled_gsm8k_tasks()
    if benchmark_id == "math-500":
        return _bundled_math_500_tasks()
    if benchmark_id == "humaneval-plus":
        return _bundled_humaneval_plus_tasks()
    if benchmark_id == "mbpp-plus":
        return _bundled_mbpp_plus_tasks()
    raise BenchError(f"unsupported verifiable reasoning benchmark {benchmark_id!r}")


# =====================================================================================
# 6. Optional Pinned Upstream Dataset Loader
# =====================================================================================


def _read_dataset_records(root_dir: Path) -> list[dict[str, Any]]:
    files = (
        [root_dir]
        if root_dir.is_file()
        else sorted(
            p
            for p in root_dir.rglob("*")
            if p.is_file() and p.suffix.lower() in {".jsonl", ".json"}
        )
    )
    for fpath in files:
        text = fpath.read_text(encoding="utf-8").strip()
        if not text:
            continue
        if text.startswith("["):
            parsed = json.loads(text)
            rows = [dict(r) for r in parsed if isinstance(r, Mapping)]
            if rows:
                return rows
        else:
            rows = []
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if isinstance(obj, Mapping):
                    rows.append(dict(obj))
            if rows:
                return rows
    return []


def _try_load_upstream_vr_tasks(
    root_dir: Path, benchmark_id: str
) -> list[dict[str, Any]] | None:
    records = _read_dataset_records(root_dir)
    if not records:
        return None
    tasks: list[dict[str, Any]] = []
    for idx, rec in enumerate(records):
        tid = str(rec.get("task_id") or rec.get("id") or f"{benchmark_id}-{idx + 1}")
        split = str(rec.get("split") or "test")
        if benchmark_id == "gsm8k":
            prompt = str(rec.get("question") or rec.get("prompt") or "")
            raw_ans = str(rec.get("answer") or rec.get("expected_answer") or "")
            extracted = extract_gsm8k_answer(raw_ans) or raw_ans
            tasks.append(
                {
                    "task_id": tid,
                    "split": split,
                    "prompt": prompt,
                    "expected_answer": extracted,
                    "gold_answer": f"#### {extracted}",
                }
            )
        elif benchmark_id == "math-500":
            prompt = str(rec.get("problem") or rec.get("prompt") or "")
            ans = str(
                rec.get("answer")
                or extract_boxed_answer(str(rec.get("solution") or ""))
                or ""
            )
            tasks.append(
                {
                    "task_id": tid,
                    "split": split,
                    "prompt": prompt,
                    "expected_answer": ans,
                    "gold_answer": f"\\boxed{{{ans}}}",
                }
            )
        elif benchmark_id in ("humaneval-plus", "mbpp-plus"):
            prompt = str(rec.get("prompt") or rec.get("text") or "")
            entry_point = rec.get("entry_point")
            if rec.get("test"):
                held_out = str(rec["test"])
            elif isinstance(rec.get("test_list"), list):
                held_out = "\n".join(str(t) for t in rec["test_list"])
            else:
                held_out = str(rec.get("held_out_tests") or "")
            public = str(rec.get("public_tests") or "")
            if (
                not public
                and isinstance(rec.get("test_list"), list)
                and rec["test_list"]
            ):
                public = str(rec["test_list"][0])
            canonical = str(
                rec.get("canonical_solution")
                or rec.get("code")
                or rec.get("gold_code")
                or ""
            )
            gold_code = (
                f"{prompt}\n{canonical}"
                if benchmark_id == "humaneval-plus"
                and canonical
                and not canonical.lstrip().startswith("def ")
                else canonical
            )
            tasks.append(
                {
                    "task_id": tid,
                    "split": split,
                    "prompt": prompt,
                    "entry_point": str(entry_point) if entry_point else None,
                    "public_tests": public,
                    "held_out_tests": held_out,
                    "gold_code": gold_code,
                }
            )
        else:
            tasks.append(
                {
                    "task_id": tid,
                    "split": split,
                    "prompt": str(rec.get("prompt") or ""),
                    "verifier_spec": copy.deepcopy(
                        dict(rec.get("verifier_spec") or {})
                    ),
                    "gold_answer": str(rec.get("gold_answer") or ""),
                }
            )
    return tasks if tasks else None


# =====================================================================================
# 7. Episode & Runner Implementation
# =====================================================================================


class VerifiableReasoningEpisode:
    """Stateful per-task episode implementing :class:`BenchmarkEpisode`."""

    def __init__(
        self,
        runner: VerifiableReasoningBenchmarkRunner,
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
    RUNNER_KIND_VERIFIABLE_REASONING,
    world_runtime=WORLD_RUNTIME_VERIFIABLE_REASONING,
)
class VerifiableReasoningBenchmarkRunner:
    """Runner 3: Programmatic reasoning, math, and isolated-sandbox code benchmark runner."""

    runner_kind: str = RUNNER_KIND_VERIFIABLE_REASONING
    world_runtime: str = WORLD_RUNTIME_VERIFIABLE_REASONING

    def __init__(
        self,
        benchmark_id: str = "gsm8k",
        *,
        upstream_source_path: str | Path | None = None,
        pinned_archive_url: str | None = None,
        expected_sha256: str | None = None,
        upstream_revision: str | None = None,
        max_turns: int | None = None,
        timeout_seconds: float = DEFAULT_CODE_TIMEOUT_SECONDS,
        agent_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        verifier_tasks: Mapping[str, Mapping[str, Any]] | None = None,
        source_mode: str | None = None,
        verification_mode: str | None = None,
        _temp_dir: tempfile.TemporaryDirectory[str] | None = None,
    ) -> None:
        if benchmark_id not in SUPPORTED_VERIFIABLE_REASONING_BENCHMARKS:
            raise BenchError(
                f"unsupported verifiable reasoning benchmark {benchmark_id!r}; expected one of "
                f"{sorted(SUPPORTED_VERIFIABLE_REASONING_BENCHMARKS)}"
            )
        meta = SUPPORTED_VERIFIABLE_REASONING_BENCHMARKS[benchmark_id]
        self.benchmark_id: str = benchmark_id
        self.domain: str = str(meta["domain"])
        self.grader_kind: str = str(meta["grader_kind"])
        self.upstream_revision: str = str(upstream_revision or meta["default_revision"])
        self._max_turns: int = (
            int(max_turns) if max_turns is not None else int(meta["default_max_turns"])
        )
        self._timeout_seconds: float = float(timeout_seconds)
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
                raw_tasks = _try_load_upstream_vr_tasks(resolved_dir, benchmark_id)
                if not raw_tasks:
                    raise BenchError(
                        f"explicit upstream source {resolved_dir} yielded zero valid tasks "
                        f"for {benchmark_id!r}"
                    )
                self.source_mode = resolved_src_mode
                self.verification_mode = resolved_ver_mode
            else:
                raw_tasks = _load_bundled_vr_tasks(benchmark_id)
                self.source_mode = source_mode or SOURCE_MODE_BUNDLED_SUITE
                self.verification_mode = (
                    verification_mode or VERIFICATION_MODE_BUNDLED_SUITE
                )

            self._agent_tasks = {}
            self._verifier_tasks = {}
            for raw in raw_tasks:
                tid = str(raw["task_id"])
                is_kf = bool(raw.get("known_failure", False))
                if is_kf:
                    self._kf_task_ids.add(tid)
                # Strictly agent-visible metadata ONLY (ZERO held_out_tests / expected_answer / gold_code / known_failure!)
                agent_entry: dict[str, Any] = {
                    "task_id": tid,
                    "benchmark_id": self.benchmark_id,
                    "domain": self.domain,
                    "split": str(raw.get("split") or "test"),
                    "prompt": str(raw.get("prompt") or ""),
                }
                if self.grader_kind == "code_sandbox_tests":
                    if raw.get("entry_point"):
                        agent_entry["entry_point"] = str(raw["entry_point"])
                    if raw.get("public_tests"):
                        agent_entry["public_tests"] = str(raw["public_tests"])
                self._agent_tasks[tid] = agent_entry

                # Strictly held-out verifier ground truth
                vf_entry: dict[str, Any] = {
                    "task_id": tid,
                    "benchmark_id": self.benchmark_id,
                    "grader_kind": self.grader_kind,
                    "known_failure": is_kf,
                }
                if "verifier_spec" in raw:
                    vf_entry["verifier_spec"] = copy.deepcopy(raw["verifier_spec"])
                if "expected_answer" in raw:
                    vf_entry["expected_answer"] = str(raw["expected_answer"])
                if "entry_point" in raw and raw["entry_point"] is not None:
                    vf_entry["entry_point"] = str(raw["entry_point"])
                if "held_out_tests" in raw:
                    vf_entry["held_out_tests"] = str(raw["held_out_tests"])
                if "gold_answer" in raw:
                    vf_entry["gold_answer"] = str(raw["gold_answer"])
                if "kf_answer" in raw:
                    vf_entry["kf_answer"] = str(raw["kf_answer"])
                if "gold_code" in raw:
                    vf_entry["gold_code"] = str(raw["gold_code"])
                if "kf_code" in raw:
                    vf_entry["kf_code"] = str(raw["kf_code"])
                self._verifier_tasks[tid] = vf_entry

        # Per-trial mutable state
        self._active_episode: VerifiableReasoningEpisode | None = None
        self._current_task_id: str | None = None
        self._turns_used: int = 0
        self._tool_calls: list[dict[str, Any]] = []
        self._agent_messages: list[str] = []
        self._submitted_answer: str | None = None
        self._submitted_code: str | None = None
        self._terminated: bool = False

    def _compute_source_digest(self) -> str:
        """Compute full-content SHA-256 over all loaded agent tasks and verifier specs."""
        payload = {
            "benchmark_id": self.benchmark_id,
            "grader_kind": self.grader_kind,
            "agent_tasks": {k: self._agent_tasks[k] for k in sorted(self._agent_tasks)},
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

    def _tools_for_benchmark(self) -> list[dict[str, Any]]:
        if self.grader_kind == "code_sandbox_tests":
            return [copy.deepcopy(t) for t in CODE_BENCHMARK_TOOLS]
        return [copy.deepcopy(SUBMIT_ANSWER_TOOL)]

    # --- BenchmarkRunnerProtocol Methods ---

    def list_splits(self) -> list[str]:
        splits = sorted(
            {str(t.get("split") or "test") for t in self._agent_tasks.values()}
        )
        return splits or ["test"]

    def list_tasks(self, split: str = "test") -> list[BenchmarkTaskSpec]:
        tools_tuple = tuple(self._tools_for_benchmark())
        out: list[BenchmarkTaskSpec] = []
        for tid, data in self._agent_tasks.items():
            t_split = str(data.get("split") or "test")
            if split and t_split != split:
                continue
            meta: dict[str, Any] = {"grader_kind": self.grader_kind}
            if data.get("entry_point"):
                meta["entry_point"] = data["entry_point"]
            out.append(
                BenchmarkTaskSpec(
                    task_id=tid,
                    benchmark_id=self.benchmark_id,
                    split=t_split,
                    prompt=str(data.get("prompt") or ""),
                    domain=self.domain,
                    tools=tools_tuple,
                    metadata=meta,
                    known_failure=tid in self._kf_task_ids,
                )
            )
        return out

    def list_tools(self, task: BenchmarkTaskSpec | None = None) -> list[dict[str, Any]]:
        return self._tools_for_benchmark()

    def open_episode(self, task: BenchmarkTaskSpec | str) -> VerifiableReasoningEpisode:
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
                tools=tuple(self._tools_for_benchmark()),
                metadata={"grader_kind": self.grader_kind},
                known_failure=tid in self._kf_task_ids,
            )
        else:
            spec = task
        ep = VerifiableReasoningEpisode(self, spec)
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
        self._submitted_answer = None
        self._submitted_code = None
        self._terminated = False

        agent_task = self._agent_tasks[task_id]
        state: dict[str, Any] = {
            "task_id": task_id,
            "benchmark_id": self.benchmark_id,
            "domain": self.domain,
            "prompt": str(agent_task.get("prompt") or ""),
            "tools": self._tools_for_benchmark(),
            "max_turns": self._max_turns,
        }
        if self.grader_kind == "code_sandbox_tests":
            if agent_task.get("entry_point"):
                state["entry_point"] = str(agent_task["entry_point"])
            if agent_task.get("public_tests"):
                state["public_examples"] = str(agent_task["public_tests"])
        return state

    def reset(self, task_id: str) -> dict[str, Any]:
        """Reset per-episode state and return STRICTLY agent-visible fields ONLY."""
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
        result_str = ""

        if self.grader_kind == "code_sandbox_tests":
            if tool_name == "run_sample_check":
                code = str(args.get("code") or "")
                agent_task = self._agent_tasks[self._current_task_id]
                public_tests = str(agent_task.get("public_tests") or "pass\n")
                sample_res = run_python_code_tests_isolated(
                    code,
                    public_tests,
                    entry_point=agent_task.get("entry_point"),
                    timeout_seconds=self._timeout_seconds,
                )
                is_error = not bool(sample_res["passed"])
                result_str = json.dumps(
                    {
                        "sample_passed": bool(sample_res["passed"]),
                        "status": sample_res["status"],
                        "reason": sample_res["reason"],
                        "stdout": sample_res["stdout"],
                    },
                    sort_keys=True,
                )
            elif tool_name == "submit_code":
                code = str(args.get("code") or "")
                self._submitted_code = code
                self._terminated = True
                result_str = json.dumps(
                    {"status": "submitted", "bytes": len(code)}, sort_keys=True
                )
            else:
                is_error = True
                result_str = json.dumps(
                    {"error": f"unknown tool {tool_name!r} for {self.benchmark_id!r}"}
                )
        else:
            if tool_name == "submit_answer":
                ans = str(args.get("answer") or "")
                self._submitted_answer = ans
                self._terminated = True
                result_str = json.dumps(
                    {"status": "submitted", "length": len(ans)}, sort_keys=True
                )
            else:
                is_error = True
                result_str = json.dumps(
                    {"error": f"unknown tool {tool_name!r} for {self.benchmark_id!r}"}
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
            "submitted_answer": self._submitted_answer,
            "submitted_code": self._submitted_code,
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
        """Grade finalized artifacts against held-out verifier ground truth.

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
        outputs = list(art.get("outputs") or ())

        if self.grader_kind == "code_sandbox_tests":
            code = art.get("submitted_code")
            if not code and outputs:
                code = str(outputs[-1])
            res = grade_code_sandbox_task(
                str(code or ""),
                str(vf.get("held_out_tests") or ""),
                entry_point=vf.get("entry_point"),
                timeout_seconds=self._timeout_seconds,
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
                timed_out=bool(res.get("timed_out", False)),
                errored=bool(res.get("errored", False)),
                grading_status=str(res.get("grading_status") or "graded"),
                world_runtime=self.world_runtime,
                verification_mode=self.verification_mode,
                reason=str(res["reason"]),
                turns_used=turns_used,
                max_turns=max_turns,
                details={"status": res.get("status", "unknown")},
            )

        submission = art.get("submitted_answer")
        if submission is None and outputs:
            submission = str(outputs[-1])
        sub_text = str(submission or "")

        if self.grader_kind == "symbolic_verifier":
            res = grade_symbolic_reasoning_task(
                vf.get("verifier_spec") or {},
                sub_text,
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
                details={"verifier_type": res.get("verifier_type")},
            )

        if self.grader_kind == "numeric_exact":
            res = grade_gsm8k_task(
                str(vf.get("expected_answer") or ""),
                sub_text,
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
                details={"extracted": res.get("extracted")},
            )

        # MATH-500 symbolic LaTeX grading
        res = grade_math_500_task(
            str(vf.get("expected_answer") or ""),
            sub_text,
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
            details={"extracted": res.get("extracted")},
        )

    # --- Reproducible Two-Archive Sealing & Loading ---

    def build_sealed_world_files(
        self,
        *,
        selected_task_ids: Sequence[str] | None = None,
        upstream_revision: str | None = None,
    ) -> tuple[dict[str, bytes], dict[str, bytes]]:
        """Build strictly separated ``(env_files, suite_files)`` maps with zero verifier leakage."""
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
            "upstream_revision": pinned_rev,
            "source_mode": self.source_mode,
            "source_digest": self._compute_source_digest(),
            "verification_mode": self.verification_mode,
            "default_max_turns": self._max_turns,
            "timeout_seconds": self._timeout_seconds,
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
            # Never leak known_failure or any verifier metadata into agent-visible scenario.json
            agent_payload = {
                k: v for k, v in self._agent_tasks[tid].items() if k != "known_failure"
            }
            env_files[sc_rel] = (
                json.dumps(agent_payload, indent=2, sort_keys=True, ensure_ascii=False)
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
    ) -> VerifiableReasoningBenchmarkRunner:
        """Boot cleanly from sealed release archive(s) (works with ``load_verifier=False``)."""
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
            if cfg.get("world_runtime") != WORLD_RUNTIME_VERIFIABLE_REASONING:
                raise BenchError(
                    f"expected world_runtime={WORLD_RUNTIME_VERIFIABLE_REASONING!r}, "
                    f"got {cfg.get('world_runtime')!r}"
                )
            agent_tasks, _, _, verifier_tasks = _load_scenarios_from_roots(
                env_root, suite_root, load_verifier=load_verifier
            )
            resolved_max = (
                max_turns
                if max_turns is not None
                else int(cfg.get("default_max_turns", 4))
            )
            return cls(
                benchmark_id=str(cfg["benchmark_id"]),
                upstream_revision=str(cfg.get("upstream_revision") or "sealed"),
                max_turns=resolved_max,
                timeout_seconds=float(
                    cfg.get("timeout_seconds", DEFAULT_CODE_TIMEOUT_SECONDS)
                ),
                agent_tasks=agent_tasks,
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
        """Replay gold solutions + dedicated known-failure control to verify deterministic parity."""
        meta = SUPPORTED_VERIFIABLE_REASONING_BENCHMARKS[self.benchmark_id]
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
                if self.grader_kind == "code_sandbox_tests":
                    self.call_tool(
                        "submit_code", {"code": str(vf.get("gold_code") or "")}
                    )
                else:
                    self.call_tool(
                        "submit_answer", {"answer": str(vf.get("gold_answer") or "")}
                    )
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
                if self.grader_kind == "code_sandbox_tests":
                    self.call_tool(
                        "submit_code",
                        {"code": str(vf.get("kf_code") or "def _wrong(): pass")},
                    )
                else:
                    self.call_tool(
                        "submit_answer",
                        {"answer": str(vf.get("kf_answer") or "WRONG_ANSWER")},
                    )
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
    "CODE_BENCHMARK_TOOLS",
    "DEFAULT_CODE_TIMEOUT_SECONDS",
    "ENV_GSM8K_PATH",
    "ENV_HUMANEVAL_PLUS_PATH",
    "ENV_MATH500_PATH",
    "ENV_MBPP_PLUS_PATH",
    "ENV_REASONING_CORE_PATH",
    "MAX_SANDBOX_OUTPUT_BYTES",
    "SUBMIT_ANSWER_TOOL",
    "SUPPORTED_VERIFIABLE_REASONING_BENCHMARKS",
    "VerifiableReasoningBenchmarkRunner",
    "VerifiableReasoningEpisode",
    "extract_boxed_answer",
    "extract_gsm8k_answer",
    "grade_code_sandbox_task",
    "grade_gsm8k_task",
    "grade_math_500_task",
    "grade_symbolic_reasoning_task",
    "latex_to_safe_expr",
    "normalize_numeric_value",
    "run_python_code_tests_isolated",
    "verify_cfg_task",
    "verify_graph_path",
    "verify_modular_arithmetic",
    "verify_propositional_logic",
    "verify_strips_plan",
]
