"""Tests for Wordle 50-task pack (40 train / 10 test), S-17/INV-2 isolation, and shaped rewards."""

from __future__ import annotations

import hashlib
import json
import tarfile
from pathlib import Path

import pytest

from fi.alk.bench._errors import BenchError
from fi.alk.bench.runners.game import (
    REWARD_SHAPE_BINARY,
    REWARD_SHAPE_SHAPED,
    WORDLE_50_WORDS,
    WORDLE_SHAPED_MAX_RAW,
    WORDLE_TEST_COUNT,
    WORDLE_TRAIN_COUNT,
    StatefulGameRunner,
    compute_wordle_shaped_reward,
    evaluate_wordle_decision,
    wordle_feedback,
)
from fi.alk.harness.terminal_verdict import Status, reward_for


def test_wordle_50_word_pack_and_splits() -> None:
    """50 unique valid 5-letter words with exact 40 train / 10 test splits."""
    assert len(WORDLE_50_WORDS) == 50
    assert len(set(WORDLE_50_WORDS)) == 50
    for w in WORDLE_50_WORDS:
        assert len(w) == 5
        assert w.isascii() and w.isalpha() and w.islower()

    runner = StatefulGameRunner(benchmark_id="wordle")
    try:
        train_tasks = runner.list_tasks(split="train")
        test_tasks = runner.list_tasks(split="test")
        all_tasks = runner.list_tasks(split=None)

        assert len(train_tasks) == WORDLE_TRAIN_COUNT == 40
        assert len(test_tasks) == WORDLE_TEST_COUNT == 10
        assert len(all_tasks) == 50
        assert len(runner.available_task_ids()) == 50
        assert runner.list_splits() == ["test", "train"]

        # Task IDs are opaque (no target word embedded in any task_id)
        lower_targets = set(WORDLE_50_WORDS)
        for spec in all_tasks:
            assert spec.task_id.startswith("wordle-")
            for secret in lower_targets:
                assert secret not in spec.task_id.lower()
                assert secret not in spec.prompt.lower()
    finally:
        runner.close()


