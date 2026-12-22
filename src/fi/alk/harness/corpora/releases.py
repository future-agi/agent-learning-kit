"""``CorpusReleases(Served)``: lazy 12M-scale corpus serving over ORS routes.

Security & scale properties:
* ``task_handles(env, split)`` returns a lazy O(1)-memory ``Sequence[str]`` (``CorpusRoster``).
* ``open_episode`` ONLY queries the shard's ``tasks`` table (never ``answers``) and verifies the
  fetched Parquet row's ``row_key`` against the indexed value.
* ``_CorpusDoor.log`` records tool names and arguments ONLY (never answers or metadata).
* ``grade`` is the SOLE reader of ``answers``, catches any verifier exception into fixed-text
  ``ERRORED / verifier_failed``, and emits an allowlisted provenance dict + reference-free
  ``world_state`` (``WorldObservation``).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol

from ...bench.world_observation import bound_world_state
from ...media import to_wire
from ..bundle_releases import Served, TaskUnavailable
from ..episode_driver import Episode, PublicTool, TerminalSpec
from ..ors_adapter import Split, SplitType
from ..releases import (
    ReleaseError,
    _read_json,
    load_environment_release,
)
from ..terminal_verdict import Decision, Status
from ..world_door import Outcome, ToolCall
from .adapters import CorpusAdapter, get_adapter
from .index import IndexedTask, ShardReader
from .manifest import (
    MAX_BLIND_TASKS,
    CorpusDocument,
    CorpusRoster,
    CorpusSuiteV1,
    IndexShard,
    RenderPolicy,
    load_corpus_suite,
)
from .render import RenderCache
from .storage import (
    CorpusAccess,
    CorpusUnavailable,
    FetcherFn,
    ResolverFn,
    RowGroupCache,
    ShardDiskCache,
    fetch_shard_bytes,
    open_source_file,
)
from .verdict import (
    PredictionRecord,
    RewardUnit,
    Verifier,
    error_unit_for,
    exact_match,
    resolve_verifier,
    verifier_id_of,
)

_SPLIT_TYPES = {
    "train": SplitType.TRAIN,
    "validation": SplitType.VALIDATION,
    "test": SplitType.TEST,
}

DEFAULT_CORPUS_TERMINAL = TerminalSpec(
    name="submit_answer",
    arg="answer",
    description="Submit your final answer for this task and end the episode.",
)

_MEDIA_KIND_TO_ARTIFACT_KIND: Mapping[str, str] = {
    "image": "screenshot",
    "audio": "recording_combined",
}


@dataclass(frozen=True)
class CorpusMediaArtifact:
    """Served observation media bytes captured on ``_CorpusDoor`` for replay upload."""

    data: bytes
    sha256: str
    mime_type: str
    media_kind: str

    @property
    def artifact_id(self) -> str:
        return f"sha256:{self.sha256}"


class CorpusMediaUploader(Protocol):
    """Optional hook invoked by ``CorpusReleases`` to upload served episode media."""

    def __call__(
        self,
        data: bytes,
        *,
        kind: str,
        mime_type: str,
        scenario_key: str | None = None,
    ) -> str | None: ...


def hosted_media_uploader_for(
    target: Any,
    *,
    loop: asyncio.AbstractEventLoop | None = None,
    timeout_s: float = 30.0,
) -> CorpusMediaUploader:
    """Adapt an ``OutboundAdapter`` or ``ArtifactsClient`` into a ``CorpusMediaUploader``.

    Maps ``image`` / ``screenshot`` media to ``ArtifactKind.SCREENSHOT`` and
    ``audio`` / ``recording_combined`` media to ``ArtifactKind.RECORDING_COMBINED``.
    """
    from .. import outbound as ob

    def _resolve_kind(raw_kind: str) -> ob.ArtifactKind:
        normalized = str(raw_kind or "").strip().lower()
        if normalized in ("image", ob.ArtifactKind.SCREENSHOT.value):
            return ob.ArtifactKind.SCREENSHOT
        if normalized in ("audio", ob.ArtifactKind.RECORDING_COMBINED.value):
            return ob.ArtifactKind.RECORDING_COMBINED
        raise ValueError(f"unsupported corpus media artifact kind {raw_kind!r}")

    def _upload(
        data: bytes,
        *,
        kind: str,
        mime_type: str,
        scenario_key: str | None = None,
    ) -> str | None:
        del mime_type  # ArtifactsClient / OutboundAdapter sniff exact wire MIME from bytes
        artifact_kind = _resolve_kind(kind)
        upload_artifact = getattr(target, "upload_artifact", None)
        if callable(upload_artifact):
            result = upload_artifact(data, kind=artifact_kind, scenario_key=scenario_key)
            if asyncio.iscoroutine(result):
                if loop is not None and loop.is_running():
                    future = asyncio.run_coroutine_threadsafe(result, loop)
                    resolved = future.result(timeout=timeout_s)
                else:
                    resolved = asyncio.run(result)
                return str(resolved) if isinstance(resolved, str) and resolved else None
            return str(result) if isinstance(result, str) and result else None

        upload_raw = getattr(target, "upload", None)
        if callable(upload_raw):
            digest = hashlib.sha256(data).hexdigest()
            res = upload_raw(
                digest,
                data,
                kind=artifact_kind,
                scenario_key=scenario_key,
            )
            if res is None or getattr(res, "error", None) is not None:
                return None
            return f"sha256:{digest}"

        raise TypeError("target must expose upload_artifact(...) or upload(...)")

    return _upload


class _CorpusActionLog:
    """In-memory action log for ``/episode_log``. Holds tool names and arguments ONLY."""

    def __init__(self) -> None:
        self._rows: list[dict[str, Any]] = []

    def append(self, tool: str, arguments: Mapping[str, Any]) -> None:
        self._rows.append({"tool": str(tool), "arguments": dict(arguments)})

    def rows(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._rows]


class _CorpusCatalogue:
    """``ToolCatalogue`` publishing only the adapter's declared interactive tools."""

    def __init__(self, tools: Sequence[PublicTool]) -> None:
        self._published = tuple(tools)

    def published(self) -> Sequence[PublicTool]:
        return self._published

    def world_action(self, tool: str) -> str:
        return f"corpus.{tool}"

    def effect(self, tool: str) -> str:
        del tool
        return "read"


