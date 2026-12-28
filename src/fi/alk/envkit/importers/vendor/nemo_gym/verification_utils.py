# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-FileCopyrightText: Copyright (c) 2026 Future AGI.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# Notice of modifications:
# Adapted from NVIDIA-NeMo/Gym (commit 3ef478df1ee163134d32a3f291f0a9e5981d0e52,
# resources_servers/single_step_tool_use_with_argument_comparison/common/verification_utils.py)
# into a zero-dependency pure-stdlib module, extended with deterministic math,
# instruction-following, and multiple-choice/exact-match verification utilities.

"""Deterministic, zero-egress NeMo Gym verification utilities (Apache-2.0)."""

from __future__ import annotations

import ast
import json
import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import Enum
from fractions import Fraction
from json import JSONDecodeError
from typing import Any, Final

__all__ = [
    "SUPPORTED_IF_CONSTRAINTS",
    "ActionComparator",
    "ActionComparisonResult",
    "FunctionCallAction",
    "FunctionCallBatchAction",
    "MessageAction",
    "ParallelToolCallRewardMode",
    "StepRewardCategory",
    "ToolCallComparatorConfig",
    "VerificationResult",
    "extract_boxed",
    "extract_math_answer",
    "extract_mcq_choice",
    "find_maximum_matching",
    "normalize_math_answer",
    "numeric_equivalent",
    "synthesize_if_reference",
    "verify_exact_match",
    "verify_expected_action",
    "verify_instruction_following",
    "verify_math",
    "verify_mcq",
    "verify_response",
]

_WORD_RE: Final[re.Pattern[str]] = re.compile(r"\b[\w'-]+\b", re.UNICODE)
_SENTENCE_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"[.!?]+(?:\s+|$)")
_THOUSANDS_RE: Final[re.Pattern[str]] = re.compile(r"(?<=\d),(?=\d{3}(?:\D|$))")
_FENCE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*```(?:json|JSON)?\s*\n?(.*?)\n?\s*```\s*$",
    re.DOTALL,
)
_FINAL_ANSWER_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:####|(?:final\s+)?answer\s*[:=])\s*(.+)$",
    re.IGNORECASE | re.MULTILINE,
)
_MCQ_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"(?:final\s+)?answer\s*(?:is|:|=)\s*\(?([A-Z])\)?(?:\b|$)", re.IGNORECASE),
    re.compile(r"^\s*\(?([A-Z])\)?[\.\):\s]*$", re.IGNORECASE),
    re.compile(r"^\s*\(?([A-Z])\)[\.\):\s]+", re.IGNORECASE),
    re.compile(r"\boption\s+([A-Z])\b", re.IGNORECASE),
)
_BULLET_LINE_RE: Final[re.Pattern[str]] = re.compile(r"^\s*[\*\-]\s+\S")
_TITLE_RE: Final[re.Pattern[str]] = re.compile(r"<<[^<>]+>>")

_MAX_EXPONENT: Final[float] = 1000.0
_MAX_AST_NODES: Final[int] = 128

SUPPORTED_IF_CONSTRAINTS: Final[frozenset[str]] = frozenset(
    {
        "length_constraints:number_words",
        "word_count",
        "number_words",
        "length_constraints:number_paragraphs",
        "paragraph_count",
        "number_paragraphs",
        "length_constraints:number_sentences",
        "sentence_count",
        "number_sentences",
        "keywords:existence",
        "keywords_include",
        "keywords",
        "keywords:frequency",
        "keyword_frequency",
        "keywords:forbidden_words",
        "forbidden_words",
        "detectable_format:json_format",
        "json_format",
        "structured_outputs:json",
        "detectable_format:number_bullet_lists",
        "bullet_lists",
        "detectable_format:title",
        "title",
        "change_case:english_lowercase",
        "lowercase",
        "change_case:english_capital",
        "uppercase",
        "startend:end_checker",
        "end_checker",
        "regex",
        "format_regex",
    }
)


@dataclass(frozen=True)
class VerificationResult:
    """Outcome of a single deterministic NeMo Gym verification check."""

    passed: bool | None
    reward: float
    mode: str
    reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Math verification (\boxed{} extraction + symbolic/numeric equivalence)
# ---------------------------------------------------------------------------


