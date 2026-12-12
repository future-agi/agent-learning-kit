"""Tests for the URL-to-Gym pairwise visual & structural critic loop."""

from __future__ import annotations

import json
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness.authoring_runtime_validation import RepairProblem
from fi.alk.harness.run.vision_client import Unmeasured
from fi.alk.harness.url_gym.blueprint import (
    Origin,
    SiteBlueprint,
    StateCapture,
    UrlGymTrack,
)
from fi.alk.harness.url_gym.classify import TrackDecision
from fi.alk.harness.url_gym.compile_replay import build_url_gym_provenance
from fi.alk.harness.url_gym.visual_critic import (
    HARD_DEFECT_PROBLEM_CODE,
    MAX_CRITIC_ITERATIONS,
    RUBRIC_AXES,
    RUBRIC_DEFECT_PROBLEM_CODE,
    compute_structural_distance,
    evaluate_route_critique,
    run_visual_critic_loop,
    select_stratified_reference_states,
)


def _make_grayscale_png(width: int, height: int, pixel_fn: Any) -> bytes:
    """Create a deterministic 8-bit grayscale PNG without external dependencies."""
    sig = b"\x89PNG\r\n\x1a\n"

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # Filter type 0 (None)
        for x in range(width):
            raw_rows.append(max(0, min(255, int(pixel_fn(x, y)))))
    idat = zlib.compress(bytes(raw_rows))
    return sig + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _png_gradient_lr() -> bytes:
    """Monotone increasing left-to-right gradient -> dHash 0000000000000000."""
    return _make_grayscale_png(18, 16, lambda x, _y: int((x * 255) / 17))


def _png_gradient_rl() -> bytes:
    """Monotone decreasing left-to-right gradient -> dHash ffffffffffffffff."""
    return _make_grayscale_png(18, 16, lambda x, _y: 255 - int((x * 255) / 17))


def _sample_ax_tree(*, include_ignored: bool = True, drop_submit: bool = False) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = [
        {"role": {"value": "RootWebArea"}, "name": {"value": "App"}},
        {"role": {"value": "navigation"}, "name": {"value": "Main Nav"}},
        {"role": {"value": "heading"}, "name": {"value": "Orders"}},
        {"role": {"value": "textbox"}, "name": {"value": "Search orders"}},
    ]
    if not drop_submit:
        nodes.append({"role": {"value": "button"}, "name": {"value": "Create Order"}})
    if include_ignored:
        nodes.append(
            {
                "role": {"value": "button"},
                "name": {"value": "Hidden Ignored Button"},
                "ignored": True,
            }
        )
    return {"nodes": nodes}


@dataclass(frozen=True)
class _DummySiteState:
    url: str
    path_template: str = ""
    dhash: str = ""


# ---------------------------------------------------------------------------
# 1. Stratified Route Selection
# ---------------------------------------------------------------------------


def test_select_stratified_reference_states_covers_distinct_templates_and_caps_at_12() -> None:
    states: list[dict[str, Any]] = [
        {"url": "https://shop.example.com/", "path_template": "/"},
        # 10 order detail states with numeric IDs (all collapse to /orders/{id})
        *[
            {"url": f"https://shop.example.com/orders/{i}"}
            for i in range(100, 110)
        ],
        # UUID paths (collapse to /items/{id})
        {"url": "https://shop.example.com/items/550e8400-e29b-41d4-a716-446655440000"},
        {"url": "https://shop.example.com/items/123e4567-e89b-12d3-a456-426614174000"},
        # Long hex paths (collapse to /commits/{id})
        {"url": "https://shop.example.com/commits/deadbeef0123456789abcdef"},
        {"url": "https://shop.example.com/commits/0123456789abcdefdeadbeef"},
        # Distinct static templates
        {"url": "https://shop.example.com/cart"},
        {"url": "https://shop.example.com/checkout"},
        {"url": "https://shop.example.com/settings/profile"},
        {"url": "https://shop.example.com/settings/billing"},
        {"url": "https://shop.example.com/help"},
    ]

    selected_first = select_stratified_reference_states(states)
    selected_second = select_stratified_reference_states(states)

    # Deterministic and capped at 12
    assert len(selected_first) == 12
    assert selected_first == selected_second

    # All 9 distinct templates must be represented in the first 9 picks
    first_nine_urls = [s["url"] for s in selected_first[:9]]
    assert first_nine_urls == [
        "https://shop.example.com/",
        "https://shop.example.com/orders/100",
        "https://shop.example.com/items/550e8400-e29b-41d4-a716-446655440000",
        "https://shop.example.com/commits/deadbeef0123456789abcdef",
        "https://shop.example.com/cart",
        "https://shop.example.com/checkout",
        "https://shop.example.com/settings/profile",
        "https://shop.example.com/settings/billing",
        "https://shop.example.com/help",
    ]
    # Remaining 3 slots fill round-robin from templates with extra states
    assert selected_first[9]["url"] == "https://shop.example.com/orders/101"
    assert (
        selected_first[10]["url"]
        == "https://shop.example.com/items/123e4567-e89b-12d3-a456-426614174000"
    )
    assert (
        selected_first[11]["url"]
        == "https://shop.example.com/commits/0123456789abcdefdeadbeef"
    )


