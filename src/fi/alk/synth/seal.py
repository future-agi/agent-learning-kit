"""Sealing pipelines for synthetic corpus bundles and procedural runner bundles."""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..bench.hosted_benchmark_entrypoint import release_manifest_digest
from ..harness.corpora.index import (
    IndexReport,
    count_corpus_document_overlap,
    index_corpus,
)
from ..harness.corpora.licenses import SYNTHETIC_LICENSE_SPDX, license_text_sha256
from ..harness.corpora.manifest import (
    DEFAULT_MAX_ROW_GROUP_BYTES,
    MAX_BLIND_TASKS,
    CorpusDocument,
    CorpusLicense,
    CorpusSuiteV1,
    RenderPolicy,
    seal_corpus_suite,
)
from ..harness.corpora.verdict import VERIFIER_REGISTRY
from ..harness.releases import ReleaseError
from .adapter import SyntheticCorpusAdapter
from .quality import QualityStats
from .spec import SynthSpec, is_cloud_tts_backend, is_excluded_tts_backend

_MULTILINGUAL_OCR_COMPATIBLE_VERIFIERS: frozenset[str] = frozenset(
    {
        "multilingual_ocr.v1",
        "ocr_cer.v1",
        "sarvam_ocr.v1",
        "mcq_vqa.v1",
        "layout_detection.v1",
        "layout_detection_f1.v1",
        "descriptive_vqa.v1",
    }
)
_MULTILINGUAL_OCR_FAMILIES: frozenset[str] = frozenset(
    {
        "section_ocr",
        "page_ocr",
        "mcq_vqa",
        "layout_detection",
        "descriptive_vqa",
    }
)


@dataclass(frozen=True)
class _ParquetMetadataSummary:
    """Non-media column summary extracted from synthetic Parquet files at seal time."""

    row_count: int
    verifier_ids: frozenset[str]
    families: frozenset[str]
    tts_backends: frozenset[str]


@dataclass(frozen=True)
class SealedSyntheticCorpus:
    """Result returned by :func:`seal_synthetic_corpus`."""

    out_dir: Path
    environment_dir: Path
    suite_dir: Path
    sources_dir: Path
    shards_dir: Path
    environment_digest: str
    suite: CorpusSuiteV1
    document: CorpusDocument
    blind_handles: list[str]
    index_report: IndexReport
    evaluation_only: bool


def _normalize_bundle_name(raw_name: str | None, spec: SynthSpec) -> str:
    candidate = (raw_name or "").strip() or f"synth_{spec.modality}_{spec.domain}"
    slug = re.sub(r"[^a-z0-9]+", "_", candidate.lower()).strip("_")
    if not slug:
        return "synth_corpus"
    if not slug[0].isalpha():
        slug = f"synth_{slug}"
    return slug


def _default_bundle_name(spec: SynthSpec) -> str:
    return _normalize_bundle_name(None, spec)


def _write_minimal_synth_environment(env_dir: Path, *, name: str, adapter: SyntheticCorpusAdapter) -> str:
    """Write minimal ``environment/`` manifest pair (``release.json``, ``tools.json``, ``policy.json``)."""
    env_dir.mkdir(parents=True, exist_ok=True)
    tools_payload = [
        {
            "name": t.name,
            "description": t.description,
            "parameters": dict(t.input_schema),
            "mutates_state": False,
        }
        for t in adapter.tools()
    ]
    tools_bytes = (json.dumps(tools_payload, indent=2) + "\n").encode("utf-8")
    policy_bytes = (json.dumps({"rules": [], "parameters": []}, indent=2) + "\n").encode("utf-8")
    (env_dir / "tools.json").write_bytes(tools_bytes)
    (env_dir / "policy.json").write_bytes(policy_bytes)

    files_map = {"policy.json": policy_bytes, "tools.json": tools_bytes}
    file_records = [
        {
            "path": rel,
            "sha256": hashlib.sha256(content).hexdigest(),
            "size": len(content),
        }
        for rel, content in sorted(files_map.items())
    ]
    release_payload: dict[str, Any] = {
        "schema_version": "futureagi.environment-release.v1",
        "name": name,
        "source": "corpus",
        "adapter": adapter.name,
        "files": file_records,
    }
    digest = release_manifest_digest(release_payload)
    release_payload["digest"] = digest
    (env_dir / "release.json").write_text(
        json.dumps(release_payload, indent=2) + "\n", encoding="utf-8"
    )
    return digest


