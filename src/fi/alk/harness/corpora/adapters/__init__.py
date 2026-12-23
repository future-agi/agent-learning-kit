"""Corpus adapter protocol and built-in registry (FLEURS, Sarvam OCR, Street Geolocation, Nayana OCR, LaTeX OCR)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from ....media import Media
from ...episode_driver import PublicTool
from ..index import DraftTask, IndexedTask
from ..manifest import CorpusLicense, RenderPolicy


class CorpusAdapter(ABC):
    """Base contract for one corpus family's indexing, rendering, and tool publication."""

    name: str
    version: int = 1
    split_rule: str = "published"
    META_COLUMNS: tuple[str, ...] = ()
    MEDIA_COLUMN: str = "image"
    ROW_KEY_COLUMN: str = "id"
    evaluation_only: bool = False
    cost_mode: Literal["add", "multiply"] = "add"
    hide_task_identity: bool = False
    default_seed: int = 0

    @abstractmethod
    def license(self) -> CorpusLicense:
        """Return the pinned SPDX license and attribution metadata."""

    def attribution_markdown(self) -> str:
        lic = self.license()
        return f"# Attribution — {self.name}\n\n- License: {lic.spdx}\n- Attribution: {lic.attribution}\n"

    def public_labels(self, family: str, row: Mapping[str, Any]) -> dict[str, str]:
        return {"family": family}

    def shuffle_ordinals(self, group_key: str) -> bool:
        """Return True when ordinals inside ``group_key`` must be hash-shuffled (e.g. language_id)."""
        return False

    def tools(self) -> tuple[PublicTool, ...]:
        """Published interactive tools (empty for single-turn OCR/ASR/VQA; ``look`` for street_geolocation)."""
        return ()

    def check_isolation(self, tasks: Sequence[DraftTask]) -> None:
        """Optional extra split-isolation check run at index/seal time."""
        return

    @abstractmethod
    def tasks(
        self,
        row: Mapping[str, Any],
        *,
        source_file: int,
        row_group: int,
        row_offset: int,
        seed: int = 0,
    ) -> tuple[list[DraftTask], dict[str, int]]:
        """Yield ``(draft_tasks, skip_counts_by_reason)`` for one Parquet metadata row."""

    @abstractmethod
    def render_observation(
        self,
        task: IndexedTask,
        raw_media: bytes,
        policy: RenderPolicy,
    ) -> tuple[Media, tuple[int, int] | None]:
        """Render the initial observation media and optional ``image_size`` from raw Parquet bytes."""

    def post_grade_metadata(self, task: IndexedTask) -> dict[str, Any]:
        """Optional metadata attached ONLY after grading (e.g. contributor attribution)."""
        return {}


from .fleurs import FleursAdapter  # noqa: E402
from .latex_ocr import LatexOcrAdapter, LatexOcrFixtureAdapter  # noqa: E402
from .nayana_ocr import NayanaOcrAdapter  # noqa: E402
from .sarvam_ocr import SarvamOcrAdapter  # noqa: E402
from .street_geolocation import StreetGeolocationAdapter  # noqa: E402

ADAPTERS: dict[str, type[CorpusAdapter]] = {
    FleursAdapter.name: FleursAdapter,
    SarvamOcrAdapter.name: SarvamOcrAdapter,
    StreetGeolocationAdapter.name: StreetGeolocationAdapter,
    NayanaOcrAdapter.name: NayanaOcrAdapter,
    LatexOcrAdapter.name: LatexOcrAdapter,
    LatexOcrFixtureAdapter.name: LatexOcrFixtureAdapter,
}


def get_adapter(name: str) -> CorpusAdapter:
    cls = ADAPTERS.get(name)
    if cls is None:
        raise KeyError(f"unknown corpus adapter {name!r}; available: {sorted(ADAPTERS)}")
    return cls()


from ....synth.adapter import SyntheticCorpusAdapter  # noqa: E402

ADAPTERS[SyntheticCorpusAdapter.name] = SyntheticCorpusAdapter


__all__ = [
    "ADAPTERS",
    "CorpusAdapter",
    "FleursAdapter",
    "LatexOcrAdapter",
    "LatexOcrFixtureAdapter",
    "NayanaOcrAdapter",
    "SarvamOcrAdapter",
    "StreetGeolocationAdapter",
    "SyntheticCorpusAdapter",
    "get_adapter",
]
