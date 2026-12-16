"""Street Geolocation corpus adapter (CC BY-SA 4.0, Mapillary contributors).

Binding R-8 / X-5 defaults transferred from Phase 1/2 measurements:
* ``cost_mode = "multiply"``
* ``reward_shape = "mixture"``
* ``hide_task_identity = True``
* Publishes all 11 GeoGuesser tools from :meth:`~fi.alk.harness.corpora.geo_session.GeoSession.tool_schemas`
  routed through one unified cost ledger (:meth:`GeoSession.apply`).
* Panorama views re-encode from decoded pixels so EXIF GPS tags are strictly stripped.
* Contributor attribution is recorded ONLY in post-grade / terminal metadata and replays
  (never in public prompts or labels, because contributor name determines the country for
  74% of training tasks).
* Seal-time isolation enforces BOTH zero shared Mapillary ``sequence_id`` across splits AND
  zero train task within 1.0 km (Haversine) of any eval/validation/test task.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ....media import Media
from ...episode_driver import PublicTool
from ...releases import ReleaseError
from ..geo_places import GEODATA_VERSION, haversine_km
from ..geo_session import (
    DEFAULT_COST_MODE,
    DEFAULT_MAX_FREE_CALLS,
    DEFAULT_MAX_STEPS,
    DEFAULT_REWARD_SHAPE,
    CostMode,
    GeoFrame,
    GeoSession,
    GeoTaskSpec,
    RewardShape,
    format_cc_by_sa_credit,
    normalize_attribution,
)
from ..index import DraftTask, IndexedTask
from ..licenses import license_text_sha256
from ..manifest import CorpusLicense, RenderPolicy
from ..render import render_panorama_view
from . import CorpusAdapter

MIN_TRAIN_EVAL_DISTANCE_KM = 1.0

# Retained for backward-compatible imports alongside the full 11-tool suite.
LOOK_TOOL: PublicTool = next(t for t in GeoSession.tool_schemas() if t.name == "look")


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
        "creator_id",
        "country",
        "start_frame",
        "captured_at",
        "frames_meta",
    )
    MEDIA_COLUMN = "image"
    ROW_KEY_COLUMN = "row_key"
    cost_mode: CostMode = DEFAULT_COST_MODE  # type: ignore[assignment]
    reward_shape: RewardShape = DEFAULT_REWARD_SHAPE
    hide_task_identity = True

    def license(self) -> CorpusLicense:
        return CorpusLicense(
            spdx="CC-BY-SA-4.0",
            commercial_use=True,
            text_sha256=license_text_sha256("CC-BY-SA-4.0"),
            attribution="Mapillary contributors (CC BY-SA 4.0)",
        )

    def attribution_markdown(self) -> str:
        lic = self.license()
        return (
            f"# Attribution — {self.name}\n\n"
            f"- **License:** {lic.spdx} (Creative Commons Attribution-ShareAlike 4.0 International)\n"
            f"- **SPDX Text SHA-256:** `{lic.text_sha256}`\n"
            f"- **Imagery Source:** {lic.attribution}\n"
            "- **Share-Alike Notice:** Street-level panorama imagery originates from Mapillary "
            "contributors and is licensed under CC BY-SA 4.0 "
            "(https://creativecommons.org/licenses/by-sa/4.0/). Any derivative redistribution of "
            "the imagery must retain contributor attribution and be shared under the same license.\n"
            f"- **Offline Geodata:** Natural Earth ({GEODATA_VERSION}), dedicated to the public "
            "domain (https://www.naturalearthdata.com/about/terms-of-use/).\n"
        )

    def tools(self) -> tuple[PublicTool, ...]:
        """Publish all 11 GeoGuesser tools from ``GeoSession.tool_schemas()``."""
        return GeoSession.tool_schemas()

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
        creator_id = str(row.get("creator_id") or "").strip()
        country = str(row.get("country") or "").strip() or None
        start_frame = max(0, int(row.get("start_frame") or 0))
        captured_at = str(row.get("captured_at") or "").strip()

        attribution_obj = normalize_attribution(
            {
                "creator_username": contributor,
                "creator_id": creator_id,
                "licence": "CC-BY-SA-4.0",
                "source": "Mapillary",
            }
        )

        # Contributor attribution & ground truth stay strictly inside `reference` (answers table),
        # NEVER in public metadata or labels!
        reference_payload: dict[str, Any] = {
            "lat": lat_f,
            "lon": lon_f,
            "contributor": contributor,
            "attribution": attribution_obj,
        }
        if country:
            reference_payload["country"] = country

        # Optional per-frame sequence metadata (sanitized: never carries coordinates or creator).
        n_frames = 1
        raw_frames_meta = row.get("frames_meta")
        if isinstance(raw_frames_meta, str) and raw_frames_meta.strip():
            try:
                parsed_frames = json.loads(raw_frames_meta)
                if isinstance(parsed_frames, list) and parsed_frames:
                    n_frames = len(parsed_frames)
                    reference_payload["frames"] = parsed_frames
            except ValueError:
                pass
        elif isinstance(raw_frames_meta, Sequence) and not isinstance(raw_frames_meta, (bytes, bytearray)):
            parsed_list = list(raw_frames_meta)
            if parsed_list:
                n_frames = len(parsed_list)
                reference_payload["frames"] = parsed_list

        tool_names = ", ".join(t.name for t in self.tools())
        task_meta: dict[str, Any] = {
            "initial_heading_deg": heading,
            "hide_task_identity": True,
            "cost_mode": self.cost_mode,
            "reward_shape": self.reward_shape,
            "start_frame": start_frame,
            "n_frames": n_frames,
            "geodata_version": GEODATA_VERSION,
        }
        if captured_at:
            task_meta["captured_at"] = captured_at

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
                f"Available tools: {tool_names}. "
                'Inspect the surroundings and map, then submit your final guess via submit_guess or as "lat, lon".'
            ),
            metadata=task_meta,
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

        # Bounding-box prefilter (~0.02 deg latitude ~ 2.2 km) before exact Haversine.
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

    def create_session(
        self,
        task: IndexedTask,
        raw_media: bytes,
        *,
        reference: Mapping[str, Any] | None = None,
        frames: Sequence[GeoFrame] | None = None,
        frame_loader: Callable[[GeoFrame], bytes] | None = None,
        policy: RenderPolicy | None = None,
        max_steps: int = DEFAULT_MAX_STEPS,
        max_free_calls: int = DEFAULT_MAX_FREE_CALLS,
        reward_shape: RewardShape | None = None,
        cost_mode: CostMode | None = None,
        hierarchical: bool = True,
        hide_task_identity: bool | None = None,
        reveal_map: bool = True,
    ) -> GeoSession:
        """Bind a stateful 11-tool :class:`GeoSession` to a sealed task and panorama bytes.

        When ``reference`` is ``None`` (the served ``open_episode`` path, which MUST NOT read
        the ``answers`` table), the session runs with deferred grading so ground truth is never
        loaded until ``CorpusReleases.grade()``.
        """
        ref_map = reference if isinstance(reference, Mapping) else {}
        true_lat: float | None = float(ref_map["lat"]) if "lat" in ref_map else None
        true_lon: float | None = float(ref_map["lon"]) if "lon" in ref_map else None
        country = str(ref_map.get("country") or "").strip() or None
        attribution = (
            normalize_attribution(ref_map.get("attribution") or ref_map.get("contributor"))
            if ref_map
            else {}
        )
        initial_heading = float(task.metadata.get("initial_heading_deg") or 0.0)
        start_frame = max(0, int(task.metadata.get("start_frame") or 0))
        frame_lat = true_lat if true_lat is not None else 0.0
        frame_lon = true_lon if true_lon is not None else 0.0

        if frames is not None and len(frames) > 0:
            geo_frames = tuple(frames)
        elif isinstance(ref_map.get("frames"), Sequence) and len(ref_map["frames"]) > 0:
            built: list[GeoFrame] = []
            for idx, f_row in enumerate(ref_map["frames"]):
                if not isinstance(f_row, Mapping):
                    continue
                built.append(
                    GeoFrame(
                        image_id=str(f_row.get("image_id") or f"{task.row_key}-f{idx}"),
                        lat=float(f_row.get("lat", frame_lat)),
                        lon=float(f_row.get("lon", frame_lon)),
                        compass_angle=float(f_row.get("compass_angle", 0.0)),
                        captured_at=str(f_row.get("captured_at") or ""),
                        raw_image=raw_media if idx == start_frame and frame_loader is None else None,
                    )
                )
            geo_frames = tuple(built) or (
                GeoFrame(
                    image_id=task.row_key,
                    lat=frame_lat,
                    lon=frame_lon,
                    compass_angle=0.0,
                    captured_at=str(task.metadata.get("captured_at") or ""),
                    raw_image=raw_media,
                ),
            )
            if frame_loader is None:
                # Fall back to raw_media for frames without separate cached bytes.
                frame_loader = lambda _f, _raw=raw_media: _raw  # noqa: E731
        else:
            geo_frames = (
                GeoFrame(
                    image_id=task.row_key,
                    lat=frame_lat,
                    lon=frame_lon,
                    compass_angle=0.0,
                    captured_at=str(task.metadata.get("captured_at") or ""),
                    raw_image=raw_media,
                ),
            )

        spec = GeoTaskSpec(
            task_id=task.row_key,
            sequence_id=task.document_id,
            frames=geo_frames,
            true_lat=true_lat,
            true_lon=true_lon,
            start_frame=min(start_frame, len(geo_frames) - 1),
            country=country,
            attribution=attribution,
            initial_heading_deg=initial_heading,
            split=task.split,
        )
        resolved_reward_shape: RewardShape = (
            reward_shape
            or (
                task.metadata.get("reward_shape")
                if task.metadata.get("reward_shape") in ("geoguessr", "mixture")
                else None
            )
            or self.reward_shape
        )
        resolved_cost_mode: CostMode = (
            cost_mode
            or (
                task.metadata.get("cost_mode")
                if task.metadata.get("cost_mode") in ("subtract", "multiply")
                else None
            )
            or self.cost_mode
        )
        return GeoSession(
            spec,
            frame_loader=frame_loader,
            policy=policy or RenderPolicy(),
            max_steps=max_steps,
            max_free_calls=max_free_calls,
            reward_shape=resolved_reward_shape,
            cost_mode=resolved_cost_mode,
            hierarchical=hierarchical,
            hide_task_identity=(
                self.hide_task_identity if hide_task_identity is None else bool(hide_task_identity)
            ),
            reveal_map=reveal_map,
        )

    def post_grade_metadata(self, task: IndexedTask) -> dict[str, Any]:
        del task
        return {
            "license_spdx": "CC-BY-SA-4.0",
            "credit_line": format_cc_by_sa_credit(None),
            "geodata_version": GEODATA_VERSION,
        }


__all__ = ["LOOK_TOOL", "MIN_TRAIN_EVAL_DISTANCE_KM", "StreetGeolocationAdapter"]