def _inspect_parquet_metadata(parquet_files: Sequence[Path]) -> _ParquetMetadataSummary:
    """Inspect non-media Parquet columns (``verifier_id``, ``family``, ``metadata_json``).

    Preserves the zero-media-read guarantee (never reads ``media_bytes``). Fails closed with
    :class:`ReleaseError` on empty corpora or missing/unknown/recursive ``verifier_id`` entries.
    """
    import pyarrow.parquet as pq

    row_count = 0
    found_verifiers: set[str] = set()
    found_families: set[str] = set()
    found_tts_backends: set[str] = set()

    for pq_path in parquet_files:
        pf = pq.ParquetFile(pq_path)
        num_rows = int(pf.metadata.num_rows) if pf.metadata is not None else 0
        if num_rows == 0:
            continue
        row_count += num_rows

        available = set(pf.schema_arrow.names)
        if "verifier_id" not in available:
            raise ReleaseError(
                "corpus_verifier_invalid",
                f"{pq_path.name}: missing required 'verifier_id' column",
            )

        cols_to_read = [c for c in ("verifier_id", "family", "metadata_json") if c in available]
        tbl = pf.read(columns=cols_to_read)

        for idx, raw_vid in enumerate(tbl["verifier_id"].to_pylist()):
            vid = str(raw_vid or "").strip()
            if not vid:
                raise ReleaseError(
                    "corpus_verifier_invalid",
                    f"{pq_path.name}: row {idx} has empty verifier_id",
                )
            if vid == "synthetic_dispatch.v1":
                raise ReleaseError(
                    "corpus_verifier_invalid",
                    f"{pq_path.name}: row {idx} cannot set recursive verifier_id 'synthetic_dispatch.v1'",
                )
            if vid not in VERIFIER_REGISTRY:
                raise ReleaseError(
                    "corpus_verifier_invalid",
                    f"{pq_path.name}: row {idx} has unknown verifier_id {vid!r}",
                )
            found_verifiers.add(vid)

        if "family" in available:
            for raw_fam in tbl["family"].to_pylist():
                fam = str(raw_fam or "").strip()
                if fam:
                    found_families.add(fam)

        if "metadata_json" in available:
            for raw_meta in tbl["metadata_json"].to_pylist():
                if raw_meta is None:
                    continue
                meta_obj: Any = raw_meta
                if isinstance(raw_meta, str):
                    stripped = raw_meta.strip()
                    if not stripped:
                        continue
                    try:
                        meta_obj = json.loads(stripped)
                    except ValueError:
                        continue
                if isinstance(meta_obj, Mapping):
                    raw_tts = meta_obj.get("tts_backend")
                    if raw_tts is not None:
                        tts_norm = str(raw_tts).strip().lower()
                        if tts_norm:
                            found_tts_backends.add(tts_norm)

    if row_count == 0 or not found_verifiers:
        raise ReleaseError("corpus_empty", "synthetic Parquet files contain zero rows")

    return _ParquetMetadataSummary(
        row_count=row_count,
        verifier_ids=frozenset(found_verifiers),
        families=frozenset(found_families),
        tts_backends=frozenset(found_tts_backends),
    )


def _infer_verifier_id(
    spec: SynthSpec,
    rows_root: Path,
    *,
    summary: _ParquetMetadataSummary | None = None,
) -> str:
    """Resolve suite verifier from Parquet ``verifier_id`` column (zero media reads).

    * Single distinct registered verifier -> returns that verifier ID.
    * Multiple distinct registered verifiers -> returns ``"synthetic_dispatch.v1"``.
    * Zero rows or empty/unknown verifier IDs -> raises :class:`ReleaseError`.
    """
    del spec  # Modality fallback is intentionally disallowed; every row must name its verifier.
    if summary is None:
        parquet_files = sorted(
            p for p in rows_root.rglob("*.parquet") if p.is_file() and not p.is_symlink()
        )
        if not parquet_files:
            raise ReleaseError("corpus_empty", f"no .parquet files found under {rows_root}")
        summary = _inspect_parquet_metadata(parquet_files)
    if len(summary.verifier_ids) == 1:
        return next(iter(summary.verifier_ids))
    return "synthetic_dispatch.v1"