class _CorpusDoor:
    """Episode door for corpus tasks.

    For interactive corpora whose adapter exposes ``create_session`` (e.g. ``street_geolocation``),
    every tool call routes exclusively through ``GeoSession.apply`` so all 11 tools share one
    unified cost ledger.
    """

    def __init__(
        self,
        *,
        task: IndexedTask,
        handle: str,
        shard_path: Path,
        adapter: CorpusAdapter,
        policy: RenderPolicy,
        identity: Mapping[str, Any],
        snapshot: str,
        image_size: tuple[int, int] | None,
        raw_panorama: bytes | None = None,
        reward_unit: RewardUnit = "script",
        verifier: Verifier = exact_match,
        geo_session: Any | None = None,
        cost_mode: str | None = None,
        media_kind: str | None = None,
        media_bytes: bytes | None = None,
        media_sha256: str | None = None,
        media_mime: str | None = None,
        license_spdx: str | None = None,
        evaluation_only: bool = False,
        is_blind: bool = False,
    ) -> None:
        self.task = task
        self.handle = handle
        self.shard_path = shard_path
        self.adapter = adapter
        self.policy = policy
        self.identity = dict(identity)
        self.snapshot = snapshot
        self.image_size = image_size
        self._raw_panorama = raw_panorama
        self.reward_unit: RewardUnit = reward_unit
        self.verifier: Verifier = verifier
        self.cost_mode: str | None = cost_mode
        self.media_kind: str | None = media_kind
        self._media_bytes: bytes | None = media_bytes
        self.media_sha256: str | None = media_sha256
        self.media_mime: str | None = media_mime
        self.media_artifact_id: str | None = (
            f"sha256:{media_sha256}" if media_sha256 else None
        )
        self.license_spdx: str | None = license_spdx
        self.evaluation_only: bool = bool(evaluation_only)
        self.is_blind: bool = bool(is_blind)
        if geo_session is None and raw_panorama is not None and hasattr(adapter, "create_session"):
            geo_session = adapter.create_session(task, raw_panorama, policy=policy)
        self.geo_session: Any | None = geo_session
        self.submitted_guess: dict[str, Any] | None = None
        self.submitted_answer: str | None = None
        self.log = _CorpusActionLog()
        self.episode_log_snapshot: dict[str, Any] | None = None

    def served_media_artifact(self) -> CorpusMediaArtifact | None:
        """Return the served (sanitized) observation media bytes and content digest, if any."""
        if (
            self._media_bytes is None
            or not self.media_sha256
            or self.media_kind not in ("image", "audio")
        ):
            return None
        default_mime = "image/png" if self.media_kind == "image" else "audio/wav"
        return CorpusMediaArtifact(
            data=self._media_bytes,
            sha256=self.media_sha256,
            mime_type=self.media_mime or default_mime,
            media_kind=self.media_kind,
        )

    def enter(
        self,
        call: ToolCall | str,
        arguments: Mapping[str, Any] | None = None,
    ) -> Outcome:
        if isinstance(call, str):
            tool_name = call
            tool_args: dict[str, Any] = dict(arguments or {})
        else:
            tool_name = call.tool or call.name
            tool_args = dict(call.arguments or {})
        self.log.append(tool_name, tool_args)

        if self.geo_session is not None:
            step = self.geo_session.apply(tool_name, tool_args)
            if not step.ok:
                dispatch_keys = getattr(self.geo_session, "_dispatch", {})
                if tool_name not in dispatch_keys:
                    refusal_code = "tool_not_supported"
                elif getattr(self.geo_session, "submitted", False):
                    refusal_code = "episode_already_submitted"
                elif step.error == "budget_exhausted":
                    refusal_code = "budget_exhausted"
                else:
                    refusal_code = "invalid_arguments"
                return Outcome(
                    "refused",
                    400,
                    refusal_code=refusal_code,
                    reason=step.error or step.feedback,
                )
            if tool_name == "submit_guess" and self.geo_session.submitted_guess is not None:
                self.submitted_guess = dict(self.geo_session.submitted_guess)
                self.submitted_answer = (
                    f"{self.submitted_guess['lat']}, {self.submitted_guess['lon']}"
                )
            blocks = (to_wire(step.media),) if step.media is not None else ()
            result: dict[str, Any] = {
                "tool": step.tool,
                "done": step.done,
                "feedback": step.feedback,
                **dict(step.metadata),
            }
            return Outcome("committed", 200, result=result, blocks=blocks)

        if tool_name == "look" and self.adapter.name == "street_geolocation":
            return Outcome(
                "refused",
                503,
                refusal_code="panorama_unavailable",
                reason="panorama bytes unavailable",
            )
        return Outcome(
            "refused",
            400,
            refusal_code="tool_not_supported",
            reason=f"tool {tool_name!r} is not supported on this corpus",
        )


