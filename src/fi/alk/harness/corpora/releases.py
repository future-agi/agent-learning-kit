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

import hashlib
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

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
from .render import RenderCache, render_panorama_view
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
    """Minimal door for corpus episodes (handles ``look`` for ``street_geolocation`` and ``/episode_log``)."""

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
        self.log = _CorpusActionLog()
        self.episode_log_snapshot: dict[str, Any] | None = None

    def enter(self, call: ToolCall) -> Outcome:
        self.log.append(call.tool, call.arguments or {})
        if call.tool == "look" and self.adapter.name == "street_geolocation":
            if self._raw_panorama is None:
                return Outcome(
                    "refused",
                    503,
                    refusal_code="panorama_unavailable",
                    reason="panorama bytes unavailable",
                )
            args = call.arguments or {}
            try:
                heading = float(args["heading_deg"])
                pitch = float(args["pitch_deg"])
                fov = float(args["fov_deg"])
                media = render_panorama_view(
                    self._raw_panorama,
                    heading_deg=heading,
                    pitch_deg=pitch,
                    fov_deg=fov,
                    policy=self.policy,
                )
                wire_block = to_wire(media)
            except Exception as exc:  # noqa: BLE001 - convert any render error to a clean tool refusal
                return Outcome(
                    "refused",
                    400,
                    refusal_code="render_failed",
                    reason=f"could not render panorama view: {exc}",
                )
            return Outcome(
                "committed",
                200,
                result={"heading_deg": heading, "pitch_deg": pitch, "fov_deg": fov},
                blocks=(wire_block,),
            )
        return Outcome(
            "refused",
            400,
            refusal_code="tool_not_supported",
            reason=f"tool {call.tool!r} is not supported on this corpus",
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
        verifier: Verifier = exact_match,
        verify_hosted_license: bool = False,
        shard_cache: ShardDiskCache | None = None,
        row_group_cache: RowGroupCache | None = None,
        render_cache: RenderCache | None = None,
        fetcher: FetcherFn | None = None,
        resolver: ResolverFn | None = None,
    ) -> None:
        self._verifier = verifier
        self._owns_shard_cache = shard_cache is None
        self._shard_cache = shard_cache or ShardDiskCache()
        self._rg_cache = row_group_cache or RowGroupCache()
        self._render_cache = render_cache or RenderCache()
        self._fetcher = fetcher
        self._resolver = resolver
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
            )
            return Episode(
                episode_id=uuid.uuid4().hex,
                prompt="",
                blocks=(media_block, text_block),  # media first, as FineEnvs trained
                door=door,  # type: ignore[arg-type]
                catalogue=rel.catalogue,
                terminal=DEFAULT_CORPUS_TERMINAL,
                step_limit=12,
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

        # For street_geolocation, split contributor credit (post-grade attribution) from coordinates.
        reference = answer_row.reference
        post_grade_attribution: str | None = None
        if door.adapter.name == "street_geolocation" and isinstance(reference, Mapping):
            post_grade_attribution = str(
                reference.get("contributor") or door.adapter.license().attribution
            )
            reference = {"lat": reference["lat"], "lon": reference["lon"]}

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

        record = PredictionRecord(
            task=door.handle,
            family=task.family,
            language=task.language,
            script=task.metadata.get("script"),
            answer=str(episode.answer or ""),
            kind=answer_row.kind,  # type: ignore[arg-type]
            reference=reference,
            error_unit=err_unit,  # type: ignore[arg-type]
            reward_unit=reward_unit,
            normalization=norm,
            image_size=door.image_size,
            metadata={"split": task.split},
        )

        vid = verifier_id_of(self._verifier)
        try:
            raw_decision = self._verifier(record)
        except Exception:  # noqa: BLE001 - NEVER leak exception message (may contain reference!)
            raw_decision = Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )

        world_state = bound_world_state(
            record.to_world_observation(grader_kind=vid).to_dict()
        )
        # Strict allowlisted provenance (never carries reference or raw exception text).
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
        return replace(raw_decision, provenance=provenance)


def select_blind_handles(
    doc: CorpusDocument,
    *,
    index_dir: Path,
    source_root: Path,
    adapter: CorpusAdapter,
    max_blind: int = MAX_BLIND_TASKS,
) -> tuple[list[str], int]:
    """Select up to ``max_blind`` frozen test handles with equal group quotas, distinct documents
    first, verifying every selected blind task loads and renders cleanly at seal time.

    Returns ``(blind_handles, replaced_failures_count)``.
    """
    import pyarrow.parquet as pq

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
    access = CorpusAccess(root=source_root)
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
                        # Verify task actually loads and renders cleanly.
                        try:
                            src = doc.sources[task.source_file]
                            with open_source_file(access, src) as fp:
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


__all__ = [
    "DEFAULT_CORPUS_TERMINAL",
    "CorpusReleases",
    "select_blind_handles",
]
