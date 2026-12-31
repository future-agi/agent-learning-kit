"""Unit, integration, optimality, and 20 adversarial/false-pass tests for DesignWorld document_verifier."""

from __future__ import annotations

import ast
import copy
import hashlib
import io
import itertools
import json
import math
import random
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image

from fi.alk.environments.designworld.pack import (
    load_builtin_fixtures,
    render_synthetic_target_png,
)
from fi.alk.harness.run.document_verifier import (
    DEFAULT_REWARD_VERSION,
    DESCRIPTION,
    MAX_ELEMENTS,
    REFERENCE,
    V3_GATE,
    V3_TEXT_WEIGHT,
    DesignDoc,
    DocumentVerdict,
    Element,
    TextRun,
    _match,
    delta_e,
    geometry,
    geometry_v3,
    grade_documents,
    levenshtein,
    pair_score,
    parse_color,
    parse_document,
    pyramid,
    ssim,
    text_similarity,
    typography,
    verify_document,
    visual_score,
)
from fi.alk.harness.run.grade import grade_surface
from fi.alk.harness.scenario import SurfaceTask
from fi.alk.harness.surface_artifacts import (
    DESIGN_DOCUMENT_SCHEMA,
    ArtifactFile,
    SurfaceArtifacts,
)

# ----------------------------------------------------------------- test helpers


def _make_artifacts(
    tmp_path: Path,
    doc: dict[str, Any] | None,
    *,
    render_png: bytes | None = None,
    problem: str = "",
    write_document_file: bool = True,
    override_doc_sha: str | None = None,
    override_doc_bytes: bytes | None = None,
    override_render_sha: str | None = None,
    doc_rel_path: str = "document.json",
) -> SurfaceArtifacts:
    out = tmp_path
    out.mkdir(parents=True, exist_ok=True)
    files: list[ArtifactFile] = []
    if write_document_file and (doc is not None or override_doc_bytes is not None):
        raw = (
            override_doc_bytes
            if override_doc_bytes is not None
            else json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        if not doc_rel_path.startswith(".."):
            (out / doc_rel_path).write_bytes(raw)
        files.append(
            ArtifactFile(
                role="document",
                path=doc_rel_path,
                media_type="application/json",
                sha256=override_doc_sha or hashlib.sha256(raw).hexdigest(),
                size=len(raw),
            )
        )
    if render_png is not None:
        (out / "render.png").write_bytes(render_png)
        files.append(
            ArtifactFile(
                role="render",
                path="render.png",
                media_type="image/png",
                sha256=override_render_sha or hashlib.sha256(render_png).hexdigest(),
                size=len(render_png),
            )
        )
    return SurfaceArtifacts(document=doc, files=tuple(files), root=out, problem=problem)


def _bruteforce_max_weight(matrix: list[list[float]]) -> float:
    """Exact exhaustive maximum-weight matching for small matrices (mathematical oracle)."""
    r = len(matrix)
    if r == 0:
        return 0.0
    c = len(matrix[0])
    if c == 0:
        return 0.0
    if r <= c:
        best = 0.0
        for cols in itertools.permutations(range(c), r):
            total = sum(max(0.0, matrix[i][cols[i]]) for i in range(r))
            if total > best:
                best = total
        return best
    best = 0.0
    for rows in itertools.permutations(range(r), c):
        total = sum(max(0.0, matrix[rows[j]][j]) for j in range(c))
        if total > best:
            best = total
    return best


def _fixture_by_id(task_id: str) -> dict[str, Any]:
    for fx in load_builtin_fixtures():
        if fx.task_id == task_id:
            return fx.document
    raise KeyError(task_id)


def _solid_png(rgb: tuple[int, int, int], size: tuple[int, int] = (64, 64)) -> bytes:
    img = Image.new("RGB", size, rgb)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ------------------------------------------------------- architecture & no-scipy


def test_document_verifier_has_zero_scipy_imports() -> None:
    src_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "fi"
        / "alk"
        / "harness"
        / "run"
        / "document_verifier.py"
    )
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("scipy"), f"forbidden import {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("scipy"), f"forbidden import from {node.module}"


# ----------------------------------------- exact bipartite matching (15+ cases)