@dataclass
class _LoadedCorpus:
    name: str
    suite: CorpusSuiteV1
    document: CorpusDocument
    roster: CorpusRoster
    adapter: CorpusAdapter
    catalogue: _CorpusCatalogue
    access: CorpusAccess
    identity: Mapping[str, Any]
    shards_by_group: Mapping[int, list[IndexShard]]
    # Optional override: when tests drop `answers` from a specific shard path on disk.
    shard_path_overrides: dict[str, Path]
    verifier: Verifier = exact_match


def _extract_raw_media_bytes(val: Any) -> bytes:
    if isinstance(val, (bytes, bytearray)):
        return bytes(val)
    if isinstance(val, Mapping) and isinstance(val.get("bytes"), (bytes, bytearray)):
        return bytes(val["bytes"])
    raise TaskUnavailable("corpus media cell did not contain raw bytes")


class CorpusReleases(Served):
    """``ors_routes.Releases`` serving one or more sealed corpus bundles lazily."""

    def __init__(
        self,
        pairs: Sequence[tuple[str | Path, str | Path]],
        *,
        access: CorpusAccess | Mapping[str, CorpusAccess],
        verifier: Verifier | None = None,
        verify_hosted_license: bool = False,
        shard_cache: ShardDiskCache | None = None,
        row_group_cache: RowGroupCache | None = None,
        render_cache: RenderCache | None = None,
        fetcher: FetcherFn | None = None,
        resolver: ResolverFn | None = None,
        media_uploader: CorpusMediaUploader | None = None,
    ) -> None:
        self._verifier: Verifier | None = verifier
        self._owns_shard_cache = shard_cache is None
        self._shard_cache = shard_cache or ShardDiskCache()
        self._rg_cache = row_group_cache or RowGroupCache()
        self._render_cache = render_cache or RenderCache()
        self._fetcher = fetcher
        self._resolver = resolver
        self._media_uploader: CorpusMediaUploader | None = media_uploader
        self._releases: dict[str, _LoadedCorpus] = {}

        for env_root_raw, suite_root_raw in pairs:
            env_root = Path(env_root_raw)
            suite_root = Path(suite_root_raw)
            env_name, env_digest = self._load_env_header(env_root)
            suite, doc, blind = load_corpus_suite(
                suite_root, verify_hosted_license=verify_hosted_license
            )
            if suite.environment.digest != env_digest:
                raise ReleaseError(
                    "suite_environment_mismatch",
                    f"{suite.name} was sealed against {suite.environment.digest}, not {env_digest}",
                )
            if isinstance(access, Mapping):
                if env_name not in access:
                    raise ReleaseError(
                        "corpus_access_missing", f"no CorpusAccess supplied for {env_name!r}"
                    )
                env_access = access[env_name]
            else:
                env_access = access

            adapter = get_adapter(doc.adapter)
            resolved_verifier = (
                verifier
                if verifier is not None
                else resolve_verifier(suite.corpus.verifier_id)
            )
            roster = CorpusRoster(doc.snapshot, doc.groups, blind_handles=blind)
            by_group: dict[int, list[IndexShard]] = {}
            for s in doc.shards:
                by_group.setdefault(s.group, []).append(s)
            for s_list in by_group.values():
                s_list.sort(key=lambda s: s.first)

            if env_name in self._releases:
                raise ReleaseError("environment_duplicate", f"{env_name} is loaded twice")
            self._releases[env_name] = _LoadedCorpus(
                name=env_name,
                suite=suite,
                document=doc,
                roster=roster,
                adapter=adapter,
                catalogue=_CorpusCatalogue(adapter.tools()),
                access=env_access,
                identity={
                    "environment": {"name": env_name, "digest": env_digest},
                    "suite": {"name": suite.name, "digest": suite.digest},
                },
                shards_by_group=by_group,
                shard_path_overrides={},
                verifier=resolved_verifier,
            )

    @staticmethod
    def _load_env_header(env_root: Path) -> tuple[str, str]:
        """Load environment release name & digest (supports full sealed env or minimal corpus env)."""
        try:
            env = load_environment_release(env_root)
            return env.name, env.digest
        except ReleaseError:
            raw = _read_json(env_root / "release.json", "environment_release_invalid")
            if not isinstance(raw, Mapping) or not raw.get("name") or not raw.get("digest"):
                raise
            return str(raw["name"]), str(raw["digest"])

    def close(self) -> None:
        if self._owns_shard_cache:
            self._shard_cache.close()

    # --- Releases protocol -------------------------------------------------------------

    def splits(self, environment: str) -> list[Split]:
        rel = self._release(environment)
        return [
            Split(name, _SPLIT_TYPES.get(name, SplitType.VALIDATION))
            for name in rel.roster.splits()
        ]

    def tools(self, environment: str) -> list[PublicTool]:
        return list(self._release(environment).catalogue.published())

    def terminal(self, environment: str) -> TerminalSpec:
        self._release(environment)
        return DEFAULT_CORPUS_TERMINAL

    def task_handles(self, environment: str, split: str) -> Sequence[str]:
        return self._release(environment).roster.split_sequence(split)

    def task_groups(self, environment: str, split: str) -> list[dict[str, Any]]:
        return self._release(environment).roster.task_groups(split)

    def _find_shard(self, rel: _LoadedCorpus, group_index: int, ordinal: int) -> IndexShard:
        shards = rel.shards_by_group.get(group_index) or ()
        for shard in shards:
            if shard.first <= ordinal < shard.first + shard.count:
                return shard
        raise KeyError(f"no shard covering group {group_index} ordinal {ordinal}")

    def _ensure_shard_path(self, rel: _LoadedCorpus, shard: IndexShard) -> Path:
        override = rel.shard_path_overrides.get(shard.sha256)
        if override is not None:
            return override
        return self._shard_cache.get_or_load(
            shard,
            lambda: fetch_shard_bytes(
                rel.access, shard, fetcher=self._fetcher, resolver=self._resolver
            ),
        )

    def _resolve_task_handle(
        self,
        environment: str,
        split: str | None,
        index: int | None,
        task: str | None,
    ) -> tuple[_LoadedCorpus, str]:
        rel: _LoadedCorpus = self._release(environment)
        if (task is None) == (split is None or index is None):
            raise ValueError("give exactly one of task, or split with index")
        if task is None:
            handles = rel.roster.split_sequence(str(split))
            idx = int(index)  # type: ignore[arg-type]
            if idx < 0 or idx >= len(handles):
                raise IndexError(f"{split} has {len(handles)} tasks, no index {idx}")
            return rel, handles[idx]
        if task not in rel.roster:
            raise KeyError(f"no task {task!r} in {environment}")
        return rel, task

    def _load_row_group(
        self,
        rel: _LoadedCorpus,
        source_index: int,
        row_group: int,
        columns: tuple[str, ...],
    ) -> tuple[dict[str, list[Any]], int]:
        import pyarrow.parquet as pq

        source = rel.document.sources[source_index]
        handle = open_source_file(
            rel.access, source, fetcher=self._fetcher, resolver=self._resolver
        )
        try:
            pf = pq.ParquetFile(handle)
            available = set(pf.schema_arrow.names)
            present = [c for c in columns if c in available]
            table = pf.read_row_group(row_group, columns=present)
            data = {c: table[c].to_pylist() for c in present}
            return data, max(1, int(table.nbytes))
        except CorpusUnavailable:
            raise
        except Exception as exc:
            raise CorpusUnavailable("corpus row group read failed") from exc
        finally:
            try:
                handle.close()
            except Exception:  # noqa: BLE001, S110 - best-effort close of file handle
                pass

    def open_episode(
        self,
        environment: str,
        *,
        split: str | None,
        index: int | None,
        task: str | None,
    ) -> Episode:
        rel, handle = self._resolve_task_handle(environment, split, index, task)
        group_index, _group, ordinal = rel.roster.resolve(handle)
        shard = self._find_shard(rel, group_index, ordinal)
        shard_path = self._ensure_shard_path(rel, shard)

        # Read observation metadata ONLY from `tasks` table (never touches `answers`).
        indexed_task = ShardReader(shard_path).read_task(ordinal)

        source = rel.document.sources[indexed_task.source_file]
        source_id = source.sha256 or source.etag or source.path
        cols = tuple(
            dict.fromkeys(
                (rel.adapter.ROW_KEY_COLUMN, rel.adapter.MEDIA_COLUMN)
            )
        )
        cache_key = (rel.document.snapshot, source_id, indexed_task.row_group, cols)
        lease = self._rg_cache.acquire(
            cache_key,
            lambda: self._load_row_group(
                rel, indexed_task.source_file, indexed_task.row_group, cols
            ),
        )
        try:
            rg_data: dict[str, list[Any]] = lease.value
            media_col = rg_data.get(rel.adapter.MEDIA_COLUMN)
            if media_col is None or indexed_task.row_offset >= len(media_col):
                raise CorpusUnavailable("corpus row offset out of range")

            # Recheck row_key after the read whenever the source carries the row_key column.
            key_col = rg_data.get(rel.adapter.ROW_KEY_COLUMN)
            if key_col is not None:
                actual_key = str(key_col[indexed_task.row_offset])
                if actual_key != indexed_task.row_key:
                    raise CorpusUnavailable("corpus row identity mismatch")

            raw_media = _extract_raw_media_bytes(media_col[indexed_task.row_offset])
            policy = rel.document.render
            render_key = (rel.document.snapshot, group_index, ordinal, policy.digest())

            media_obj, img_size = self._render_cache.get_or_render_with_size(
                render_key,
                lambda: rel.adapter.render_observation(indexed_task, raw_media, policy),
            )
            media_block = to_wire(media_obj)
            text_block = {"type": "text", "text": indexed_task.prompt}

            geo_session: Any | None = None
            if hasattr(rel.adapter, "create_session"):
                geo_session = rel.adapter.create_session(
                    indexed_task,
                    raw_media,
                    policy=policy,
                    hide_task_identity=rel.suite.corpus.hide_task_identity,
                )

            served_media_bytes: bytes | None = None
            served_media_mime: str | None = None
            served_media_sha256: str | None = None
            raw_obj_bytes = getattr(media_obj, "data", None)
            if isinstance(raw_obj_bytes, (bytes, bytearray)) and raw_obj_bytes:
                served_media_bytes = bytes(raw_obj_bytes)
                served_media_sha256 = hashlib.sha256(served_media_bytes).hexdigest()
                raw_obj_mime = getattr(media_obj, "mime_type", None) or indexed_task.metadata.get(
                    "media_mime"
                )
                if isinstance(raw_obj_mime, str) and raw_obj_mime.strip():
                    served_media_mime = raw_obj_mime.strip().lower()

            is_blind = split == "blind" or handle in rel.roster._blind
            door = _CorpusDoor(
                task=indexed_task,
                handle=handle,
                shard_path=shard_path,
                adapter=rel.adapter,
                policy=policy,
                identity=rel.identity,
                snapshot=rel.document.snapshot,
                image_size=img_size,
                raw_panorama=raw_media if rel.adapter.name == "street_geolocation" else None,
                reward_unit=rel.suite.corpus.reward_unit,
                verifier=rel.verifier,
                geo_session=geo_session,
                cost_mode=rel.suite.corpus.cost_mode,
                media_kind=getattr(media_obj, "kind", None)
                or (
                    str(indexed_task.metadata.get("media_kind"))
                    if indexed_task.metadata.get("media_kind")
                    else None
                ),
                media_bytes=served_media_bytes,
                media_sha256=served_media_sha256,
                media_mime=served_media_mime,
                license_spdx=rel.suite.corpus.license.spdx or rel.adapter.license().spdx,
                evaluation_only=bool(rel.suite.corpus.evaluation_only),
                is_blind=is_blind,
            )
            return Episode(
                episode_id=uuid.uuid4().hex,
                prompt="",
                blocks=(media_block, text_block),  # media first, as FineEnvs trained
                door=door,  # type: ignore[arg-type]
                catalogue=rel.catalogue,
                terminal=DEFAULT_CORPUS_TERMINAL,
                step_limit=64 if geo_session is not None else 12,
                release=lease.close,
            )
        except BaseException:
            lease.close()
            raise

    def grade(self, episode: Episode) -> Decision:
        """Grade a finished corpus episode. Sole reader of ``answers`` table."""
        if not isinstance(episode.door, _CorpusDoor):
            raise TypeError(f"episode {episode.episode_id} was not opened by CorpusReleases")
        episode.freeze()
        door = episode.door
        task = door.task

        # Read held-out answer ONLY here.
        answer_row = ShardReader(door.shard_path).read_answer(task.ordinal)

        # For street_geolocation, split contributor credit (post-grade attribution) from coordinates
        # while retaining country/attribution in reference for hierarchical scoring.
        reference = answer_row.reference
        post_grade_attribution: str | None = None
        ref_country: str | None = None
        if door.adapter.name == "street_geolocation" and isinstance(reference, Mapping):
            post_grade_attribution = str(
                reference.get("contributor") or door.adapter.license().attribution
            )
            if reference.get("country"):
                ref_country = str(reference["country"])
            clean_ref: dict[str, Any] = {
                "lat": reference["lat"],
                "lon": reference["lon"],
            }
            if ref_country:
                clean_ref["country"] = ref_country
            if reference.get("attribution") is not None:
                clean_ref["attribution"] = reference["attribution"]
            reference = clean_ref

        reward_unit = door.reward_unit
        if task.family == "transcription":
            if reward_unit == "cer":
                err_unit: str | None = error_unit_for(task.language, reward_unit=reward_unit)
            else:
                raw_unit = task.metadata.get("error_unit")
                err_unit = (
                    raw_unit
                    if raw_unit in ("cer", "wer")
                    else error_unit_for(task.language, reward_unit=reward_unit)
                )
        else:
            raw_unit = task.metadata.get("error_unit")
            err_unit = raw_unit if raw_unit in ("cer", "wer") else None
        norm = str(task.metadata.get("normalization") or "nfc-whitespace.v1")

        # Build full task metadata for verifiers (question, options, original image bounds,
        # country/region/attribution, cost_mode/reward_shape, and GeoSession ledger/state).
        record_metadata: dict[str, Any] = dict(task.metadata)
        record_metadata["family"] = task.family
        record_metadata["split"] = task.split
        if task.region is not None:
            record_metadata["region"] = task.region
        if "prompt" not in record_metadata and task.prompt:
            record_metadata["prompt"] = task.prompt
        orig_w = record_metadata.get("image_width")
        orig_h = record_metadata.get("image_height")
        if orig_w is None and isinstance(record_metadata.get("page_width"), int):
            orig_w = record_metadata["page_width"]
        if orig_h is None and isinstance(record_metadata.get("page_height"), int):
            orig_h = record_metadata["page_height"]
        if isinstance(orig_w, int) and not isinstance(orig_w, bool):
            record_metadata["image_width"] = orig_w
            record_metadata.setdefault("page_width", orig_w)
        if isinstance(orig_h, int) and not isinstance(orig_h, bool):
            record_metadata["image_height"] = orig_h
            record_metadata.setdefault("page_height", orig_h)
        if ref_country:
            record_metadata["country"] = ref_country
        if post_grade_attribution is not None:
            record_metadata["attribution"] = post_grade_attribution
        if door.cost_mode is not None and "cost_mode" not in record_metadata:
            record_metadata["cost_mode"] = door.cost_mode

        if door.geo_session is not None:
            gs = door.geo_session
            ledger_dict = gs.ledger.to_dict(
                cost_mode=gs._cost_mode,
                reward_shape=gs._reward_shape,
            )
            record_metadata["cost_mode"] = gs._cost_mode
            record_metadata["reward_shape"] = gs._reward_shape
            record_metadata["cost_ledger"] = ledger_dict
            record_metadata["session_ledger"] = ledger_dict
            record_metadata["n_looks"] = gs.ledger.n_looks
            record_metadata["n_maps"] = gs.ledger.n_maps
            record_metadata["n_pins"] = gs.ledger.n_pins
            record_metadata["n_moves"] = gs.ledger.n_moves
            record_metadata["pins"] = [dict(p) for p in gs.pins]
            record_metadata["geo_session_state"] = {
                "heading_deg": gs.heading_deg,
                "pitch_deg": gs.pitch_deg,
                "fov_deg": gs.fov_deg,
                "frame_index": gs.frame_index,
                "total_moved_meters": gs.total_moved_meters,
                "submitted": gs.submitted,
                "submitted_guess": dict(gs.submitted_guess) if gs.submitted_guess else None,
                "pin_count": len(gs.pins),
            }

        raw_answer = str(episode.answer or "")
        if not raw_answer and door.submitted_answer:
            raw_answer = door.submitted_answer

        record = PredictionRecord(
            task=door.handle,
            family=task.family,
            language=task.language,
            script=task.metadata.get("script"),
            answer=raw_answer,
            kind=answer_row.kind,  # type: ignore[arg-type]
            reference=reference,
            error_unit=err_unit,  # type: ignore[arg-type]
            reward_unit=reward_unit,
            normalization=norm,
            image_size=door.image_size,
            metadata=record_metadata,
        )

        active_verifier = self._verifier if self._verifier is not None else door.verifier
        vid = verifier_id_of(active_verifier)
        try:
            raw_decision = active_verifier(record)
        except Exception:  # noqa: BLE001 - NEVER leak exception message (may contain reference!)
            raw_decision = Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )

        effective_vid = str(raw_decision.score_verifier or vid)
        verifier_details: Mapping[str, Any] = {}
        if isinstance(raw_decision.provenance, Mapping):
            maybe_details = raw_decision.provenance.get("details")
            if isinstance(maybe_details, Mapping):
                verifier_details = maybe_details

        raw_split = str(task.split or "").strip().lower()
        effective_split = "blind" if door.is_blind else (raw_split or "test")
        # Defense-in-depth: NEVER expose reference on test/blind/unknown splits, on verifier
        # errors, or on non-synthetic Track C corpora (Table 2.9 withholding invariant).
        allow_reference = (
            door.adapter.name == "synthetic"
            and effective_split in ("train", "validation")
            and raw_split in ("train", "validation")
            and raw_decision.status is not Status.ERRORED
        )

        adapter_meta: Mapping[str, Any] = {}
        try:
            maybe_meta = door.adapter.post_grade_metadata(task)
            if isinstance(maybe_meta, Mapping):
                adapter_meta = maybe_meta
        except Exception:  # noqa: BLE001 - never fail grading on advisory metadata
            adapter_meta = {}

        raw_media_kind = (
            door.media_kind
            or task.metadata.get("media_kind")
            or adapter_meta.get("media_kind")
        )
        media_kind: str | None = (
            str(raw_media_kind).strip().lower()
            if isinstance(raw_media_kind, str) and raw_media_kind.strip()
            else None
        )
        if media_kind not in ("image", "audio"):
            media_kind = None

        raw_media_url = task.metadata.get("media_url")
        media_url: str | None = (
            str(raw_media_url).strip()
            if isinstance(raw_media_url, str) and raw_media_url.strip()
            else None
        )
        raw_media_ref = task.metadata.get("media_ref") or task.metadata.get("media_object_key")
        media_ref: str = (
            str(raw_media_ref).strip()
            if isinstance(raw_media_ref, str) and raw_media_ref.strip()
            else f"{door.snapshot}:{door.handle}"
        )
        media_mime: str | None = door.media_mime
        if media_mime is None:
            raw_mime = task.metadata.get("media_mime")
            if isinstance(raw_mime, str) and raw_mime.strip():
                media_mime = raw_mime.strip().lower()
        media_artifact_id: str | None = (
            f"sha256:{door.media_sha256}" if door.media_sha256 else None
        )
        if (
            self._media_uploader is not None
            and door._media_bytes is not None
            and media_kind in _MEDIA_KIND_TO_ARTIFACT_KIND
        ):
            artifact_kind = _MEDIA_KIND_TO_ARTIFACT_KIND[media_kind]
            default_mime = "image/png" if media_kind == "image" else "audio/wav"
            try:
                uploaded_id = self._media_uploader(
                    door._media_bytes,
                    kind=artifact_kind,
                    mime_type=media_mime or default_mime,
                    scenario_key=door.handle,
                )
            except Exception:  # noqa: BLE001 - never fail grading on advisory media upload
                uploaded_id = None
            if isinstance(uploaded_id, str) and uploaded_id.strip():
                media_artifact_id = uploaded_id.strip()
        door.media_artifact_id = media_artifact_id

        raw_err_rate = verifier_details.get("error_rate")
        error_rate: float | None = (
            float(raw_err_rate)
            if isinstance(raw_err_rate, (int, float)) and not isinstance(raw_err_rate, bool)
            else None
        )
        raw_err_unit = verifier_details.get("error_unit") or err_unit
        error_unit_out: str | None = (
            str(raw_err_unit) if raw_err_unit in ("cer", "wer") else None
        )

        field_matches_out: list[dict[str, Any]] = []
        raw_field_matches = verifier_details.get("field_matches")
        if isinstance(raw_field_matches, Mapping):
            pred_map: Mapping[str, Any] = {}
            ref_map: Mapping[str, Any] = {}
            if allow_reference:
                try:
                    parsed_pred = json.loads(raw_answer)
                    if isinstance(parsed_pred, Mapping):
                        pred_map = parsed_pred
                except (ValueError, TypeError):
                    pred_map = {}
                if isinstance(reference, Mapping):
                    ref_map = reference
            for fname, matched in raw_field_matches.items():
                row: dict[str, Any] = {"field": str(fname), "matched": bool(matched)}
                if allow_reference:
                    if fname in pred_map:
                        row["predicted"] = pred_map[fname]
                    if fname in ref_map:
                        row["expected"] = ref_map[fname]
                field_matches_out.append(row)

        raw_tts = task.metadata.get("tts_backend") or adapter_meta.get("tts_backend")
        tts_backend: str | None = (
            str(raw_tts).strip() if isinstance(raw_tts, str) and raw_tts.strip() else None
        )

        passed_flag: bool | None = (
            True
            if raw_decision.status is Status.PASSED
            else (False if raw_decision.status is Status.FAILED else None)
        )
        score_out: float | None = (
            float(raw_decision.score) if raw_decision.score is not None else None
        )

        corpus_episode: dict[str, Any] = {
            "split": effective_split,
            "media_kind": media_kind,
            "media_url": media_url,
            "media_ref": media_ref,
            "media_artifact_id": media_artifact_id,
            "media_mime": media_mime,
            "prediction": raw_answer,
            "reference_redacted": not allow_reference,
            "score": score_out,
            "passed": passed_flag,
            "verifier_id": effective_vid,
            "error_rate": error_rate,
            "error_unit": error_unit_out,
            "field_matches": field_matches_out,
            "tts_backend": tts_backend,
            "license_spdx": door.license_spdx or door.adapter.license().spdx,
            "evaluation_only": door.evaluation_only,
        }
        if allow_reference:
            corpus_episode["reference"] = reference

        obs_dict = record.to_world_observation(grader_kind=effective_vid).to_dict()
        obs_dict["corpus_episode"] = corpus_episode
        if isinstance(obs_dict.get("episode"), dict):
            obs_dict["episode"]["corpus_episode"] = dict(corpus_episode)
        world_state = bound_world_state(obs_dict)
        # Strict allowlisted provenance (never carries raw exception text; reference is only
        # present inside corpus_episode on train/validation synthetic episodes).
        provenance: dict[str, Any] = {
            "environment": door.identity["environment"],
            "suite": door.identity["suite"],
            "snapshot": door.snapshot,
            "handle": door.handle,
            "split": task.split,
            "verifier": vid,
            "world_state": world_state,
        }
        if post_grade_attribution is not None:
            provenance["attribution"] = post_grade_attribution
        if raw_decision.score is not None and not raw_decision.score_verifier:
            return replace(raw_decision, provenance=provenance, score_verifier=vid)
        return replace(raw_decision, provenance=provenance)


