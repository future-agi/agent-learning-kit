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

from fi.alk.trainer_adapters.trl_sft import (  # noqa: E402
    IGNORE_INDEX,
    AssistantOnlySFTCollator,
    build_sft_config,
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
    return parser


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
    if not (os.environ.get("FI_API_KEY") and os.environ.get("FI_SECRET_KEY")):
        raise SystemExit(
            "FI_API_KEY and FI_SECRET_KEY must be set for live hosted runs "
            "(or pass --smoke --dry-run for an offline CPU check)."
        )
    raise SystemExit(
        f"Live launch for {spec['module']!r} requires optional trainer extras "
        "(pip install 'fi-agent-learning-kit[trainer-trl,trainer-sft]') and a GPU node; "
        "render a cluster job spec via scripts/launch/hf_jobs.py or scripts/launch/slurm.py."
    )
