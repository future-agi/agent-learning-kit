"""Prime Intellect Verifiers ecosystem importer (QA -> python_wheel, SWE -> harbor)."""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import io
import json
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar, Final, Literal

from fi.alk.bench.runners._task_images import IMAGE_REF_RE, is_pinned_image_ref
from fi.alk.envkit.manifest import (
    MANIFEST_FILENAME,
    MANIFEST_SCHEMA_ID,
    EnvDomain,
    EnvModality,
    load_manifest,
)

from . import register
from ._rows import (
    MAX_IMPORT_TASKS,
    LicenseResolution,
    NormalizedRowTask,
    ScorerKind,
    allocate_split_budgets,
    build_license_resolution,
    build_upstream_pin,
    clean_summary,
    clean_title,
    extract_prompt_text,
    extract_raw_license,
    is_split_not_found,
    make_package_slug,
    materialize_row_package,
    normalize_split,
    parse_json_value,
    sanitize_json_value,
    toml_str,
    withhold_dict,
    write_notice,
    write_upstream_pin,
)
from .contracts import (
    OCI_DIGEST_RE,
    REPO_RE,
    Ecosystem,
    Fetcher,
    ImportErrorCode,
    ImportResult,
    SourceKind,
    UpstreamImportError,
    UpstreamProbe,
    UpstreamRef,
)
from .fetch import MIRROR_ENV_VAR, HttpFetcher, probe_upstream, resolve_floating_ref
from .pins import parse_pinned_ref
from .tiers import classify_tier, normalize_spdx, require_byo_license_ack

__all__ = [
    "DATASET_HIDE",
    "DEFAULTS",
    "IMAGE_COLS",
    "KNOWN",
    "MAX_IMPORT_TASKS",
    "SWE_HIDE",
    "VerifiersImporter",
    "_GRADING_COLS",
    "hide_for",
    "is_swe",
    "issue_text",
]

# Prime's datasets and the Hub environment that loads each (ported from hf-rl-explorer/verifiers_rows.py).
KNOWN: Final[dict[str, dict[str, Any]]] = {
    "primeintellect/reverse-text-rl": {
        "env": "primeintellect/reverse-text",
        "kind": "text",
        "runtime": "v0",
        "scorer": ScorerKind.REVERSE_TEXT,
        "system": "Reverse the text character-by-character. Put your answer in <reversed_text> tags.",
    },
    "primeintellect/r2e-gym-subset-verified": {
        "env": "primeintellect/r2e-gym",
        "kind": "swe",
        "src": "r2e_gym",
    },
    "primeintellect/multi-swe-rl-verified": {
        "env": "primeintellect/multiswe",
        "kind": "swe",
        "src": "multiswe",
    },
    "primeintellect/multi-swe-rl": {
        "env": "primeintellect/multiswe",
        "kind": "swe",
        "src": "multiswe",
    },
    "primeintellect/multi-swe-bench": {
        "env": "primeintellect/multiswe",
        "kind": "swe",
        "src": "multiswe",
    },
    "primeintellect/scale-swe-verified": {
        "env": "primeintellect/scaleswe",
        "kind": "swe",
        "src": "scaleswe",
    },
    "primeintellect/swe-lego-real-data-verified": {
        "env": "primeintellect/swelego",
        "kind": "swe",
        "src": "swelego",
    },
    "primeintellect/swe-lego-real-data": {
        "env": "primeintellect/swelego",
        "kind": "swe",
        "src": "swelego",
    },
    "primeintellect/swe-rebench-v2-filtered-verified": {
        "env": "primeintellect/swerebench-v2",
        "kind": "swe",
        "src": "swerebench_v2",
    },
    "primeintellect/swe-rebench-v2-filtered-easy-verified": {
        "env": "primeintellect/swerebench-v2",
        "kind": "swe",
        "src": "swerebench_v2",
    },
}

DEFAULTS: Final[dict[str, tuple[str, str]]] = {
    "primeintellect/r2e-gym": ("PrimeIntellect/R2E-Gym-Subset-Verified", "train"),
    "primeintellect/multiswe": ("PrimeIntellect/Multi-SWE-RL-Verified", "train"),
    "primeintellect/scaleswe": ("PrimeIntellect/Scale-SWE-Verified", "train"),
    "primeintellect/swelego": ("PrimeIntellect/SWE-Lego-Real-Data-Verified", "resolved"),
    "primeintellect/swerebench-v2": ("PrimeIntellect/SWE-rebench-V2-Filtered-Verified", "train"),
}

SWE_HIDE: Final[frozenset[str]] = frozenset(
    {
        "patch",
        "test_patch",
        "fix_patch",
        "gold_patch",
        "f2p_patch",
        "f2p_script",
        "FAIL_TO_PASS",
        "PASS_TO_PASS",
        "FAIL_TO_FAIL",
        "PASS_TO_FAIL",
        "f2p",
        "p2p",
        "s2p",
        "n2p",
        "fixed_tests",
        "run_result",
        "test_patch_result",
        "fix_patch_result",
        "expected_output_json",
        "parsed_commit_content",
        "execution_result_content",
        "modified_files",
        "modified_entity_summaries",
        "relevant_files",
        "pr_commit",
        "eval_cmd",
        "eval_script",
        "resolved",
        "meta.llm_metadata",
        "pr_description",
        "hints_text",
        "hints",
        "p2p_tests",
        "f2p_tests",
        "s2p_tests",
        "n2p_tests",
    }
)

DATASET_HIDE: Final[dict[str, frozenset[str]]] = {
    "nph4rd/eleusis-simple-rules": frozenset({"code", "label", "rule_id"}),
    "nph4rd/eleusis-scaled": frozenset({"code", "label", "rule_id"}),
}

_GRADING_COLS: Final[tuple[str, ...]] = (
    "patch",
    "fix_patch",
    "test_patch",
    "FAIL_TO_PASS",
    "f2p_patch",
    "parsed_commit_content",
)

IMAGE_COLS: Final[tuple[str, ...]] = (
    "docker_image",
    "image_name",
    "image_url",
    "image",
)

_RUBRIC_KEYS: Final[frozenset[str]] = frozenset(
    {
        "rubric",
        "rubrics",
        "judge",
        "judge_prompt",
        "llm_judge",
        "criteria",
        "grading_rubric",
    }
)

_SOLUTION_HIDE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "patch",
        "fix_patch",
        "gold_patch",
        "parsed_commit_content",
        "modified_files",
        "modified_entity_summaries",
        "relevant_files",
        "pr_commit",
        "pr_description",
        "hints_text",
        "hints",
        "messages",
        "resolved",
        "fix_patch_result",
        "title",
        "body",
        "prompt",
    }
)

_SAFE_SWE_ENV_KEYS: Final[tuple[str, ...]] = (
    "repo",
    "base_commit",
    "parent_commit",
    "workdir",
    "language",
    "repo_language",
    "version",
)

_TASK_DIR_RE: Final[re.Pattern[str]] = re.compile(r"[^a-zA-Z0-9._-]+")
_GITHUB_DATA_SUFFIXES: Final[tuple[str, ...]] = (".jsonl", ".ndjson", ".parquet")
_GITHUB_EXCLUDED_BASENAME_SUBSTRS: Final[tuple[str, ...]] = (
    "metrics",
    "rollout",
    "rollouts",
    "trajectory",
    "materialized_inputs",
)
_MAX_PY_SOURCE_FILES: Final[int] = 50
_MAX_PY_SOURCE_BYTES: Final[int] = 1024 * 1024