def select_blind_handles(
    doc: CorpusDocument,
    *,
    index_dir: Path,
    source_root: Path | None = None,
    adapter: CorpusAdapter,
    max_blind: int = MAX_BLIND_TASKS,
    access: CorpusAccess | None = None,
    verify_render: bool = True,
    fetcher: FetcherFn | None = None,
    resolver: ResolverFn | None = None,
) -> tuple[list[str], int]:
    """Select up to ``max_blind`` frozen test handles with equal group quotas, distinct documents
    first. When ``verify_render=True`` (default for local corpora), also verifies every selected
    blind task loads and renders cleanly at seal time. For remote-lazy indexed corpora
    (``verify_render=False``), selection reads ONLY local SQLite index shards (zero media download).

    Returns ``(blind_handles, replaced_failures_count)``.
    """
    roster = CorpusRoster(doc.snapshot, doc.groups)
    test_groups = [(g_idx, g) for g_idx, g in enumerate(doc.groups) if g.split == "test" and g.count > 0]
    if not test_groups:
        return [], 0

    cap = min(int(max_blind), MAX_BLIND_TASKS)
    # Build deterministic hash-ordered candidate lists per test group.
    candidates_by_group: dict[int, list[int]] = {}
    for g_idx, g in test_groups:
        ords = list(range(g.count))
        ords.sort(
            key=lambda o: hashlib.sha256(
                f"blind:{doc.snapshot}:{g.key}:{o}".encode()
            ).hexdigest()
        )
        candidates_by_group[g_idx] = ords

    # Pre-index shards by group and open a temporary disk cache to validate rendering.
    shards_by_group: dict[int, list[IndexShard]] = {}
    for s in doc.shards:
        shards_by_group.setdefault(s.group, []).append(s)

    selected: list[str] = []
    seen_docs: set[str] = set()
    replaced_failures = 0
    if verify_render:
        import pyarrow.parquet as pq

        effective_access = (
            access
            if access is not None
            else (CorpusAccess(root=source_root) if source_root is not None else CorpusAccess())
        )
    else:
        pq = None  # type: ignore[assignment]
        effective_access = None
    index_access = CorpusAccess(root=index_dir)
    shard_cache = ShardDiskCache()
    try:
        cursors = {g_idx: 0 for g_idx, _ in test_groups}
        # Round-robin across test groups for equal quotas; prefer unseen document_ids first.
        for allow_dup_docs in (False, True):
            progressed = True
            while len(selected) < cap and progressed:
                progressed = False
                for g_idx, g in test_groups:
                    if len(selected) >= cap:
                        break
                    ords = candidates_by_group[g_idx]
                    while cursors[g_idx] < len(ords):
                        ordinal = ords[cursors[g_idx]]
                        cursors[g_idx] += 1
                        shard = next(
                            s
                            for s in shards_by_group[g_idx]
                            if s.first <= ordinal < s.first + s.count
                        )
                        shard_path = shard_cache.get_or_load(
                            shard, lambda s=shard: fetch_shard_bytes(index_access, s)
                        )
                        task = ShardReader(shard_path).read_task(ordinal)
                        if not allow_dup_docs and task.document_id in seen_docs:
                            continue
                        if verify_render:
                            # Verify task actually loads and renders cleanly.
                            try:
                                assert effective_access is not None
                                src = doc.sources[task.source_file]
                                with open_source_file(
                                    effective_access, src, fetcher=fetcher, resolver=resolver
                                ) as fp:
                                    pf = pq.ParquetFile(fp)
                                    tbl = pf.read_row_group(
                                        task.row_group, columns=[adapter.MEDIA_COLUMN]
                                    )
                                    raw = _extract_raw_media_bytes(
                                        tbl[adapter.MEDIA_COLUMN].to_pylist()[task.row_offset]
                                    )
                                adapter.render_observation(task, raw, doc.render)
                            except Exception:  # noqa: BLE001
                                replaced_failures += 1
                                continue
                        selected.append(roster.format_handle("test", g.key, ordinal))
                        seen_docs.add(task.document_id)
                        progressed = True
                        break
    finally:
        shard_cache.close()

    return selected, replaced_failures