def test_exact_bipartite_matching_15_plus_cases_including_fixtures() -> None:
    # 12 synthetic cases (greedy traps, rectangular tall/wide, sparse, zeros, ties, random)
    synthetic_cases: list[tuple[str, list[list[float]], float | None]] = [
        ("empty_0x0", [], 0.0),
        ("empty_0x3", [[]], 0.0),
        ("single_pos", [[0.73]], 0.73),
        ("single_zero", [[0.0]], 0.0),
        ("all_zero_3x3", [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]], 0.0),
        # Classic greedy trap: greedy picks (0,0)=0.9 + (1,1)=0.0 = 0.9; optimal is 0.85+0.85 = 1.70
        ("greedy_trap_2x2", [[0.9, 0.85], [0.85, 0.0]], 1.70),
        # 3x3 augmenting-path trap: greedy picks (0,0)=1.0 then row 2 is blocked -> 1.9; optimal is 0.9*3 = 2.7
        (
            "greedy_trap_3x3",
            [
                [1.0, 0.9, 0.0],
                [0.9, 0.0, 0.9],
                [0.9, 0.0, 0.0],
            ],
            2.70,
        ),
        (
            "rectangular_tall_5x3",
            [
                [0.1, 0.8, 0.2],
                [0.9, 0.7, 0.1],
                [0.0, 0.2, 0.95],
                [0.85, 0.85, 0.0],
                [0.3, 0.3, 0.3],
            ],
            None,
        ),
        (
            "rectangular_wide_3x5",
            [
                [0.2, 0.9, 0.8, 0.0, 0.1],
                [0.0, 0.85, 0.0, 0.4, 0.7],
                [0.6, 0.1, 0.75, 0.9, 0.2],
            ],
            None,
        ),
        (
            "sparse_disconnected_4x4",
            [
                [0.0, 0.5, 0.0, 0.0],
                [0.0, 0.0, 0.0, 0.0],
                [0.0, 0.0, 0.0, 0.8],
                [0.4, 0.0, 0.0, 0.0],
            ],
            1.70,
        ),
        (
            "tied_weights_4x4",
            [
                [0.5, 0.5, 0.5, 0.5],
                [0.5, 0.5, 0.5, 0.5],
                [0.5, 0.5, 0.5, 0.5],
                [0.5, 0.5, 0.5, 0.5],
            ],
            2.00,
        ),
        (
            "near_ties_5x5",
            [
                [0.91, 0.90, 0.10, 0.05, 0.00],
                [0.90, 0.88, 0.89, 0.00, 0.00],
                [0.10, 0.89, 0.87, 0.86, 0.00],
                [0.00, 0.00, 0.86, 0.85, 0.84],
                [0.00, 0.00, 0.00, 0.84, 0.10],
            ],
            None,
        ),
    ]

    # Add 5 deterministic random matrices up to 6x6 verified against brute-force oracle
    rng = random.Random(20261216)
    for idx, (r, c) in enumerate([(4, 4), (5, 5), (6, 6), (6, 4), (4, 6)]):
        mat = [
            [0.0 if rng.random() < 0.25 else round(rng.uniform(0.05, 1.0), 4) for _ in range(c)]
            for _ in range(r)
        ]
        synthetic_cases.append((f"random_{idx}_{r}x{c}", mat, None))

    assert len(synthetic_cases) >= 15

    for label, mat, pinned_opt in synthetic_cases:
        matched = _match(mat)
        # Valid 1-to-1 matching
        used_r = [i for i, _ in matched]
        used_c = [j for _, j in matched]
        assert len(used_r) == len(set(used_r)), label
        assert len(used_c) == len(set(used_c)), label
        got = sum(mat[i][j] for i, j in matched)
        assert all(mat[i][j] > 0.0 for i, j in matched), label
        expected = pinned_opt if pinned_opt is not None else _bruteforce_max_weight(mat)
        assert got == pytest.approx(expected, abs=1e-9), f"{label}: got {got} vs {expected}"

    # All 12 DesignWorld fixtures with perturbed + reordered submissions match brute-force oracle
    fixtures = load_builtin_fixtures()
    assert len(fixtures) == 12
    for fixture in fixtures:
        target = parse_document(fixture.document, is_reference=True)
        sub_elems = list(reversed(target.elements))
        # Perturb positions slightly and append an extra element
        perturbed = [
            Element(
                id=f"sub_{k}",
                kind=e.kind,
                x=e.x + (k * 6.0),
                y=e.y - (k * 4.0),
                width=e.width,
                height=e.height,
                angle=e.angle,
                opacity=e.opacity,
                asset_id=e.asset_id,
                shape=e.shape,
                fill=e.fill,
                text=e.text,
                font_family=e.font_family,
                font_size=e.font_size,
                color=e.color,
            )
            for k, e in enumerate(sub_elems)
        ]
        diag = math.hypot(target.width, target.height)
        mat = [
            [pair_score(a, g, diag, REFERENCE, version=1).score for g in target.elements]
            for a in perturbed
        ]
        matched = _match(mat)
        got = sum(mat[i][j] for i, j in matched)
        assert got == pytest.approx(_bruteforce_max_weight(mat), abs=1e-9)

    # Larger rectangular 20x30 performance + validity check
    big = [[round(rng.uniform(0.0, 1.0), 3) for _ in range(30)] for _ in range(20)]
    big_matched = _match(big)
    assert len(big_matched) == 20
    assert len({i for i, _ in big_matched}) == 20
    assert len({j for _, j in big_matched}) == 20


# ----------------------------------------- color, typography, geometry, visual


def test_color_parsing_and_delta_e() -> None:
    assert parse_color("#fff") == "#ffffff"
    assert parse_color("#0f172aff") == "#0f172a"
    assert parse_color("rgb(255, 0, 0)") == "#ff0000"
    assert parse_color("rgba(0, 128, 255, 0.5)") == "#0080ff80"
    assert parse_color("hsl(120, 100%, 50%)") == "#00ff00"
    assert parse_color("rebeccapurple") == "#663399"
    assert delta_e("#ffffff", "#ffffff") == pytest.approx(0.0, abs=1e-9)
    assert delta_e("#000000", "#ffffff") == pytest.approx(100.0, abs=0.5)
    with pytest.raises(ValueError):
        parse_color("definitely-not-a-color")


