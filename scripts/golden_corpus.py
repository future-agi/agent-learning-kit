#!/usr/bin/env python3
"""Generate or verify the monotonic-gate golden corpus snapshot.

Usage:
    uv run python scripts/golden_corpus.py --check
    uv run python scripts/golden_corpus.py --write
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import json
import os
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
HARNESS_TESTS_ROOT = REPO_ROOT / "tests" / "harness"
if str(HARNESS_TESTS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_TESTS_ROOT))

from golden.cases import CASES  # noqa: E402
from golden.runner import run_case  # noqa: E402

EXPECTED_PATH = REPO_ROOT / "tests" / "harness" / "golden" / "expected.json"


@contextlib.contextmanager
def _feature_mode(*, force_off: bool) -> Iterator[None]:
    prev_force_off = os.environ.get("ALK_FEATURES_FORCE_OFF")
    prev_all = os.environ.get("ALK_FEATURES_ALL")
    if force_off:
        os.environ["ALK_FEATURES_FORCE_OFF"] = "1"
        os.environ.pop("ALK_FEATURES_ALL", None)
    else:
        os.environ.pop("ALK_FEATURES_FORCE_OFF", None)
        os.environ["ALK_FEATURES_ALL"] = "1"
    try:
        yield
    finally:
        if prev_force_off is None:
            os.environ.pop("ALK_FEATURES_FORCE_OFF", None)
        else:
            os.environ["ALK_FEATURES_FORCE_OFF"] = prev_force_off
        if prev_all is None:
            os.environ.pop("ALK_FEATURES_ALL", None)
        else:
            os.environ["ALK_FEATURES_ALL"] = prev_all


def compute_expected() -> dict[str, Any]:
    results: dict[str, Any] = {}
    for case in CASES:
        if case.name in results:
            raise ValueError(f"duplicate golden case name: {case.name}")
        with tempfile.TemporaryDirectory(prefix=f"alk-golden-{case.name}-") as raw:
            results[case.name] = run_case(case, Path(raw))
    return results


def render_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check or regenerate tests/harness/golden/expected.json."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--check",
        action="store_true",
        help="Verify expected.json matches current output with flags off and flags on (exit 1 on any diff).",
    )
    mode.add_argument(
        "--write",
        action="store_true",
        help="Regenerate tests/harness/golden/expected.json.",
    )
    args = parser.parse_args(argv)

    if args.write:
        # Always snapshot with features forced off so a developer's exported
        # ALK_FEATURES_ALL=1 cannot silently pollute expected.json.
        with _feature_mode(force_off=True):
            actual_text = render_json(compute_expected())
        EXPECTED_PATH.parent.mkdir(parents=True, exist_ok=True)
        EXPECTED_PATH.write_text(actual_text, encoding="utf-8")
        print(f"wrote {EXPECTED_PATH.relative_to(REPO_ROOT)} ({len(CASES)} cases)")
        return 0

    if not EXPECTED_PATH.is_file():
        print(
            f"missing {EXPECTED_PATH.relative_to(REPO_ROOT)}; run with --write",
            file=sys.stderr,
        )
        return 1

    expected_text = EXPECTED_PATH.read_text(encoding="utf-8")
    for label, force_off in (("flags_off", True), ("flags_on", False)):
        with _feature_mode(force_off=force_off):
            actual_text = render_json(compute_expected())
        if actual_text != expected_text:
            diff = difflib.unified_diff(
                expected_text.splitlines(keepends=True),
                actual_text.splitlines(keepends=True),
                fromfile=str(EXPECTED_PATH.relative_to(REPO_ROOT)),
                tofile=f"<actual:{label}>",
            )
            sys.stdout.writelines(diff)
            return 1

    print(
        f"ok: {EXPECTED_PATH.relative_to(REPO_ROOT)} "
        f"({len(CASES)} cases, flags_off and flags_on)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