def test_select_stratified_supports_state_capture_and_site_state_objects() -> None:
    states = [
        StateCapture(id=0, url="https://app.example.com/", path_template="/"),
        StateCapture(id=1, url="https://app.example.com/tickets/1", path_template="/tickets/1"),
        StateCapture(id=2, url="https://app.example.com/tickets/2", path_template="/tickets/2"),
        _DummySiteState(url="https://app.example.com/boards"),
    ]
    selected = select_stratified_reference_states(states, max_routes=3)
    assert len(selected) == 3
    assert [s.url for s in selected] == [
        "https://app.example.com/",
        "https://app.example.com/tickets/1",
        "https://app.example.com/boards",
    ]
    assert select_stratified_reference_states(states, max_routes=0) == []
    assert select_stratified_reference_states([]) == []


# ---------------------------------------------------------------------------
# 2. Structural Distance (dHash + AX Landmark Recall + Live Browser Rendering)
# ---------------------------------------------------------------------------


def test_structural_distance_dhash_and_ax_recall_skipping_ignored_nodes() -> None:
    ref_png = _png_gradient_lr()
    diff_png = _png_gradient_rl()

    # Identical screenshot + full AX landmark recall (ignored=True node omitted on clone) -> 0.0
    state_same = {
        "url": "https://app.example.com/orders",
        "reference_screenshot": ref_png,
        "reference_ax_tree": _sample_ax_tree(include_ignored=True, drop_submit=False),
    }
    critique_same = evaluate_route_critique(
        state_same,
        render_fn=lambda url: {
            "url": url,
            "screenshot": ref_png,
            "actual_ax_tree": _sample_ax_tree(include_ignored=False, drop_submit=False),
        },
        enable_vlm=False,
    )
    assert critique_same.dhash_distance == 0
    assert critique_same.ax_landmark_recall == 1.0
    assert critique_same.reference_landmarks_count == 4
    assert critique_same.actual_landmarks_count == 4
    assert critique_same.structural_distance == 0.0
    assert critique_same.passed_structural is True

    # Maximally distant screenshot (64/64) + 3/4 AX recall (0.75) -> 0.5*1.0 + 0.5*0.25 = 0.625
    critique_diff = evaluate_route_critique(
        state_same,
        render_fn=lambda url: {
            "url": url,
            "screenshot": diff_png,
            "actual_ax_tree": _sample_ax_tree(include_ignored=False, drop_submit=True),
        },
        enable_vlm=False,
    )
    assert critique_diff.dhash_distance == 64
    assert critique_diff.ax_landmark_recall == 0.75
    assert critique_diff.structural_distance == pytest.approx(0.625)
    assert critique_diff.passed_structural is False

    # Precomputed hex dHash math
    assert compute_structural_distance(0, 1.0) == 0.0
    assert compute_structural_distance(64, 0.0) == 1.0
    assert compute_structural_distance(16, 0.75) == pytest.approx(0.25)