def _resolve_suite_verifier_id(
    bundle_name: str,
    spec: SynthSpec,
    rows_root: Path,
    *,
    explicit_verifier_id: str | None,
    summary: _ParquetMetadataSummary,
) -> str:
    """Validate an explicit verifier ID against row verifiers or infer one from rows."""
    if explicit_verifier_id is None:
        return _infer_verifier_id(spec, rows_root, summary=summary)

    cleaned = str(explicit_verifier_id).strip()
    if not cleaned or cleaned not in VERIFIER_REGISTRY:
        raise ReleaseError(
            "corpus_verifier_invalid",
            f"{bundle_name}: unknown verifier_id {explicit_verifier_id!r}",
        )
    if cleaned == "synthetic_dispatch.v1":
        return cleaned
    if cleaned == "multilingual_ocr.v1":
        if (
            summary.verifier_ids.issubset(_MULTILINGUAL_OCR_COMPATIBLE_VERIFIERS)
            and summary.families.issubset(_MULTILINGUAL_OCR_FAMILIES)
        ):
            return cleaned
        raise ReleaseError(
            "corpus_verifier_conflict",
            f"{bundle_name}: explicit verifier_id 'multilingual_ocr.v1' conflicts with row "
            f"verifiers {sorted(summary.verifier_ids)} / families {sorted(summary.families)}",
        )
    explicit_fn = VERIFIER_REGISTRY[cleaned]
    if not all(VERIFIER_REGISTRY[vid] is explicit_fn for vid in summary.verifier_ids):
        raise ReleaseError(
            "corpus_verifier_conflict",
            f"{bundle_name}: explicit verifier_id {cleaned!r} conflicts with row verifier_ids "
            f"{sorted(summary.verifier_ids)}; omit verifier_id or pass 'synthetic_dispatch.v1'",
        )
    return cleaned


