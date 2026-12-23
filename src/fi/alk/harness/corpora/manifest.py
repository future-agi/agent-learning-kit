"""Sealed corpus manifest models, arithmetic ``CorpusRoster``, and license allowlist.

A 12M-task corpus release never lists its handles in ``suite.json`` or Postgres. Instead,
``corpus.json`` pins the group table, index shards (by SHA-256), and Parquet sources (by size +
ETag/SHA-256). Every task handle is computed arithmetically as
``<snapshot12>.<split>.<group_key>.<ordinal>`` and resolved in O(log G) via ``bisect``.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, overload
from urllib.parse import urlparse

from pydantic import Field, JsonValue, model_validator

from ..bundle_v2 import BundleFileV2
from ..releases import (
    _DIGEST_PATTERN,
    _SLUG_PATTERN,
    DigestRef,
    ReleaseError,
    ReleaseProvenance,
    _check_digest,
    _read_json,
    _safe_relative,
    _sealed,
    _Strict,
    _validated,
    _verify_files,
    _write_manifest,
    list_files,
    object_digest,
)
from .verdict import RewardUnit

SYNTHETIC_SPDX = "LicenseRef-FutureAGI-Synthetic"
# Commercial licenses permitted for Future AGI-hosted system releases.
COMMERCIAL_HOSTABLE_SPDX: frozenset[str] = frozenset(
    {"CC0-1.0", "CC-BY-4.0", "CC-BY-SA-4.0", "Apache-2.0", "MIT", SYNTHETIC_SPDX}
)
# Non-commercial licenses strictly restricted to customer BYO releases (never hosted by us).
BYO_ONLY_SPDX: frozenset[str] = frozenset({"CC-BY-NC-4.0"})
ALL_KNOWN_SPDX: frozenset[str] = COMMERCIAL_HOSTABLE_SPDX | BYO_ONLY_SPDX
UNVERIFIED_SPDX = "UNVERIFIED"

MAX_CORPUS_SOURCES = 5_000
MAX_BLIND_TASKS = 400
DEFAULT_MAX_ROW_GROUP_BYTES = 256 * 1024 * 1024  # 256 MB
DEFAULT_REMOTE_MAX_ROW_GROUP_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB (HF auto-converted Parquet)

_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_GROUP_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
CorpusSplit = Literal["train", "validation", "test"]


def canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


class SourceFile(_Strict):
    """One pinned source Parquet object (by byte size and ETag or SHA-256)."""

    path: str = Field(min_length=1)
    size: int = Field(ge=0)
    etag: str | None = None
    sha256: str | None = None
    remote_url: str | None = None

    @model_validator(mode="after")
    def _check_source(self) -> SourceFile:
        _safe_relative(self.path)
        if not self.etag and not self.sha256:
            raise ValueError(f"source {self.path!r} must pin at least one of etag or sha256")
        if self.sha256 is not None and not _SHA256_HEX.match(self.sha256):
            raise ValueError(f"source {self.path!r} sha256 must be 64 lowercase hex chars")
        if self.remote_url is not None:
            url = self.remote_url.strip()
            if not url or url != self.remote_url or any(ch.isspace() for ch in url):
                raise ValueError(
                    f"source {self.path!r} remote_url must be a clean https:// URL without whitespace"
                )
            parsed = urlparse(url)
            if parsed.scheme.lower() != "https" or not parsed.hostname:
                raise ValueError(
                    f"source {self.path!r} remote_url must use https:// with a valid host"
                )
        return self


class IndexShard(_Strict):
    """One gzip-compressed SQLite shard covering ``[first, first + count)`` of ``group``."""

    group: int = Field(ge=0)
    first: int = Field(ge=0)
    count: int = Field(ge=1)
    path: str = Field(min_length=1)
    size: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _check_path(self) -> IndexShard:
        _safe_relative(self.path)
        return self


class CorpusLicense(_Strict):
    """License metadata pinned at seal time and enforced before hosting or serving."""

    spdx: str = Field(min_length=1)
    commercial_use: bool
    text_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    attribution: str = Field(min_length=1)


def validate_license(lic: CorpusLicense, *, hosted: bool) -> None:
    """Enforce the corpus license allowlist.

    * ``UNVERIFIED`` or unknown SPDX identifiers are always refused at seal.
    * ``CC-BY-NC-4.0`` is strictly BYO-only: claiming ``commercial_use=True`` is refused, and
      sealing/registering with ``hosted=True`` is always refused with ``corpus_license_not_hostable``.
    """
    if lic.spdx == UNVERIFIED_SPDX or lic.spdx not in ALL_KNOWN_SPDX:
        raise ReleaseError(
            "corpus_license_unverified",
            f"license {lic.spdx!r} is unverified or not in allowlist {sorted(ALL_KNOWN_SPDX)}",
        )
    if lic.spdx in BYO_ONLY_SPDX and lic.commercial_use:
        raise ReleaseError(
            "corpus_license_invalid",
            f"license {lic.spdx!r} is non-commercial and cannot declare commercial_use=True",
        )
    if hosted and (not lic.commercial_use or lic.spdx not in COMMERCIAL_HOSTABLE_SPDX):
        raise ReleaseError(
            "corpus_license_not_hostable",
            f"license {lic.spdx!r} (commercial_use={lic.commercial_use}) is not hostable; "
            f"hosted releases require commercial_use=True and SPDX in {sorted(COMMERCIAL_HOSTABLE_SPDX)}",
        )


class RenderPolicy(_Strict):
    """Sealed deterministic rendering parameters so every server yields identical pixels/samples."""

    max_page_megapixels: float = Field(default=4.0, gt=0.0, le=50.0)
    max_source_megapixels: float = Field(default=50.0, gt=0.0, le=100.0)
    page_jpeg_quality: int = Field(default=90, ge=50, le=100)
    audio_sample_rate: int = Field(default=16_000, gt=0)
    audio_channels: int = Field(default=1, ge=1, le=2)
    audio_min_seconds: float = Field(default=0.5, gt=0.0)
    audio_max_seconds: float = Field(default=60.0, gt=0.0)
    strip_metadata: bool = True

    @model_validator(mode="after")
    def _check_bounds(self) -> RenderPolicy:
        if self.audio_min_seconds >= self.audio_max_seconds:
            raise ValueError("audio_min_seconds must be less than audio_max_seconds")
        if self.max_page_megapixels > self.max_source_megapixels:
            raise ValueError("max_page_megapixels cannot exceed max_source_megapixels")
        return self

    def digest(self) -> str:
        return hashlib.sha256(canonical_json_bytes(self.model_dump(mode="json"))).hexdigest()[:16]


class Group(_Strict):
    """One contiguous group of tasks within a split, keyed by public non-leaking labels."""

    key: str = Field(min_length=1)
    split: CorpusSplit
    labels: dict[str, str] = Field(default_factory=dict)
    count: int = Field(ge=0)

    @model_validator(mode="after")
    def _check_key(self) -> Group:
        if not _GROUP_KEY_PATTERN.match(self.key):
            raise ValueError(f"invalid corpus group key {self.key!r}")
        return self


def compute_corpus_snapshot(document: CorpusDocument | Mapping[str, Any]) -> str:
    """SHA-256 of canonical ``corpus.json`` without the ``snapshot`` field."""
    raw = (
        document.model_dump(mode="json")
        if isinstance(document, CorpusDocument)
        else dict(document)
    )
    raw.pop("snapshot", None)
    if isinstance(raw.get("sources"), list):
        raw["sources"] = [
            {k: v for k, v in s.items() if not (k == "remote_url" and v is None)}
            if isinstance(s, Mapping)
            else s
            for s in raw["sources"]
        ]
    return hashlib.sha256(canonical_json_bytes(raw)).hexdigest()


class CorpusDocument(_Strict):
    """Contents of ``suite/corpus.json`` pinning groups, shards, sources, and render policy."""

    schema_version: Literal["futureagi.corpus.v1"] = "futureagi.corpus.v1"
    snapshot: str = Field(pattern=r"^[0-9a-f]{64}$")
    adapter: str = Field(min_length=1)
    adapter_version: int = Field(ge=1)
    split_rule: str = Field(min_length=1)
    render: RenderPolicy = Field(default_factory=RenderPolicy)
    groups: list[Group]
    shards: list[IndexShard]
    sources: list[SourceFile] = Field(max_length=MAX_CORPUS_SOURCES)

    @model_validator(mode="after")
    def _check_consistency(self) -> CorpusDocument:
        seen_groups: set[tuple[str, str]] = set()
        for g in self.groups:
            pair = (g.split, g.key)
            if pair in seen_groups:
                raise ValueError(f"duplicate group {pair!r}")
            seen_groups.add(pair)

        # Verify shard coverage matches group counts contiguously with no gaps or overlaps.
        by_group: dict[int, list[IndexShard]] = {i: [] for i in range(len(self.groups))}
        for shard in self.shards:
            if shard.group >= len(self.groups):
                raise ValueError(
                    f"shard {shard.path!r} references out-of-range group {shard.group}"
                )
            by_group[shard.group].append(shard)

        for g_idx, group in enumerate(self.groups):
            shards = sorted(by_group[g_idx], key=lambda s: s.first)
            cursor = 0
            for shard in shards:
                if shard.first != cursor:
                    raise ValueError(
                        f"group {g_idx} ({group.key}) shard {shard.path!r} starts at {shard.first}, expected {cursor}"
                    )
                cursor += shard.count
            if cursor != group.count:
                raise ValueError(
                    f"group {g_idx} ({group.key}) count {group.count} != shard sum {cursor}"
                )
        return self


class CorpusSummary(_Strict):
    """Compact corpus header embedded in ``suite/suite.json``."""

    snapshot: str = Field(pattern=r"^[0-9a-f]{64}$")
    adapter: str = Field(min_length=1)
    adapter_version: int = Field(ge=1)
    license: CorpusLicense
    verifier_id: str = Field(min_length=1)
    evaluation_only: bool = False
    cost_mode: Literal["add", "multiply"] = "add"
    reward_unit: RewardUnit = "script"
    hide_task_identity: bool = False
    groups: list[Group]
    blind_count: int = Field(default=0, ge=0, le=MAX_BLIND_TASKS)


class CorpusSuiteV1(_Strict):
    """Strict suite manifest for corpus releases (``source == "corpus"``, ``scenarios == []``).

    ``SuiteReleaseV1`` keeps ``scenarios: list[SuiteScenario] = Field(min_length=1)`` untouched;
    corpora validate against this dedicated strict model instead.
    """

    schema_version: Literal["futureagi.suite-release.v1"] = "futureagi.suite-release.v1"
    digest: str = Field(pattern=_DIGEST_PATTERN)
    name: str = Field(pattern=_SLUG_PATTERN)
    source: Literal["corpus"] = "corpus"
    environment: DigestRef
    scenarios: list[Any] = Field(default_factory=list, max_length=0)
    corpus: CorpusSummary
    files: list[BundleFileV2]
    provenance: ReleaseProvenance = Field(default_factory=ReleaseProvenance)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


# --- Arithmetic CorpusRoster ---------------------------------------------------------------------


class _LazySplitSequence(Sequence[str]):
    """Lazy ``Sequence[str]`` over one split's handles: O(1) memory, O(log G) index/slice lookup."""

    def __init__(self, roster: CorpusRoster, split: str) -> None:
        self._roster = roster
        self._split = split
        self._length = roster.split_count(split)

    def __len__(self) -> int:
        return self._length

    @overload
    def __getitem__(self, index: int) -> str: ...

    @overload
    def __getitem__(self, index: slice) -> list[str]: ...

    def __getitem__(self, index: int | slice) -> str | list[str]:
        if isinstance(index, slice):
            start, stop, step = index.indices(self._length)
            return [self._roster.index_to_handle(self._split, i) for i in range(start, stop, step)]
        if isinstance(index, bool) or not isinstance(index, int):
            raise TypeError(f"indices must be integers or slices, not {type(index).__name__}")
        if index < 0:
            index += self._length
        if index < 0 or index >= self._length:
            raise IndexError(f"split {self._split!r} index {index} out of range (len={self._length})")
        return self._roster.index_to_handle(self._split, index)

    def __contains__(self, item: object) -> bool:
        if not isinstance(item, str):
            return False
        return self._roster.get(item) == self._split

    def __repr__(self) -> str:
        return f"_LazySplitSequence(split={self._split!r}, count={self._length})"


