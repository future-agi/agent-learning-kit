"""Open-weight RL evaluation card builder, Wilson 95% CI, and Markdown/JSON renderer.

Schema: ``futureagi.eval-card.v1``.

Rules:
- Means and confidence intervals are computed strictly over **graded** trials.
- Ungraded trials are NEVER treated as 0.0; they are tallied by reason code in ``coverage.ungraded``.
- A card with coverage below 90% (``graded / planned < 0.90``) is marked ``incomplete``.
- Provenance always records commit, template reference, release digests, verifier id,
  and public-exposure disclosure.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

EVAL_CARD_SCHEMA_VERSION = "futureagi.eval-card.v1"
MIN_COMPLETE_COVERAGE = 0.90
_Z_95 = 1.959963984540054
_WEIGHTED_REWARD_PREFIX = "futureagi.reward.weighted"


def _is_weighted_reward_definition(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    return value.strip().startswith(_WEIGHTED_REWARD_PREFIX)


def _extract_verifier_id(mapping: Mapping[str, Any]) -> str:
    """Extract a canonical verifier_id string from an evaluation, episode, or provenance mapping."""
    direct = mapping.get("verifier_id")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    prov = mapping.get("provenance")
    if isinstance(prov, Mapping):
        ver = prov.get("verifier")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
        if isinstance(ver, Mapping):
            vid = ver.get("id")
            if isinstance(vid, str) and vid.strip():
                return vid.strip()
    ver = mapping.get("verifier")
    if isinstance(ver, str) and ver.strip():
        return ver.strip()
    if isinstance(ver, Mapping):
        vid = ver.get("id")
        if isinstance(vid, str) and vid.strip():
            return vid.strip()
    weighted = mapping.get("weighted_reward")
    if isinstance(weighted, Mapping):
        score_block = weighted.get("score")
        if isinstance(score_block, Mapping):
            vid = score_block.get("verifier_id")
            if isinstance(vid, str) and vid.strip():
                return vid.strip()
    return ""


def _extract_weighted_reward_definition(mapping: Mapping[str, Any]) -> str:
    direct = mapping.get("weighted_reward_definition")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    weighted = mapping.get("weighted_reward")
    if isinstance(weighted, Mapping):
        defn = weighted.get("definition")
        if isinstance(defn, str) and defn.strip():
            return defn.strip()
    return ""


def wilson_ci95(mean: float, n: int) -> tuple[float, float]:
    """Compute the Wilson 95% confidence interval for a bounded proportion/score ``mean`` in ``[0, 1]``."""
    if n <= 0:
        return (0.0, 0.0)
    p = max(0.0, min(1.0, float(mean)))
    nf = float(n)
    z2 = _Z_95 * _Z_95
    denom = 1.0 + z2 / nf
    center = (p + z2 / (2.0 * nf)) / denom
    margin = (_Z_95 / denom) * math.sqrt((p * (1.0 - p)) / nf + z2 / (4.0 * nf * nf))
    return (round(max(0.0, center - margin), 4), round(min(1.0, center + margin), 4))


def _ungraded_code(record: Mapping[str, Any]) -> str:
    for key in ("ungraded_reason", "reason_code", "reason", "status"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return "ungraded"


def _extract_graded_score(record: Mapping[str, Any]) -> float | None:
    """Return numeric official reward/score for a graded episode, or ``None`` if ungraded (INV-1).

    Opt-in training ``weighted_reward`` values are strictly excluded and NEVER reported as the
    official evaluation score.
    """
    if (
        record.get("usable") is False
        or record.get("measured") is False
        or record.get("graded") is False
    ):
        return None
    if _is_weighted_reward_definition(record.get("reward_definition")):
        return None
    status = str(record.get("status") or "").strip().lower()
    grading_status = str(record.get("grading_status") or "").strip().lower()
    if status in (
        "unmeasured",
        "ungraded",
        "aborted",
        "unavailable",
        "dropped",
    ):
        return None
    if (
        status
        in (
            "timeout",
            "error",
            "errored",
            "unserved",
            "infra_error",
            "cancelled",
            "canceled",
        )
        and grading_status != "graded"
    ):
        return None
    if grading_status and grading_status != "graded":
        return None

    has_numeric_key = "reward" in record or "score" in record
    for key in ("reward", "score"):
        val = record.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
            return float(val)
    if has_numeric_key:
        # Explicit reward=None / score=None / NaN is ALWAYS ungraded (never coerced to 0.0 via passed=False).
        return None

    if isinstance(record.get("passed"), bool):
        if grading_status == "graded" or record.get("graded") is True or status in ("passed", "failed"):
            return 1.0 if record["passed"] else 0.0
    return None


def summarize_episodes(
    episodes: Sequence[Mapping[str, Any]],
    *,
    model_name: str = "policy",
    planned: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Aggregate raw episode records into one ``models`` row and one ``coverage`` block."""
    graded_scores: list[float] = []
    ungraded_counts: Counter[str] = Counter()

    for ep in episodes:
        if not isinstance(ep, Mapping):
            continue
        score = _extract_graded_score(ep)
        if score is None:
            ungraded_counts[_ungraded_code(ep)] += 1
        else:
            graded_scores.append(score)

    graded_n = len(graded_scores)
    total_planned = int(planned) if planned is not None else (graded_n + sum(ungraded_counts.values()))
    if graded_n > 0:
        mean: float | None = round(sum(graded_scores) / graded_n, 4)
        lo, hi = wilson_ci95(mean, graded_n)
        ci95: list[float] | None = [lo, hi]
    else:
        mean = None
        ci95 = None
    coverage_rate = round((graded_n / total_planned), 4) if total_planned > 0 else 0.0
    complete = total_planned > 0 and coverage_rate >= MIN_COMPLETE_COVERAGE

    model_row = {
        "name": str(model_name),
        "runs": graded_n,
        "mean": mean,
        "ci95": ci95,
    }
    coverage = {
        "planned": total_planned,
        "graded": graded_n,
        "coverage_rate": coverage_rate,
        "complete": complete,
        "status": "complete" if complete else "incomplete",
        "ungraded": dict(sorted(ungraded_counts.items())),
    }
    return model_row, coverage