# Built-in clean 5-letter English word list for deterministic Wordle-v0 synthesis.
_WORDLE_WORDS: Final[tuple[str, ...]] = (
    "about", "above", "acorn", "adapt", "agent", "agree", "alert", "align",
    "amber", "angel", "apple", "arena", "arrow", "asset", "atlas", "badge",
    "baker", "basic", "beach", "bench", "berry", "blade", "bloom", "board",
    "boost", "brave", "bread", "brick", "bring", "cabin", "cable", "camel",
    "canal", "candy", "cargo", "cedar", "chain", "chair", "chalk", "charm",
    "chess", "chief", "chill", "cider", "civic", "claim", "clean", "clear",
    "cliff", "climb", "clock", "cloud", "coach", "coast", "comet", "coral",
    "craft", "crane", "creek", "crisp", "crown", "curve", "cycle", "delta",
    "depth", "donor", "draft", "drain", "dream", "drift", "drive", "eagle",
    "earth", "ember", "entry", "equal", "fable", "facet", "feast", "fiber",
)


def is_swe(cols: Sequence[str]) -> bool:
    """Return True if columns represent a SWE issue-resolution dataset with grading cols."""
    col_set = set(cols)
    return any(x in col_set for x in ("problem_statement", "resolved_issues")) and any(
        x in col_set for x in _GRADING_COLS
    )


def hide_for(cols: Sequence[str], spec: str = "") -> frozenset[str]:
    """Return withheld column names for a Verifiers dataset (SWE or community)."""
    col_set = set(cols)
    own = DATASET_HIDE.get(spec.lower(), frozenset())
    if not is_swe(cols):
        return own | frozenset(_GRADING_COLS)
    extra: set[str] = {"messages"} if "messages" in col_set else set()
    if "parsed_commit_content" in col_set and "prompt" in col_set:
        extra.add("prompt")
    if "resolved_issues" in col_set and "fix_patch" in col_set:
        extra |= {"title", "body"}
    return SWE_HIDE | own | extra


def issue_text(row: Mapping[str, Any]) -> str:
    """Extract the SWE issue statement (problem_statement or Multi-SWE resolved_issues)."""
    ps = row.get("problem_statement")
    if isinstance(ps, str) and ps.strip():
        return ps.strip()
    ri = parse_json_value(row.get("resolved_issues"))
    if isinstance(ri, Mapping) and isinstance(ri.get("title"), list):
        titles = ri["title"]
        bodies = ri.get("body") if isinstance(ri.get("body"), list) else []
        ri = [
            {
                "title": title,
                "body": bodies[idx] if idx < len(bodies) else "",
            }
            for idx, title in enumerate(titles)
        ]
    if isinstance(ri, list):
        parts = [
            f"# {item.get('title') or ''}\n\n{item.get('body') or ''}".strip()
            for item in ri
            if isinstance(item, Mapping)
        ]
        return "\n\n".join(part for part in parts if part)
    return ""


def _row_id(row: Mapping[str, Any], hide: frozenset[str], fallback: str) -> str:
    for key in ("instance_id", "task_id", "id", "example_id"):
        if key in hide:
            continue
        val = row.get(key)
        if isinstance(val, (str, int)) and not isinstance(val, bool) and str(val).strip():
            return str(val).strip()
    return fallback


def _strip_image_tag(image_ref: str) -> str:
    """Strip a trailing `:tag` without stripping a registry `:port`."""
    cleaned = image_ref.strip()
    if "@" in cleaned:
        return cleaned.split("@", 1)[0]
    slash_idx = cleaned.rfind("/")
    colon_idx = cleaned.rfind(":")
    if colon_idx > slash_idx:
        return cleaned[:colon_idx]
    return cleaned


def _resolve_pinned_image(
    row: Mapping[str, Any],
    ref: UpstreamRef,
    task_id: str,
    *,
    fetcher: Fetcher | None = None,
) -> tuple[str, str, str]:
    """Resolve and validate a digest-pinned OCI image for a SWE row.

    Returns ``(full_pinned_ref, repo_name, sha256_digest)``.
    Raises ``UpstreamImportError(DIGEST_REQUIRED)`` if missing or unpinned.
    """
    raw_img: str | None = None
    for col in IMAGE_COLS:
        val = row.get(col)
        if isinstance(val, str) and val.strip():
            raw_img = val.strip()
            break

    if raw_img is None:
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"SWE task {task_id!r} specifies no container image in {IMAGE_COLS}.",
            "Provide a digest-pinned image ('repo@sha256:<64hex>') or match it explicitly in ref.oci_digests.",
        )

    if is_pinned_image_ref(raw_img):
        match = IMAGE_REF_RE.match(raw_img)
        assert match is not None
        return raw_img, match.group("repo"), f"sha256:{match.group('digest')}"

    repo_no_tag = _strip_image_tag(raw_img)
    digest = (
        ref.oci_digests.get(raw_img)
        or ref.oci_digests.get(repo_no_tag)
        or ref.oci_digests.get(raw_img.lower())
        or ref.oci_digests.get(repo_no_tag.lower())
    )
    if digest is None:
        resolver = getattr(fetcher, "resolve_oci_digest", None)
        if callable(resolver):
            mirror = os.environ.get(MIRROR_ENV_VAR, "").strip()
            try:
                resolved = resolver(raw_img, mirror=mirror)
            except (UpstreamImportError, ValueError, OSError) as exc:
                raise UpstreamImportError(
                    ImportErrorCode.DIGEST_REQUIRED,
                    f"SWE task {task_id!r} references unpinned container image {raw_img!r} and digest resolution failed: {exc}",
                    "Pin every container image with '@sha256:<64hex>' or pass its exact repo digest in UpstreamRef.oci_digests.",
                ) from exc
            if isinstance(resolved, str) and OCI_DIGEST_RE.fullmatch(resolved.strip()):
                digest = resolved.strip()

    if digest is not None and OCI_DIGEST_RE.fullmatch(digest):
        norm_repo = repo_no_tag.lower()
        candidate = f"{norm_repo}@{digest}"
        if is_pinned_image_ref(candidate):
            return candidate, norm_repo, digest

    raise UpstreamImportError(
        ImportErrorCode.DIGEST_REQUIRED,
        f"SWE task {task_id!r} references unpinned container image {raw_img!r}.",
        "Pin every container image with '@sha256:<64hex>' or pass its exact repo digest in UpstreamRef.oci_digests.",
    )


