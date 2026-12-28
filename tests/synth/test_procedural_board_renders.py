"""Tests for pure-Python Pillow procedural board renders and INV-2 isolation."""

from __future__ import annotations

import asyncio
import io
import json
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image, ImageStat

from fi.alk.harness.call_runner import CallRunnerContext
from fi.alk.harness.materialized_runner import (
    MaterializedGrade,
    MaterializedSuiteRunner,
    build_materialized_corpus_episode,
    render_procedural_post_run_board,
)
from fi.alk.harness.outbound import ArtifactKind
from fi.alk.synth.procedural.factory import materialize_task
from fi.alk.synth.procedural.render import (
    BOARD_HEIGHT,
    BOARD_WIDTH,
    render_airops_board,
    render_cards_board,
    render_portsim_board,
    render_procedural_board,
    render_sqlfix_board,
    render_wordle_board,
)


def _assert_valid_non_blank_png(png_bytes: bytes | None) -> Image.Image:
    assert isinstance(png_bytes, bytes)
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    img = Image.open(io.BytesIO(png_bytes))
    assert img.size == (BOARD_WIDTH, BOARD_HEIGHT)
    assert img.mode == "RGB"
    stat = ImageStat.Stat(img)
    # Every channel must have genuine visual contrast (not a blank monochrome canvas).
    assert max(stat.stddev) > 10.0
    assert sum(stat.stddev) > 25.0
    return img


def _sample_portsim_public() -> dict[str, Any]:
    return {
        "quay": "36A",
        "first_section": 1,
        "last_section": 5,
        "ships": [
            {
                "id": 0,
                "name": "ATLANTIC-1",
                "arrival": 2,
                "handling": 6,
                "due": 8,
                "weight": 1,
                "min_cranes": 2,
            },
            {
                "id": 1,
                "name": "BALTIC-URGENT",
                "arrival": 5,
                "handling": 5,
                "due": 10,
                "weight": 4,
                "min_cranes": 3,
            },
            {
                "id": 2,
                "name": "NORDIC-3",
                "arrival": 12,
                "handling": 7,
                "due": 19,
                "weight": 1,
                "min_cranes": 2,
            },
        ],
        "blocks": [
            {
                "first": 3,
                "last": 3,
                "start": 8,
                "end": 15,
                "kind": "closed",
                "label": "Maintenance",
            },
        ],
        "rules": {
            "crane_pool": 6,
            "no_moves": [{"start": 10, "end": 14, "min_length": 0}],
            "crane_outages": [{"start": 16, "end": 20, "cranes": 2}],
        },
    }


def _sample_airops_public() -> dict[str, Any]:
    return {
        "hub": "JFK",
        "horizon_end": 600,
        "tails": [
            {"id": "N600JB", "family": "A320", "pos": "JFK"},
            {"id": "N601JB", "family": "A220", "pos": "JFK"},
            {"id": "N602JB", "family": "A320", "pos": "BOS"},
        ],
        "flights": [
            {
                "id": "F1",
                "tail_id": "N600JB",
                "orig": "JFK",
                "dest": "MCO",
                "scheduled_dep_min": 60,
                "duration_min": 150,
                "lb": 30,
            },
            {
                "id": "F2",
                "tail_id": "N600JB",
                "orig": "MCO",
                "dest": "JFK",
                "scheduled_dep_min": 270,
                "duration_min": 150,
                "lb": 0,
            },
            {
                "id": "F3",
                "tail_id": "N601JB",
                "orig": "JFK",
                "dest": "DCA",
                "scheduled_dep_min": 90,
                "duration_min": 75,
                "lb": 0,
            },
            {
                "id": "F4",
                "tail_id": "N602JB",
                "orig": "BOS",
                "dest": "FLL",
                "scheduled_dep_min": 120,
                "duration_min": 160,
                "lb": 45,
            },
        ],
        "caps": {
            "JFK:dep": {"1": 4, "2": 2, "3": 2, "4": 4},
        },
        "crew_timeout_metadata": [
            {"crew_id": "P-A32X-1", "flight_id": "F1", "remaining_fdp_min": 180},
        ],
    }


def _sample_sqlfix_public() -> dict[str, Any]:
    return {
        "bug_class": "join_fanout",
        "ddl_sql": (
            "CREATE TABLE customers (\n"
            "    customer_id INTEGER PRIMARY KEY,\n"
            "    name TEXT NOT NULL,\n"
            "    segment TEXT NOT NULL\n"
            ");\n"
            "CREATE TABLE orders (\n"
            "    order_id INTEGER PRIMARY KEY,\n"
            "    customer_id INTEGER NOT NULL,\n"
            "    total_amount REAL NOT NULL\n"
            ");\n"
        ),
        "buggy_sql": (
            "SELECT c.segment, ROUND(SUM(o.total_amount), 2) AS revenue\n"
            "FROM customers c\n"
            "JOIN orders o ON o.customer_id = c.customer_id\n"
            "GROUP BY c.segment\n"
            "ORDER BY c.segment ASC;"
        ),
        "business_spec": "Aggregate completed order revenue per segment without 1:N join fan-out.",
        "order_sensitive": True,
    }