def build_eval_card(
    *,
    env: str,
    version: str = "1.0",
    authors: Sequence[str] = ("Future AGI",),
    framework: str = "alk",
    tasks: Mapping[str, Any] | int | None = None,
    harness: str = "",
    grading: str = "",
    baselines: Sequence[Mapping[str, Any]] = (),
    models: Sequence[Mapping[str, Any]] = (),
    links: Mapping[str, str] | None = None,
    date: str | None = None,
    evaluation: Mapping[str, Any] | None = None,
    episodes: Sequence[Mapping[str, Any]] | None = None,
    model_name: str | None = None,
    planned: int | None = None,
    alk_commit: str = "",
    platform_commit: str = "",
    template_reference: str = "",
    environment_digest: str = "",
    suite_digest: str = "",
    reward_definition: str = "",
    weighted_reward_definition: str = "",
    checkpoint_sha256: str = "",
    verifier_id: str = "",
    public_exposure: str = "held_out_private",
    seeds: Sequence[int] = (0,),
) -> dict[str, Any]:
    """Build a canonical ``futureagi.eval-card.v1`` dict from an evaluation and/or local episodes."""
    resolved_models: list[dict[str, Any]] = [
        dict(m) for m in models if isinstance(m, Mapping)
    ]
    coverage: dict[str, Any] = {
        "planned": 0,
        "graded": 0,
        "coverage_rate": 0.0,
        "complete": False,
        "status": "incomplete",
        "ungraded": {},
    }

    if episodes is not None:
        m_name = model_name or str(
            (evaluation or {}).get("checkpoint_id")
            or (evaluation or {}).get("model")
            or "policy"
        )
        m_row, coverage = summarize_episodes(
            episodes, model_name=m_name, planned=planned
        )
        resolved_models.append(m_row)
        if not verifier_id:
            ep_vids = {
                vid
                for ep in episodes
                if isinstance(ep, Mapping)
                for vid in (_extract_verifier_id(ep),)
                if vid
            }
            if len(ep_vids) == 1:
                verifier_id = next(iter(ep_vids))
        if not reward_definition:
            ep_defs = {
                str(ep.get("reward_definition") or "").strip()
                for ep in episodes
                if isinstance(ep, Mapping)
                and str(ep.get("reward_definition") or "").strip()
                and not _is_weighted_reward_definition(ep.get("reward_definition"))
            }
            if len(ep_defs) == 1:
                reward_definition = next(iter(ep_defs))
        if not weighted_reward_definition:
            ep_wdefs = {
                wdef
                for ep in episodes
                if isinstance(ep, Mapping)
                for wdef in (_extract_weighted_reward_definition(ep),)
                if wdef
            }
            if len(ep_wdefs) == 1:
                weighted_reward_definition = next(iter(ep_wdefs))
    elif isinstance(evaluation, Mapping):
        eval_planned = int(
            planned
            if planned is not None
            else (
                evaluation.get("planned")
                or evaluation.get("total_trials")
                or evaluation.get("total")
                or 0
            )
        )
        eval_graded = int(
            evaluation.get("graded")
            or evaluation.get("scored_trials")
            or evaluation.get("scored")
            or 0
        )
        raw_ungraded = evaluation.get("ungraded") or evaluation.get("ungraded_counts")
        ungraded_map: dict[str, int] = {}
        if isinstance(raw_ungraded, Mapping):
            ungraded_map = {str(k): int(v) for k, v in sorted(raw_ungraded.items()) if int(v) > 0}
        elif eval_planned > eval_graded:
            ungraded_map = {"ungraded": eval_planned - eval_graded}

        if eval_graded <= 0:
            mean = None
            ci95 = None
        else:
            if evaluation.get("mean_reward") is not None:
                mean = round(float(evaluation["mean_reward"]), 4)
            elif evaluation.get("pass_rate") is not None:
                mean = round(float(evaluation["pass_rate"]), 4)
            elif evaluation.get("passed") is not None:
                mean = round(float(evaluation["passed"]) / float(eval_graded), 4)
            else:
                mean = None
            if mean is not None:
                lo, hi = wilson_ci95(mean, eval_graded)
                ci95 = [lo, hi]
            else:
                ci95 = None

        coverage_rate = round((eval_graded / eval_planned), 4) if eval_planned > 0 else 0.0
        complete = eval_planned > 0 and coverage_rate >= MIN_COMPLETE_COVERAGE
        coverage = {
            "planned": eval_planned,
            "graded": eval_graded,
            "coverage_rate": coverage_rate,
            "complete": complete,
            "status": "complete" if complete else "incomplete",
            "ungraded": ungraded_map,
        }
        m_name = model_name or str(
            evaluation.get("checkpoint_id") or evaluation.get("model") or "policy"
        )
        resolved_models.append(
            {
                "name": m_name,
                "runs": eval_graded,
                "mean": mean,
                "ci95": ci95,
            }
        )
        if not environment_digest and evaluation.get("environment_digest"):
            environment_digest = str(evaluation["environment_digest"])
        if not suite_digest and evaluation.get("suite_digest"):
            suite_digest = str(evaluation["suite_digest"])
        if not verifier_id:
            verifier_id = _extract_verifier_id(evaluation)
        if not reward_definition:
            eval_def = str(evaluation.get("reward_definition") or "").strip()
            if eval_def and not _is_weighted_reward_definition(eval_def):
                reward_definition = eval_def
        if not weighted_reward_definition:
            weighted_reward_definition = _extract_weighted_reward_definition(evaluation)

    if isinstance(evaluation, Mapping):
        if not verifier_id:
            verifier_id = _extract_verifier_id(evaluation)
        if not weighted_reward_definition:
            weighted_reward_definition = _extract_weighted_reward_definition(evaluation)

    if _is_weighted_reward_definition(reward_definition):
        if not weighted_reward_definition:
            weighted_reward_definition = str(reward_definition).strip()
        reward_definition = ""

    provenance = {
        "alk_commit": str(alk_commit or ""),
        "platform_commit": str(platform_commit or ""),
        "template_reference": str(template_reference or ""),
        "environment_digest": str(environment_digest or ""),
        "suite_digest": str(suite_digest or ""),
        "reward_definition": str(reward_definition or ""),
        "weighted_reward_definition": str(weighted_reward_definition or ""),
        "checkpoint_sha256": str(checkpoint_sha256 or ""),
        "verifier_id": str(verifier_id or ""),
        "public_exposure": str(public_exposure or "held_out_private"),
        "seeds": [int(s) for s in seeds],
    }

    return {
        "schema_version": EVAL_CARD_SCHEMA_VERSION,
        "env": str(env),
        "version": str(version),
        "authors": [str(a) for a in authors],
        "framework": str(framework),
        "tasks": dict(tasks) if isinstance(tasks, Mapping) else tasks,
        "harness": str(harness),
        "grading": str(grading),
        "baselines": [dict(b) for b in baselines if isinstance(b, Mapping)],
        "models": resolved_models,
        "links": dict(links or {}),
        "date": date or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "provenance": provenance,
        "coverage": coverage,
    }


