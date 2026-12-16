"""Street Geolocation corpus adapter (CC BY-SA 4.0, Mapillary contributors).

Binding X-5 defaults transferred from Track A's measurements:
* ``cost_mode = "multiply"``
* ``hide_task_identity = True``
* Multi-turn ``look(heading_deg, pitch_deg, fov_deg)`` tool rendering views from the cached
  panorama, with EXIF GPS strictly stripped by re-encoding.
* Contributor attribution is recorded ONLY in post-grade metadata (never in public prompts or
  labels, because a contributor name can hint at a geographic location).
* Seal-time isolation enforces BOTH zero shared Mapillary ``sequence_id`` across splits AND
  zero train task within 1.0 km (Haversine) of any eval/validation/test task.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from typing import Any

from ....media import Media
from ...episode_driver import PublicTool
from ...releases import ReleaseError
from ..index import DraftTask, IndexedTask
from ..manifest import CorpusLicense, RenderPolicy
from ..render import render_panorama_view
from ..verdict import haversine_km
from . import CorpusAdapter

_CC_BY_SA_4_TEXT_SHA = hashlib.sha256(b"CC-BY-SA-4.0:StreetGeolocation:Mapillary").hexdigest()
MIN_TRAIN_EVAL_DISTANCE_KM = 1.0

LOOK_TOOL = PublicTool(
    name="look",
    description="Rotate the street-level camera to a new heading, pitch, and field of view.",
    input_schema={
        "type": "object",
        "properties": {
            "heading_deg": {
                "type": "number",
                "description": "Compass heading in degrees [0, 360).",
            },
            "pitch_deg": {
                "type": "number",
                "description": "Vertical camera pitch in degrees [-60, 60].",
            },
            "fov_deg": {
                "type": "number",
                "description": "Horizontal field of view in degrees [20, 120].",
            },
        },
        "required": ["heading_deg", "pitch_deg", "fov_deg"],
    },
)


class StreetGeolocationAdapter(CorpusAdapter):
    name = "street_geolocation"
    version = 1
    split_rule = "sequence-and-1km-isolation"
    META_COLUMNS = (
        "row_key",
        "task_id",
        "sequence_id",
        "split",
        "lat",
        "lon",
        "initial_heading_deg",
        "contributor",
    )
    MEDIA_COLUMN = "image"
    ROW_KEY_COLUMN = "row_key"
    cost_mode = "multiply"
    hide_task_identity = True

    def license(self) -> CorpusLicense:
        return CorpusLicense(
            spdx="CC-BY-SA-4.0",
            commercial_use=True,
            text_sha256=_CC_BY_SA_4_TEXT_SHA,
            attribution="Mapillary contributors (CC BY-SA 4.0)",
        )

    def tools(self) -> tuple[PublicTool, ...]:
        return (LOOK_TOOL,)

    def public_labels(self, family: str, row: Mapping[str, Any]) -> dict[str, str]:
        del row
        # Never expose country/city/contributor in public labels.
        return {"family": family}

    def tasks(
        self,
        row: Mapping[str, Any],
        *,
        source_file: int,
        row_group: int,
        row_offset: int,
        seed: int = 0,
    ) -> tuple[list[DraftTask], dict[str, int]]:
        del seed
        split = str(row.get("split") or "").strip().lower()
        if split == "eval":
            split = "test"
        if split not in ("train", "validation", "test"):
            return [], {"invalid_split": 1}

        lat = row.get("lat")
        lon = row.get("lon")
        seq_id = str(row.get("sequence_id") or "").strip()
        task_id = str(row.get("task_id") or "").strip()
        if lat is None or lon is None or not seq_id:
            return [], {"missing_coordinates": 1}
        lat_f, lon_f = float(lat), float(lon)
        if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
            return [], {"invalid_coordinates": 1}

        row_key = str(row.get("row_key") or task_id or f"{seq_id}:{row_group}:{row_offset}")
        heading = float(row.get("initial_heading_deg") or 0.0) % 360.0
        contributor = str(row.get("contributor") or "Mapillary contributors").strip()

        # Contributor attribution is stored inside answers (reference dict) and NEVER in public metadata!
        reference_payload = {
            "lat": lat_f,
            "lon": lon_f,
            "contributor": contributor,
        }
        task = DraftTask(
            source_file=source_file,
            row_group=row_group,
            row_offset=row_offset,
            row_key=row_key,
            document_id=seq_id,
            split=split,
            family="street_geolocation",
            language=None,
            region=None,
            prompt=(
                "Determine the geographic latitude and longitude of this street-level view. "
                "You may call look(heading_deg, pitch_deg, fov_deg) to inspect surrounding angles, "
                'then submit your final guess as "lat, lon".'
            ),
            metadata={"initial_heading_deg": heading, "hide_task_identity": True},
            reference=reference_payload,
            kind="latlon",
            public_labels=self.public_labels("street_geolocation", row),
            group_key="street_geolocation",
        )
        return [task], {}

    def check_isolation(self, tasks: Sequence[DraftTask]) -> None:
        """Enforce zero train tasks within 1.0 km of any validation/test task."""
        train_pts: list[tuple[str, float, float]] = []
        eval_pts: list[tuple[str, float, float]] = []
        for t in tasks:
            if not isinstance(t.reference, Mapping):
                continue
            lat = float(t.reference["lat"])
            lon = float(t.reference["lon"])
            if t.split == "train":
                train_pts.append((t.row_key, lat, lon))
            else:
                eval_pts.append((t.row_key, lat, lon))

        # Bounding-box prefilter (~0.01 deg latitude ~ 1.11 km) before exact Haversine.
        for tr_key, tr_lat, tr_lon in train_pts:
            for ev_key, ev_lat, ev_lon in eval_pts:
                if abs(tr_lat - ev_lat) > 0.02:
                    continue
                dist = haversine_km(tr_lat, tr_lon, ev_lat, ev_lon)
                if dist < MIN_TRAIN_EVAL_DISTANCE_KM:
                    raise ReleaseError(
                        "corpus_geo_leak",
                        f"train task {tr_key!r} is {dist:.3f} km from eval task {ev_key!r} "
                        f"(minimum isolation is {MIN_TRAIN_EVAL_DISTANCE_KM} km)",
                    )

    def render_observation(
        self,
        task: IndexedTask,
        raw_media: bytes,
        policy: RenderPolicy,
    ) -> tuple[Media, tuple[int, int] | None]:
        heading = float(task.metadata.get("initial_heading_deg") or 0.0)
        media = render_panorama_view(
            raw_media, heading_deg=heading, pitch_deg=0.0, fov_deg=90.0, policy=policy
        )
        return media, (512, 384)