def test_all_five_procedural_board_renderers_produce_valid_deterministic_pngs() -> None:
    renders = {
        "wordle": (
            render_wordle_board(
                difficulty_tier="hard",
                hard_mode=True,
                adversarial=True,
                task_id="wordle-01",
            ),
            render_wordle_board(
                difficulty_tier="hard",
                hard_mode=True,
                adversarial=True,
                task_id="wordle-01",
            ),
        ),
        "cards": (
            render_cards_board(
                cards=[
                    {"rank": 3, "suit": "hearts"},
                    {"rank": 3, "suit": "spades"},
                    {"rank": 8, "suit": "diamonds"},
                    {"rank": 8, "suit": "clubs"},
                ],
                target=24,
                level="fraction_trap",
                difficulty_tier="hard",
                requires_fraction=True,
                task_id="cards-01",
            ),
            render_cards_board(
                cards=[
                    {"rank": 3, "suit": "hearts"},
                    {"rank": 3, "suit": "spades"},
                    {"rank": 8, "suit": "diamonds"},
                    {"rank": 8, "suit": "clubs"},
                ],
                target=24,
                level="fraction_trap",
                difficulty_tier="hard",
                requires_fraction=True,
                task_id="cards-01",
            ),
        ),
        "portsim": (
            render_portsim_board(
                task_public=_sample_portsim_public(),
                difficulty_tier="hard",
                task_id="portsim-01",
            ),
            render_portsim_board(
                task_public=_sample_portsim_public(),
                difficulty_tier="hard",
                task_id="portsim-01",
            ),
        ),
        "airops": (
            render_airops_board(
                task_public=_sample_airops_public(),
                difficulty_tier="medium",
                task_id="airops-01",
            ),
            render_airops_board(
                task_public=_sample_airops_public(),
                difficulty_tier="medium",
                task_id="airops-01",
            ),
        ),
        "sqlfix": (
            render_sqlfix_board(
                **_sample_sqlfix_public(), difficulty_tier="medium", task_id="sqlfix-01"
            ),
            render_sqlfix_board(
                **_sample_sqlfix_public(), difficulty_tier="medium", task_id="sqlfix-01"
            ),
        ),
    }

    for domain, (png_a, png_b) in renders.items():
        _assert_valid_non_blank_png(png_a)
        assert png_a == png_b, f"{domain} render must be byte-for-byte deterministic"


def test_played_state_renders_visually_differ_from_initial_boards() -> None:
    w_init = render_wordle_board(difficulty_tier="hard", hard_mode=True)
    w_played = render_wordle_board(
        difficulty_tier="hard",
        hard_mode=True,
        guesses=[
            {
                "guess": "crane",
                "feedback": ["absent", "present", "absent", "absent", "correct"],
            },
            {
                "guess": "slate",
                "feedback": ["correct", "correct", "correct", "correct", "correct"],
            },
        ],
        solved=True,
        score=0.92,
    )
    _assert_valid_non_blank_png(w_played)
    assert w_played != w_init

    c_init = render_cards_board(cards=[3, 3, 8, 8], target=24, level="fraction_trap")
    c_played = render_cards_board(
        cards=[3, 3, 8, 8],
        target=24,
        level="fraction_trap",
        expression="8 / (3 - 8 / 3)",
        passed=True,
        score=1.0,
    )
    _assert_valid_non_blank_png(c_played)
    assert c_played != c_init

    p_init = render_portsim_board(
        task_public=_sample_portsim_public(), difficulty_tier="medium"
    )
    p_played = render_portsim_board(
        task_public=_sample_portsim_public(),
        difficulty_tier="medium",
        schedule_state={
            "assignments": [
                {
                    "vessel_id": "S0",
                    "berth_id": "S1",
                    "start_hour": 2,
                    "end_hour": 8,
                    "cranes": 2,
                },
                {
                    "vessel_id": "S1",
                    "berth_id": "S2",
                    "start_hour": 5,
                    "end_hour": 10,
                    "cranes": 3,
                },
            ]
        },
        passed=True,
        score=0.96,
        feasible=True,
    )
    _assert_valid_non_blank_png(p_played)
    assert p_played != p_init

    a_init = render_airops_board(
        task_public=_sample_airops_public(), difficulty_tier="medium"
    )
    a_played = render_airops_board(
        task_public=_sample_airops_public(),
        difficulty_tier="medium",
        schedule_state={
            "cancelled": ["F4"],
            "flights": {"F1": {"tail_id": "N600JB", "dep_min": 95}},
        },
        passed=False,
        score=0.62,
    )
    _assert_valid_non_blank_png(a_played)
    assert a_played != a_init

    s_init = render_sqlfix_board(**_sample_sqlfix_public(), difficulty_tier="medium")
    s_played = render_sqlfix_board(
        **_sample_sqlfix_public(),
        difficulty_tier="medium",
        submitted_sql="WITH dedup AS (SELECT order_id, total_amount FROM orders) SELECT * FROM dedup;",
        passed=True,
        score=1.0,
        reason="sqlfix_result.v1: exact result match on visible and hidden datasets",
    )
    _assert_valid_non_blank_png(s_played)
    assert s_played != s_init