def render_eval_card_markdown(card: Mapping[str, Any]) -> str:
    """Render an eval card dictionary into a human-readable Markdown report."""
    cov = card.get("coverage") if isinstance(card.get("coverage"), Mapping) else {}
    prov = card.get("provenance") if isinstance(card.get("provenance"), Mapping) else {}
    status = str(cov.get("status") or "incomplete").upper()
    planned = int(cov.get("planned") or 0)
    graded = int(cov.get("graded") or 0)
    cov_pct = round(float(cov.get("coverage_rate") or 0.0) * 100.0, 2)

    lines: list[str] = [
        f"# Eval Card: {card.get('env', '')} (v{card.get('version', '1.0')})",
        "",
        f"- **Schema:** `{card.get('schema_version', EVAL_CARD_SCHEMA_VERSION)}`",
        f"- **Framework:** `{card.get('framework', 'alk')}`",
        f"- **Date:** `{card.get('date', '')}`",
        f"- **Status:** **{status}** ({graded}/{planned} graded, {cov_pct}% coverage)",
        f"- **Public Exposure:** `{prov.get('public_exposure', 'held_out_private')}`",
        "",
    ]
    if status != "COMPLETE":
        lines.extend(
            [
                "> **WARNING:** Coverage is below 90%; this evaluation card is marked **incomplete**.",
                "",
            ]
        )

    lines.extend(
        [
            "## Models",
            "",
            "| Model | Graded Runs | Mean | Wilson 95% CI |",
            "|---|---:|---:|---|",
        ]
    )
    for row in card.get("models") or ():
        if not isinstance(row, Mapping):
            continue
        mean_val = row.get("mean")
        ci = row.get("ci95")
        mean_str = f"{float(mean_val):.4f}" if isinstance(mean_val, (int, float)) else "N/A"
        if isinstance(ci, Sequence) and len(ci) >= 2 and all(isinstance(v, (int, float)) for v in ci[:2]):
            ci_str = f"[{float(ci[0]):.4f}, {float(ci[1]):.4f}]"
        else:
            ci_str = "N/A"
        lines.append(
            f"| `{row.get('name', '')}` | {int(row.get('runs') or 0)} | "
            f"{mean_str} | {ci_str} |"
        )
    lines.append("")

    ungraded = cov.get("ungraded") if isinstance(cov.get("ungraded"), Mapping) else {}
    if ungraded:
        lines.extend(["## Ungraded Breakdown", "", "| Code | Count |", "|---|---:|"])
        for code, count in sorted(ungraded.items()):
            lines.append(f"| `{code}` | {int(count)} |")
        lines.append("")

    lines.extend(["## Provenance", "", "| Field | Value |", "|---|---|"])
    for key in (
        "alk_commit",
        "platform_commit",
        "template_reference",
        "environment_digest",
        "suite_digest",
        "reward_definition",
        "weighted_reward_definition",
        "verifier_id",
        "checkpoint_sha256",
        "public_exposure",
        "seeds",
    ):
        if key == "weighted_reward_definition" and not prov.get(key):
            continue
        lines.append(f"| `{key}` | `{prov.get(key, '')}` |")
    lines.append("")
    return "\n".join(lines)


def load_episode_records(path: Path) -> list[dict[str, Any]]:
    """Read local episode records from either a JSON array/object or JSONL file."""
    text = Path(path).read_text(encoding="utf-8").strip()
    if not text:
        return []
    if text.startswith(("[", "{")):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            return [dict(r) for r in parsed if isinstance(r, Mapping)]
        if isinstance(parsed, Mapping):
            if isinstance(parsed.get("episodes"), list):
                return [dict(r) for r in parsed["episodes"] if isinstance(r, Mapping)]
            return [dict(parsed)]
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        item = json.loads(line)
        if isinstance(item, Mapping):
            rows.append(dict(item))
    return rows


def write_eval_card(
    card: Mapping[str, Any], out_path: str | Path, *, markdown: bool = False
) -> Path:
    """Write ``card`` to ``out_path`` as JSON (default) or Markdown."""
    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if markdown or dest.suffix.lower() in (".md", ".markdown"):
        dest.write_text(render_eval_card_markdown(card), encoding="utf-8")
    else:
        dest.write_text(
            json.dumps(card, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    return dest