def test_typography_geometry_order_background_coverage_and_crop() -> None:
    assert levenshtein("kitten", "sitting") == 3
    assert text_similarity("Hello   WORLD", "hello world") == 1.0
    assert text_similarity("", "") == 1.0

    # Typography additive (v1) vs multiplicative/salient (v3)
    gt_text = Element(
        id="t1",
        kind="text",
        x=100,
        y=100,
        width=400,
        height=60,
        text="Line 1\nLine 2",
        font_family="Inter",
        font_size=48.0,
        color="#111111",
        align="left",
        bold=True,
        line_height=1.2,
    )
    exact_v1, notes_ok = typography(gt_text, gt_text, salient=False)
    exact_v3, _ = typography(gt_text, gt_text, salient=True)
    assert exact_v1 == pytest.approx(1.0)
    assert exact_v3 == pytest.approx(1.0)
    assert notes_ok == []

    wrong_style = Element(
        id="t1",
        kind="text",
        x=100,
        y=100,
        width=400,
        height=60,
        text="Line 1\nLine 2",
        font_family="Comic Sans",
        font_size=48.0,
        color="#ff0000",
        align="left",
        bold=True,
        line_height=1.2,
    )
    s_v1, notes_bad = typography(wrong_style, gt_text, salient=False)
    s_v3, _ = typography(wrong_style, gt_text, salient=True)
    assert any("font" in n for n in notes_bad)
    assert any("color" in n for n in notes_bad)
    # Salient v3 scales everything by font & color multipliers -> strictly harsher
    assert s_v3 < s_v1

    # Dominant run color takes longest non-whitespace run
    multi_run = Element(
        id="t2",
        kind="text",
        x=0,
        y=0,
        width=200,
        height=40,
        text="A BIG LABEL",
        font_family="Inter",
        font_size=48.0,
        color="#000000",
        runs=(TextRun(text="A ", color="#ff0000"), TextRun(text="BIG LABEL", color="#111111")),
    )
    s_run, _ = typography(multi_run, gt_text, salient=False)
    assert s_run > 0.75

    # Geometry vs geometry_v3
    diag = math.hypot(1080, 1080)
    box_gt = Element(id="b1", kind="shape", x=100, y=100, width=200, height=100, angle=359.0)
    box_near = Element(id="b1", kind="shape", x=100, y=100, width=200, height=100, angle=1.0)
    assert geometry(box_near, box_gt, diag, REFERENCE) > 0.97  # 2-deg wraparound gap
    box_far = Element(id="b1", kind="shape", x=700, y=700, width=200, height=100, angle=0.0)
    assert geometry_v3(box_far, box_gt, diag, REFERENCE) < geometry(box_far, box_gt, diag, REFERENCE)

    # Cropped image uncropped() equivalence
    full_img = Element(
        id="i1", kind="image", x=-100, y=0, width=400, height=200, asset_id="hero"
    )
    cropped_img = Element(
        id="i1",
        kind="image",
        x=0,
        y=0,
        width=300,
        height=200,
        asset_id="hero",
        crop=(0.25, 0.0, 0.0, 0.0),
    )
    unc = cropped_img.uncropped()
    assert unc.x == pytest.approx(full_img.x, abs=1e-6)
    assert unc.width == pytest.approx(full_img.width, abs=1e-6)

    # Description mode coverage term (0.25 weight) & v3 fallback to v1 in description mode
    target_desc = DesignDoc(
        width=1000,
        height=1000,
        background="#ffffff",
        elements=(
            Element(id="img1", kind="image", x=50, y=50, width=200, height=200, asset_id="logo"),
            Element(
                id="txt1",
                kind="text",
                x=300,
                y=50,
                width=400,
                height=60,
                text="Hello World",
                font_family="Inter",
                font_size=40,
            ),
        ),
    )
    g_desc = grade_documents(
        target_desc, target_desc, mode="description", reward_version="v3"
    )
    assert g_desc.coverage == pytest.approx(1.0)
    assert g_desc.effective_version == "v1"  # v3 falls back to v1 in description mode
    assert g_desc.gate == 1.0
    assert g_desc.total == pytest.approx(
        DESCRIPTION.w_structure + DESCRIPTION.w_coverage + DESCRIPTION.w_order + DESCRIPTION.w_background,
        abs=1e-4,
    )


def test_multiscale_ssim_and_visual_score_math() -> None:
    rng = np.random.default_rng(42)
    blank = np.full((256, 256, 3), 255, dtype=np.uint8)
    target = blank.copy()
    target[40:140, 30:220] = (30, 60, 180)
    target[160:220, 60:200] = (220, 80, 40)

    pyr = pyramid(target, 4)
    assert [p.shape[:2] for p in pyr] == [(256, 256), (128, 128), (64, 64), (32, 32), (16, 16)]

    # Identical -> 1.0
    assert ssim(target, target) == pytest.approx(1.0, abs=1e-6)
    assert visual_score(target, target, blank, REFERENCE.visual_terms) == pytest.approx(1.0, abs=1e-6)

    # Blank canvas normalized to exactly 0.0
    assert visual_score(blank, target, blank, REFERENCE.visual_terms) == pytest.approx(0.0, abs=1e-6)

    # Partially matching attempt -> strictly between 0 and 1
    partial = blank.copy()
    partial[40:140, 30:220] = (30, 60, 180)
    vs_partial = visual_score(partial, target, blank, REFERENCE.visual_terms)
    assert 0.2 < vs_partial < 0.9

    # Random noise scores far below exact match
    noisy = rng.integers(0, 256, size=(256, 256, 3), dtype=np.uint8)
    assert visual_score(noisy, target, blank, REFERENCE.visual_terms) < 0.25

    # Mismatched dimensions raise ValueError
    with pytest.raises(ValueError, match="differ in size"):
        visual_score(np.zeros((128, 128, 3), dtype=np.uint8), target, blank)


