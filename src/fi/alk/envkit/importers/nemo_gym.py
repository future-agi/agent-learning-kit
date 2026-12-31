"""NVIDIA NeMo Gym dataset importer -> self-contained ``python_wheel`` envkit package."""

from __future__ import annotations

import hashlib
import io
import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar, Final

import jsonschema

from fi.alk import __version__ as ALK_VERSION
from fi.alk.envkit.importers import register
from fi.alk.envkit.importers._rows import (
    MAX_IMPORT_TASKS,
    allocate_split_budgets,
    is_split_not_found,
    sanitize_json_value,
)
from fi.alk.envkit.importers.contracts import (
    PIN_SCHEMA_ID,
    PIN_SCHEMA_PATH,
    UPSTREAM_LOCK_FILENAME,
    Ecosystem,
    Fetcher,
    ImportErrorCode,
    ImportResult,
    SourceKind,
    StorageTier,
    UpstreamImportError,
    UpstreamProbe,
    UpstreamRef,
)
from fi.alk.envkit.importers.tiers import (
    classify_tier,
    normalize_spdx,
    require_byo_license_ack,
)
from fi.alk.envkit.importers.vendor.nemo_gym import (
    SUPPORTED_IF_CONSTRAINTS,
    synthesize_if_reference,
    verify_response,
)
from fi.alk.envkit.manifest import EnvDomain, EnvPackageManifest, load_manifest
from fi.alk.envkit.refs import validate_name
from fi.alk.envkit.views import MIN_LEAK_ANSWER_LENGTH, scan_texts_for_leaks

__all__ = [
    "LLM_JUDGE_NOTE",
    "MAX_IMPORT_TASKS",
    "NEMO_HIDE",
    "NemoGymImporter",
]

LLM_JUDGE_NOTE: Final[str] = (
    "LLM-judge verifier cannot be certified deterministically without egress"
)
CODE_EXEC_NOTE: Final[str] = (
    "Code-execution unit-test verifier requires a sandboxed code runner; cannot be certified deterministically without a reference solution"
)
_GITHUB_DATA_SUFFIXES: Final[tuple[str, ...]] = (".jsonl", ".ndjson", ".parquet")
_GITHUB_EXCLUDED_BASENAME_SUBSTRS: Final[tuple[str, ...]] = (
    "rollout",
    "metrics",
    "materialized_inputs",
    "trajectory",
)
_GITHUB_EXCLUDED_BASENAMES: Final[frozenset[str]] = frozenset(
    {"package.json", "tsconfig.json"}
)
_MAX_IMPORT_TASKS: Final[int] = MAX_IMPORT_TASKS
_VENDOR_VERIFIER_PATH: Final[Path] = (
    Path(__file__).resolve().parent / "vendor" / "nemo_gym" / "verification_utils.py"
)

# Exact withheld field names ported from NeMo Gym (`nemogym.py` HIDE + answer/rubric/verifier columns).
NEMO_HIDE: Final[frozenset[str]] = frozenset(
    {
        "expected_action",
        "ref_message",
        "ref_patch",
        "exp_cal_state",
        "verifier_metadata.unit_tests",
        "verifier_metadata.tests",
        "evaluation_criteria.actions",
        "evaluation_criteria.communicate_info",
        "verifier.patterns",
        "response_policy_mapped",
        "expanded_completion",
        "simplifications",
        "simplified_values",
        "preference_ranking",
        "score1",
        "score2",
        "chosen",
        "rejected",
        "rubric.pass_criteria",
        "customer_scenario",
        # Answer, solution, verifier, and rubric columns:
        "expected_answer",
        "expected_result",
        "expected_output",
        "expected_code_contains",
        "ground_truth",
        "ground_truths",
        "answer",
        "answers",
        "final_answer",
        "gold_answer",
        "gold",
        "solution",
        "solutions",
        "reference_solution",
        "reference_answer",
        "verifier_kwargs",
        "verifier_metadata",
        "verifier",
        "judge_rubric",
        "rubric",
        "rubrics",
        "llm_judge",
        "judge_prompt",
        "judge_model",
        "grading_rubric",
        "pass_criteria",
        "instruction_id_list",
        "kwargs",
        "constraints",
        "evaluation_criteria",
        "task_data",
        "unit_tests",
        "test_cases",
        "tests",
    }
)

_ANSWER_OR_VERIFIER_KEY_RE: Final[re.Pattern[str]] = re.compile(
    r"(^|[_.\-])(answers?|solutions?|ground_?truths?|gold\w*|targets?|expected\w*|"
    r"references?|oracle|correct\w*|canonical\w*|labels?|gt|pass_anchor|final_answer|"
    r"rubrics?|judge\w*|verifier\w*|grading\w*|pass_criteria|unit_tests?)($|[_.\-])",
    re.IGNORECASE,
)

_NEMO_TAGS: Final[frozenset[str]] = frozenset(
    {"nemo-gym", "library:nemo-gym", "nemotron-rl", "library:nemotron-rl"}
)

_JUDGE_NAME_RE: Final[re.Pattern[str]] = re.compile(
    r"(llm[_\-\s]?judge|judge|rubric|genrm|multichallenge|abstention|simpleqa|"
    r"omniscience|ifbench|inverse[_\-]?if|jailbreak|over[_\-]?refusal|autograder|"
    r"aegis[_\-]?v4|generative[_\-]?reward|arena[_\-]?judge|critpt|polymath|text[_\-]?to[_\-]?sql)",
    re.IGNORECASE,
)
_DETERMINISTIC_JUDGEMENT_EXCEPTIONS: Final[frozenset[str]] = frozenset(
    {"math_proof_judgement"}
)
_JUDGE_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "judge_rubric",
        "rubric",
        "rubrics",
        "llm_judge",
        "judge_prompt",
        "judge_model",
        "grading_rubric",
        "pass_criteria",
        "preference_ranking",
    }
)
_MATH_HINT_RE: Final[re.Pattern[str]] = re.compile(
    r"(math|algebra|calc|gsm8k|aime|olympiad|dapo|openmath|arithmetic|geometry|number[_\-]?theory)",
    re.IGNORECASE,
)
_MCQ_HINT_RE: Final[re.Pattern[str]] = re.compile(
    r"(mcqa|mcq|multiple[_\-\s]?choice|gpqa|mmlu)",
    re.IGNORECASE,
)
_IF_HINT_RE: Final[re.Pattern[str]] = re.compile(
    r"(instruction[_\-\s]?following|ifeval|format[_\-\s]?verification|structured[_\-\s]?outputs|structeval)",
    re.IGNORECASE,
)
_NUMERIC_LIKE_RE: Final[re.Pattern[str]] = re.compile(
    r"^[\s\$\-\+0-9\.,/%\(\)\\a-zA-Z\^]+$"
)
_SAFE_PUBLIC_META_KEYS: Final[tuple[str, ...]] = (
    "category",
    "domain",
    "difficulty",
    "level",
    "language",
    "question_type",
    "source",
    "dataset",
    "schema_type",
)
_ANSWER_CANDIDATE_KEYS: Final[tuple[str, ...]] = (
    "expected_answer",
    "expected_result",
    "ground_truth",
    "final_answer",
    "gold_answer",
    "answer",
    "reference_answer",
    "expected_output",
)
_REF_SOLUTION_KEYS: Final[tuple[str, ...]] = (
    "reference_solution",
    "reference_answer",
    "solution",
    "expected_answer",
    "ground_truth",
    "answer",
)
_README_LICENSE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?m)^\s*license\s*:\s*['\"]?([^\s'\"#]+)['\"]?"
)


