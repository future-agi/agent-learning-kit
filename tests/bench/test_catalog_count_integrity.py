"""Catalog integrity and registry-agreement CI guards (P2-0.1)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from fi.alk.bench._errors import BenchError
from fi.alk.bench.public_benchmarks import (
    _LEGACY_TEST_ONLY_TOTAL_IDS,
    _PRE_FINEENVS_AVAILABLE_BENCHMARK_IDS,
    _SELF_CONTAINED_RUNNER_KINDS,
    BenchmarkSplits,
    BenchmarkSpec,
    export_public_benchmark_catalog,
    get_public_benchmark,
    list_public_benchmarks,
    validate_catalog_entry_backed,
    verify_benchmark_parity,
)
from fi.alk.bench.runner_protocol import create_benchmark_runner
from fi.alk.bench.runners.harbor_bundle import HARBOR_SUITE_CONFIGS

_REPO_ROOT = Path(__file__).resolve().parents[2]
_UPSTREAM_HUB_IDS_FIXTURE = _REPO_ROOT / "tests" / "fixtures" / "upstream_hub_ids.json"

# Explicit allowlist of Harbor suites that intentionally have no public_benchmarks.py
# BenchmarkSpec entry yet. Adding a new Harbor suite without either adding a catalog
# entry or updating this frozenset fails CI loudly.
HARBOR_ONLY_SUITES: frozenset[str] = frozenset(
    {
        "mimo-v2-6-rl",
        "repo2rlenv",
        "openai-math",
        "fineproof-envs",
    }
)


def _load_hub_id_citations() -> dict[str, dict[str, object]]:
    payload = json.loads(_UPSTREAM_HUB_IDS_FIXTURE.read_text(encoding="utf-8"))
    assert payload.get("schema_version") == "futureagi.upstream-hub-ids.v1"
    hub_ids = payload.get("hub_ids")
    assert isinstance(hub_ids, dict) and hub_ids
    return hub_ids


def test_catalog_backed_counts_and_export_guard() -> None:
    """Assertion 1: every catalog entry satisfies backed-count integrity and export passes."""
    specs = list_public_benchmarks()
    assert specs

    for spec in specs:
        validate_catalog_entry_backed(spec)
        if spec.access_status in ("coming_soon", "needs_access"):
            assert spec.access_note and spec.access_note.strip(), (
                f"{spec.id!r} with access_status={spec.access_status!r} must have non-empty access_note"
            )
        if spec.id in _PRE_FINEENVS_AVAILABLE_BENCHMARK_IDS or spec.id in _LEGACY_TEST_ONLY_TOTAL_IDS:
            assert len(spec.task_ids()) == spec.upstream_total_tasks
        else:
            assert len(spec.task_ids()) + len(spec.train_task_ids()) <= spec.upstream_total_tasks, (
                f"{spec.id!r}: task_ids ({len(spec.task_ids())}) + train_task_ids "
                f"({len(spec.train_task_ids())}) > upstream_total_tasks ({spec.upstream_total_tasks})"
            )

    # P2-5: legacy Phase 1 benchmarks must NOT silently shrink their held-out task_ids() counts
    for legacy_id, expected_count in (
        ("tau2-bench-retail", 114),
        ("tau2-bench-airline", 50),
        ("toolbench-g1-g3", 180),
        ("reasoning-core-symbolic", 200),
        ("endless-terminals", 100),
        ("swe-rebench-v2", 300),
    ):
        assert len(get_public_benchmark(legacy_id).task_ids()) == expected_count, legacy_id

    exported = export_public_benchmark_catalog()
    assert exported["schema_version"] == "futureagi.public-benchmark-catalog.v1"
    assert len(exported["benchmarks"]) == len(specs)


def test_hub_ids_are_cited_in_upstream_fixture() -> None:
    """Assertion 2: every huggingface.co/datasets/ ID has an exact upstream citation."""
    citations = _load_hub_id_citations()
    for hub_id, meta in citations.items():
        assert hub_id.startswith("huggingface.co/datasets/")
        assert isinstance(meta.get("source_file"), str) and str(meta["source_file"]).strip()
        assert isinstance(meta.get("line"), int) and int(meta["line"]) > 0
        assert isinstance(meta.get("excerpt"), str) and str(meta["excerpt"]).strip()

    seen_hub_ids: set[str] = set()
    for spec in list_public_benchmarks():
        if spec.upstream.startswith("huggingface.co/datasets/"):
            assert spec.upstream in citations, (
                f"BenchmarkSpec {spec.id!r} cites uncited Hub ID {spec.upstream!r}; "
                "add verified upstream project.yaml citation to tests/fixtures/upstream_hub_ids.json"
            )
            seen_hub_ids.add(spec.upstream)

    for suite_id, cfg in HARBOR_SUITE_CONFIGS.items():
        if cfg.source_repo.startswith("huggingface.co/datasets/"):
            assert cfg.source_repo in citations, (
                f"HARBOR_SUITE_CONFIGS[{suite_id!r}] cites uncited Hub ID {cfg.source_repo!r}; "
                "add verified upstream project.yaml citation to tests/fixtures/upstream_hub_ids.json"
            )
            seen_hub_ids.add(cfg.source_repo)

    # Every committed citation should correspond to an active registry entry (no stale rows).
    assert set(citations.keys()) == seen_hub_ids


def test_harbor_suite_and_catalog_registry_agreement() -> None:
    """Assertion 3: HARBOR_SUITE_CONFIGS agrees with public_benchmarks.py or is in HARBOR_ONLY_SUITES."""
    specs_by_id = {spec.id: spec for spec in list_public_benchmarks()}

    actual_harbor_only: set[str] = set()
    for suite_id, cfg in HARBOR_SUITE_CONFIGS.items():
        spec = specs_by_id.get(suite_id)
        if spec is None:
            actual_harbor_only.add(suite_id)
            continue
        assert cfg.license == spec.license, (
            f"license drift for {suite_id!r}: harbor={cfg.license!r} vs catalog={spec.license!r}"
        )
        assert cfg.source_repo == spec.upstream, (
            f"source_repo/upstream drift for {suite_id!r}: "
            f"harbor={cfg.source_repo!r} vs catalog={spec.upstream!r}"
        )

    assert actual_harbor_only == set(HARBOR_ONLY_SUITES), (
        f"HARBOR_ONLY_SUITES mismatch: actual={sorted(actual_harbor_only)} "
        f"vs declared={sorted(HARBOR_ONLY_SUITES)}"
    )

    # Verify the 2 corrected Harbor configs from §2.1
    assert HARBOR_SUITE_CONFIGS["openai-math"].source_repo == "huggingface.co/datasets/FineEnvs/openai-math"
    assert HARBOR_SUITE_CONFIGS["openai-math"].license == "Apache-2.0"
    assert HARBOR_SUITE_CONFIGS["fineproof-envs"].source_repo == "huggingface.co/datasets/FineEnvs/fineproof-envs-train"
    assert HARBOR_SUITE_CONFIGS["fineproof-envs"].license == "UNVERIFIED"
    assert HARBOR_SUITE_CONFIGS["fineproof-envs"].access_status == "needs_access"


def test_split_arithmetic_and_fineenvs_spec_values() -> None:
    """Assertion 4: split arithmetic matches upstream_total_tasks and §2.1 values are exact."""
    for spec in list_public_benchmarks():
        if spec.id in _LEGACY_TEST_ONLY_TOTAL_IDS:
            assert spec.default_splits.test == spec.upstream_total_tasks
        elif spec.access_status == "available" or spec.id in {
            "wordle",
            "portsim",
            "airops",
            "retro-env",
            "smoldataenvs",
        }:
            assert (
                spec.default_splits.train
                + spec.default_splits.test
                + spec.default_splits.validation
                == spec.upstream_total_tasks
            ), (
                f"{spec.id!r}: splits ({spec.default_splits.train} + {spec.default_splits.test} "
                f"+ {spec.default_splits.validation}) != upstream_total_tasks ({spec.upstream_total_tasks})"
            )

    wordle = get_public_benchmark("wordle")
    assert wordle.upstream == "github.com/FineEnvs/FineEnvs/tree/main/00-environments-101/envs/wordle"
    assert wordle.upstream_total_tasks == 50
    assert wordle.default_splits == BenchmarkSplits(train=40, test=10)

    portsim = get_public_benchmark("portsim")
    assert portsim.upstream == "huggingface.co/datasets/FineEnvs/PortSimEnv"
    assert portsim.upstream_total_tasks == 1100
    assert portsim.default_splits == BenchmarkSplits(train=1050, test=50)
    assert portsim.category == "operations"
    assert portsim.license == "CC-BY-SA-4.0"
    assert portsim.access_status == "available"
    assert "CC-BY-SA-4.0" in portsim.access_label
    assert "3 reference tasks" not in portsim.access_note

    airops = get_public_benchmark("airops")
    assert airops.upstream == "huggingface.co/datasets/earakely-scale/AirOpsEnv-AgentEnv"
    assert airops.upstream_total_tasks == 70
    assert airops.default_splits == BenchmarkSplits(train=44, test=26)
    assert airops.license == "CC0-1.0"
    assert airops.access_status == "available"
    assert "CC0-1.0" in airops.access_label
    assert "2 reference tasks" not in airops.access_note

    retro = get_public_benchmark("retro-env")
    assert retro.upstream == "huggingface.co/datasets/LiteFold/RetroEnv"
    assert retro.upstream_total_tasks == 78505
    assert retro.default_splits == BenchmarkSplits(train=75224, validation=1079, test=2202)
    assert retro.license == "CC-BY-4.0"
    assert retro.access_status == "available"
    assert "CC-BY-4.0" in retro.access_label
    assert "3 reference tasks" not in retro.access_note
    assert "13,800" not in retro.access_note

    smol = get_public_benchmark("smoldataenvs")
    assert smol.upstream == "huggingface.co/datasets/FineEnvs/SmolDataEnvs-harbor-train"
    assert smol.upstream_total_tasks == 5394
    assert smol.default_splits == BenchmarkSplits(train=5000, test=394)
    assert smol.access_status == "available"

    sarvam = get_public_benchmark("sarvam_indic_ocr")
    assert sarvam.upstream == "huggingface.co/datasets/sarvamai/indic-ocr-bench"
    assert sarvam.upstream_total_tasks == 8081
    assert sarvam.default_splits == BenchmarkSplits(train=0, validation=1173, test=6908)
    assert sarvam.default_splits.test_only is True
    assert sarvam.license == "Apache-2.0"
    assert sarvam.access_status == "available"

    geo = get_public_benchmark("street_geolocation")
    assert geo.upstream_total_tasks == 2000
    assert geo.default_splits == BenchmarkSplits(train=1800, test=200)
    assert geo.license == "CC-BY-SA-4.0"
    assert geo.access_status == "coming_soon"
    assert "0 hosted tasks" in (geo.access_note or "")

    # Zero stale 2026-01-01 placeholder release dates anywhere in the public catalog.
    for spec in list_public_benchmarks():
        for rev in spec.available_revisions:
            assert rev.released_at != "2026-01-01", (
                f"{spec.id!r} revision {rev.revision!r} still has stale placeholder released_at='2026-01-01'"
            )


def test_planted_unbacked_available_spec_fails_loudly() -> None:
    """Negative test: an unbacked 'available' spec fails both validator and catalog export."""
    base = get_public_benchmark("wordle")

    # 1. Planted unbacked 'available' spec (claims 500 tasks, runner only backs 0/4)
    planted_unbacked: BenchmarkSpec = dataclasses.replace(
        base,
        id="planted-unbacked-bench",
        upstream_total_tasks=500,
        default_splits=BenchmarkSplits(train=400, test=100),
        access_status="available",
        access_label="Public · MIT",
    )
    with pytest.raises(BenchError, match="catalog_unbacked_entry"):
        validate_catalog_entry_backed(planted_unbacked)
    with pytest.raises(BenchError, match="catalog_unbacked_entry"):
        export_public_benchmark_catalog(extra_benchmarks=[planted_unbacked])

    # 2. Wordle now backs all 50 upstream words (40 train / 10 test) and passes
    #    backed-count integrity directly; flipping an unsealed coming_soon spec
    #    (street_geolocation: 0 hosted tasks vs 2,000 target) to 'available' MUST
    #    still fail unless backed by a sealed manifest count.
    validate_catalog_entry_backed(base)
    assert base.access_status == "available"
    assert len(base.task_ids()) == 10
    assert len(base.train_task_ids()) == 40
    assert base.task_ids() == tuple(f"wordle-{i:03d}" for i in range(41, 51))
    assert base.train_task_ids() == tuple(f"wordle-{i:03d}" for i in range(1, 41))

    geo_available = dataclasses.replace(
        get_public_benchmark("street_geolocation"), access_status="available"
    )
    with pytest.raises(BenchError, match="catalog_unbacked_entry"):
        validate_catalog_entry_backed(geo_available)
    validate_catalog_entry_backed(
        geo_available, sealed_manifest_counts={"street_geolocation": 2000}
    )

    # 3. Split arithmetic mismatch on an 'available' spec fails loudly
    bad_splits = dataclasses.replace(
        planted_unbacked,
        id="planted-bad-splits",
        upstream_total_tasks=100,
        default_splits=BenchmarkSplits(train=40, test=40),
    )
    with pytest.raises(BenchError, match="catalog_unbacked_entry"):
        validate_catalog_entry_backed(bad_splits)

    # 4. coming_soon without access_note fails loudly
    missing_note = dataclasses.replace(
        base,
        id="planted-no-note",
        access_status="coming_soon",
        access_note="",
    )
    with pytest.raises(BenchError, match="catalog_unbacked_entry"):
        validate_catalog_entry_backed(missing_note)


def test_p1_5_available_self_contained_specs_ids_backed_by_runner() -> None:
    """P1-5: every non-legacy available self-contained spec's task_ids() & train_task_ids()
    must be real IDs backed by its runner (zero placeholder IDs)."""
    checked = 0
    for spec in list_public_benchmarks():
        if (
            spec.access_status != "available"
            or spec.runner_kind not in _SELF_CONTAINED_RUNNER_KINDS
            or spec.id in _PRE_FINEENVS_AVAILABLE_BENCHMARK_IDS
        ):
            continue
        checked += 1
        runner = create_benchmark_runner(spec.runner_kind, benchmark_id=spec.id)
        try:
            runner_test_ids = {t.task_id for t in runner.list_tasks(split="test")}
            runner_train_ids = {t.task_id for t in runner.list_tasks(split="train")}
            spec_test_ids = set(spec.task_ids())
            spec_train_ids = set(spec.train_task_ids())
            assert spec_test_ids.issubset(runner_test_ids), (
                f"{spec.id!r}: catalog test task_ids() contains IDs absent from runner: "
                f"{sorted(spec_test_ids - runner_test_ids)[:5]}"
            )
            assert spec_train_ids.issubset(runner_train_ids), (
                f"{spec.id!r}: catalog train_task_ids() contains IDs absent from runner: "
                f"{sorted(spec_train_ids - runner_train_ids)[:5]}"
            )
        finally:
            runner.close()
    assert checked >= 1, "expected at least scott-wu-math to be checked"
    parity = verify_benchmark_parity("scott-wu-math", sample_size=4)
    assert parity.is_matched is True
    assert parity.known_failure_matched is True