def extract_boxed(text: str) -> str | None:
    """Extract the content of the last balanced ``\\boxed{...}`` expression."""
    if not text:
        return None
    last_content: str | None = None
    marker = "\\boxed"
    idx = 0
    length = len(text)
    while True:
        pos = text.find(marker, idx)
        if pos == -1:
            break
        cursor = pos + len(marker)
        while cursor < length and text[cursor].isspace():
            cursor += 1
        if cursor >= length or text[cursor] != "{":
            idx = pos + len(marker)
            continue
        depth = 0
        start = cursor + 1
        end = -1
        for i in range(cursor, length):
            ch = text[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        if end != -1:
            last_content = text[start:end].strip()
            idx = end + 1
        else:
            break
    return last_content


def extract_math_answer(text: str) -> str:
    """Extract a candidate math answer from a response string."""
    boxed = extract_boxed(text)
    if boxed is not None:
        return boxed
    matches = list(_FINAL_ANSWER_RE.finditer(text))
    if matches:
        return matches[-1].group(1).strip()
    return text.strip()


def _replace_latex_fracs(expr: str) -> str:
    """Convert ``\\frac{a}{b}``, ``\\dfrac{a}{b}``, ``\\tfrac{a}{b}`` into ``(a)/(b)``."""
    out = expr
    for cmd in ("\\dfrac", "\\tfrac", "\\frac"):
        while cmd in out:
            pos = out.find(cmd)
            cursor = pos + len(cmd)
            parts: list[str] = []
            valid = True
            for _ in range(2):
                while cursor < len(out) and out[cursor].isspace():
                    cursor += 1
                if cursor >= len(out) or out[cursor] != "{":
                    valid = False
                    break
                depth = 0
                start = cursor + 1
                end = -1
                for i in range(cursor, len(out)):
                    if out[i] == "{":
                        depth += 1
                    elif out[i] == "}":
                        depth -= 1
                        if depth == 0:
                            end = i
                            break
                if end == -1:
                    valid = False
                    break
                parts.append(out[start:end])
                cursor = end + 1
            if not valid or len(parts) != 2:
                break
            out = f"{out[:pos]}(({parts[0]})/({parts[1]})){out[cursor:]}"
    return out


def _strip_latex_wrapper_command(expr: str, command: str) -> str:
    """Replace ``\\text{foo}`` / ``\\mathrm{foo}`` with ``foo``."""
    out = expr
    while command in out:
        pos = out.find(command)
        cursor = pos + len(command)
        while cursor < len(out) and out[cursor].isspace():
            cursor += 1
        if cursor >= len(out) or out[cursor] != "{":
            break
        depth = 0
        start = cursor + 1
        end = -1
        for i in range(cursor, len(out)):
            if out[i] == "{":
                depth += 1
            elif out[i] == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        if end == -1:
            break
        out = f"{out[:pos]}{out[start:end]}{out[end + 1:]}"
    return out


def normalize_math_answer(expr: str) -> str:
    """Normalize a LaTeX / plain-text math answer into a canonical form."""
    text = expr.strip()
    boxed = extract_boxed(text)
    if boxed is not None:
        text = boxed
    text = text.strip()
    if text.startswith("$$") and text.endswith("$$") and len(text) >= 4:
        text = text[2:-2].strip()
    elif text.startswith("$") and text.endswith("$") and len(text) >= 2:
        text = text[1:-1].strip()
    if text.startswith("\\(") and text.endswith("\\)"):
        text = text[2:-2].strip()
    if text.startswith("\\[") and text.endswith("\\]"):
        text = text[2:-2].strip()

    for cmd in ("\\text", "\\mathrm", "\\mathbf", "\\operatorname"):
        text = _strip_latex_wrapper_command(text, cmd)

    text = _replace_latex_fracs(text)
    text = re.sub(r"\\sqrt\s*\{([^{}]+)\}", r"sqrt(\1)", text)
    text = text.replace("\\left", "").replace("\\right", "")
    text = text.replace("\\,", "").replace("\\;", "").replace("\\!", "").replace("\\quad", "")
    text = text.replace("\\cdot", "*").replace("\\times", "*").replace("\\div", "/")
    text = text.replace("\\pi", "pi")
    text = text.replace("\\%", "%")
    text = text.replace("−", "-").replace("–", "-")
    text = _THOUSANDS_RE.sub("", text)
    text = text.rstrip(".").strip()
    text = re.sub(r"\s+", " ", text)
    return text


def _eval_ast_node(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _eval_ast_node(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    if isinstance(node, ast.Name) and node.id == "pi":
        return math.pi
    if isinstance(node, ast.UnaryOp):
        val = _eval_ast_node(node.operand)
        if isinstance(node.op, ast.UAdd):
            return +val
        if isinstance(node.op, ast.USub):
            return -val
        raise ValueError("Unsupported unary operator")
    if isinstance(node, ast.BinOp):
        left = _eval_ast_node(node.left)
        right = _eval_ast_node(node.right)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Div):
            if right == 0.0:
                raise ValueError("Division by zero")
            return left / right
        if isinstance(node.op, ast.Pow):
            if abs(right) > _MAX_EXPONENT:
                raise ValueError("Exponent too large")
            return float(left**right)
        raise ValueError("Unsupported binary operator")
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and len(node.args) == 1 and not node.keywords:
        arg = _eval_ast_node(node.args[0])
        if node.func.id == "sqrt":
            if arg < 0:
                raise ValueError("Square root of negative number")
            return math.sqrt(arg)
        if node.func.id == "abs":
            return abs(arg)
    raise ValueError("Unsupported expression node")


def _try_exact_fraction(expr: str) -> Fraction | None:
    cleaned = expr.strip()
    if not cleaned:
        return None
    is_percent = cleaned.endswith("%")
    if is_percent:
        cleaned = cleaned[:-1].strip()
    try:
        dec = Decimal(cleaned)
        if not dec.is_finite():
            return None
        frac = Fraction(dec)
        return frac / 100 if is_percent else frac
    except (InvalidOperation, ValueError):
        pass
    try:
        # Handle simple integer/decimal fractions like "3/4" or "((3)/(4))"
        stripped = cleaned.replace(" ", "")
        while stripped.startswith("(") and stripped.endswith(")"):
            depth = 0
            balanced = True
            for i, ch in enumerate(stripped):
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0 and i < len(stripped) - 1:
                        balanced = False
                        break
            if balanced:
                stripped = stripped[1:-1]
            else:
                break
        if "/" in stripped and stripped.count("/") == 1:
            num_s, den_s = stripped.split("/", 1)
            num = _try_exact_fraction(num_s)
            den = _try_exact_fraction(den_s)
            if num is not None and den is not None and den != 0:
                res = num / den
                return res / 100 if is_percent else res
    except (ValueError, ZeroDivisionError):
        return None
    return None


def _try_numeric_float(expr: str) -> float | None:
    cleaned = expr.strip()
    if not cleaned:
        return None
    is_percent = cleaned.endswith("%")
    if is_percent:
        cleaned = cleaned[:-1].strip()
    cleaned = cleaned.replace("^", "**")
    try:
        tree = ast.parse(cleaned, mode="eval")
    except SyntaxError:
        return None
    if sum(1 for _ in ast.walk(tree)) > _MAX_AST_NODES:
        return None
    try:
        val = _eval_ast_node(tree)
    except (ValueError, OverflowError, ZeroDivisionError):
        return None
    if not math.isfinite(val):
        return None
    return val / 100.0 if is_percent else val


def numeric_equivalent(
    actual: str,
    expected: str,
    *,
    rel_tol: float = 1e-6,
    abs_tol: float = 1e-6,
) -> bool:
    """Return True if two math expressions are normalized-identical or numerically equivalent."""
    norm_actual = normalize_math_answer(actual)
    norm_expected = normalize_math_answer(expected)
    if not norm_actual or not norm_expected:
        return False
    if norm_actual.casefold() == norm_expected.casefold():
        return True
    if norm_actual.replace(" ", "").casefold() == norm_expected.replace(" ", "").casefold():
        return True

    frac_a = _try_exact_fraction(norm_actual)
    frac_e = _try_exact_fraction(norm_expected)
    if frac_a is not None and frac_e is not None:
        return frac_a == frac_e

    val_a = _try_numeric_float(norm_actual)
    val_e = _try_numeric_float(norm_expected)
    if val_a is not None and val_e is not None:
        return math.isclose(val_a, val_e, rel_tol=rel_tol, abs_tol=abs_tol)
    return False


def verify_math(
    response: str | None,
    expected_answer: str,
    *,
    rel_tol: float = 1e-6,
    abs_tol: float = 1e-6,
) -> VerificationResult:
    """Verify a math response via ``\\boxed{}`` extraction and numeric equivalence."""
    if not isinstance(response, str) or not response.strip():
        return VerificationResult(
            passed=False,
            reward=0.0,
            mode="math",
            reason="Empty response",
        )
    extracted = extract_math_answer(response)
    matched = numeric_equivalent(extracted, expected_answer, rel_tol=rel_tol, abs_tol=abs_tol)
    return VerificationResult(
        passed=matched,
        reward=1.0 if matched else 0.0,
        mode="math",
        reason="Matched expected math answer" if matched else "Math answer did not match expected value",
        details={"extracted": normalize_math_answer(extracted)},
    )


# ---------------------------------------------------------------------------
# Instruction-following deterministic constraint checkers
# ---------------------------------------------------------------------------


def _compare_relation(actual: int, target: int, relation: str) -> bool:
    rel = relation.strip().lower()
    if rel in ("at least", ">=", "gte", "min"):
        return actual >= target
    if rel in ("less than", "<", "lt"):
        return actual < target
    if rel in ("at most", "<=", "lte", "max"):
        return actual <= target
    if rel in ("more than", ">", "gt"):
        return actual > target
    if rel in ("equal to", "==", "=", "exact", "eq"):
        return actual == target
    return actual >= target


def _count_words(text: str) -> int:
    return len(_WORD_RE.findall(text))


def _split_paragraphs(text: str) -> list[str]:
    stripped = text.strip()
    if not stripped:
        return []
    if "***" in stripped:
        parts = [p.strip() for p in stripped.split("***")]
    else:
        parts = [p.strip() for p in re.split(r"\n\s*\n+", stripped)]
    return [p for p in parts if p]


def _count_sentences(text: str) -> int:
    cleaned = text.strip()
    if not cleaned:
        return 0
    parts = [s.strip() for s in _SENTENCE_SPLIT_RE.split(cleaned) if s.strip()]
    return max(1, len(parts))


def _check_single_if_constraint(
    response: str,
    instruction_id: str,
    kwargs: Mapping[str, Any],
) -> tuple[bool, str]:
    cid = instruction_id.strip().lower()

    if cid in ("length_constraints:number_words", "word_count", "number_words"):
        target = int(kwargs.get("num_words", 0))
        relation = str(kwargs.get("relation") or "at least")
        actual = _count_words(response)
        ok = _compare_relation(actual, target, relation)
        return ok, f"word_count={actual} ({relation} {target})"

    if cid in ("length_constraints:number_paragraphs", "paragraph_count", "number_paragraphs"):
        target = int(kwargs.get("num_paragraphs", 1))
        relation = str(kwargs.get("relation") or "equal to")
        actual = len(_split_paragraphs(response))
        ok = _compare_relation(actual, target, relation)
        return ok, f"paragraph_count={actual} ({relation} {target})"

    if cid in ("length_constraints:number_sentences", "sentence_count", "number_sentences"):
        target = int(kwargs.get("num_sentences", 1))
        relation = str(kwargs.get("relation") or "at least")
        actual = _count_sentences(response)
        ok = _compare_relation(actual, target, relation)
        return ok, f"sentence_count={actual} ({relation} {target})"

    if cid in ("keywords:existence", "keywords_include", "keywords"):
        raw_keywords = kwargs.get("keywords") or []
        keywords = [str(k) for k in raw_keywords if str(k).strip()]
        lowered = response.casefold()
        missing = [k for k in keywords if k.casefold() not in lowered]
        return len(missing) == 0, f"missing_keywords={len(missing)}"

    if cid in ("keywords:frequency", "keyword_frequency"):
        keyword = str(kwargs.get("keyword") or "").strip()
        frequency = int(kwargs.get("frequency", 1))
        relation = str(kwargs.get("relation") or "at least")
        if not keyword:
            return False, "empty keyword"
        actual = len(re.findall(re.escape(keyword), response, flags=re.IGNORECASE))
        ok = _compare_relation(actual, frequency, relation)
        return ok, f"keyword_freq={actual} ({relation} {frequency})"

    if cid in ("keywords:forbidden_words", "forbidden_words"):
        raw_forbidden = kwargs.get("forbidden_words") or []
        forbidden = [str(w) for w in raw_forbidden if str(w).strip()]
        hits: list[str] = []
        for word in forbidden:
            if word.isalnum():
                if re.search(rf"\b{re.escape(word)}\b", response, flags=re.IGNORECASE):
                    hits.append(word)
            elif word.casefold() in response.casefold():
                hits.append(word)
        return len(hits) == 0, f"forbidden_hits={len(hits)}"

    if cid in ("detectable_format:json_format", "json_format", "structured_outputs:json"):
        candidate = response.strip()
        fenced = _FENCE_RE.match(candidate)
        if fenced is not None:
            candidate = fenced.group(1).strip()
        try:
            parsed = json.loads(candidate)
        except (JSONDecodeError, TypeError):
            return False, "invalid JSON"
        required_keys = kwargs.get("required_keys")
        if required_keys:
            if not isinstance(parsed, dict):
                return False, "JSON is not an object"
            missing_keys = [k for k in required_keys if k not in parsed]
            if missing_keys:
                return False, f"missing_json_keys={len(missing_keys)}"
        return True, "valid JSON"

    if cid in ("detectable_format:number_bullet_lists", "bullet_lists"):
        target = int(kwargs.get("num_bullets", 1))
        relation = str(kwargs.get("relation") or "equal to")
        actual = sum(1 for line in response.splitlines() if _BULLET_LINE_RE.match(line))
        ok = _compare_relation(actual, target, relation)
        return ok, f"bullets={actual} ({relation} {target})"

    if cid in ("detectable_format:title", "title"):
        ok = _TITLE_RE.search(response) is not None
        return ok, "title_present" if ok else "title_missing"

    if cid in ("change_case:english_lowercase", "lowercase"):
        ok = response == response.lower() and any(ch.isalpha() for ch in response)
        return ok, "lowercase" if ok else "not_lowercase"

    if cid in ("change_case:english_capital", "uppercase"):
        ok = response == response.upper() and any(ch.isalpha() for ch in response)
        return ok, "uppercase" if ok else "not_uppercase"

    if cid in ("startend:end_checker", "end_checker"):
        phrase = str(kwargs.get("end_phrase") or "").strip()
        ok = bool(phrase) and response.rstrip().casefold().endswith(phrase.casefold())
        return ok, "end_matched" if ok else "end_mismatch"

    if cid in ("regex", "format_regex"):
        pattern = str(kwargs.get("pattern") or "")
        if not pattern:
            return False, "empty_regex"
        ok = re.search(pattern, response) is not None
        return ok, "regex_matched" if ok else "regex_mismatch"

    return False, f"unsupported_constraint:{instruction_id}"


def verify_instruction_following(
    response: str | None,
    instruction_ids: Sequence[str],
    kwargs_list: Sequence[Mapping[str, Any] | None],
) -> VerificationResult:
    """Verify deterministic instruction-following constraints (word/paragraph/keyword/JSON/etc.)."""
    if not isinstance(response, str) or not response.strip():
        return VerificationResult(
            passed=False,
            reward=0.0,
            mode="if",
            reason="Empty response",
        )
    if not instruction_ids:
        return VerificationResult(
            passed=False,
            reward=0.0,
            mode="if",
            reason="No instruction constraints declared",
        )

    results: list[tuple[str, bool, str]] = []
    for idx, inst_id in enumerate(instruction_ids):
        raw_kw = kwargs_list[idx] if idx < len(kwargs_list) else None
        kw = dict(raw_kw) if isinstance(raw_kw, Mapping) else {}
        ok, note = _check_single_if_constraint(response, inst_id, kw)
        results.append((inst_id, ok, note))

    passed_count = sum(1 for _, ok, _ in results if ok)
    all_passed = passed_count == len(results)
    fraction = passed_count / len(results)
    summary = "; ".join(f"{cid}:{'ok' if ok else note}" for cid, ok, note in results)
    return VerificationResult(
        passed=all_passed,
        reward=1.0 if all_passed else 0.0,
        mode="if",
        reason=summary[:500],
        details={"passed_constraints": passed_count, "total_constraints": len(results), "fraction_passed": fraction},
    )


def synthesize_if_reference(
    instruction_ids: Sequence[str],
    kwargs_list: Sequence[Mapping[str, Any] | None],
) -> str | None:
    """Deterministically synthesize a valid reference response for supported IF constraints."""
    if not instruction_ids:
        return None
    norm_ids = [cid.strip().lower() for cid in instruction_ids]
    kw_by_idx = [
        dict(kwargs_list[i]) if i < len(kwargs_list) and isinstance(kwargs_list[i], Mapping) else {}
        for i in range(len(norm_ids))
    ]

    needs_json = any(
        cid in ("detectable_format:json_format", "json_format", "structured_outputs:json")
        for cid in norm_ids
    )
    need_lowercase = any(cid in ("change_case:english_lowercase", "lowercase") for cid in norm_ids)
    need_uppercase = any(cid in ("change_case:english_capital", "uppercase") for cid in norm_ids)
    need_title = any(cid in ("detectable_format:title", "title") for cid in norm_ids)

    forbidden_lower: set[str] = set()
    required_keywords: list[str] = []
    keyword_freqs: list[tuple[str, int]] = []
    min_words = 1
    max_words: int | None = None
    target_paragraphs = 1
    min_sentences = 1
    num_bullets = 0
    end_phrase = ""
    json_required_keys: list[str] = []

    for cid, kw in zip(norm_ids, kw_by_idx):
        if cid in ("keywords:forbidden_words", "forbidden_words"):
            for w in kw.get("forbidden_words") or []:
                forbidden_lower.add(str(w).strip().casefold())
        elif cid in ("keywords:existence", "keywords_include", "keywords"):
            for k in kw.get("keywords") or []:
                if str(k).strip():
                    required_keywords.append(str(k).strip())
        elif cid in ("keywords:frequency", "keyword_frequency"):
            k = str(kw.get("keyword") or "").strip()
            freq = max(1, int(kw.get("frequency", 1)))
            rel = str(kw.get("relation") or "at least").lower()
            if rel in ("less than", "<"):
                freq = max(0, freq - 1)
            elif rel in ("more than", ">"):
                freq = freq + 1
            if k:
                keyword_freqs.append((k, freq))
        elif cid in ("length_constraints:number_words", "word_count", "number_words"):
            n = int(kw.get("num_words", 10))
            rel = str(kw.get("relation") or "at least").lower()
            if rel in ("at least", ">=", "gte", "min"):
                min_words = max(min_words, n)
            elif rel in ("more than", ">", "gt"):
                min_words = max(min_words, n + 1)
            elif rel in ("less than", "<", "lt"):
                bound = max(1, n - 1)
                max_words = bound if max_words is None else min(max_words, bound)
            elif rel in ("at most", "<=", "lte", "max"):
                max_words = n if max_words is None else min(max_words, n)
            elif rel in ("equal to", "==", "=", "exact", "eq"):
                min_words = max(min_words, n)
                max_words = n if max_words is None else min(max_words, n)
        elif cid in ("length_constraints:number_paragraphs", "paragraph_count", "number_paragraphs"):
            target_paragraphs = max(1, int(kw.get("num_paragraphs", 1)))
        elif cid in ("length_constraints:number_sentences", "sentence_count", "number_sentences"):
            n = int(kw.get("num_sentences", 1))
            rel = str(kw.get("relation") or "at least").lower()
            if rel in ("more than", ">", "gt"):
                min_sentences = max(min_sentences, n + 1)
            elif rel not in ("less than", "<", "lt"):
                min_sentences = max(min_sentences, n)
        elif cid in ("detectable_format:number_bullet_lists", "bullet_lists"):
            num_bullets = max(num_bullets, int(kw.get("num_bullets", 1)))
        elif cid in ("startend:end_checker", "end_checker"):
            end_phrase = str(kw.get("end_phrase") or "").strip()
        elif cid in ("detectable_format:json_format", "json_format", "structured_outputs:json"):
            for key in kw.get("required_keys") or []:
                json_required_keys.append(str(key))

    filler_pool = [
        "alpha", "bravo", "charlie", "delta", "echo", "foxtrot",
        "golf", "hotel", "india", "juliet", "kilo", "lima",
        "mike", "november", "oscar", "papa", "quebec", "romeo",
    ]
    safe_fillers = [w for w in filler_pool if w.casefold() not in forbidden_lower] or ["token"]

    if needs_json:
        payload: dict[str, Any] = {}
        for key in json_required_keys:
            payload[key] = safe_fillers[0]
        parts: list[str] = list(required_keywords)
        for kw_word, freq in keyword_freqs:
            parts.extend([kw_word] * freq)
        if not parts:
            parts = [safe_fillers[0]]
        payload.setdefault("summary", " ".join(parts))
        candidate = json.dumps(payload, ensure_ascii=False)
        idx = 0
        while _count_words(candidate) < min_words and idx < 500:
            parts.append(safe_fillers[idx % len(safe_fillers)])
            payload["summary"] = " ".join(parts)
            candidate = json.dumps(payload, ensure_ascii=False)
            idx += 1
    else:
        paragraphs: list[str] = []
        tokens_to_place: list[str] = list(required_keywords)
        for kw_word, freq in keyword_freqs:
            tokens_to_place.extend([kw_word] * freq)

        for p_idx in range(target_paragraphs):
            p_lines: list[str] = []
            if p_idx == 0 and need_title:
                p_lines.append("<<Summary>>")
            if p_idx == 0 and num_bullets > 0:
                for b_idx in range(num_bullets):
                    tok = tokens_to_place.pop(0) if tokens_to_place else safe_fillers[b_idx % len(safe_fillers)]
                    p_lines.append(f"- {tok}.")
            if p_idx == target_paragraphs - 1 and tokens_to_place:
                p_lines.append(" ".join(tokens_to_place) + ".")
                tokens_to_place = []
            elif not p_lines:
                p_lines.append(f"{safe_fillers[p_idx % len(safe_fillers)]}.")
            paragraphs.append("\n".join(p_lines))

        # Ensure minimum sentence count
        candidate = "\n\n".join(paragraphs)
        sent_idx = 0
        while _count_sentences(candidate) < min_sentences and sent_idx < 200:
            paragraphs[-1] = paragraphs[-1] + f" {safe_fillers[sent_idx % len(safe_fillers)]}."
            candidate = "\n\n".join(paragraphs)
            sent_idx += 1

        if end_phrase:
            paragraphs[-1] = paragraphs[-1] + " " + end_phrase
            candidate = "\n\n".join(paragraphs)

        # Pad words to meet min_words (inserting before end_phrase if needed)
        pad_idx = 0
        while _count_words(candidate) < min_words and pad_idx < 1000:
            filler = safe_fillers[pad_idx % len(safe_fillers)]
            if end_phrase and paragraphs[-1].endswith(end_phrase):
                prefix = paragraphs[-1][: -len(end_phrase)].rstrip()
                paragraphs[-1] = f"{prefix} {filler} {end_phrase}"
            else:
                paragraphs[-1] = f"{paragraphs[-1]} {filler}"
            candidate = "\n\n".join(paragraphs)
            pad_idx += 1

    if need_lowercase:
        candidate = candidate.lower()
    elif need_uppercase:
        candidate = candidate.upper()

    check = verify_instruction_following(candidate, instruction_ids, kwargs_list)
    if check.passed is True:
        return candidate
    return None


# ---------------------------------------------------------------------------
# Multiple-choice and exact-match verification
# ---------------------------------------------------------------------------


def extract_mcq_choice(text: str) -> str | None:
    """Extract a canonical uppercase choice letter (A-Z) from an MCQ response."""
    boxed = extract_boxed(text)
    if boxed is not None:
        cleaned = boxed.strip().strip("(). ").upper()
        if len(cleaned) == 1 and "A" <= cleaned <= "Z":
            return cleaned
    for pattern in _MCQ_PATTERNS:
        match = pattern.search(text.strip())
        if match is not None:
            return match.group(1).upper()
    return None


def verify_mcq(
    response: str | None,
    expected_answer: str,
    *,
    options: Mapping[str, str] | Sequence[str] | None = None,
) -> VerificationResult:
    """Verify a multiple-choice answer by choice letter or option text."""
    if not isinstance(response, str) or not response.strip():
        return VerificationResult(passed=False, reward=0.0, mode="mcq", reason="Empty response")

    exp_clean = expected_answer.strip()
    exp_letter = extract_mcq_choice(exp_clean)
    act_letter = extract_mcq_choice(response)

    if exp_letter is not None and act_letter is not None and exp_letter == act_letter:
        return VerificationResult(
            passed=True,
            reward=1.0,
            mode="mcq",
            reason=f"Matched choice {exp_letter}",
            details={"extracted_choice": act_letter},
        )

    # Also allow matching option text when options are provided
    if options is not None and exp_letter is not None:
        expected_text: str | None = None
        if isinstance(options, Mapping):
            raw_opt = options.get(exp_letter) or options.get(exp_letter.lower())
            if isinstance(raw_opt, str):
                expected_text = raw_opt
        elif isinstance(options, Sequence) and not isinstance(options, str):
            opt_idx = ord(exp_letter) - ord("A")
            if 0 <= opt_idx < len(options) and isinstance(options[opt_idx], str):
                expected_text = options[opt_idx]
        if expected_text and normalize_math_answer(response).casefold() == normalize_math_answer(expected_text).casefold():
            return VerificationResult(
                passed=True,
                reward=1.0,
                mode="mcq",
                reason=f"Matched option text for choice {exp_letter}",
                details={"extracted_choice": exp_letter},
            )

    if response.strip().casefold() == exp_clean.casefold():
        return VerificationResult(passed=True, reward=1.0, mode="mcq", reason="Exact match")

    return VerificationResult(
        passed=False,
        reward=0.0,
        mode="mcq",
        reason="MCQ answer did not match expected choice",
        details={"extracted_choice": act_letter},
    )


def verify_exact_match(
    response: str | None,
    expected_answer: str,
    *,
    case_sensitive: bool = False,
) -> VerificationResult:
    """Verify exact / whitespace-normalized string match (with optional \\boxed{} extraction)."""
    if not isinstance(response, str) or not response.strip():
        return VerificationResult(passed=False, reward=0.0, mode="exact", reason="Empty response")

    boxed = extract_boxed(response)
    candidate = boxed if boxed is not None else response
    norm_actual = re.sub(r"\s+", " ", candidate.strip())
    norm_expected = re.sub(r"\s+", " ", expected_answer.strip())
    if not case_sensitive:
        matched = norm_actual.casefold() == norm_expected.casefold()
    else:
        matched = norm_actual == norm_expected
    return VerificationResult(
        passed=matched,
        reward=1.0 if matched else 0.0,
        mode="exact",
        reason="Exact match succeeded" if matched else "Response did not match expected answer",
    )


# ---------------------------------------------------------------------------
# NeMo Gym single-step tool-use / Pivot action comparator (Apache-2.0)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MessageAction:
    content: str
    type: str = "message"


@dataclass(frozen=True)
class FunctionCallAction:
    name: str
    arguments: str
    type: str = "function_call"


@dataclass(frozen=True)
class FunctionCallBatchAction:
    calls: tuple[FunctionCallAction, ...]
    type: str = "function_call_batch"


ExpectedAction = MessageAction | FunctionCallAction | FunctionCallBatchAction


class StepRewardCategory(str, Enum):
    NO_ACTION_FOUND = "No tool call or chat message was found in the response"
    NO_EXPECTED_TOOL_CALL = "No tool call was found when one was expected"
    EXPECTED_CHAT_MESSAGE_FOUND = "A chat message was found as expected"
    NO_EXPECTED_CHAT_MESSAGE = "A tool call was executed when a chat message was expected"
    UNEXPECTED_TOOL = "The tool in a tool call is not the expected tool"
    ARGUMENTS_DECODE_ERROR = "An error occurred when decoding the arguments string in a tool call as a JSON object"
    ARGUMENT_VALUE_TYPE_DIFFERENT = "The type of an argument value in a tool call is different than the expected type"
    ARGUMENT_OBJECT_KEYS_DIFFERENT = (
        "The keys in an object in an argument value in a tool call are different than the keys in the expected object"
    )
    ARGUMENT_LIST_LENGTH_DIFFERENT = (
        "A list in an argument value in a tool call has a different length than the expected list"
    )
    ARGUMENT_VALUE_DIFFERENT = "An argument value in a tool call is different than the expected value"
    EXPECTED_TOOL_CALL = "A tool call that matches the expected tool call was found"
    FUNCTION_CALL_BATCH_LENGTH_DIFFERENT = "The number of tool calls in a batch is different than expected"
    EXPECTED_TOOL_CALL_BATCH = "A tool-call batch that matches the expected tool calls was found"


class ParallelToolCallRewardMode(str, Enum):
    BINARY_STRICT = "binary_strict"
    FRACTIONAL = "fractional"
    F1 = "f1"


@dataclass(frozen=True)
class ActionComparisonResult:
    reward: float
    category: StepRewardCategory


@dataclass(frozen=True)
class ToolCallComparatorConfig:
    word_count_similarity_threshold: float = 0.1
    floating_point_comparison_threshold: float = 1e-6
    parallel_tool_call_rewarding: bool = False
    allow_subset: bool = False
    allow_superset: bool = False
    parallel_tool_call_reward_mode: ParallelToolCallRewardMode = (
        ParallelToolCallRewardMode.BINARY_STRICT
    )


def _get_tool_calls(action: ExpectedAction) -> list[FunctionCallAction]:
    if isinstance(action, FunctionCallBatchAction):
        return list(action.calls)
    if isinstance(action, FunctionCallAction):
        return [action]
    return []


def find_maximum_matching(candidates: list[list[int]]) -> dict[int, int]:
    """Maximum bipartite matching between expected and actual tool calls (Kuhn's algorithm)."""
    matching: dict[int, int] = {}
    for expected_index in sorted(range(len(candidates)), key=lambda index: len(candidates[index])):
        _augment_matching(expected_index, candidates, matching, set())
    return matching


def _augment_matching(
    expected_index: int,
    candidates: list[list[int]],
    matching: dict[int, int],
    visited_actual_indices: set[int],
) -> bool:
    for actual_index in candidates[expected_index]:
        if actual_index in visited_actual_indices:
            continue
        visited_actual_indices.add(actual_index)
        is_unmatched = actual_index not in matching
        if is_unmatched or _augment_matching(
            matching[actual_index], candidates, matching, visited_actual_indices
        ):
            matching[actual_index] = expected_index
            return True
    return False


class ActionComparator:
    """NVIDIA NeMo Gym argument comparator for single-step / parallel tool-use actions."""

    def __init__(self, config: ToolCallComparatorConfig | None = None) -> None:
        self.config = config or ToolCallComparatorConfig()

    def compare_action(
        self, expected_action: ExpectedAction, actual_action: ExpectedAction
    ) -> ActionComparisonResult:
        if isinstance(expected_action, MessageAction):
            if isinstance(actual_action, MessageAction):
                return ActionComparisonResult(
                    reward=1.0, category=StepRewardCategory.EXPECTED_CHAT_MESSAGE_FOUND
                )
            return ActionComparisonResult(
                reward=0.0, category=StepRewardCategory.NO_EXPECTED_CHAT_MESSAGE
            )
        if isinstance(actual_action, MessageAction):
            return ActionComparisonResult(
                reward=0.0, category=StepRewardCategory.NO_EXPECTED_TOOL_CALL
            )
        return self.compare_tool_calls(
            _get_tool_calls(expected_action), _get_tool_calls(actual_action)
        )

    def compare_tool_calls(
        self,
        expected_calls: list[FunctionCallAction],
        actual_calls: list[FunctionCallAction],
    ) -> ActionComparisonResult:
        expected_count = len(expected_calls)
        actual_count = len(actual_calls)
        if expected_count == 1 and actual_count == 1:
            return self.compare_tool_call(expected_calls[0], actual_calls[0])
        if not self._is_call_count_admissible(expected_count, actual_count):
            return ActionComparisonResult(
                reward=0.0,
                category=StepRewardCategory.FUNCTION_CALL_BATCH_LENGTH_DIFFERENT,
            )
        candidates, failure_categories = self._build_match_candidates(
            expected_calls, actual_calls
        )
        matching = find_maximum_matching(candidates)
        reward = self._score_matched_calls(len(matching), expected_count, actual_count)
        if reward == 1.0:
            category = (
                StepRewardCategory.EXPECTED_TOOL_CALL
                if expected_count == 1
                else StepRewardCategory.EXPECTED_TOOL_CALL_BATCH
            )
            return ActionComparisonResult(reward=reward, category=category)
        unmatched = [
            i for i in range(expected_count) if i not in set(matching.values())
        ]
        if not unmatched or len(set(matching.values())) == actual_count:
            return ActionComparisonResult(
                reward=reward,
                category=StepRewardCategory.FUNCTION_CALL_BATCH_LENGTH_DIFFERENT,
            )
        return ActionComparisonResult(reward=reward, category=failure_categories[unmatched[0]])

    def _is_call_count_admissible(self, expected_count: int, actual_count: int) -> bool:
        if actual_count == expected_count or not self.config.parallel_tool_call_rewarding:
            return True
        if actual_count < expected_count:
            return self.config.allow_subset
        return self.config.allow_superset

    def _score_matched_calls(
        self, matched_count: int, expected_count: int, actual_count: int
    ) -> float:
        if not self.config.parallel_tool_call_rewarding:
            return 1.0 if matched_count == expected_count else 0.0
        if self.config.parallel_tool_call_reward_mode is ParallelToolCallRewardMode.F1:
            total = expected_count + actual_count
            return 2 * matched_count / total if total else 0.0
        required = min(expected_count, actual_count) if self.config.allow_subset else expected_count
        if self.config.parallel_tool_call_reward_mode is ParallelToolCallRewardMode.FRACTIONAL:
            return matched_count / required if required else 0.0
        return 1.0 if matched_count == required else 0.0

    def _build_match_candidates(
        self,
        expected_calls: list[FunctionCallAction],
        actual_calls: list[FunctionCallAction],
    ) -> tuple[list[list[int]], list[StepRewardCategory]]:
        candidates: list[list[int]] = []
        failure_categories: list[StepRewardCategory] = []
        for expected_call in expected_calls:
            matching_indices: list[int] = []
            failure_category = StepRewardCategory.UNEXPECTED_TOOL
            for actual_index, actual_call in enumerate(actual_calls):
                result = self.compare_tool_call(expected_call, actual_call)
                if result.reward == 1.0:
                    matching_indices.append(actual_index)
                elif failure_category is StepRewardCategory.UNEXPECTED_TOOL:
                    failure_category = result.category
            candidates.append(matching_indices)
            failure_categories.append(failure_category)
        return candidates, failure_categories

    def compare_tool_call(
        self,
        expected_tool_call: FunctionCallAction,
        actual_tool_call: FunctionCallAction,
    ) -> ActionComparisonResult:
        if expected_tool_call.name != actual_tool_call.name:
            return ActionComparisonResult(
                reward=0.0, category=StepRewardCategory.UNEXPECTED_TOOL
            )
        expected_arguments = json.loads(expected_tool_call.arguments)
        try:
            actual_arguments = json.loads(actual_tool_call.arguments)
        except (JSONDecodeError, UnicodeDecodeError, TypeError):
            return ActionComparisonResult(
                reward=0.0, category=StepRewardCategory.ARGUMENTS_DECODE_ERROR
            )
        matched, category = self.compare_tool_call_arguments(
            expected_arguments, actual_arguments
        )
        if matched:
            return ActionComparisonResult(
                reward=1.0, category=StepRewardCategory.EXPECTED_TOOL_CALL
            )
        return ActionComparisonResult(
            reward=0.0, category=category or StepRewardCategory.ARGUMENT_VALUE_DIFFERENT
        )

    def compare_tool_call_arguments(
        self, expected_value: Any, actual_value: Any
    ) -> tuple[bool, StepRewardCategory | None]:
        if type(expected_value) is bool and type(actual_value) is not bool:
            return False, StepRewardCategory.ARGUMENT_VALUE_TYPE_DIFFERENT
        if type(actual_value) is bool and type(expected_value) is not bool:
            return False, StepRewardCategory.ARGUMENT_VALUE_TYPE_DIFFERENT
        if not isinstance(actual_value, type(expected_value)):
            return False, StepRewardCategory.ARGUMENT_VALUE_TYPE_DIFFERENT

        if isinstance(expected_value, dict):
            if set(expected_value.keys()) != set(actual_value.keys()):
                return False, StepRewardCategory.ARGUMENT_OBJECT_KEYS_DIFFERENT
            for key, exp_val in expected_value.items():
                ok, cat = self.compare_tool_call_arguments(exp_val, actual_value[key])
                if not ok:
                    return False, cat
            return True, None

        if isinstance(expected_value, list):
            if len(expected_value) != len(actual_value):
                return False, StepRewardCategory.ARGUMENT_LIST_LENGTH_DIFFERENT
            for exp_item, act_item in zip(expected_value, actual_value):
                ok, cat = self.compare_tool_call_arguments(exp_item, act_item)
                if not ok:
                    return False, cat
            return True, None

        if isinstance(expected_value, float):
            if abs(actual_value - expected_value) < self.config.floating_point_comparison_threshold:
                return True, None
            return False, StepRewardCategory.ARGUMENT_VALUE_DIFFERENT

        if isinstance(expected_value, str):
            exp_counts = Counter(expected_value.strip().lower().split())
            act_counts = Counter(actual_value.strip().lower().split())
            exp_total = sum(exp_counts.values())
            act_total = sum(act_counts.values())
            if exp_total < 2 or act_total < 2:
                if expected_value != actual_value:
                    return False, StepRewardCategory.ARGUMENT_VALUE_DIFFERENT
            else:
                intersection = sum((exp_counts & act_counts).values())
                similarity = intersection / (exp_total + act_total)
                if similarity < self.config.word_count_similarity_threshold:
                    return False, StepRewardCategory.ARGUMENT_VALUE_DIFFERENT
            return True, None

        if expected_value == actual_value:
            return True, None
        return False, StepRewardCategory.ARGUMENT_VALUE_DIFFERENT


def _parse_expected_action(raw: Mapping[str, Any]) -> ExpectedAction:
    action_type = str(raw.get("type") or "")
    if action_type == "message":
        return MessageAction(content=str(raw.get("content") or ""))
    if action_type == "function_call":
        args = raw.get("arguments", "{}")
        args_str = args if isinstance(args, str) else json.dumps(args, sort_keys=True)
        return FunctionCallAction(name=str(raw.get("name") or ""), arguments=args_str)
    if action_type == "function_call_batch":
        calls: list[FunctionCallAction] = []
        for item in raw.get("calls") or []:
            if isinstance(item, Mapping):
                args = item.get("arguments", "{}")
                args_str = args if isinstance(args, str) else json.dumps(args, sort_keys=True)
                calls.append(FunctionCallAction(name=str(item.get("name") or ""), arguments=args_str))
        return FunctionCallBatchAction(calls=tuple(calls))
    raise ValueError(f"Unsupported expected_action type: {action_type!r}")


def verify_expected_action(
    response: str | None,
    expected_action: Mapping[str, Any],
    *,
    tool_calls: Sequence[Mapping[str, Any]] = (),
    word_count_similarity_threshold: float = 0.1,
    parallel_tool_call_rewarding: bool = False,
) -> VerificationResult:
    """Verify a Pivot / single-step tool-use prediction via NVIDIA NeMo Gym's comparator."""
    try:
        expected = _parse_expected_action(expected_action)
    except ValueError as exc:
        return VerificationResult(passed=False, reward=0.0, mode="action", reason=str(exc))

    parsed_calls: list[FunctionCallAction] = []
    for item in tool_calls:
        if isinstance(item, Mapping) and isinstance(item.get("name"), str):
            raw_args = item.get("arguments", "{}")
            args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, sort_keys=True)
            parsed_calls.append(FunctionCallAction(name=item["name"], arguments=args_str))

    actual: ExpectedAction | None
    if len(parsed_calls) == 1:
        actual = parsed_calls[0]
    elif len(parsed_calls) > 1:
        actual = FunctionCallBatchAction(calls=tuple(parsed_calls))
    elif isinstance(response, str) and response.strip():
        actual = MessageAction(content=response)
    else:
        actual = None

    if actual is None:
        return VerificationResult(
            passed=False,
            reward=0.0,
            mode="action",
            reason=StepRewardCategory.NO_ACTION_FOUND.value,
        )

    comparator = ActionComparator(
        ToolCallComparatorConfig(
            word_count_similarity_threshold=word_count_similarity_threshold,
            parallel_tool_call_rewarding=parallel_tool_call_rewarding,
        )
    )
    res = comparator.compare_action(expected, actual)
    return VerificationResult(
        passed=res.reward == 1.0,
        reward=float(res.reward),
        mode="action",
        reason=res.category.value,
    )


# ---------------------------------------------------------------------------
# Unified dispatcher
# ---------------------------------------------------------------------------


def verify_response(
    response: str | None,
    spec: Mapping[str, Any],
    *,
    tool_calls: Sequence[Mapping[str, Any]] = (),
) -> VerificationResult:
    """Dispatch deterministic verification for one materialized NeMo Gym task."""
    mode = str(spec.get("mode") or "exact")

    if mode == "judge":
        return VerificationResult(
            passed=None,
            reward=0.0,
            mode="judge",
            reason="LLM-judge verifier cannot be certified deterministically without egress",
        )

    if mode == "math":
        return verify_math(response, str(spec.get("expected_answer") or ""))

    if mode == "if":
        inst_ids = spec.get("instruction_id_list") or ()
        kw_list = spec.get("kwargs") or ()
        return verify_instruction_following(response, inst_ids, kw_list)

    if mode == "mcq":
        return verify_mcq(
            response,
            str(spec.get("expected_answer") or ""),
            options=spec.get("options"),
        )

    if mode == "action":
        raw_action = spec.get("expected_action")
        if not isinstance(raw_action, Mapping):
            return VerificationResult(
                passed=False, reward=0.0, mode="action", reason="Missing expected_action"
            )
        return verify_expected_action(response, raw_action, tool_calls=tool_calls)

    return verify_exact_match(
        response,
        str(spec.get("expected_answer") or ""),
        case_sensitive=bool(spec.get("case_sensitive", False)),
    )