def seal_synthetic_corpus(
    spec: SynthSpec,
    rows_dir: str | Path,
    out_dir: str | Path,
    *,
    proofs: Mapping[str, Any] | None = None,
    evaluation_only: bool | None = None,
    name: str | None = None,
    verifier_id: str | None = None,
    render_policy: RenderPolicy | None = None,
    hosted: bool = True,
    max_blind: int = MAX_BLIND_TASKS,
    max_row_group_bytes: int = DEFAULT_MAX_ROW_GROUP_BYTES,
    quality_stats: QualityStats | Mapping[str, Any] | None = None,
) -> SealedSyntheticCorpus:
    """Index synthetic Parquet rows and seal a verifiable ALK corpus bundle.

    Pipeline: ``index_corpus`` -> ``select_blind_handles`` -> ``verify_blind_handles_load`` ->
    ``seal_corpus_suite``.

    Output directory layout (compatible with ``CorpusAccess(root=out_dir)`` and
    ``python -m fi.alk.harness.corpora verify --bundle <out_dir> --hosted``):
    * ``out_dir/environment/`` (minimal corpus environment manifest)
    * ``out_dir/suite/`` (sealed ``suite.json``, ``corpus.json``, ``blind.json``, ``proofs.json``,
      ``provision.json``, ``ATTRIBUTION.md``)
    * ``out_dir/sources/`` (Parquet sources matching ``SourceFile.path``)
    * ``out_dir/shards/`` (gzip-compressed SQLite shards matching ``IndexShard.path``)
    """
    from ..harness.corpora.releases import select_blind_handles, verify_blind_handles_load

    rows_root = Path(rows_dir).resolve()
    if not rows_root.is_dir():
        raise ReleaseError("corpus_empty", f"rows_dir {rows_root} does not exist or is not a directory")

    parquet_files = sorted(
        p for p in rows_root.rglob("*.parquet") if p.is_file() and not p.is_symlink()
    )
    if not parquet_files:
        raise ReleaseError("corpus_empty", f"no .parquet files found under {rows_root}")

    out_path = Path(out_dir).resolve()
    adapter = SyntheticCorpusAdapter()
    bundle_name = _normalize_bundle_name(name, spec)

    meta_summary = _inspect_parquet_metadata(parquet_files)

    extra_proofs = dict(proofs) if proofs is not None else {}
    resolved_tts = extra_proofs.get("tts_backend")
    resolved_tts_str = (
        str(resolved_tts).strip()
        if isinstance(resolved_tts, str) and resolved_tts.strip()
        else None
    )

    for candidate_tts in (*meta_summary.tts_backends, resolved_tts_str, spec.tts_backend):
        if is_excluded_tts_backend(candidate_tts):
            raise ReleaseError(
                "corpus_forbidden_tts",
                f"{bundle_name}: ElevenLabs is excluded due to Terms of Service prohibiting "
                "ML dataset/training use",
            )

    row_cloud_tts = sorted(b for b in meta_summary.tts_backends if is_cloud_tts_backend(b))
    if row_cloud_tts and not spec.allow_training_with_cloud_tts and evaluation_only is False:
        raise ReleaseError(
            "corpus_cloud_tts_policy",
            f"{bundle_name}: cannot seal with evaluation_only=False when Parquet rows contain "
            f"cloud TTS backend(s) {row_cloud_tts} without spec.allow_training_with_cloud_tts=True",
        )

    cloud_tts_used = spec.uses_cloud_tts(
        resolved_tts_backend=resolved_tts_str,
        observed_tts_backends=meta_summary.tts_backends,
    )
    effective_eval_only = spec.effective_evaluation_only(
        resolved_tts_backend=resolved_tts_str,
        observed_tts_backends=meta_summary.tts_backends,
        explicit=evaluation_only,
    )

    effective_verifier = _resolve_suite_verifier_id(
        bundle_name,
        spec,
        rows_root,
        explicit_verifier_id=verifier_id,
        summary=meta_summary,
    )

    license_info = CorpusLicense(
        spdx=SYNTHETIC_LICENSE_SPDX,
        commercial_use=True,
        text_sha256=license_text_sha256(SYNTHETIC_LICENSE_SPDX),
        attribution=(
            "Future AGI Synthetic Modality Engine "
            f"({SYNTHETIC_LICENSE_SPDX})"
            + (" [evaluation_only: cloud TTS]" if effective_eval_only and cloud_tts_used else "")
        ),
    )

    with tempfile.TemporaryDirectory(prefix="alk-synth-seal-") as td:
        td_path = Path(td)
        stage_root = td_path / "stage"
        stage_sources = stage_root / "sources"
        index_dir = td_path / "index"

        # Stage sources under stage/sources/ so SourceFile.path is "sources/<rel>.parquet"
        # and a single CorpusAccess(root=out_dir) resolves both sources/ and shards/.
        for pq_file in parquet_files:
            rel = pq_file.relative_to(rows_root)
            dst = stage_sources / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(pq_file, dst)

        report = index_corpus(
            adapter,
            stage_root,
            index_dir,
            render_policy=render_policy,
            max_row_group_bytes=max_row_group_bytes,
            seed=spec.seed,
        )

        blind_handles, replaced = select_blind_handles(
            report.document,
            index_dir=index_dir,
            source_root=stage_root,
            adapter=adapter,
            max_blind=max_blind,
            verify_render=True,
        )
        doc_overlap = count_corpus_document_overlap(report.document, index_dir)
        if doc_overlap != 0:
            raise ReleaseError(
                "corpus_split_leak",
                f"{bundle_name}: indexed shards have {doc_overlap} overlapping document_id(s) across splits",
            )
        blind_load_failures = verify_blind_handles_load(
            report.document,
            blind_handles,
            index_dir=index_dir,
            source_root=stage_root,
            adapter=adapter,
            verify_render=True,
        )
        if blind_load_failures != 0:
            raise ReleaseError(
                "corpus_blind_load_failed",
                f"{bundle_name}: {blind_load_failures} selected blind handle(s) failed load verification",
            )

        out_path.mkdir(parents=True, exist_ok=True)
        sources_out = out_path / "sources"
        shards_out = out_path / "shards"
        env_out = out_path / "environment"
        suite_out = out_path / "suite"

        # Materialize sources/ and shards/ into out_dir cleanly.
        if rows_root != sources_out:
            if sources_out.exists():
                shutil.rmtree(sources_out)
            shutil.copytree(stage_sources, sources_out)

        if shards_out.exists():
            shutil.rmtree(shards_out)
        shards_out.mkdir(parents=True, exist_ok=True)
        src_shards = index_dir / "shards"
        if src_shards.is_dir():
            for shard_file in sorted(src_shards.glob("*.sqlite.gz")):
                shutil.copy2(shard_file, shards_out / shard_file.name)

        env_digest = _write_minimal_synth_environment(env_out, name=bundle_name, adapter=adapter)

        quality_payload: dict[str, Any] | None = None
        if isinstance(quality_stats, QualityStats):
            quality_payload = quality_stats.to_dict()
        elif isinstance(quality_stats, Mapping):
            quality_payload = dict(quality_stats)

        # Merge caller proofs FIRST, then overwrite with authoritative computed keys so caller
        # proofs can never contradict sealed flags or digests.
        merged_proofs: dict[str, Any] = dict(extra_proofs)
        authoritative_proofs: dict[str, Any] = {
            "engine": "synth_corpus",
            "environment": env_digest,
            "corpus": {
                "engine": "corpus_index",
                "document_overlap": doc_overlap,
                "blind_load_failures": blind_load_failures,
            },
            "spec_digest": spec.spec_digest,
            "spec": spec.model_dump(mode="json"),
            "snapshot": report.document.snapshot,
            "total_tasks": report.total_tasks,
            "skipped_by_reason": dict(report.skipped_by_reason),
            "document_overlap": doc_overlap,
            "blind_load_failures": blind_load_failures,
            "blind_replaced_candidates": replaced,
            "blind_count": len(blind_handles),
            "media_bytes_read": report.media_bytes_read,
            "verifier_id": effective_verifier,
            "row_verifier_ids": sorted(meta_summary.verifier_ids),
            "evaluation_only": effective_eval_only,
            "cloud_tts_used": cloud_tts_used,
            "tts_backends": sorted(meta_summary.tts_backends),
        }
        if len(meta_summary.tts_backends) == 1:
            authoritative_proofs["tts_backend"] = next(iter(meta_summary.tts_backends))
        elif len(meta_summary.tts_backends) > 1:
            authoritative_proofs["tts_backend"] = ",".join(sorted(meta_summary.tts_backends))
        if quality_payload is not None:
            authoritative_proofs["quality_stats"] = quality_payload
        merged_proofs.update(authoritative_proofs)

        attribution = adapter.attribution_markdown()
        if effective_eval_only and cloud_tts_used:
            attribution = (
                attribution.rstrip()
                + "\n- Policy: `evaluation_only=true` (cloud TTS backend used without training opt-in).\n"
            )

        sealed = seal_corpus_suite(
            suite_out,
            name=bundle_name,
            environment_digest=env_digest,
            corpus_doc=report.document,
            license_info=license_info,
            verifier_id=effective_verifier,
            blind_handles=blind_handles,
            proofs=merged_proofs,
            attribution_text=attribution,
            hosted=hosted,
            evaluation_only=effective_eval_only,
            cost_mode=adapter.cost_mode,
            hide_task_identity=adapter.hide_task_identity,
            provision={
                "kind": "corpus",
                "adapter": adapter.name,
                "modality": spec.modality,
                "domain": spec.domain,
                "spec_digest": spec.spec_digest,
            },
            metadata={
                "synthetic": True,
                "modality": spec.modality,
                "domain": spec.domain,
                "spec_digest": spec.spec_digest,
            },
        )

    return SealedSyntheticCorpus(
        out_dir=out_path,
        environment_dir=env_out,
        suite_dir=suite_out,
        sources_dir=sources_out,
        shards_dir=shards_out,
        environment_digest=env_digest,
        suite=sealed,
        document=report.document,
        blind_handles=blind_handles,
        index_report=report,
        evaluation_only=effective_eval_only,
    )