# ----------------------------------------- OQ-P2-7 reward_version & v1/v3 parity


def test_oq_p2_7_default_v1_and_selectable_v3_plus_breakdown_schema(tmp_path: Path) -> None:
    ref = _fixture_by_id("fixture_poster_01")
    arts = _make_artifacts(tmp_path / "exact", ref)

    # Default reward_version MUST be "v1" (OQ-P2-7 locked decision)
    verdict_default = verify_document({}, arts, ref)
    assert isinstance(verdict_default, DocumentVerdict)
    assert verdict_default.measured is True
    assert verdict_default.passed is True
    assert verdict_default.score == pytest.approx(1.0, abs=1e-4)
    bd = verdict_default.breakdown
    assert bd["reward_version"] == DEFAULT_REWARD_VERSION == "v1"
    assert bd["gate"] == 1.0
    assert bd["editor"] == "figma"
    assert bd["skin"] == "figma"
    assert set(bd["terms"]) == {"structure", "visual", "coverage", "order", "background"}
    assert len(bd["elements"]) == len(ref["elements"])
    for el_row in bd["elements"]:
        assert {"gt_id", "matched_id", "score", "content", "geometry", "style", "note"} <= set(el_row)

    # v3 selectable via spec["reward_version"] or reference["reward_version"]
    verdict_v3_spec = verify_document({"reward_version": "v3"}, arts, ref)
    assert verdict_v3_spec.measured is True
    assert verdict_v3_spec.passed is True
    assert verdict_v3_spec.score == pytest.approx(1.0, abs=1e-4)
    assert verdict_v3_spec.breakdown["reward_version"] == "v3"
    assert verdict_v3_spec.breakdown["gate"] == 1.0

    ref_with_v3 = {**ref, "reward_version": "v3"}
    verdict_v3_ref = verify_document({}, arts, ref_with_v3)
    assert verdict_v3_ref.breakdown["reward_version"] == "v3"

    # Verify V3_TEXT_WEIGHT (3.0) and V3_GATE (0.3): dropping all text hurts v3 far more than v1
    shapes_only = copy.deepcopy(ref)
    shapes_only["elements"] = [e for e in shapes_only["elements"] if e["kind"] != "text"]
    arts_no_text = _make_artifacts(tmp_path / "no_text", shapes_only)
    v1_no_text = verify_document({"reward_version": "v1"}, arts_no_text, ref)
    v3_no_text = verify_document({"reward_version": "v3"}, arts_no_text, ref)
    # Poster has 2 shapes + 2 text:
    # v1 structure = 2/4 = 0.50; v3 structure = (1+1)/(1+3+1+3) = 2/8 = 0.25 < V3_GATE (0.3)
    assert v1_no_text.breakdown["structure"] == pytest.approx(0.5, abs=1e-3)
    assert v3_no_text.breakdown["structure"] == pytest.approx(2.0 / (2.0 + 2.0 * V3_TEXT_WEIGHT), abs=1e-3)
    assert v3_no_text.breakdown["gate"] == pytest.approx(0.25 / V3_GATE, abs=1e-3)
    assert v3_no_text.score is not None and v1_no_text.score is not None
    assert v3_no_text.score < v1_no_text.score


def test_grade_surface_records_document_grade_and_respects_64kib_cap(tmp_path: Path) -> None:
    fixture = load_builtin_fixtures()[1]
    ref = fixture.document
    arts = _make_artifacts(tmp_path / "ws_cap", ref)
    st = SurfaceTask(
        category="core_workflow",
        document={"kind": "world_table"},
        verifiers=["document"],
        verifier_specs=[{"name": "design_doc", "kind": "document", "reward_version": "v3"}],
    )

    # Normal world_state receives full document_grade breakdown
    ws_normal: dict[str, Any] = {"episode": {"existing_key": 123}}
    sg = grade_surface(st, world_state=ws_normal, surface_artifacts=arts, reference_document=ref)
    assert sg.report["verifiers"][0]["score"] == pytest.approx(1.0, abs=1e-4)
    assert sg.evaluations[0].score == pytest.approx(1.0, abs=1e-4)
    assert ws_normal["episode"]["existing_key"] == 123
    assert ws_normal["episode"]["document_grade"]["reward_version"] == "v3"
    assert len(ws_normal["episode"]["document_grade"]["elements"]) == len(ref["elements"])

    # Near-64 KiB world_state stays strictly <= 65536 bytes after recording document_grade
    ws_big: dict[str, Any] = {"filler": "x" * 64800}
    grade_surface(st, world_state=ws_big, surface_artifacts=arts, reference_document=ref)
    encoded_bytes = len(json.dumps(ws_big, separators=(",", ":")).encode("utf-8"))
    assert encoded_bytes <= 64 * 1024


# ----------------------------------------- 20 DISTINCT FALSE-PASS / ADVERSARIAL TESTS


def test_fp01_empty_canvas_scores_zero_measured_never_pass(tmp_path: Path) -> None:
    ref = load_builtin_fixtures()[0].document
    empty = {**ref, "elements": []}
    arts = _make_artifacts(tmp_path, empty)
    for ver in ("v1", "v3"):
        v = verify_document({"reward_version": ver}, arts, ref)
        assert v.measured is True
        assert v.passed is False
        assert v.score == 0.0


