"""CLI for ALK Synthetic Modality Engine: ``alk synth detect|infer|preview|build|fetch-models``."""

from __future__ import annotations

import argparse
import json
import sys
import tarfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..harness.corpora.licenses import SYNTHETIC_LICENSE_SPDX
from ..harness.corpora.manifest import CorpusRoster, load_corpus_suite
from .detect import detect_synth_modality
from .infer import infer_synth_spec
from .spec import SynthSpec

PREVIEW_MANIFEST_SCHEMA_VERSION = "futureagi.synth-preview.v1"


def _load_spec_file(path: str | Path) -> SynthSpec:
    raw = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    return SynthSpec.model_validate(raw)


def _cmd_detect(args: argparse.Namespace) -> int:
    result = detect_synth_modality(Path(args.repo))
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True, ensure_ascii=False))
    else:
        print(f"modality:   {result.modality or 'unknown'}")
        print(f"domain:     {result.domain or 'unknown'}")
        print(f"confidence: {result.confidence:.2f}")
        print(f"languages:  {', '.join(result.detected_languages) or '(none)'}")
        print(f"signals:    {', '.join(result.signals) or '(none)'}")
        if result.inferred_field_schema:
            print(
                "schema:     "
                + json.dumps(result.inferred_field_schema, sort_keys=True, ensure_ascii=False)
            )
    return 0


def _cmd_infer(args: argparse.Namespace) -> int:
    languages: list[str] | None = None
    if args.languages:
        languages = [
            part.strip()
            for item in args.languages
            for part in str(item).split(",")
            if part.strip()
        ]
    spec = infer_synth_spec(
        samples=args.samples or (),
        repo_root=args.repo,
        modality=args.modality,
        domain=args.domain,
        schema_path=args.schema,
        count=args.count,
        seed=args.seed,
        languages=languages,
        difficulty=args.difficulty,
        tts_backend=args.tts_backend,
    )
    payload = spec.model_dump(mode="json")
    rendered = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if args.output:
        out_path = Path(args.output).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
        print(json.dumps({"written": str(out_path), "spec_digest": spec.spec_digest}, indent=2))
    else:
        sys.stdout.write(rendered)
    return 0