def test_wordle_50_inv2_s17_zero_target_leak_in_sealed_env_archive(
    tmp_path: Path,
) -> None:
    """INV-2 / S-17: ZERO of the 50 target words or their digests appear in environment_release.tar.gz."""
    runner = StatefulGameRunner(benchmark_id="wordle")
    seal_dir = tmp_path / "sealed_wordle_50"
    try:
        bundle = runner.seal_release_bundle(seal_dir)
        env_tar = Path(bundle["environment_release"])
        suite_tar = Path(bundle["suite_release"])
    finally:
        runner.close()

    all_digests = {
        hashlib.sha256(w.encode("utf-8")).hexdigest() for w in WORDLE_50_WORDS
    }
    # Structural JSON keys/values that happen to collide with English words in WORD_LIST[:50]:
    # "world" appears in archive paths/keys ("world/world_config.json", "world_runtime"),
    # and "train" appears as split="train" on tasks 001..040 (whose target is NEVER "train";
    # "train" is word #43 in the "test" split!).
    non_structural_words = set(WORDLE_50_WORDS) - {"train", "world"}

    with tarfile.open(env_tar, "r:gz") as tf:
        members = [m for m in tf.getmembers() if m.isfile()]
        names = {m.name for m in members}
        assert "scenarios/index.json" in names
        assert "world/world_config.json" in names

        for member in members:
            fp = tf.extractfile(member)
            assert fp is not None
            raw = fp.read().decode("utf-8", errors="replace")
            raw_lower = raw.lower()

            # Forbidden verifier key names and ALL 50 sha256 digests must never appear anywhere
            for forbidden in ("target_word", "answer_sha256", '"answer"'):
                assert forbidden not in raw_lower, f"{forbidden} leaked in {member.name}"
            for digest in all_digests:
                assert digest not in raw_lower, f"digest leaked in {member.name}"

            # All 48 non-structural target words must never appear anywhere in any env file
            for secret in non_structural_words:
                assert secret not in raw_lower, (
                    f"target word {secret!r} leaked in {member.name}"
                )

            # Every scenario.json and world_init.json must never contain ANY target word
            # (for train tasks, strip only the structural split="train" field before checking)
            if member.name.startswith("scenarios/") and member.name.endswith(".json"):
                parsed = json.loads(raw)
                if member.name == "scenarios/index.json":
                    index_blob = json.dumps(parsed).lower()
                    for secret in WORDLE_50_WORDS:
                        assert secret not in index_blob
                elif member.name.endswith("/scenario.json"):
                    tid = parsed["task_id"]
                    idx = int(tid.split("-")[1]) - 1
                    own_target = WORDLE_50_WORDS[idx]
                    assert own_target not in raw_lower, (
                        f"task {tid} leaked its own target {own_target!r} in {member.name}"
                    )
                    sanitized = {k: v for k, v in parsed.items() if k != "split"}
                    sanitized_blob = json.dumps(sanitized).lower()
                    for secret in WORDLE_50_WORDS:
                        assert secret not in sanitized_blob, (
                            f"word {secret!r} leaked in {member.name}"
                        )
                elif member.name.endswith("/world_init.json"):
                    for secret in WORDLE_50_WORDS:
                        assert secret not in raw_lower, (
                            f"word {secret!r} leaked in {member.name}"
                        )

    # Confirm all 50 held-out targets live strictly in suite_release.tar.gz
    with tarfile.open(suite_tar, "r:gz") as tf:
        vf_index_fp = tf.extractfile("verifier/index.json")
        assert vf_index_fp is not None
        vf_index = json.loads(vf_index_fp.read().decode("utf-8"))
        assert len(vf_index) == 50
        seen_targets: set[str] = set()
        for rel in vf_index.values():
            fp = tf.extractfile(rel)
            assert fp is not None
            vf = json.loads(fp.read().decode("utf-8"))
            seen_targets.add(vf["target_word"])
            expected_sha = hashlib.sha256(vf["target_word"].encode("utf-8")).hexdigest()
            assert vf["answer_sha256"] == expected_sha
        assert seen_targets == set(WORDLE_50_WORDS)