class CorpusRoster(Mapping[str, str]):
    """Arithmetic handle <-> index mapper over a corpus group table.

    Handle grammar: ``<snapshot12>.<split>.<group_key>.<ordinal>``.
    ``__iter__`` intentionally raises ``TypeError`` so no caller can accidentally materialise
    12 million handle strings in memory.
    """

    def __init__(
        self,
        snapshot: str,
        groups: Sequence[Group],
        *,
        blind_handles: Sequence[str] = (),
    ) -> None:
        if len(snapshot) < 12:
            raise ValueError("corpus snapshot must be at least 12 characters")
        self.snapshot = snapshot
        self.snapshot12 = snapshot[:12]
        self._groups = tuple(groups)
        self._blind = list(blind_handles)

        # Build per-split group index lists and prefix sums (preserving manifest group order).
        self._by_split: dict[str, list[tuple[int, Group]]] = {}
        self._prefix_ends: dict[str, list[int]] = {}
        self._split_starts: dict[tuple[str, str], tuple[int, int, Group]] = {}
        self._total = 0

        for g_idx, g in enumerate(self._groups):
            entries = self._by_split.setdefault(g.split, [])
            ends = self._prefix_ends.setdefault(g.split, [])
            start = ends[-1] if ends else 0
            entries.append((g_idx, g))
            ends.append(start + g.count)
            self._split_starts[(g.split, g.key)] = (g_idx, start, g)
            self._total += g.count

    def format_handle(self, split: str, group_key: str, ordinal: int) -> str:
        return f"{self.snapshot12}.{split}.{group_key}.{ordinal}"

    def parse_handle(self, handle: str) -> tuple[int, Group, int] | None:
        """Parse and validate a handle into ``(group_index, Group, ordinal)``, or ``None``."""
        if not isinstance(handle, str) or not handle:
            return None
        parts = handle.split(".", 2)
        if len(parts) != 3:
            return None
        snap12, split, rest = parts
        if snap12 != self.snapshot12:
            return None
        if "." not in rest:
            return None
        group_key, ord_str = rest.rsplit(".", 1)
        if not group_key or not ord_str or not ord_str.isascii() or not ord_str.isdigit():
            return None
        # Reject leading zeros (e.g. "01") so handles are canonical and unique.
        if len(ord_str) > 1 and ord_str[0] == "0":
            return None
        ordinal = int(ord_str)
        entry = self._split_starts.get((split, group_key))
        if entry is None:
            return None
        g_idx, _start, group = entry
        if ordinal < 0 or ordinal >= group.count:
            return None
        return g_idx, group, ordinal

    def resolve(self, handle: str) -> tuple[int, Group, int]:
        parsed = self.parse_handle(handle)
        if parsed is None:
            raise KeyError(handle)
        return parsed

    def index_to_handle(self, split: str, index: int) -> str:
        ends = self._prefix_ends.get(split)
        if not ends:
            raise KeyError(f"unknown split {split!r}")
        total = ends[-1]
        if index < 0 or index >= total:
            raise IndexError(f"index {index} out of range for split {split!r} (count={total})")
        pos = bisect.bisect_right(ends, index)
        _g_idx, group = self._by_split[split][pos]
        prev_end = ends[pos - 1] if pos > 0 else 0
        ordinal = index - prev_end
        return self.format_handle(split, group.key, ordinal)

    def handle_to_index(self, handle: str) -> tuple[str, int]:
        _g_idx, group, ordinal = self.resolve(handle)
        _, start, _ = self._split_starts[(group.split, group.key)]
        return group.split, start + ordinal

    def split_count(self, split: str) -> int:
        ends = self._prefix_ends.get(split)
        return ends[-1] if ends else 0

    def splits(self) -> list[str]:
        return list(self._by_split.keys())

    def counts(self) -> dict[str, int]:
        return {split: ends[-1] for split, ends in self._prefix_ends.items()}

    def split_sequence(self, split: str) -> Sequence[str]:
        if split not in self._by_split:
            raise ValueError(f"unknown split {split!r}")
        return _LazySplitSequence(self, split)

    def train(self) -> Sequence[str]:
        return _LazySplitSequence(self, "train")

    def blind(self) -> list[str]:
        return list(self._blind)

    def task_groups(self, split: str) -> list[dict[str, Any]]:
        if split not in self._by_split:
            raise ValueError(f"unknown split {split!r}")
        out: list[dict[str, Any]] = []
        cursor = 0
        for _g_idx, g in self._by_split[split]:
            out.append(
                {
                    "key": g.key,
                    "labels": dict(g.labels),
                    "start": cursor,
                    "count": g.count,
                }
            )
            cursor += g.count
        return out

    # --- Mapping interface -------------------------------------------------------------

    def __getitem__(self, handle: str) -> str:
        _g_idx, group, _ordinal = self.resolve(handle)
        return group.split

    def __contains__(self, handle: object) -> bool:
        return isinstance(handle, str) and self.parse_handle(handle) is not None

    def get(self, handle: str, default: Any = None) -> Any:
        parsed = self.parse_handle(handle)
        if parsed is None:
            return default
        return parsed[1].split

    def __len__(self) -> int:
        return self._total

    def __iter__(self) -> Iterator[str]:
        raise TypeError("a corpus roster is not enumerable")


