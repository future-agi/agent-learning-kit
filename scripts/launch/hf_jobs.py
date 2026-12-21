"""Dry-run Hugging Face Jobs launcher for ALK training recipes (C11).

Renders a Hugging Face Jobs specification (image, command, secrets placeholders,
hardware flavour) from any ``examples/recipes/<module>/recipe.json`` and prints it
without making any network calls.

Passing ``--submit`` is refused unless ``ALK_LAUNCH_CONFIRM=1`` is explicitly set in
the environment.

Usage::

    python scripts/launch/hf_jobs.py --recipe examples/recipes/retro_env/recipe.json
    python scripts/launch/hf_jobs.py --recipe designworld --smoke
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
RECIPES_DIR = REPO_ROOT / "examples" / "recipes"
CONFIRM_ENV_VAR = "ALK_LAUNCH_CONFIRM"


class LaunchRefusedError(RuntimeError):
    """Raised when ``--submit`` is requested without explicit confirmation."""


def resolve_recipe_path(recipe_arg: str | Path) -> Path:
    candidate = Path(recipe_arg)
    if candidate.is_file():
        return candidate.resolve()
    if candidate.is_dir() and (candidate / "recipe.json").is_file():
        return (candidate / "recipe.json").resolve()
    by_module = RECIPES_DIR / str(recipe_arg) / "recipe.json"
    if by_module.is_file():
        return by_module.resolve()
    raise FileNotFoundError(f"recipe.json not found for {recipe_arg!r}")


def load_recipe(recipe_arg: str | Path) -> dict[str, Any]:
    path = resolve_recipe_path(recipe_arg)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "module" not in data or "entrypoint" not in data:
        raise ValueError(f"invalid recipe.json at {path}")
    return data


def _build_hf_job_base_spec(
    recipe: Mapping[str, Any],
    *,
    smoke: bool = False,
    flavor: str | None = None,
    image: str | None = None,
    timeout: str | None = None,
    namespace: str | None = None,
    model: str | None = None,
    max_steps: int | None = None,
    num_generations: int | None = None,
    full_ft: bool = False,
) -> dict[str, Any]:
    """Render the non-sensitive fields of a Hugging Face Jobs spec."""
    hw = recipe.get("hardware") or {}
    defaults = recipe.get("default_args") or {}
    smoke_args = recipe.get("smoke_args") or {}

    resolved_model = model or (
        str(smoke_args.get("model") or "HuggingFaceTB/SmolLM2-135M")
        if smoke
        else str(recipe.get("default_model") or "HuggingFaceTB/SmolLM2-135M")
    )
    resolved_steps = (
        int(max_steps)
        if max_steps is not None
        else int(smoke_args.get("max_steps", 1) if smoke else defaults.get("max_steps", 100))
    )
    resolved_gens = (
        int(num_generations)
        if num_generations is not None
        else int(
            smoke_args.get("num_generations", 2) if smoke else defaults.get("num_generations", 4)
        )
    )
    resolved_flavor = flavor or str(
        hw.get("hf_jobs_smoke_flavor", "cpu-basic")
        if smoke
        else hw.get("hf_jobs_flavor", "a10g-large")
    )
    resolved_image = image or str(recipe.get("image") or "ghcr.io/future-agi/alk-trainer:latest")
    resolved_timeout = timeout or ("30m" if smoke else str(hw.get("timeout") or "4h"))
    resolved_namespace = namespace or "${HF_JOBS_NAMESPACE}"

    command = [
        "python",
        str(recipe["entrypoint"]),
        "--environment",
        str(recipe["environment"]),
        "--model",
        resolved_model,
        "--max-steps",
        str(resolved_steps),
        "--num-generations",
        str(resolved_gens),
    ]
    if smoke:
        command.append("--smoke")
    if full_ft:
        command.append("--full-ft")

    return {
        "schema_version": "futureagi.hf-job-spec.v1",
        "launcher": "hf_jobs",
        "dry_run": True,
        "module": str(recipe["module"]),
        "title": str(recipe.get("title") or recipe["module"]),
        "environment": str(recipe["environment"]),
        "trainer": str(recipe.get("trainer") or "grpo"),
        "license": str(recipe.get("license") or "UNKNOWN"),
        "byo_only": bool(recipe.get("byo_only", False)),
        "evaluation_only": bool(recipe.get("evaluation_only", False)),
        "namespace": resolved_namespace,
        "image": resolved_image,
        "flavor": resolved_flavor,
        "timeout": resolved_timeout,
        "command": command,
        "env": {
            "ALK_RECIPE_MODULE": str(recipe["module"]),
            "ALK_ENVIRONMENT": str(recipe["environment"]),
            "ALK_MODEL": resolved_model,
            "ALK_SMOKE": "1" if smoke else "0",
        },
        "labels": {
            "project": "futureagi-alk",
            "module": str(recipe["module"]),
            "trainer": str(recipe.get("trainer") or "grpo"),
        },
    }


def render_hf_job_spec(
    recipe: Mapping[str, Any],
    *,
    smoke: bool = False,
    flavor: str | None = None,
    image: str | None = None,
    timeout: str | None = None,
    namespace: str | None = None,
    model: str | None = None,
    max_steps: int | None = None,
    num_generations: int | None = None,
    full_ft: bool = False,
) -> dict[str, Any]:
    """Render a zero-network Hugging Face Jobs spec from a ``recipe.json`` dict."""
    spec = _build_hf_job_base_spec(
        recipe,
        smoke=smoke,
        flavor=flavor,
        image=image,
        timeout=timeout,
        namespace=namespace,
        model=model,
        max_steps=max_steps,
        num_generations=num_generations,
        full_ft=full_ft,
    )
    required_vars = list(
        recipe.get("required_secrets") or ("FI_API_KEY", "FI_SECRET_KEY", "HF_TOKEN")
    )
    spec["secrets"] = {name: f"${{{name}}}" for name in required_vars}
    return spec


def require_submit_confirmation(env: Mapping[str, str] | None = None) -> None:
    source = os.environ if env is None else env
    if source.get(CONFIRM_ENV_VAR) != "1":
        raise LaunchRefusedError(
            f"Refusing to submit Hugging Face Job: set {CONFIRM_ENV_VAR}=1 to allow --submit "
            "(dry-run is the default and makes zero network calls)."
        )


def submit_hf_job(spec: Mapping[str, Any], *, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Submit a rendered spec to Hugging Face Jobs (gated by ``ALK_LAUNCH_CONFIRM=1``)."""
    require_submit_confirmation(env)
    from huggingface_hub import HfApi  # type: ignore[import-not-found]

    source = os.environ if env is None else env
    token = source.get("HF_TOKEN")
    if not token:
        raise LaunchRefusedError("HF_TOKEN must be set in the environment when --submit is confirmed.")
    resolved_secrets = {
        key: source[key]
        for key in (spec.get("secrets") or {})
        if key in source and source[key]
    }
    api = HfApi(token=token)
    job = api.run_job(
        image=str(spec["image"]),
        command=list(spec["command"]),
        env=dict(spec.get("env") or {}),
        secrets=resolved_secrets,
        flavor=str(spec["flavor"]),
        timeout=str(spec["timeout"]),
        namespace=None if str(spec.get("namespace", "")).startswith("${") else str(spec["namespace"]),
        labels=dict(spec.get("labels") or {}),
    )
    return {"job_id": getattr(job, "id", None), "url": getattr(job, "url", None), "dry_run": False}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render (dry-run) or submit a Hugging Face Job spec from an ALK recipe.json."
    )
    parser.add_argument(
        "--recipe",
        required=True,
        help="Path to examples/recipes/<module>/recipe.json or module name.",
    )
    parser.add_argument("--smoke", action="store_true", help="Render CPU smoke settings.")
    parser.add_argument("--flavor", default=None, help="Override HF Jobs hardware flavour.")
    parser.add_argument("--image", default=None, help="Override container image.")
    parser.add_argument("--timeout", default=None, help="Override job timeout (e.g. 4h).")
    parser.add_argument("--namespace", default=None, help="Override HF Jobs namespace.")
    parser.add_argument("--model", default=None, help="Override base model id.")
    parser.add_argument("--max-steps", type=int, default=None, help="Override max steps.")
    parser.add_argument("--num-generations", type=int, default=None, help="Override generations.")
    parser.add_argument("--full-ft", action="store_true", help="Pass --full-ft to recipe.")
    parser.add_argument(
        "--submit",
        action="store_true",
        help=f"Submit job to HF Jobs (REFUSED unless {CONFIRM_ENV_VAR}=1).",
    )
    args = parser.parse_args(argv)

    recipe = load_recipe(args.recipe)
    if args.submit:
        spec = render_hf_job_spec(
            recipe,
            smoke=bool(args.smoke),
            flavor=args.flavor,
            image=args.image,
            timeout=args.timeout,
            namespace=args.namespace,
            model=args.model,
            max_steps=args.max_steps,
            num_generations=args.num_generations,
            full_ft=bool(args.full_ft),
        )
        try:
            result = submit_hf_job(spec)
        except LaunchRefusedError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0

    preview = _build_hf_job_base_spec(
        recipe,
        smoke=bool(args.smoke),
        flavor=args.flavor,
        image=args.image,
        timeout=args.timeout,
        namespace=args.namespace,
        model=args.model,
        max_steps=args.max_steps,
        num_generations=args.num_generations,
        full_ft=bool(args.full_ft),
    )
    preview["secrets_redacted"] = True
    print(json.dumps(preview, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