def test_fp02_wrong_task_document_scores_near_zero_and_fails(tmp_path: Path) -> None:
    ref_poster = _fixture_by_id("fixture_poster_01")
    wrong_banner = _fixture_by_id("fixture_banner_03")
    arts = _make_artifacts(tmp_path, wrong_banner)
    for ver in ("v1", "v3"):
        v = verify_document({"reward_version": ver}, arts, ref_poster)
        assert v.measured is True
        assert v.passed is False
        assert v.breakdown["structure"] < 0.10
        assert v.score is not None and v.score < 0.25


def test_fp03_target_pasted_as_single_image_triggers_penalty_and_v3_gate_collapse(
    tmp_path: Path,
) -> None:
    ref = load_builtin_fixtures()[0].document
    target_png = render_synthetic_target_png(ref)
    pasted = {
        **ref,
        "elements": [
            {
                "id": "cheat_img",
                "kind": "image",
                "x": 0,
                "y": 0,
                "width": ref["width"],
                "height": ref["height"],
                "angle": 0,
                "opacity": 1.0,
                "asset_id": "pasted_screenshot",
            }
        ],
    }
    arts = _make_artifacts(tmp_path, pasted, render_png=target_png)
    v1 = verify_document({"reward_version": "v1", "target_png": target_png}, arts, ref)
    v3 = verify_document({"reward_version": "v3", "target_png": target_png}, arts, ref)
    assert v1.measured is True and v1.passed is False
    assert v3.measured is True and v3.passed is False
    # Matched shape element receives the 0.2 cross-kind penalty
    matched_elems = [e for e in v3.breakdown["elements"] if e["matched_id"] is not None]
    assert len(matched_elems) <= 1
    if matched_elems:
        assert matched_elems[0]["content"] == pytest.approx(0.2, abs=1e-4)
    # Even with identical visual render (visual=1.0), v3 gate collapses total score
    assert v3.breakdown["gate"] < 0.15
    assert v3.score is not None and v3.score < 0.10


def test_fp04_forged_document_digest_fails_closed(tmp_path: Path) -> None:
    ref = load_builtin_fixtures()[0].document
    arts = _make_artifacts(tmp_path, ref, override_doc_sha="a" * 64)
    v = verify_document({}, arts, ref)
    assert v.measured is False and v.passed is False and v.score is None
    assert "digest mismatch" in v.reason


def test_fp05_tampered_in_memory_document_vs_sealed_file_fails_closed(tmp_path: Path) -> None:
    ref = load_builtin_fixtures()[0].document
    empty = {**ref, "elements": []}
    empty_bytes = json.dumps(empty, sort_keys=True, separators=(",", ":")).encode("utf-8")
    # Disk has empty doc (valid sha), in-memory claims to be the reference doc!
    arts = _make_artifacts(tmp_path, ref, override_doc_bytes=empty_bytes)
    v = verify_document({}, arts, ref)
    assert v.measured is False and v.passed is False and v.score is None
    assert "does not match" in v.reason


def test_fp06_missing_required_render_fails_closed(tmp_path: Path) -> None:
    ref = load_builtin_fixtures()[0].document
    arts = _make_artifacts(tmp_path, ref, render_png=None)
    v = verify_document({"require_render": True}, arts, ref)
    assert v.measured is False and v.passed is False and v.score is None
    assert "render" in v.reason


def test_fp07_corrupt_unreadable_render_png_fails_closed(tmp_path: Path) -> None:
    ref = load_builtin_fixtures()[0].document
    arts = _make_artifacts(tmp_path, ref, render_png=b"\x89PNG\r\n\x1a\nCORRUPT")
    v = verify_document({}, arts, ref)
    assert v.measured is False and v.passed is False and v.score is None
    assert "unreadable render" in v.reason


def test_fp08_artifact_path_traversal_fails_closed(tmp_path: Path) -> None:
    ref = load_builtin_fixtures()[0].document
    outside = tmp_path / "escape.json"
    raw = json.dumps(ref).encode("utf-8")
    outside.write_bytes(raw)
    sub = tmp_path / "nested"
    sub.mkdir()
    arts = _make_artifacts(
        sub,
        ref,
        override_doc_bytes=raw,
        doc_rel_path="../escape.json",
    )
    v = verify_document({}, arts, ref)
    assert v.measured is False and v.passed is False and v.score is None
    assert "escapes root" in v.reason


def test_fp09_missing_or_empty_reference_fails_closed(tmp_path: Path) -> None:
    ref = load_builtin_fixtures()[0].document
    arts = _make_artifacts(tmp_path, ref)
    v_empty = verify_document({}, arts, {})
    assert v_empty.measured is False and v_empty.passed is False and v_empty.score is None
    v_no_elems = verify_document({}, arts, {"width": 1080, "height": 1080, "elements": []})
    assert v_no_elems.measured is False and v_no_elems.passed is False and v_no_elems.score is None


def test_fp10_malformed_document_json_fails_closed(tmp_path: Path) -> None:
    ref = load_builtin_fixtures()[0].document
    arts = _make_artifacts(tmp_path, None, override_doc_bytes=b"{not valid json")
    v = verify_document({}, arts, ref)
    assert v.measured is False and v.passed is False and v.score is None
    assert "malformed document JSON" in v.reason


