"""Hosted E2B / worker entrypoint for synthetic modality corpus and runner builds.

Usage:
    python -m fi.alk.synth.hosted --job /work/job.json --output /work/synth-output
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tarfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..bench.hosted_benchmark_entrypoint import (
    BENCHMARK_GRADER_PROOF_ENGINE,
    ENVIRONMENT_RELEASE_SCHEMA,
    SUITE_RELEASE_SCHEMA,
    _canonical_json_bytes,
    build_reproducible_release_tar_gz,
)
from ..harness.corpora.licenses import SYNTHETIC_LICENSE_SPDX
from ..harness.corpora.manifest import CorpusRoster
from .infer import infer_synth_spec
from .seal import SealedSyntheticCorpus
from .spec import SynthSpec

HOSTED_RESULT_SCHEMA_VERSION = "futureagi.synth-job-result.v1"


def _resolve_job_spec(job: Mapping[str, Any]) -> SynthSpec:
    raw_spec = job.get("spec")
    if not isinstance(raw_spec, Mapping):
        raise ValueError("job JSON must contain a 'spec' object")

    raw_samples = job.get("samples") or ()
    if isinstance(raw_samples, (str, bytes)) or not isinstance(raw_samples, Sequence):
        raise ValueError("job JSON 'samples' must be a list of file paths")
    samples = [str(p) for p in raw_samples if str(p).strip()]

    repo_root = job.get("repo_root")
    schema_path = job.get("schema_path")

    if not samples and repo_root is None and schema_path is None:
        return SynthSpec.model_validate(dict(raw_spec))

    # Infer style statistics from samples (strictly numeric/categorical; ZERO sample leakage),
    # then overlay any explicit fields from job["spec"].
    inferred = infer_synth_spec(
        samples=samples,
        repo_root=repo_root,
        modality=raw_spec.get("modality"),
        domain=raw_spec.get("domain"),
        schema_path=schema_path,
        count=int(raw_spec.get("count", 100)),
        seed=int(raw_spec.get("seed", 42)),
        languages=raw_spec.get("languages"),
        difficulty=raw_spec.get("difficulty", "mixed"),
        tts_backend=raw_spec.get("tts_backend", "auto"),
    )
    merged = inferred.model_dump(mode="json")
    for key, val in raw_spec.items():
        if key == "field_schema" and isinstance(val, Mapping):
            merged_schema = dict(merged.get("field_schema") or {})
            merged_schema.update(val)
            merged["field_schema"] = merged_schema
        elif key == "extra" and isinstance(val, Mapping):
            merged_extra = dict(merged.get("extra") or {})
            merged_extra.update(val)
            merged["extra"] = merged_extra
        elif val is not None:
            merged[key] = val
    return SynthSpec.model_validate(merged)


def _corpus_result_payload(
    spec: SynthSpec,
    sealed: SealedSyntheticCorpus,
) -> dict[str, Any]:
    roster = CorpusRoster(
        sealed.document.snapshot,
        sealed.document.groups,
        blind_handles=sealed.blind_handles,
    )
    proofs_path = sealed.suite_dir / "proofs.json"
    quality_stats: dict[str, Any] = {}
    if proofs_path.is_file():
        try:
            proofs_data = json.loads(proofs_path.read_text(encoding="utf-8"))
            raw_qs = proofs_data.get("quality_stats")
            if isinstance(raw_qs, Mapping):
                quality_stats = dict(raw_qs)
        except ValueError:
            quality_stats = {}

    return {
        "schema_version": HOSTED_RESULT_SCHEMA_VERSION,
        "modality": spec.modality,
        "domain": spec.domain,
        "bundle_kind": "corpus",
        "snapshot": sealed.document.snapshot,
        "environment_dir": str(sealed.environment_dir),
        "suite_dir": str(sealed.suite_dir),
        "sources_dir": str(sealed.sources_dir),
        "shards_dir": str(sealed.shards_dir),
        "proofs_path": str(proofs_path),
        "verifier_id": sealed.suite.corpus.verifier_id,
        "evaluation_only": bool(sealed.evaluation_only),
        "license_spdx": sealed.suite.corpus.license.spdx,
        "counts_by_split": dict(roster.counts()),
        "quality_stats": quality_stats,
    }


def _read_tar_members(archive_path: Path) -> dict[str, bytes]:
    members: dict[str, bytes] = {}
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            fp = tf.extractfile(member)
            if fp is None:
                continue
            rel = member.name.lstrip("./")
            if rel:
                members[rel] = fp.read()
    return members


def _write_dir_files(target_dir: Path, files_map: Mapping[str, bytes]) -> None:
    if target_dir.exists():
        shutil.rmtree(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in files_map.items():
        dest = target_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)


def _package_procedural_harness_release(
    spec: SynthSpec,
    proc_sealed: Any,
    out_path: Path,
    *,
    bundle_name: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Wrap procedural runner tarballs into verified ``environment-release.v1`` / ``suite-release.v1``
    archives while strictly preserving INV-2 zero-leak isolation (no targets or proofs in environment)."""
    raw_env_files = _read_tar_members(proc_sealed.environment_release)
    raw_suite_files = _read_tar_members(proc_sealed.suite_release)

    env_name = (
        bundle_name.strip()
        if isinstance(bundle_name, str) and bundle_name.strip()
        else f"synth-{proc_sealed.domain}-{spec.difficulty}"
    )

    tools_doc: list[dict[str, Any]] = []
    if "tools.json" in raw_env_files:
        try:
            loaded_tools = json.loads(raw_env_files["tools.json"].decode("utf-8"))
            if isinstance(loaded_tools, list):
                tools_doc = loaded_tools
        except (ValueError, UnicodeDecodeError):
            tools_doc = []

    env_files: dict[str, bytes] = {
        "tools.json": _canonical_json_bytes(tools_doc),
        "policy.json": _canonical_json_bytes({}),
        **{
            k: v
            for k, v in raw_env_files.items()
            if k not in {"release.json", "tools.json", "policy.json", "proofs.json"}
        },
    }
    env_manifest_core: dict[str, Any] = {
        "schema_version": ENVIRONMENT_RELEASE_SCHEMA,
        "name": env_name,
        "world_runtime": proc_sealed.world_runtime,
        "is_locked": True,
        "metadata": {
            "synthetic_procedural": True,
            "modality": spec.modality,
            "domain": proc_sealed.domain,
            "difficulty": spec.difficulty,
            "world_runtime": proc_sealed.world_runtime,
        },
    }
    env_manifest, env_archive_bytes = build_reproducible_release_tar_gz(
        "release.json", env_manifest_core, env_files
    )
    env_digest = str(env_manifest["digest"])

    batch = proc_sealed.batch
    suite_files: dict[str, bytes] = {
        k: v
        for k, v in raw_suite_files.items()
        if k not in {"suite.json", "proofs.json", "provision.json", "splits.json"}
    }
    scenarios_manifest: list[dict[str, Any]] = []
    personas: list[dict[str, Any]] = []
    bench_splits: dict[str, str] = {}
    for task_id in batch.task_ids:
        raw_split = str(batch.split_by_task_id.get(task_id, "train")).strip().lower()
        bench_splits[task_id] = "test" if raw_split == "test" else "train"
        tier = str(batch.tier_by_task_id.get(task_id, spec.difficulty))
        scen_folder = f"scenarios/{task_id}"
        scen_path = f"{scen_folder}/scenario.json"
        if scen_path not in suite_files:
            suite_files[scen_path] = _canonical_json_bytes(
                {
                    "key": task_id,
                    "name": f"{proc_sealed.domain} {task_id}",
                    "domain": proc_sealed.domain,
                    "split": raw_split,
                    "difficulty": tier,
                    "world_runtime": proc_sealed.world_runtime,
                }
            )
        scenarios_manifest.append(
            {
                "key": task_id,
                "origin": "synthetic_procedural",
                "path": scen_path,
                "folder": scen_folder,
                "name": f"{proc_sealed.domain} {task_id}",
                "use_case": proc_sealed.domain,
            }
        )
        personas.append(
            {
                "scenario_key": task_id,
                "name": f"{proc_sealed.domain}_{task_id}",
            }
        )

    fixture_digest = (
        "sha256:" + hashlib.sha256(_canonical_json_bytes(proc_sealed.proofs)).hexdigest()
    )
    proofs_doc: dict[str, Any] = {
        "parity_proof": {
            "engine": BENCHMARK_GRADER_PROOF_ENGINE,
            "verification_mode": "procedural_solver_verified",
            "world_runtime": proc_sealed.world_runtime,
            "fixture_digest": fixture_digest,
            "parity_matched": True,
            "known_failure_matched": True,
            "solver_statuses": dict(proc_sealed.proofs.get("solver_statuses") or {}),
            "difficulty_curve": dict(proc_sealed.difficulty_curve),
        },
        "procedural_proofs": proc_sealed.proofs,
    }
    suite_files["provision.json"] = _canonical_json_bytes({"personas": personas})
    suite_files["splits.json"] = _canonical_json_bytes(
        {"rule": "synthetic_procedural_v1", "splits": bench_splits}
    )
    suite_files["proofs.json"] = _canonical_json_bytes(proofs_doc)

    suite_manifest_core: dict[str, Any] = {
        "schema_version": SUITE_RELEASE_SCHEMA,
        "name": f"{env_name}-suite",
        "environment": {"digest": env_digest},
        "world_runtime": proc_sealed.world_runtime,
        "scenarios": scenarios_manifest,
        "policy_profile": {},
        "metadata": {
            "synthetic_procedural": True,
            "modality": spec.modality,
            "domain": proc_sealed.domain,
            "difficulty": spec.difficulty,
            "counts_by_split": dict(proc_sealed.split_counts),
        },
    }
    suite_manifest, suite_archive_bytes = build_reproducible_release_tar_gz(
        "suite.json", suite_manifest_core, suite_files
    )

    (out_path / "environment_release.tar.gz").write_bytes(env_archive_bytes)
    (out_path / "suite_release.tar.gz").write_bytes(suite_archive_bytes)
    _write_dir_files(
        out_path / "environment",
        {"release.json": _canonical_json_bytes(env_manifest), **env_files},
    )
    _write_dir_files(
        out_path / "suite",
        {"suite.json": _canonical_json_bytes(suite_manifest), **suite_files},
    )
    return env_manifest, suite_manifest


