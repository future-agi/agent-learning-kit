"""Local Computer-Use Agent (CUA) geometry, trajectory, and screenshot helpers."""

from .bbox import bbox_area, bbox_center, bbox_iou, point_in_bbox
from .screenshot import (
    crop_bbox,
    extract_bbox_regions,
    load_screenshot,
    screenshot_dimensions,
)
from .trajectory import (
    element_match,
    operation_f1,
    step_match,
    trajectory_distance,
)

__all__ = [
    "bbox_area",
    "bbox_center",
    "bbox_iou",
    "crop_bbox",
    "element_match",
    "extract_bbox_regions",
    "load_screenshot",
    "operation_f1",
    "point_in_bbox",
    "screenshot_dimensions",
    "step_match",
    "trajectory_distance",
]