def test_evaluate_route_critique_via_live_browser_sets_1280x800_and_loads_blueprint_refs(
    tmp_path: Path,
) -> None:
    ref_png = _png_gradient_lr()
    ref_dir = tmp_path / "reference"
    ax_dir = tmp_path / "ax"
    ref_dir.mkdir(parents=True)
    ax_dir.mkdir(parents=True)
    (ref_dir / "state_7.png").write_bytes(ref_png)
    (ax_dir / "state_7.json").write_text(
        json.dumps(_sample_ax_tree(include_ignored=True)), encoding="utf-8"
    )

    state = StateCapture(
        id=7,
        url="https://acme.example.com/dashboard?token=secret123",
        path_template="/dashboard",
        screenshot_ref="reference/state_7.png",
        ax_tree_ref="ax/state_7.json",
    )

    cdp_calls: list[tuple[str, dict[str, Any]]] = []
    navigated: list[str] = []

    class _FakeBrowser:
        def cdp_call(
            self,
            method: str,
            params: dict[str, Any] | None = None,
            *,
            internal: bool = True,
            timeout: float = 15.0,
        ) -> dict[str, Any]:
            assert internal is True
            cdp_calls.append((method, dict(params or {})))
            if method == "Accessibility.getFullAXTree":
                return _sample_ax_tree(include_ignored=False)
            return {}

        def navigate(self, url: str) -> None:
            navigated.append(url)

        def snapshot(self) -> dict[str, Any]:
            return {
                "url": navigated[-1],
                "console_errors": [],
                "network_events": [
                    {"phase": "response", "url": navigated[-1], "status": 200}
                ],
                "document_responses": [{"url": navigated[-1], "status": 200}],
            }

        def screenshot(self) -> bytes:
            return ref_png

    critique = evaluate_route_critique(
        state,
        browser=_FakeBrowser(),
        clone_base_url="http://acme-clone.test",
        blueprint_root=tmp_path,
        enable_vlm=False,
    )

    assert navigated == ["http://acme-clone.test/dashboard?token=secret123"]
    assert (
        "Emulation.setDeviceMetricsOverride",
        {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
    ) in cdp_calls
    assert any(m == "Accessibility.getFullAXTree" for m, _ in cdp_calls)
    assert critique.dhash_distance == 0
    assert critique.ax_landmark_recall == 1.0
    assert critique.structural_distance == 0.0
    assert critique.hard_defect_count == 0
    # Query secrets stripped in stored route labels
    assert "secret123" not in critique.route
    assert "secret123" not in critique.reference_url


# ---------------------------------------------------------------------------
# 3. All 4 Hard Defect Types
# ---------------------------------------------------------------------------


def test_hard_defects_detect_console_page_csp_and_same_origin_http_errors() -> None:
    state = {
        "url": "https://clone.test/orders/42",
        "reference_dhash": "0000000000000000",
    }

    def _render(url: str) -> dict[str, Any]:
        return {
            "url": url,
            "actual_dhash": "0000000000000000",
            "console_errors": [
                "TypeError: cannot read properties of undefined (reading 'items')",
                {
                    "method": "Runtime.exceptionThrown",
                    "params": {
                        "exceptionDetails": {
                            "text": "Uncaught ReferenceError: orderStore is not defined"
                        }
                    },
                },
            ],
            "page_errors": ["Unhandled promise rejection in App.tsx"],
            "log_entries": [
                {
                    "entry": {
                        "source": "security",
                        "text": "Refused to execute inline script because it violates the following Content Security Policy directive: default-src 'self'",
                    }
                }
            ],
            "document_responses": [
                {"url": "https://clone.test/orders/42", "status": 500, "method": "GET"}
            ],
            "network_events": [
                # Duplicate of document_responses -> deduplicated
                {"phase": "response", "url": "https://clone.test/orders/42", "status": 500, "method": "GET"},
                # Same-origin 404 API call -> flagged
                {"phase": "response", "url": "https://clone.test/api/orders/42?key=secret", "status": 404, "method": "GET"},
                # Request-only phase -> ignored
                {"phase": "request", "url": "https://clone.test/api/orders/42", "status": 500},
                # Same-origin 200 -> ignored
                {"phase": "response", "url": "https://clone.test/api/health", "status": 200},
                # Cross-origin 503 -> NOT a same-origin HTTP error
                {"phase": "response", "url": "https://third-party.cdn.test/font.woff2", "status": 503},
            ],
        }

    critique = evaluate_route_critique(state, render_fn=_render, enable_vlm=False)
    kinds = [d.kind for d in critique.hard_defects]

    assert kinds.count("console_error") == 1
    assert kinds.count("page_error") == 2
    assert kinds.count("csp_violation") == 1
    assert kinds.count("same_origin_http_error") == 2

    http_defects = [d for d in critique.hard_defects if d.kind == "same_origin_http_error"]
    assert {d.status for d in http_defects} == {404, 500}
    assert all("third-party.cdn.test" not in d.url for d in http_defects)
    assert all("secret" not in d.detail for d in http_defects)


# ---------------------------------------------------------------------------
# 4. Pairwise VLM Rubric via vision_client.vision_chat + Unmeasured Fallback
# ---------------------------------------------------------------------------


def test_pairwise_vlm_rubric_uses_vision_chat_and_parses_structured_defects() -> None:
    ref_png = _png_gradient_lr()
    clone_png = _png_gradient_lr()
    seen_messages: list[list[dict[str, Any]]] = []

    def _fake_evaluator(messages: list[dict[str, Any]], _model: str) -> dict[str, Any]:
        seen_messages.append(messages)
        return {
            "defects": [
                {
                    "axis": "navigation_affordances",
                    "severity": "high",
                    "description": "Primary sidebar navigation links are missing",
                    "suggested_fix": "Render sidebar nav links from routes manifest",
                },
                {
                    "axis": "data-density",
                    "severity": "low",
                    "description": "Table rows have slightly wider vertical padding",
                    "suggested_fix": "Tighten row padding to py-2",
                },
            ],
            "overall_score": 0.72,
        }

    state = {
        "url": "https://acme.test/orders",
        "reference_screenshot": ref_png,
        "reference_ax_tree": _sample_ax_tree(include_ignored=False),
    }

    # Uses real vision_client.vision_chat with injectable evaluator
    critique = evaluate_route_critique(
        state,
        render_fn=lambda url: {
            "url": url,
            "screenshot": clone_png,
            "actual_ax_tree": _sample_ax_tree(include_ignored=False),
        },
        enable_vlm=True,
        vision_evaluator=_fake_evaluator,
    )

    assert len(seen_messages) == 1
    sys_content = seen_messages[0][0]["content"]
    for axis in RUBRIC_AXES:
        assert axis in sys_content
    user_parts = seen_messages[0][1]["content"]
    image_parts = [p for p in user_parts if p.get("type") == "image_url"]
    assert len(image_parts) == 2
    assert image_parts[0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert image_parts[1]["image_url"]["url"].startswith("data:image/png;base64,")

    assert critique.vlm_measured is True
    assert critique.vlm_overall_score == 0.72
    assert len(critique.vlm_defects) == 2
    assert critique.vlm_defects[0].axis == "navigation_affordances"
    assert critique.vlm_defects[0].severity == "high"
    assert critique.vlm_defects[1].axis == "data_density"
    assert critique.vlm_defects[1].severity == "low"
    assert critique.high_vlm_defect_count == 1


def test_vlm_unmeasured_and_invalid_json_degrade_gracefully_while_enforcing_hard_defects() -> None:
    ref_png = _png_gradient_lr()
    diff_png = _png_gradient_rl()
    state = {
        "url": "https://acme.test/checkout",
        "reference_screenshot": ref_png,
        "reference_ax_tree": _sample_ax_tree(include_ignored=False),
    }

    # Case A: Unmeasured (e.g. missing API key)
    critique_unmeasured = evaluate_route_critique(
        state,
        render_fn=lambda url: {
            "url": url,
            "screenshot": diff_png,
            "actual_ax_tree": _sample_ax_tree(include_ignored=False, drop_submit=True),
            "console_errors": ["Uncaught Error: checkout init failed"],
        },
        enable_vlm=True,
        vision_fn=lambda _messages: Unmeasured(reason="no API key configured"),
    )
    assert critique_unmeasured.vlm_measured is False
    assert critique_unmeasured.vlm_unmeasured_reason == "no API key configured"
    assert critique_unmeasured.vlm_defects == ()
    assert critique_unmeasured.hard_defect_count == 1
    assert critique_unmeasured.dhash_distance == 64
    assert critique_unmeasured.passed_structural is False

    # Case B: Invalid JSON string from injected vision_fn
    critique_bad_json = evaluate_route_critique(
        state,
        render_fn=lambda url: {
            "url": url,
            "screenshot": ref_png,
            "actual_ax_tree": _sample_ax_tree(include_ignored=False),
        },
        enable_vlm=True,
        vision_fn=lambda _messages: "{not valid json",
    )
    assert critique_bad_json.vlm_measured is False
    assert "invalid JSON" in (critique_bad_json.vlm_unmeasured_reason or "")
    assert critique_bad_json.passed_structural is True


# ---------------------------------------------------------------------------
# 5. Bounded Critic Loop: Cap <= 3, RepairProblem Emission, Early Exit,
#    Regression Best-Candidate Selection, and Provenance Dict
# ---------------------------------------------------------------------------


def test_critic_loop_clamps_iterations_to_max_3_and_emits_repair_problems() -> None:
    ref_png = _png_gradient_lr()
    diff_png = _png_gradient_rl()
    states = [
        {
            "url": "https://acme.test/items",
            "reference_screenshot": ref_png,
            "reference_ax_tree": _sample_ax_tree(include_ignored=False),
        }
    ]
    repair_calls: list[tuple[int, tuple[RepairProblem, ...]]] = []

    def _on_repair(iteration: int, problems: tuple[RepairProblem, ...]) -> str:
        repair_calls.append((iteration, problems))
        return f"candidate-after-{iteration}"

    result = run_visual_critic_loop(
        states,
        render_fn=lambda url: {
            "url": url,
            "screenshot": diff_png,
            "actual_ax_tree": _sample_ax_tree(include_ignored=False),
            "console_errors": ["TypeError: boom"],
        },
        max_iterations=99,  # Must be strictly clamped to MAX_CRITIC_ITERATIONS (3)
        enable_vlm=True,
        vision_fn=lambda _msgs: {
            "defects": [
                {
                    "axis": "form_controls",
                    "severity": "critical",
                    "description": "Submit button disabled permanently",
                    "suggested_fix": "Wire onSubmit handler",
                }
            ],
            "overall_score": 0.25,
        },
        on_repair=_on_repair,
    )

    assert MAX_CRITIC_ITERATIONS == 3
    assert result.iterations_run == 3
    assert len(result.history) == 3
    assert [c[0] for c in repair_calls] == [1, 2]
    assert [h.candidate_id for h in result.history] == [
        "iter-1",
        "candidate-after-1",
        "candidate-after-2",
    ]
    assert result.passed_structural_gate is False

    # Verify RepairProblem codes and soft severity
    assert all(isinstance(p, RepairProblem) for p in result.problems)
    assert all(p.severity == "soft" for p in result.problems)
    codes = {p.code for p in result.problems}
    assert HARD_DEFECT_PROBLEM_CODE in codes
    assert RUBRIC_DEFECT_PROBLEM_CODE in codes


def test_critic_loop_early_exits_when_all_gates_pass_even_with_low_vlm_defect() -> None:
    ref_png = _png_gradient_lr()
    states = [
        {
            "url": f"https://acme.test/page-{i}",
            "reference_screenshot": ref_png,
            "reference_ax_tree": _sample_ax_tree(include_ignored=False),
        }
        for i in range(5)
    ]
    repair_calls: list[int] = []

    result = run_visual_critic_loop(
        states,
        render_fn=lambda url: {
            "url": url,
            "screenshot": ref_png,
            "actual_ax_tree": _sample_ax_tree(include_ignored=False),
        },
        enable_vlm=True,
        vision_fn=lambda _msgs: {
            "defects": [
                {
                    "axis": "feedback_states",
                    "severity": "low",
                    "description": "Minor toast fade duration difference",
                    "suggested_fix": "Adjust transition to 200ms",
                }
            ],
            "overall_score": 0.96,
        },
        on_repair=lambda it, _probs: repair_calls.append(it),
    )

    assert result.iterations_run == 1
    assert result.best_iteration == 1
    assert result.passed_structural_gate is True
    assert result.best_summary.passed_early_exit is True
    assert repair_calls == []


def test_critic_loop_selects_best_candidate_when_iteration_2_regresses() -> None:
    ref_png = _png_gradient_lr()
    diff_png = _png_gradient_rl()
    states = [
        {
            "url": "https://acme.test/board",
            "path_template": "/board",
            "reference_screenshot": ref_png,
            "reference_ax_tree": _sample_ax_tree(include_ignored=False),
        }
    ]

    current_iter = {"n": 1}

    def _render(url: str) -> dict[str, Any]:
        it = current_iter["n"]
        if it == 1:
            # Best candidate: 0 hard defects, dHash 0, AX recall 1.0 (only 1 high VLM defect)
            return {
                "url": url,
                "screenshot": ref_png,
                "actual_ax_tree": _sample_ax_tree(include_ignored=False),
            }
        if it == 2:
            # Regression: 2 hard defects + bad screenshot + missing AX landmark
            return {
                "url": url,
                "screenshot": diff_png,
                "actual_ax_tree": _sample_ax_tree(include_ignored=False, drop_submit=True),
                "console_errors": ["TypeError: broken state"],
                "page_errors": ["Uncaught Error: crash"],
            }
        # Iteration 3: still has 1 hard defect -> worse than iteration 1 (0 hard defects)
        return {
            "url": url,
            "screenshot": ref_png,
            "actual_ax_tree": _sample_ax_tree(include_ignored=False),
            "console_errors": ["ReferenceError: stale handler"],
        }

    def _vision(_messages: list[dict[str, Any]]) -> dict[str, Any]:
        it = current_iter["n"]
        if it == 1:
            return {
                "defects": [
                    {
                        "axis": "layout",
                        "severity": "high",
                        "description": "Right panel overlaps header",
                        "suggested_fix": "Fix flex container overflow",
                    }
                ],
                "overall_score": 0.78,
            }
        if it == 2:
            return {
                "defects": [
                    {
                        "axis": "layout",
                        "severity": "critical",
                        "description": "Blank page rendered",
                        "suggested_fix": "Fix runtime crash",
                    },
                    {
                        "axis": "form_controls",
                        "severity": "high",
                        "description": "Form missing",
                        "suggested_fix": "Restore form component",
                    },
                ],
                "overall_score": 0.1,
            }
        return {"defects": [], "overall_score": 0.9}

    def _on_repair(iteration: int, _problems: tuple[RepairProblem, ...]) -> str:
        current_iter["n"] = iteration + 1
        return f"cand-{iteration + 1}"

    result = run_visual_critic_loop(
        states,
        render_fn=_render,
        vision_fn=_vision,
        initial_candidate_id="cand-1",
        on_repair=_on_repair,
    )

    assert result.iterations_run == 3
    assert result.best_iteration == 1
    assert result.best_candidate_id == "cand-1"
    assert result.best_summary == result.history[0]
    assert result.best_summary.hard_defect_count == 0
    assert result.history[1].hard_defect_count == 2
    assert result.history[2].hard_defect_count == 1
    assert result.passed_structural_gate is True
    assert result.problems == result.history[0].problems

    # Verify provenance dict feeds cleanly into build_url_gym_provenance
    prov_piece = result.to_provenance_dict()
    assert prov_piece["critic_iterations"] == 3
    assert prov_piece["best_iteration"] == 1
    assert prov_piece["best_candidate_id"] == "cand-1"
    assert prov_piece["structural_score"] == 1.0
    assert prov_piece["structural_scores"] == {"/board": 1.0}

    bp = SiteBlueprint(
        target_url="https://acme.example.com/board",
        canonical_slug="acme",
        capture_epoch_ms=1765238400000,
        prng_seed=42,
        origins=(Origin(host="acme.example.com"),),
    )
    decision = TrackDecision(
        track=UrlGymTrack.CLONE,
        reasons=("crud_app",),
        mutation_endpoints=(),
        overlay_reads=(),
    )
    full_prov = build_url_gym_provenance(
        bp,
        decision,
        canonical_host="acme.test",
        critic_iterations=prov_piece["critic_iterations"],
        structural_score=prov_piece["structural_score"],
        structural_scores=prov_piece["structural_scores"],
    )
    assert full_prov["critic_iterations"] == 3
    assert full_prov["structural_score"] == 1.0
    assert full_prov["structural_scores"] == {"/board": 1.0}