def test_inv2_canary_forbids_secret_keys_and_proves_zero_secret_leak_in_renders() -> (
    None
):
    # 1. Defense-in-depth guard rejects any secret key passed to render_procedural_board.
    for domain, bad_payload in (
        ("wordle", {"target_word": "CANARY", "hard_mode": True}),
        ("cards", {"cards": [3, 3, 8, 8], "target": 24, "solution": "8 / (3 - 8 / 3)"}),
        (
            "portsim",
            {
                **_sample_portsim_public(),
                "optimal_plan": [{"ship": 0}],
                "optimal_cost": 42,
            },
        ),
        (
            "airops",
            {**_sample_airops_public(), "anchor_cost": 999, "optimal_deps": {"F1": 60}},
        ),
        (
            "sqlfix",
            {
                **_sample_sqlfix_public(),
                "oracle_sql": "SELECT 1;",
                "hidden_seed_sql": "INSERT ...",
            },
        ),
    ):
        with pytest.raises(ValueError, match="INV-2 violation"):
            render_procedural_board(domain, public_payload=bad_payload)

    # 2. Wordle initial PNG is byte-identical across two DIFFERENT secret target words
    #    with identical public parameters — mathematically proving zero target_word leakage.
    res_a = materialize_task(
        {
            "domain": "wordle",
            "difficulty_tier": "hard",
            "task_id": "wordle-canary-same",
            "parameters": {
                "target_word": "crane",
                "hard_mode": True,
                "adversarial": False,
            },
        },
        seed=7,
        split="test",
    )
    res_b = materialize_task(
        {
            "domain": "wordle",
            "difficulty_tier": "hard",
            "task_id": "wordle-canary-same",
            "parameters": {
                "target_word": "slate",
                "hard_mode": True,
                "adversarial": False,
            },
        },
        seed=7,
        split="test",
    )
    assert res_a.media_kind == "image"
    assert res_a.media_mime == "image/png"
    _assert_valid_non_blank_png(res_a.media_bytes)
    assert res_a.media_bytes == res_b.media_bytes
    assert res_a.metadata["image_width"] == BOARD_WIDTH
    assert res_a.metadata["image_height"] == BOARD_HEIGHT
    assert "crane" not in json.dumps(res_a.metadata).lower()
    assert "target_word" not in res_a.metadata

    # 3. Cards & SQLFix materialization emit real PNGs and leak ZERO oracle secrets in metadata.
    cards_res = materialize_task(
        {"domain": "cards", "difficulty_tier": "easy", "parameters": {"n_cards": 4}},
        seed=101,
        split="test",
    )
    _assert_valid_non_blank_png(cards_res.media_bytes)
    assert cards_res.media_kind == "image"
    assert cards_res.ground_truth["solution"] not in json.dumps(cards_res.metadata)

    sql_res = materialize_task(
        {
            "domain": "sqlfix",
            "difficulty_tier": "easy",
            "parameters": {"bug_class": "join_fanout"},
        },
        seed=55,
        split="test",
    )
    _assert_valid_non_blank_png(sql_res.media_bytes)
    assert sql_res.media_kind == "image"
    meta_dump = json.dumps(sql_res.metadata)
    assert sql_res.ground_truth["oracle_sql"] not in meta_dump
    assert sql_res.ground_truth["hidden_seed_sql"] not in meta_dump