def _parse_json_maybe(value: Any) -> Any:
    if isinstance(value, str) and value[:1] in "{[" and len(value) < 4_000_000:
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _is_official_nemo_repo(repo: str) -> bool:
    lowered = repo.strip().lower()
    return lowered.startswith("nvidia/nemotron-rl-") or lowered == "nvidia-nemo/gym"


def _resolve_license_and_tier(
    ref: UpstreamRef,
    probe: UpstreamProbe | None,
    fetcher: Fetcher,
    license_ack: str | None,
) -> tuple[str, StorageTier]:
    raw_candidates: list[str | None] = []
    if probe is not None:
        raw_candidates.append(probe.card_license)
        for tag in probe.tags:
            if tag.lower().startswith("license:"):
                raw_candidates.append(tag)

    spdx: str | None = None
    for candidate in raw_candidates:
        if candidate is None:
            continue
        try:
            spdx = normalize_spdx(candidate)
            break
        except UpstreamImportError as exc:
            if exc.code is ImportErrorCode.LICENSE_UNKNOWN:
                continue
            raise

    if spdx is None:
        readme_license: str | None = None
        try:
            readme_bytes = fetcher.read_bytes(ref, "README.md", max_bytes=256 * 1024)
            readme_text = readme_bytes.decode("utf-8", errors="ignore")
            match = _README_LICENSE_RE.search(readme_text[:4096])
            if match:
                readme_license = match.group(1)
        except (FileNotFoundError, KeyError, LookupError, UpstreamImportError, OSError):
            readme_license = None
        spdx = normalize_spdx(readme_license)

    tier, _decision = classify_tier(
        "Apache-2.0",
        (spdx,),
        featured=_is_official_nemo_repo(ref.repo),
        gated=bool(probe and probe.gated),
        private=bool(probe and probe.private),
    )
    require_byo_license_ack(tier, spdx, license_ack)
    return spdx, tier


def _derive_package_slug(ref: UpstreamRef) -> tuple[str, str]:
    """Return ``(package_name, python_module_name)`` satisfying ``NAME_RE`` (<=40 chars)."""
    raw_tail = ref.repo.split("/", 1)[1]
    if ref.subpath:
        raw_tail = f"{raw_tail}-{ref.subpath}"
    cleaned = re.sub(r"[^a-z0-9]+", "-", raw_tail.lower()).strip("-")
    for prefix in ("nemotron-rl-", "nemo-gym-", "nemo-"):
        if cleaned.startswith(prefix) and len(cleaned) > len(prefix):
            cleaned = cleaned[len(prefix) :]
            break
    if not cleaned:
        cleaned = "dataset"
    full_name = f"nemo-gym-{cleaned}"
    if len(full_name) > 40:
        digest = hashlib.sha256(f"{ref.repo}/{ref.subpath}".encode("utf-8")).hexdigest()[:6]
        max_slug_len = 40 - len("nemo-gym-") - 1 - len(digest)
        trimmed = cleaned[:max_slug_len].rstrip("-") or "ds"
        full_name = f"nemo-gym-{trimmed}-{digest}"
    validate_name(full_name)
    py_mod = full_name.replace("-", "_")
    return full_name, py_mod


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _sanitize_title(raw: str) -> str:
    cleaned = re.sub(r"[<>\x00-\x1f\x7f]+", " ", raw).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return (cleaned or "NeMo Gym Environment")[:120]