def test_wordle_shaped_reward_arithmetic_and_loss_bound() -> None:
    """Verify exact shaped reward formula: wins (1..6 guesses) & losses (0..4 greens, 0.0-0.4)."""
    # Win in 1 guess: 1.0 + 0.5 * (1 - 1/6) = 1.416667 -> normalized 1.416667 / 1.5 = 0.944444
    raw1, norm1 = compute_wordle_shaped_reward(won=True, done=True, guesses_used=1)
    assert raw1 == pytest.approx(1.0 + 0.5 * (5.0 / 6.0), abs=1e-6)
    assert norm1 == pytest.approx(raw1 / WORDLE_SHAPED_MAX_RAW, abs=1e-6)
    assert 0.0 <= norm1 <= 1.0

    # Win in 6 guesses: 1.0 + 0.5 * (1 - 6/6) = 1.0 -> normalized 1.0 / 1.5 = 0.666667
    raw6, norm6 = compute_wordle_shaped_reward(won=True, done=True, guesses_used=6)
    assert raw6 == pytest.approx(1.0, abs=1e-6)
    assert norm6 == pytest.approx(1.0 / 1.5, abs=1e-6)

    # Strictly decreasing reward from 1 guess to 6 guesses
    win_norms = [
        compute_wordle_shaped_reward(won=True, done=True, guesses_used=g)[1]
        for g in range(1, 7)
    ]
    assert win_norms == sorted(win_norms, reverse=True)
    assert len(set(win_norms)) == 6

    # Losses: 0..4 max greens -> exact 0.0, 0.1, 0.2, 0.3, 0.4
    for g in range(5):
        raw_l, norm_l = compute_wordle_shaped_reward(
            won=False, done=True, guesses_used=6, max_greens=g
        )
        assert raw_l == pytest.approx(0.1 * g, abs=1e-6)
        assert norm_l == pytest.approx((0.1 * g) / WORDLE_SHAPED_MAX_RAW, abs=1e-6)
        assert 0.0 <= raw_l <= 0.4
        assert norm_l < norm6  # every win strictly dominates every loss

    # 5 greens on a 5-letter word is always a win; loss branch clamps at 4 greens (0.4 max)
    raw_clamped, _ = compute_wordle_shaped_reward(
        won=False, done=True, guesses_used=6, max_greens=5
    )
    assert raw_clamped == pytest.approx(0.4, abs=1e-6)

    # Unfinished episode (not won, not done) -> 0.0
    assert compute_wordle_shaped_reward(won=False, done=False, guesses_used=2, max_greens=3) == (
        0.0,
        0.0,
    )

    # Decision.score integration (RW-1)
    dec_bin, info_bin = evaluate_wordle_decision(
        solved=True, done=True, guesses_used=1, reward_shape=REWARD_SHAPE_BINARY
    )
    assert dec_bin.status is Status.PASSED
    assert dec_bin.score is None
    assert reward_for(dec_bin) == 1.0
    assert info_bin["reward"] == 1.0

    from dataclasses import replace

    from fi.alk.harness.ors_adapter import weighted_block
    from fi.alk.harness.reward_weighting import WEIGHTED_REWARD_DEFINITION, scored_reward

    dec_shp, info_shp = evaluate_wordle_decision(
        solved=True, done=True, guesses_used=1, reward_shape=REWARD_SHAPE_SHAPED
    )
    assert dec_shp.status is Status.PASSED
    assert dec_shp.score == pytest.approx(norm1, abs=1e-6)
    assert dec_shp.score_verifier == "game_state_verifier.v1"
    assert reward_for(dec_shp) == 1.0  # official futureagi.reward.v2 stays binary
    wblock = weighted_block(
        WEIGHTED_REWARD_DEFINITION,
        replace(dec_shp, provenance={**(dec_shp.provenance or {}), "split": "train"}),
    )
    assert wblock == scored_reward(
        passed=True, score=norm1, verifier="game_state_verifier.v1"
    )
    assert info_shp["shaped_raw_score"] == pytest.approx(raw1, abs=1e-6)


