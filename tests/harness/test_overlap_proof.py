"""Live proofs made while scenarios are written (`ALK_OVERLAP_LIVE_PROOF`): a writer never waits on one, a live pass
skips only a case proved on exactly its inputs now, and with the switch off a build runs as it always has."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import authoring_runtime_validation as validation
from fi.alk.harness import live_proof, overlap_proof
from fi.alk.harness.scenario_tools import scenario_tools
from test_actors_switch import PLACED, _environment
from test_live_replay import _authoring, _edit

PASSED: dict[str, Any] = {"assumed": [], "refused": [], "with_solution": [{"name": "c", "held": True}], "controls": []}
EVERY = {"k-lookup", "k-refund", "k-other"}


class _Manifest:
    def __init__(self, files: dict[str, str]) -> None:
        self.files = files

    def model_dump(self, mode: str = "json") -> dict[str, Any]:
        return {
            "digest": "sha256:whatever",
            "runtime": {"kind": "process"},
            "files": [{"path": path, "sha256": digest, "size": 1} for path, digest in self.files.items()],
        }


def _retitle(root: Path, goal_name: str) -> None:
    catalogue = json.loads((root / "sub_goals.json").read_text(encoding="utf-8"))
    for goal in catalogue["sub_goals"]:
        if goal["name"] == goal_name:
            goal["what"] += " Changed."
    (root / "sub_goals.json").write_text(json.dumps(catalogue), encoding="utf-8")


def _prove_all(root: Path, runtime: str) -> None:
    overlap_proof.keep(root, overlap_proof.stamps(root, runtime), {key: PASSED for key in EVERY})


def _play(root: Path, monkeypatch, results: dict[str, Any] | None = None, **options: Any) -> set[str] | None:
    """One live pass over `root`; the keys it was asked to prove (None for every case). Each passes, but for the
    `results` given."""
    seen: dict[str, Any] = {}

    async def prove_live(**kwargs):
        seen["keys"] = kwargs.get("keys")
        played = EVERY if seen["keys"] is None else seen["keys"]
        return {key: (results or {}).get(key, PASSED) for key in played}

    monkeypatch.setattr(live_proof, "prove_live", prove_live)
    asyncio.run(
        validation.play_this_attempt(
            authoring=root, contract=None, runtime=None, provider=None, factory=None, work=root, seed=0, **options
        )
    )
    return seen["keys"]


def test_switch_off_is_the_default_and_a_live_pass_ignores_kept_proofs(tmp_path, monkeypatch):
    monkeypatch.delenv(overlap_proof.SWITCH_ENV, raising=False)
    root = _authoring(tmp_path)
    _prove_all(root, "r1")
    live_proof.write_live(root, {key: PASSED for key in EVERY})
    kept_before = (root / overlap_proof.KEPT).read_bytes()

    assert overlap_proof.enabled() is False
    # No runtime key is passed with the switch off: every case is proved and every earlier result dropped, as on dev.
    assert _play(root, monkeypatch) is None
    assert (root / overlap_proof.KEPT).read_bytes() == kept_before
    assert list(validation.proof_inputs(root)) == ["cases", "uses", "goals", "shared"]


def test_a_live_pass_skips_only_cases_proved_on_their_inputs_now(tmp_path, monkeypatch):
    root = _authoring(tmp_path)
    _prove_all(root, "r1")
    _edit(root, "refund", "Refund it, the payment failed.")

    assert _play(root, monkeypatch, runtime_key="r1") == {"k-refund"}
    assert set(live_proof.load_live(root)) == {"k-lookup", "k-other"}
    # What that pass proved is kept with its new stamp: the next pass has nothing left to prove.
    assert _play(root, monkeypatch, runtime_key="r1") == set()


@pytest.mark.parametrize(
    "not_clean",
    [
        {**PASSED, "with_solution": [{"name": "c", "held": False}]},
        {**PASSED, "refused": ["put"]},
        {**PASSED, "assumed": ["put"]},
        {**PASSED, "controls": [{"name": "n", "error": "TimeoutError"}]},
    ],
    ids=["failed", "refused", "assumed", "control-error"],
)
def test_a_case_the_live_pass_did_not_pass_is_played_again_next_round_though_nothing_changed(
    tmp_path, monkeypatch, not_clean
):
    root = _authoring(tmp_path)

    assert _play(root, monkeypatch, {"k-refund": not_clean}, runtime_key="r1") == EVERY
    # The next repair round changed nothing: the two clean passes stand, the other case is played again.
    assert _play(root, monkeypatch, runtime_key="r1") == {"k-refund"}
    # It passed this time, so it is kept like the rest.
    assert _play(root, monkeypatch, runtime_key="r1") == set()


def test_keeping_a_proof_adds_to_the_file_and_rewrites_nothing(tmp_path, monkeypatch):
    root = _authoring(tmp_path)
    wanted = overlap_proof.stamps(root, "r1")
    (root / overlap_proof.KEPT).write_text("a line cut short when the build was stopped\n", encoding="utf-8")
    overlap_proof.keep(root, wanted, {"k-lookup": PASSED})
    before = (root / overlap_proof.KEPT).read_bytes()

    overlap_proof.keep(root, wanted, {"k-refund": PASSED})

    assert (root / overlap_proof.KEPT).read_bytes().startswith(before)
    assert _play(root, monkeypatch, runtime_key="r1") == {"k-other"}


def test_a_case_with_no_kept_proof_is_proved(tmp_path, monkeypatch):
    root = _authoring(tmp_path)
    overlap_proof.keep(root, overlap_proof.stamps(root, "r1"), {"k-lookup": PASSED})

    assert _play(root, monkeypatch, runtime_key="r1") == {"k-refund", "k-other"}


def test_a_changed_world_or_runtime_proves_every_case_again(tmp_path, monkeypatch):
    root = _authoring(tmp_path)
    _prove_all(root, "r1")
    live_proof.write_live(root, {key: PASSED for key in EVERY})

    assert _play(root, monkeypatch, runtime_key="r2") == EVERY

    base = {"world.sqlite": "a", "actors.json": "b", "sub_goals.json": "c", "scenarios/lookup/scenario.json": "d"}
    key = overlap_proof.runtime_key(_Manifest(base))
    # The cases written so far never change it; anything else the stack is sealed from does.
    more_cases = {**base, "sub_goals.json": "x", "scenarios/new/scenario.json": "y"}
    assert overlap_proof.runtime_key(_Manifest(more_cases)) == key
    assert overlap_proof.runtime_key(_Manifest({**base, "world.sqlite": "changed"})) != key
    assert overlap_proof.runtime_key(_Manifest({**base, "actors.json": "changed"})) != key


def test_a_changed_actors_file_or_switch_proves_every_case_again(tmp_path, monkeypatch):
    root = _authoring(tmp_path)
    _prove_all(root, "r1")
    (root / "actors.json").write_text("{}", encoding="utf-8")
    assert _play(root, monkeypatch, runtime_key="r1") == EVERY

    _prove_all(root, "r1")
    monkeypatch.setattr(overlap_proof, "actors_on", lambda switch: "flipped")
    assert _play(root, monkeypatch, runtime_key="r1") == EVERY


def test_a_proof_another_process_made_is_never_kept(tmp_path, monkeypatch):
    root = _authoring(tmp_path)
    _prove_all(root, "r1")
    monkeypatch.setattr(overlap_proof, "_PROCESS", "another-process")

    assert _play(root, monkeypatch, runtime_key="r1") == EVERY


def test_after_a_repair_round_only_what_it_changed_is_proved_again(tmp_path, monkeypatch):
    root = _authoring(tmp_path)
    assert _play(root, monkeypatch, runtime_key="r1") == EVERY

    before = validation.proof_inputs(root)
    _edit(root, "refund", "Refund it, the payment failed.")
    validation.mark_replay(root, before)
    assert _play(root, monkeypatch, runtime_key="r1") == {"k-refund"}

    # A sub-goal two cases name moved: those two alone, where dev's replay rule proves all three again.
    _retitle(root, "looked_up")
    assert _play(root, monkeypatch, runtime_key="r1") == {"k-lookup", "k-other"}


def test_a_case_held_out_of_this_pass_loses_its_result(tmp_path, monkeypatch):
    root = _authoring(tmp_path)
    _prove_all(root, "r1")

    assert _play(root, monkeypatch, runtime_key="r1", allowed_keys={"k-lookup", "k-refund"}) == set()
    assert set(live_proof.load_live(root)) == {"k-lookup", "k-refund"}


def _stack(tmp_path: Path, conformance: Any = True) -> tuple[Path, Path, Path]:
    """A build's output with three saved cases, the early review's copy without them, and a stack's work folder."""
    (tmp_path / "output").mkdir()
    output = _authoring(tmp_path / "output")
    staging = tmp_path / "staging"
    shutil.copytree(output, staging, ignore=shutil.ignore_patterns("scenarios"))
    (staging / "scenarios").mkdir()
    work = tmp_path / "work"
    (work / "artifacts").mkdir(parents=True)
    (work / "artifacts" / "build.json").write_text(
        json.dumps({"conformance": conformance, "effective_parallelism": 1 if conformance is False else 2}),
        encoding="utf-8",
    )
    return output, staging, work