def test_post_run_board_render_and_corpus_episode_preserve_media_indexing_and_inv2() -> (
    None
):
    grade = MaterializedGrade(
        verifier_id="wordle_exact.v1",
        graded=True,
        passed=False,
        score=0.4,
        reason="wordle_exact.v1: not solved after 2/6 guesses (max_greens=2, score=0.400)",
        details={"solved": False, "guesses_used": 2, "max_guesses": 6, "max_greens": 2},
    )
    scenario_doc = {
        "scenario_key": "wordle_hard_01",
        "split": "test",
        "media_kind": "image",
        "media_artifact_id": "sha256:" + "a" * 64,
        "media_mime": "image/png",
        "media_path": "scenarios/wordle_hard_01/media.png",
        "verifier_id": "wordle_exact.v1",
        "metadata": {"difficulty_tier": "hard", "hard_mode": True},
    }
    gt = {
        "target_word": "XYZZY",
        "hard_mode": True,
        "enforce_dictionary": True,
    }
    pstate = {
        "solved": False,
        "guesses_used": 2,
        "max_guesses": 6,
        "history": [
            {
                "guess": "crane",
                "feedback": ["absent", "absent", "absent", "absent", "absent"],
            },
            {
                "guess": "plumb",
                "feedback": ["absent", "absent", "absent", "absent", "absent"],
            },
        ],
    }

    # Same guesses/feedback with two different secret target_words produce byte-identical post-run PNGs!
    png_1 = render_procedural_post_run_board(
        scenario_doc, gt, procedural_state=pstate, grade=grade
    )
    png_2 = render_procedural_post_run_board(
        scenario_doc,
        {**gt, "target_word": "QUART"},
        procedural_state=pstate,
        grade=grade,
    )
    _assert_valid_non_blank_png(png_1)
    assert png_1 == png_2

    played_id = "sha256:" + "b" * 64
    ce = build_materialized_corpus_episode(
        scenario_doc, grade, played_media_artifact_id=played_id
    )
    # Existing media_artifact_id indexing is strictly preserved, while played board is attached alongside.
    assert ce["media_artifact_id"] == "sha256:" + "a" * 64
    assert ce["played_media_artifact_id"] == played_id
    assert ce["played_media_mime"] == "image/png"
    assert ce["reference_redacted"] is True
    assert "XYZZY" not in json.dumps(ce)

    # Legacy procedural scenario without initial media_artifact_id falls back cleanly to played_media_artifact_id.
    legacy_doc = {
        **scenario_doc,
        "media_kind": "",
        "media_artifact_id": "",
        "media_mime": "",
        "media_path": "",
    }
    ce_legacy = build_materialized_corpus_episode(
        legacy_doc, grade, played_media_artifact_id=played_id
    )
    assert ce_legacy["media_artifact_id"] == played_id
    assert ce_legacy["media_kind"] == "image"
    assert ce_legacy["played_media_artifact_id"] == played_id


@dataclass
class _StubUploader:
    uploads: list[tuple[ArtifactKind, str, bytes]] = field(default_factory=list)

    async def upload_artifact(
        self,
        data: bytes,
        *,
        kind: ArtifactKind,
        scenario_key: str | None = None,
        deadline: float | None = None,
    ) -> str | None:
        del deadline
        self.uploads.append((kind, str(scenario_key or ""), data))
        return f"sha256:{len(self.uploads):064x}"


def test_materialized_suite_runner_uploads_post_run_played_wordle_board(
    tmp_path: Path,
) -> None:
    bundle = tmp_path / "bundle"
    sc_dir = bundle / "scenarios" / "wordle_demo"
    sc_dir.mkdir(parents=True)
    init_png = render_wordle_board(difficulty_tier="easy", task_id="wordle_demo")
    (sc_dir / "media.png").write_bytes(init_png)
    (sc_dir / "scenario.json").write_text(
        json.dumps(
            {
                "key": "wordle_demo",
                "scenario_key": "wordle_demo",
                "name": "Wordle Demo",
                "brief": "Deduce a 5-letter word.",
                "instruction": "Solve the 5-letter Wordle puzzle.",
                "split": "test",
                "media_kind": "image",
                "media_mime": "image/png",
                "media_path": "scenarios/wordle_demo/media.png",
                "media_artifact_id": "sha256:" + "1" * 64,
                "verifier_id": "wordle_exact.v1",
                "metadata": {"difficulty_tier": "easy", "hard_mode": False},
            }
        ),
        encoding="utf-8",
    )
    gt_dir = bundle / "private" / "ground_truth"
    gt_dir.mkdir(parents=True)
    (gt_dir / "wordle_demo.json").write_text(
        json.dumps(
            {
                "target_word": "crane",
                "hard_mode": False,
                "verifier_id": "wordle_exact.v1",
            }
        ),
        encoding="utf-8",
    )

    class _FakeClient:
        def __init__(self) -> None:
            self.calls = 0
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self._create)
            )

        async def _create(self, **_kw: Any) -> Any:
            self.calls += 1
            tc = SimpleNamespace(
                id=f"tc_{self.calls}",
                type="function",
                function=SimpleNamespace(
                    name="guess", arguments=json.dumps({"word": "crane"})
                ),
            )
            msg = SimpleNamespace(
                role="assistant",
                content="",
                tool_calls=[tc],
                model_dump=lambda **_k: {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": "guess",
                                "arguments": tc.function.arguments,
                            },
                        }
                    ],
                },
            )
            return SimpleNamespace(
                choices=[SimpleNamespace(message=msg)],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
            )

    uploader = _StubUploader()
    job = SimpleNamespace(
        agent=SimpleNamespace(
            connector="hosted_agent",
            config={
                "name": "wordle_agent",
                "model": "vertex_ai/gemini-3.7-flash",
                "instructions": "Play Wordle.",
            },
        )
    )
    ctx = CallRunnerContext(
        job=job,  # type: ignore[arg-type]
        bundle_dir=bundle,
        work_directory=tmp_path,
        evidence_seam=None,  # type: ignore[arg-type]
        target_provider_secret_values=(),
        attempt_number=1,
        usage_reporter=None,
    )
    runner = MaterializedSuiteRunner(
        bundle_dir=bundle,
        adapter=uploader,
        context=ctx,
        client_factory=_FakeClient,
    )
    scenario = SimpleNamespace(
        scenario_key="wordle_demo",
        source_scenario_key="wordle_demo",
        scenario_id="sc-1",
        sub_goals=(),
    )
    receipt = asyncio.run(runner.run_scenario(scenario))  # type: ignore[arg-type]
    assert receipt.status == "passed"
    screenshot_uploads = [
        u for u in uploader.uploads if u[0] is ArtifactKind.SCREENSHOT
    ]
    assert len(screenshot_uploads) == 1
    _assert_valid_non_blank_png(screenshot_uploads[0][2])
    ce = (receipt.benchmark_artifacts or {}).get("corpus_episode") or {}
    assert ce["media_artifact_id"] == "sha256:" + "1" * 64
    assert ce["played_media_artifact_id"]
    assert ce["played_media_mime"] == "image/png"
    assert ce["reference_redacted"] is True


