"""A design inside the hosted sandbox: the job's control process.

It reads the job's `metadata.design` (a design has no agent and no source, so not through
`HarnessJob`), unpacks the template the platform delivered under `--releases` into the workspace
when there is one, and waits while the conversation's builder designs, exactly as an adaptation's
control process waits. The builder's `finish_design`, `stop_design` or a parked question writes
`design-output/result.json` and the finished marker; this process turns that into the exit code.

A resumed design (`resume_from`) starts from the checkpointed workspace the platform uploaded, so
the design is already there and is kept. How the earlier attempt ended is not: a checkpoint holds
its parked or failed result, which would end this attempt as soon as it starts.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..container_image.hosted import ContainerImageRef, load_hosted_container_image
from ..container_image.models import ContainerImageError
from ..container_image.world_builder import prepare_container_image_workspace
from ..releases import (
    _DIGEST_PATTERN,
    _SLUG_PATTERN,
    RELEASES_SUITE,
    ReleaseError,
    environment_directory,
)
from .documents import parse_documents, parsed_root
from .reviewed_sources import document_manifest
from .tools import FINISHED_MARKER, RESULT
from .workspace import (
    AUDIO_SUFFIXES,
    DESIGN,
    IMAGE_SUFFIXES,
    DocumentRecord,
    Modality,
    marker_matches,
    open_design,
)

OUTPUT = "design-output"


def ready_marker(workspace: Path) -> Path:
    return workspace.parent / f".{workspace.name}-design-ready"


async def wait_for_design(workspace: Path, attempt_id: str) -> None:
    for _ in range(150):
        if marker_matches(ready_marker(workspace), attempt_id):
            return
        if marker_matches(workspace / FINISHED_MARKER, attempt_id):
            raise RuntimeError("The design control process could not open the design.")
        await asyncio.sleep(2)
    raise RuntimeError("The design control process has not opened the design.")


class _Release(BaseModel):
    # The platform also names the release and its archive; the digest is what is unpacked.
    model_config = ConfigDict(extra="ignore")

    digest: str = Field(pattern=_DIGEST_PATTERN)


class DesignTemplateRef(BaseModel):
    """The template as the platform staged it: its environment chain (a root release, so one)
    and the suite proved against it, under `--releases`."""

    model_config = ConfigDict(extra="ignore")

    environment: list[_Release] = Field(min_length=1, max_length=1)
    suite: _Release


class DesignDocumentRef(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1)
    name: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    size: int = Field(ge=0)


class DesignJob(BaseModel):
    """`metadata.design` of a hosted design job, written by the platform."""

    model_config = ConfigDict(extra="ignore")

    attempt_id: str = Field(min_length=1)
    name: str = Field(pattern=_SLUG_PATTERN)
    requirements: str = ""
    modality: Modality | None = None
    template: DesignTemplateRef | None = None
    resume_from: str | None = None
    documents: list[DesignDocumentRef] = Field(default_factory=list)
    container_image: ContainerImageRef | None = None
    personal_data_mode: Literal["none", "synthetic_replace", "keep"] | None = None


def design_job(job: dict) -> DesignJob:
    return DesignJob.model_validate((job.get("metadata") or {}).get("design"))


def design_attempt_id(job: dict | None) -> str | None:
    """Return the non-empty `metadata.design.attempt_id` if present, without raising."""
    if not isinstance(job, dict):
        return None
    meta = job.get("metadata")
    if not isinstance(meta, dict):
        return None
    design = meta.get("design")
    if not isinstance(design, dict):
        return None
    raw = design.get("attempt_id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def ready_attempt_id(workspace: Path) -> str | None:
    """Return the non-empty `attempt_id` recorded in the design ready marker, if any."""
    try:
        payload = json.loads(ready_marker(workspace).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    raw = payload.get("attempt_id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def design_completed_on_disk(workspace: Path) -> bool:
    """Whether `design-output/result.json` or `.futureagi-build-finished.json` records a sealed completion."""
    for path in (workspace / OUTPUT / RESULT, workspace / FINISHED_MARKER):
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("status") == "completed":
            return True
    return False


def failed(
    output: Path,
    workspace: Path,
    code: str,
    message: str,
    *,
    attempt_id: str | None = None,
) -> int:
    workspace.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    (output / RESULT).write_text(
        json.dumps(
            {
                "status": "failed",
                "failure": {"code": code, "message": message},
                **({"attempt_id": attempt_id} if attempt_id is not None else {}),
            }
        ),
        encoding="utf-8",
    )
    (workspace / FINISHED_MARKER).write_text(
        json.dumps({"status": "failed", "attempt_id": attempt_id}), encoding="utf-8"
    )
    print(f"design failed: {code}: {message}")
    return 2


def clear_source_failure(output: Path, workspace: Path) -> None:
    try:
        result = json.loads((output / RESULT).read_bytes())
    except (OSError, ValueError):
        return
    if result.get("status") == "failed" and (result.get("failure") or {}).get(
        "code", ""
    ).startswith("source_"):
        (output / RESULT).unlink()
        (workspace / FINISHED_MARKER).unlink(missing_ok=True)


def _forget_unfinished(output: Path, workspace: Path) -> None:
    """Drop the output of an earlier attempt that did not complete."""
    try:
        result = json.loads((output / RESULT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        result = {}
    if result.get("status") != "completed":
        (workspace / FINISHED_MARKER).unlink(missing_ok=True)
        shutil.rmtree(output, ignore_errors=True)


_PARSEABLE_SAMPLE_SUFFIXES = (".png", ".jpg", ".jpeg", ".wav")
_ALL_MEDIA_SAMPLE_SUFFIXES = (
    *IMAGE_SUFFIXES,
    *AUDIO_SUFFIXES,
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
    ".wave",
)


def _parse_sample_documents(
    documents_dir: Path, workspace: Path
) -> list[DocumentRecord]:
    """Parse uploaded sample-class media files (image/* and audio/*) via the sandboxed
    `parse_documents` child so dimensions/audio metadata live under `documents-text/`
    without touching raw sample bytes in the control process."""
    if not documents_dir.is_dir():
        return []
    all_files = [
        path
        for path in sorted(documents_dir.iterdir())
        if path.is_file() and not path.is_symlink()
    ]
    media_files = [
        path for path in all_files if path.suffix.lower() in _ALL_MEDIA_SAMPLE_SUFFIXES
    ]
    if not media_files:
        return []
    out_dir = parsed_root(workspace)
    out_dir.mkdir(parents=True, exist_ok=True)
    # Pointer lives beside the workspace (outside checkpoints/releases) so tools and
    # INV-1 read confinement find the read-only sample directory without embedding paths
    # inside workspace files.
    (out_dir / ".documents-dir").write_text(
        str(documents_dir.resolve()), encoding="utf-8"
    )
    sample_files = [
        path for path in media_files if path.suffix.lower() in _PARSEABLE_SAMPLE_SUFFIXES
    ]
    if not sample_files:
        return []
    if len(sample_files) == len(all_files):
        return parse_documents(documents_dir, out_dir)
    with tempfile.TemporaryDirectory(prefix="alk-sample-parse-") as staging:
        staged_dir = Path(staging)
        for sample_path in sample_files:
            target = staged_dir / sample_path.name
            try:
                os.link(sample_path, target)
            except OSError:
                shutil.copyfile(sample_path, target)
        return parse_documents(staged_dir, out_dir)


def _merge_parsed_samples(
    documents: list[DocumentRecord], parsed_samples: list[DocumentRecord]
) -> list[DocumentRecord]:
    """Attach parsed style-only metadata onto matching media `DocumentRecord` entries while
    preserving `(id, name, file, sha256, size)` for receipt validation and resume checks."""
    by_file_sha = {(rec.file, rec.sha256): rec for rec in parsed_samples}
    by_file = {rec.file: rec for rec in parsed_samples}
    merged: list[DocumentRecord] = []
    for doc in documents:
        if doc.is_media:
            matched = by_file_sha.get((doc.file, doc.sha256)) or by_file.get(doc.file)
            if matched is not None:
                merged.append(
                    doc.model_copy(
                        update={
                            "kind": matched.kind,
                            "parts": matched.parts,
                            "error": matched.error,
                        }
                    )
                )
                continue
        merged.append(doc)
    return merged


def run_hosted(args: argparse.Namespace) -> int:
    workspace = Path(args.workspace)
    output = workspace / OUTPUT
    # First, before the conversation's builder has had time to finish this attempt.
    _forget_unfinished(output, workspace)
    try:
        payload = json.loads(Path(args.job).read_text(encoding="utf-8"))
        job = design_job(payload)
    except (OSError, ValueError, ValidationError) as exc:
        return failed(output, workspace, "design_job_invalid", str(exc)[:600])
    releases = Path(args.releases)
    template = (
        (
            environment_directory(releases, job.template.environment[0].digest),
            releases / RELEASES_SUITE,
        )
        if job.template is not None
        else None
    )
    try:
        if job.container_image is not None and not (workspace / DESIGN).is_file():
            inspection = load_hosted_container_image(workspace, job.container_image)
            try:
                prepare_container_image_workspace(
                    inspection,
                    workspace,
                    name=job.name,
                    modality="chat",
                    scenario_count=payload.get("scenario_count", 10),
                )
            except ContainerImageError as exc:
                raise ReleaseError(exc.code, exc.detail) from exc
        documents_dir = Path(args.documents)
        parsed_samples = _parse_sample_documents(documents_dir, workspace)
        documents = [
            DocumentRecord(
                id=doc.id,
                name=doc.name,
                file=doc.name,
                sha256=doc.sha256,
                size=doc.size,
            )
            for doc in job.documents
        ]
        if not documents:
            documents = document_manifest(documents_dir, workspace=workspace)
        if parsed_samples:
            documents = _merge_parsed_samples(documents, parsed_samples)
        open_design(
            workspace,
            name=job.name,
            requirements=job.requirements,
            modality=job.modality,
            template=template,
            documents=documents,
            scenario_count=payload.get("scenario_count", 10),
            reviewed_snapshot=args.reviewed_snapshot,
            source_review_receipt=payload["metadata"].get("source_review_receipt"),
            personal_data_mode=job.personal_data_mode,
        )
    except ReleaseError as exc:
        return failed(
            output, workspace, exc.code, exc.detail[:600], attempt_id=job.attempt_id
        )
    ready_marker(workspace).write_text(
        json.dumps({"attempt_id": job.attempt_id}), encoding="utf-8"
    )
    deadline = time.monotonic() + int(
        os.environ.get("ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS") or 3300
    )
    while time.monotonic() < deadline:
        if marker_matches(
            workspace / FINISHED_MARKER, job.attempt_id
        ) and marker_matches(output / RESULT, job.attempt_id):
            result = json.loads((output / RESULT).read_text(encoding="utf-8"))
            print(
                json.dumps(
                    {"status": result.get("status"), "failure": result.get("failure")}
                )
            )
            return 0 if result.get("status") == "completed" else 2
        time.sleep(5)
    return failed(
        output,
        workspace,
        "design_unfinished",
        "the design did not finish in time",
        attempt_id=job.attempt_id,
    )