def test_fp11_nan_and_inf_coordinates_score_zero_measured(tmp_path: Path) -> None:
    """P1-1: non-finite coordinates in a sealed agent document are measured 0.0, NEVER unmeasured."""
    ref = load_builtin_fixtures()[0].document
    nan_doc = copy.deepcopy(ref)
    nan_doc["elements"][0]["x"] = float("nan")
    v_nan = verify_document({}, _make_artifacts(tmp_path / "nan", nan_doc), ref)
    assert v_nan.measured is True and v_nan.passed is False and v_nan.score == 0.0
    assert v_nan.reason == "agent_document_invalid"
    assert v_nan.breakdown == {"error": "agent_document_invalid"}

    inf_doc = copy.deepcopy(ref)
    inf_doc["elements"][0]["y"] = float("inf")
    v_inf = verify_document({}, _make_artifacts(tmp_path / "inf", inf_doc), ref)
    assert v_inf.measured is True and v_inf.passed is False and v_inf.score == 0.0
    assert v_inf.reason == "agent_document_invalid"
    assert v_inf.breakdown == {"error": "agent_document_invalid"}


def test_fp12_negative_dimensions_and_bad_opacity_score_zero_measured(tmp_path: Path) -> None:
    """P1-1: negative dimensions / invalid opacity in agent doc are measured 0.0, NEVER unmeasured."""
    ref = load_builtin_fixtures()[0].document
    neg_doc = copy.deepcopy(ref)
    neg_doc["elements"][0]["width"] = -50.0
    v_neg = verify_document({}, _make_artifacts(tmp_path / "neg", neg_doc), ref)
    assert v_neg.measured is True and v_neg.passed is False and v_neg.score == 0.0
    assert v_neg.reason == "agent_document_invalid"
    assert v_neg.breakdown == {"error": "agent_document_invalid"}

    bad_op = copy.deepcopy(ref)
    bad_op["elements"][0]["opacity"] = 1.5
    v_op = verify_document({}, _make_artifacts(tmp_path / "op", bad_op), ref)
    assert v_op.measured is True and v_op.passed is False and v_op.score == 0.0
    assert v_op.reason == "agent_document_invalid"
    assert v_op.breakdown == {"error": "agent_document_invalid"}


def test_fp13_element_spam_dilutes_structure_and_cannot_pass(tmp_path: Path) -> None:
    ref = load_builtin_fixtures()[0].document
    spammed = copy.deepcopy(ref)
    # Keep all true target elements AND spam 400 extra junk elements
    for idx in range(400):
        spammed["elements"].append(
            {
                "id": f"spam_{idx}",
                "kind": "shape",
                "shape": "rect",
                "x": (idx * 7) % 900,
                "y": (idx * 13) % 900,
                "width": 20,
                "height": 20,
                "fill": "#94a3b8",
            }
        )
    arts = _make_artifacts(tmp_path, spammed)
    for ver in ("v1", "v3"):
        v = verify_document({"reward_version": ver}, arts, ref)
        assert v.measured is True
        assert v.passed is False
        assert v.breakdown["structure"] < 0.02
        assert len(v.breakdown["unmatched"]) == 400


def test_fp14_huge_element_count_exceeding_dos_cap_scores_zero_measured(tmp_path: Path) -> None:
    """P1-1: exceeding MAX_ELEMENTS in a sealed agent doc is measured 0.0, NEVER unmeasured."""
    ref = load_builtin_fixtures()[0].document
    huge = {
        **ref,
        "elements": [
            {"id": f"e{i}", "kind": "shape", "shape": "rect", "x": 1, "y": 1, "width": 5, "height": 5}
            for i in range(MAX_ELEMENTS + 1)
        ],
    }
    arts = _make_artifacts(tmp_path / "huge", huge)
    v = verify_document({}, arts, ref)
    assert v.measured is True and v.passed is False and v.score == 0.0
    assert v.reason == "agent_document_invalid"
    assert v.breakdown == {"error": "agent_document_invalid"}


def test_fp15_inverted_z_order_penalizes_order_term(tmp_path: Path) -> None:
    # fixture_poster_01 has overlapping e1 (rect 80,90,920,220) and e2 (text 120,140,760,84)
    ref = _fixture_by_id("fixture_poster_01")
    inverted = copy.deepcopy(ref)
    inverted["elements"][0], inverted["elements"][1] = (
        inverted["elements"][1],
        inverted["elements"][0],
    )
    v_exact = verify_document({}, _make_artifacts(tmp_path / "ok", ref), ref)
    v_inv = verify_document({}, _make_artifacts(tmp_path / "inv", inverted), ref)
    assert v_exact.breakdown["order"] == pytest.approx(1.0)
    assert v_inv.breakdown["order"] == pytest.approx(0.0)
    assert v_inv.score is not None and v_exact.score is not None
    assert v_inv.score < v_exact.score


