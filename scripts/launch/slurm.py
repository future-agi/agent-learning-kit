"""Dry-run Slurm job launcher for ALK training recipes (C11).

Renders a Slurm job specification (image, command, secrets placeholders, hardware
partition/GPU/CPU/memory flags, and an ``sbatch`` script) from any
``examples/recipes/<module>/recipe.json`` and prints it without making any network
or ``sbatch`` calls.

Passing ``--submit`` is refused unless ``ALK_LAUNCH_CONFIRM=1`` is explicitly set in
the environment.

Usage::

    python scripts/launch/slurm.py --recipe examples/recipes/retro_env/recipe.json
    python scripts/launch/slurm.py --recipe designworld --format sbatch
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
RECIPES_DIR = REPO_ROOT / "examples" / "recipes"
CONFIRM_ENV_VAR = "ALK_LAUNCH_CONFIRM"

_SLURM_SAFE_HEADER_RE = re.compile(r"^[A-Za-z0-9._:/+-]+$")
_SHELL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validate_slurm_header(field_name: str, value: Any) -> str:
    """Reject newlines, control chars, whitespace, and shell metacharacters in #SBATCH fields."""
    if value is None or isinstance(value, bool):
        raise ValueError(f"invalid SLURM header {field_name!r}: {value!r}")
    text = str(value)
    if not text or not _SLURM_SAFE_HEADER_RE.fullmatch(text):
        raise ValueError(
            f"unsafe SLURM header value for {field_name!r}: {text!r} "
            "(newlines, whitespace, and shell metacharacters are forbidden)"
        )
    return text


def _validate_positive_int(field_name: str, value: Any, *, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"SLURM header {field_name!r} must be an integer, got {value!r}")
    if (allow_zero and value < 0) or (not allow_zero and value <= 0):
        raise ValueError(f"SLURM header {field_name!r} out of range: {value!r}")
    return value


def _validate_shell_ident(field_name: str, value: Any) -> str:
    text = str(value)
    if not _SHELL_IDENT_RE.fullmatch(text):
        raise ValueError(f"unsafe shell identifier for {field_name!r}: {text!r}")
    return text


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


def _duration_to_slurm_time(raw: str) -> str:
    text = str(raw or "4h").strip().lower()
    if ":" in text:
        return text
    if text.endswith("h") and text[:-1].isdigit():
        return f"{int(text[:-1]):02d}:00:00"
    if text.endswith("m") and text[:-1].isdigit():
        mins = int(text[:-1])
        return f"{mins // 60:02d}:{mins % 60:02d}:00"
    return "04:00:00"


def _render_sbatch_body(
    spec: Mapping[str, Any], *, required_env_names: Sequence[str] = ()
) -> str:
    """Render an ``sbatch`` script from non-sensitive Slurm spec fields."""
    job_name = _validate_slurm_header("job_name", spec.get("job_name"))
    partition = _validate_slurm_header("partition", spec.get("partition"))
    cpus = _validate_positive_int("cpus_per_task", spec.get("cpus_per_task"), allow_zero=False)
    mem = _validate_slurm_header("mem", spec.get("mem"))
    time_str = _validate_slurm_header("time", spec.get("time"))
    raw_gpus = spec.get("gpus")
    gpus = _validate_positive_int("gpus", 0 if raw_gpus is None else raw_gpus, allow_zero=True)

    lines = [
        "#!/usr/bin/env bash",
        f"#SBATCH --job-name={job_name}",
        f"#SBATCH --partition={partition}",
        f"#SBATCH --cpus-per-task={cpus}",
        f"#SBATCH --mem={mem}",
        f"#SBATCH --time={time_str}",
    ]
    if gpus > 0:
        lines.append(f"#SBATCH --gres=gpu:{gpus}")
    lines.extend(
        [
            "#SBATCH --output=logs/%x-%j.out",
            "",
            "set -euo pipefail",
            "",
            "# Required environment variables (populated from caller environment, never embedded):",
        ]
    )
    for var_name in required_env_names:
        ident = _validate_shell_ident("required_env", var_name)
        lines.append(f': "${{{ident}:?must set {ident} before submitting}}"')
    lines.append("")
    for env_name, env_val in (spec.get("env") or {}).items():
        ident = _validate_shell_ident("env", env_name)
        lines.append(f"export {ident}={shlex.quote(str(env_val))}")
    cmd_args = [str(arg) for arg in spec["command"]]
    if any("\x00" in a for a in cmd_args):
        raise ValueError("NUL byte forbidden in SLURM command arguments")
    cmd_str = " ".join(shlex.quote(arg) for arg in cmd_args)
    image_str = str(spec["image"])
    if "\x00" in image_str:
        raise ValueError("NUL byte forbidden in SLURM container image")
    lines.extend(
        [
            "",
            f"CONTAINER_IMAGE={shlex.quote(image_str)}",
            f'srun --container-image="$CONTAINER_IMAGE" {cmd_str}',
            "",
        ]
    )
    return "\n".join(lines)