def test_wordle_binary_vs_shaped_episode_and_forged_feedback_defense() -> None:
    """Compare binary vs shaped episodes on 1-guess win, 6-guess win, and partial-green loss."""
    # Task wordle-001 has target "apple"
    binary_runner = StatefulGameRunner(benchmark_id="wordle", reward_shape=REWARD_SHAPE_BINARY)
    shaped_runner = StatefulGameRunner(benchmark_id="wordle", reward_shape=REWARD_SHAPE_SHAPED)
    try:
        # 1. Win on guess 1
        ep_b1 = binary_runner.open_episode("wordle-001")
        step_b1 = ep_b1.call_tool("guess", {"word": "apple"})
        v_b1 = ep_b1.grade()
        ep_b1.close()
        assert step_b1.reward == 1.0
        assert v_b1["passed"] is True
        assert v_b1["reward"] == 1.0
        assert v_b1["details"]["reward_shape"] == "binary"
        assert v_b1["details"]["decision_score"] is None

        ep_s1 = shaped_runner.open_episode("wordle-001")
        step_s1 = ep_s1.call_tool("guess", {"word": "apple"})
        v_s1 = ep_s1.grade()
        ep_s1.close()
        raw1_exact = 1.0 + 0.5 * (1.0 - 1.0 / 6.0)
        expected_raw1 = round(raw1_exact, 6)
        expected_norm1 = round(raw1_exact / WORDLE_SHAPED_MAX_RAW, 6)
        assert step_s1.reward == pytest.approx(expected_norm1, abs=1e-6)
        assert v_s1["passed"] is True
        assert v_s1["reward"] == pytest.approx(expected_norm1, abs=1e-6)
        assert v_s1["details"]["shaped_raw_score"] == pytest.approx(expected_raw1, abs=1e-6)
        assert v_s1["details"]["decision_score"] == pytest.approx(expected_norm1, abs=1e-6)
        assert v_s1["world_state"]["episode"]["shaped_raw_score"] == pytest.approx(
            expected_raw1, abs=1e-6
        )

        # 2. Win on guess 6 (5 wrong guesses + 1 correct guess)
        ep_s6 = shaped_runner.open_episode("wordle-001")
        for _ in range(5):
            r = ep_s6.call_tool("guess", {"word": "zzzzz"})
            assert r.reward == 0.0 and r.finished is False
        r6 = ep_s6.call_tool("guess", {"word": "apple"})
        v_s6 = ep_s6.grade()
        ep_s6.close()
        assert r6.finished is True
        assert v_s6["details"]["shaped_raw_score"] == pytest.approx(1.0, abs=1e-6)
        assert v_s6["reward"] == pytest.approx(round(1.0 / 1.5, 6), abs=1e-6)
        assert v_s1["reward"] > v_s6["reward"]

        # 3. Loss with 4 max greens ("apply" vs "apple" -> 4 greens: a, p, p, l)
        assert wordle_feedback("apply", "apple") == [
            "correct",
            "correct",
            "correct",
            "correct",
            "absent",
        ]
        ep_loss_bin = binary_runner.open_episode("wordle-001")
        ep_loss_bin.call_tool("guess", {"word": "apply"})
        for _ in range(5):
            ep_loss_bin.call_tool("guess", {"word": "zzzzz"})
        v_lb = ep_loss_bin.grade()
        ep_loss_bin.close()
        assert v_lb["passed"] is False
        assert v_lb["reward"] == 0.0

        ep_loss_shp = shaped_runner.open_episode("wordle-001")
        ep_loss_shp.call_tool("guess", {"word": "apply"})
        for _ in range(5):
            res_l = ep_loss_shp.call_tool("guess", {"word": "zzzzz"})
        v_ls = ep_loss_shp.grade()
        ep_loss_shp.close()
        assert res_l.finished is True
        assert v_ls["passed"] is False
        assert v_ls["details"]["max_greens"] == 4
        assert v_ls["details"]["shaped_raw_score"] == pytest.approx(0.4, abs=1e-6)
        assert v_ls["reward"] == pytest.approx(round(0.4 / 1.5, 6), abs=1e-6)
        assert res_l.reward == pytest.approx(round(0.4 / 1.5, 6), abs=1e-6)

        # 4. Verifier ignores forged feedback rows in raw_artifacts
        forged_verdict = shaped_runner.grade_trial(
            {
                "task_id": "wordle-001",
                "rows": [
                    {
                        "guess_number": 1,
                        "word": "zzzzz",
                        "feedback": ["correct", "correct", "correct", "correct", "absent"],
                    }
                ],
            },
            task_id="wordle-001",
        )
        assert forged_verdict["passed"] is False
        assert forged_verdict["details"]["max_greens"] == 0
        assert forged_verdict["details"]["shaped_raw_score"] == 0.0
        assert forged_verdict["reward"] == 0.0
    finally:
        binary_runner.close()
        shaped_runner.close()