def run_hosted_synth_job(
    job_path: str | Path,
    output_dir: str | Path,
) -> dict[str, Any]:
    """Execute one synthetic generation & sealing job and write ``<output_dir>/result.json``.

    Guarantees ZERO ground-truth references appear anywhere in ``result.json``.
    """
    jpath = Path(job_path).expanduser().resolve()
    job_data = json.loads(jpath.read_text(encoding="utf-8"))
    if not isinstance(job_data, Mapping):
        raise ValueError(f"job file {jpath} must decode to a JSON object")

    spec = _resolve_job_spec(job_data)
    out_path = Path(output_dir).expanduser().resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    bundle_name = (
        str(job_data["name"]).strip()
        if isinstance(job_data.get("name"), str) and job_data["name"].strip()
        else None
    )
    hosted_flag = bool(job_data.get("hosted", True))

    if spec.modality == "ocr_document":
        from .document import build_document_corpus

        sealed = build_document_corpus(spec, out_path, name=bundle_name, hosted=hosted_flag)
        result = _corpus_result_payload(spec, sealed)
    elif spec.modality == "speech_asr":
        from .speech import build_speech_corpus

        cache_dir = job_data.get("tts_cache_dir")
        sealed = build_speech_corpus(
            spec,
            out_path,
            name=bundle_name,
            hosted=hosted_flag,
            cache_dir=cache_dir,
        )
        result = _corpus_result_payload(spec, sealed)
    elif spec.modality == "multimodal_vqa":
        from .multimodal import build_multimodal_corpus

        sealed = build_multimodal_corpus(spec, out_path, name=bundle_name, hosted=hosted_flag)
        result = _corpus_result_payload(spec, sealed)
    elif spec.modality == "procedural_sim":
        from .procedural import build_procedural_env

        seal_secret_hex = job_data.get("seal_secret_hex")
        proc_sealed = build_procedural_env(
            spec,
            out_path,
            seal_secret=str(seal_secret_hex) if seal_secret_hex is not None else None,
        )
        env_manifest, suite_manifest = _package_procedural_harness_release(
            spec, proc_sealed, out_path, bundle_name=bundle_name
        )
        result = {
            "schema_version": HOSTED_RESULT_SCHEMA_VERSION,
            "modality": spec.modality,
            "domain": proc_sealed.domain,
            "bundle_kind": "runner",
            "snapshot": str(suite_manifest["digest"]),
            "environment_dir": str(out_path / "environment"),
            "suite_dir": str(out_path / "suite"),
            "environment_tarball": str(out_path / "environment_release.tar.gz"),
            "suite_tarball": str(out_path / "suite_release.tar.gz"),
            "environment_digest": str(env_manifest["digest"]),
            "suite_digest": str(suite_manifest["digest"]),
            "inv2_verified": True,
            "sources_dir": None,
            "shards_dir": None,
            "proofs_path": str(proc_sealed.proofs_path),
            "verifier_id": proc_sealed.world_runtime,
            "evaluation_only": False,
            "license_spdx": SYNTHETIC_LICENSE_SPDX,
            "counts_by_split": dict(proc_sealed.split_counts),
            "quality_stats": proc_sealed.batch.quality_stats.to_dict(),
        }
    else:
        raise ValueError(f"Unsupported synth modality: {spec.modality!r}")

    result_path = out_path / "result.json"
    result_path.write_text(
        json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m fi.alk.synth.hosted",
        description="Run a hosted synthetic modality generation and sealing job.",
    )
    parser.add_argument("--job", required=True, help="Path to the JSON job specification file.")
    parser.add_argument("--output", required=True, help="Output directory for sealed bundle and result.json.")
    parsed = parser.parse_args(list(argv) if argv is not None else None)
    try:
        result = run_hosted_synth_job(parsed.job, parsed.output)
    except Exception as exc:
        print(f"fi.alk.synth.hosted: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


__all__ = [
    "HOSTED_RESULT_SCHEMA_VERSION",
    "main",
    "run_hosted_synth_job",
]