def render_sbatch_script(spec: Mapping[str, Any]) -> str:
    """Render a runnable ``sbatch`` script from a Slurm job spec dict (never embeds values)."""
    env_var_names = list((spec.get("secrets") or {}).keys())
    return _render_sbatch_body(spec, required_env_names=env_var_names)


def _build_slurm_job_base_spec(
    recipe: Mapping[str, Any],
    *,
    smoke: bool = False,
    partition: str | None = None,
    gpus: int | None = None,
    cpus_per_task: int | None = None,
    mem: str | None = None,
    time_limit: str | None = None,
    image: str | None = None,
    job_name: str | None = None,
    model: str | None = None,
    max_steps: int | None = None,
    num_generations: int | None = None,
    full_ft: bool = False,
) -> dict[str, Any]:
    """Render the non-sensitive fields of a Slurm job specification."""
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
    resolved_partition = partition or ("cpu" if smoke else str(hw.get("slurm_partition") or "gpu"))
    resolved_gpus = (
        int(gpus) if gpus is not None else (0 if smoke else int(hw.get("slurm_gpus", 1)))
    )
    resolved_cpus = (
        int(cpus_per_task)
        if cpus_per_task is not None
        else (2 if smoke else int(hw.get("slurm_cpus_per_task", 8)))
    )
    resolved_mem = mem or ("8G" if smoke else str(hw.get("slurm_mem") or "64G"))
    resolved_time = (
        _duration_to_slurm_time(time_limit)
        if time_limit is not None
        else ("00:30:00" if smoke else _duration_to_slurm_time(str(hw.get("timeout") or "4h")))
    )
    resolved_image = image or str(recipe.get("image") or "ghcr.io/future-agi/alk-trainer:latest")
    resolved_job_name = job_name or f"alk-{recipe['module']}"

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
        "schema_version": "futureagi.slurm-job-spec.v1",
        "launcher": "slurm",
        "dry_run": True,
        "module": str(recipe["module"]),
        "title": str(recipe.get("title") or recipe["module"]),
        "environment": str(recipe["environment"]),
        "trainer": str(recipe.get("trainer") or "grpo"),
        "license": str(recipe.get("license") or "UNKNOWN"),
        "byo_only": bool(recipe.get("byo_only", False)),
        "evaluation_only": bool(recipe.get("evaluation_only", False)),
        "job_name": resolved_job_name,
        "image": resolved_image,
        "partition": resolved_partition,
        "gpus": resolved_gpus,
        "cpus_per_task": resolved_cpus,
        "mem": resolved_mem,
        "time": resolved_time,
        "hardware_flavour": f"{resolved_partition}:gpu={resolved_gpus}:cpu={resolved_cpus}:mem={resolved_mem}",
        "command": command,
        "env": {
            "ALK_RECIPE_MODULE": str(recipe["module"]),
            "ALK_ENVIRONMENT": str(recipe["environment"]),
            "ALK_MODEL": resolved_model,
            "ALK_SMOKE": "1" if smoke else "0",
        },
    }


def render_slurm_job_spec(
    recipe: Mapping[str, Any],
    *,
    smoke: bool = False,
    partition: str | None = None,
    gpus: int | None = None,
    cpus_per_task: int | None = None,
    mem: str | None = None,
    time_limit: str | None = None,
    image: str | None = None,
    job_name: str | None = None,
    model: str | None = None,
    max_steps: int | None = None,
    num_generations: int | None = None,
    full_ft: bool = False,
) -> dict[str, Any]:
    """Render a zero-network Slurm job specification from a ``recipe.json`` dict."""
    spec = _build_slurm_job_base_spec(
        recipe,
        smoke=smoke,
        partition=partition,
        gpus=gpus,
        cpus_per_task=cpus_per_task,
        mem=mem,
        time_limit=time_limit,
        image=image,
        job_name=job_name,
        model=model,
        max_steps=max_steps,
        num_generations=num_generations,
        full_ft=full_ft,
    )
    required_vars = list(
        recipe.get("required_secrets") or ("FI_API_KEY", "FI_SECRET_KEY", "HF_TOKEN")
    )
    spec["secrets"] = {name: f"${{{name}}}" for name in required_vars}
    spec["sbatch_script"] = render_sbatch_script(spec)
    return spec