def verify_blind_handles_load(
    doc: CorpusDocument,
    blind_handles: Sequence[str],
    *,
    index_dir: Path,
    source_root: Path | None = None,
    adapter: CorpusAdapter,
    access: CorpusAccess | None = None,
    verify_render: bool = True,
    fetcher: FetcherFn | None = None,
    resolver: ResolverFn | None = None,
) -> int:
    """Verify every selected blind handle resolves, loads from its shard, and (when local) renders.

    Returns the real count of handles that failed verification (``0`` on a clean blind set).
    """
    if not blind_handles:
        return 0
    roster = CorpusRoster(doc.snapshot, doc.groups)
    shards_by_group: dict[int, list[IndexShard]] = {}
    for s in doc.shards:
        shards_by_group.setdefault(s.group, []).append(s)

    if verify_render:
        import pyarrow.parquet as pq

        effective_access = (
            access
            if access is not None
            else (CorpusAccess(root=source_root) if source_root is not None else CorpusAccess())
        )
    else:
        pq = None  # type: ignore[assignment]
        effective_access = None

    index_access = CorpusAccess(root=index_dir)
    shard_cache = ShardDiskCache()
    failures = 0
    try:
        for handle in blind_handles:
            try:
                parsed = roster.parse_handle(handle)
                if parsed is None:
                    failures += 1
                    continue
                g_idx, group, ordinal = parsed
                if group.split != "test":
                    failures += 1
                    continue
                shard = next(
                    s
                    for s in shards_by_group.get(g_idx, ())
                    if s.first <= ordinal < s.first + s.count
                )
                shard_path = shard_cache.get_or_load(
                    shard, lambda s=shard: fetch_shard_bytes(index_access, s)
                )
                reader = ShardReader(shard_path)
                task = reader.read_task(ordinal)
                reader.read_answer(ordinal)
                if verify_render:
                    assert effective_access is not None
                    src = doc.sources[task.source_file]
                    with open_source_file(
                        effective_access, src, fetcher=fetcher, resolver=resolver
                    ) as fp:
                        pf = pq.ParquetFile(fp)
                        available = set(pf.schema_arrow.names)
                        cols = [
                            c
                            for c in dict.fromkeys((adapter.ROW_KEY_COLUMN, adapter.MEDIA_COLUMN))
                            if c in available
                        ]
                        tbl = pf.read_row_group(task.row_group, columns=cols)
                        if adapter.ROW_KEY_COLUMN in available:
                            actual_key = str(
                                tbl[adapter.ROW_KEY_COLUMN].to_pylist()[task.row_offset]
                            )
                            if actual_key != task.row_key:
                                raise ValueError("blind task row_key mismatch")
                        raw = _extract_raw_media_bytes(
                            tbl[adapter.MEDIA_COLUMN].to_pylist()[task.row_offset]
                        )
                    adapter.render_observation(task, raw, doc.render)
            except Exception:  # noqa: BLE001
                failures += 1
    finally:
        shard_cache.close()
    return failures


__all__ = [
    "DEFAULT_CORPUS_TERMINAL",
    "CorpusMediaArtifact",
    "CorpusMediaUploader",
    "CorpusReleases",
    "hosted_media_uploader_for",
    "select_blind_handles",
    "verify_blind_handles_load",
]