def _sanitize_summary(raw: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", raw).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return (cleaned or "Imported NVIDIA NeMo Gym RL environment.")[:280]


def _is_hidden_key(key: str, dotted_path: str) -> bool:
    if dotted_path in NEMO_HIDE or key in NEMO_HIDE:
        return True
    if dotted_path.lower() in NEMO_HIDE or key.lower() in NEMO_HIDE:
        return True
    return bool(_ANSWER_OR_VERIFIER_KEY_RE.search(key))


def _partition_row_fields(
    row: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Recursively separate hidden/answer/verifier fields from non-hidden fields."""
    public_out: dict[str, Any] = {}
    hidden_out: dict[str, Any] = {}

    def _walk(
        value: Any,
        path: str,
        depth: int,
    ) -> tuple[Any, dict[str, Any]]:
        if depth > 8:
            return value, {}
        parsed = _parse_json_maybe(value)
        if isinstance(parsed, Mapping):
            clean_map: dict[str, Any] = {}
            found_hidden: dict[str, Any] = {}
            for k, v in parsed.items():
                key_str = str(k)
                dotted = f"{path}.{key_str}" if path else key_str
                if _is_hidden_key(key_str, dotted):
                    found_hidden[dotted] = _parse_json_maybe(v)
                    continue
                child_clean, child_hidden = _walk(v, dotted, depth + 1)
                clean_map[key_str] = child_clean
                found_hidden.update(child_hidden)
            return clean_map, found_hidden
        if isinstance(parsed, list):
            clean_list: list[Any] = []
            found_hidden = {}
            for idx, item in enumerate(parsed[:500]):
                child_clean, child_hidden = _walk(item, path, depth + 1)
                clean_list.append(child_clean)
                for hk, hv in child_hidden.items():
                    found_hidden[f"{hk}[{idx}]" if hk in found_hidden else hk] = hv
            return clean_list, found_hidden
        return parsed, {}

    for k, v in row.items():
        key_str = str(k)
        if key_str == "responses_create_params":
            continue
        if _is_hidden_key(key_str, key_str):
            hidden_out[key_str] = _parse_json_maybe(v)
            continue
        cleaned, nested_hidden = _walk(v, key_str, 1)
        public_out[key_str] = cleaned
        hidden_out.update(nested_hidden)

    return public_out, hidden_out


def _extract_message_content(raw_content: Any) -> str:
    if isinstance(raw_content, str):
        return raw_content
    if isinstance(raw_content, list):
        parts: list[str] = []
        for item in raw_content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                text = item.get("text") or item.get("content")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(p for p in parts if p)
    return ""


def _extract_public_conversation(
    row: Mapping[str, Any],
) -> tuple[str, list[dict[str, str]], list[dict[str, Any]]]:
    """Extract prompt text, normalized messages, and public tool defs from ``responses_create_params``."""
    rcp = _parse_json_maybe(row.get("responses_create_params"))
    rcp_dict = rcp if isinstance(rcp, Mapping) else {}

    messages: list[dict[str, str]] = []
    instructions = rcp_dict.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        messages.append({"role": "system", "content": instructions.strip()})

    raw_input = _parse_json_maybe(rcp_dict.get("input"))
    if raw_input is None:
        raw_input = _parse_json_maybe(row.get("messages"))
    if raw_input is None:
        for key in ("prompt", "question", "problem"):
            val = row.get(key)
            if isinstance(val, str) and val.strip():
                raw_input = val.strip()
                break

    if isinstance(raw_input, str) and raw_input.strip():
        messages.append({"role": "user", "content": raw_input.strip()})
    elif isinstance(raw_input, list):
        for item in raw_input:
            if not isinstance(item, Mapping):
                continue
            item_type = str(item.get("type") or "")
            if item_type == "function_call":
                name = str(item.get("name") or "")
                args = item.get("arguments", "{}")
                args_str = args if isinstance(args, str) else json.dumps(args, sort_keys=True)
                messages.append({"role": "assistant", "content": f"[tool_call:{name}] {args_str}"})
            elif item_type == "function_call_output":
                output = item.get("output")
                out_str = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
                messages.append({"role": "tool", "content": out_str})
            else:
                role = str(item.get("role") or "user")
                content = _extract_message_content(item.get("content"))
                if content.strip():
                    messages.append({"role": role, "content": content.strip()})

    # Render clean public prompt from extracted conversation turns.
    prompt_parts: list[str] = []
    for msg in messages:
        role = msg["role"]
        content = msg["content"]
        if len(messages) == 1 and role == "user":
            prompt_parts.append(content)
        else:
            prompt_parts.append(f"[{role}] {content}")
    prompt = "\n\n".join(prompt_parts).strip()

    # Extract public function tool declarations (if any).
    tools_out: list[dict[str, Any]] = []
    raw_tools = rcp_dict.get("tools")
    if isinstance(raw_tools, list):
        for item in raw_tools:
            if not isinstance(item, Mapping):
                continue
            fn_obj = item.get("function") if isinstance(item.get("function"), Mapping) else item
            name = fn_obj.get("name")
            if isinstance(name, str) and name.strip():
                entry: dict[str, Any] = {
                    "name": name.strip(),
                    "description": str(fn_obj.get("description") or "").strip(),
                }
                params = fn_obj.get("parameters")
                if isinstance(params, Mapping):
                    entry["parameters"] = dict(params)
                tools_out.append(entry)

    return prompt, messages, tools_out


def _extract_agent_name(row: Mapping[str, Any]) -> str:
    agent_ref = _parse_json_maybe(row.get("agent_ref"))
    if isinstance(agent_ref, Mapping):
        name = agent_ref.get("name") or agent_ref.get("resources_server")
        if isinstance(name, str) and name.strip():
            return name.strip()
    for key in ("resources_server", "task_source", "verifier_type", "grading_mode"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _has_llm_judge_signal(
    row: Mapping[str, Any],
    hidden: Mapping[str, Any],
    agent_name: str,
    ref: UpstreamRef,
    probe: UpstreamProbe | None,
) -> bool:
    if row.get("use_llm_judge") is True:
        return True
    for key in _JUDGE_ROW_KEYS:
        val = row.get(key)
        if val not in (None, "", [], {}):
            return True
    for dotted_key, val in hidden.items():
        if val in (None, "", [], {}):
            continue
        leaf = dotted_key.rsplit(".", 1)[-1].lower()
        if leaf in _JUDGE_ROW_KEYS or "judge" in leaf or "rubric" in leaf:
            return True
        if isinstance(val, Mapping):
            for nested_k, nested_v in val.items():
                if nested_v not in (None, "", [], {}) and (
                    str(nested_k).lower() in _JUDGE_ROW_KEYS
                    or "judge" in str(nested_k).lower()
                    or "rubric" in str(nested_k).lower()
                ):
                    return True
    if row.get("chosen") is not None and row.get("rejected") is not None:
        return True

    for candidate in (
        agent_name,
        str(row.get("verifier_type") or ""),
        str(row.get("grading_mode") or ""),
        str(row.get("resources_server") or ""),
    ):
        cleaned = candidate.strip().lower()
        if cleaned and cleaned not in _DETERMINISTIC_JUDGEMENT_EXCEPTIONS:
            if _JUDGE_NAME_RE.search(cleaned):
                return True

    repo_lower = ref.repo.lower()
    if _JUDGE_NAME_RE.search(repo_lower) and not any(
        k in row and row[k] not in (None, "", [])
        for k in ("instruction_id_list", "expected_action")
    ):
        return True
    if probe is not None and any(_JUDGE_NAME_RE.search(tag) for tag in probe.tags):
        return True
    return False


def _extract_if_constraints(
    row: Mapping[str, Any],
    hidden: Mapping[str, Any],
) -> tuple[list[str], list[dict[str, Any]]] | None:
    """Extract IFEval / NeMo Gym deterministic instruction-following constraints if present."""
    raw_ids = _parse_json_maybe(row.get("instruction_id_list"))
    raw_kwargs = _parse_json_maybe(row.get("kwargs"))

    verifier_kwargs = _parse_json_maybe(row.get("verifier_kwargs"))
    if raw_ids is None and isinstance(verifier_kwargs, Mapping):
        raw_ids = verifier_kwargs.get("instruction_id_list")
        raw_kwargs = verifier_kwargs.get("kwargs")

    if raw_ids is None:
        for bucket_key in ("verifier_metadata", "task_data"):
            bucket = _parse_json_maybe(hidden.get(bucket_key) or row.get(bucket_key))
            if isinstance(bucket, Mapping) and bucket.get("instruction_id_list"):
                raw_ids = bucket.get("instruction_id_list")
                raw_kwargs = bucket.get("kwargs")
                break

    if isinstance(raw_ids, list) and raw_ids:
        inst_ids = [str(cid).strip() for cid in raw_ids if str(cid).strip()]
        kw_list: list[dict[str, Any]] = []
        if isinstance(raw_kwargs, list):
            for idx in range(len(inst_ids)):
                item = raw_kwargs[idx] if idx < len(raw_kwargs) else {}
                kw_list.append(dict(item) if isinstance(item, Mapping) else {})
        elif isinstance(raw_kwargs, Mapping):
            kw_list = [dict(raw_kwargs) for _ in inst_ids]
        else:
            kw_list = [{} for _ in inst_ids]
        return inst_ids, kw_list

    # Also support shorthand verifier_kwargs dicts (e.g. {"num_words": 50, "keywords": [...], "json_format": True})
    if isinstance(verifier_kwargs, Mapping) and verifier_kwargs:
        inst_ids = []
        kw_list = []
        if "num_words" in verifier_kwargs:
            inst_ids.append("length_constraints:number_words")
            kw_list.append(
                {
                    "num_words": verifier_kwargs["num_words"],
                    "relation": verifier_kwargs.get("word_relation")
                    or verifier_kwargs.get("relation", "at least"),
                }
            )
        if "num_paragraphs" in verifier_kwargs:
            inst_ids.append("length_constraints:number_paragraphs")
            kw_list.append(
                {
                    "num_paragraphs": verifier_kwargs["num_paragraphs"],
                    "relation": verifier_kwargs.get("paragraph_relation", "equal to"),
                }
            )
        if "keywords" in verifier_kwargs:
            inst_ids.append("keywords:existence")
            kw_list.append({"keywords": list(verifier_kwargs["keywords"])})
        if "forbidden_words" in verifier_kwargs:
            inst_ids.append("keywords:forbidden_words")
            kw_list.append({"forbidden_words": list(verifier_kwargs["forbidden_words"])})
        if verifier_kwargs.get("json_format") is True or "required_keys" in verifier_kwargs:
            inst_ids.append("detectable_format:json_format")
            kw_list.append(
                {"required_keys": list(verifier_kwargs.get("required_keys") or [])}
            )
        if inst_ids:
            return inst_ids, kw_list

    return None


def _extract_expected_answer_scalar(
    row: Mapping[str, Any],
    hidden: Mapping[str, Any],
) -> str | None:
    for key in _ANSWER_CANDIDATE_KEYS:
        val = row.get(key)
        if val is None:
            val = hidden.get(key)
        if val is not None and not isinstance(val, (dict, list)):
            text = str(val).strip()
            if text:
                return text
    for bucket_key in ("verifier_metadata", "verifier_kwargs", "task_data"):
        bucket = _parse_json_maybe(row.get(bucket_key) or hidden.get(bucket_key))
        if isinstance(bucket, Mapping):
            for key in _ANSWER_CANDIDATE_KEYS:
                val = bucket.get(key)
                if val is not None and not isinstance(val, (dict, list)):
                    text = str(val).strip()
                    if text:
                        return text
    return None


def _extract_explicit_reference_solution(
    row: Mapping[str, Any],
    hidden: Mapping[str, Any],
) -> str | None:
    for key in _REF_SOLUTION_KEYS:
        val = row.get(key)
        if val is None:
            val = hidden.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return str(val)
    return None


def _has_code_unit_tests(
    row: Mapping[str, Any],
    hidden: Mapping[str, Any],
) -> bool:
    for key in ("unit_tests", "test_cases"):
        if row.get(key) not in (None, "", [], {}):
            return True
        if hidden.get(key) not in (None, "", [], {}):
            return True
    for dotted_key, val in hidden.items():
        if val in (None, "", [], {}):
            continue
        leaf = dotted_key.rsplit(".", 1)[-1].lower()
        if leaf in ("unit_tests", "test_cases"):
            return True
        if isinstance(val, Mapping):
            for nested_k in ("unit_tests", "test_cases"):
                if val.get(nested_k) not in (None, "", [], {}):
                    return True
    vm = _parse_json_maybe(row.get("verifier_metadata"))
    if isinstance(vm, Mapping):
        for nested_k in ("unit_tests", "test_cases"):
            if vm.get(nested_k) not in (None, "", [], {}):
                return True
    return False


def _build_task_verification_spec(
    row: Mapping[str, Any],
    hidden: Mapping[str, Any],
    prompt: str,
    options: Any,
    agent_name: str,
    ref: UpstreamRef,
    probe: UpstreamProbe | None,
) -> tuple[dict[str, Any], bool, str]:
    """Classify one row into a verification spec, returning ``(spec, is_deterministic, reason)``."""
    # 1. Fail-closed LLM-judge / rubric detection takes precedence.
    if _has_llm_judge_signal(row, hidden, agent_name, ref, probe):
        return (
            {"mode": "judge"},
            False,
            LLM_JUDGE_NOTE,
        )

    # 2. Pivot / single-step tool-use expected_action.
    expected_action = _parse_json_maybe(row.get("expected_action"))
    if isinstance(expected_action, Mapping) and expected_action.get("type") in {
        "message",
        "function_call",
        "function_call_batch",
    }:
        spec: dict[str, Any] = {
            "mode": "action",
            "expected_action": dict(expected_action),
        }
        return spec, True, ""

    # 3. Deterministic instruction-following constraints.
    if_constraints = _extract_if_constraints(row, hidden)
    if if_constraints is not None:
        inst_ids, kw_list = if_constraints
        unsupported = [
            cid for cid in inst_ids if cid.strip().lower() not in SUPPORTED_IF_CONSTRAINTS
        ]
        if unsupported:
            return (
                {"mode": "judge"},
                False,
                f"Unsupported non-deterministic instruction constraint(s): {', '.join(unsupported)}",
            )
        explicit_ref = _extract_explicit_reference_solution(row, hidden)
        spec_check: dict[str, Any] = {
            "mode": "if",
            "instruction_id_list": inst_ids,
            "kwargs": kw_list,
        }
        chosen_ref: str | None = None
        if explicit_ref and verify_response(explicit_ref, spec_check).passed is True:
            chosen_ref = explicit_ref
        else:
            chosen_ref = synthesize_if_reference(inst_ids, kw_list)
        if chosen_ref is None:
            return (
                {"mode": "judge"},
                False,
                "Could not synthesize a deterministic reference solution for IF constraints",
            )
        spec_check["ref_solution"] = chosen_ref
        return spec_check, True, ""

    # 4. Expected scalar answer -> MCQ, math, or exact match.
    expected_answer = _extract_expected_answer_scalar(row, hidden)
    if expected_answer is not None:
        is_mcq = bool(options) or bool(
            _MCQ_HINT_RE.search(agent_name) or _MCQ_HINT_RE.search(ref.repo)
        )
        if is_mcq:
            spec = {
                "mode": "mcq",
                "expected_answer": expected_answer,
                "ref_solution": expected_answer,
            }
            return spec, True, ""

        is_math = bool(
            _MATH_HINT_RE.search(agent_name)
            or _MATH_HINT_RE.search(ref.repo)
            or (probe is not None and any(_MATH_HINT_RE.search(t) for t in probe.tags))
            or "\\boxed" in prompt
            or "\\frac" in expected_answer
            or "\\boxed" in expected_answer
            or (
                _NUMERIC_LIKE_RE.fullmatch(expected_answer) is not None
                and any(ch.isdigit() for ch in expected_answer)
            )
        )
        if is_math:
            ref_sol = (
                expected_answer
                if "\\boxed{" in expected_answer
                else f"\\boxed{{{expected_answer}}}"
            )
            spec = {
                "mode": "math",
                "expected_answer": expected_answer,
                "ref_solution": ref_sol,
            }
            return spec, True, ""

        spec = {
            "mode": "exact",
            "expected_answer": expected_answer,
            "ref_solution": expected_answer,
        }
        return spec, True, ""

    # 5. Unit-test code-generation tasks (e.g. NeMo Gym resources_servers/code_gen).
    if _has_code_unit_tests(row, hidden):
        return (
            {"mode": "code"},
            False,
            CODE_EXEC_NOTE,
        )

    return (
        {"mode": "judge"},
        False,
        LLM_JUDGE_NOTE,
    )


def _infer_domain(
    modes: set[str],
    ref: UpstreamRef,
    probe: UpstreamProbe | None,
) -> EnvDomain:
    haystack = " ".join(
        [ref.repo, ref.subpath, *(probe.tags if probe is not None else ())]
    ).lower()
    if "action" in modes or "tool" in haystack:
        return EnvDomain.TOOL_USE
    if "code" in modes or "code" in haystack or "swe" in haystack:
        return EnvDomain.CODING
    if "math" in modes or _MATH_HINT_RE.search(haystack):
        return EnvDomain.MATH
    if "if" in modes or _IF_HINT_RE.search(haystack):
        return EnvDomain.REASONING
    if "mcq" in modes or "science" in haystack or "gpqa" in haystack:
        return EnvDomain.SCIENCE
    return EnvDomain.REASONING


def _normalize_split_name(raw_split: str) -> str:
    lowered = raw_split.strip().lower()
    if lowered in ("train", "training"):
        return "train"
    if lowered in ("val", "valid", "validation", "dev"):
        return "validation"
    if lowered in ("test", "eval", "evaluation"):
        return "test"
    return "train"


def _is_candidate_github_data_file(rel_path: str) -> bool:
    posix = PurePosixPath(rel_path)
    basename_lower = posix.name.lower()
    if basename_lower in _GITHUB_EXCLUDED_BASENAMES or basename_lower.endswith(".lock"):
        return False
    if not basename_lower.endswith(_GITHUB_DATA_SUFFIXES):
        return False
    return not any(tok in basename_lower for tok in _GITHUB_EXCLUDED_BASENAME_SUBSTRS)


def _select_github_data_files(
    files: Sequence[tuple[str, int]],
    subpath: str,
) -> list[str]:
    paths = [path for path, _size in files]
    if subpath:
        prefix = f"{subpath}/"
        scoped = [path for path in paths if path.startswith(prefix)]
        if scoped:
            paths = scoped

    candidates = [path for path in paths if _is_candidate_github_data_file(path)]
    if not candidates:
        return []

    def _in_data_dir(path: str) -> bool:
        parts = [p.lower() for p in PurePosixPath(path).parts[:-1]]
        return "data" in parts

    in_data = [path for path in candidates if _in_data_dir(path)]
    pool = in_data if in_data else candidates

    def _sort_key(path: str) -> tuple[int, str]:
        name = PurePosixPath(path).name.lower()
        if name in ("example.jsonl", "example.ndjson"):
            return (0, path)
        if name.endswith((".jsonl", ".ndjson")):
            return (1, path)
        return (2, path)

    return sorted(pool, key=_sort_key)


def _split_for_github_filename(rel_path: str) -> str:
    stem = PurePosixPath(rel_path).stem.lower()
    if "test" in stem or "eval" in stem:
        return "test"
    if "val" in stem or "dev" in stem:
        return "validation"
    return "train"


def _read_github_data_file_rows(
    ref: UpstreamRef,
    fetcher: Fetcher,
    rel_path: str,
    *,
    max_rows: int,
) -> tuple[list[Mapping[str, Any]], bool]:
    raw = fetcher.read_bytes(ref, rel_path)
    lower = rel_path.lower()
    rows: list[Mapping[str, Any]] = []
    truncated = False

    if lower.endswith((".jsonl", ".ndjson")):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                f"Invalid UTF-8 in GitHub data file {rel_path!r}: {exc}",
                "Verify the upstream JSONL file is valid UTF-8.",
            ) from exc
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise UpstreamImportError(
                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                    f"Invalid JSONL row in {rel_path!r}: {exc}",
                    "Verify the upstream JSONL file format.",
                ) from exc
            if not isinstance(obj, Mapping):
                continue
            if len(rows) >= max_rows:
                truncated = True
                break
            rows.append(dict(obj))
        return rows, truncated

    if lower.endswith(".parquet"):
        try:
            import pyarrow.parquet as pq
        except ImportError as exc:
            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                "pyarrow is required to read Parquet upstream files.",
                "Install pyarrow and retry.",
            ) from exc
        try:
            parquet_file = pq.ParquetFile(io.BytesIO(raw))
            for batch in parquet_file.iter_batches(batch_size=min(max(max_rows, 1), 512)):
                for row in batch.to_pylist():
                    if not isinstance(row, Mapping):
                        continue
                    if len(rows) >= max_rows:
                        truncated = True
                        return rows, truncated
                    rows.append(dict(row))
        except Exception as exc:  # noqa: BLE001
            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                f"Invalid Parquet file {rel_path!r}: {exc}",
                "Verify the upstream Parquet file format.",
            ) from exc
    return rows, truncated


def _fetch_all_rows(
    ref: UpstreamRef,
    fetcher: Fetcher,
    probe: UpstreamProbe | None,
) -> tuple[dict[str, list[Mapping[str, Any]]], bool]:
    by_split: dict[str, list[Mapping[str, Any]]] = {
        "train": [],
        "validation": [],
        "test": [],
    }
    probing_defaults = probe is None or not probe.split_counts
    if not probing_defaults:
        assert probe is not None
        raw_splits = list(probe.split_counts.keys())
        split_budgets = allocate_split_budgets(probe.split_counts, max_tasks=MAX_IMPORT_TASKS)
    else:
        raw_splits = ["train", "validation", "test"]
        split_budgets = {}

    total_loaded = 0
    truncated = False
    for raw_split in raw_splits:
        remaining = MAX_IMPORT_TASKS - total_loaded
        split_cap = (
            min(remaining, split_budgets[raw_split])
            if raw_split in split_budgets
            else remaining
        )
        if split_cap <= 0:
            if not truncated:
                try:
                    if next(iter(fetcher.read_rows(ref, raw_split, limit=1)), None) is not None:
                        truncated = True
                except (FileNotFoundError, KeyError, LookupError):
                    pass
                except UpstreamImportError as exc:
                    if not (
                        is_split_not_found(exc)
                        or (probing_defaults and exc.code is ImportErrorCode.UPSTREAM_GONE)
                    ):
                        raise
            continue
        try:
            row_iter = iter(fetcher.read_rows(ref, raw_split, limit=split_cap + 1))
            rows: list[Mapping[str, Any]] = []
            for row in row_iter:
                if not isinstance(row, Mapping):
                    continue
                if len(rows) >= split_cap or total_loaded + len(rows) >= MAX_IMPORT_TASKS:
                    truncated = True
                    break
                rows.append(dict(row))
        except (FileNotFoundError, KeyError, LookupError):
            if not probing_defaults:
                raise
            continue
        except UpstreamImportError as exc:
            if is_split_not_found(exc):
                if not probing_defaults:
                    raise
                continue
            if probing_defaults and exc.code is ImportErrorCode.UPSTREAM_GONE:
                continue
            raise
        target_split = _normalize_split_name(raw_split)
        by_split[target_split].extend(rows)
        total_loaded += len(rows)

    if total_loaded == 0 and ref.source_kind is SourceKind.GITHUB:
        listed_files = fetcher.list_files(ref)
        candidate_files = _select_github_data_files(listed_files, ref.subpath)
        for rel_path in candidate_files:
            remaining = MAX_IMPORT_TASKS - total_loaded
            if remaining <= 0:
                more_rows, _ = _read_github_data_file_rows(ref, fetcher, rel_path, max_rows=1)
                if more_rows:
                    truncated = True
                break
            file_rows, file_truncated = _read_github_data_file_rows(
                ref, fetcher, rel_path, max_rows=remaining
            )
            if file_truncated:
                truncated = True
            if file_rows:
                target_split = _split_for_github_filename(rel_path)
                by_split[target_split].extend(file_rows)
                total_loaded += len(file_rows)

    if total_loaded == 0:
        raise UpstreamImportError(
            ImportErrorCode.FORMAT_UNRECOGNIZED,
            f"No dataset rows found for NeMo Gym upstream {ref.repo!r}.",
            "Verify the dataset splits are non-empty and readable via the fetcher.",
        )

    # If upstream only published a single train split with >= 2 rows, derive a
    # deterministic train/test partition so [splits] exercises held-out evaluation.
    if by_split["train"] and not by_split["test"] and not by_split["validation"]:
        train_rows = by_split["train"]
        if len(train_rows) >= 2:
            test_count = max(1, len(train_rows) // 5)
            scored = sorted(
                range(len(train_rows)),
                key=lambda idx: hashlib.sha256(
                    f"{ref.revision}:{idx}".encode("utf-8")
                ).hexdigest(),
            )
            test_indices = set(scored[:test_count])
            new_train = [r for i, r in enumerate(train_rows) if i not in test_indices]
            new_test = [r for i, r in enumerate(train_rows) if i in test_indices]
            by_split["train"] = new_train
            by_split["test"] = new_test

    return by_split, truncated


def _is_self_leaking_row(
    spec: Mapping[str, Any],
    prompt: str,
    public_data: Mapping[str, Any],
) -> bool:
    """Return True if a withheld answer/ref_solution (>=12 chars) appears in prompt or public_data."""
    needles: list[str] = []
    for key in ("expected_answer", "ref_solution"):
        val = spec.get(key)
        if isinstance(val, str):
            cleaned = val.strip()
            if len(cleaned) >= MIN_LEAK_ANSWER_LENGTH:
                needles.append(cleaned)
    if not needles:
        return False
    serialized_data = json.dumps(
        sanitize_json_value(dict(public_data)),
        sort_keys=True,
        ensure_ascii=False,
    )
    prompt_cf = prompt.casefold()
    data_cf = serialized_data.casefold()
    if any(n.casefold() in prompt_cf or n.casefold() in data_cf for n in needles):
        return True
    scan = scan_texts_for_leaks(
        {"prompt": prompt, "data": serialized_data},
        held_out_answers=needles,
        min_answer_length=MIN_LEAK_ANSWER_LENGTH,
    )
    return bool(scan.hits)


def _make_unique_task_id(
    row: Mapping[str, Any],
    split: str,
    index: int,
    seen: set[str],
) -> str:
    raw_id = None
    for key in ("task_id", "id", "uuid", "question_id", "query_id", "hash_id"):
        val = row.get(key)
        if isinstance(val, (str, int)) and not isinstance(val, bool) and str(val).strip():
            raw_id = re.sub(r"[^A-Za-z0-9._-]+", "-", str(val).strip()).strip("-")[:48]
            break
    candidate = f"{split}-{index:04d}" if not raw_id else f"{split}-{raw_id}"
    if candidate in seen:
        candidate = f"{split}-{index:04d}-{raw_id or 'task'}"
    while candidate in seen:
        candidate = f"{candidate}-x"
    seen.add(candidate)
    return candidate


def _render_world_py() -> str:
    return '''"""Public NeMo Gym environment world (zero withheld dependencies)."""

from __future__ import annotations

from typing import Any

from fi.alk.extensions import Task, World, tool


class NemoGymWorld(World):
    """Minimal stateless-per-episode world exposing answer and action submission tools."""

    def reset(self, task: Task, seed: int) -> None:
        del task, seed
        self._submitted = False
        self._answer: str | None = None
        self._tool_calls: list[dict[str, str]] = []

    @tool(writes=True)
    def submit(self, answer: str) -> dict[str, Any]:
        """Submit the final text response for grading."""
        self._answer = answer
        self._submitted = True
        return {"submitted": True, "kind": "answer"}

    @tool(writes=True)
    def tool_call(self, name: str, arguments: str) -> dict[str, Any]:
        """Submit a predicted tool call with its function name and JSON arguments string."""
        self._tool_calls.append({"name": name, "arguments": arguments})
        self._submitted = True
        return {
            "submitted": True,
            "kind": "tool_call",
            "count": len(self._tool_calls),
        }

    def state(self) -> dict[str, Any]:
        return {
            "submitted": self._submitted,
            "answer": self._answer,
            "tool_calls": list(self._tool_calls),
        }
'''


def _render_tasks_py() -> str:
    return '''"""Withheld TaskSource loading public train tasks and withheld test tasks/answers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fi.alk.extensions import Task, TaskSource


def _find_package_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "held" / "answers.json").is_file() or (
            parent / "data" / "tasks.json"
        ).is_file():
            return parent
    return here.parents[4]


class Tasks(TaskSource):
    """Deterministic TaskSource backed by data/tasks.json, test_tasks.json, and held/answers.json."""

    def __init__(self) -> None:
        root = _find_package_root()
        train_path = Path(__file__).resolve().with_name("train_tasks.json")
        test_path = Path(__file__).resolve().with_name("test_tasks.json")
        answers_path = Path(__file__).resolve().with_name("answers.json")
        if not answers_path.is_file():
            answers_path = root / "held" / "answers.json"

        public_payload = (
            json.loads(train_path.read_text(encoding="utf-8"))
            if train_path.is_file()
            else {"train": []}
        )
        held_tasks_payload = (
            json.loads(test_path.read_text(encoding="utf-8"))
            if test_path.is_file()
            else {"test": [], "validation": []}
        )
        answers_payload = (
            json.loads(answers_path.read_text(encoding="utf-8"))
            if answers_path.is_file()
            else {}
        )

        self._splits_data: dict[str, list[dict[str, Any]]] = {
            "train": list(public_payload.get("train") or []),
            "test": list(held_tasks_payload.get("test") or []),
            "validation": list(held_tasks_payload.get("validation") or []),
        }
        self._answers: dict[str, dict[str, Any]] = dict(
            answers_payload.get("tasks") or {}
        )

    def splits(self) -> dict[str, int]:
        counts: dict[str, int] = {
            "train": len(self._splits_data["train"]),
            "test": len(self._splits_data["test"]),
        }
        if self._splits_data["validation"]:
            counts["validation"] = len(self._splits_data["validation"])
        return counts

    def task(self, split: str, index: int) -> Task:
        items = self._splits_data.get(split)
        if items is None or not (0 <= index < len(items)):
            raise IndexError(f"Task index {index} out of range for split {split!r}")
        entry = items[index]
        task_id = str(entry["id"])
        answer_record = self._answers.get(task_id, {})
        spec = dict(answer_record.get("spec") or {})
        return Task(
            id=task_id,
            split=split,  # type: ignore[arg-type]
            prompt=str(entry["prompt"]),
            data=dict(entry.get("data") or {}),
            private=spec,
            max_turns=int(entry.get("max_turns") or 10),
        )
'''


def _render_verify_py(pkg_mod: str) -> str:
    return f'''"""Withheld deterministic verifier and reference solver for NeMo Gym tasks."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from fi.alk.extensions import Evidence, EvidenceVerifier, FinishedRun, Reference, Task

from {pkg_mod}.held.verification_utils import verify_response


def _extract_submission(run: FinishedRun) -> tuple[str | None, list[dict[str, Any]]]:
    state = run.state if isinstance(run.state, Mapping) else {{}}
    answer = state.get("answer")
    tool_calls = list(state.get("tool_calls") or [])
    if answer is None and not tool_calls:
        for msg in reversed(run.messages):
            if msg.get("role") == "assistant" and isinstance(msg.get("content"), str):
                text = msg["content"].strip()
                if text:
                    answer = text
                    break
    return answer if isinstance(answer, str) else None, tool_calls


class Verifier(EvidenceVerifier):
    """Grades submitted responses against withheld NeMo Gym verification specs."""

    def verify(self, run: FinishedRun) -> Evidence:
        spec = dict(run.task.private)
        if spec.get("mode") == "mcq" and "options" in run.task.data:
            spec["options"] = run.task.data["options"]

        world_state = dict(run.state) if isinstance(run.state, Mapping) else {{}}
        if spec.get("mode") == "judge":
            return Evidence(
                passed=None,
                world_state=world_state,
                components={{}},
                reason="LLM-judge verifier cannot be certified deterministically without egress",
            )
        if spec.get("mode") == "code":
            return Evidence(
                passed=None,
                world_state=world_state,
                components={{}},
                reason="Code-execution unit-test verifier requires a sandboxed code runner",
            )

        answer, tool_calls = _extract_submission(run)
        if answer is None and not tool_calls:
            return Evidence(
                passed=False,
                world_state=world_state,
                components={{"reward": 0.0}},
                reason="No answer or tool call submitted",
            )

        result = verify_response(answer, spec, tool_calls=tool_calls)
        reward = max(0.0, min(1.0, float(result.reward)))
        return Evidence(
            passed=result.passed,
            world_state=world_state,
            components={{"reward": reward}},
            reason=result.reason,
        )


class ReferenceSolver(Reference):
    """Submits the withheld deterministic reference answer or action through world tools."""

    def solve(self, task: Task, call: Callable[..., Any]) -> None:
        spec = task.private
        mode = str(spec.get("mode") or "exact")
        if mode == "action":
            action = spec.get("expected_action") or {{}}
            action_type = action.get("type")
            if action_type == "message":
                call("submit", answer=str(action.get("content") or ""))
            elif action_type == "function_call":
                call(
                    "tool_call",
                    name=str(action.get("name") or ""),
                    arguments=str(action.get("arguments") or "{{}}"),
                )
            elif action_type == "function_call_batch":
                for item in action.get("calls") or ():
                    call(
                        "tool_call",
                        name=str(item.get("name") or ""),
                        arguments=str(item.get("arguments") or "{{}}"),
                    )
            return

        ref_solution = spec.get("ref_solution")
        if isinstance(ref_solution, str) and ref_solution:
            call("submit", answer=ref_solution)
'''


def _render_alk_env_toml(
    *,
    pkg_name: str,
    pkg_mod: str,
    title: str,
    summary: str,
    domain: EnvDomain,
    modalities: Sequence[str],
    data_spdx: str,
    owner: str,
    upstream_url: str,
    repo: str,
    revision: str,
    splits: Mapping[str, int],
) -> str:
    mod_list = ", ".join(_toml_str(m) for m in modalities)
    withheld_list = ", ".join(
        _toml_str(p) for p in (f"src/{pkg_mod}/held/**",)
    )
    lines = [
        'schema = "futureagi.env-package.v1"',
        'api = "1"',
        f"name = {_toml_str('@upstream/' + pkg_name)}",
        'version = "1.0.0"',
        'kind = "python_wheel"',
        f"title = {_toml_str(title)}",
        f"summary = {_toml_str(summary)}",
        f"domain = {_toml_str(domain.value)}",
        f"modalities = [{mod_list}]",
        f"withheld = [{withheld_list}]",
        'answer_exposure = "public_upstream"',
        "",
        "[license]",
        'package = "Apache-2.0"',
        f"holder = {_toml_str(owner)}",
        f"source_url = {_toml_str(upstream_url)}",
        'notice = "NOTICE"',
        "",
        "[[license.data]]",
        f"spdx = {_toml_str(data_spdx)}",
        f"holder = {_toml_str(owner)}",
        f"source_url = {_toml_str(upstream_url)}",
        f"attribution = {_toml_str(f'Upstream dataset {repo}@{revision} ({data_spdx})')}",
        "",
        "[entrypoints]",
        f"world = {_toml_str(f'{pkg_mod}.world:NemoGymWorld')}",
        f"tasks = {_toml_str(f'{pkg_mod}.held.tasks:Tasks')}",
        f"verifier = {_toml_str(f'{pkg_mod}.held.verify:Verifier')}",
        f"reference = {_toml_str(f'{pkg_mod}.held.verify:ReferenceSolver')}",
        "",
        "[splits]",
        f"train = {int(splits.get('train', 0))}",
        f"test = {int(splits.get('test', 0))}",
    ]
    if splits.get("validation", 0) > 0:
        lines.append(f"validation = {int(splits['validation'])}")
    lines.extend(
        [
            "",
            "[limits]",
            "max_turns = 10",
            "call_timeout_seconds = 30",
            "memory_mb = 1024",
            "",
        ]
    )
    return "\n".join(lines)


def _render_pyproject_toml(
    *,
    pkg_name: str,
    pkg_mod: str,
    summary: str,
) -> str:
    return "\n".join(
        [
            "[build-system]",
            'requires = ["hatchling>=1.25,<2"]',
            'build-backend = "hatchling.build"',
            "",
            "[project]",
            f"name = {_toml_str(pkg_name)}",
            'version = "1.0.0"',
            f"description = {_toml_str(summary)}",
            'requires-python = ">=3.10"',
            'license = { text = "Apache-2.0" }',
            "dependencies = []",
            "",
            '[project.entry-points."fi.alk.environments"]',
            f"{pkg_mod} = {_toml_str(pkg_mod)}",
            "",
            "[tool.hatch.build.targets.wheel]",
            f"packages = [{_toml_str(f'src/{pkg_mod}')}]",
            "",
            "[tool.hatch.build.targets.wheel.force-include]",
            f'"alk-env.toml" = {_toml_str(f"{pkg_mod}/alk-env.toml")}',
            "",
        ]
    )


def _render_notice(
    *,
    ref: UpstreamRef,
    data_spdx: str,
    owner: str,
) -> str:
    return (
        f"Imported NeMo Gym Environment Package\n"
        f"Upstream repository: {ref.repo}\n"
        f"Upstream revision: {ref.revision}\n"
        f"Upstream URL: {ref.upstream_url}\n"
        f"Upstream data copyright holder: {owner}\n"
        f"Upstream data license: {data_spdx}\n"
        "\n"
        "Package wrapper and deterministic verification utilities:\n"
        "Licensed under the Apache License, Version 2.0.\n"
        "Includes derivative adaptations of single-step tool-use verification\n"
        "utilities from NVIDIA-NeMo/Gym (https://github.com/NVIDIA-NeMo/Gym,\n"
        "commit 3ef478df1ee163134d32a3f291f0a9e5981d0e52,\n"
        "Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES, Apache-2.0).\n"
    )


class NemoGymImporter:
    """Importer for NVIDIA NeMo Gym datasets producing ``python_wheel`` envkit packages."""

    ecosystem: ClassVar[Ecosystem] = Ecosystem.NEMO_GYM

    def detect(self, probe: UpstreamProbe) -> float:
        """Detect NeMo Gym datasets from ``responses_create_params``, tags, or repo name."""
        if "responses_create_params" in probe.columns:
            return 0.95
        lowered_tags = {tag.strip().lower() for tag in probe.tags}
        if lowered_tags & _NEMO_TAGS:
            return 0.90
        if _is_official_nemo_repo(probe.ref.repo):
            return 0.90
        return 0.0

    def materialize(
        self,
        ref: UpstreamRef,
        dest: Path,
        *,
        fetcher: Fetcher,
        license_ack: str | None = None,
        probe: UpstreamProbe | None = None,
    ) -> ImportResult:
        """Materialize a pinned NeMo Gym dataset into a self-contained ``python_wheel`` package."""
        data_spdx, tier = _resolve_license_and_tier(ref, probe, fetcher, license_ack)
        by_split, truncated = _fetch_all_rows(ref, fetcher, probe)

        pkg_name, pkg_mod = _derive_package_slug(ref)
        owner = ref.repo.split("/", 1)[0]

        public_train: list[dict[str, Any]] = []
        held_test: list[dict[str, Any]] = []
        held_validation: list[dict[str, Any]] = []
        answers_map: dict[str, dict[str, Any]] = {}

        seen_ids: set[str] = set()
        candidates: list[dict[str, Any]] = []

        for split_name in ("train", "validation", "test"):
            rows = by_split[split_name]
            for idx, row in enumerate(rows):
                task_id = _make_unique_task_id(row, split_name, idx, seen_ids)
                public_cols, hidden_cols = _partition_row_fields(row)
                prompt, messages, tools = _extract_public_conversation(row)
                if not prompt:
                    prompt = f"Complete NeMo Gym task {task_id}."

                options = public_cols.get("options")
                safe_meta: dict[str, Any] = {}
                for key in _SAFE_PUBLIC_META_KEYS:
                    val = public_cols.get(key)
                    if isinstance(val, (str, int, float, bool)) and val != "":
                        safe_meta[key] = val

                agent_name = _extract_agent_name(row)
                spec, row_deterministic, row_note = _build_task_verification_spec(
                    row=row,
                    hidden=hidden_cols,
                    prompt=prompt,
                    options=options,
                    agent_name=agent_name,
                    ref=ref,
                    probe=probe,
                )
                mode = str(spec.get("mode") or "exact")
                self_check_fail_note: str | None = None

                if row_deterministic:
                    # Self-check that reference solution actually passes deterministic verifier.
                    check_spec = dict(spec)
                    if mode == "mcq" and options is not None:
                        check_spec["options"] = options
                    if mode == "action":
                        action = spec["expected_action"]
                        atype = action.get("type")
                        if atype == "message":
                            check_res = verify_response(
                                str(action.get("content") or ""), check_spec
                            )
                        elif atype == "function_call":
                            check_res = verify_response(
                                None,
                                check_spec,
                                tool_calls=[
                                    {
                                        "name": str(action.get("name") or ""),
                                        "arguments": str(action.get("arguments") or "{}"),
                                    }
                                ],
                            )
                        else:
                            check_res = verify_response(
                                None,
                                check_spec,
                                tool_calls=[
                                    {
                                        "name": str(c.get("name") or ""),
                                        "arguments": str(c.get("arguments") or "{}"),
                                    }
                                    for c in (action.get("calls") or ())
                                ],
                            )
                    else:
                        check_res = verify_response(
                            str(spec.get("ref_solution") or ""), check_spec
                        )
                    if check_res.passed is not True:
                        self_check_fail_note = (
                            f"Deterministic reference self-check failed for task {task_id!r}"
                        )

                public_data: dict[str, Any] = {"messages": messages}
                if tools:
                    public_data["tools"] = tools
                if options not in (None, "", [], {}):
                    public_data["options"] = options
                if safe_meta:
                    public_data["metadata"] = safe_meta

                self_leaking = _is_self_leaking_row(spec, prompt, public_data)
                candidates.append(
                    {
                        "task_id": task_id,
                        "split": split_name,
                        "entry": {
                            "id": task_id,
                            "split": split_name,
                            "prompt": prompt,
                            "data": public_data,
                            "max_turns": 10,
                        },
                        "answer_record": {
                            "split": split_name,
                            "spec": spec,
                            "withheld_fields": hidden_cols,
                        },
                        "mode": mode,
                        "row_deterministic": row_deterministic,
                        "row_note": row_note,
                        "self_check_fail_note": self_check_fail_note,
                        "self_leaking": self_leaking,
                    }
                )

        notes: list[str] = []
        valid_candidates = [c for c in candidates if not c["self_leaking"]]
        if valid_candidates and len(valid_candidates) < len(candidates):
            skipped_leaking = len(candidates) - len(valid_candidates)
            surviving = valid_candidates
            notes.append(
                f"Skipped {skipped_leaking} self-leaking upstream row(s) where the prompt contained the answer verbatim"
            )
        else:
            surviving = candidates

        modes_seen: set[str] = set()
        certifiable = True
        has_judge_task = False

        for item in surviving:
            split_name = item["split"]
            task_id = item["task_id"]
            mode = item["mode"]
            modes_seen.add(mode)
            if not item["row_deterministic"]:
                certifiable = False
                if mode == "judge":
                    has_judge_task = True
                if item["row_note"] and item["row_note"] not in notes:
                    notes.append(item["row_note"])
            elif item["self_check_fail_note"]:
                certifiable = False
                if item["self_check_fail_note"] not in notes:
                    notes.append(item["self_check_fail_note"])

            if split_name == "train":
                public_train.append(item["entry"])
            elif split_name == "test":
                held_test.append(item["entry"])
            else:
                held_validation.append(item["entry"])

            answers_map[task_id] = item["answer_record"]

        if public_train and not held_test and not held_validation and len(public_train) >= 2:
            test_count = max(1, len(public_train) // 5)
            scored = sorted(
                range(len(public_train)),
                key=lambda idx: hashlib.sha256(
                    f"{ref.revision}:{public_train[idx]['id']}".encode("utf-8")
                ).hexdigest(),
            )
            test_indices = set(scored[:test_count])
            new_train: list[dict[str, Any]] = []
            for idx, entry in enumerate(public_train):
                if idx in test_indices:
                    entry["split"] = "test"
                    answers_map[entry["id"]]["split"] = "test"
                    held_test.append(entry)
                else:
                    new_train.append(entry)
            public_train = new_train

        if has_judge_task and LLM_JUDGE_NOTE not in notes:
            notes.insert(0, LLM_JUDGE_NOTE)
        if truncated:
            notes.append(
                f"Upstream dataset truncated to {MAX_IMPORT_TASKS} tasks to satisfy "
                f"ALK certification limit (MAX_PACKAGE_TASKS={MAX_IMPORT_TASKS})."
            )

        split_counts: dict[str, int] = {
            "train": len(public_train),
            "test": len(held_test),
        }
        if held_validation:
            split_counts["validation"] = len(held_validation)

        domain = _infer_domain(modes_seen, ref, probe)
        modalities = ("text", "tool")
        title_raw = (
            f"NeMo Gym {ref.repo.split('/', 1)[1]} ({ref.subpath})"
            if ref.subpath
            else f"NeMo Gym {ref.repo.split('/', 1)[1]}"
        )
        title = _sanitize_title(title_raw)
        summary = _sanitize_summary(
            f"Imported NVIDIA NeMo Gym dataset {ref.repo}@{ref.revision[:12]}."
        )

        # Write complete self-contained python_wheel package tree.
        dest_path = Path(dest)
        dest_path.mkdir(parents=True, exist_ok=True)
        pkg_root = dest_path / "src" / pkg_mod
        held_pkg = pkg_root / "held"
        tasks_pkg = held_pkg / "tasks"
        (dest_path / "data").mkdir(parents=True, exist_ok=True)
        tasks_pkg.mkdir(parents=True, exist_ok=True)

        (dest_path / "alk-env.toml").write_text(
            _render_alk_env_toml(
                pkg_name=pkg_name,
                pkg_mod=pkg_mod,
                title=title,
                summary=summary,
                domain=domain,
                modalities=modalities,
                data_spdx=data_spdx,
                owner=owner,
                upstream_url=ref.upstream_url,
                repo=ref.repo,
                revision=ref.revision,
                splits=split_counts,
            ),
            encoding="utf-8",
        )
        (dest_path / "pyproject.toml").write_text(
            _render_pyproject_toml(
                pkg_name=pkg_name,
                pkg_mod=pkg_mod,
                summary=summary,
            ),
            encoding="utf-8",
        )
        (dest_path / "NOTICE").write_text(
            _render_notice(ref=ref, data_spdx=data_spdx, owner=owner),
            encoding="utf-8",
        )

        # Train tasks under tasks entrypoint package (excluded from environment.tar.gz).
        (tasks_pkg / "train_tasks.json").write_text(
            json.dumps(
                {"train": sanitize_json_value(public_train)},
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        # Held-out test/validation public prompts strictly under tasks entrypoint package.
        (tasks_pkg / "test_tasks.json").write_text(
            json.dumps(
                {
                    "test": sanitize_json_value(held_test),
                    "validation": sanitize_json_value(held_validation),
                },
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        # ALL withheld answers / NEMO_HIDE fields strictly inside tasks subpackage
        # so certify C5 treats them as TaskSource data (checking Task.private isolation)
        # rather than raw grader source literals.
        (tasks_pkg / "answers.json").write_text(
            json.dumps(
                {"tasks": sanitize_json_value(answers_map)},
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        # Self-contained Python package modules.
        (pkg_root / "__init__.py").write_text(
            '"""Imported NeMo Gym environment package."""\n',
            encoding="utf-8",
        )
        (pkg_root / "world.py").write_text(_render_world_py(), encoding="utf-8")
        (held_pkg / "__init__.py").write_text(
            '"""Withheld NeMo Gym task and verifier modules."""\n',
            encoding="utf-8",
        )
        (held_pkg / "verification_utils.py").write_text(
            _VENDOR_VERIFIER_PATH.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (tasks_pkg / "__init__.py").write_text(_render_tasks_py(), encoding="utf-8")
        (held_pkg / "verify.py").write_text(
            _render_verify_py(pkg_mod), encoding="utf-8"
        )

        # Emit and validate upstream.lock.json against PIN_SCHEMA_PATH.
        pin: dict[str, Any] = {
            "schema": PIN_SCHEMA_ID,
            "ecosystem": Ecosystem.NEMO_GYM.value,
            "source_kind": ref.source_kind.value,
            "repo": ref.repo,
            "revision": ref.revision,
            "subpath": ref.subpath,
            "oci_digests": dict(ref.oci_digests),
            "upstream_url": ref.upstream_url,
            "license": {
                "spdx": data_spdx,
                "source_url": ref.upstream_url,
            },
            "tier": int(tier),
            "imported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "alk_version": ALK_VERSION,
        }
        pin_schema = json.loads(PIN_SCHEMA_PATH.read_text(encoding="utf-8"))
        jsonschema.validate(instance=pin, schema=pin_schema)
        (dest_path / UPSTREAM_LOCK_FILENAME).write_text(
            json.dumps(pin, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        loaded_manifest: EnvPackageManifest = load_manifest(dest_path)
        return ImportResult(
            package_dir=dest_path,
            manifest=loaded_manifest,
            pin=pin,
            certifiable=certifiable,
            tier=tier,
            notes=tuple(notes),
        )


register(NemoGymImporter())
