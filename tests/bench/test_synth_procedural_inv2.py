"""Strict INV-2 zero-leak security tests for all 4 procedural environment generators.

Opens EVERY generated ``environment_release.tar.gz`` (and unpacked ``environment/`` dir)
and greps EVERY byte of EVERY file for every target word, SHA-256 answer digest,
reference expression, optimal schedule/plan, or forbidden reference key — asserting ZERO hits.
"""

from __future__ import annotations

import hashlib
import json
import random
import tarfile
from pathlib import Path
from typing import Any

import pytest

from fi.alk.bench.runners.discrete_event import FORBIDDEN_AGENT_REFERENCE_KEYS
from fi.alk.bench.sealers.airops_solver import AirOpsMipSolution
from fi.alk.bench.sealers.berth_solver import (
    BerthTask,
    evaluate_berth_plan,
    naive_replan,
    plan_to_list,
)
from fi.alk.synth import SynthSpec
from fi.alk.synth.procedural import (
    build_procedural_env,
    derive_seed,
    load_enable5_words,
    partition_wordle_tiers,
    plan_procedural_splits,
)
from fi.alk.synth.procedural import airops as airops_mod
from fi.alk.synth.procedural import portsim as portsim_mod
from fi.alk.synth.procedural.factory import DIFFICULTY_TIERS, PROCEDURAL_UPSTREAM_REVISION