def test_wordle_reward_shape_sealed_manifest_roundtrip_and_no_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """reward_shape is controlled solely by sealed manifest, never env vars, and round-trips cleanly."""
    # Env vars must NOT flip default binary mode
    monkeypatch.setenv("WORDLE_REWARD_SHAPE", "shaped")
    monkeypatch.setenv("ALK_WORDLE_REWARD_SHAPE", "shaped")
    monkeypatch.setenv("REWARD_SHAPE", "shaped")

    default_runner = StatefulGameRunner(benchmark_id="wordle")
    shaped_runner = StatefulGameRunner(benchmark_id="wordle", reward_shape="shaped")
    try:
        assert default_runner.reward_shape == "binary"
        assert shaped_runner.reward_shape == "shaped"
        assert default_runner.source_digest != shaped_runner.source_digest

        with pytest.raises(BenchError, match="invalid reward_shape"):
            StatefulGameRunner(benchmark_id="wordle", reward_shape="bogus")  # type: ignore[arg-type]

        bin_dir = tmp_path / "seal_bin"
        shp_dir = tmp_path / "seal_shp"
        bin_bundle = default_runner.seal_release_bundle(bin_dir)
        shp_bundle = shaped_runner.seal_release_bundle(shp_dir)

        # Verify manifest fields inside sealed archives
        with tarfile.open(shp_bundle["environment_release"], "r:gz") as tf:
            cfg = json.loads(tf.extractfile("world/world_config.json").read().decode("utf-8"))  # type: ignore[union-attr]
            rel = json.loads(tf.extractfile("release.json").read().decode("utf-8"))  # type: ignore[union-attr]
            assert cfg["reward_shape"] == "shaped"
            assert rel["reward_shape"] == "shaped"

        reloaded_bin = StatefulGameRunner.from_sealed_release(
            bin_bundle["environment_release"],
            suite_archive=bin_bundle["suite_release"],
        )
        reloaded_shp = StatefulGameRunner.from_sealed_release(
            shp_bundle["environment_release"],
            suite_archive=shp_bundle["suite_release"],
        )
        try:
            assert reloaded_bin.reward_shape == "binary"
            assert reloaded_shp.reward_shape == "shaped"
            assert len(reloaded_shp.list_tasks(split="train")) == 40
            assert len(reloaded_shp.list_tasks(split="test")) == 10

            # Run a losing 4-green episode on reloaded shaped bundle -> shaped partial credit
            ep = reloaded_shp.open_episode("wordle-001")
            ep.call_tool("guess", {"word": "apply"})
            for _ in range(5):
                ep.call_tool("guess", {"word": "zzzzz"})
            v = ep.grade()
            ep.close()
            assert v["details"]["reward_shape"] == "shaped"
            assert v["details"]["shaped_raw_score"] == pytest.approx(0.4, abs=1e-6)
            assert v["reward"] == pytest.approx(round(0.4 / 1.5, 6), abs=1e-6)
        finally:
            reloaded_bin.close()
            reloaded_shp.close()
    finally:
        default_runner.close()
        shaped_runner.close()


def test_wordle_50_reference_parity_all_tasks() -> None:
    """All 50 bundled Wordle tasks + negative-control known failure pass reference parity."""
    runner = StatefulGameRunner(benchmark_id="wordle")
    try:
        parity = runner.run_reference_parity()
        assert parity["total"] == 51  # 50 gold pass rows + 1 known_failure negative-control row
        assert parity["matched"] == 51
        assert parity["known_failures"] == 1
        assert parity["known_failure_task"] == "wordle-050"
        assert parity["known_failure_matched"] is True
        assert parity["is_matched"] is True
        assert parity["passed"] is True
    finally:
        runner.close()


def test_wordle_hosted_verify_benchmark_parity_and_seal() -> None:
    """G3-P1-3: verify_benchmark_parity('wordle') and seal_public_benchmark_release('wordle') pass end-to-end."""
    from fi.alk.bench.public_benchmarks import (
        seal_public_benchmark_release,
        verify_benchmark_parity,
    )

    parity = verify_benchmark_parity("wordle")
    assert parity.benchmark_id == "wordle"
    assert parity.is_matched is True
    assert parity.matched == parity.total
    assert parity.known_failures >= 1
    assert parity.known_failure_matched is True
    assert any(
        r.known_failure and r.upstream == "fail" and r.hosted == "fail" and r.match
        for r in parity.rows
    )

    release = seal_public_benchmark_release("wordle", parity_report=parity)
    assert release.is_locked is True
    assert release.benchmark_id == "wordle"
    assert release.license == "Apache-2.0"
    assert release.splits.test == 10
    assert release.parity_summary.is_matched is True
    assert release.parity_summary.known_failures >= 1
    assert release.parity_summary.known_failure_matched is True