def _cmd_preview(args: argparse.Namespace) -> int:
    spec = _load_spec_file(args.spec)
    preview_count = max(1, int(args.n))
    out_dir = Path(args.output).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    preview_spec = spec.model_copy(update={"count": preview_count})
    items: list[dict[str, Any]] = []

    if preview_spec.modality == "ocr_document":
        from .document import generate_document_rows

        rows, stats = generate_document_rows(preview_spec)
        for idx, row in enumerate(rows[:preview_count]):
            ext = ".jpg" if "jpeg" in row.media_mime else ".png"
            media_name = f"preview_{idx:03d}{ext}"
            (out_dir / media_name).write_bytes(row.media_bytes)
            items.append(
                {
                    "index": idx,
                    "row_key": row.row_key,
                    "doc_id": row.doc_id,
                    "split": row.split,
                    "family": row.family,
                    "language": row.language,
                    "prompt": row.prompt,
                    "verifier_id": row.verifier_id,
                    "media_file": media_name,
                    "media_mime": row.media_mime,
                    "labels": json.loads(row.labels_json),
                }
            )
        quality_stats = stats.to_dict()
    elif preview_spec.modality == "speech_asr":
        from .speech import generate_speech_rows

        rows, stats = generate_speech_rows(preview_spec)
        for idx, row in enumerate(rows[:preview_count]):
            media_name = f"preview_{idx:03d}.wav"
            (out_dir / media_name).write_bytes(row.media_bytes)
            items.append(
                {
                    "index": idx,
                    "row_key": row.row_key,
                    "doc_id": row.doc_id,
                    "split": row.split,
                    "family": row.family,
                    "language": row.language,
                    "prompt": row.prompt,
                    "verifier_id": row.verifier_id,
                    "media_file": media_name,
                    "media_mime": row.media_mime,
                    "sample_rate": row.sample_rate,
                    "labels": json.loads(row.labels_json),
                }
            )
        quality_stats = stats.to_dict()
    elif preview_spec.modality == "multimodal_vqa":
        from .multimodal import generate_multimodal_rows

        rows, stats = generate_multimodal_rows(preview_spec)
        for idx, row in enumerate(rows[:preview_count]):
            ext = ".jpg" if "jpeg" in row.media_mime else ".png"
            media_name = f"preview_{idx:03d}{ext}"
            (out_dir / media_name).write_bytes(row.media_bytes)
            items.append(
                {
                    "index": idx,
                    "row_key": row.row_key,
                    "doc_id": row.doc_id,
                    "split": row.split,
                    "family": row.family,
                    "language": row.language,
                    "prompt": row.prompt,
                    "verifier_id": row.verifier_id,
                    "media_file": media_name,
                    "media_mime": row.media_mime,
                    "labels": json.loads(row.labels_json),
                }
            )
        quality_stats = stats.to_dict()
    elif preview_spec.modality == "procedural_sim":
        from .procedural import (
            generate_airops_tasks,
            generate_card_tasks,
            generate_portsim_tasks,
            generate_wordle_tasks,
        )

        dom = preview_spec.domain.strip().lower()
        if dom == "portsim":
            batch = generate_portsim_tasks(
                preview_count,
                seed=preview_spec.seed,
                difficulty=preview_spec.difficulty,
                splits=preview_spec.splits,
            )
        elif dom == "airops":
            batch = generate_airops_tasks(
                preview_count,
                seed=preview_spec.seed,
                difficulty=preview_spec.difficulty,
                splits=preview_spec.splits,
            )
        elif dom == "wordle":
            batch = generate_wordle_tasks(
                preview_count,
                seed=preview_spec.seed,
                difficulty=preview_spec.difficulty,
                splits=preview_spec.splits,
            )
        elif dom in ("cards", "card_arithmetic"):
            batch = generate_card_tasks(
                preview_count,
                seed=preview_spec.seed,
                difficulty=preview_spec.difficulty,
                splits=preview_spec.splits,
            )
        else:
            raise ValueError(f"Unsupported procedural_sim domain: {preview_spec.domain!r}")

        for idx, tid in enumerate(batch.task_ids[:preview_count]):
            items.append(
                {
                    "index": idx,
                    "task_id": tid,
                    "split": batch.split_by_task_id.get(tid, "train"),
                    "difficulty": batch.tier_by_task_id.get(tid, preview_spec.difficulty),
                    "domain": batch.domain,
                }
            )
        quality_stats = batch.quality_stats.to_dict()
    else:
        raise ValueError(f"Unsupported synth modality: {preview_spec.modality!r}")

    manifest = {
        "schema_version": PREVIEW_MANIFEST_SCHEMA_VERSION,
        "modality": preview_spec.modality,
        "domain": preview_spec.domain,
        "spec_digest": spec.spec_digest,
        "count": len(items),
        "quality_stats": quality_stats,
        "items": items,
    }
    manifest_path = out_dir / "preview_manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