# --- Bundle detection, loading & sealing ---------------------------------------------------------


def is_corpus_bundle(suite_root: str | Path) -> bool:
    """True when ``suite_root/suite.json`` declares ``"source": "corpus"``."""
    suite_json = Path(suite_root) / "suite.json"
    if not suite_json.is_file():
        return False
    try:
        data = json.loads(suite_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, Mapping) and data.get("source") == "corpus"


def load_corpus_suite(
    suite_root: str | Path,
    *,
    verify_hosted_license: bool = False,
) -> tuple[CorpusSuiteV1, CorpusDocument, list[str]]:
    """Load and cryptographically verify a sealed corpus suite directory."""
    root = Path(suite_root)
    raw_suite = _read_json(root / "suite.json", "corpus_suite_invalid")
    suite: CorpusSuiteV1 = _validated(CorpusSuiteV1, raw_suite, "corpus_suite_invalid")
    _check_digest(suite, "corpus_suite_digest_mismatch")
    _verify_files(root, "suite.json", suite.files)

    validate_license(suite.corpus.license, hosted=verify_hosted_license)

    raw_doc = _read_json(root / "corpus.json", "corpus_document_invalid")
    doc: CorpusDocument = _validated(CorpusDocument, raw_doc, "corpus_document_invalid")
    computed_snapshot = compute_corpus_snapshot(doc)
    if doc.snapshot != computed_snapshot:
        raise ReleaseError(
            "corpus_snapshot_mismatch",
            f"corpus.json snapshot {doc.snapshot} != computed {computed_snapshot}",
        )
    if suite.corpus.snapshot != doc.snapshot:
        raise ReleaseError(
            "corpus_snapshot_mismatch",
            f"suite.json snapshot {suite.corpus.snapshot} != corpus.json {doc.snapshot}",
        )
    if suite.corpus.groups != doc.groups:
        raise ReleaseError(
            "corpus_groups_mismatch",
            "suite.json corpus.groups does not match corpus.json groups",
        )

    raw_blind = _read_json(root / "blind.json", "corpus_blind_invalid")
    if not isinstance(raw_blind, Mapping) or not isinstance(raw_blind.get("handles"), list):
        raise ReleaseError("corpus_blind_invalid", "blind.json must contain a 'handles' list")
    blind_handles = [str(h) for h in raw_blind["handles"]]
    if len(blind_handles) != suite.corpus.blind_count:
        raise ReleaseError(
            "corpus_blind_invalid",
            f"blind.json count {len(blind_handles)} != suite.corpus.blind_count {suite.corpus.blind_count}",
        )
    if len(blind_handles) > MAX_BLIND_TASKS:
        raise ReleaseError(
            "corpus_blind_invalid",
            f"blind set has {len(blind_handles)} tasks, max {MAX_BLIND_TASKS}",
        )
    roster = CorpusRoster(doc.snapshot, doc.groups, blind_handles=blind_handles)
    for h in blind_handles:
        split = roster.get(h)
        if split != "test":
            raise ReleaseError(
                "corpus_blind_invalid",
                f"blind handle {h!r} is not in the test split (got {split!r})",
            )
    return suite, doc, blind_handles


