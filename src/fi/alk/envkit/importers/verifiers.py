"""Prime Intellect Verifiers ecosystem importer (QA -> python_wheel, SWE -> harbor)."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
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
    Ecosystem,
    Fetcher,
    ImportErrorCode,
    ImportResult,
    UpstreamImportError,
    UpstreamProbe,
    UpstreamRef,
)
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
    digest = ref.oci_digests.get(raw_img) or ref.oci_digests.get(repo_no_tag)
    if digest is not None and OCI_DIGEST_RE.fullmatch(digest):
        candidate = f"{repo_no_tag}@{digest}"
        if is_pinned_image_ref(candidate):
            return candidate, repo_no_tag, digest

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
    for key in ("answer", "ground_truth", "expected_answer", "expected", "target", "label"):
        if row.get(key) not in (None, ""):
            ground_truth = parse_json_value(row[key])
            break
    if ground_truth is None:
        for key in ("answer", "ground_truth", "expected", "target", "json_schema"):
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
        pinned_ref, img_repo, img_digest = _resolve_pinned_image(row, ref, raw_id)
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
        "",
        "[harbor]",
        'root = "tasks"',
        "",
        "[splits]",
        f"train = {split_counts['train']}",
        f"test = {split_counts['test']}",
    ]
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

        if not fetched_rows:
            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                f"Verifiers dataset {ref.repo!r} yielded zero rows across splits {raw_splits!r}.",
                "Verify split names and upstream dataset contents.",
            )

        truncation_notes: list[str] = []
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
            )

        # QA / text Verifiers rows -> python_wheel
        hide_set = hide_for(observed_cols, ref.repo) | _RUBRIC_KEYS | frozenset(
            {"answer", "ground_truth", "expected_answer", "expected", "solution", "target", "label"}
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
            raw_prompt = row.get("prompt") if row.get("prompt") is not None else row.get("question")
            prompt_text = extract_prompt_text(raw_prompt, system_prompt=sys_prompt)
            if not prompt_text:
                raise UpstreamImportError(
                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                    f"Verifiers QA row {idx} in {ref.repo!r} has neither 'prompt' nor 'question'.",
                    "Ensure rows include a non-empty 'prompt' or 'question' field.",
                )

            scorer_kind, gt, row_certifiable, note = _detect_qa_scorer(
                row,
                info_dict,
                known_entry=known_entry,
                probe_tags=active_probe.tags,
                prompt_text=prompt_text,
            )
            if not row_certifiable:
                all_certifiable = False
            if note:
                extra_notes.append(note)

            rest_row = {
                k: v
                for k, v in row.items()
                if k not in ("prompt", "question", "system_prompt")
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
        )


register(VerifiersImporter())
