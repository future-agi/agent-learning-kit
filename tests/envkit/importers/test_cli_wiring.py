"""Wave 2 CLI wiring & 5-ecosystem registry integration tests."""

from __future__ import annotations

import pytest

from fi.alk.envkit import cli as envkit_cli
from fi.alk.envkit import importers
from fi.alk.envkit.importers.contracts import (
    Ecosystem,
    SourceKind,
    UpstreamProbe,
    UpstreamRef,
)

VALID_SHA = "a" * 40


def test_all_five_builtin_importers_load_and_detect() -> None:
    loaded = importers.load_builtin_importers()
    assert set(loaded.keys()) == {
        Ecosystem.HARBOR,
        Ecosystem.MIMO,
        Ecosystem.NEMO_GYM,
        Ecosystem.VERIFIERS,
        Ecosystem.SKYRL_VERL,
    }

    cases = [
        (
            UpstreamProbe(
                ref=UpstreamRef(Ecosystem.HARBOR, SourceKind.HF_DATASET, "org/h1", VALID_SHA),
                tags=("library:harbor",),
            ),
            Ecosystem.HARBOR,
        ),
        (
            UpstreamProbe(
                ref=UpstreamRef(
                    Ecosystem.MIMO,
                    SourceKind.HF_DATASET,
                    "XiaomiMiMo/MiMo-V2.6-RL-oss",
                    VALID_SHA,
                ),
            ),
            Ecosystem.MIMO,
        ),
        (
            UpstreamProbe(
                ref=UpstreamRef(Ecosystem.NEMO_GYM, SourceKind.HF_DATASET, "nvidia/Nemotron-RL-math", VALID_SHA),
                columns=("responses_create_params",),
            ),
            Ecosystem.NEMO_GYM,
        ),
        (
            UpstreamProbe(
                ref=UpstreamRef(
                    Ecosystem.VERIFIERS,
                    SourceKind.HF_DATASET,
                    "PrimeIntellect/R2E-Gym-Subset-Verified",
                    VALID_SHA,
                ),
                tags=("library:verifiers",),
            ),
            Ecosystem.VERIFIERS,
        ),
        (
            UpstreamProbe(
                ref=UpstreamRef(Ecosystem.SKYRL_VERL, SourceKind.HF_DATASET, "org/gsm8k-verl", VALID_SHA),
                columns=("prompt", "reward_model", "data_source"),
            ),
            Ecosystem.SKYRL_VERL,
        ),
    ]
    for probe, expected in cases:
        detected = importers.detect_ecosystem(probe)
        assert detected is not None
        assert detected[0] is expected
        assert detected[1] >= 0.85


def test_cli_main_exposes_import_and_fetch_and_rejects_floating_ref(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = envkit_cli.main(["import", "hf://datasets/FineEnvs/sample@main"])
    assert exit_code == 2
    err = capsys.readouterr().err
    assert "40-char" in err or "floating" in err.lower() or "resolve" in err.lower()

    with pytest.raises(SystemExit) as exc_info:
        envkit_cli.main(["import", "--help"])
    assert exc_info.value.code == 0

    with pytest.raises(SystemExit) as exc_info:
        envkit_cli.main(["fetch", "--help"])
    assert exc_info.value.code == 0


def test_detect_ecosystem_breaks_ties_deterministically_by_specificity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FixedScoreImporter:
        def __init__(self, ecosystem: Ecosystem, score: float) -> None:
            self.ecosystem = ecosystem
            self._score = score

        def detect(self, probe: UpstreamProbe) -> float:
            return self._score

    probe = UpstreamProbe(
        ref=UpstreamRef(Ecosystem.HARBOR, SourceKind.HF_DATASET, "org/tie", VALID_SHA),
    )

    # Reverse specificity insertion order: VERIFIERS -> SKYRL_VERL -> NEMO_GYM -> HARBOR -> MIMO.
    reverse_order = [
        Ecosystem.VERIFIERS,
        Ecosystem.SKYRL_VERL,
        Ecosystem.NEMO_GYM,
        Ecosystem.HARBOR,
        Ecosystem.MIMO,
    ]
    expected_priority = [
        Ecosystem.MIMO,
        Ecosystem.HARBOR,
        Ecosystem.NEMO_GYM,
        Ecosystem.SKYRL_VERL,
        Ecosystem.VERIFIERS,
    ]

    # Drop highest-priority ecosystem one at a time; tie-breaker must strictly follow rank.
    remaining = list(reverse_order)
    for expected_winner in expected_priority:
        fake_registry = {eco: _FixedScoreImporter(eco, 0.85) for eco in remaining}
        monkeypatch.setattr(importers, "load_builtin_importers", lambda reg=fake_registry: reg)
        detected = importers.detect_ecosystem(probe)
        assert detected == (expected_winner, 0.85)
        remaining.remove(expected_winner)

    # A strictly higher score still beats a higher specificity rank.
    fake_registry_score_wins = {
        Ecosystem.MIMO: _FixedScoreImporter(Ecosystem.MIMO, 0.80),
        Ecosystem.VERIFIERS: _FixedScoreImporter(Ecosystem.VERIFIERS, 0.90),
    }
    monkeypatch.setattr(
        importers,
        "load_builtin_importers",
        lambda: fake_registry_score_wins,
    )
    assert importers.detect_ecosystem(probe) == (Ecosystem.VERIFIERS, 0.90)