def require_submit_confirmation(env: Mapping[str, str] | None = None) -> None:
    source = os.environ if env is None else env
    if source.get(CONFIRM_ENV_VAR) != "1":
        raise LaunchRefusedError(
            f"Refusing to submit Slurm job: set {CONFIRM_ENV_VAR}=1 to allow --submit "
            "(dry-run is the default and invokes neither sbatch nor any network call)."
        )


def submit_slurm_job(
    spec: Mapping[str, Any], *, env: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Submit a rendered Slurm script via ``sbatch`` (gated by ``ALK_LAUNCH_CONFIRM=1``)."""
    require_submit_confirmation(env)
    script = str(spec.get("sbatch_script") or render_sbatch_script(spec))
    proc = subprocess.run(
        ["sbatch"],
        input=script,
        text=True,
        capture_output=True,
        check=True,
    )
    return {"stdout": proc.stdout.strip(), "stderr": proc.stderr.strip(), "dry_run": False}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render (dry-run) or submit a Slurm job spec from an ALK recipe.json."
    )
    parser.add_argument(
        "--recipe",
        required=True,
        help="Path to examples/recipes/<module>/recipe.json or module name.",
    )
    parser.add_argument("--smoke", action="store_true", help="Render CPU smoke settings.")
    parser.add_argument("--partition", default=None, help="Override Slurm partition.")
    parser.add_argument("--gpus", type=int, default=None, help="Override GPU count.")
    parser.add_argument("--cpus-per-task", type=int, default=None, help="Override CPUs per task.")
    parser.add_argument("--mem", default=None, help="Override memory allocation (e.g. 64G).")
    parser.add_argument("--time", default=None, help="Override walltime (e.g. 4h or 04:00:00).")
    parser.add_argument("--image", default=None, help="Override container image.")
    parser.add_argument("--job-name", default=None, help="Override Slurm job name.")
    parser.add_argument("--model", default=None, help="Override base model id.")
    parser.add_argument("--max-steps", type=int, default=None, help="Override max steps.")
    parser.add_argument("--num-generations", type=int, default=None, help="Override generations.")
    parser.add_argument("--full-ft", action="store_true", help="Pass --full-ft to recipe.")
    parser.add_argument(
        "--format",
        choices=("json", "sbatch"),
        default="json",
        help="Output format for dry-run rendering (default: json).",
    )
    parser.add_argument(
        "--submit",
        action="store_true",
        help=f"Submit job via sbatch (REFUSED unless {CONFIRM_ENV_VAR}=1).",
    )
    args = parser.parse_args(argv)

    recipe = load_recipe(args.recipe)
    if args.submit:
        spec = render_slurm_job_spec(
            recipe,
            smoke=bool(args.smoke),
            partition=args.partition,
            gpus=args.gpus,
            cpus_per_task=args.cpus_per_task,
            mem=args.mem,
            time_limit=args.time,
            image=args.image,
            job_name=args.job_name,
            model=args.model,
            max_steps=args.max_steps,
            num_generations=args.num_generations,
            full_ft=bool(args.full_ft),
        )
        try:
            result = submit_slurm_job(spec)
        except LaunchRefusedError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0

    preview = _build_slurm_job_base_spec(
        recipe,
        smoke=bool(args.smoke),
        partition=args.partition,
        gpus=args.gpus,
        cpus_per_task=args.cpus_per_task,
        mem=args.mem,
        time_limit=args.time,
        image=args.image,
        job_name=args.job_name,
        model=args.model,
        max_steps=args.max_steps,
        num_generations=args.num_generations,
        full_ft=bool(args.full_ft),
    )
    preview_script = _render_sbatch_body(preview)
    if args.format == "sbatch":
        print(preview_script, end="")
    else:
        preview["sbatch_script"] = preview_script
        preview["secrets_redacted"] = True
        print(json.dumps(preview, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