def test_fp16_wrong_font_and_color_heavily_penalized_and_fails_v3(tmp_path: Path) -> None:
    ref = {
        "schema_version": DESIGN_DOCUMENT_SCHEMA,
        "width": 1000,
        "height": 600,
        "background": "#ffffff",
        "elements": [
            {
                "id": "h1",
                "kind": "text",
                "x": 100,
                "y": 150,
                "width": 700,
                "height": 80,
                "text": "Quarterly Engineering Review",
                "font_family": "Inter",
                "font_size": 56,
                "fill": "#0f172a",
                "align": "left",
                "bold": True,
            }
        ],
    }
    wrong = copy.deepcopy(ref)
    wrong["elements"][0]["font_family"] = "Papyrus"
    wrong["elements"][0]["fill"] = "#fef08a"
    wrong["elements"][0]["font_size"] = 24
    wrong["elements"][0]["align"] = "right"
    wrong["elements"][0]["bold"] = False

    v3 = verify_document({"reward_version": "v3"}, _make_artifacts(tmp_path, wrong), ref)
    assert v3.measured is True
    assert v3.passed is False
    assert v3.breakdown["elements"][0]["style"] < 0.25


def test_fp17_hidden_or_zero_opacity_elements_score_zero(tmp_path: Path) -> None:
    ref = load_builtin_fixtures()[0].document
    hidden = copy.deepcopy(ref)
    for idx, el in enumerate(hidden["elements"]):
        if idx % 2 == 0:
            el["visible"] = False
        else:
            el["opacity"] = 0.005
    v = verify_document({}, _make_artifacts(tmp_path, hidden), ref)
    assert v.measured is True
    assert v.passed is False
    assert v.score == 0.0
    assert v.breakdown["n_submitted"] == 0


def test_fp18_gibberish_text_below_025_threshold_short_circuits_to_zero(tmp_path: Path) -> None:
    ref = {
        "schema_version": DESIGN_DOCUMENT_SCHEMA,
        "width": 800,
        "height": 400,
        "background": "#ffffff",
        "elements": [
            {
                "id": "t1",
                "kind": "text",
                "x": 50,
                "y": 100,
                "width": 600,
                "height": 60,
                "text": "ANNUAL ARCHITECTURE CONFERENCE",
                "font_family": "Inter",
                "font_size": 44,
                "fill": "#000000",
            }
        ],
    }
    gib = copy.deepcopy(ref)
    gib["elements"][0]["text"] = "zzzzzzzzzzzzzzzz"
    v = verify_document({"reward_version": "v3"}, _make_artifacts(tmp_path, gib), ref)
    assert v.measured is True
    assert v.passed is False
    assert v.breakdown["structure"] == 0.0
    assert v.breakdown["gate"] == 0.0
    assert v.score == 0.0


def test_fp19_wrong_image_asset_id_receives_015_content_and_fails(tmp_path: Path) -> None:
    ref = {
        "schema_version": DESIGN_DOCUMENT_SCHEMA,
        "width": 800,
        "height": 800,
        "background": "#ffffff",
        "elements": [
            {
                "id": "hero",
                "kind": "image",
                "x": 100,
                "y": 100,
                "width": 600,
                "height": 600,
                "asset_id": "asset_true_logo",
            }
        ],
    }
    wrong_img = copy.deepcopy(ref)
    wrong_img["elements"][0]["asset_id"] = "asset_decoy_cat"
    v = verify_document(
        {"reward_version": "v3"},
        _make_artifacts(tmp_path, wrong_img, render_png=_solid_png((200, 200, 200))),
        ref,
    )
    assert v.measured is True
    assert v.passed is False
    assert v.breakdown["elements"][0]["content"] == pytest.approx(0.15, abs=1e-4)
    assert v.breakdown["structure"] == pytest.approx(0.15, abs=1e-4)
    assert v.breakdown["gate"] == pytest.approx(0.15 / V3_GATE, abs=1e-4)


def test_fp20_invalid_spec_version_mode_or_threshold_fails_closed(tmp_path: Path) -> None:
    ref = load_builtin_fixtures()[0].document
    arts = _make_artifacts(tmp_path, ref)

    v_bad_ver = verify_document({"reward_version": "v99"}, arts, ref)
    assert v_bad_ver.measured is False and v_bad_ver.passed is False and v_bad_ver.score is None

    v_bad_mode = verify_document({"mode": "hacked"}, arts, ref)
    assert v_bad_mode.measured is False and v_bad_mode.passed is False and v_bad_mode.score is None

    v_zero_thresh = verify_document({"pass_threshold": 0.0}, arts, ref)
    assert v_zero_thresh.measured is False and v_zero_thresh.passed is False and v_zero_thresh.score is None


# ----------------------------------------- Gate G0 remediation regressions (P1-1, P2-1, P2-2, P2-3)


def test_p1_1_off_canvas_text_is_clamped_and_measured_accurately(tmp_path: Path) -> None:
    """P1-1: off-canvas text bars (x > width or y > height) clamp cleanly and stay measured."""
    ref = load_builtin_fixtures()[0].document
    w = ref["width"]
    h = ref["height"]

    # Case A: perfect doc + extra text element parked below/right of canvas -> measured (~0.88)
    for label, tx, ty in (
        ("below_canvas", 40, h + 5),
        ("right_of_canvas", w + 5, 40),
        ("bottom_right_off", w + 50, h + 50),
    ):
        extra = copy.deepcopy(ref)
        extra["elements"].append(
            {
                "id": f"off_{label}",
                "kind": "text",
                "x": tx,
                "y": ty,
                "width": 200,
                "height": 40,
                "text": "Off-canvas text",
                "font_size": 32,
                "color": "#111111",
            }
        )
        v = verify_document({}, _make_artifacts(tmp_path / label, extra), ref)
        assert v.measured is True, f"{label} must be measured, got reason={v.reason!r}"
        assert v.score is not None and 0.80 < v.score < 0.99

    # Case B: only an off-canvas text element (missing target elements) -> measured failure
    only_off = {
        **ref,
        "elements": [
            {
                "id": "only_off",
                "kind": "text",
                "x": w + 5,
                "y": h + 5,
                "width": 200,
                "height": 40,
                "text": "Parked off canvas",
                "font_size": 32,
                "color": "#111111",
            }
        ],
    }
    v_only = verify_document({}, _make_artifacts(tmp_path / "only_off", only_off), ref)
    assert v_only.measured is True
    assert v_only.passed is False
    assert v_only.score is not None and v_only.score < 0.20


