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


def test_smoldataenvs_requires_mit_upstream_license_in_tests_at_seal(tmp_path: Path) -> None:
    """P1-2: smoldataenvs refuses to seal if MIT UPSTREAM_LICENSE is absent from tests/."""
    import tarfile

    from fi.alk.bench.runners.harbor_bundle import SMOLDATAENVS_MIT_UPSTREAM_LICENSE

    spec_missing = HarborTaskSpec(
        task_id="sd-1",
        qualified_name="smoldataenvs/sd-1",
        schema_version="1.0",
        instruction="Compute metric.",
        starter_files={"data.csv": "a,b\n1,2\n"},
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
        upstream_license_text=None,
    )
    bad = HarborBundleTaskRunner(benchmark_id="smoldataenvs", _harbor_specs=[spec_missing])
    try:
        with pytest.raises(BenchError, match="UPSTREAM_LICENSE"):
            bad.seal_release_bundle(tmp_path / "sealed_missing_ul")
    finally:
        bad.close()

    spec_ok = HarborTaskSpec(
        **{**spec_missing.__dict__, "upstream_license_text": SMOLDATAENVS_MIT_UPSTREAM_LICENSE}
    )
    good = HarborBundleTaskRunner(benchmark_id="smoldataenvs", _harbor_specs=[spec_ok])
    try:
        out_dir = tmp_path / "sealed_ok_ul"
        good.seal_release_bundle(out_dir)
        with tarfile.open(out_dir / "suite_release.tar.gz", "r:gz") as tf:
            names = tf.getnames()
            assert "scenarios/sd-1/tests/UPSTREAM_LICENSE" in names
    finally:
        good.close()


def test_repo2rlenv_requires_upstream_notice_at_seal(tmp_path: Path) -> None:
    """P1-2: repo2rlenv / SCALER refuses to seal if UPSTREAM_NOTICE is stripped."""
    spec_missing = HarborTaskSpec(
        task_id="r2e-1",
        qualified_name="repo2rlenv/r2e-1",
        schema_version="1.0",
        instruction="Fix bug.",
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
        upstream_notice_text=None,
    )
    bad = HarborBundleTaskRunner(benchmark_id="repo2rlenv", _harbor_specs=[spec_missing])
    try:
        with pytest.raises(BenchError, match="UPSTREAM_NOTICE"):
            bad.seal_release_bundle(tmp_path / "sealed_missing_un")
    finally:
        bad.close()


def test_root_notice_attributes_fineenvs_derivations() -> None:
    """P1-3: Root ALK/NOTICE must carry the FineEnvs Apache-2.0 attribution stanza."""
    root_notice = Path(__file__).resolve().parents[2] / "NOTICE"
    text = root_notice.read_text(encoding="utf-8")
    assert "FineEnvs" in text
    assert "Apache License, Version 2.0" in text
    for name in ("RetroEnv", "PortSim", "AirOps", "Wordle", "SmolDataEnvs"):
        assert name in text, f"root NOTICE missing FineEnvs attribution for {name}"
