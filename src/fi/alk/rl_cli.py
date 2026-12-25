"""``alk rl``: the RL training calls of ``fi.alk.trainer`` from a shell.

Every command prints the service's answer as JSON on stdout, so it pipes into ``jq``. Keys come
from ``FI_API_KEY`` and ``FI_SECRET_KEY``. A model endpoint's key is never an argument: name the
environment variable that holds it with ``--policy-api-key-env`` (default ``FI_POLICY_API_KEY``),
so it stays out of shell history and process listings.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from typing import Any

import requests

from . import trainer

_POLICY_KEY_ENV = "FI_POLICY_API_KEY"


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--base-url",
        default=None,
        help="The RL address, when it is not the configured Future AGI one.",
    )
    policy = argparse.ArgumentParser(add_help=False)
    policy.add_argument("--policy-base-url", help="Your model's OpenAI-compatible https address.")
    policy.add_argument(
        "--policy-api-key-env",
        default=_POLICY_KEY_ENV,
        help=f"The environment variable holding your model endpoint's key (default {_POLICY_KEY_ENV}).",
    )
    policy.add_argument("--policy-model", default=None, help="The model name your endpoint serves.")

    parser = argparse.ArgumentParser(
        prog="alk rl",
        description="Train a model against a hosted Future AGI environment: check a key, list "
        "tasks, start and read runs, and score a checkpoint on the held-out test split.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p = sub.add_parser("check-key", parents=[common], help="What this key can train on; spends nothing.")
    p.add_argument("environment", nargs="?", default=None)

    sub.add_parser("environments", parents=[common], help="The environments this key may train on.")

    p = sub.add_parser("tasks", parents=[common], help="The train task handles of an environment.")
    p.add_argument("environment")

    p = sub.add_parser("sessions", parents=[common], help="Your latest episodes, newest first.")
    p.add_argument("--env", dest="environment", default=None)

    p = sub.add_parser("session", parents=[common], help="One episode's record, with its moves.")
    p.add_argument("session_id")

    p = sub.add_parser("runs", parents=[common], help="The hosted runs you started.")
    p.add_argument("--env", dest="environment", default=None)

    p = sub.add_parser("run", parents=[common], help="One hosted run with its episodes and rewards.")
    p.add_argument("run_id")
    p.add_argument("--finished", action="store_true", help="Only episodes that have ended.")
    p.add_argument("--tool-calls", action="store_true", help="Include tool calls in transcripts.")
    p.add_argument("--wait", action="store_true", help="Poll until the run ends.")
    p.add_argument("--timeout", type=float, default=None, help="Seconds to wait with --wait.")

    p = sub.add_parser(
        "start-run",
        parents=[common, policy],
        help="Run the environment's own agent on train tasks, with your model answering its calls.",
    )
    p.add_argument("environment")
    p.add_argument("--policy-url-mode", choices=("header", "path"), default=None)
    p.add_argument("--task", dest="tasks", action="append", default=None, help="A task handle; repeat it.")
    p.add_argument("--trials", type=int, default=1)
    p.add_argument("--parallelism", type=int, default=None)
    p.add_argument(
        "--harness",
        dest="harnesses",
        action="append",
        default=None,
        help="Optional CLI harness name(s) (repeat or comma-separate, or pass JSON {names, max_calls, timeout_seconds, context_tokens}).",
    )
    p.add_argument("--training-run", default=None)
    p.add_argument("--round", type=int, default=None)
    p.add_argument("--checkpoint", default=None)
    p.add_argument("--release-digest", default=None, help="Pin the environment version you trained on.")
    p.add_argument("--idempotency-key", default=None)

    p = sub.add_parser("cancel", parents=[common], help="Stop a hosted run.")
    p.add_argument("run_id")

    p = sub.add_parser(
        "eval-start",
        parents=[common, policy],
        help="Score a checkpoint on the whole held-out test split.",
    )
    p.add_argument("environment")
    p.add_argument("checkpoint_id")
    p.add_argument("--mode", choices=("policy_only", "hosted_agent"), required=True)
    p.add_argument("--trials", type=int, default=1)
    p.add_argument(
        "--harness",
        dest="harnesses",
        action="append",
        default=None,
        help="CLI harness to evaluate (repeat or comma-separate, or pass JSON {names, max_calls, timeout_seconds, context_tokens}).",
    )
    p.add_argument("--training-run", default=None, help="The labelled run this checkpoint came from.")
    p.add_argument("--idempotency-key", default=None)

    p = sub.add_parser("eval", parents=[common], help="One held-out evaluation's counts and pass rate.")
    p.add_argument("evaluation_id")
    p.add_argument("--wait", action="store_true", help="Poll until the evaluation ends.")
    p.add_argument("--timeout", type=float, default=None, help="Seconds to wait with --wait.")

    p = sub.add_parser(
        "eval-card",
        parents=[common],
        help="Build a futureagi.eval-card.v1 JSON or Markdown card from an evaluation and/or local episodes.",
    )
    p.add_argument("--evaluation", dest="evaluation_id", default=None, help="Platform evaluation ID.")
    p.add_argument("--episodes", default=None, help="Optional local JSON/JSONL file of episode records.")
    p.add_argument("--out", default=None, help="Destination file path (.json or .md).")
    p.add_argument("--format", choices=("json", "markdown"), default="json")
    p.add_argument("--env", dest="environment", default="", help="Environment name.")
    p.add_argument("--version", default="1.0", help="Environment version.")
    p.add_argument("--model", dest="model_name", default=None, help="Model or checkpoint label.")
    p.add_argument("--planned", type=int, default=None, help="Planned trial count.")
    p.add_argument("--alk-commit", default="")
    p.add_argument("--platform-commit", default="")
    p.add_argument("--template-reference", default="")
    p.add_argument("--environment-digest", default="")
    p.add_argument("--suite-digest", default="")
    p.add_argument("--reward-definition", default="")
    p.add_argument("--checkpoint-sha256", default="")
    p.add_argument("--verifier-id", default="")
    p.add_argument("--public-exposure", default="held_out_private")

    p = sub.add_parser(
        "finish",
        parents=[common, policy],
        help="Mark a labelled training run finished; with a model endpoint, also score its checkpoint.",
    )
    p.add_argument("environment")
    p.add_argument("training_run")
    p.add_argument("--checkpoint", default=None)
    return parser


def _policy_key(args: argparse.Namespace) -> str:
    """The model endpoint's key, read from the environment variable the caller named."""
    key = os.environ.get(args.policy_api_key_env, "").strip()
    if not key:
        raise trainer.TrainerError(
            f"set {args.policy_api_key_env} to your model endpoint's key, or name another "
            "variable with --policy-api-key-env"
        )
    return key