def _verify_procedural_inv2(env_archive: Path, suite_archive: Path, batch: Any) -> dict[str, Any]:
    """Verify INV-2 separation on a sealed procedural runner archive pair."""
    if not env_archive.is_file():
        raise RuntimeError(f"INV-2 check failed: missing environment archive {env_archive}")
    if not suite_archive.is_file():
        raise RuntimeError(f"INV-2 check failed: missing suite archive {suite_archive}")

    # Collect held-out target tokens (e.g. Wordle solution words / task references) to ensure
    # none leak into environment_release.tar.gz.
    forbidden_tokens: set[str] = set()
    for task in getattr(batch, "tasks", ()):
        if isinstance(task, dict):
            for key in ("target", "solution", "secret_word", "reference_solution"):
                val = task.get(key)
                if isinstance(val, str) and len(val.strip()) >= 5:
                    forbidden_tokens.add(val.strip().lower())
        else:
            for attr in ("target", "solution", "secret_word"):
                val = getattr(task, attr, None)
                if isinstance(val, str) and len(val.strip()) >= 5:
                    forbidden_tokens.add(val.strip().lower())

    checked_members = 0
    with tarfile.open(env_archive, "r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            checked_members += 1
            if "proofs" in member.name.lower() or "answers" in member.name.lower():
                raise RuntimeError(
                    f"INV-2 check failed: held-out artifact {member.name!r} found in {env_archive.name}"
                )
            if forbidden_tokens:
                fp = tf.extractfile(member)
                if fp is None:
                    continue
                content = fp.read().decode("utf-8", errors="ignore").lower()
                for tok in forbidden_tokens:
                    if f'"{tok}"' in content:
                        raise RuntimeError(
                            f"INV-2 check failed: held-out target leaked in {member.name!r}"
                        )

    with tarfile.open(suite_archive, "r:gz") as tf:
        suite_members = sum(1 for m in tf.getmembers() if m.isfile())

    return {
        "inv2_verified": True,
        "environment_members": checked_members,
        "suite_members": suite_members,
    }


def _cmd_build(args: argparse.Namespace) -> int:
    spec = _load_spec_file(args.spec)
    out_dir = Path(args.output).expanduser().resolve()
    verify_hosted_license = bool(args.hosted_license)

    if spec.modality == "ocr_document":
        from .document import build_document_corpus

        sealed = build_document_corpus(spec, out_dir, name=args.name, hosted=True)
        suite, doc, blind = load_corpus_suite(
            sealed.suite_dir, verify_hosted_license=verify_hosted_license
        )
        roster = CorpusRoster(doc.snapshot, doc.groups, blind_handles=blind)
        summary: dict[str, Any] = {
            "ok": True,
            "verified": True,
            "bundle_kind": "corpus",
            "modality": spec.modality,
            "domain": spec.domain,
            "out_dir": str(out_dir),
            "snapshot": doc.snapshot,
            "digest": suite.digest,
            "verifier_id": suite.corpus.verifier_id,
            "license_spdx": suite.corpus.license.spdx,
            "evaluation_only": sealed.evaluation_only,
            "counts_by_split": roster.counts(),
            "blind_count": len(blind),
        }
    elif spec.modality == "speech_asr":
        from .speech import build_speech_corpus

        sealed = build_speech_corpus(spec, out_dir, name=args.name, hosted=True)
        suite, doc, blind = load_corpus_suite(
            sealed.suite_dir, verify_hosted_license=verify_hosted_license
        )
        roster = CorpusRoster(doc.snapshot, doc.groups, blind_handles=blind)
        summary = {
            "ok": True,
            "verified": True,
            "bundle_kind": "corpus",
            "modality": spec.modality,
            "domain": spec.domain,
            "out_dir": str(out_dir),
            "snapshot": doc.snapshot,
            "digest": suite.digest,
            "verifier_id": suite.corpus.verifier_id,
            "license_spdx": suite.corpus.license.spdx,
            "evaluation_only": sealed.evaluation_only,
            "counts_by_split": roster.counts(),
            "blind_count": len(blind),
        }
    elif spec.modality == "multimodal_vqa":
        from .multimodal import build_multimodal_corpus

        sealed = build_multimodal_corpus(spec, out_dir, name=args.name, hosted=True)
        suite, doc, blind = load_corpus_suite(
            sealed.suite_dir, verify_hosted_license=verify_hosted_license
        )
        roster = CorpusRoster(doc.snapshot, doc.groups, blind_handles=blind)
        summary = {
            "ok": True,
            "verified": True,
            "bundle_kind": "corpus",
            "modality": spec.modality,
            "domain": spec.domain,
            "out_dir": str(out_dir),
            "snapshot": doc.snapshot,
            "digest": suite.digest,
            "verifier_id": suite.corpus.verifier_id,
            "license_spdx": suite.corpus.license.spdx,
            "evaluation_only": sealed.evaluation_only,
            "counts_by_split": roster.counts(),
            "blind_count": len(blind),
        }
    elif spec.modality == "procedural_sim":
        from .procedural import build_procedural_env

        proc = build_procedural_env(
            spec,
            out_dir,
            seal_secret=args.seal_secret_hex,
        )
        inv2 = _verify_procedural_inv2(proc.environment_release, proc.suite_release, proc.batch)
        summary = {
            "ok": True,
            "verified": True,
            "bundle_kind": "runner",
            "modality": spec.modality,
            "domain": proc.domain,
            "out_dir": str(out_dir),
            "snapshot": proc.suite_release_digest,
            "environment_release_digest": proc.environment_release_digest,
            "suite_release_digest": proc.suite_release_digest,
            "verifier_id": proc.world_runtime,
            "license_spdx": SYNTHETIC_LICENSE_SPDX,
            "evaluation_only": False,
            "counts_by_split": dict(proc.split_counts),
            **inv2,
        }
    else:
        raise ValueError(f"Unsupported synth modality: {spec.modality!r}")

    print(json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


def _cmd_fetch_models(args: argparse.Namespace) -> int:
    if args.tts != "kokoro":
        raise ValueError(f"Unsupported offline TTS model pack: {args.tts!r} (expected 'kokoro')")
    from .speech.tts_kokoro import fetch_kokoro_models

    paths = fetch_kokoro_models(cache_dir=args.cache_dir)
    payload = {
        "tts": args.tts,
        "assets": {k: str(v) for k, v in sorted(paths.items())},
    }
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="alk synth",
        description="Synthetic modality environment detection, inference, preview, and sealing.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_detect = sub.add_parser(
        "detect",
        help="Statically detect synthetic modality, domain, and field schema from a repo.",
    )
    p_detect.add_argument("--repo", default=".", help="Path to the target agent repository.")
    p_detect.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_detect.set_defaults(func=_cmd_detect)

    p_infer = sub.add_parser(
        "infer",
        help="Infer a sample-isolated SynthSpec JSON from sample files, repo signals, and/or schema.",
    )
    p_infer.add_argument(
        "--samples",
        nargs="+",
        action="extend",
        default=[],
        help="Optional sample image/WAV file paths (used strictly for numeric/categorical style stats).",
    )
    p_infer.add_argument("--repo", default=None, help="Optional repository root to scan for modality/schema.")
    p_infer.add_argument(
        "--modality",
        choices=["ocr_document", "speech_asr", "multimodal_vqa", "procedural_sim"],
        default=None,
    )
    p_infer.add_argument("--domain", default=None)
    p_infer.add_argument("--schema", default=None, help="Optional JSON field schema file.")
    p_infer.add_argument("--count", type=int, default=100)
    p_infer.add_argument("--seed", type=int, default=42)
    p_infer.add_argument("--languages", nargs="+", default=None)
    p_infer.add_argument(
        "--difficulty",
        choices=["easy", "medium", "hard", "mixed"],
        default="mixed",
    )
    p_infer.add_argument(
        "--tts-backend",
        choices=["vertex", "gemini", "cartesia", "openai", "kokoro_onnx", "auto"],
        default="auto",
    )
    p_infer.add_argument("-o", "--output", default=None, help="Write inferred SynthSpec JSON to this file.")
    p_infer.set_defaults(func=_cmd_infer)

    p_preview = sub.add_parser(
        "preview",
        help="Render a small batch of preview images/WAVs and a JSON manifest before sealing.",
    )
    p_preview.add_argument("--spec", required=True, help="Path to SynthSpec JSON file.")
    p_preview.add_argument("-n", type=int, default=4, help="Number of preview items to render.")
    p_preview.add_argument("-o", "--output", required=True, help="Output directory for preview artifacts.")
    p_preview.set_defaults(func=_cmd_preview)

    p_build = sub.add_parser(
        "build",
        help="Generate, seal, and verify a synthetic corpus or procedural runner bundle.",
    )
    p_build.add_argument("--spec", required=True, help="Path to SynthSpec JSON file.")
    p_build.add_argument("-o", "--output", required=True, help="Output directory for sealed bundle.")
    p_build.add_argument(
        "--hosted-license",
        action="store_true",
        help="Enforce commercial hosted license allowlist during verification.",
    )
    p_build.add_argument("--name", default=None, help="Optional bundle name override.")
    p_build.add_argument(
        "--seal-secret-hex",
        default=None,
        help="Optional deterministic hex seal secret (>=16 bytes) for procedural_sim builds.",
    )
    p_build.set_defaults(func=_cmd_build)

    p_fetch = sub.add_parser(
        "fetch-models",
        help="Download optional offline SDK TTS assets (e.g. Kokoro-82M ONNX + misaki lexicons).",
    )
    p_fetch.add_argument(
        "--tts",
        choices=["kokoro"],
        default="kokoro",
        help="Offline TTS model pack to download (default: kokoro).",
    )
    p_fetch.add_argument("--cache-dir", default=None, help="Optional cache directory override.")
    p_fetch.set_defaults(func=_cmd_fetch_models)

    parsed = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return int(parsed.func(parsed))
    except Exception as exc:
        print(f"alk synth: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
