"""Guest and CLI entrypoint for certifying an environment package.

Invocation:
    python -m fi.alk.harness.env_certify --package P [--base B] --output O

Calls the same ``fi.alk.envkit.certify.certify_package`` function used locally and never
reads any model API key. Exits 0 (certified), 1 (rejected), 2 (bad input), or 3 (unmeasured).
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Sequence
from pathlib import Path

from fi.alk.envkit.certify import (
    DEFAULT_REFERENCE_RUNS,
    EXIT_BAD_INPUT,
    MAX_SAMPLE_TASKS,
    certify_package,
)

__all__ = ["build_parser", "main"]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fi.alk.harness.env_certify",
        description="Certify an ALK environment package and emit futureagi.env-certification.v1.",
    )
    parser.add_argument(
        "--package",
        type=Path,
        required=True,
        help="Path to the environment package directory or packed .tar.gz archive.",
    )
    parser.add_argument(
        "--base",
        type=Path,
        default=None,
        help="Optional path to the base package directory or archive for forks.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Directory where certificate.json and certified release archives are written.",
    )
    parser.add_argument(
        "--hosted",
        action="store_true",
        help="Enforce hosted certification rules (namespace isolation and hosted licence policy).",
    )
    parser.add_argument(
        "--expected-digest",
        default=None,
        help="Optional claimed package digest (sha256:...) to verify against.",
    )
    parser.add_argument(
        "--postgres-dsn",
        default=None,
        help="Optional PostgreSQL DSN for proving release_pair suites on PostgreSQL.",
    )
    parser.add_argument(
        "--max-sample",
        type=int,
        default=MAX_SAMPLE_TASKS,
        help=(
            f"Maximum tasks sampled per certification "
            f"(enforced policy: must be {MAX_SAMPLE_TASKS})."
        ),
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=DEFAULT_REFERENCE_RUNS,
        help=(
            f"Reference runs per sampled task "
            f"(enforced policy: minimum {DEFAULT_REFERENCE_RUNS})."
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        if isinstance(code, int):
            return code
        return EXIT_BAD_INPUT

    postgres_dsn = (
        args.postgres_dsn
        if args.postgres_dsn is not None
        else (os.environ.get("ALK_RELEASE_POSTGRES_DSN") or None)
    )
    result = certify_package(
        args.package,
        output_dir=args.output,
        base=args.base,
        hosted=args.hosted,
        max_sample=args.max_sample,
        reference_runs=args.runs,
        postgres_dsn=postgres_dsn,
        expected_digest=args.expected_digest,
    )
    print(
        json.dumps(result.certificate, indent=2, sort_keys=True, ensure_ascii=False),
        flush=True,
    )
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