def _iter_tar_file_bytes(tar_path: Path) -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    with tarfile.open(tar_path, "r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            fp = tf.extractfile(member)
            assert fp is not None
            out.append((member.name, fp.read()))
    assert out, f"expected non-empty archive: {tar_path}"
    return out


def _iter_dir_file_bytes(root: Path) -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        out.append((path.relative_to(root).as_posix(), path.read_bytes()))
    assert out, f"expected non-empty directory: {root}"
    return out


def _assert_zero_byte_hits(
    entries: list[tuple[str, bytes]],
    forbidden_needles: set[str],
    *,
    case_insensitive: bool = True,
) -> None:
    for rel_name, raw_bytes in entries:
        text = raw_bytes.decode("utf-8", errors="replace")
        haystack = text.lower() if case_insensitive else text
        for needle in forbidden_needles:
            target = needle.lower() if case_insensitive else needle
            assert target not in haystack, (
                f"INV-2 LEAK: forbidden secret {needle!r} found inside {rel_name}"
            )


def test_inv2_wordle_procedural_zero_target_word_or_hash_leak(tmp_path: Path) -> None:
    """ZERO target words, answer_sha256 digests, seal_secret, or spec_digest appear in Wordle env archive."""
    spec = SynthSpec(
        modality="procedural_sim",
        domain="wordle",
        count=30,
        seed=314159,
        difficulty="mixed",
        splits=(0.7, 0.15, 0.15),
    )
    res = build_procedural_env(spec, tmp_path / "wordle_inv2")
    seal_secret_hex = str(res.proofs["seal_secret_hex"])
    assert len(seal_secret_hex) == 64

    target_words = {str(r["target_word"]).lower() for r in res.batch.tasks}
    assert len(target_words) == 30
    target_hashes = {
        hashlib.sha256(w.encode("utf-8")).hexdigest() for w in target_words
    }
    forbidden_keys = {
        "target_word",
        "answer_sha256",
        '"answer"',
        seal_secret_hex,
        spec.spec_digest,
        spec.spec_digest[:12],
    }
    all_needles = target_words | target_hashes | forbidden_keys

    # Check EVERY byte of EVERY file in environment_release.tar.gz AND unpacked environment/
    env_tar_entries = _iter_tar_file_bytes(res.environment_release)
    _assert_zero_byte_hits(env_tar_entries, all_needles)
    _assert_zero_byte_hits(_iter_dir_file_bytes(res.environment_dir), all_needles)
    # Verify NONE of the 1,500 dictionary words collide with env archive boilerplate
    _assert_zero_byte_hits(env_tar_entries, set(load_enable5_words()))

    # Confirm every target word, sha256, and seal_secret_hex lives strictly inside suite_release.tar.gz
    with tarfile.open(res.suite_release, "r:gz") as tf:
        suite_proofs = json.loads(tf.extractfile("proofs.json").read().decode("utf-8"))  # type: ignore[union-attr]
        assert suite_proofs["parity_proof"]["seal_secret_hex"] == seal_secret_hex
        vf_index = json.loads(tf.extractfile("verifier/index.json").read().decode("utf-8"))  # type: ignore[union-attr]
        assert len(vf_index) == 30
        found_targets: set[str] = set()
        for rel in vf_index.values():
            vf = json.loads(tf.extractfile(rel).read().decode("utf-8"))  # type: ignore[union-attr]
            found_targets.add(vf["target_word"])
            assert (
                vf["answer_sha256"]
                == hashlib.sha256(vf["target_word"].encode("utf-8")).hexdigest()
            )
        assert found_targets == target_words


def test_inv2_wordle_environment_archive_bruteforce_attack_blocked(tmp_path: Path) -> None:
    """P0-2 regression: enumerating candidate seeds against environment_release.tar.gz cannot recover targets."""
    spec = SynthSpec(
        modality="procedural_sim",
        domain="wordle",
        count=30,
        seed=1337,
        difficulty="mixed",
        splits=(0.7, 0.15, 0.15),
    )
    # Two fresh default seals with the EXACT same SynthSpec(seed=1337)
    fresh1 = build_procedural_env(spec, tmp_path / "wordle_fresh_1")
    fresh2 = build_procedural_env(spec, tmp_path / "wordle_fresh_2")

    # 1. Neutral upstream_revision leaks zero spec_digest or seal_secret
    with tarfile.open(fresh1.environment_release, "r:gz") as tf:
        rel_doc = json.loads(tf.extractfile("release.json").read().decode("utf-8"))  # type: ignore[union-attr]
        assert rel_doc["upstream_revision"] == PROCEDURAL_UPSTREAM_REVISION
        assert spec.spec_digest[:12] not in rel_doc["upstream_revision"]
        sc_index = json.loads(tf.extractfile("scenarios/index.json").read().decode("utf-8"))  # type: ignore[union-attr]
        env_splits_1: dict[str, str] = {}
        for tid, rel in sc_index.items():
            sc = json.loads(tf.extractfile(rel).read().decode("utf-8"))  # type: ignore[union-attr]
            env_splits_1[tid] = str(sc["split"])

    # 2. Brute-force attack using ONLY environment_release.tar.gz + public package (no seal_secret)
    task_ids = sorted(env_splits_1.keys())
    victim_targets = [str(r["target_word"]) for r in fresh1.batch.tasks]
    tier_buckets = partition_wordle_tiers()

    # The true user seed (1337) without seal_secret must NOT match the archive's split pattern
    unsealed_splits_1337 = plan_procedural_splits(task_ids, spec.splits, seed=1337)
    assert unsealed_splits_1337 != env_splits_1

    # Enumerate candidate seeds [0..2500] (including 1337) without seal_secret
    recovered_seed = None
    for cand_seed in range(2501):
        cand_splits = plan_procedural_splits(task_ids, spec.splits, seed=cand_seed)
        if cand_splits == env_splits_1:
            recovered_seed = cand_seed
            break
    assert recovered_seed is None, f"split brute-force unexpectedly matched seed={recovered_seed}"

    # Even if attacker guesses the true user seed=1337, unsealed derive_seed cannot recover targets
    needed = 10
    reconstructed: dict[str, list[str]] = {}
    for tier_name in DIFFICULTY_TIERS:
        rng = random.Random(derive_seed(1337, "wordle", "mixed", tier_name))
        reconstructed[tier_name] = rng.sample(list(tier_buckets[tier_name]), needed)
    cursors = {t: 0 for t in DIFFICULTY_TIERS}
    guessed_targets = []
    for idx in range(30):
        t_name = DIFFICULTY_TIERS[idx % 3]
        guessed_targets.append(reconstructed[t_name][cursors[t_name]])
        cursors[t_name] += 1
    assert guessed_targets != victim_targets

    # 3. Default fresh seals with identical SynthSpec(seed=1337) produce distinct words & splits
    targets_1 = [str(r["target_word"]) for r in fresh1.batch.tasks]
    targets_2 = [str(r["target_word"]) for r in fresh2.batch.tasks]
    assert targets_1 != targets_2
    assert fresh1.batch.split_by_task_id != fresh2.batch.split_by_task_id
    assert fresh1.proofs["seal_secret_hex"] != fresh2.proofs["seal_secret_hex"]
    assert fresh1.environment_release_digest != fresh2.environment_release_digest

    # 4. Passing the SAME explicit seal_secret reproduces byte-identical tasks, targets & digests
    explicit_secret = b"\x5a" * 32
    det1 = build_procedural_env(spec, tmp_path / "wordle_det_1", seal_secret=explicit_secret)
    det2 = build_procedural_env(spec, tmp_path / "wordle_det_2", seal_secret=explicit_secret)
    assert det1.batch.tasks == det2.batch.tasks
    assert det1.batch.split_by_task_id == det2.batch.split_by_task_id
    assert det1.environment_release_digest == det2.environment_release_digest
    assert det1.suite_release_digest == det2.suite_release_digest
    assert det1.proofs_path.read_bytes() == det2.proofs_path.read_bytes()


def test_inv2_cards_procedural_zero_solution_expression_leak(tmp_path: Path) -> None:
    """ZERO reference expressions, solution_steps, or seal_secret appear in Cards env archive."""
    spec = SynthSpec(
        modality="procedural_sim",
        domain="card_arithmetic",
        count=16,
        seed=271828,
        difficulty="mixed",
        splits=(0.75, 0.125, 0.125),
    )
    res = build_procedural_env(spec, tmp_path / "cards_inv2")
    seal_secret_hex = str(res.proofs["seal_secret_hex"])

    forbidden: set[str] = {
        '"solution"',
        '"solution_steps"',
        seal_secret_hex,
        spec.spec_digest,
        spec.spec_digest[:12],
    }
    expected_solutions: dict[str, str] = {}
    for td in res.batch.tasks:
        assert td.solution is not None and td.solution.strip()
        expected_solutions[td.task_id] = td.solution
        forbidden.add(td.solution)
        for step_str in td.solution_steps:
            if step_str.strip():
                forbidden.add(step_str)

    _assert_zero_byte_hits(
        _iter_tar_file_bytes(res.environment_release),
        forbidden,
        case_insensitive=False,
    )
    _assert_zero_byte_hits(
        _iter_dir_file_bytes(res.environment_dir),
        forbidden,
        case_insensitive=False,
    )

    # Confirm all solutions & seal_secret live strictly in suite_release.tar.gz
    with tarfile.open(res.suite_release, "r:gz") as tf:
        suite_proofs = json.loads(tf.extractfile("proofs.json").read().decode("utf-8"))  # type: ignore[union-attr]
        assert suite_proofs["parity_proof"]["seal_secret_hex"] == seal_secret_hex
        vf_index = json.loads(tf.extractfile("verifier/index.json").read().decode("utf-8"))  # type: ignore[union-attr]
        assert len(vf_index) == 16
        for tid, rel in vf_index.items():
            vf = json.loads(tf.extractfile(rel).read().decode("utf-8"))  # type: ignore[union-attr]
            assert vf["solution"] == expected_solutions[tid]
            assert vf["solution_steps"]


def test_inv2_portsim_procedural_zero_optimal_solution_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ZERO optimal plans, optimal/naive objectives, reference keys, or seal_secret leak into PortSim env tar."""
    canary_counter = {"i": 0}
    canary_opt_costs: list[int] = []
    canary_naive_costs: list[int] = []

    def _canary_portsim_solver(
        task: BerthTask, *, time_limit: float = 30.0, workers: int = 1
    ) -> dict[str, Any]:
        _ = time_limit, workers
        canary_counter["i"] += 1
        naive = naive_replan(task)
        # Shift last ship far past all windows/blocks so plan is 100% PortSimWorld-feasible
        # AND yields a unique high numeric canary cost matching world_charged_cost identically.
        shifted = dict(naive)
        last_sid = max(shifted.keys())
        orig_entry = shifted[last_sid]
        canary_shift = 777_100 + canary_counter["i"] * 17
        shifted[last_sid] = (int(orig_entry[0]) + canary_shift, *orig_entry[1:])
        res = evaluate_berth_plan(task, shifted)
        assert res.feasible and res.cost is not None
        canary_opt = int(res.cost)
        canary_naive = canary_opt + 111_100 + canary_counter["i"]
        canary_opt_costs.append(canary_opt)
        canary_naive_costs.append(canary_naive)
        return {
            "naive_cost": canary_naive,
            "naive_plan": plan_to_list(naive),
            "optimal_cost": canary_opt,
            "optimal_plan": plan_to_list(shifted),
            "lower_bound": canary_opt,
            "proven_optimal": True,
            "solver": "ortools-cpsat",
            "ortools_version": "CANARY_ORTOOLS_SOLVER_999",
        }

    # Always use distinct numeric & string canaries so any accidental leak is 100% detectable
    monkeypatch.setattr(portsim_mod, "_solve_portsim_task", _canary_portsim_solver)

    spec = SynthSpec(
        modality="procedural_sim",
        domain="portsim",
        count=6,
        seed=4242,
        difficulty="mixed",
        splits=(0.67, 0.16, 0.17),
    )
    res = build_procedural_env(spec, tmp_path / "portsim_inv2")
    seal_secret_hex = str(res.proofs["seal_secret_hex"])

    forbidden: set[str] = {f'"{k}"' for k in FORBIDDEN_AGENT_REFERENCE_KEYS}
    forbidden.update(
        {
            "CANARY_ORTOOLS_SOLVER_999",
            "ortools-cpsat",
            seal_secret_hex,
            spec.spec_digest,
            spec.spec_digest[:12],
        }
    )
    for cost_val in (*canary_opt_costs, *canary_naive_costs):
        forbidden.add(str(cost_val))
    for task in res.batch.tasks:
        assert task.reference.get("optimal_plan")
        forbidden.add(json.dumps(task.reference["optimal_plan"], sort_keys=True))

    _assert_zero_byte_hits(_iter_tar_file_bytes(res.environment_release), forbidden)
    _assert_zero_byte_hits(_iter_dir_file_bytes(res.environment_dir), forbidden)

    # Confirm verifier archive holds every optimal_plan, optimal_cost, and seal_secret_hex
    with tarfile.open(res.suite_release, "r:gz") as tf:
        suite_proofs = json.loads(tf.extractfile("proofs.json").read().decode("utf-8"))  # type: ignore[union-attr]
        assert suite_proofs["parity_proof"]["seal_secret_hex"] == seal_secret_hex
        vf_index = json.loads(tf.extractfile("verifier/index.json").read().decode("utf-8"))  # type: ignore[union-attr]
        assert len(vf_index) == 6
        for rel in vf_index.values():
            vf = json.loads(tf.extractfile(rel).read().decode("utf-8"))  # type: ignore[union-attr]
            assert vf["proven_optimal"] is True
            assert vf["optimal_plan"]
            assert vf["optimal_cost"] >= 777_100


def test_inv2_airops_procedural_zero_optimal_solution_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ZERO optimal departure plans, anchor/floor costs, reference keys, or seal_secret leak into AirOps env tar."""
    canary_counter = {"i": 0}

    def _canary_airops_solver(
        task: dict[str, Any], *, time_limit: float = 30.0, step: int = 1
    ) -> tuple[AirOpsMipSolution, AirOpsMipSolution]:
        _ = time_limit, step
        canary_counter["i"] += 1
        canary_anchor = 666_300 + canary_counter["i"]
        canary_floor = 555_400 + canary_counter["i"]
        deps = {
            str(f["id"]): 91_000 + canary_counter["i"] * 100 + j
            for j, f in enumerate(task["flights"])
        }
        anchor = AirOpsMipSolution(
            status="Optimal",
            objective=canary_anchor,
            bound=float(canary_anchor),
            gap_pct=0.0,
            wall_s=0.002,
            deps=deps,
            cols=40,
            rows=20,
            floor=False,
            canonical=True,
            highspy_version="CANARY_HIGHS_SOLVER_888",
        )
        floor = AirOpsMipSolution(
            status="Optimal",
            objective=canary_floor,
            bound=float(canary_floor),
            gap_pct=0.0,
            wall_s=0.001,
            deps=deps,
            cols=40,
            rows=10,
            floor=True,
            canonical=False,
            highspy_version="CANARY_HIGHS_SOLVER_888",
        )
        return anchor, floor

    monkeypatch.setattr(airops_mod, "_solve_airops_task", _canary_airops_solver)

    spec = SynthSpec(
        modality="procedural_sim",
        domain="airops",
        count=6,
        seed=5151,
        difficulty="mixed",
        splits=(0.67, 0.16, 0.17),
    )
    res = build_procedural_env(spec, tmp_path / "airops_inv2")
    seal_secret_hex = str(res.proofs["seal_secret_hex"])

    forbidden: set[str] = {f'"{k}"' for k in FORBIDDEN_AGENT_REFERENCE_KEYS}
    forbidden.update(
        {
            "CANARY_HIGHS_SOLVER_888",
            "highs-mip",
            seal_secret_hex,
            spec.spec_digest,
            spec.spec_digest[:12],
        }
    )
    for idx in range(1, 7):
        forbidden.add(str(666_300 + idx))
        forbidden.add(str(555_400 + idx))
        forbidden.add(str(91_000 + idx * 100))

    _assert_zero_byte_hits(_iter_tar_file_bytes(res.environment_release), forbidden)
    _assert_zero_byte_hits(_iter_dir_file_bytes(res.environment_dir), forbidden)

    # Confirm verifier archive holds every optimal_deps, anchor_cost, and seal_secret_hex (and zero wall_s)
    with tarfile.open(res.suite_release, "r:gz") as tf:
        suite_proofs = json.loads(tf.extractfile("proofs.json").read().decode("utf-8"))  # type: ignore[union-attr]
        assert suite_proofs["parity_proof"]["seal_secret_hex"] == seal_secret_hex
        vf_index = json.loads(tf.extractfile("verifier/index.json").read().decode("utf-8"))  # type: ignore[union-attr]
        assert len(vf_index) == 6
        for rel in vf_index.values():
            vf = json.loads(tf.extractfile(rel).read().decode("utf-8"))  # type: ignore[union-attr]
            assert vf["proven_optimal"] is True
            assert vf["optimal_deps"]
            assert vf["anchor_cost"] >= 666_301
            assert "wall_s" not in (vf.get("reference") or {}).get("anchor_solution", {})
            assert "wall_s" not in (vf.get("reference") or {}).get("floor_solution", {})