def test_f2_wordle_board_omits_task_id_and_seed_and_hmac_isolates_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import random
    from PIL import ImageDraw

    drawn_texts: list[str] = []
    orig_text = ImageDraw.ImageDraw.text

    def _spy_text(self: Any, xy: Any, text: Any, *args: Any, **kwargs: Any) -> Any:
        drawn_texts.append(str(text))
        return orig_text(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", _spy_text)

    secret_looking_id = "wordle-hard-0000002a"
    png = render_wordle_board(
        difficulty_tier="hard",
        hard_mode=True,
        adversarial=True,
        task_id=secret_looking_id,
    )
    _assert_valid_non_blank_png(png)
    joined = "\n".join(drawn_texts)
    assert secret_looking_id not in joined
    assert "0000002a" not in joined

    # Defense-in-depth rejects raw seed in public_payload too.
    with pytest.raises(ValueError, match="INV-2 violation"):
        render_procedural_board(
            "wordle", public_payload={"seed": 42, "hard_mode": True}
        )

    # Mixing seal_secret via HMAC-SHA256 changes selected target_word and prevents raw Random(seed) recovery,
    # while staying 100% deterministic for the same (seed, seal_secret).
    from fi.alk.synth.procedural.wordle import partition_wordle_tiers

    pool = partition_wordle_tiers()["medium"]
    diff_secret_diverged = False
    raw_seed_diverged = False
    for s in range(10, 22):
        r_a1 = materialize_task(
            {
                "domain": "wordle",
                "difficulty_tier": "medium",
                "parameters": {"adversarial": False},
            },
            seed=s,
            split="test",
            seal_secret=b"workspace-seal-secret-alpha-0001",
        )
        r_a2 = materialize_task(
            {
                "domain": "wordle",
                "difficulty_tier": "medium",
                "parameters": {"adversarial": False},
            },
            seed=s,
            split="test",
            seal_secret=b"workspace-seal-secret-alpha-0001",
        )
        r_b = materialize_task(
            {
                "domain": "wordle",
                "difficulty_tier": "medium",
                "parameters": {"adversarial": False},
            },
            seed=s,
            split="test",
            seal_secret=b"workspace-seal-secret-beta-0002!",
        )
        assert r_a1.ground_truth["target_word"] == r_a2.ground_truth["target_word"]
        assert "seed" not in r_a1.metadata
        if r_a1.ground_truth["target_word"] != r_b.ground_truth["target_word"]:
            diff_secret_diverged = True
        if r_a1.ground_truth["target_word"] != random.Random(s).choice(pool):
            raw_seed_diverged = True
    assert diff_secret_diverged
    assert raw_seed_diverged


def test_f6_real_export_schedule_state_and_no_empty_post_run_boards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PIL import ImageDraw

    # 1. PortSim supports real futureagi.schedule-state.v1 (job/resource/start/end/units).
    p_init = render_portsim_board(
        task_public=_sample_portsim_public(), difficulty_tier="medium"
    )
    p_real = render_portsim_board(
        task_public=_sample_portsim_public(),
        difficulty_tier="medium",
        schedule_state={
            "schema_version": "futureagi.schedule-state.v1",
            "assignments": [
                {"job": 0, "resource": 1, "start": 2, "end": 8, "units": 2},
                {"job": 1, "resource": 2, "start": 5, "end": 10, "units": 3},
                {"job": 2, "resource": 4, "start": 12, "end": 19, "units": 2},
            ],
        },
        passed=True,
        score=0.98,
        feasible=True,
    )
    _assert_valid_non_blank_png(p_real)
    assert p_real != p_init

    # 2. AirOps supports real futureagi.schedule-state.v1 (missing flight -> cancelled).
    drawn_airops: list[str] = []
    orig_text = ImageDraw.ImageDraw.text

    def _spy_text(self: Any, xy: Any, text: Any, *args: Any, **kwargs: Any) -> Any:
        drawn_airops.append(str(text))
        return orig_text(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", _spy_text)
    a_init = render_airops_board(
        task_public=_sample_airops_public(), difficulty_tier="medium"
    )
    a_real = render_airops_board(
        task_public=_sample_airops_public(),
        difficulty_tier="medium",
        schedule_state={
            "schema_version": "futureagi.schedule-state.v1",
            "assignments": [
                {
                    "job": "F1",
                    "resource": "N600JB",
                    "start": 90,
                    "end": 240,
                    "units": 1,
                },
                {
                    "job": "F2",
                    "resource": "N600JB",
                    "start": 300,
                    "end": 450,
                    "units": 1,
                },
                {
                    "job": "F3",
                    "resource": "N601JB",
                    "start": 95,
                    "end": 170,
                    "units": 1,
                },
            ],
        },
        passed=True,
        score=0.88,
    )
    _assert_valid_non_blank_png(a_real)
    assert a_real != a_init
    assert any("CXL: 1" in t or "CXL" in t for t in drawn_airops)

    # 3. Missing played state returns None (NEVER emits empty SOLVED Wordle or unmodified Gantt).
    pass_grade = MaterializedGrade(
        verifier_id="wordle_exact.v1",
        graded=True,
        passed=True,
        score=1.0,
        reason="solved",
    )
    assert (
        render_procedural_post_run_board(
            {"verifier_id": "wordle_exact.v1", "metadata": {"difficulty_tier": "hard"}},
            {"target_word": "crane"},
            procedural_state=None,
            calls=(),
            grade=pass_grade,
        )
        is None
    )
    assert (
        render_procedural_post_run_board(
            {"verifier_id": "portsim_berth.v1"},
            {"world_init": _sample_portsim_public()},
            procedural_state=None,
            calls=(),
        )
        is None
    )
    assert (
        render_procedural_post_run_board(
            {"verifier_id": "airops_recovery.v1"},
            {"world_init": _sample_airops_public()},
            procedural_state=None,
            calls=(),
        )
        is None
    )
    assert (
        render_procedural_post_run_board(
            {"verifier_id": "card_arithmetic.v1"},
            {"cards": [{"rank": 3}, {"rank": 8}], "target": 24},
            answer="",
        )
        is None
    )
    assert (
        render_procedural_post_run_board(
            {"verifier_id": "sqlfix_result.v1"},
            _sample_sqlfix_public(),
            answer="",
        )
        is None
    )

    # 4. Reconstructs Wordle guesses and PortSim schedule_state from recorded tool calls.
    from_wordle_calls = render_procedural_post_run_board(
        {"verifier_id": "wordle_exact.v1", "metadata": {"difficulty_tier": "medium"}},
        {"target_word": "crane"},
        calls=[
            {
                "tool": "guess",
                "arguments": {"word": "crane"},
                "result": {
                    "ok": True,
                    "guess": "crane",
                    "feedback": ["correct"] * 5,
                    "solved": True,
                },
            }
        ],
        grade=pass_grade,
    )
    _assert_valid_non_blank_png(from_wordle_calls)

    from_portsim_calls = render_procedural_post_run_board(
        {"verifier_id": "portsim_berth.v1", "metadata": {"difficulty_tier": "medium"}},
        {"world_init": _sample_portsim_public()},
        calls=[
            {
                "tool": "finalize_schedule",
                "arguments": {},
                "result": {
                    "schema_version": "futureagi.schedule-state.v1",
                    "assignments": [
                        {"job": 0, "resource": 1, "start": 2, "end": 8, "units": 2}
                    ],
                },
            }
        ],
    )
    _assert_valid_non_blank_png(from_portsim_calls)


def test_f7_fuzz_malformed_and_extreme_inputs_never_hang_or_crash() -> None:
    import time

    started = time.monotonic()

    # Extreme PortSim: 40 berth sections, huge storm horizon, NaN/None/bad strings.
    portsim_fuzz = render_portsim_board(
        task_public={
            "quay": "99Z",
            "first_section": 1,
            "last_section": 45,
            "ships": [
                {
                    "id": i,
                    "arrival": "bad" if i == 0 else i * 3,
                    "handling": None if i == 1 else 10**7,
                    "weight": float("inf") if i == 2 else 2,
                    "min_cranes": "two" if i == 3 else 2,
                }
                for i in range(30)
            ],
            "blocks": [{"first": 1, "last": 40, "start": -5, "end": 10**9}],
            "rules": {
                "crane_pool": "not-an-int",
                "no_moves": [{"start": 0, "end": 10**9}],
                "crane_outages": [{"start": None, "end": "inf"}],
            },
        },
        schedule_state={
            "assignments": [
                {
                    "job": "V0",
                    "resource": "B99",
                    "start": "bad",
                    "end": float("nan"),
                    "units": None,
                }
            ]
        },
        score=float("nan"),
    )
    _assert_valid_non_blank_png(portsim_fuzz)

    # Extreme AirOps: 28 tails, 10**9 horizon, malformed numbers.
    airops_fuzz = render_airops_board(
        task_public={
            "hub": "ORD",
            "horizon_end": 10**9,
            "tails": [{"id": f"N{i:03d}AA", "family": "A320"} for i in range(28)],
            "flights": [
                {
                    "id": f"F{i}",
                    "tail_id": f"N{i % 28:03d}AA",
                    "orig": "ORD",
                    "dest": "LAX",
                    "scheduled_dep_min": "bad" if i == 0 else i * 20,
                    "duration_min": None if i == 1 else 90,
                    "lb": "oops" if i == 2 else 15,
                }
                for i in range(25)
            ],
            "caps": {"ORD:dep": {"bad": "x", "1": 0, "999999": 1}},
            "crew_timeout_metadata": [{"flight_id": "F0"}],
        },
        score=float("inf"),
    )
    _assert_valid_non_blank_png(airops_fuzz)

    # Extreme Cards: 20 cards including non-int rank strings and None.
    cards_fuzz = render_cards_board(
        cards=[{"rank": "3/2"}, {"rank": None}] + [{"rank": i} for i in range(1, 19)],
        target="24",  # type: ignore[arg-type]
        expression=" + ".join(["1"] * 400),
        score=float("nan"),
    )
    _assert_valid_non_blank_png(cards_fuzz)

    # Extreme Wordle: oversized max_guesses, word_length, and 50 malformed guesses.
    wordle_fuzz = render_wordle_board(
        max_guesses=999,
        word_length=999,
        guesses=[{"guess": "crane", "feedback": ["correct", None, "present"]}] * 50,
        score=float("inf"),
    )
    _assert_valid_non_blank_png(wordle_fuzz)

    # Extreme SQLFix: massive SQL and None fields.
    sqlfix_fuzz = render_sqlfix_board(
        bug_class="join_fanout",
        ddl_sql="CREATE TABLE t (id INT);\n" * 100,
        buggy_sql="SELECT * FROM t;\n" * 100,
        business_spec="x " * 500,
        submitted_sql="SELECT 1;\n" * 100,
    )
    _assert_valid_non_blank_png(sqlfix_fuzz)

    elapsed = time.monotonic() - started
    assert elapsed < 3.0, f"fuzz renders took too long: {elapsed:.2f}s"


def test_f10_portsim_vessel_berth_labels_cards_wrapping_and_wordle_max_guesses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PIL import ImageDraw

    drawn: list[str] = []
    orig_text = ImageDraw.ImageDraw.text

    def _spy_text(self: Any, xy: Any, text: Any, *args: Any, **kwargs: Any) -> Any:
        drawn.append(str(text))
        return orig_text(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", _spy_text)

    # PortSim distinguishes B{section} berths from V{id} vessels.
    drawn.clear()
    _assert_valid_non_blank_png(
        render_portsim_board(
            task_public=_sample_portsim_public(), difficulty_tier="medium"
        )
    )
    assert "Berth B1" in drawn and "Berth B5" in drawn
    assert any(t.startswith("V0") for t in drawn)
    assert "Berth S1" not in drawn and "S1" not in drawn

    # Wordle header uses actual max_guesses (not hardcoded 6).
    drawn.clear()
    _assert_valid_non_blank_png(
        render_wordle_board(difficulty_tier="hard", max_guesses=8, word_length=5)
    )
    assert any("8 ATTEMPTS" in t for t in drawn)

    # >8 cards (12 cards) wrap cleanly into 2 rows inside the 1200x720 canvas.
    drawn.clear()
    _assert_valid_non_blank_png(
        render_cards_board(cards=list(range(1, 13)), target=197, difficulty_tier="hard")
    )
    assert "12" in drawn


def test_r2_f1_f6_opaque_task_id_and_airops_wordle_secret_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import random

    from fi.alk.synth.procedural import airops as airops_mod
    from fi.alk.synth.procedural.factory import derive_seed
    from fi.alk.synth.procedural.wordle import partition_wordle_tiers

    # 1. R2-F6: Wordle direct API (seal_secret=None) produces an opaque task_id (no raw seed hex)
    #    and cannot be reconstructed from secret-less derive_seed.
    pool = partition_wordle_tiers()["medium"]
    unkeyed_diverged = False
    for s in range(100, 114):
        res = materialize_task(
            {
                "domain": "wordle",
                "difficulty_tier": "medium",
                "parameters": {"adversarial": False},
            },
            seed=s,
            split="test",
        )
        raw_hex = f"{s & 0xFFFFFFFF:08x}"
        assert raw_hex not in res.metadata["task_id"]
        assert "seed" not in res.metadata
        unkeyed_seed = derive_seed(s, "wordle", "medium", res.metadata["task_id"])
        if res.ground_truth["target_word"] != random.Random(unkeyed_seed).choice(pool):
            unkeyed_diverged = True
    assert unkeyed_diverged

    # 2. R2-F1: AirOps derives task_seed & day_index via HMAC seal_secret, emits opaque task_id,
    #    omits raw seed from metadata, and cannot be rebuilt from raw seed.
    captured_calls: list[dict[str, Any]] = []
    orig_build = airops_mod.build_procedural_airops_task

    def _spy_build(task_id: str, **kwargs: Any) -> dict[str, Any]:
        captured_calls.append({"task_id": task_id, **kwargs})
        return orig_build(task_id, **kwargs)

    class _FakeSol:
        def __init__(self) -> None:
            self.objective = 120.0
            self.bound = 120.0
            self.proven = True
            self.status = "optimal"
            self.deps: dict[str, int] = {}

    monkeypatch.setattr(airops_mod, "build_procedural_airops_task", _spy_build)
    monkeypatch.setattr(
        airops_mod,
        "_solve_airops_task",
        lambda _task, **_kw: (_FakeSol(), _FakeSol()),
    )
    monkeypatch.setattr(
        airops_mod,
        "_deterministic_mip_solution_dict",
        lambda _sol: {"objective": 120.0, "proven": True},
    )

    air_a1 = materialize_task(
        {"domain": "airops", "difficulty_tier": "medium"},
        seed=42,
        split="test",
        seal_secret=b"airops-secret-alpha-000000000001",
    )
    air_a2 = materialize_task(
        {"domain": "airops", "difficulty_tier": "medium"},
        seed=42,
        split="test",
        seal_secret=b"airops-secret-alpha-000000000001",
    )
    air_b = materialize_task(
        {"domain": "airops", "difficulty_tier": "medium"},
        seed=42,
        split="test",
        seal_secret=b"airops-secret-beta-0000000000002",
    )

    assert "0000002a" not in air_a1.metadata["task_id"]
    assert "seed" not in air_a1.metadata
    assert air_a1.metadata["task_id"] == air_a2.metadata["task_id"]
    assert air_a1.metadata["task_id"] != air_b.metadata["task_id"]
    assert captured_calls[0]["task_seed"] != 42
    assert captured_calls[0]["task_seed"] == captured_calls[1]["task_seed"]
    assert captured_calls[0]["task_seed"] != captured_calls[2]["task_seed"]

    # Naive reconstruction using raw seed=42 does NOT match sealed world_digest.
    naive_task = orig_build(
        air_a1.metadata["task_id"],
        split="test",
        tier="medium",
        task_seed=42,
        day_index=42 % 365,
    )
    assert (
        airops_mod.airops_world_digest(naive_task)
        != air_a1.ground_truth["world_digest"]
    )


def test_r2_f7_overflow_non_iterable_guesses_and_200k_text_fast() -> None:
    import time

    started = time.monotonic()

    # 1. OverflowError on float(10**400) and non-iterable guesses=5 never crash.
    w_png = render_wordle_board(
        guesses=5,  # type: ignore[arg-type]
        score=10**400,  # type: ignore[arg-type]
        solved=True,
    )
    _assert_valid_non_blank_png(w_png)

    p_png = render_portsim_board(
        task_public={
            **_sample_portsim_public(),
            "ships": [
                {
                    "id": 0,
                    "arrival": 1,
                    "handling": 4,
                    "weight": 10**400,
                }
            ],
        },
        score=10**400,  # type: ignore[arg-type]
    )
    _assert_valid_non_blank_png(p_png)

    # 2. 200,000-char unbroken token in business_spec & 200,000-char Cards expression finish fast.
    huge_token = "A" * 200_000
    s_png = render_sqlfix_board(
        **_sample_sqlfix_public() | {"business_spec": huge_token},
        submitted_sql="SELECT " + huge_token,
    )
    _assert_valid_non_blank_png(s_png)

    c_png = render_cards_board(
        cards=[3, 3, 8, 8],
        target=24,
        expression="(" + "1+" * 100_000 + "1)",
        passed=False,
        error=huge_token,
    )
    _assert_valid_non_blank_png(c_png)

    elapsed = time.monotonic() - started
    assert elapsed < 1.5, f"R2-F7 adversarial text/overflow renders took {elapsed:.2f}s"
