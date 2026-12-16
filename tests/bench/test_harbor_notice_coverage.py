"""Vendor-notice coverage & UNVERIFIED license seal refusal tests for Harbor suites."""

from __future__ import annotations

from pathlib import Path

import pytest

from fi.alk.bench._errors import BenchError
from fi.alk.bench.runners._harbor_task import HarborTaskSpec
from fi.alk.bench.runners.harbor_bundle import (
    HARBOR_SUITE_CONFIGS,
    HarborBundleTaskRunner,
)

NOTICE_PATH = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "fi"
    / "alk"
    / "bench"
    / "runners"
    / "HARBOR_SUITES_NOTICE.md"
)


def test_every_harbor_suite_config_has_notice_stanza_and_license() -> None:
    assert NOTICE_PATH.is_file(), f"missing {NOTICE_PATH}"
    text = NOTICE_PATH.read_text(encoding="utf-8")

    for suite_id, cfg in HARBOR_SUITE_CONFIGS.items():
        heading = f"## `{suite_id}`"
        assert heading in text, f"HARBOR_SUITES_NOTICE.md is missing stanza for {suite_id!r}"
        section = text.split(heading, 1)[1].split("\n## ", 1)[0]
        assert "**License (SPDX):**" in section
        assert cfg.license in section
        assert "**Upstream URL:**" in section


@pytest.mark.parametrize(
    "suite_id",
    [k for k, v in HARBOR_SUITE_CONFIGS.items() if v.license.upper() == "UNVERIFIED"],
)
def test_unverified_license_suites_refuse_to_seal(tmp_path: Path, suite_id: str) -> None:
    spec = HarborTaskSpec(
        task_id="sample-1",
        qualified_name=f"{suite_id}/sample-1",
        schema_version="1.0",
        instruction="Solve sample.",
        starter_files={"app.py": "x = 1\n"},
        starter_binary_files_b64={},
        setup_archive_sha256=None,
        required_image=None,
        agent_timeout_seconds=60.0,
        verifier_timeout_seconds=30.0,
        verifier_user="default",
        verifier_environment_mode="separate",
        reward_kinds=("harbor_reward_file",),
        metadata={},
        test_script="#!/bin/sh\necho 1 > /logs/verifier/reward.txt\n",
        test_outputs_py=None,
        expected_flag_sha256=None,
        withheld_solution_sha256=None,
        fail_to_pass=(),
        pass_to_pass=(),
    )
    runner = HarborBundleTaskRunner(benchmark_id=suite_id, _harbor_specs=[spec])
    try:
        with pytest.raises(BenchError, match="UNVERIFIED"):
            runner.seal_release_bundle(tmp_path / f"sealed_{suite_id}")
    finally:
        runner.close()