def _need_policy_url(args: argparse.Namespace) -> str:
    if not args.policy_base_url:
        raise trainer.TrainerError("give --policy-base-url, your model's https address")
    return str(args.policy_base_url)


def _need_policy_model(args: argparse.Namespace) -> str:
    if not args.policy_model:
        raise trainer.TrainerError("give --policy-model with --policy-base-url: the model name your endpoint serves")
    return str(args.policy_model)


def _parse_harness_arg(raw: str) -> dict[str, Any]:
    return _parse_harness_args([raw])


def _parse_harness_args(raw_values: Sequence[str]) -> dict[str, Any]:
    """Build Platform ``RlHarnessSerializer`` payload ``{names, ...}`` from ``--harness`` args."""
    names: list[str] = []
    options: dict[str, Any] = {}
    for raw in raw_values:
        text = str(raw).strip()
        if not text:
            raise trainer.TrainerError("--harness must be non-empty")
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise trainer.TrainerError(f"--harness invalid JSON: {exc}") from exc
            if not isinstance(parsed, dict):
                raise trainer.TrainerError(
                    "--harness JSON must be an object with 'names'"
                )
            try:
                normalized = trainer._normalize_harness_payload(parsed)
            except ValueError as exc:
                raise trainer.TrainerError(f"--harness {exc}") from exc
            for n in normalized["names"]:
                if n not in names:
                    names.append(n)
            for key in ("max_calls", "timeout_seconds", "context_tokens"):
                if key in normalized:
                    options[key] = normalized[key]
        else:
            for part in text.split(","):
                cleaned = part.strip()
                if not cleaned:
                    continue
                if cleaned not in names:
                    names.append(cleaned)
    if not names:
        raise trainer.TrainerError("--harness must specify at least one harness name")
    try:
        return trainer._normalize_harness_payload({"names": names, **options})
    except ValueError as exc:
        raise trainer.TrainerError(f"--harness {exc}") from exc


def _wait_flags(args: argparse.Namespace) -> None:
    if args.timeout is not None and not args.wait:
        raise trainer.TrainerError("--timeout only applies with --wait")