def _detect_qa_scorer(
    row: Mapping[str, Any],
    info: Mapping[str, Any],
    *,
    known_entry: Mapping[str, Any],
    probe_tags: Sequence[str],
    prompt_text: str,
) -> tuple[ScorerKind, Any, bool, str | None]:
    """Return ``(scorer_kind, ground_truth, is_certifiable, note)`` for one QA row."""
    if known_entry.get("scorer") is ScorerKind.REVERSE_TEXT:
        gt = row.get("answer")
        if not isinstance(gt, str) or not gt:
            raw_q = row.get("question") or row.get("prompt") or prompt_text
            raw_text = extract_prompt_text(raw_q)
            gt = raw_text[::-1]
        return ScorerKind.REVERSE_TEXT, gt, True, None

    lower_tags = {t.lower() for t in probe_tags}
    has_rubric_signal = (
        any(k.lower() in _RUBRIC_KEYS for k in row)
        or any(k.lower() in _RUBRIC_KEYS for k in info)
        or str(info.get("reward_type") or info.get("verifier_type") or row.get("reward_type") or "").lower()
        in {"rubric", "llm_judge", "judge", "model_judge"}
        or any(t in lower_tags for t in ("rubric", "llm-judge", "llm_judge"))
    )

    ground_truth: Any = None
    for key in (
        "answer",
        "ground_truth",
        "expected_answer",
        "expected",
        "target",
        "label",
        "answerKey",
        "answer_key",
    ):
        if row.get(key) not in (None, ""):
            ground_truth = parse_json_value(row[key])
            break
    if ground_truth is None:
        for key in ("answer", "ground_truth", "expected", "target", "answerKey", "json_schema"):
            if info.get(key) not in (None, ""):
                ground_truth = parse_json_value(info[key])
                break

    if has_rubric_signal or ground_truth is None:
        return (
            ScorerKind.UNVERIFIED_RUBRIC,
            ground_truth if ground_truth is not None else info.get("rubric") or row.get("rubric") or "",
            False,
            "Verifiers rubric/LLM-judge reward detected; package is not deterministically certifiable.",
        )

    explicit = str(info.get("scorer") or info.get("parser") or row.get("scorer") or "").strip().lower()
    if explicit in {"gsm8k", "boxed_math", "exact_match", "multiple_choice", "json_schema", "reverse_text"}:
        return ScorerKind(explicit), ground_truth, True, None

    if "json_schema" in row or "json_schema" in info:
        schema_obj = parse_json_value(row.get("json_schema") or info.get("json_schema"))
        if isinstance(schema_obj, Mapping):
            gt_payload: Any = (
                {"schema": dict(schema_obj), "expected": ground_truth}
                if ground_truth is not schema_obj
                else dict(schema_obj)
            )
            return ScorerKind.JSON_SCHEMA, gt_payload, True, None

    gt_str = str(ground_truth)
    if "####" in gt_str:
        return ScorerKind.GSM8K, ground_truth, True, None
    if "\\boxed{" in gt_str or "\\boxed{" in prompt_text:
        return ScorerKind.BOXED_MATH, ground_truth, True, None
    if (
        ("choices" in row or "options" in row or "choices" in info)
        and isinstance(ground_truth, str)
        and len(ground_truth.strip("() ")) == 1
        and ground_truth.strip("() ").isalpha()
    ):
        return ScorerKind.MULTIPLE_CHOICE, ground_truth, True, None

    return ScorerKind.EXACT_MATCH, ground_truth, True, None


def _safe_task_dir_name(raw_id: str, index: int, seen: set[str]) -> str:
    cleaned = _TASK_DIR_RE.sub("-", str(raw_id or "").strip()).strip("-.")
    if not cleaned or cleaned.lower() in {".git", "solution", "tests", "verifier", "environment"}:
        cleaned = f"task-{index:04d}"
    cleaned = cleaned[:80].rstrip("-.") or f"task-{index:04d}"
    candidate = cleaned
    suffix = 1
    while candidate in seen:
        candidate = f"{cleaned[:72]}-{suffix}"
        suffix += 1
    seen.add(candidate)
    return candidate


def _first_description_line(text: str, fallback: str) -> str:
    for line in text.splitlines():
        cleaned = re.sub(r"^[#>*\-\s`]+", "", line).strip()
        if cleaned:
            return clean_summary(cleaned, fallback=fallback)[:160]
    return clean_summary(fallback, fallback="Resolve SWE task.")[:160]


def _render_swe_test_sh(eval_cmd: str) -> str:
    safe_cmd = eval_cmd.strip() if eval_cmd.strip() else "pytest"
    return (
        "#!/bin/sh\n"
        "set -eu\n"
        'SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"\n'
        'if [ -f "$SCRIPT_DIR/test.patch" ]; then\n'
        '  git apply "$SCRIPT_DIR/test.patch" 2>/dev/null || patch -p1 < "$SCRIPT_DIR/test.patch"\n'
        "fi\n"
        "mkdir -p /logs/verifier\n"
        f"if sh -c {json.dumps(safe_cmd)}; then\n"
        '  printf \'{"parse_status": "ok", "verdict": "ok"}\\n\' > /logs/verifier/reward-details.json\n'
        '  printf "1.0\\n" > /logs/verifier/reward.txt\n'
        "else\n"
        '  printf \'{"parse_status": "ok", "verdict": "tests_failed"}\\n\' > /logs/verifier/reward-details.json\n'
        '  printf "0.0\\n" > /logs/verifier/reward.txt\n'
        "fi\n"
    )


def _render_swe_solve_sh(has_gold_patch: bool) -> str:
    if not has_gold_patch:
        return "#!/bin/sh\nset -eu\nexit 1\n"
    return (
        "#!/bin/sh\n"
        "set -eu\n"
        'SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"\n'
        'git apply "$SCRIPT_DIR/gold.patch" 2>/dev/null || patch -p1 < "$SCRIPT_DIR/gold.patch"\n'
    )


