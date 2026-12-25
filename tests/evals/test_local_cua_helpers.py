"""Unit tests for fi.evals.local.cua helpers."""

from __future__ import annotations

import base64
from io import BytesIO

import pytest

from fi.evals.local.cua import (
    bbox_area,
    bbox_center,
    bbox_iou,
    crop_bbox,
    element_match,
    extract_bbox_regions,
    load_screenshot,
    operation_f1,
    point_in_bbox,
    screenshot_dimensions,
    step_match,
    trajectory_distance,
)


class TestBBoxHelpers:
    def test_identity_iou_is_one(self):
        assert bbox_iou((0, 0, 10, 10), (0, 0, 10, 10)) == pytest.approx(1.0)
        assert bbox_iou(
            {"x": 0, "y": 0, "width": 10, "height": 10},
            {"x1": 0, "y1": 0, "x2": 10, "y2": 10},
        ) == pytest.approx(1.0)

    def test_disjoint_iou_is_zero(self):
        assert bbox_iou((0, 0, 10, 10), (20, 20, 30, 30)) == 0.0
        assert bbox_iou((0, 0, 10, 10), (10, 0, 20, 10)) == 0.0

    def test_partial_overlap_iou(self):
        # 5x10 intersection = 50; union = 100 + 100 - 50 = 150
        assert bbox_iou((0, 0, 10, 10), (5, 0, 15, 10)) == pytest.approx(1.0 / 3.0)

    def test_zero_area_bboxes(self):
        assert bbox_area((5, 5, 5, 10)) == 0.0
        assert bbox_area((10, 10, 5, 5)) == 0.0
        assert bbox_iou((5, 5, 5, 10), (0, 0, 10, 10)) == 0.0
        assert bbox_iou((5, 5, 5, 5), (5, 5, 5, 5)) == 0.0

    def test_center_and_point_in_bbox(self):
        assert bbox_center((0, 0, 10, 20)) == (5.0, 10.0)
        assert point_in_bbox((5, 10), (0, 0, 10, 20)) is True
        assert point_in_bbox({"x": 0, "y": 0}, (0, 0, 10, 20)) is True
        assert point_in_bbox((0, 0), (0, 0, 10, 20), inclusive=False) is False
        assert point_in_bbox((11, 10), (0, 0, 10, 20)) is False


class TestTrajectoryHelpers:
    def test_element_match_selector_point_and_bbox(self):
        assert element_match({"selector": "#submit"}, {"selector": "#SUBMIT"}) is True
        assert (
            element_match({"x": 5, "y": 5}, {"bbox": (0, 0, 10, 10)}) is True
        )
        assert (
            element_match({"bbox": (0, 0, 10, 10)}, {"bbox": (2, 0, 10, 10)}) is True
        )
        assert (
            element_match({"bbox": (0, 0, 10, 10)}, {"bbox": (20, 20, 30, 30)}) is False
        )

    def test_step_match_and_operation_f1_mismatched_lengths(self):
        pred = [
            {"action": "click", "x": 5, "y": 5},
            {"action": "type", "text": "hello"},
            {"action": "click", "selector": "#extra"},
        ]
        exp = [
            {"action": "click", "bbox": (0, 0, 10, 10)},
            {"action": "type", "text": "hello"},
        ]
        assert step_match(pred[0], exp[0]) is True
        assert step_match(pred[1], exp[1]) is True
        # 2 matches out of (3 predicted + 2 expected) => 4 / 5 = 0.8
        assert operation_f1(pred, exp) == pytest.approx(0.8)
        assert operation_f1([], []) == 1.0
        assert operation_f1(pred, []) == 0.0

    def test_trajectory_distance(self):
        steps = [
            {"action": "click", "selector": "#a"},
            {"action": "type", "text": "hi"},
        ]
        assert trajectory_distance(steps, steps) == 0.0
        assert trajectory_distance([], []) == 0.0
        assert trajectory_distance(steps, steps[:1]) == pytest.approx(0.5)
        assert (
            trajectory_distance(
                [{"action": "click", "selector": "#x"}],
                [{"action": "click", "selector": "#y"}],
            )
            == pytest.approx(1.0)
        )


class TestScreenshotHelpers:
    def test_load_crop_and_extract_regions(self):
        Image = pytest.importorskip("PIL.Image")
        img = Image.new("RGB", (100, 50), color=(255, 0, 0))
        buf = BytesIO()
        img.save(buf, format="PNG")
        raw = buf.getvalue()

        loaded = load_screenshot(raw)
        assert screenshot_dimensions(loaded) == (100, 50)

        cropped = crop_bbox(raw, (10, 5, 40, 25))
        assert cropped.size == (30, 20)

        regions = extract_bbox_regions(
            raw,
            [(0.1, 0.2, 0.5, 0.6)],
            normalized=True,
        )
        assert len(regions) == 1
        assert regions[0]["pixel_bbox"] == (10, 10, 50, 30)
        assert regions[0]["width"] == 40
        assert regions[0]["height"] == 20
        assert regions[0]["image"].size == (40, 20)

    def test_load_screenshot_from_realistic_raw_base64_and_path(self, tmp_path):
        Image = pytest.importorskip("PIL.Image")
        img = Image.new("RGB", (1280, 800), color=(12, 34, 56))
        buf = BytesIO()
        img.save(buf, format="PNG")
        raw = buf.getvalue()
        raw_b64 = base64.b64encode(raw).decode("ascii")
        assert len(raw_b64) > 1024

        assert screenshot_dimensions(load_screenshot(raw_b64)) == (1280, 800)
        assert crop_bbox(raw_b64, (10, 20, 110, 220)).size == (100, 200)
        assert screenshot_dimensions(f"data:image/png;base64,{raw_b64}") == (1280, 800)

        shot_path = tmp_path / "shot.png"
        shot_path.write_bytes(raw)
        assert screenshot_dimensions(str(shot_path)) == (1280, 800)