def seal_procedural_bundle(
    runner: Any,
    out_dir: str | Path,
    *,
    proofs: Mapping[str, Any] | None = None,
    selected_task_ids: Sequence[str] | None = None,
    upstream_revision: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Seal a procedural runner bundle by delegating to ``runner.seal_release_bundle``.

    Preserves the INV-2 ``environment_release.tar.gz`` / ``suite_release.tar.gz`` separation
    implemented by ALK's existing runners (PortSim, AirOps, Wordle, CardArithmetic).
    """
    seal_fn = getattr(runner, "seal_release_bundle", None)
    if not callable(seal_fn):
        raise TypeError(
            f"runner {type(runner).__name__!r} does not implement seal_release_bundle()"
        )

    sig = inspect.signature(seal_fn)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    call_kwargs: dict[str, Any] = dict(kwargs)
    if selected_task_ids is not None and ("selected_task_ids" in params or has_var_kw):
        call_kwargs["selected_task_ids"] = selected_task_ids
    if upstream_revision is not None and ("upstream_revision" in params or has_var_kw):
        call_kwargs["upstream_revision"] = upstream_revision
    if proofs is not None:
        if "parity_proof" in params or has_var_kw:
            call_kwargs.setdefault("parity_proof", dict(proofs))
        elif "proofs" in params:
            call_kwargs.setdefault("proofs", dict(proofs))

    result = seal_fn(Path(out_dir).resolve(), **call_kwargs)
    return dict(result) if isinstance(result, Mapping) else {"result": result}


__all__ = [
    "SealedSyntheticCorpus",
    "seal_procedural_bundle",
    "seal_synthetic_corpus",
]