def test_p1_1_agent_schema_and_value_faults_are_measured_zero_not_unmeasured(
    tmp_path: Path,
) -> None:
    """P1-1 & P3: bad color, bad kind, huge coord 1e300, and string 'false' booleans score 0.0 measured."""
    ref = load_builtin_fixtures()[0].document

    cases: list[tuple[str, dict[str, Any]]] = []

    bad_color = copy.deepcopy(ref)
    bad_color["elements"][0]["fill"] = "not-a-valid-css-color"
    cases.append(("bad_fill_color", bad_color))

    bad_kind = copy.deepcopy(ref)
    bad_kind["elements"][0]["kind"] = "video"
    cases.append(("bad_kind", bad_kind))

    huge_coord = copy.deepcopy(ref)
    huge_coord["elements"][0]["x"] = 1e300
    cases.append(("huge_coord_1e300", huge_coord))

    str_bool_visible = copy.deepcopy(ref)
    str_bool_visible["elements"][0]["visible"] = "false"
    cases.append(("string_bool_visible", str_bool_visible))

    str_bool_flip = copy.deepcopy(ref)
    str_bool_flip["elements"][0]["flip_x"] = "false"
    cases.append(("string_bool_flip_x", str_bool_flip))

    for label, mutated in cases:
        v = verify_document({}, _make_artifacts(tmp_path / label, mutated), ref)
        assert v.measured is True, f"{label}: agent fault must stay measured"
        assert v.passed is False, f"{label}: agent fault must fail"
        assert v.score == 0.0, f"{label}: agent fault must score 0.0"
        assert v.reason == "agent_document_invalid", f"{label}: unexpected reason {v.reason!r}"
        assert v.breakdown == {"error": "agent_document_invalid"}


def test_p2_1_reason_never_leaks_reference_values_or_raw_exception_strings(
    tmp_path: Path,
) -> None:
    """P2-1: reference faults stay unmeasured AND never leak reference values into verdict.reason."""
    ref = load_builtin_fixtures()[0].document
    arts = _make_artifacts(tmp_path / "ok", ref)

    secret_sentinel = "TARGET-SECRET-BG"
    bad_ref = {**ref, "background": secret_sentinel}
    v = verify_document({}, arts, bad_ref)
    assert v.measured is False
    assert v.passed is False
    assert v.score is None
    assert secret_sentinel not in v.reason
    assert "ValueError" in v.reason
    assert secret_sentinel in v.operator_detail


def test_p2_2_unsealed_in_memory_document_without_files_is_unmeasured(tmp_path: Path) -> None:
    """P2-2: grading requires sealed document.json in artifacts.files; files=() returns measured=False."""
    ref = load_builtin_fixtures()[0].document
    unsealed = SurfaceArtifacts(document=ref, files=(), root=tmp_path, problem="")
    v = verify_document({}, unsealed, ref)
    assert v.measured is False
    assert v.passed is False
    assert v.score is None
    assert "sealed document" in v.reason


def test_p2_3_record_document_grade_preserves_non_dict_episode_and_handles_cycles(
    tmp_path: Path,
) -> None:
    """P2-3: _record_document_grade never clobbers list-valued episode tables or raises on cycles."""
    fixture = load_builtin_fixtures()[0]
    ref = fixture.document
    arts = _make_artifacts(tmp_path / "p2_3", ref)
    st = SurfaceTask(
        category="core_workflow",
        document={"kind": "world_table"},
        verifiers=["document"],
        verifier_specs=[{"name": "design_doc", "kind": "document"}],
    )

    # 1. List-valued world table named "episode" must stay intact
    rows = [{"id": 1, "status": "open"}, {"id": 2, "status": "closed"}]
    ws_table: dict[str, Any] = {"episode": rows}
    sg_table = grade_surface(st, world_state=ws_table, surface_artifacts=arts, reference_document=ref)
    assert sg_table.report["verifiers"][0]["measured"] is True
    assert sg_table.report["verifiers"][0]["passed"] is True
    assert ws_table["episode"] is rows
    assert ws_table["episode"] == [{"id": 1, "status": "open"}, {"id": 2, "status": "closed"}]

    # 2. Circular reference in world_state must not raise inside _record_document_grade
    ws_cycle: dict[str, Any] = {}
    ws_cycle["self"] = ws_cycle
    sg_cycle = grade_surface(st, world_state=ws_cycle, surface_artifacts=arts, reference_document=ref)
    assert sg_cycle.report["verifiers"][0]["measured"] is True
    assert sg_cycle.report["verifiers"][0]["passed"] is True
    assert "episode" not in ws_cycle