def _dispatch(args: argparse.Namespace, sdk: dict[str, Any]) -> Any:
    command = args.subcommand
    if command == "check-key":
        return trainer.check_key(args.environment, **sdk)
    if command == "environments":
        return trainer.environments(**sdk)
    if command == "tasks":
        return trainer.tasks(args.environment, **sdk)
    if command == "sessions":
        return trainer.sessions(args.environment, **sdk)
    if command == "session":
        return trainer.session_record(args.session_id, **sdk)
    if command == "runs":
        return trainer.runs(args.environment, **sdk)
    if command == "run":
        _wait_flags(args)
        if args.wait:
            run = trainer.wait_for_run(
                args.run_id, timeout=args.timeout, include_tool_calls=args.tool_calls, **sdk
            )
            # A run that failed or was cancelled can end with episodes that never finished.
            if not args.finished:
                return run
        return trainer.run_episodes(
            args.run_id,
            finished=True if args.finished else None,
            include_tool_calls=args.tool_calls,
            **sdk,
        )
    if command == "start-run":
        return trainer.start_run(
            args.environment,
            policy_base_url=_need_policy_url(args),
            policy_api_key=_policy_key(args),
            policy_url_mode=args.policy_url_mode,
            policy_model=args.policy_model,
            tasks=args.tasks,
            trials=args.trials,
            parallelism=args.parallelism,
            harness=_parse_harness_args(args.harnesses) if args.harnesses else None,
            training_run=args.training_run,
            round=args.round,
            checkpoint=args.checkpoint,
            release_digest=args.release_digest,
            idempotency_key=args.idempotency_key,
            **sdk,
        )
    if command == "cancel":
        return trainer.cancel_run(args.run_id, **sdk)
    if command == "eval-start":
        return trainer.start_evaluation(
            args.environment,
            args.checkpoint_id,
            mode=args.mode,
            policy_base_url=_need_policy_url(args),
            policy_api_key=_policy_key(args),
            # The service needs the model name to score a model on its own; a hosted agent declares its own.
            policy_model=_need_policy_model(args) if args.mode == "policy_only" else args.policy_model,
            trials=args.trials,
            harness=_parse_harness_args(args.harnesses) if args.harnesses else None,
            training_run=args.training_run,
            idempotency_key=args.idempotency_key,
            **sdk,
        )
    if command == "eval":
        _wait_flags(args)
        if args.wait:
            return trainer.wait_for_evaluation(args.evaluation_id, timeout=args.timeout, **sdk)
        return trainer.evaluation(args.evaluation_id, **sdk)
    if command == "eval-card":
        from pathlib import Path

        from .harness.eval_card import (
            build_eval_card,
            load_episode_records,
            write_eval_card,
        )

        if not args.evaluation_id and not args.episodes:
            raise trainer.TrainerError("give --evaluation <id> and/or --episodes <path>")
        evaluation_obj = (
            trainer.evaluation(args.evaluation_id, **sdk)
            if args.evaluation_id
            else None
        )
        episode_rows = (
            load_episode_records(Path(args.episodes)) if args.episodes else None
        )
        env_name = args.environment or (
            str(evaluation_obj.get("environment") or "")
            if isinstance(evaluation_obj, dict)
            else ""
        )
        card = build_eval_card(
            env=env_name or "unknown",
            version=args.version,
            evaluation=evaluation_obj if isinstance(evaluation_obj, dict) else None,
            episodes=episode_rows,
            model_name=args.model_name,
            planned=args.planned,
            alk_commit=args.alk_commit,
            platform_commit=args.platform_commit,
            template_reference=args.template_reference,
            environment_digest=args.environment_digest,
            suite_digest=args.suite_digest,
            reward_definition=args.reward_definition,
            checkpoint_sha256=args.checkpoint_sha256,
            verifier_id=args.verifier_id,
            public_exposure=args.public_exposure,
        )
        if args.out:
            write_eval_card(
                card,
                Path(args.out),
                markdown=(args.format == "markdown"),
            )
        return card
    if command == "finish":
        if not args.policy_base_url:
            return trainer.finish_training_run(args.environment, args.training_run, checkpoint=args.checkpoint, **sdk)
        return trainer.finish_training_run(
            args.environment,
            args.training_run,
            checkpoint=args.checkpoint,
            policy_base_url=args.policy_base_url,
            policy_api_key=_policy_key(args),
            policy_model=_need_policy_model(args),
            **sdk,
        )
    raise AssertionError(f"unhandled command {command}")  # pragma: no cover


def main(argv: Sequence[str] | None = None, *, transport: Any = None) -> int:
    """Run one ``alk rl`` command. ``transport`` is for tests; a real call makes its own."""
    args = _parser().parse_args(list(argv) if argv is not None else None)
    sdk: dict[str, Any] = {"base_url": args.base_url}
    if transport is not None:
        sdk["transport"] = transport
    try:
        answer = _dispatch(args, sdk)
    except (trainer.TrainerError, ValueError, TimeoutError, RuntimeError, requests.RequestException) as exc:
        print(f"alk rl: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(answer, indent=2, sort_keys=True, default=str))
    return 0
