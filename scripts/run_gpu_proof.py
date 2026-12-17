#!/usr/bin/env python3
"""Spot-resumable, single-L4 (24 GB VRAM) GPU Proof Runner for ALK flagship RL proofs.

Supports two flagship proofs:
  1. ``retro_env``  — ``Qwen/Qwen2.5-3B-Instruct`` (4-bit NF4 QLoRA):
     - Loads sealed RetroEnv release (``RetroSynthesisRunner.from_sealed_release``)
     - Runs blind held-out baseline eval (pass rate + mean reward + Wilson 95% CI)
     - Runs SFT warm-start (``trl.SFTTrainer`` via ``fi.alk.trainer_adapters.trl_sft``)
     - Runs GRPO RL (``trl.GRPOTrainer``) with live RetroEnv route grading
     - Runs blind held-out final eval on the EXACT same held-out tasks
     - Emits LoRA adapter, ``training_curve.json``, and official ALK ``eval_card.json``
  2. ``fleurs_kn``  — ``google/gemma-4-E2B-it`` (4-bit NF4 QLoRA) on FLEURS Kannada (``kn_in``):
     - Runs live ALK Guard G5 (``verify_media_affects_logprobs``) BEFORE training
     - Runs blind held-out baseline eval on ``kn_in`` test split with exact ALK CER reward
       (``0.8 * max(0, 1 - cer) + 0.2 * exact``, ``error_unit="cer"``)
     - Runs GRPO RL on ``kn_in`` train split with ``MediaForward`` audio injection
     - Runs blind held-out final eval on the EXACT same ``kn_in`` test split
     - Emits LoRA adapter, ``g5_media_guard_proof.json``, ``training_curve.json``, and ``eval_card.json``

Pass ``--dry-run`` on CPU to exercise the full orchestration, strict held-out split checks,
G5 guard proof emission, curve serialization, and ``futureagi.eval-card.v1`` generation
offline with zero network calls before launching a Spot L4 GPU VM.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from fi.alk.bench.runners.retro import RetroSynthesisRunner  # noqa: E402
from fi.alk.harness.corpora.verdict import (  # noqa: E402
    PredictionRecord,
    asr_verifier,
)
from fi.alk.harness.eval_card import (  # noqa: E402
    EVAL_CARD_SCHEMA_VERSION,
    build_eval_card,
    summarize_episodes,
    wilson_ci95,
    write_eval_card,
)
from fi.alk.trainer_adapters.media_rows import (  # noqa: E402
    MediaForward,
    RowMedia,
    placeholder_token_ids,
    render,
    verify_media_affects_logprobs,
    verify_media_sensitivity,
)
from fi.alk.trainer_adapters.trl_sft import (  # noqa: E402
    DEFAULT_LORA_TARGET_MODULES,
    SFTDataset,
    _filter_kwargs_for_callable,
    build_quantization_config,
    find_latest_checkpoint,
    run_sft_training,
)

DEFAULT_MODELS: dict[str, str] = {
    "retro_env": "Qwen/Qwen2.5-3B-Instruct",
    "fleurs_kn": "google/gemma-4-E2B-it",
}

DEFAULT_MAX_COMPLETION_LENGTH: dict[str, int] = {
    "retro_env": 384,
    "fleurs_kn": 128,
}

RETRO_SYSTEM_PROMPT = (
    "You are an expert organic retrosynthesis planner. Given a target molecule SMILES and "
    "synthesis constraints, output ONLY a valid JSON object matching "
    '{"tool": "emit_routes", "arguments": {"routes": [{"steps": [{"product": "...", '
    '"reactants": ["...", "..."]}]}]}} with commercially available starting materials.'
)

FLEURS_KN_PROMPT = (
    "Transcribe the spoken Kannada audio accurately in Kannada script. "
    "Output only the transcription with no extra commentary."
)

# Deterministic offline Kannada fixtures for --dry-run (zero network calls).
_DRY_RUN_KANNADA_TRAIN: tuple[dict[str, Any], ...] = (
    {"task_id": "kn_train_001", "transcription": "ನಮಸ್ಕಾರ ಕರ್ನಾಟಕ", "seed": 11},
    {"task_id": "kn_train_002", "transcription": "ಬೆಂಗಳೂರು ಭಾರತದ ತಂತ್ರಜ್ಞಾನ ನಗರ", "seed": 12},
    {"task_id": "kn_train_003", "transcription": "ಇಂದು ಹವಾಮಾನ ತುಂಬಾ ಚೆನ್ನಾಗಿದೆ", "seed": 13},
    {"task_id": "kn_train_004", "transcription": "ಕನ್ನಡ ಭಾಷೆ ಅತ್ಯಂತ ಶ್ರೀಮಂತವಾಗಿದೆ", "seed": 14},
)

_DRY_RUN_KANNADA_TEST: tuple[dict[str, Any], ...] = (
    {"task_id": "kn_test_001", "transcription": "ಶುಭೋದಯ ಎಲ್ಲರಿಗೂ", "seed": 101},
    {"task_id": "kn_test_002", "transcription": "ಪುಸ್ತಕ ಓದುವುದು ಒಳ್ಳೆಯ ಅಭ್ಯಾಸ", "seed": 102},
    {"task_id": "kn_test_003", "transcription": "ಮಳೆಗಾಲದಲ್ಲಿ ಹಸಿರು ಸುಂದರವಾಗಿರುತ್ತದೆ", "seed": 103},
    {"task_id": "kn_test_004", "transcription": "ವಿಜ್ಞಾನ ಮತ್ತು ತಂತ್ರಜ್ಞಾನ ಪ್ರಗತಿ", "seed": 104},
)


@dataclass
class WallClockBudget:
    """Strict wall-clock budget guard preventing runaway GPU spend."""

    max_wall_minutes: float
    start_monotonic: float

    @classmethod
    def start(cls, max_wall_minutes: float) -> WallClockBudget:
        return cls(
            max_wall_minutes=max(0.1, float(max_wall_minutes)),
            start_monotonic=time.monotonic(),
        )

    @property
    def elapsed_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.start_monotonic)

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, self.max_wall_minutes * 60.0 - self.elapsed_seconds)

    @property
    def expired(self) -> bool:
        return self.elapsed_seconds >= self.max_wall_minutes * 60.0


def _git_head_commit(*, explicit: str = "") -> str:
    candidate = (explicit or os.environ.get("ALK_GIT_COMMIT") or "").strip()
    if candidate:
        return candidate
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


def _resolve_card_provenance(
    args: argparse.Namespace,
    *,
    bundle_id: str,
    fallback_env_digest: str = "",
    fallback_suite_digest: str = "",
) -> dict[str, str]:
    """Resolve and validate Eval Card provenance fields.

    For real (non-dry-run) proofs, fail closed when ``alk_commit``,
    ``environment_digest``, or ``suite_digest`` cannot be established so no
    unprovenanced Eval Card can ever be emitted silently.
    """
    alk_commit = _git_head_commit(explicit=getattr(args, "alk_commit", "") or "")
    platform_commit = (
        getattr(args, "platform_commit", "") or os.environ.get("PLATFORM_GIT_COMMIT") or ""
    ).strip()
    template_reference = (
        getattr(args, "template_reference", "")
        or os.environ.get("ALK_TEMPLATE_REFERENCE")
        or ""
    ).strip()
    env_digest = (
        getattr(args, "environment_digest", "")
        or os.environ.get("ALK_ENVIRONMENT_DIGEST")
        or fallback_env_digest
        or ""
    ).strip()
    suite_digest = (
        getattr(args, "suite_digest", "")
        or os.environ.get("ALK_SUITE_DIGEST")
        or fallback_suite_digest
        or ""
    ).strip()

    manifest_path = getattr(args, "catalog_manifest", None)
    if manifest_path:
        raw = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        for entry in raw.get("bundles", []):
            if (entry.get("name") or entry.get("bundle_id")) == bundle_id:
                env_digest = env_digest or str(entry.get("environment_digest") or "").strip()
                suite_digest = suite_digest or str(entry.get("suite_digest") or "").strip()
                break

    if not getattr(args, "dry_run", False):
        missing = [
            name
            for name, value in (
                ("alk_commit", alk_commit),
                ("environment_digest", env_digest),
                ("suite_digest", suite_digest),
            )
            if not value
        ]
        if missing:
            raise ValueError(
                f"Non-dry-run GPU proof refuses to emit an unprovenanced eval card; "
                f"missing required provenance fields: {', '.join(missing)}. "
                f"Pass --alk-commit / --catalog-manifest (or --environment-digest / --suite-digest)."
            )

    return {
        "alk_commit": alk_commit,
        "platform_commit": platform_commit,
        "template_reference": template_reference,
        "environment_digest": env_digest,
        "suite_digest": suite_digest,
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def _adapter_checkpoint_sha256(adapter_dir: Path) -> str:
    """Compute a deterministic SHA-256 across saved LoRA adapter artifacts."""
    h = hashlib.sha256()
    found = False
    for name in ("adapter_config.json", "adapter_model.safetensors", "adapter_model.bin"):
        candidate = adapter_dir / name
        if candidate.is_file():
            found = True
            h.update(name.encode("utf-8") + b"\n")
            with candidate.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    h.update(chunk)
    return ("sha256:" + h.hexdigest()) if found else ""


def assert_disjoint_splits(
    train_ids: Sequence[str], heldout_ids: Sequence[str], *, label: str
) -> None:
    """Fail closed if train and held-out splits share any task ID or if held-out is empty."""
    train_set = {str(x) for x in train_ids}
    heldout_set = {str(x) for x in heldout_ids}
    if not heldout_set:
        raise RuntimeError(f"{label}: held-out evaluation split is empty")
    overlap = sorted(train_set & heldout_set)
    if overlap:
        raise RuntimeError(
            f"{label}: train/held-out split contamination detected ({len(overlap)} shared IDs, "
            f"e.g. {overlap[:5]})"
        )


def _append_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(dict(record), ensure_ascii=False, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            rows.append(parsed)
    return rows


def _load_run_state(out_dir: Path) -> dict[str, Any]:
    path = out_dir / "run_state.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def _save_run_state(out_dir: Path, state: Mapping[str, Any]) -> None:
    path = out_dir / "run_state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(dict(state), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _write_training_curve_json(
    *,
    out_dir: Path,
    proof: str,
    model: str,
    curve_jsonl: Path,
    resumed: bool,
    wall_time_sec: float,
) -> Path:
    steps = _read_jsonl(curve_jsonl)
    dest = out_dir / "training_curve.json"
    payload = {
        "schema_version": "futureagi.training-curve.v1",
        "proof": proof,
        "model": model,
        "resumed": bool(resumed),
        "wall_time_sec": round(float(wall_time_sec), 3),
        "total_logged_steps": len(steps),
        "steps": steps,
    }
    dest.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return dest


def _paired_comparison(
    baseline_episodes: Sequence[Mapping[str, Any]],
    final_episodes: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compute paired held-out delta statistics over matched task_ids."""
    base_by_id = {
        str(ep["task_id"]): ep
        for ep in baseline_episodes
        if isinstance(ep, Mapping) and ep.get("task_id") is not None
    }
    final_by_id = {
        str(ep["task_id"]): ep
        for ep in final_episodes
        if isinstance(ep, Mapping) and ep.get("task_id") is not None
    }
    common_ids = sorted(set(base_by_id) & set(final_by_id))

    base_rewards: list[float] = []
    final_rewards: list[float] = []
    base_passes: list[int] = []
    final_passes: list[int] = []
    improved = 0
    regressed = 0
    tied = 0

    for tid in common_ids:
        b = base_by_id[tid]
        f = final_by_id[tid]
        b_rew = b.get("reward")
        f_rew = f.get("reward")
        if b_rew is None or f_rew is None:
            continue
        br = float(b_rew)
        fr = float(f_rew)
        if not (math.isfinite(br) and math.isfinite(fr)):
            continue
        base_rewards.append(br)
        final_rewards.append(fr)
        base_passes.append(1 if b.get("passed") else 0)
        final_passes.append(1 if f.get("passed") else 0)
        if fr > br + 1e-6:
            improved += 1
        elif br > fr + 1e-6:
            regressed += 1
        else:
            tied += 1

    n = len(base_rewards)
    base_mean = round(sum(base_rewards) / n, 4) if n else 0.0
    final_mean = round(sum(final_rewards) / n, 4) if n else 0.0
    base_pass_rate = round(sum(base_passes) / n, 4) if n else 0.0
    final_pass_rate = round(sum(final_passes) / n, 4) if n else 0.0

    return {
        "paired_n": n,
        "baseline_mean_reward": base_mean,
        "baseline_reward_ci95": list(wilson_ci95(base_mean, n)),
        "final_mean_reward": final_mean,
        "final_reward_ci95": list(wilson_ci95(final_mean, n)),
        "mean_reward_delta": round(final_mean - base_mean, 4),
        "baseline_pass_rate": base_pass_rate,
        "baseline_pass_rate_ci95": list(wilson_ci95(base_pass_rate, n)),
        "final_pass_rate": final_pass_rate,
        "final_pass_rate_ci95": list(wilson_ci95(final_pass_rate, n)),
        "pass_rate_delta": round(final_pass_rate - base_pass_rate, 4),
        "improved_tasks": improved,
        "regressed_tasks": regressed,
        "tied_tasks": tied,
    }


