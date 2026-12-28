"""SkyRL and verl RL row dataset importer (rows -> python_wheel)."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, ClassVar, Final, Literal

from fi.alk.envkit.manifest import EnvDomain, EnvModality

from . import register
from ._rows import (
    BLOB_RE,
    MAX_IMPORT_TASKS,
    NormalizedRowTask,
    ScorerKind,
    allocate_split_budgets,
    build_license_resolution,
    extract_prompt_text,
    extract_raw_license,
    is_gzip_blob,
    is_split_not_found,
    materialize_row_package,
    normalize_split,
    parse_json_value,
    withhold_dict,
)
from .contracts import (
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
    "BLOB",
    "HIDE",
    "MAX_IMPORT_TASKS",
    "SCORERS",
    "SKYRL_ENVS",
    "SkyRlVerlImporter",
    "is_skyrl",
    "match",
    "scorer",
]

# Ported from hf-rl-explorer/app/envs/verl_rows.py:
# verl.utils.reward_score.default_compute_score: data_source -> (scorer module, description)
SCORERS: Final[list[tuple[Callable[[str], bool], str, str]]] = [
    (
        lambda d: d == "openai/gsm8k",
        "gsm8k",
        "the number after `####` in the reply, exactly",
    ),
    (
        lambda d: d
        in (
            "lighteval/MATH",
            "DigitalLearningGmbH/MATH-lighteval",
            "HuggingFaceH4/MATH-500",
        ),
        "math_reward",
        "the last `\\boxed{}` answer, normalized and compared",
    ),
    (
        lambda d: d in ("math_dapo", "math", "math_dapo_reasoning")
        or d.startswith("aime"),
        "math_dapo",
        "the final answer (Minerva-style `Answer:`, else `\\boxed{}`), normalized: +1 right, -1 wrong",
    ),
    (
        lambda d: d
        in (
            "numina_aops_forum",
            "numina_synthetic_math",
            "numina_amc_aime",
            "numina_synthetic_amc",
            "numina_cn_k12",
            "numina_olympiads",
        ),
        "prime_math",
        "math equivalence of the final answer (PRIME's grader)",
    ),
    (
        lambda d: d in ("codecontests", "apps", "codeforces", "taco"),
        "sandbox_fusion / prime_code",
        "runs the reply's code against the test cases in the ground truth (in Sandbox Fusion when its URL is set)",
    ),
    (
        lambda d: d == "hiyouga/geometry3k",
        "geo3k",
        "the `\\boxed{}` answer, plus a small format score",
    ),
    (
        lambda d: d.startswith("searchR1_"),
        "search_r1_like_qa_em",
        "exact match of the `<answer>` with any target",
    ),
]

SKYRL_ENVS: Final[dict[str, str]] = {
    "gsm8k": "the number after `####`, exactly",
    "gsm8k_multi_turn": "GSM8K over several turns",
    "aime": "the final math answer",
    "text2sql": "runs the reply's SQL on the task's database and compares the result",
    "search": "exact match of the answer, with a search tool",
    "lcb": "runs the reply's code against LiveCodeBench tests",
    "searchcode": "code with a search tool",
}

HIDE: Final[frozenset[str]] = frozenset(
    {
        "sql",
        "output_seq",
        "gold_sql",
        "extra_info.sql",
        "extra_info.gold_sql",
        "extra_info.output_seq",
    }
)

BLOB: Final[re.Pattern[str]] = BLOB_RE

_VERL_SCORER_MAP: Final[dict[str, tuple[ScorerKind, bool]]] = {
    "gsm8k": (ScorerKind.GSM8K, True),
    "math_reward": (ScorerKind.BOXED_MATH, True),
    "math_dapo": (ScorerKind.BOXED_MATH, True),
    "prime_math": (ScorerKind.BOXED_MATH, True),
    "geo3k": (ScorerKind.BOXED_MATH, True),
    "search_r1_like_qa_em": (ScorerKind.EXACT_MATCH, True),
    "sandbox_fusion / prime_code": (ScorerKind.EXTERNAL_CODE_EXEC, False),
}

_SKYRL_ENV_MAP: Final[dict[str, tuple[ScorerKind, bool]]] = {
    "gsm8k": (ScorerKind.GSM8K, True),
    "gsm8k_multi_turn": (ScorerKind.GSM8K, True),
    "aime": (ScorerKind.BOXED_MATH, True),
    "search": (ScorerKind.EXACT_MATCH, True),
    "text2sql": (ScorerKind.EXTERNAL_CODE_EXEC, False),
    "lcb": (ScorerKind.EXTERNAL_CODE_EXEC, False),
    "searchcode": (ScorerKind.EXTERNAL_CODE_EXEC, False),
}

_WITHHELD_TOP_COLS: Final[frozenset[str]] = (
    HIDE
    | frozenset(
        {
            "reward_model",
            "reward_spec",
            "extra_info",
            "answer",
            "ground_truth",
            "solution",
            "tests",
            "test_cases",
            "private_test_cases",
            "public_test_cases",
        }
    )
)


def scorer(data_source: str) -> tuple[str, str] | None:
    """Resolve a verl ``data_source`` to ``(scorer_name, description)`` or ``None``."""
    d = str(data_source or "")
    return next(((name, what) for pred, name, what in SCORERS if pred(d)), None)


def is_skyrl(cols: Sequence[str], tags: Sequence[str] = ()) -> bool:
    """Return True if columns or tags indicate SkyRL format."""
    col_set = {str(c).lower() for c in cols}
    if "env_class" in col_set or "reward_spec" in col_set:
        return True
    for tag in tags:
        low = str(tag).strip().lower()
        if low in ("skyrl", "library:skyrl") or low.startswith("env_class:"):
            return True
    return False


def match(probe: UpstreamProbe) -> float:
    """Score how confidently ``probe`` matches the SkyRL / verl row format."""
    cols = {str(c).lower() for c in probe.columns}
    if "prompt" in cols and any(
        key in cols for key in ("reward_model", "reward_spec", "env_class")
    ):
        return 0.95

    tags = {str(t).strip().lower() for t in probe.tags}
    has_env_class_tag = any(
        t.startswith("env_class:") and t.split(":", 1)[1].strip() in SKYRL_ENVS
        for t in tags
    ) or any(t.startswith("env_class:") for t in tags)
    has_framework_tag = bool(
        tags & {"skyrl", "library:skyrl", "verl", "library:verl"}
    )
    if (has_env_class_tag or has_framework_tag) and (not cols or "prompt" in cols):
        return 0.95
    return 0.0


def _contains_blob(value: Any, *, depth: int = 0) -> bool:
    if depth > 6:
        return False
    decoded = parse_json_value(value)
    if is_gzip_blob(decoded):
        return True
    if isinstance(decoded, Mapping):
        return any(_contains_blob(v, depth=depth + 1) for v in decoded.values())
    if isinstance(decoded, list):
        return any(_contains_blob(v, depth=depth + 1) for v in decoded[:500])
    return False


def _tag_env_class(tags: Sequence[str]) -> str | None:
    for tag in tags:
        low = str(tag).strip().lower()
        if low.startswith("env_class:"):
            val = tag.split(":", 1)[1].strip()
            if val:
                return val
    return None


def _extract_ground_truth(
    row: Mapping[str, Any],
    *,
    skyrl: bool,
) -> tuple[Any, dict[str, Any]]:
    """Extract ground truth from ``reward_spec`` / ``reward_model`` and return withheld payload."""
    withheld_reward: dict[str, Any] = {}
    rm = parse_json_value(row.get("reward_model"))
    rs = parse_json_value(row.get("reward_spec"))
    extra = parse_json_value(row.get("extra_info"))

    if rm is not None:
        withheld_reward["reward_model"] = rm
    if rs is not None:
        withheld_reward["reward_spec"] = rs
    if extra is not None:
        withheld_reward["extra_info"] = extra

    primary = rs if (skyrl and isinstance(rs, Mapping)) else rm
    secondary = rm if primary is rs else rs

    gt: Any = None
    for container in (primary, secondary):
        if isinstance(container, Mapping) and "ground_truth" in container:
            gt = parse_json_value(container["ground_truth"])
            break

    if gt is None and isinstance(extra, Mapping):
        for key in ("ground_truth", "answer", "solution", "gold_sql", "sql"):
            if key in extra and extra[key] not in (None, ""):
                gt = parse_json_value(extra[key])
                break

    if gt is None:
        for key in ("ground_truth", "answer", "gold_sql", "sql"):
            if key in row and row[key] not in (None, ""):
                gt = parse_json_value(row[key])
                break

    return gt, withheld_reward


def _route_row_scorer(
    *,
    data_source: str,
    env_class: str,
    has_blob: bool,
    ground_truth: Any,
) -> tuple[ScorerKind, bool, str | None]:
    """Dispatch verifier scorer kind and certifiability for one SkyRL/verl row."""
    if has_blob:
        return (
            ScorerKind.EXTERNAL_CODE_EXEC,
            False,
            "Hidden gzip+base64 code-exec test blob detected; external sandboxed runner required (not certifiable).",
        )

    if env_class:
        mapped_env = _SKYRL_ENV_MAP.get(env_class)
        if mapped_env is not None:
            kind, cert = mapped_env
            note = (
                f"SkyRL environment {env_class!r} requires an external sandboxed runner (not certifiable)."
                if not cert
                else None
            )
            return kind, cert, note

    verl_match = scorer(data_source)
    if verl_match is not None:
        scorer_name, _desc = verl_match
        kind, cert = _VERL_SCORER_MAP[scorer_name]
        note = (
            f"verl scorer {scorer_name!r} for data_source {data_source!r} requires an external sandboxed runner (not certifiable)."
            if not cert
            else None
        )
        return kind, cert, note

    if ground_truth is None:
        return (
            ScorerKind.UNVERIFIED_RUBRIC,
            False,
            f"No ground_truth or built-in scorer matched data_source={data_source!r}, env_class={env_class!r}.",
        )

    return (
        ScorerKind.UNVERIFIED_RUBRIC,
        False,
        f"Unrecognized data_source={data_source!r} / env_class={env_class!r} requires a custom reward function (not certifiable).",
    )


def _row_task_id(row: Mapping[str, Any], fallback: str) -> str:
    for key in ("id", "uid", "instance_id", "task_id"):
        val = row.get(key)
        if isinstance(val, (str, int)) and not isinstance(val, bool) and str(val).strip():
            return str(val).strip()
    extra = parse_json_value(row.get("extra_info"))
    if isinstance(extra, Mapping):
        idx = extra.get("index")
        if isinstance(idx, (str, int)) and not isinstance(idx, bool) and str(idx).strip():
            split_hint = str(extra.get("split") or "").strip()
            return f"{split_hint}-{idx}" if split_hint else str(idx)
    return fallback


class SkyRlVerlImporter:
    """Importer for SkyRL and verl RL datasets into ``kind = "python_wheel"`` packages."""

    ecosystem: ClassVar[Ecosystem] = Ecosystem.SKYRL_VERL

    def detect(self, probe: UpstreamProbe) -> float:
        return match(probe)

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
        spdx = normalize_spdx(extract_raw_license(active_probe))
        gated = bool(active_probe.gated)
        private = bool(active_probe.private)
        tier, decision = classify_tier(
            spdx,
            featured=False,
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
        if not probing_defaults:
            raw_splits = [
                s for s, count in active_probe.split_counts.items() if count > 0
            ]
            split_budgets = allocate_split_budgets(
                active_probe.split_counts, max_tasks=MAX_IMPORT_TASKS
            )
        else:
            raw_splits = ["train", "validation", "test"]
            split_budgets = {}

        fetched_rows: list[tuple[Literal["train", "validation", "test"], Mapping[str, Any]]] = []
        observed_cols: list[str] = list(active_probe.columns)
        seen_cols: set[str] = set(observed_cols)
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
                        if col_str not in seen_cols:
                            seen_cols.add(col_str)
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
                f"SkyRL/verl dataset {ref.repo!r} yielded zero rows across splits {raw_splits!r}.",
                "Verify split names and upstream dataset contents.",
            )

        dataset_is_skyrl = is_skyrl(observed_cols, active_probe.tags)
        fallback_env_class = _tag_env_class(active_probe.tags) or ""

        tasks: list[NormalizedRowTask] = []
        all_certifiable = True
        extra_notes: list[str] = []
        if truncated:
            extra_notes.append(
                f"Upstream dataset truncated to {MAX_IMPORT_TASKS} tasks to satisfy "
                f"ALK certification limit (MAX_PACKAGE_TASKS={MAX_IMPORT_TASKS})."
            )

        for idx, (split_name, row) in enumerate(fetched_rows):
            raw_prompt = row.get("prompt") if row.get("prompt") is not None else row.get("raw_prompt")
            prompt_text = extract_prompt_text(raw_prompt)
            if not prompt_text:
                raise UpstreamImportError(
                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                    f"SkyRL/verl row {idx} in {ref.repo!r} has an empty 'prompt'.",
                    "Ensure every row provides a non-empty 'prompt' field.",
                )

            row_skyrl = dataset_is_skyrl or is_skyrl(list(row.keys()), active_probe.tags)
            gt, withheld_reward = _extract_ground_truth(row, skyrl=row_skyrl)
            data_source = str(row.get("data_source") or "").strip()
            env_class = str(row.get("env_class") or fallback_env_class).strip()
            row_has_blob = _contains_blob(row)

            scorer_kind, row_certifiable, note = _route_row_scorer(
                data_source=data_source,
                env_class=env_class,
                has_blob=row_has_blob,
                ground_truth=gt,
            )
            if not row_certifiable:
                all_certifiable = False
            if note:
                extra_notes.append(note)

            # Strip ALL reward/extra_info/HIDE/ANSWER/BLOB fields strictly out of public metadata.
            rest_row = {
                k: v
                for k, v in row.items()
                if k not in ("prompt", "raw_prompt", "reward_model", "reward_spec", "extra_info")
            }
            clean_meta, withheld_other, _ = withhold_dict(
                rest_row,
                hide=_WITHHELD_TOP_COLS,
                keep=("id", "uid", "instance_id", "task_id"),
                strip_blobs=True,
            )
            safe_meta = dict(clean_meta) if isinstance(clean_meta, Mapping) else {}
            safe_meta["framework"] = "skyrl" if row_skyrl else "verl"
            if data_source:
                safe_meta["data_source"] = data_source
            if env_class:
                safe_meta["env_class"] = env_class

            private_extra: dict[str, Any] = {
                **withheld_reward,
                **withheld_other,
            }
            task_id = _row_task_id(row, fallback=f"{split_name}-{idx:04d}")

            tasks.append(
                NormalizedRowTask(
                    task_id=task_id,
                    split=split_name,
                    prompt=prompt_text,
                    ground_truth=gt,
                    scorer_kind=scorer_kind,
                    metadata=safe_meta,
                    private_extra=private_extra,
                )
            )

        scorer_kinds = {t.scorer_kind for t in tasks}
        if scorer_kinds <= {ScorerKind.GSM8K, ScorerKind.BOXED_MATH}:
            domain = EnvDomain.MATH
        elif ScorerKind.EXTERNAL_CODE_EXEC in scorer_kinds:
            domain = EnvDomain.CODING
        else:
            domain = EnvDomain.REASONING

        fw_label = "SkyRL" if dataset_is_skyrl else "verl"
        return materialize_row_package(
            ref=ref,
            dest=dest,
            name_prefix="skyrl-verl",
            title=f"{fw_label} {ref.repo.split('/', 1)[-1]}",
            summary=f"Imported {fw_label} RL row environment from {ref.repo}.",
            domain=domain,
            modalities=(EnvModality.TEXT, EnvModality.TOOL),
            tasks=tasks,
            license_res=license_res,
            certifiable=all_certifiable,
            notes=extra_notes,
        )


register(SkyRlVerlImporter())