def seal_corpus_suite(
    suite_root: str | Path,
    *,
    name: str,
    environment_digest: str,
    corpus_doc: CorpusDocument,
    license_info: CorpusLicense,
    verifier_id: str,
    blind_handles: Sequence[str],
    proofs: Mapping[str, Any],
    attribution_text: str,
    hosted: bool = True,
    evaluation_only: bool = False,
    cost_mode: Literal["add", "multiply"] = "add",
    reward_unit: RewardUnit = "script",
    hide_task_identity: bool = False,
    provision: Mapping[str, Any] | None = None,
    metadata: Mapping[str, JsonValue] | None = None,
) -> CorpusSuiteV1:
    """Seal ``suite/`` directory for a corpus release with full license, snapshot, and digest checks."""
    validate_license(license_info, hosted=hosted)

    expected_snapshot = compute_corpus_snapshot(corpus_doc)
    if corpus_doc.snapshot != expected_snapshot:
        corpus_doc = corpus_doc.model_copy(update={"snapshot": expected_snapshot})

    blind_list = list(blind_handles)
    if len(blind_list) > MAX_BLIND_TASKS:
        raise ReleaseError(
            "corpus_blind_invalid",
            f"blind set cannot exceed {MAX_BLIND_TASKS} handles (got {len(blind_list)})",
        )
    roster = CorpusRoster(corpus_doc.snapshot, corpus_doc.groups, blind_handles=blind_list)
    for h in blind_list:
        if roster.get(h) != "test":
            raise ReleaseError(
                "corpus_blind_invalid",
                f"blind handle {h!r} is not in test split",
            )

    root = Path(suite_root)
    root.mkdir(parents=True, exist_ok=True)
    (root / "corpus.json").write_text(
        json.dumps(corpus_doc.model_dump(mode="json"), indent=2) + "\n", encoding="utf-8"
    )
    (root / "blind.json").write_text(
        json.dumps({"handles": blind_list, "count": len(blind_list)}, indent=2) + "\n",
        encoding="utf-8",
    )
    (root / "proofs.json").write_text(
        json.dumps(dict(proofs), indent=2) + "\n", encoding="utf-8"
    )
    (root / "provision.json").write_text(
        json.dumps(dict(provision or {"kind": "corpus", "adapter": corpus_doc.adapter}), indent=2)
        + "\n",
        encoding="utf-8",
    )
    (root / "ATTRIBUTION.md").write_text(attribution_text.rstrip() + "\n", encoding="utf-8")

    files = list_files(root, "suite.json")
    summary = CorpusSummary(
        snapshot=corpus_doc.snapshot,
        adapter=corpus_doc.adapter,
        adapter_version=corpus_doc.adapter_version,
        license=license_info,
        verifier_id=verifier_id,
        evaluation_only=evaluation_only,
        cost_mode=cost_mode,
        reward_unit=reward_unit,
        hide_task_identity=hide_task_identity,
        groups=corpus_doc.groups,
        blind_count=len(blind_list),
    )
    placeholder_digest = "sha256:" + ("0" * 64)
    unsealed = CorpusSuiteV1(
        digest=placeholder_digest,
        name=name,
        environment=DigestRef(digest=environment_digest),
        corpus=summary,
        files=files,
        metadata=dict(metadata or {}),
    )
    sealed: CorpusSuiteV1 = _sealed(unsealed)  # type: ignore[assignment]
    _write_manifest(root, "suite.json", sealed)
    return sealed


__all__ = [
    "ALL_KNOWN_SPDX",
    "BYO_ONLY_SPDX",
    "COMMERCIAL_HOSTABLE_SPDX",
    "DEFAULT_MAX_ROW_GROUP_BYTES",
    "DEFAULT_REMOTE_MAX_ROW_GROUP_BYTES",
    "MAX_BLIND_TASKS",
    "MAX_CORPUS_SOURCES",
    "SYNTHETIC_SPDX",
    "UNVERIFIED_SPDX",
    "CorpusDocument",
    "CorpusLicense",
    "CorpusRoster",
    "CorpusSplit",
    "CorpusSuiteV1",
    "CorpusSummary",
    "Group",
    "IndexShard",
    "RenderPolicy",
    "RewardUnit",
    "SourceFile",
    "canonical_json_bytes",
    "compute_corpus_snapshot",
    "is_corpus_bundle",
    "load_corpus_suite",
    "object_digest",
    "seal_corpus_suite",
    "validate_license",
]