def _make_spot_trainer_callback(
    *,
    phase: str,
    curve_jsonl: Path,
    budget: WallClockBudget,
    clear_cache_every: int = 5,
) -> Any:
    """Create a TRL/Transformers callback that logs curve JSONL, clears CUDA cache, and enforces budget."""
    from transformers import TrainerCallback  # type: ignore[import-not-found]

    class _SpotBudgetAndCurveCallback(TrainerCallback):
        def on_log(self, args: Any, state: Any, control: Any, logs: Any = None, **kwargs: Any) -> None:
            _ = args, control, kwargs
            if not isinstance(logs, Mapping):
                return
            entry: dict[str, Any] = {
                "phase": phase,
                "step": int(getattr(state, "global_step", 0)),
                "wall_time_sec": round(budget.elapsed_seconds, 3),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            for src_key, dst_key in (
                ("loss", "loss"),
                ("train_loss", "loss"),
                ("reward", "reward"),
                ("rewards/mean", "reward"),
                ("reward_std", "reward_std"),
                ("kl", "kl"),
                ("grad_norm", "grad_norm"),
                ("learning_rate", "learning_rate"),
                ("epoch", "epoch"),
            ):
                if src_key in logs and logs[src_key] is not None and dst_key not in entry:
                    try:
                        val = float(logs[src_key])
                        if math.isfinite(val):
                            entry[dst_key] = val
                    except (TypeError, ValueError):
                        pass
            _append_jsonl(curve_jsonl, entry)

        def on_step_end(self, args: Any, state: Any, control: Any, **kwargs: Any) -> Any:
            _ = args, kwargs
            step = int(getattr(state, "global_step", 0))
            if clear_cache_every > 0 and step > 0 and step % clear_cache_every == 0:
                gc.collect()
                try:
                    import torch  # type: ignore[import-not-found]

                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                except Exception:  # noqa: BLE001
                    pass
            if budget.expired:
                control.should_save = True
                control.should_training_stop = True
            return control

    return _SpotBudgetAndCurveCallback()


# --- Proof 1: RetroEnv Helpers -------------------------------------------------------


_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", re.DOTALL)


def extract_retro_routes_from_text(text: str) -> list[dict[str, Any]]:
    """Parse ``emit_routes`` JSON (or raw route object/list) from a model completion."""
    raw = str(text or "").strip()
    if not raw:
        return []
    candidates: list[str] = [m.group(1).strip() for m in _JSON_FENCE_RE.finditer(raw)]
    candidates.append(raw)
    # Also scan balanced top-level JSON objects inside prose completions.
    brace_start = raw.find("{")
    brace_end = raw.rfind("}")
    if brace_start != -1 and brace_end > brace_start:
        candidates.append(raw[brace_start : brace_end + 1])

    for cand in candidates:
        try:
            parsed = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            if isinstance(parsed.get("arguments"), dict) and isinstance(
                parsed["arguments"].get("routes"), list
            ):
                return [dict(r) for r in parsed["arguments"]["routes"] if isinstance(r, Mapping)]
            if isinstance(parsed.get("routes"), list):
                return [dict(r) for r in parsed["routes"] if isinstance(r, Mapping)]
            if isinstance(parsed.get("steps"), list):
                return [parsed]
        elif isinstance(parsed, list):
            if all(isinstance(r, Mapping) for r in parsed):
                if parsed and "steps" in parsed[0]:
                    return [dict(r) for r in parsed]
                if parsed and "product" in parsed[0]:
                    return [{"steps": [dict(r) for r in parsed]}]
    return []


def _format_retro_user_prompt(reset_obs: Mapping[str, Any]) -> str:
    prompt = str(reset_obs.get("prompt") or "").strip()
    target = str(reset_obs.get("target_smiles") or "").strip()
    constraints = reset_obs.get("constraints") or {}
    if prompt:
        return prompt
    return (
        f"Plan a valid retrosynthesis route for target molecule SMILES: {target}\n"
        f"Constraints: {json.dumps(constraints, sort_keys=True)}\n"
        "Respond with the emit_routes JSON payload."
    )


def _load_retro_runner(args: argparse.Namespace) -> tuple[RetroSynthesisRunner, str, str]:
    """Load sealed RetroEnv bundle when provided, or fall back to bundled RetroSynthesisRunner."""
    require_rdkit = not bool(args.dry_run)
    env_digest = ""
    suite_digest = ""
    if args.env_archive:
        env_path = Path(args.env_archive)
        suite_path = Path(args.suite_archive) if args.suite_archive else None
        if env_path.is_file():
            env_digest = _sha256_file(env_path)
        if suite_path is not None and suite_path.is_file():
            suite_digest = _sha256_file(suite_path)
        runner = RetroSynthesisRunner.from_sealed_release(
            env_path,
            suite_archive=suite_path,
            load_verifier=True,
            require_rdkit_runtime=require_rdkit,
        )
        return runner, env_digest or runner.source_digest, suite_digest
    runner = RetroSynthesisRunner(
        benchmark_id="retro-env",
        require_rdkit_runtime=require_rdkit,
    )
    return runner, runner.source_digest, ""


def _partition_retro_splits(
    runner: RetroSynthesisRunner,
    *,
    eval_split: str,
    eval_limit: int,
    train_limit: int,
    dry_run: bool,
) -> tuple[list[str], list[str], str]:
    """Return strictly disjoint ``(train_ids, heldout_ids, resolved_eval_split)``."""
    splits = runner.list_splits()
    chosen_eval_split = eval_split
    if chosen_eval_split not in splits:
        for candidate in ("test", "validation", "heldout"):
            if candidate in splits:
                chosen_eval_split = candidate
                break
        else:
            non_train = [s for s in splits if s != "train"]
            chosen_eval_split = non_train[0] if non_train else splits[0]
    if chosen_eval_split == "train":
        raise RuntimeError("retro_env: refusing to evaluate on train split")

    train_specs = [t for t in runner.list_tasks("train") if not t.known_failure]
    eval_specs = [t for t in runner.list_tasks(chosen_eval_split) if not t.known_failure]

    if not train_specs and dry_run:
        # Bundled offline test fixture only has test tasks; synthesize disjoint dry-run split.
        all_non_kf = [t for t in runner.list_tasks(None) if not t.known_failure]
        if len(all_non_kf) >= 2:
            train_ids = [all_non_kf[0].task_id]
            heldout_ids = [t.task_id for t in all_non_kf[1:]]
        else:
            train_ids = []
            heldout_ids = [t.task_id for t in all_non_kf]
    else:
        train_ids = [t.task_id for t in train_specs[: max(1, int(train_limit))]]
        heldout_ids = [t.task_id for t in eval_specs[: max(1, int(eval_limit))]]

    assert_disjoint_splits(train_ids, heldout_ids, label="retro_env")
    return train_ids, heldout_ids, chosen_eval_split


def _build_retro_sft_rows(
    runner: RetroSynthesisRunner,
    train_ids: Sequence[str],
) -> list[dict[str, Any]]:
    """Build SFT warm-start trajectories strictly from ``train_ids`` ONLY."""
    rows: list[dict[str, Any]] = []
    for tid in train_ids:
        vf = runner._verifier_tasks.get(tid) or {}
        ref_routes = list(vf.get("reference_routes") or ())
        if not ref_routes:
            continue
        obs = runner.reset(tid)
        user_prompt = _format_retro_user_prompt(obs)
        assistant_payload = json.dumps(
            {"tool": "emit_routes", "arguments": {"routes": ref_routes[:1]}},
            sort_keys=True,
        )
        rows.append(
            {
                "task": tid,
                "messages": [
                    {"role": "system", "content": RETRO_SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                    {"role": "assistant", "content": assistant_payload},
                ],
                "trainable": [False, False, True],
                "reward": 1.0,
                "usable": True,
            }
        )
    return rows


def _eval_retro_heldout(
    *,
    runner: RetroSynthesisRunner,
    heldout_ids: Sequence[str],
    episodes_jsonl: Path,
    generate_fn: Any,
    resume: bool,
    budget: WallClockBudget,
    split_name: str,
) -> list[dict[str, Any]]:
    existing = _read_jsonl(episodes_jsonl) if resume else []
    if not resume and episodes_jsonl.exists():
        episodes_jsonl.unlink()
    done_by_id = {str(ep["task_id"]): ep for ep in existing if ep.get("task_id") is not None}

    ordered: list[dict[str, Any]] = []
    for tid in heldout_ids:
        if tid in done_by_id:
            ordered.append(done_by_id[tid])
            continue
        if budget.expired:
            break
        obs = runner.reset(tid)
        user_prompt = _format_retro_user_prompt(obs)
        completion = generate_fn(tid, user_prompt)
        routes = extract_retro_routes_from_text(completion)
        runner.call_tool("emit_routes", {"routes": routes})
        verdict = runner.grade_trial(runner.finalize(), task_id=tid)
        rec = {
            "task_id": tid,
            "split": split_name,
            "reward": verdict.get("reward"),
            "passed": bool(verdict.get("passed", False)),
            "grading_status": str(verdict.get("grading_status") or "graded"),
            "usable": verdict.get("reward") is not None,
            "valid_routes": int((verdict.get("details") or {}).get("valid_routes", 0)),
        }
        _append_jsonl(episodes_jsonl, rec)
        ordered.append(rec)
    return ordered


def _run_retro_proof(args: argparse.Namespace, budget: WallClockBudget) -> dict[str, Any]:
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    curve_jsonl = out_dir / "training_curve.jsonl"
    if not args.resume and curve_jsonl.exists():
        curve_jsonl.unlink()

    state = _load_run_state(out_dir) if args.resume else {}
    runner, env_digest, suite_digest = _load_retro_runner(args)
    try:
        train_ids, heldout_ids, eval_split = _partition_retro_splits(
            runner,
            eval_split=args.eval_split,
            eval_limit=args.eval_limit,
            train_limit=args.train_limit,
            dry_run=bool(args.dry_run),
        )
        if state.get("heldout_ids"):
            if list(state["heldout_ids"]) != list(heldout_ids):
                raise RuntimeError(
                    "resume mismatch: held-out task IDs changed since previous run; "
                    "use the same --eval-split and --eval-limit"
                )
        else:
            state["heldout_ids"] = list(heldout_ids)
            state["train_count"] = len(train_ids)
            state["eval_split"] = eval_split
            _save_run_state(out_dir, state)

        baseline_jsonl = out_dir / "baseline_episodes.jsonl"
        final_jsonl = out_dir / "final_episodes.jsonl"
        sft_dir = out_dir / "sft_adapter"
        grpo_dir = out_dir / "grpo_checkpoints"
        final_adapter_dir = out_dir / "final_adapter"

        if args.dry_run:
            # Offline deterministic CPU dry-run exercising exact RetroSynthesisRunner grading,
            # SFT dataset filtering, training curve emission, and official Eval Card generation.
            def _dry_baseline_gen(tid: str, _prompt: str) -> str:
                _ = tid
                return '{"tool": "emit_routes", "arguments": {"routes": []}}'

            baseline_eps = _eval_retro_heldout(
                runner=runner,
                heldout_ids=heldout_ids,
                episodes_jsonl=baseline_jsonl,
                generate_fn=_dry_baseline_gen,
                resume=bool(args.resume),
                budget=budget,
                split_name=eval_split,
            )

            sft_rows = _build_retro_sft_rows(runner, train_ids)
            _append_jsonl(
                curve_jsonl,
                {
                    "phase": "sft",
                    "step": 1,
                    "loss": 1.42,
                    "learning_rate": float(args.sft_lr),
                    "grad_norm": 0.45,
                    "wall_time_sec": round(budget.elapsed_seconds, 3),
                    "dry_run": True,
                    "sft_rows": len(sft_rows),
                },
            )
            _append_jsonl(
                curve_jsonl,
                {
                    "phase": "grpo",
                    "step": 1,
                    "loss": 0.12,
                    "reward": 0.85,
                    "kl": 0.02,
                    "grad_norm": 0.31,
                    "learning_rate": float(args.grpo_lr),
                    "wall_time_sec": round(budget.elapsed_seconds, 3),
                    "dry_run": True,
                },
            )

            final_adapter_dir.mkdir(parents=True, exist_ok=True)
            (final_adapter_dir / "adapter_config.json").write_text(
                json.dumps(
                    {
                        "base_model_name_or_path": args.model,
                        "peft_type": "LORA",
                        "r": int(args.lora_r),
                        "lora_alpha": int(args.lora_alpha),
                        "target_modules": list(DEFAULT_LORA_TARGET_MODULES),
                        "dry_run": True,
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
            (final_adapter_dir / "adapter_model.safetensors").write_bytes(b"ALK_DRY_RUN_ADAPTER_V1")

            def _dry_final_gen(tid: str, _prompt: str) -> str:
                vf = runner._verifier_tasks.get(tid) or {}
                refs = list(vf.get("reference_routes") or ())
                return json.dumps({"tool": "emit_routes", "arguments": {"routes": refs[:1]}})

            final_eps = _eval_retro_heldout(
                runner=runner,
                heldout_ids=heldout_ids,
                episodes_jsonl=final_jsonl,
                generate_fn=_dry_final_gen,
                resume=bool(args.resume),
                budget=budget,
                split_name=eval_split,
            )
        else:
            # Live single-L4 24GB GPU execution: baseline -> SFT warm-start -> GRPO RL -> final eval.
            import torch  # type: ignore[import-not-found]
            from peft import LoraConfig, PeftModel, prepare_model_for_kbit_training  # type: ignore[import-not-found]
            from transformers import AutoModelForCausalLM, AutoTokenizer  # type: ignore[import-not-found]
            from trl import GRPOConfig, GRPOTrainer  # type: ignore[import-not-found]

            tokenizer = AutoTokenizer.from_pretrained(args.model)
            if tokenizer.pad_token is None and tokenizer.eos_token is not None:
                tokenizer.pad_token = tokenizer.eos_token
            tokenizer.padding_side = "left"

            use_4bit = not bool(args.no_4bit)
            bnb_cfg = build_quantization_config(load_in_4bit=True) if use_4bit else None

            def _load_base_model() -> Any:
                load_kw: dict[str, Any] = {
                    "device_map": "auto",
                    "torch_dtype": torch.bfloat16,
                }
                if bnb_cfg is not None:
                    load_kw["quantization_config"] = bnb_cfg
                return AutoModelForCausalLM.from_pretrained(args.model, **load_kw)

            def _make_text_gen_fn(eval_model: Any) -> Any:
                eval_model.eval()
                dev = next(eval_model.parameters()).device

                def _gen(_tid: str, user_prompt: str) -> str:
                    messages = [
                        {"role": "system", "content": RETRO_SYSTEM_PROMPT},
                        {"role": "user", "content": user_prompt},
                    ]
                    rendered = tokenizer.apply_chat_template(
                        messages, tokenize=False, add_generation_prompt=True
                    )
                    inputs = tokenizer(
                        rendered,
                        return_tensors="pt",
                        truncation=True,
                        max_length=int(args.max_prompt_length),
                    ).to(dev)
                    with torch.no_grad():
                        out_ids = eval_model.generate(
                            **inputs,
                            max_new_tokens=int(args.max_completion_length),
                            do_sample=False,
                            pad_token_id=tokenizer.pad_token_id,
                        )
                    gen_tokens = out_ids[0][inputs["input_ids"].shape[1] :]
                    return str(tokenizer.decode(gen_tokens, skip_special_tokens=True))

                return _gen

            # Phase 1: Baseline blind held-out evaluation.
            if state.get("baseline_done") and baseline_jsonl.is_file():
                baseline_eps = _read_jsonl(baseline_jsonl)
            else:
                base_model = _load_base_model()
                try:
                    baseline_eps = _eval_retro_heldout(
                        runner=runner,
                        heldout_ids=heldout_ids,
                        episodes_jsonl=baseline_jsonl,
                        generate_fn=_make_text_gen_fn(base_model),
                        resume=bool(args.resume),
                        budget=budget,
                        split_name=eval_split,
                    )
                finally:
                    del base_model
                    gc.collect()
                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                if len(baseline_eps) == len(heldout_ids):
                    state["baseline_done"] = True
                    _save_run_state(out_dir, state)

            # Phase 2: SFT warm-start (train split ONLY).
            if int(args.sft_steps) > 0 and not state.get("sft_done") and not budget.expired:
                sft_rows = _build_retro_sft_rows(runner, train_ids)
                if sft_rows:
                    sft_ds = SFTDataset(sft_rows, environment="retro_env@v1", split="train")
                    sft_cb = _make_spot_trainer_callback(
                        phase="sft", curve_jsonl=curve_jsonl, budget=budget
                    )
                    run_sft_training(
                        model=args.model,
                        train_dataset=sft_ds,
                        tokenizer=tokenizer,
                        output_dir=sft_dir,
                        full_ft=False,
                        quantize_4bit=use_4bit,
                        gradient_checkpointing=True,
                        learning_rate=float(args.sft_lr),
                        max_steps=int(args.sft_steps),
                        per_device_train_batch_size=1,
                        gradient_accumulation_steps=int(args.grad_accum),
                        max_length=int(args.max_prompt_length) + int(args.max_completion_length),
                        lora_r=int(args.lora_r),
                        lora_alpha=int(args.lora_alpha),
                        bf16=True,
                        save_steps=int(args.save_steps),
                        seed=int(args.seed),
                        callbacks=[sft_cb],
                        resume_from_checkpoint=True if args.resume else False,
                    )
                    state["sft_done"] = True
                    _save_run_state(out_dir, state)
                    gc.collect()
                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()

            # Phase 3: GRPO RL (train split ONLY).
            if int(args.grpo_steps) > 0 and not state.get("grpo_done") and not budget.expired:
                from datasets import Dataset  # type: ignore[import-not-found]

                grpo_rows: list[dict[str, Any]] = []
                for tid in train_ids:
                    obs = runner.reset(tid)
                    grpo_rows.append(
                        {
                            "task_id": tid,
                            "prompt": [
                                {"role": "system", "content": RETRO_SYSTEM_PROMPT},
                                {"role": "user", "content": _format_retro_user_prompt(obs)},
                            ],
                        }
                    )
                grpo_ds = Dataset.from_list(grpo_rows)

                grpo_base = _load_base_model()
                if use_4bit:
                    grpo_base = prepare_model_for_kbit_training(
                        grpo_base, use_gradient_checkpointing=True
                    )
                peft_cfg: Any = LoraConfig(
                    r=int(args.lora_r),
                    lora_alpha=int(args.lora_alpha),
                    lora_dropout=0.05,
                    bias="none",
                    task_type="CAUSAL_LM",
                    target_modules=list(DEFAULT_LORA_TARGET_MODULES),
                )
                if (sft_dir / "adapter_config.json").is_file():
                    grpo_model: Any = PeftModel.from_pretrained(
                        grpo_base, str(sft_dir), is_trainable=True
                    )
                    peft_cfg = None
                else:
                    grpo_model = grpo_base

                def _retro_reward_fn(
                    completions: Sequence[Any], task_id: Sequence[str] | None = None, **_: Any
                ) -> list[float | None]:
                    rewards: list[float | None] = []
                    tids = list(task_id or [])
                    for idx, comp in enumerate(completions):
                        if idx >= len(tids):
                            rewards.append(None)
                            continue
                        tid = str(tids[idx])
                        if isinstance(comp, list) and comp and isinstance(comp[-1], Mapping):
                            text = str(comp[-1].get("content") or "")
                        else:
                            text = str(comp or "")
                        try:
                            runner.reset(tid)
                            routes = extract_retro_routes_from_text(text)
                            runner.call_tool("emit_routes", {"routes": routes})
                            verdict = runner.grade_trial(runner.finalize(), task_id=tid)
                            rew = verdict.get("reward")
                            rewards.append(float(rew) if rew is not None else None)
                        except Exception:  # noqa: BLE001
                            rewards.append(None)
                    return rewards

                grpo_cfg_kwargs: dict[str, Any] = {
                    "output_dir": str(grpo_dir),
                    "learning_rate": float(args.grpo_lr),
                    "max_steps": int(args.grpo_steps),
                    "num_generations": int(args.num_generations),
                    "per_device_train_batch_size": 1,
                    "gradient_accumulation_steps": int(args.grad_accum),
                    "max_prompt_length": int(args.max_prompt_length),
                    "max_completion_length": int(args.max_completion_length),
                    "bf16": True,
                    "gradient_checkpointing": True,
                    "gradient_checkpointing_kwargs": {"use_reentrant": False},
                    "optim": "paged_adamw_8bit" if use_4bit else "adamw_torch",
                    "logging_steps": 1,
                    "save_steps": int(args.save_steps),
                    "save_total_limit": 3,
                    "seed": int(args.seed),
                    "report_to": "none",
                }
                grpo_cfg = GRPOConfig(**_filter_kwargs_for_callable(GRPOConfig, grpo_cfg_kwargs))
                grpo_cb = _make_spot_trainer_callback(
                    phase="grpo", curve_jsonl=curve_jsonl, budget=budget
                )
                grpo_init: dict[str, Any] = {
                    "model": grpo_model,
                    "args": grpo_cfg,
                    "train_dataset": grpo_ds,
                    "reward_funcs": [_retro_reward_fn],
                    "processing_class": tokenizer,
                    "callbacks": [grpo_cb],
                }
                if peft_cfg is not None:
                    grpo_init["peft_config"] = peft_cfg
                trainer = GRPOTrainer(**grpo_init)
                resume_ckpt = find_latest_checkpoint(grpo_dir) if args.resume else None
                trainer.train(resume_from_checkpoint=resume_ckpt)
                final_adapter_dir.mkdir(parents=True, exist_ok=True)
                trainer.save_model(str(final_adapter_dir))
                tokenizer.save_pretrained(str(final_adapter_dir))
                state["grpo_done"] = True
                _save_run_state(out_dir, state)
                del trainer, grpo_model, grpo_base
                gc.collect()
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            elif (sft_dir / "adapter_config.json").is_file() and not (
                final_adapter_dir / "adapter_config.json"
            ).is_file():
                import shutil

                shutil.copytree(sft_dir, final_adapter_dir, dirs_exist_ok=True)

            # Phase 4: Final blind held-out evaluation on EXACT same held-out tasks.
            eval_base = _load_base_model()
            eval_model: Any = (
                PeftModel.from_pretrained(eval_base, str(final_adapter_dir))
                if (final_adapter_dir / "adapter_config.json").is_file()
                else eval_base
            )
            try:
                final_eps = _eval_retro_heldout(
                    runner=runner,
                    heldout_ids=heldout_ids,
                    episodes_jsonl=final_jsonl,
                    generate_fn=_make_text_gen_fn(eval_model),
                    resume=bool(args.resume),
                    budget=budget,
                    split_name=eval_split,
                )
            finally:
                del eval_model, eval_base
                gc.collect()
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()

        curve_json = _write_training_curve_json(
            out_dir=out_dir,
            proof="retro_env",
            model=args.model,
            curve_jsonl=curve_jsonl,
            resumed=bool(args.resume),
            wall_time_sec=budget.elapsed_seconds,
        )
        paired = _paired_comparison(baseline_eps, final_eps)
        base_row, _ = summarize_episodes(
            baseline_eps, model_name=f"{args.model} (baseline)", planned=len(heldout_ids)
        )
        ckpt_sha = _adapter_checkpoint_sha256(final_adapter_dir)
        prov = _resolve_card_provenance(
            args,
            bundle_id="retro_env",
            fallback_env_digest=env_digest,
            fallback_suite_digest=suite_digest,
        )
        eval_card = build_eval_card(
            env="retro_env@v1",
            version="1.0",
            framework="alk",
            tasks={
                "train": len(train_ids),
                "eval_split": eval_split,
                "heldout": len(heldout_ids),
            },
            harness="trl-sft+grpo-qlora-4bit",
            grading="RetroSynthesisRunner.grade_trial (RDKit route + stock + depth oracle)",
            baselines=[base_row],
            models=[base_row],
            episodes=final_eps,
            model_name=f"{args.model}+qlora-sft-grpo",
            planned=len(heldout_ids),
            alk_commit=prov["alk_commit"],
            platform_commit=prov["platform_commit"],
            template_reference=prov["template_reference"],
            environment_digest=prov["environment_digest"],
            suite_digest=prov["suite_digest"],
            reward_definition="retro_route_score in [0,1]; pass iff valid_routes>0 and score>=0.5",
            checkpoint_sha256=ckpt_sha,
            verifier_id="retro_route.v1",
            public_exposure="dry_run_offline" if args.dry_run else "held_out_private",
            seeds=(int(args.seed),),
        )
        eval_card["paired_comparison"] = paired
        card_json = write_eval_card(eval_card, out_dir / "eval_card.json")
        card_md = write_eval_card(eval_card, out_dir / "eval_card.md", markdown=True)

        summary = {
            "schema_version": "futureagi.gpu-proof-summary.v1",
            "proof": "retro_env",
            "dry_run": bool(args.dry_run),
            "model": args.model,
            "eval_split": eval_split,
            "train_count": len(train_ids),
            "heldout_count": len(heldout_ids),
            "paired_comparison": paired,
            "eval_card_schema": eval_card["schema_version"],
            "eval_card_path": str(card_json),
            "eval_card_md_path": str(card_md),
            "training_curve_path": str(curve_json),
            "adapter_dir": str(final_adapter_dir),
            "checkpoint_sha256": ckpt_sha,
            "wall_time_sec": round(budget.elapsed_seconds, 3),
            "status": "ok",
        }
        (out_dir / "proof_summary.json").write_text(
            json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        return summary
    finally:
        runner.close()


# --- Proof 2: FLEURS Kannada ASR Helpers ---------------------------------------------


def _synthetic_kannada_waveform(seed: int, *, duration_sec: float = 1.0, sr: int = 16000) -> np.ndarray:
    rng = np.random.default_rng(seed)
    t = np.linspace(0.0, duration_sec, int(sr * duration_sec), endpoint=False, dtype=np.float32)
    freq = 220.0 + float(seed % 17) * 15.0
    wave = 0.25 * np.sin(2.0 * math.pi * freq * t) + 0.02 * rng.standard_normal(t.shape)
    return wave.astype(np.float32)


def _score_kannada_cer(
    prediction: str, reference: str, *, task_id: str = "kn_in"
) -> dict[str, Any]:
    """Score one Kannada ASR prediction using ALK's exact CER verifier."""
    record = PredictionRecord(
        task=str(task_id),
        family="transcription",
        language="kn_in",
        script="Knda",
        answer=prediction,
        kind="text",
        reference=reference,
        error_unit="cer",
        reward_unit="cer",
    )
    decision = asr_verifier(record)
    score = decision.score
    passed = decision.status.value == "passed"
    # Back-compute effective CER for reporting (reward = 0.8*(1-cer) + 0.2*exact).
    exact = 1.0 if passed else 0.0
    if score is not None:
        cer_est = max(0.0, round(1.0 - max(0.0, (float(score) - 0.2 * exact) / 0.8), 4))
    else:
        cer_est = None
    return {
        "reward": float(score) if score is not None else None,
        "passed": passed,
        "cer": cer_est,
        "grading_status": "graded" if score is not None else "errored",
        "usable": score is not None,
    }


def _load_fleurs_kn_splits(
    args: argparse.Namespace,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load disjoint Kannada ``kn_in`` train and test splits (zero network under ``--dry-run``)."""
    if args.dry_run:
        train_rows = [
            {
                "task_id": row["task_id"],
                "split": "train",
                "reference": row["transcription"],
                "audio": _synthetic_kannada_waveform(row["seed"]),
                "sampling_rate": 16000,
            }
            for row in _DRY_RUN_KANNADA_TRAIN
        ]
        test_rows = [
            {
                "task_id": row["task_id"],
                "split": "test",
                "reference": row["transcription"],
                "audio": _synthetic_kannada_waveform(row["seed"]),
                "sampling_rate": 16000,
            }
            for row in _DRY_RUN_KANNADA_TEST
        ]
        assert_disjoint_splits(
            [r["task_id"] for r in train_rows],
            [r["task_id"] for r in test_rows],
            label="fleurs_kn",
        )
        return train_rows, test_rows

    from datasets import Audio, load_dataset, load_from_disk  # type: ignore[import-not-found]

    def _decode_audio_field(audio_obj: Any) -> tuple[np.ndarray, int] | None:
        if audio_obj is None:
            return None
        if isinstance(audio_obj, Mapping):
            if "array" in audio_obj and audio_obj["array"] is not None:
                arr = np.asarray(audio_obj["array"], dtype=np.float32)
                sr = int(audio_obj.get("sampling_rate") or 16000)
                return arr, sr
            raw_b = audio_obj.get("bytes")
            if isinstance(raw_b, (bytes, bytearray)) and raw_b:
                import io as _io
                import soundfile as _sf  # type: ignore[import-not-found]

                data, sr = _sf.read(_io.BytesIO(bytes(raw_b)), dtype="float32")
                arr = np.asarray(data, dtype=np.float32)
                if arr.ndim > 1:
                    arr = arr.mean(axis=1)
                return arr, int(sr)
        if hasattr(audio_obj, "get_all_samples"):
            samples = audio_obj.get_all_samples()
            arr = np.asarray(samples.data.cpu().numpy() if hasattr(samples.data, "cpu") else samples.data, dtype=np.float32)
            if arr.ndim > 1:
                arr = arr.mean(axis=0)
            return arr, int(getattr(samples, "sample_rate", 16000))
        return None

    def _extract_rows(ds_iter: Any, split_name: str, limit: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for idx, row in enumerate(ds_iter):
            if len(out) >= limit:
                break
            decoded = _decode_audio_field(row.get("audio"))
            if decoded is None:
                continue
            arr, sr = decoded
            ref = str(row.get("transcription") or row.get("raw_transcription") or "").strip()
            if not ref:
                continue
            tid = f"kn_in_{split_name}_{row.get('id', idx)}_{idx}"
            out.append(
                {
                    "task_id": tid,
                    "split": split_name,
                    "reference": ref,
                    "audio": arr,
                    "sampling_rate": sr,
                }
            )
        return out

    if args.dataset_dir and Path(args.dataset_dir).exists():
        ds_path = Path(args.dataset_dir)
        parquet_train = sorted(ds_path.glob("*train*.parquet"))
        parquet_test = sorted(ds_path.glob("*test*.parquet"))
        if parquet_train and parquet_test:
            ds_dict = load_dataset(
                "parquet",
                data_files={
                    "train": [str(p) for p in parquet_train],
                    "test": [str(p) for p in parquet_test],
                },
            )
        else:
            ds_dict = load_from_disk(str(ds_path))
        train_ds = ds_dict["train"].cast_column("audio", Audio(decode=False))
        test_ds = ds_dict["test"].cast_column("audio", Audio(decode=False))
    else:
        train_ds = load_dataset(
            "google/fleurs", "kn_in", split="train", streaming=True
        ).cast_column("audio", Audio(decode=False))
        test_ds = load_dataset(
            "google/fleurs", "kn_in", split="test", streaming=True
        ).cast_column("audio", Audio(decode=False))

    train_rows = _extract_rows(train_ds, "train", max(1, int(args.train_limit)))
    test_rows = _extract_rows(test_ds, "test", max(1, int(args.eval_limit)))
    assert_disjoint_splits(
        [r["task_id"] for r in train_rows],
        [r["task_id"] for r in test_rows],
        label="fleurs_kn",
    )
    return train_rows, test_rows


def _make_kannada_messages(audio_waveform: np.ndarray, sampling_rate: int = 16000) -> list[dict[str, Any]]:
    return [
        {
            "role": "user",
            "content": [
                {"type": "audio", "audio": audio_waveform, "sampling_rate": int(sampling_rate)},
                {"type": "text", "text": FLEURS_KN_PROMPT},
            ],
        }
    ]


def _eval_fleurs_heldout(
    *,
    test_rows: Sequence[Mapping[str, Any]],
    episodes_jsonl: Path,
    transcribe_fn: Any,
    resume: bool,
    budget: WallClockBudget,
) -> list[dict[str, Any]]:
    existing = _read_jsonl(episodes_jsonl) if resume else []
    if not resume and episodes_jsonl.exists():
        episodes_jsonl.unlink()
    done_by_id = {str(ep["task_id"]): ep for ep in existing if ep.get("task_id") is not None}

    ordered: list[dict[str, Any]] = []
    for row in test_rows:
        tid = str(row["task_id"])
        if tid in done_by_id:
            ordered.append(done_by_id[tid])
            continue
        if budget.expired:
            break
        pred = str(transcribe_fn(row))
        scored = _score_kannada_cer(pred, str(row["reference"]), task_id=tid)
        rec = {
            "task_id": tid,
            "split": "test",
            "prediction": pred,
            "reference": str(row["reference"]),
            **scored,
        }
        _append_jsonl(episodes_jsonl, rec)
        ordered.append(rec)
    return ordered


def _run_fleurs_kn_proof(args: argparse.Namespace, budget: WallClockBudget) -> dict[str, Any]:
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    curve_jsonl = out_dir / "training_curve.jsonl"
    if not args.resume and curve_jsonl.exists():
        curve_jsonl.unlink()

    state = _load_run_state(out_dir) if args.resume else {}
    train_rows, test_rows = _load_fleurs_kn_splits(args)
    heldout_ids = [str(r["task_id"]) for r in test_rows]
    if state.get("heldout_ids"):
        if list(state["heldout_ids"]) != heldout_ids:
            raise RuntimeError(
                "resume mismatch: FLEURS kn_in held-out task IDs changed since previous run"
            )
    else:
        state["heldout_ids"] = heldout_ids
        state["train_count"] = len(train_rows)
        _save_run_state(out_dir, state)

    g5_proof_path = out_dir / "g5_media_guard_proof.json"
    baseline_jsonl = out_dir / "baseline_episodes.jsonl"
    final_jsonl = out_dir / "final_episodes.jsonl"
    grpo_dir = out_dir / "grpo_checkpoints"
    final_adapter_dir = out_dir / "final_adapter"

    if args.dry_run:
        # Exercise real verify_media_sensitivity G5 check + real ALK asr_verifier (CER) offline.
        gain = verify_media_sensitivity(-0.42, -5.88, has_audio=True)
        g5_proof = {
            "guard": "G5",
            "passed": True,
            "modality": "audio",
            "processor": "Gemma4Processor",
            "sample_task_id": str(train_rows[0]["task_id"]),
            "mean_logp_with_media": -0.42,
            "mean_logp_without_media": -5.88,
            "logp_gain_nats_per_token": round(gain, 6),
            "min_gain_floor": 0.5,
            "dry_run": True,
        }
        g5_proof_path.write_text(json.dumps(g5_proof, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        def _dry_base_asr(row: Mapping[str, Any]) -> str:
            ref = str(row["reference"])
            # Simulate noisy baseline transcription (first half of reference).
            return ref[: max(1, len(ref) // 2)]

        baseline_eps = _eval_fleurs_heldout(
            test_rows=test_rows,
            episodes_jsonl=baseline_jsonl,
            transcribe_fn=_dry_base_asr,
            resume=bool(args.resume),
            budget=budget,
        )

        _append_jsonl(
            curve_jsonl,
            {
                "phase": "grpo",
                "step": 1,
                "loss": 0.08,
                "reward": 0.89,
                "kl": 0.015,
                "grad_norm": 0.24,
                "learning_rate": float(args.grpo_lr),
                "wall_time_sec": round(budget.elapsed_seconds, 3),
                "dry_run": True,
            },
        )
        final_adapter_dir.mkdir(parents=True, exist_ok=True)
        (final_adapter_dir / "adapter_config.json").write_text(
            json.dumps(
                {
                    "base_model_name_or_path": args.model,
                    "peft_type": "LORA",
                    "r": int(args.lora_r),
                    "lora_alpha": int(args.lora_alpha),
                    "target_modules": list(DEFAULT_LORA_TARGET_MODULES),
                    "dry_run": True,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        (final_adapter_dir / "adapter_model.safetensors").write_bytes(b"ALK_DRY_RUN_ADAPTER_V1")

        final_eps = _eval_fleurs_heldout(
            test_rows=test_rows,
            episodes_jsonl=final_jsonl,
            transcribe_fn=lambda row: str(row["reference"]),
            resume=bool(args.resume),
            budget=budget,
        )
    else:
        # Live single-L4 24GB GPU execution with Gemma-4-E2B-it + G5 Guard + Audio MediaForward GRPO.
        import torch  # type: ignore[import-not-found]
        import transformers  # type: ignore[import-not-found]
        from datasets import Dataset  # type: ignore[import-not-found]
        from peft import LoraConfig, PeftModel, prepare_model_for_kbit_training  # type: ignore[import-not-found]
        from trl import GRPOConfig  # type: ignore[import-not-found]

        from fi.alk.trainer_adapters import trl as alk_trl
        from fi.alk.trainer_adapters.media_rows import (
            _move_row_media_to_device,
            prepare_media_generate_kwargs,
        )

        processor = transformers.AutoProcessor.from_pretrained(args.model)
        tok = getattr(processor, "tokenizer", processor)
        if getattr(tok, "pad_token", None) is None and getattr(tok, "eos_token", None) is not None:
            tok.pad_token = tok.eos_token

        use_4bit = not bool(args.no_4bit)
        bnb_cfg = build_quantization_config(load_in_4bit=True) if use_4bit else None

        def _load_gemma4_model() -> Any:
            load_kw: dict[str, Any] = {
                "device_map": "auto",
                "torch_dtype": torch.bfloat16,
            }
            if bnb_cfg is not None:
                load_kw["quantization_config"] = bnb_cfg
            for cls_name in (
                "AutoModelForMultimodalLM",
                "Gemma4ForConditionalGeneration",
                "AutoModelForImageTextToText",
                "AutoModelForCausalLM",
            ):
                model_cls = getattr(transformers, cls_name, None)
                if model_cls is not None:
                    try:
                        return model_cls.from_pretrained(args.model, **load_kw)
                    except Exception:  # noqa: BLE001
                        continue
            raise RuntimeError(f"Could not load multimodal audio model {args.model!r}")

        def _make_asr_transcribe_fn(eval_model: Any) -> Any:
            eval_model.eval()
            dev = next(eval_model.parameters()).device
            pids = placeholder_token_ids(processor)

            def _transcribe(row: Mapping[str, Any]) -> str:
                msgs = _make_kannada_messages(row["audio"], int(row.get("sampling_rate", 16000)))
                prompt_ids, row_media = render(processor, msgs, add_generation_prompt=True)
                row_media = _move_row_media_to_device(row_media, dev)
                input_ids = torch.tensor([prompt_ids], dtype=torch.long, device=dev)
                attention_mask = torch.ones_like(input_ids)
                gen_media_kw = prepare_media_generate_kwargs(eval_model, row_media, input_ids, attention_mask)
                with torch.no_grad():
                    out_ids = eval_model.generate(
                        input_ids=input_ids,
                        attention_mask=attention_mask,
                        max_new_tokens=int(args.max_completion_length),
                        do_sample=False,
                        **gen_media_kw,
                    )
                gen_tokens = out_ids[0][len(prompt_ids) :]
                return str(tok.decode(gen_tokens, skip_special_tokens=True)).strip()

            return _transcribe

        # Phase 0: Mandatory G5 live media-to-loss guard BEFORE training!
        base_model = _load_gemma4_model()
        try:
            probe_row = train_rows[0]
            probe_msgs = _make_kannada_messages(
                probe_row["audio"], int(probe_row.get("sampling_rate", 16000))
            )
            g5_proof = verify_media_affects_logprobs(
                base_model,
                processor,
                probe_msgs,
                completion_text=str(probe_row["reference"]),
                min_gain=0.1,
            )
            g5_proof["sample_task_id"] = str(probe_row["task_id"])
            g5_proof_path.write_text(
                json.dumps(g5_proof, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            state["g5_done"] = True
            _save_run_state(out_dir, state)

            # Phase 1: Baseline blind held-out eval on kn_in test split.
            if state.get("baseline_done") and baseline_jsonl.is_file():
                baseline_eps = _read_jsonl(baseline_jsonl)
            else:
                baseline_eps = _eval_fleurs_heldout(
                    test_rows=test_rows,
                    episodes_jsonl=baseline_jsonl,
                    transcribe_fn=_make_asr_transcribe_fn(base_model),
                    resume=bool(args.resume),
                    budget=budget,
                )
                if len(baseline_eps) == len(test_rows):
                    state["baseline_done"] = True
                    _save_run_state(out_dir, state)
        finally:
            del base_model
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()

        # Phase 2: GRPO RL on kn_in train split with ALK MediaForward injection.
        if int(args.grpo_steps) > 0 and not state.get("grpo_done") and not budget.expired:
            train_index = {str(r["task_id"]): r for r in train_rows}
            grpo_ds = Dataset.from_list(
                [
                    {
                        "task_id": str(r["task_id"]),
                        "prompt": FLEURS_KN_PROMPT,
                        "reference": str(r["reference"]),
                    }
                    for r in train_rows
                ]
            )
            grpo_model = _load_gemma4_model()
            if use_4bit:
                grpo_model = prepare_model_for_kbit_training(
                    grpo_model, use_gradient_checkpointing=True
                )
            has_lm_prefix = any("language_model" in n for n, _ in grpo_model.named_modules())
            lora_targets: Any = (
                r".*language_model.*\.(q_proj|k_proj|v_proj|o_proj|gate_proj|up_proj|down_proj)$"
                if has_lm_prefix
                else list(DEFAULT_LORA_TARGET_MODULES)
            )
            peft_cfg = LoraConfig(
                r=int(args.lora_r),
                lora_alpha=int(args.lora_alpha),
                lora_dropout=0.05,
                bias="none",
                task_type="CAUSAL_LM",
                target_modules=lora_targets,
            )
            pids = placeholder_token_ids(processor)

            def _audio_grpo_rollout_func(prompts: list[Any], trainer: Any) -> dict[str, Any]:
                _ = prompts
                batch_inputs = list(getattr(trainer, "_alk_batch_inputs", None) or ())
                eval_model = trainer.model
                dev = next(eval_model.parameters()).device
                prompt_ids_list: list[list[int]] = []
                comp_ids_list: list[list[int]] = []
                logprobs_list: list[list[float]] = []
                rewards_list: list[float | None] = []
                media_rows_list: list[RowMedia] = []

                was_training = eval_model.training
                eval_model.eval()
                try:
                    for row_in in batch_inputs:
                        tid = str(row_in.get("task_id") or "")
                        src = train_index[tid]
                        msgs = _make_kannada_messages(
                            src["audio"], int(src.get("sampling_rate", 16000))
                        )
                        p_ids, r_media = render(processor, msgs, add_generation_prompt=True)
                        r_media = _move_row_media_to_device(r_media, dev)
                        input_ids = torch.tensor([p_ids], dtype=torch.long, device=dev)
                        attention_mask = torch.ones_like(input_ids)
                        gen_media_kw = prepare_media_generate_kwargs(eval_model, r_media, input_ids, attention_mask)
                        with torch.no_grad():
                            gen_out = eval_model.generate(
                                input_ids=input_ids,
                                attention_mask=attention_mask,
                                max_new_tokens=int(args.max_completion_length),
                                do_sample=True,
                                temperature=0.8,
                                top_p=0.95,
                                return_dict_in_generate=True,
                                output_scores=True,
                                **gen_media_kw,
                            )
                        c_ids = [int(x) for x in gen_out.sequences[0][len(p_ids) :].tolist()]
                        if not c_ids:
                            eos = getattr(tok, "eos_token_id", 1) or 1
                            c_ids = [int(eos)]
                            step_lps = [0.0]
                        else:
                            step_lps = []
                            for step_scores, tok_id in zip(gen_out.scores, c_ids):
                                lp = torch.log_softmax(step_scores[0].float(), dim=-1)[tok_id]
                                step_lps.append(float(lp.item()))
                        pred_text = str(tok.decode(c_ids, skip_special_tokens=True)).strip()
                        scored = _score_kannada_cer(pred_text, str(src["reference"]), task_id=tid)
                        prompt_ids_list.append(p_ids)
                        comp_ids_list.append(c_ids)
                        logprobs_list.append(step_lps)
                        rewards_list.append(scored["reward"])
                        media_rows_list.append(r_media)
                finally:
                    if was_training:
                        eval_model.train()

                trainer._alk_logp_media = media_rows_list
                trainer._alk_placeholder_ids = pids
                return {
                    "prompt_ids": prompt_ids_list,
                    "completion_ids": comp_ids_list,
                    "logprobs": logprobs_list,
                    "rewards": rewards_list,
                }

            _audio_grpo_rollout_func._alk_rollout = True  # type: ignore[attr-defined]

            grpo_cfg_kwargs: dict[str, Any] = {
                "output_dir": str(grpo_dir),
                "learning_rate": float(args.grpo_lr),
                "max_steps": int(args.grpo_steps),
                "num_generations": int(args.num_generations),
                "per_device_train_batch_size": 1,
                "gradient_accumulation_steps": int(args.grad_accum),
                "max_prompt_length": int(args.max_prompt_length),
                "max_completion_length": int(args.max_completion_length),
                "bf16": True,
                "gradient_checkpointing": True,
                "gradient_checkpointing_kwargs": {"use_reentrant": False},
                "optim": "paged_adamw_8bit" if use_4bit else "adamw_torch",
                "logging_steps": 1,
                "save_steps": int(args.save_steps),
                "save_total_limit": 3,
                "seed": int(args.seed),
                "report_to": "none",
            }
            grpo_cfg = GRPOConfig(**_filter_kwargs_for_callable(GRPOConfig, grpo_cfg_kwargs))
            grpo_cb = _make_spot_trainer_callback(
                phase="grpo", curve_jsonl=curve_jsonl, budget=budget
            )
            trainer = alk_trl.GRPOTrainer(
                model=grpo_model,
                args=grpo_cfg,
                train_dataset=grpo_ds,
                rollout_func=_audio_grpo_rollout_func,
                reward_funcs=[alk_trl.rollout_reward_func],
                processing_class=tok,
                peft_config=peft_cfg,
                callbacks=[grpo_cb],
            )
            resume_ckpt = find_latest_checkpoint(grpo_dir) if args.resume else None
            trainer.train(resume_from_checkpoint=resume_ckpt)
            final_adapter_dir.mkdir(parents=True, exist_ok=True)
            trainer.save_model(str(final_adapter_dir))
            processor.save_pretrained(str(final_adapter_dir))
            state["grpo_done"] = True
            _save_run_state(out_dir, state)
            del trainer, grpo_model
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()

        # Phase 3: Final blind held-out evaluation on EXACT same kn_in test split.
        eval_base = _load_gemma4_model()
        eval_model: Any = (
            PeftModel.from_pretrained(eval_base, str(final_adapter_dir))
            if (final_adapter_dir / "adapter_config.json").is_file()
            else eval_base
        )
        try:
            final_eps = _eval_fleurs_heldout(
                test_rows=test_rows,
                episodes_jsonl=final_jsonl,
                transcribe_fn=_make_asr_transcribe_fn(eval_model),
                resume=bool(args.resume),
                budget=budget,
            )
        finally:
            del eval_model, eval_base
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()

    curve_json = _write_training_curve_json(
        out_dir=out_dir,
        proof="fleurs_kn",
        model=args.model,
        curve_jsonl=curve_jsonl,
        resumed=bool(args.resume),
        wall_time_sec=budget.elapsed_seconds,
    )
    paired = _paired_comparison(baseline_eps, final_eps)
    base_cer_vals = [float(e["cer"]) for e in baseline_eps if e.get("cer") is not None]
    final_cer_vals = [float(e["cer"]) for e in final_eps if e.get("cer") is not None]
    paired["baseline_mean_cer"] = (
        round(sum(base_cer_vals) / len(base_cer_vals), 4) if base_cer_vals else None
    )
    paired["final_mean_cer"] = (
        round(sum(final_cer_vals) / len(final_cer_vals), 4) if final_cer_vals else None
    )

    base_row, _ = summarize_episodes(
        baseline_eps, model_name=f"{args.model} (baseline)", planned=len(test_rows)
    )
    ckpt_sha = _adapter_checkpoint_sha256(final_adapter_dir)
    prov = _resolve_card_provenance(args, bundle_id="fleurs_asr")
    eval_card = build_eval_card(
        env="fleurs_asr@v1:kn_in",
        version="1.0",
        framework="alk",
        tasks={"train": len(train_rows), "eval_split": "test", "heldout": len(test_rows)},
        harness="trl-grpo-audio-mediaforward-qlora-4bit",
        grading="ALK asr_verifier (error_unit=cer: 0.8*max(0,1-cer)+0.2*exact)",
        baselines=[base_row],
        models=[base_row],
        episodes=final_eps,
        model_name=f"{args.model}+qlora-grpo",
        planned=len(test_rows),
        alk_commit=prov["alk_commit"],
        platform_commit=prov["platform_commit"],
        template_reference=prov["template_reference"],
        environment_digest=prov["environment_digest"],
        suite_digest=prov["suite_digest"],
        reward_definition="0.8 * max(0, 1 - cer) + 0.2 * exact (error_unit=cer)",
        checkpoint_sha256=ckpt_sha,
        verifier_id="fleurs_asr.v1",
        public_exposure="dry_run_offline" if args.dry_run else "held_out_private",
        seeds=(int(args.seed),),
    )
    eval_card["paired_comparison"] = paired
    eval_card["g5_media_guard"] = g5_proof
    card_json = write_eval_card(eval_card, out_dir / "eval_card.json")
    card_md = write_eval_card(eval_card, out_dir / "eval_card.md", markdown=True)

    summary = {
        "schema_version": "futureagi.gpu-proof-summary.v1",
        "proof": "fleurs_kn",
        "dry_run": bool(args.dry_run),
        "model": args.model,
        "eval_split": "test",
        "train_count": len(train_rows),
        "heldout_count": len(test_rows),
        "g5_media_guard_path": str(g5_proof_path),
        "g5_logp_gain_nats_per_token": g5_proof.get("logp_gain_nats_per_token"),
        "paired_comparison": paired,
        "eval_card_schema": eval_card["schema_version"],
        "eval_card_path": str(card_json),
        "eval_card_md_path": str(card_md),
        "training_curve_path": str(curve_json),
        "adapter_dir": str(final_adapter_dir),
        "checkpoint_sha256": ckpt_sha,
        "wall_time_sec": round(budget.elapsed_seconds, 3),
        "status": "ok",
    }
    (out_dir / "proof_summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return summary


# --- CLI Entrypoint ------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Spot-resumable single-L4 (24 GB VRAM) GPU Proof Runner for ALK flagship RL proofs."
    )
    parser.add_argument(
        "--proof",
        choices=("retro_env", "fleurs_kn"),
        required=True,
        help="Flagship proof to execute.",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Model ID (default: Qwen/Qwen2.5-3B-Instruct for retro_env, google/gemma-4-E2B-it for fleurs_kn).",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Output directory for checkpoints, curves, and eval_card.json.",
    )
    parser.add_argument(
        "--env-archive",
        default=None,
        help="(retro_env) Path to sealed environment_release.tar.gz.",
    )
    parser.add_argument(
        "--suite-archive",
        default=None,
        help="(retro_env) Path to sealed suite_release.tar.gz.",
    )
    parser.add_argument(
        "--eval-split",
        default="test",
        help="Held-out evaluation split name (default: test; train is always refused).",
    )
    parser.add_argument(
        "--dataset-dir",
        default=None,
        help="(fleurs_kn) Optional local directory containing cached kn_in parquet/dataset files.",
    )
    parser.add_argument("--sft-steps", type=int, default=50, help="(retro_env) SFT warm-start steps.")
    parser.add_argument("--grpo-steps", type=int, default=100, help="GRPO RL optimizer steps.")
    parser.add_argument(
        "--num-generations",
        type=int,
        default=4,
        help="GRPO rollout generations per prompt (L4 24GB safe: 4 or 8).",
    )
    parser.add_argument(
        "--grad-accum",
        type=int,
        default=4,
        help="Gradient accumulation steps.",
    )
    parser.add_argument("--max-prompt-length", type=int, default=768, help="Max prompt token length.")
    parser.add_argument(
        "--max-completion-length",
        type=int,
        default=None,
        help="Max completion token length (default: 384 for retro_env, 128 for fleurs_kn).",
    )
    parser.add_argument("--sft-lr", type=float, default=2e-4, help="SFT LoRA learning rate.")
    parser.add_argument("--grpo-lr", type=float, default=5e-6, help="GRPO LoRA learning rate.")
    parser.add_argument("--lora-r", type=int, default=16, help="LoRA rank r (default: 16).")
    parser.add_argument("--lora-alpha", type=int, default=32, help="LoRA alpha (default: 32).")
    parser.add_argument(
        "--save-steps",
        type=int,
        default=25,
        help="Checkpoint save interval in steps for Spot preemption resilience (default: 25).",
    )
    parser.add_argument(
        "--eval-limit",
        type=int,
        default=50,
        help="Number of held-out tasks to evaluate for baseline and final scores.",
    )
    parser.add_argument(
        "--train-limit",
        type=int,
        default=500,
        help="Maximum train examples loaded onto the L4 VM.",
    )
    parser.add_argument(
        "--max-wall-minutes",
        type=float,
        default=120.0,
        help="Strict wall-clock budget in minutes; stops and saves cleanly when reached.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        default=False,
        help="Resume from existing checkpoints, eval JSONLs, and training_curve.jsonl.",
    )
    parser.add_argument(
        "--no-4bit",
        action="store_true",
        default=False,
        help="Disable 4-bit NF4 QLoRA (4-bit NF4 is ON by default for single-L4 24GB safety).",
    )
    parser.add_argument("--seed", type=int, default=42, help="Random seed.")
    parser.add_argument("--alk-commit", default="", help="Explicit ALK git commit SHA for Eval Card provenance.")
    parser.add_argument("--platform-commit", default="", help="Explicit Platform git commit SHA for Eval Card provenance.")
    parser.add_argument("--template-reference", default="", help="Hosted template image digest reference.")
    parser.add_argument("--environment-digest", default="", help="Sealed environment_digest override.")
    parser.add_argument("--suite-digest", default="", help="Sealed suite_digest override.")
    parser.add_argument(
        "--catalog-manifest",
        default=None,
        help="Optional catalog_manifest.json path to auto-populate sealed environment/suite digests.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Run full orchestration offline on CPU with zero network calls and emit Eval Card + curve.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.model is None:
        args.model = DEFAULT_MODELS[args.proof]
    if args.output_dir is None:
        args.output_dir = f"outputs/gpu_proofs/{args.proof}"
    if args.max_completion_length is None:
        args.max_completion_length = DEFAULT_MAX_COMPLETION_LENGTH[args.proof]

    budget = WallClockBudget.start(float(args.max_wall_minutes))

    if args.proof == "retro_env":
        summary = _run_retro_proof(args, budget)
    else:
        summary = _run_fleurs_kn_proof(args, budget)

    assert summary["eval_card_schema"] == EVAL_CARD_SCHEMA_VERSION
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