def _materialize_swe_harbor(
    *,
    ref: UpstreamRef,
    dest: Path,
    rows_by_split: Sequence[tuple[Literal["train", "validation", "test"], Mapping[str, Any]]],
    all_cols: Sequence[str],
    license_res: LicenseResolution,
    extra_notes: Sequence[str] = (),
    fetcher: Fetcher | None = None,
    extra_data_sources: Sequence[tuple[UpstreamRef, str]] = (),
) -> ImportResult:
    hide_set = hide_for(all_cols, ref.repo) | SWE_HIDE | frozenset(_GRADING_COLS)
    package_slug = make_package_slug("verifiers", ref.repo, ref.subpath)
    title = clean_title(f"Verifiers SWE {ref.repo.split('/', 1)[-1]}", fallback=f"Verifiers {ref.repo}")
    summary = clean_summary(
        f"Imported Verifiers SWE Harbor suite from {ref.repo}.",
        fallback="Imported Verifiers SWE Harbor suite.",
    )

    pkg_dir = Path(dest)
    tasks_root = pkg_dir / "tasks"
    tasks_root.mkdir(parents=True, exist_ok=True)

    split_counts: dict[Literal["train", "validation", "test"], int] = {
        "train": 0,
        "validation": 0,
        "test": 0,
    }
    seen_dirs: set[str] = set()
    pinned_digests: dict[str, str] = dict(ref.oci_digests)

    for idx, (split_name, row) in enumerate(rows_by_split):
        raw_id = _row_id(row, hide_set, fallback=f"{split_name}-{idx:04d}")
        task_dir_name = _safe_task_dir_name(raw_id, idx, seen_dirs)
        pinned_ref, img_repo, img_digest = _resolve_pinned_image(
            row, ref, raw_id, fetcher=fetcher
        )
        pinned_digests[img_repo] = img_digest

        prompt = issue_text(row)
        if not prompt.strip():
            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                f"SWE task {raw_id!r} has an empty problem_statement / resolved_issues.",
                "Ensure every SWE row provides a non-empty issue description.",
            )

        clean_row, withheld_map, _withheld_names = withhold_dict(
            row,
            hide=hide_set,
            keep=("instance_id", "task_id"),
            strip_blobs=True,
        )
        if not isinstance(clean_row, Mapping):
            clean_row = {}

        task_dir = tasks_root / task_dir_name
        env_dir = task_dir / "environment"
        tests_dir = task_dir / "tests"
        sol_dir = task_dir / "solution"
        env_dir.mkdir(parents=True, exist_ok=True)
        tests_dir.mkdir(parents=True, exist_ok=True)
        sol_dir.mkdir(parents=True, exist_ok=True)

        # Public task files: ZERO withheld/SWE_HIDE content.
        (task_dir / "instruction.md").write_text(prompt.rstrip() + "\n", encoding="utf-8")

        desc = _first_description_line(prompt, fallback=f"Resolve SWE issue {raw_id}")
        task_toml = "\n".join(
            [
                'version = "1.0"',
                "",
                "[task]",
                f"name = {toml_str(f'{package_slug}/{task_dir_name}')}",
                f"description = {toml_str(desc)}",
                "",
                "[metadata]",
                f"split = {toml_str(split_name)}",
                f"upstream_repo = {toml_str(ref.repo)}",
                f"instance_id = {toml_str(raw_id)}",
                "",
                "[environment]",
                f"docker_image = {toml_str(pinned_ref)}",
                "",
                "[agent]",
                "timeout_sec = 300",
                "",
                "[verifier]",
                "timeout_sec = 300",
                "",
            ]
        )
        (task_dir / "task.toml").write_text(task_toml, encoding="utf-8")

        (env_dir / "Dockerfile").write_text(f"FROM {pinned_ref}\n", encoding="utf-8")
        safe_env_meta = {
            k: clean_row[k]
            for k in _SAFE_SWE_ENV_KEYS
            if k in clean_row and clean_row[k] not in (None, "")
        }
        if safe_env_meta:
            (env_dir / "repo_meta.json").write_text(
                json.dumps(
                    sanitize_json_value(safe_env_meta),
                    indent=2,
                    sort_keys=True,
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

        # Withheld solution/ and tests/ files.
        solution_payload: dict[str, Any] = {}
        tests_payload: dict[str, Any] = {}
        for key, val in withheld_map.items():
            top = key.split(".", 1)[0]
            if top in _SOLUTION_HIDE_KEYS:
                solution_payload[key] = val
            else:
                tests_payload[key] = val

        gold_patch: str | None = None
        for pkey in ("patch", "fix_patch", "gold_patch"):
            raw_patch = row.get(pkey)
            if isinstance(raw_patch, str) and raw_patch.strip():
                gold_patch = raw_patch
                break
        if gold_patch is not None:
            (sol_dir / "gold.patch").write_text(
                gold_patch.rstrip("\n") + "\n", encoding="utf-8"
            )
        if solution_payload:
            (sol_dir / "withheld_solution.json").write_text(
                json.dumps(
                    sanitize_json_value(solution_payload),
                    indent=2,
                    sort_keys=True,
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
        solve_sh_path = sol_dir / "solve.sh"
        solve_sh_path.write_text(
            _render_swe_solve_sh(gold_patch is not None), encoding="utf-8"
        )
        solve_sh_path.chmod(0o755)

        test_patch: str | None = None
        for tkey in ("test_patch", "f2p_patch"):
            raw_tp = row.get(tkey)
            if isinstance(raw_tp, str) and raw_tp.strip():
                test_patch = raw_tp
                break
        if test_patch is not None:
            (tests_dir / "test.patch").write_text(
                test_patch.rstrip("\n") + "\n", encoding="utf-8"
            )

        eval_cmd_raw = row.get("eval_cmd") or row.get("test_cmd")
        if not eval_cmd_raw and isinstance(parse_json_value(row.get("install_config")), Mapping):
            eval_cmd_raw = parse_json_value(row.get("install_config")).get("test_cmd")
        if isinstance(eval_cmd_raw, list):
            eval_cmd = " ".join(str(x) for x in eval_cmd_raw)
        else:
            eval_cmd = str(eval_cmd_raw or "pytest")

        test_sh_path = tests_dir / "test.sh"
        test_sh_path.write_text(_render_swe_test_sh(eval_cmd), encoding="utf-8")
        test_sh_path.chmod(0o755)

        tests_task_json: dict[str, Any] = {
            "instance_id": raw_id,
            "eval_cmd": eval_cmd,
            "withheld_grading": tests_payload,
        }
        (tests_dir / "task.json").write_text(
            json.dumps(
                sanitize_json_value(tests_task_json),
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        split_counts[split_name] += 1

    owner = ref.repo.split("/", 1)[0]
    manifest_lines = [
        f"schema = {toml_str(MANIFEST_SCHEMA_ID)}",
        'api = "1"',
        f"name = {toml_str(f'@upstream/{package_slug}')}",
        'version = "1.0.0"',
        'kind = "harbor"',
        f"title = {toml_str(title)}",
        f"summary = {toml_str(summary)}",
        f"domain = {toml_str(EnvDomain.SOFTWARE_ENGINEERING.value)}",
        'modalities = ["shell", "code", "text"]',
        "withheld = []",
        'answer_exposure = "public_upstream"',
        "",
        "[license]",
        f"package = {toml_str(license_res.package_spdx)}",
        f"holder = {toml_str(owner)}",
        f"source_url = {toml_str(ref.upstream_url)}",
        'notice = "NOTICE"',
        "",
        "[[license.data]]",
        f"spdx = {toml_str(license_res.upstream_spdx)}",
        f"holder = {toml_str(owner)}",
        f"source_url = {toml_str(ref.upstream_url)}",
        f"attribution = {toml_str(f'Imported from {ref.repo}@{ref.revision[:12]}')}",
    ]
    for extra_ref, extra_spdx in extra_data_sources:
        extra_owner = extra_ref.repo.split("/", 1)[0]
        manifest_lines.extend(
            [
                "",
                "[[license.data]]",
                f"spdx = {toml_str(extra_spdx)}",
                f"holder = {toml_str(extra_owner)}",
                f"source_url = {toml_str(extra_ref.upstream_url)}",
                f"attribution = {toml_str(f'Imported dataset {extra_ref.repo}@{extra_ref.revision[:12]}')}",
            ]
        )
    manifest_lines.extend(
        [
            "",
            "[harbor]",
            'root = "tasks"',
            "",
            "[splits]",
            f"train = {split_counts['train']}",
            f"test = {split_counts['test']}",
        ]
    )
    if split_counts["validation"] > 0:
        manifest_lines.append(f"validation = {split_counts['validation']}")
    manifest_lines.extend(
        [
            "",
            "[limits]",
            "max_turns = 50",
            "call_timeout_seconds = 300",
            "memory_mb = 4096",
            "",
        ]
    )
    (pkg_dir / MANIFEST_FILENAME).write_text("\n".join(manifest_lines), encoding="utf-8")

    write_notice(
        pkg_dir,
        title=title,
        holder=owner,
        spdx=license_res.upstream_spdx,
        upstream_url=ref.upstream_url,
        extra_sources=extra_data_sources,
    )
    pin = build_upstream_pin(
        ref,
        spdx=license_res.upstream_spdx,
        tier=license_res.tier,
        oci_digests=pinned_digests,
    )
    write_upstream_pin(pkg_dir, pin)

    manifest = load_manifest(pkg_dir)
    all_notes = tuple(dict.fromkeys([*license_res.notes, *extra_notes]))
    return ImportResult(
        package_dir=pkg_dir,
        manifest=manifest,
        pin=pin,
        certifiable=True,
        tier=license_res.tier,
        notes=all_notes,
    )


def _scope_github_paths(
    files: Sequence[tuple[str, int]],
    subpath: str,
) -> list[tuple[str, int]]:
    if subpath:
        prefix = f"{subpath}/"
        scoped = [(p, sz) for p, sz in files if p.startswith(prefix)]
        if scoped:
            return scoped
    return list(files)


def _is_candidate_github_data_file(rel_path: str) -> bool:
    posix = PurePosixPath(rel_path)
    parts_lower = [part.lower() for part in posix.parts[:-1]]
    if "outputs" in parts_lower:
        return False
    name_lower = posix.name.lower()
    if not name_lower.endswith(_GITHUB_DATA_SUFFIXES):
        return False
    return not any(tok in name_lower for tok in _GITHUB_EXCLUDED_BASENAME_SUBSTRS)


def _read_github_bundled_rows(
    ref: UpstreamRef,
    fetcher: Fetcher,
    files: Sequence[tuple[str, int]],
) -> tuple[
    list[tuple[Literal["train", "validation", "test"], Mapping[str, Any]]],
    list[str],
    bool,
]:
    scoped = _scope_github_paths(files, ref.subpath)
    candidates = sorted(
        path for path, _size in scoped if _is_candidate_github_data_file(path)
    )
    if not candidates:
        return [], [], False

    rows_out: list[tuple[Literal["train", "validation", "test"], Mapping[str, Any]]] = []
    cols_out: list[str] = []
    seen_cols: set[str] = set()
    truncated = False

    def _record_row(split_name: Literal["train", "validation", "test"], row: Mapping[str, Any]) -> None:
        rows_out.append((split_name, dict(row)))
        for col in row:
            c = str(col)
            if c not in seen_cols:
                seen_cols.add(c)
                cols_out.append(c)

    for rel_path in candidates:
        if len(rows_out) >= MAX_IMPORT_TASKS:
            truncated = True
            break
        stem = PurePosixPath(rel_path).stem.lower()
        split_name = normalize_split(stem)
        raw = fetcher.read_bytes(ref, rel_path)
        lower = rel_path.lower()
        if lower.endswith((".jsonl", ".ndjson")):
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise UpstreamImportError(
                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                    f"Invalid UTF-8 in bundled data file {rel_path!r}: {exc}",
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
                if len(rows_out) >= MAX_IMPORT_TASKS:
                    truncated = True
                    break
                _record_row(split_name, obj)
        elif lower.endswith(".parquet"):
            try:
                import pyarrow.parquet as pq
            except ImportError as exc:
                raise UpstreamImportError(
                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                    "pyarrow is required to read Parquet upstream files.",
                    "Install pyarrow and retry.",
                ) from exc
            try:
                pq_file = pq.ParquetFile(io.BytesIO(raw))
                for batch in pq_file.iter_batches(batch_size=512):
                    for row in batch.to_pylist():
                        if not isinstance(row, Mapping):
                            continue
                        if len(rows_out) >= MAX_IMPORT_TASKS:
                            truncated = True
                            break
                        _record_row(split_name, row)
                    if truncated:
                        break
            except Exception as exc:  # noqa: BLE001
                raise UpstreamImportError(
                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                    f"Invalid Parquet file {rel_path!r}: {exc}",
                    "Verify the upstream Parquet file format.",
                ) from exc

    return rows_out, cols_out, truncated


def _resolve_ast_str(node: ast.AST | None, env: Mapping[str, str]) -> str | None:
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        val = node.value.strip()
        return val or None
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("lower", "upper", "strip")
        and not node.args
        and not node.keywords
    ):
        inner = _resolve_ast_str(node.func.value, env)
        if inner is not None:
            return getattr(inner, node.func.attr)()
    return None


def _collect_module_dict_first_strings(
    tree: ast.Module,
) -> dict[str, dict[str, tuple[str, str | None]]]:
    """Extract simple module-level dict tables mapping key -> ``(hf_repo, default_split)``."""
    tables: dict[str, dict[str, tuple[str, str | None]]] = {}
    for stmt in tree.body:
        target_name: str | None = None
        val_node: ast.AST | None = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            target_name = stmt.targets[0].id
            val_node = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            target_name = stmt.target.id
            val_node = stmt.value
        if target_name is None or not isinstance(val_node, ast.Dict):
            continue
        mapping: dict[str, tuple[str, str | None]] = {}
        for k_node, v_node in zip(val_node.keys, val_node.values):
            if not (isinstance(k_node, ast.Constant) and isinstance(k_node.value, str)):
                continue
            key_str = k_node.value
            if isinstance(v_node, ast.Constant) and isinstance(v_node.value, str):
                mapping[key_str] = (v_node.value.strip(), None)
            elif isinstance(v_node, (ast.Tuple, ast.List)) and v_node.elts:
                first = v_node.elts[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    split_cand: str | None = None
                    for extra_el in v_node.elts[1:]:
                        if (
                            isinstance(extra_el, ast.Constant)
                            and isinstance(extra_el.value, str)
                            and extra_el.value.strip().lower()
                            in ("train", "validation", "val", "test", "eval")
                        ):
                            split_cand = extra_el.value.strip()
                            break
                    mapping[key_str] = (first.value.strip(), split_cand)
        if mapping:
            tables[target_name] = mapping
    return tables


def _clean_hf_split_name(raw_split: str | None) -> str | None:
    if not raw_split:
        return None
    cleaned = raw_split.split("[", 1)[0].split("+", 1)[0].strip()
    if cleaned and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", cleaned):
        return cleaned
    return None


def _extract_hf_datasets_from_python(
    source: str,
) -> list[tuple[str, str | None, str | None]]:
    """Statically AST-parse Python source to discover ``load_dataset(...)`` HF repos.

    Never executes untrusted code. Resolves module-level string constants,
    function parameter string defaults, simple local assignments, and
    ``get_dataset_config_names(...)`` fallbacks when ``load_dataset`` is called
    with a variable.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    module_strings: dict[str, str] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                val = stmt.value.value.strip()
                if val:
                    for tgt in stmt.targets:
                        if isinstance(tgt, ast.Name):
                            module_strings[tgt.id] = val
        elif isinstance(stmt, ast.AnnAssign):
            if (
                isinstance(stmt.target, ast.Name)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                val = stmt.value.value.strip()
                if val:
                    module_strings[stmt.target.id] = val

    module_tables = _collect_module_dict_first_strings(tree)
    discovered: list[tuple[str, str | None, str | None]] = []
    seen: set[tuple[str, str | None, str | None]] = set()
    saw_load_dataset_call = False

    def _add(repo: str, cfg: str | None, split: str | None) -> None:
        cleaned_repo = repo.strip()
        if not REPO_RE.fullmatch(cleaned_repo) or ".." in cleaned_repo:
            return
        cleaned_cfg = cfg.strip() if isinstance(cfg, str) and cfg.strip() else None
        cleaned_split = _clean_hf_split_name(split)
        entry = (cleaned_repo, cleaned_cfg, cleaned_split)
        if entry not in seen:
            seen.add(entry)
            discovered.append(entry)

    def _is_call_named(call: ast.Call, name: str) -> bool:
        return (isinstance(call.func, ast.Name) and call.func.id == name) or (
            isinstance(call.func, ast.Attribute) and call.func.attr == name
        )

    def _scan_scope(nodes: Sequence[ast.AST], scope_env: dict[str, str]) -> None:
        nonlocal saw_load_dataset_call
        # First pass: collect simple local string assignments and dict table unpacks.
        for node in nodes:
            for sub in ast.walk(node):
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub is not node:
                    continue
                if isinstance(sub, ast.Assign):
                    resolved_val = _resolve_ast_str(sub.value, scope_env)
                    if resolved_val is not None:
                        for tgt in sub.targets:
                            if isinstance(tgt, ast.Name):
                                scope_env.setdefault(tgt.id, resolved_val)
                    elif (
                        isinstance(sub.value, ast.Subscript)
                        and isinstance(sub.value.value, ast.Name)
                        and sub.value.value.id in module_tables
                    ):
                        lookup_key = _resolve_ast_str(sub.value.slice, scope_env)
                        table = module_tables[sub.value.value.id]
                        if lookup_key is not None and lookup_key in table:
                            tbl_repo, tbl_split = table[lookup_key]
                            for tgt in sub.targets:
                                if isinstance(tgt, ast.Name):
                                    scope_env.setdefault(tgt.id, tbl_repo)
                                elif isinstance(tgt, (ast.Tuple, ast.List)) and tgt.elts:
                                    if isinstance(tgt.elts[0], ast.Name):
                                        scope_env.setdefault(tgt.elts[0].id, tbl_repo)
                                    if tbl_split is not None:
                                        for el in tgt.elts[1:]:
                                            if isinstance(el, ast.Name) and "split" in el.id.lower():
                                                scope_env.setdefault(el.id, tbl_split)
                elif isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Name):
                    resolved_val = _resolve_ast_str(sub.value, scope_env)
                    if resolved_val is not None:
                        scope_env.setdefault(sub.target.id, resolved_val)

        # Second pass: inspect load_dataset calls within this scope.
        for node in nodes:
            for sub in ast.walk(node):
                if not isinstance(sub, ast.Call):
                    continue
                if not _is_call_named(sub, "load_dataset"):
                    continue
                saw_load_dataset_call = True
                kw_map = {kw.arg: kw.value for kw in sub.keywords if kw.arg is not None}
                repo_node = sub.args[0] if sub.args else kw_map.get("path")
                cfg_node = sub.args[1] if len(sub.args) >= 2 else kw_map.get("name")
                split_node = kw_map.get("split")

                repo_str = _resolve_ast_str(repo_node, scope_env)
                cfg_str = _resolve_ast_str(cfg_node, scope_env)
                split_str = _resolve_ast_str(split_node, scope_env)
                if repo_str is not None:
                    _add(repo_str, cfg_str, split_str)

    # Scan each function with its own parameter defaults overlaid on module_strings.
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_env = dict(module_strings)
            pos_args = list(node.args.posonlyargs) + list(node.args.args)
            if node.args.defaults:
                offset = len(pos_args) - len(node.args.defaults)
                for arg, default_node in zip(pos_args[offset:], node.args.defaults):
                    default_str = _resolve_ast_str(default_node, module_strings)
                    if default_str is not None:
                        fn_env[arg.arg] = default_str
            for arg, default_node in zip(node.args.kwonlyargs, node.args.kw_defaults):
                default_str = _resolve_ast_str(default_node, module_strings)
                if default_str is not None:
                    fn_env[arg.arg] = default_str
            _scan_scope(node.body, fn_env)

    # Scan top-level statements as well.
    top_stmts = [
        stmt
        for stmt in tree.body
        if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    _scan_scope(top_stmts, dict(module_strings))

    # Fallback when load_dataset is called dynamically: inspect get_dataset_config_names(...)
    if saw_load_dataset_call and not discovered:
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _is_call_named(node, "get_dataset_config_names"):
                arg_node = node.args[0] if node.args else None
                repo_str = _resolve_ast_str(arg_node, module_strings)
                if repo_str is not None:
                    _add(repo_str, None, None)

    return discovered


def _detect_wordle_from_python(sources: Sequence[str], subpath: str) -> bool:
    """Safely inspect AST of Python files to detect TextArena Wordle-v0 / WordleTaskset."""
    subpath_has_wordle = "wordle" in subpath.lower()
    saw_textarena = False

    for src in sources:
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                val_lower = node.value.strip().lower()
                if val_lower == "wordle-v0" or "wordle-v0" in val_lower:
                    return True
            elif isinstance(node, ast.ClassDef):
                cls_lower = node.name.lower()
                if "wordle" in cls_lower and any(
                    tok in cls_lower for tok in ("taskset", "env", "config")
                ):
                    return True
            elif isinstance(node, ast.Name):
                name_lower = node.id.lower()
                if name_lower in ("wordletaskset", "wordleenv", "wordleconfig"):
                    return True
                if "textarena" in name_lower:
                    saw_textarena = True
            elif isinstance(node, ast.Attribute):
                attr_lower = node.attr.lower()
                if attr_lower in ("wordletaskset", "wordleenv", "wordleconfig"):
                    return True
                if "textarena" in attr_lower:
                    saw_textarena = True

    return subpath_has_wordle and saw_textarena


def _generate_wordle_tasks(revision: str, *, total_tasks: int = 50) -> list[NormalizedRowTask]:
    """Generate deterministic SHA-256 seeded Wordle-v0 train/test tasks."""
    ordered_words = sorted(
        _WORDLE_WORDS,
        key=lambda word: (
            hashlib.sha256(f"{revision}:{word}".encode("utf-8")).hexdigest(),
            word,
        ),
    )
    selected = ordered_words[: min(total_tasks, len(ordered_words))]
    test_count = max(1, len(selected) // 5)
    train_count = len(selected) - test_count

    tasks: list[NormalizedRowTask] = []
    for idx, word in enumerate(selected):
        split: Literal["train", "validation", "test"] = (
            "train" if idx < train_count else "test"
        )
        tasks.append(
            NormalizedRowTask(
                task_id=f"wordle-{idx + 1:04d}",
                split=split,
                prompt=(
                    f"Play Wordle-v0 (puzzle #{idx + 1}). Identify the hidden 5-letter "
                    "lowercase English word and submit your final answer inside "
                    "<answer>word</answer> tags."
                ),
                ground_truth=word,
                scorer_kind=ScorerKind.EXACT_MATCH,
                metadata={
                    "game": "Wordle-v0",
                    "word_length": 5,
                    "puzzle_index": idx + 1,
                },
            )
        )
    return tasks


def _format_choices_block(choices: Any) -> str:
    parsed = parse_json_value(choices)
    if isinstance(parsed, Mapping):
        texts = parsed.get("text")
        labels = parsed.get("label")
        if isinstance(texts, list) and texts:
            lines: list[str] = []
            for idx, txt in enumerate(texts):
                lbl = (
                    str(labels[idx])
                    if isinstance(labels, list) and idx < len(labels)
                    else chr(65 + idx)
                )
                lines.append(f"{lbl}) {txt}")
            return "\n".join(lines)
    return ""


class VerifiersImporter:
    """Importer for Prime Intellect Verifiers QA (`python_wheel`) and SWE (`harbor`) datasets."""

    ecosystem: ClassVar[Ecosystem] = Ecosystem.VERIFIERS

    def detect(self, probe: UpstreamProbe) -> float:
        repo_lower = probe.ref.repo.lower()
        tags_lower = {tag.strip().lower() for tag in probe.tags}
        if (
            "library:verifiers" in tags_lower
            or "verifiers" in tags_lower
            or repo_lower in KNOWN
        ):
            return 0.95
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
        active_probe = probe if probe is not None else UpstreamProbe(ref=ref)
        known_entry = KNOWN.get(ref.repo.lower(), {})

        spdx = normalize_spdx(extract_raw_license(active_probe))
        gated = bool(active_probe.gated)
        private = bool(active_probe.private)
        tier, decision = classify_tier(
            spdx,
            featured=bool(known_entry),
            gated=gated,
            private=private,
        )
        require_byo_license_ack(tier, spdx, license_ack)
        license_res = build_license_resolution(
            spdx,
            tier,
            decision,
            gated=gated,
            private=private,
        )

        probing_defaults = not bool(active_probe.split_counts)
        raw_splits: list[str]
        split_budgets: dict[str, int] = {}
        if not probing_defaults:
            raw_splits = [
                split_name
                for split_name, count in active_probe.split_counts.items()
                if count > 0
            ]
            split_budgets = allocate_split_budgets(
                active_probe.split_counts, max_tasks=MAX_IMPORT_TASKS
            )
        else:
            raw_splits = []
            if known_entry.get("env") in DEFAULTS:
                raw_splits.append(DEFAULTS[known_entry["env"]][1])
            for candidate in ("train", "validation", "test"):
                if candidate not in raw_splits:
                    raw_splits.append(candidate)

        fetched_rows: list[tuple[Literal["train", "validation", "test"], Mapping[str, Any]]] = []
        observed_cols: list[str] = list(active_probe.columns)
        seen_col_set: set[str] = set(observed_cols)
        truncated = False

        for raw_split in raw_splits:
            remaining = MAX_IMPORT_TASKS - len(fetched_rows)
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
                    except (KeyError, LookupError, FileNotFoundError):
                        pass
                    except UpstreamImportError as exc:
                        if not (
                            is_split_not_found(exc)
                            or (probing_defaults and exc.code is ImportErrorCode.UPSTREAM_GONE)
                        ):
                            raise
                continue

            norm_split = normalize_split(raw_split)
            try:
                split_loaded = 0
                for row in fetcher.read_rows(ref, raw_split, limit=split_cap + 1):
                    if not isinstance(row, Mapping):
                        continue
                    if split_loaded >= split_cap or len(fetched_rows) >= MAX_IMPORT_TASKS:
                        truncated = True
                        break
                    fetched_rows.append((norm_split, row))
                    split_loaded += 1
                    for col in row:
                        col_str = str(col)
                        if col_str not in seen_col_set:
                            seen_col_set.add(col_str)
                            observed_cols.append(col_str)
            except (KeyError, LookupError, FileNotFoundError):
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

        github_extra_notes: list[str] = []
        extra_data_sources: list[tuple[UpstreamRef, str]] = []
        if not fetched_rows and ref.source_kind is SourceKind.GITHUB:
            listed_files = list(fetcher.list_files(ref))
            bundled_rows, bundled_cols, bundled_truncated = _read_github_bundled_rows(
                ref, fetcher, listed_files
            )
            if bundled_rows:
                fetched_rows.extend(bundled_rows)
                for c in bundled_cols:
                    if c not in seen_col_set:
                        seen_col_set.add(c)
                        observed_cols.append(c)
                if bundled_truncated:
                    truncated = True
            else:
                scoped_files = _scope_github_paths(listed_files, ref.subpath)
                py_paths = sorted(
                    (
                        path
                        for path, size in scoped_files
                        if path.lower().endswith(".py")
                        and "__pycache__" not in PurePosixPath(path).parts
                        and size <= _MAX_PY_SOURCE_BYTES
                    ),
                    key=lambda p: ("test" in PurePosixPath(p).name.lower(), p),
                )[:_MAX_PY_SOURCE_FILES]
                py_sources: list[str] = []
                discovered_hf: list[tuple[str, str | None, str | None]] = []
                seen_hf: set[tuple[str, str | None, str | None]] = set()
                for py_path in py_paths:
                    try:
                        raw_py = fetcher.read_bytes(
                            ref, py_path, max_bytes=_MAX_PY_SOURCE_BYTES
                        )
                        src_text = raw_py.decode("utf-8", errors="ignore")
                    except (FileNotFoundError, KeyError, LookupError, UpstreamImportError, OSError):
                        continue
                    py_sources.append(src_text)
                    for entry in _extract_hf_datasets_from_python(src_text):
                        if entry not in seen_hf:
                            seen_hf.add(entry)
                            discovered_hf.append(entry)

                resolve_hf_hook = getattr(fetcher, "resolve_hf_dataset_ref", None)
                can_resolve_hf = callable(resolve_hf_hook) or isinstance(fetcher, HttpFetcher)
                if discovered_hf and can_resolve_hf:
                    # Never forward GitHub tokens or ALK_UPSTREAM_TOKEN to Hugging Face.
                    hf_fetcher: Fetcher = (
                        fetcher.for_hf_only()
                        if isinstance(fetcher, HttpFetcher)
                        else fetcher
                    )
                    for hf_repo, config_name, preferred_split in discovered_hf:
                        try:
                            if callable(resolve_hf_hook):
                                resolved_obj = resolve_hf_hook(hf_repo, config_name)
                                if isinstance(resolved_obj, UpstreamRef):
                                    base_hf_ref = resolved_obj
                                elif isinstance(resolved_obj, str):
                                    base_hf_ref = parse_pinned_ref(
                                        resolved_obj, ecosystem=Ecosystem.VERIFIERS
                                    )
                                else:
                                    continue
                            else:
                                assert isinstance(hf_fetcher, HttpFetcher)
                                pinned_str = resolve_floating_ref(
                                    f"hf://datasets/{hf_repo}",
                                    fetcher=hf_fetcher,
                                    environ=hf_fetcher._environ,
                                )
                                base_hf_ref = parse_pinned_ref(
                                    pinned_str, ecosystem=Ecosystem.VERIFIERS
                                )
                        except UpstreamImportError:
                            continue

                        # Probe the referenced HF dataset's own license, gated, and private flags.
                        hf_probe_fn = getattr(hf_fetcher, "probe_upstream", None)
                        try:
                            if callable(hf_probe_fn):
                                hf_probe = hf_probe_fn(base_hf_ref)
                            elif isinstance(hf_fetcher, HttpFetcher):
                                hf_probe = probe_upstream(
                                    base_hf_ref,
                                    fetcher=hf_fetcher,
                                    environ=hf_fetcher._environ,
                                )
                            else:
                                hf_probe = UpstreamProbe(ref=base_hf_ref)
                        except UpstreamImportError:
                            continue

                        if getattr(hf_probe, "gated", False) or getattr(hf_probe, "private", False):
                            raise UpstreamImportError(
                                ImportErrorCode.FETCH_DENIED,
                                f"Referenced Hugging Face dataset {base_hf_ref.repo!r} is gated or private "
                                "and cannot be pulled transitively through a GitHub Verifiers import.",
                                "Import the dataset directly with explicit BYO license acknowledgement if permitted.",
                                exit_code=2,
                            )

                        hf_spdx = normalize_spdx(extract_raw_license(hf_probe))
                        hf_tier, hf_decision = classify_tier(
                            hf_spdx,
                            featured=bool(known_entry),
                            gated=False,
                            private=False,
                        )
                        # Enforce the stricter license/tier between the GitHub repo and the HF dataset.
                        effective_tier = max(license_res.tier, hf_tier)
                        if effective_tier != license_res.tier or hf_decision is not decision:
                            require_byo_license_ack(effective_tier, hf_spdx, license_ack)
                            license_res = build_license_resolution(
                                hf_spdx if hf_tier >= license_res.tier else license_res.upstream_spdx,
                                effective_tier,
                                hf_decision if hf_tier >= license_res.tier else decision,
                                gated=False,
                                private=False,
                            )

                        candidate_refs: list[UpstreamRef] = []
                        if config_name and not base_hf_ref.subpath:
                            try:
                                candidate_refs.append(
                                    dataclasses.replace(base_hf_ref, subpath=config_name)
                                )
                            except UpstreamImportError:
                                pass
                        candidate_refs.append(base_hf_ref)

                        hf_splits: list[str] = []
                        if preferred_split:
                            hf_splits.append(preferred_split)
                        for sp in ("train", "validation", "test"):
                            if sp not in hf_splits:
                                hf_splits.append(sp)

                        for cand_ref in candidate_refs:
                            cand_rows: list[
                                tuple[Literal["train", "validation", "test"], Mapping[str, Any]]
                            ] = []
                            cand_truncated = False
                            for sp in hf_splits:
                                remaining = MAX_IMPORT_TASKS - len(cand_rows)
                                if remaining <= 0:
                                    cand_truncated = True
                                    break
                                norm_sp = normalize_split(sp)
                                try:
                                    for row in hf_fetcher.read_rows(cand_ref, sp, limit=remaining + 1):
                                        if not isinstance(row, Mapping):
                                            continue
                                        if len(cand_rows) >= MAX_IMPORT_TASKS:
                                            cand_truncated = True
                                            break
                                        cand_rows.append((norm_sp, row))
                                        for col in row:
                                            col_str = str(col)
                                            if col_str not in seen_col_set:
                                                seen_col_set.add(col_str)
                                                observed_cols.append(col_str)
                                except (KeyError, LookupError, FileNotFoundError):
                                    continue
                                except UpstreamImportError as exc:
                                    if (
                                        is_split_not_found(exc)
                                        or exc.code is ImportErrorCode.UPSTREAM_GONE
                                    ):
                                        continue
                                    raise
                            if cand_rows:
                                fetched_rows.extend(cand_rows)
                                extra_data_sources.append((cand_ref, hf_spdx))
                                if cand_truncated:
                                    truncated = True
                                github_extra_notes.append(
                                    f"Resolved upstream Hugging Face dataset {cand_ref.canonical_ref} "
                                    f"(license={hf_spdx}) via static AST inspection of {ref.canonical_ref}."
                                )
                                break
                        if fetched_rows:
                            break

                if not fetched_rows and _detect_wordle_from_python(py_sources, ref.subpath):
                    wordle_tasks = _generate_wordle_tasks(ref.revision)
                    wordle_note = (
                        f"Synthesized deterministic Wordle-v0 taskset ({len(wordle_tasks)} tasks) "
                        f"seeded from pinned revision {ref.revision[:12]}."
                    )
                    return materialize_row_package(
                        ref=ref,
                        dest=dest,
                        name_prefix="verifiers",
                        title=f"Verifiers {ref.repo.split('/', 1)[-1]} ({ref.subpath})"
                        if ref.subpath
                        else f"Verifiers {ref.repo.split('/', 1)[-1]}",
                        summary=f"Deterministic Wordle-v0 environment imported from {ref.repo}.",
                        domain=EnvDomain.REASONING,
                        modalities=(EnvModality.TEXT, EnvModality.TOOL),
                        tasks=wordle_tasks,
                        license_res=license_res,
                        certifiable=True,
                        notes=[wordle_note],
                    )

        if not fetched_rows:
            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                f"Verifiers dataset {ref.repo!r} yielded zero rows across splits {raw_splits!r}.",
                "Verify split names and upstream dataset contents.",
            )

        truncation_notes: list[str] = list(github_extra_notes)
        if truncated:
            truncation_notes.append(
                f"Upstream dataset truncated to {MAX_IMPORT_TASKS} tasks to satisfy "
                f"ALK certification limit (MAX_PACKAGE_TASKS={MAX_IMPORT_TASKS})."
            )

        swe_mode = is_swe(observed_cols) or (
            known_entry.get("kind") == "swe"
            and any(c in seen_col_set for c in ("problem_statement", "resolved_issues"))
        )
        if swe_mode:
            return _materialize_swe_harbor(
                ref=ref,
                dest=dest,
                rows_by_split=fetched_rows,
                all_cols=observed_cols,
                license_res=license_res,
                extra_notes=truncation_notes,
                fetcher=fetcher,
                extra_data_sources=extra_data_sources,
            )

        # QA / text Verifiers rows -> python_wheel
        hide_set = hide_for(observed_cols, ref.repo) | _RUBRIC_KEYS | frozenset(
            {
                "answer",
                "ground_truth",
                "expected_answer",
                "expected",
                "solution",
                "target",
                "label",
                "answerKey",
                "answer_key",
            }
        )
        tasks: list[NormalizedRowTask] = []
        all_certifiable = True
        extra_notes: list[str] = list(truncation_notes)

        for idx, (split_name, row) in enumerate(fetched_rows):
            info_raw = parse_json_value(row.get("info"))
            info_dict = info_raw if isinstance(info_raw, Mapping) else {}

            sys_prompt = (
                row["system_prompt"]
                if isinstance(row.get("system_prompt"), str) and row["system_prompt"].strip()
                else known_entry.get("system")
            )
            prompt_col: str | None = None
            raw_prompt: Any = None
            for candidate_col in ("prompt", "question", "messages", "input"):
                if row.get(candidate_col) is not None:
                    prompt_col = candidate_col
                    raw_prompt = row[candidate_col]
                    break
            if prompt_col == "messages":
                parsed_msgs = parse_json_value(raw_prompt)
                if isinstance(parsed_msgs, list):
                    # Strip trailing assistant turns so gold answers are never placed in the agent prompt.
                    trimmed = list(parsed_msgs)
                    while trimmed:
                        last_item = parse_json_value(trimmed[-1])
                        if isinstance(last_item, Mapping) and str(
                            last_item.get("role") or last_item.get("from") or ""
                        ).strip().lower() in ("assistant", "gpt", "model"):
                            trimmed.pop()
                        else:
                            break
                    raw_prompt = trimmed
            prompt_text = extract_prompt_text(raw_prompt, system_prompt=sys_prompt)
            if not prompt_text:
                if prompt_col == "messages":
                    continue
                raise UpstreamImportError(
                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                    f"Verifiers QA row {idx} in {ref.repo!r} has neither 'prompt', 'question', 'messages', nor 'input'.",
                    "Ensure rows include a non-empty prompt field.",
                )
            if "choices" in row and isinstance(parse_json_value(row["choices"]), Mapping):
                choices_block = _format_choices_block(row["choices"])
                if choices_block and choices_block not in prompt_text:
                    prompt_text = f"{prompt_text}\n\n{choices_block}"

            scorer_kind, gt, row_certifiable, note = _detect_qa_scorer(
                row,
                info_dict,
                known_entry=known_entry,
                probe_tags=active_probe.tags,
                prompt_text=prompt_text,
            )
            # C5 self-leak guard for chat-style messages rows: never emit a row whose
            # >=12-char ground-truth answer appears verbatim inside the extracted prompt.
            if (
                prompt_col == "messages"
                and isinstance(gt, str)
                and len(gt.strip()) >= 12
                and gt.strip().lower() in prompt_text.lower()
            ):
                continue
            if not row_certifiable:
                all_certifiable = False
            if note:
                extra_notes.append(note)

            excluded_prompt_cols = {"prompt", "question", "system_prompt"}
            if prompt_col is not None:
                excluded_prompt_cols.add(prompt_col)
            rest_row = {
                k: v
                for k, v in row.items()
                if k not in excluded_prompt_cols
            }
            clean_meta, withheld_vals, _ = withhold_dict(
                rest_row,
                hide=hide_set,
                keep=("instance_id", "task_id", "id", "example_id"),
                strip_blobs=True,
            )
            safe_meta = dict(clean_meta) if isinstance(clean_meta, Mapping) else {}
            task_id = _row_id(row, hide_set, fallback=f"{split_name}-{idx:04d}")

            tasks.append(
                NormalizedRowTask(
                    task_id=task_id,
                    split=split_name,
                    prompt=prompt_text,
                    ground_truth=gt,
                    scorer_kind=scorer_kind,
                    metadata=safe_meta,
                    private_extra=withheld_vals,
                )
            )

        domain = (
            EnvDomain.MATH
            if all(t.scorer_kind in (ScorerKind.GSM8K, ScorerKind.BOXED_MATH) for t in tasks)
            else EnvDomain.REASONING
        )
        return materialize_row_package(
            ref=ref,
            dest=dest,
            name_prefix="verifiers",
            title=f"Verifiers {ref.repo.split('/', 1)[-1]}",
            summary=f"Imported Verifiers environment from {ref.repo}.",
            domain=domain,
            modalities=(EnvModality.TEXT, EnvModality.TOOL),
            tasks=tasks,
            license_res=license_res,
            certifiable=all_certifiable,
            notes=extra_notes,
            extra_data_sources=extra_data_sources,
        )


register(VerifiersImporter())