def _beside(reviewing, output: Path, staging: Path, work: Path, spare: list) -> None:
    """Run `reviewing` with the proofs beside it; a review held up past a minute fails with `TimeoutError`."""
    asyncio.run(
        asyncio.wait_for(
            overlap_proof.prove_beside(
                reviewing, output=output, staging=staging, spare=spare, provider=None, factory=None, work=work,
                contract=None, runtime="r1", seed=0,
            ),
            timeout=60,
        )
    )


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(overlap_proof, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(live_proof, "_short_of_memory", lambda: False)


async def _until(done) -> None:
    for _ in range(2000):
        if done():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("the proofs beside the review never got there")


def test_cases_proved_beside_the_review_are_kept_and_the_live_pass_skips_them(tmp_path, monkeypatch, quick):
    output, staging, work = _stack(tmp_path)
    batches: list[set[str]] = []

    async def prove_live(**kwargs):
        assert kwargs["authoring"] == staging and kwargs["runtime"] == "lane1"
        batches.append(set(kwargs["keys"]))
        return {key: PASSED for key in kwargs["keys"]}

    monkeypatch.setattr(live_proof, "prove_live", prove_live)
    _beside(_until(lambda: len(batches) == 3), output, staging, work, ["lane1"])

    # One spare instance: never more than one case in flight.
    assert all(len(batch) == 1 for batch in batches) and set().union(*batches) == EVERY
    # Proved on a copy, stamped from the copy: the live pass over the real tree finds the same stamps.
    _edit(output, "refund", "Refund it, the payment failed.")
    assert _play(output, monkeypatch, runtime_key="r1") == {"k-refund"}
    # A result taken from the proofs made during writing says so; one the live pass made itself does not.
    assert {key: one.get(overlap_proof.DURING_WRITING) for key, one in live_proof.load_live(output).items()} == {
        "k-lookup": True,
        "k-other": True,
    }
    assert _play(output, monkeypatch, runtime_key="r1") == set()
    assert live_proof.load_live(output)["k-refund"].get(overlap_proof.DURING_WRITING) is None


def test_a_saved_case_is_taken_again_only_when_its_document_is_saved_again(tmp_path):
    output, staging, _ = _stack(tmp_path)
    seen: dict[str, tuple[int, int]] = {}

    assert overlap_proof._snapshot(output, staging, seen, 10) == 3
    assert overlap_proof._snapshot(output, staging, seen, 10) == 0
    # One stat per case, however many files it holds: another file changing is left to the stamp in the live pass.
    (output / "scenarios" / "lookup" / "notes.txt").write_text("added later", encoding="utf-8")
    assert overlap_proof._snapshot(output, staging, seen, 10) == 0
    _edit(output, "refund", "Refund it, the payment failed.")
    assert overlap_proof._snapshot(output, staging, seen, 10) == 1
    assert [one.name for one in (staging / "scenarios").iterdir()] == ["refund"]


def test_only_a_clean_pass_beside_the_review_is_kept(tmp_path, monkeypatch, quick):
    output, staging, work = _stack(tmp_path)
    played: list[str] = []
    failed = {**PASSED, "with_solution": [{"name": "c", "held": False}]}
    errored = {**PASSED, "controls": [{"name": "n", "error": "TimeoutError"}]}

    async def prove_live(**kwargs):
        played.extend(kwargs["keys"])
        return {key: {"k-refund": failed, "k-other": errored}.get(key, PASSED) for key in kwargs["keys"]}

    monkeypatch.setattr(live_proof, "prove_live", prove_live)
    _beside(_until(lambda: len(played) == 3), output, staging, work, ["lane1"])

    assert _play(output, monkeypatch, runtime_key="r1") == {"k-refund", "k-other"}


@pytest.mark.parametrize(
    ("spare", "build_record"),
    [
        ([], {"conformance": True, "effective_parallelism": 2}),
        (["lane1"], {"conformance": False, "effective_parallelism": 1}),
        (["lane1"], {"conformance": None, "effective_parallelism": 2}),
        # A record in a shape nobody expects turns the proofs off; it never stops the review.
        (["lane1"], []),
        (["lane1"], "not a record"),
    ],
)
def test_a_world_whose_instances_share_one_service_proves_nothing_beside_the_review(
    tmp_path, monkeypatch, quick, spare, build_record
):
    output, staging, work = _stack(tmp_path)
    (work / "artifacts" / "build.json").write_text(json.dumps(build_record), encoding="utf-8")
    calls: list[Any] = []
    reviewed: list[str] = []

    async def prove_live(**kwargs):
        calls.append(kwargs)
        return {}

    async def reviewing():
        await asyncio.sleep(0.1)
        reviewed.append("to its end")

    monkeypatch.setattr(live_proof, "prove_live", prove_live)
    _beside(reviewing(), output, staging, work, spare)

    assert reviewed == ["to its end"]
    assert calls == []
    assert not (output / overlap_proof.KEPT).exists()
    # Today's path: the live pass after writing proves every case.
    assert _play(output, monkeypatch, runtime_key="r1") == EVERY


def test_a_writer_never_waits_on_a_proof_and_neither_does_the_end_of_the_review(tmp_path, monkeypatch, quick):
    output, staging, work = _stack(tmp_path)
    monkeypatch.setenv("ALK_HARNESS_CASES_PER_CELL", "1000")
    (tmp_path / "written").mkdir()
    server, _ = scenario_tools(
        _environment(tmp_path / "written"), tmp_path / "written", tmp_path / "written", wanted=10, can_save=False,
        start_from=[],
    )
    writer = {one.name: one.handler for one in server.tools}
    in_flight: list[set[str]] = []
    replies: list[dict[str, Any]] = []

    async def prove_live(**kwargs):
        in_flight.append(set(kwargs["keys"]))
        # This proof never ends.
        await asyncio.Event().wait()

    async def writing():
        await _until(lambda: in_flight)
        # A writer's submit is answered while that proof is still held.
        await writer["aim_for"]({"count": 10, "axes": {axis: ["plain"] for axis in PLACED}})
        replies.append(
            await asyncio.wait_for(
                writer["submit_scenario"]({"name": "s9", "instruction": "Keep a note.", "coverage": PLACED}), timeout=30
            )
        )
        # Saved cases go on changing beside it, and none is taken up: one spare instance, one case in flight.
        for name in ("lookup", "refund", "other"):
            _edit(output, name, "Written again while a proof runs.")
        await asyncio.sleep(0.05)
        assert len(in_flight) == 1 and len(in_flight[0]) == 1

    monkeypatch.setattr(live_proof, "prove_live", prove_live)
    # The review ends with that proof still in flight, and returns without it.
    _beside(writing(), output, staging, work, ["lane1"])

    assert len(replies) == 1 and replies[0]["content"]
    # The proof that never finished kept nothing: the live pass after writing proves every case.
    assert not (output / overlap_proof.KEPT).exists()
    assert _play(output, monkeypatch, runtime_key="r1") == EVERY


def test_a_failing_proof_never_fails_the_review(tmp_path, monkeypatch, quick):
    output, staging, work = _stack(tmp_path)
    calls: list[Any] = []

    async def prove_live(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("the lane went away")

    async def reviewing():
        await _until(lambda: len(calls) == 3)

    monkeypatch.setattr(live_proof, "prove_live", prove_live)
    _beside(reviewing(), output, staging, work, ["lane1"])

    assert len(calls) == 3 and not (output / overlap_proof.KEPT).exists()
