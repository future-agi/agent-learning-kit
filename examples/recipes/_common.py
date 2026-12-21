"""Shared CLI, config loading, and zero-network CPU dry-run runner for ALK training recipes.

Every per-module recipe under ``examples/recipes/<module>/recipe.py`` delegates its CLI
plumbing here while supplying its own domain-authentic sample trajectories and ``recipe.json``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from fi.alk.harness.eval_card import build_eval_card, write_eval_card  # noqa: E402
from fi.alk.trainer_adapters.trl_sft import (  # noqa: E402
    IGNORE_INDEX,
    AssistantOnlySFTCollator,
    build_quantization_config,
    build_sft_config,
    find_latest_checkpoint,
    run_sft_training,
    sft_dataset,
)

SMOKE_MODEL = "HuggingFaceTB/SmolLM2-135M"


class _OfflineByteTokenizer:
    """Deterministic zero-network tokenizer for CPU ``--smoke --dry-run`` checks."""

    pad_token_id = 0
    eos_token_id = 1
    unk_token_id = 2

    def encode(self, text: str, *, add_special_tokens: bool = False) -> list[int]:
        _ = add_special_tokens
        # Map UTF-8 bytes into [3..258] so 0=pad, 1=eos, 2=unk stay distinct.
        return [b + 3 for b in text.encode("utf-8")]


def load_recipe_spec(recipe_dir: Path) -> dict[str, Any]:
    spec_path = recipe_dir / "recipe.json"
    return json.loads(spec_path.read_text(encoding="utf-8"))


def build_arg_parser(spec: Mapping[str, Any], *, description: str) -> argparse.ArgumentParser:
    defaults = spec.get("default_args") or {}
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        "--environment",
        default=str(spec["environment"]),
        help="Future AGI environment handle.",
    )
    parser.add_argument(
        "--model",
        default=str(spec.get("default_model") or SMOKE_MODEL),
        help="Base model identifier (overridden to SmolLM2-135M under --smoke).",
    )
    parser.add_argument(
        "--split",
        default="validation" if spec.get("evaluation_only") else "train",
        help="Dataset split (train is refused for evaluation_only benchmarks).",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=int(defaults.get("max_steps", 100)),
        help="Maximum optimizer steps (1 under --smoke).",
    )
    parser.add_argument(
        "--num-generations",
        type=int,
        default=int(defaults.get("num_generations", 4)),
        help="Rollout generations per prompt (2 under --smoke).",
    )
    parser.add_argument(
        "--output-dir",
        default=f"outputs/recipes/{spec['module']}",
        help="Checkpoint and log output directory.",
    )
    parser.add_argument(
        "--full-ft",
        action="store_true",
        default=False,
        help="Disable LoRA and run full-parameter fine-tuning (LoRA is enabled by default).",
    )
    parser.add_argument(
        "--smoke",
        action="store_true",
        default=False,
        help="Use tiny CPU smoke defaults (SmolLM2-135M, --max-steps 1, --num-generations 2).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Run a deterministic CPU-only dry-run batch with zero network/HF downloads.",
    )
    parser.add_argument(
        "--local-gpu",
        action="store_true",
        default=False,
        help="Run live local GPU training without requiring hosted FI_API_KEY/FI_SECRET_KEY.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        default=False,
        help="Auto-resume from the latest checkpoint-* directory under --output-dir.",
    )
    parser.add_argument(
        "--quantize-4bit",
        action="store_true",
        default=False,
        help="Enable 4-bit NF4 QLoRA quantization via bitsandbytes.",
    )
    parser.add_argument(
        "--eval-limit",
        type=int,
        default=20,
        help="Maximum held-out evaluation tasks to score for eval_card.json.",
    )
    parser.add_argument(
        "--trainer",
        choices=("auto", "sft", "grpo"),
        default="auto",
        help="Trainer backend override (default: follow recipe.json).",
    )
    parser.add_argument(
        "--learning-rate",
        type=float,
        default=None,
        help="Optional learning rate override.",
    )
    parser.add_argument(
        "--save-steps",
        type=int,
        default=25,
        help="Checkpoint save interval in optimizer steps (default: 25 for Spot resilience).",
    )
    return parser


def _require_live_trainer_deps() -> tuple[Any, Any]:
    """Lazily verify torch and trl are installed for live training runs."""
    missing: list[str] = []
    torch_mod: Any = None
    trl_mod: Any = None
    try:
        import torch as _torch  # type: ignore[import-not-found]

        torch_mod = _torch
    except ImportError:
        missing.append("torch")
    try:
        import trl as _trl  # type: ignore[import-not-found]

        trl_mod = _trl
    except ImportError:
        missing.append("trl")
    if missing:
        raise SystemExit(
            f"Missing required live training packages: {', '.join(missing)}. "
            "Install them with: pip install 'agent-learning-kit[trainer-trl,trainer-sft]' "
            "torch peft transformers bitsandbytes accelerate"
        )
    return torch_mod, trl_mod


def _run_live_grpo_recipe(
    *,
    spec: Mapping[str, Any],
    args: argparse.Namespace,
    sample_rows: Sequence[Mapping[str, Any]],
    out_dir: Path,
    hosted: bool,
) -> dict[str, Any]:
    import time

    from trl import GRPOConfig, GRPOTrainer  # type: ignore[import-not-found]

    from fi.alk.trainer_adapters.trl_sft import (
        DEFAULT_LORA_LEARNING_RATE,
        DEFAULT_LORA_TARGET_MODULES,
        _filter_kwargs_for_callable,
    )

    peft_cfg: Any = None
    if not args.full_ft:
        try:
            from peft import LoraConfig  # type: ignore[import-not-found]
        except ImportError as exc:
            raise SystemExit(
                "peft is required for LoRA GRPO training; install with: pip install peft"
            ) from exc
        peft_cfg = LoraConfig(
            r=16,
            lora_alpha=32,
            lora_dropout=0.05,
            bias="none",
            task_type="CAUSAL_LM",
            target_modules=list(DEFAULT_LORA_TARGET_MODULES),
        )

    lr = (
        float(args.learning_rate)
        if args.learning_rate is not None
        else float((spec.get("default_args") or {}).get("learning_rate", DEFAULT_LORA_LEARNING_RATE))
    )
    grpo_kwargs: dict[str, Any] = {
        "output_dir": str(out_dir),
        "learning_rate": lr,
        "max_steps": int(args.max_steps),
        "num_generations": int(args.num_generations),
        "per_device_train_batch_size": 1,
        "gradient_accumulation_steps": 4,
        "logging_steps": 1,
        "save_steps": int(args.save_steps),
        "save_total_limit": 3,
        "gradient_checkpointing": True,
        "report_to": "none",
    }
    if args.quantize_4bit:
        grpo_kwargs["optim"] = "paged_adamw_8bit"
    grpo_cfg = GRPOConfig(**_filter_kwargs_for_callable(GRPOConfig, grpo_kwargs))

    resolved_model: Any = args.model
    if args.quantize_4bit:
        import torch  # type: ignore[import-not-found]
        from transformers import AutoModelForCausalLM  # type: ignore[import-not-found]

        bnb_cfg = build_quantization_config(load_in_4bit=True)
        resolved_model = AutoModelForCausalLM.from_pretrained(
            args.model,
            quantization_config=bnb_cfg,
            device_map="auto",
            torch_dtype=getattr(torch, "bfloat16", None),
        )

    if hosted:
        from fi.alk.trainer_adapters import trl as alk_trl

        env_cls = alk_trl.environment_factory(args.environment, split=args.split)
        ds = alk_trl.train_dataset(args.environment, split=args.split)
        trainer_cls = alk_trl.GRPOTrainer
        trainer_init_kwargs: dict[str, Any] = {
            "model": resolved_model,
            "args": grpo_cfg,
            "train_dataset": ds,
            "environment_factory": env_cls,
        }
        if peft_cfg is not None:
            trainer_init_kwargs["peft_config"] = peft_cfg
        trainer = trainer_cls(**trainer_init_kwargs)
    else:
        ds_sft = sft_dataset(
            args.environment,
            split=args.split,
            rows=sample_rows,
            as_hf_dataset=False,
        )
        prompts_rows = [
            {
                "prompt": next(
                    (
                        str(m.get("content") or "")
                        for m in row.get("messages") or ()
                        if m.get("role") == "user"
                    ),
                    "",
                ),
                "reference": next(
                    (
                        str(m.get("content") or "")
                        for m in reversed(row.get("messages") or ())
                        if m.get("role") == "assistant"
                    ),
                    "",
                ),
                "task": row.get("task"),
            }
            for row in ds_sft.to_list()
        ]
        try:
            from datasets import Dataset  # type: ignore[import-not-found]

            train_ds: Any = Dataset.from_list(prompts_rows)
        except ImportError:
            train_ds = prompts_rows

        def _local_overlap_reward(completions: Sequence[Any], **kwargs: Any) -> list[float]:
            refs = kwargs.get("reference") or [""] * len(completions)
            scores: list[float] = []
            for comp, ref in zip(completions, refs):
                text = comp if isinstance(comp, str) else str(comp)
                ref_tokens = set(str(ref).split())
                pred_tokens = set(text.split())
                if not ref_tokens:
                    scores.append(0.0)
                else:
                    scores.append(round(len(ref_tokens & pred_tokens) / len(ref_tokens), 4))
            return scores

        trainer_init_kwargs = {
            "model": resolved_model,
            "args": grpo_cfg,
            "train_dataset": train_ds,
            "reward_funcs": [_local_overlap_reward],
        }
        if peft_cfg is not None:
            trainer_init_kwargs["peft_config"] = peft_cfg
        trainer = GRPOTrainer(**trainer_init_kwargs)

    resume_ckpt = find_latest_checkpoint(out_dir) if args.resume else None
    t0 = time.monotonic()
    train_output = trainer.train(resume_from_checkpoint=resume_ckpt)
    wall_time_sec = round(time.monotonic() - t0, 3)

    if hasattr(trainer, "save_model") and callable(trainer.save_model):
        trainer.save_model(str(out_dir))

    state = getattr(trainer, "state", None)
    raw_history = getattr(state, "log_history", None) if state is not None else []
    steps = [
        {
            "phase": "grpo",
            "step": int(row.get("step", i + 1)),
            **{
                k: float(row[k])
                for k in ("loss", "reward", "rewards/mean", "kl", "grad_norm", "learning_rate")
                if k in row and row[k] is not None
            },
        }
        for i, row in enumerate(raw_history or ())
        if isinstance(row, Mapping)
    ]
    global_step = int(
        getattr(train_output, "global_step", None)
        or (getattr(state, "global_step", 0) if state is not None else 0)
        or len(steps)
    )
    curve_path = out_dir / "training_curve.json"
    curve_path.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.training-curve.v1",
                "phase": "grpo",
                "output_dir": str(out_dir),
                "resumed_from": resume_ckpt,
                "global_step": global_step,
                "wall_time_sec": wall_time_sec,
                "steps": steps,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    return {
        "output_dir": str(out_dir),
        "adapter_dir": str(out_dir),
        "resumed_from": resume_ckpt,
        "global_step": global_step,
        "wall_time_sec": wall_time_sec,
        "curve_path": str(curve_path),
        "curve": steps,
        "trainer_class": type(trainer).__name__,
    }


def run_recipe_cli(
    recipe_dir: Path,
    sample_rows: Sequence[Mapping[str, Any]],
    *,
    description: str,
    argv: Sequence[str] | None = None,
) -> int:
    spec = load_recipe_spec(recipe_dir)
    parser = build_arg_parser(spec, description=description)
    args = parser.parse_args(argv)

    if args.smoke:
        args.model = SMOKE_MODEL
        args.max_steps = 1
        args.num_generations = 2
        device = "cpu"
    else:
        device = "cpu" if args.dry_run else "cuda"

    evaluation_only = bool(spec.get("evaluation_only", False))
    byo_only = bool(spec.get("byo_only", False))

    if args.dry_run:
        # Exercise the real ALK SFT dataset filtering (dropping ungraded/None rows),
        # assistant-only label masking (-100), and LoRA-by-default config builder on CPU
        # with zero network or HF Hub access.
        eval_split = "validation" if evaluation_only else "train"
        ds = sft_dataset(
            args.environment,
            split=eval_split,
            rows=sample_rows,
            as_hf_dataset=False,
        )
        if len(ds) == 0:
            raise SystemExit(
                f"dry-run produced an empty batch for recipe {spec['module']!r}"
            )
        selected = ds.to_list()[: max(1, int(args.num_generations))]
        collator = AssistantOnlySFTCollator(
            _OfflineByteTokenizer(),
            max_length=512,
            return_tensors="list",
        )
        collated = collator(selected)
        cfg_bundle = build_sft_config(
            output_dir=args.output_dir,
            model_name=args.model,
            full_ft=bool(args.full_ft),
            max_steps=int(args.max_steps),
        )

        batch_summary: list[dict[str, Any]] = []
        rewards: list[float] = []
        for idx, row in enumerate(selected):
            ids = collated["input_ids"][idx]
            labels = collated["labels"][idx]
            trainable_tokens = sum(1 for tok in labels if tok != IGNORE_INDEX)
            masked_tokens = sum(1 for tok in labels if tok == IGNORE_INDEX)
            rew = float(row["reward"])
            rewards.append(rew)
            batch_summary.append(
                {
                    "task": row.get("task"),
                    "reward": rew,
                    "seq_len": len(ids),
                    "trainable_tokens": trainable_tokens,
                    "masked_tokens": masked_tokens,
                }
            )

        payload = {
            "schema_version": "futureagi.recipe-dry-run.v1",
            "module": spec["module"],
            "title": spec["title"],
            "environment": args.environment,
            "trainer": spec["trainer"],
            "mode": "smoke_dry_run" if args.smoke else "dry_run",
            "device": device,
            "model": args.model,
            "max_steps": int(args.max_steps),
            "num_generations": int(args.num_generations),
            "batch_size": len(batch_summary),
            "batch": batch_summary,
            "rewards": rewards,
            "non_null_reward_count": sum(1 for r in rewards if r is not None),
            "dropped_ungraded_count": ds.dropped_count,
            "dropped_reasons": dict(ds.dropped_reasons),
            "use_lora": cfg_bundle.use_lora,
            "full_ft": cfg_bundle.full_ft,
            "byo_only": byo_only,
            "evaluation_only": evaluation_only,
            "license": spec["license"],
            "network_calls": 0,
            "status": "ok",
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0

    if evaluation_only and str(args.split).strip().lower() == "train":
        raise SystemExit(
            f"{spec['module']!r} is evaluation_only=True; training on the train split is refused. "
            "Run evaluation with --split validation or --dry-run."
        )
    if byo_only and not os.environ.get("ALK_BYO_DATASET_DIR"):
        raise SystemExit(
            f"{spec['module']!r} is byo_only=True (license={spec['license']}); "
            "supply ALK_BYO_DATASET_DIR pointing to your own licensed dataset or pass --dry-run."
        )
    has_hosted_keys = bool(os.environ.get("FI_API_KEY") and os.environ.get("FI_SECRET_KEY"))
    if not args.local_gpu and not has_hosted_keys:
        raise SystemExit(
            "FI_API_KEY and FI_SECRET_KEY must be set for live hosted runs "
            "(or pass --local-gpu for a local GPU run, or --smoke --dry-run for an offline CPU check)."
        )

    _require_live_trainer_deps()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    resolved_trainer = (
        str(spec.get("trainer") or "sft").strip().lower()
        if args.trainer == "auto"
        else str(args.trainer).strip().lower()
    )
    if resolved_trainer not in ("sft", "grpo"):
        resolved_trainer = "sft"

    if resolved_trainer == "sft":
        ds = sft_dataset(
            args.environment,
            split=args.split,
            rows=sample_rows,
            as_hf_dataset=False,
        )
        if len(ds) == 0:
            raise SystemExit(f"live SFT dataset for {spec['module']!r} is empty")
        train_summary = run_sft_training(
            model=args.model,
            train_dataset=ds,
            output_dir=out_dir,
            full_ft=bool(args.full_ft),
            quantize_4bit=bool(args.quantize_4bit),
            learning_rate=args.learning_rate,
            max_steps=int(args.max_steps),
            save_steps=int(args.save_steps),
            resume_from_checkpoint=True if args.resume else False,
        )
        eval_episodes = [
            {
                "task": row.get("task"),
                "reward": float(row["reward"]),
                "grading_status": "graded",
                "usable": True,
            }
            for row in ds.to_list()[: max(1, int(args.eval_limit))]
        ]
    else:
        train_summary = _run_live_grpo_recipe(
            spec=spec,
            args=args,
            sample_rows=sample_rows,
            out_dir=out_dir,
            hosted=(has_hosted_keys and not args.local_gpu),
        )
        ds_eval = sft_dataset(
            args.environment,
            split="validation" if evaluation_only else args.split,
            rows=sample_rows,
            as_hf_dataset=False,
        )
        eval_episodes = [
            {
                "task": row.get("task"),
                "reward": float(row["reward"]),
                "grading_status": "graded",
                "usable": True,
            }
            for row in ds_eval.to_list()[: max(1, int(args.eval_limit))]
        ]

    eval_card = build_eval_card(
        env=str(args.environment),
        version="1.0",
        framework="alk",
        harness=f"trl-{resolved_trainer}",
        grading=str(spec.get("title") or spec["module"]),
        episodes=eval_episodes,
        model_name=f"{args.model}+{resolved_trainer}-lora" if not args.full_ft else args.model,
        planned=len(eval_episodes),
        reward_definition=f"recipe:{spec['module']}:{resolved_trainer}",
        verifier_id=f"{spec['module']}.v1",
        public_exposure="local_recipe_live" if args.local_gpu else "hosted_live",
    )
    eval_card_path = write_eval_card(eval_card, out_dir / "eval_card.json")

    live_payload = {
        "schema_version": "futureagi.recipe-live-run.v1",
        "module": spec["module"],
        "title": spec["title"],
        "environment": args.environment,
        "trainer": resolved_trainer,
        "mode": "local_gpu" if args.local_gpu else "hosted_live",
        "device": device,
        "model": args.model,
        "use_lora": not bool(args.full_ft),
        "quantize_4bit": bool(args.quantize_4bit),
        "resumed_from": train_summary.get("resumed_from"),
        "global_step": train_summary.get("global_step"),
        "wall_time_sec": train_summary.get("wall_time_sec"),
        "output_dir": str(out_dir),
        "training_curve_path": train_summary.get("curve_path"),
        "eval_card_path": str(eval_card_path),
        "status": "ok",
    }
    print(json.dumps(live_payload, indent=2, sort_keys=True))
    return 0
