"""Unified CLI for ALK benchmark/corpus sealing and verification.

Invoked as either:
- ``python -m fi.alk.bench.sealers <subcommand> ...``
- ``alk bench seal-all ...`` / ``alk bench verify-seal ...`` / ``alk bench seal-retro ...``
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ...harness.corpora.index import DEFAULT_REMOTE_MAX_WORKERS
from .._errors import BenchError
from ._catalog import (
    DEFAULT_GCS_BUCKET,
    DEFAULT_GCS_PREFIX,
    seal_all_bundles,
    verify_all_bundles,
    verify_sealed_bundle,
)
from .retro_import import seal_retro_snapshot


def _parse_bundles_arg(raw: str | None) -> list[str] | None:
    if raw is None or not raw.strip():
        return None
    return [part.strip() for part in raw.split(",") if part.strip()]


def _parse_languages_arg(items: Sequence[str] | None) -> list[str] | None:
    if not items:
        return None
    out: list[str] = []
    for item in items:
        for part in str(item).split(","):
            cleaned = part.strip()
            if cleaned:
                out.append(cleaned)
    return out or None


def _parse_raw_dirs_arg(items: Sequence[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items or ():
        if "=" not in item:
            raise BenchError(
                f"invalid --raw-dir {item!r}; expected <bundle_name>=<path>"
            )
        k, v = item.split("=", 1)
        k = k.strip()
        v = v.strip()
        if not k or not v:
            raise BenchError(
                f"invalid --raw-dir {item!r}; expected non-empty <bundle_name>=<path>"
            )
        out[k] = v
    return out


def _cmd_seal_one(args: argparse.Namespace) -> int:
    bundle = str(args.bundle).strip()
    raw_dirs: dict[str, str] = {}
    if args.raw_dir:
        raw_dirs[bundle] = str(args.raw_dir).strip()
    languages = _parse_languages_arg(args.languages)
    max_rg_bytes = (
        int(float(args.max_row_group_mb) * 1024 * 1024)
        if args.max_row_group_mb is not None
        else None
    )
    result = seal_all_bundles(
        args.out,
        bundles=[bundle],
        manifest_only=False,
        offline_fixtures=bool(args.offline_fixtures),
        raw_dirs=raw_dirs or None,
        hosted=not bool(args.byo),
        bucket=args.bucket,
        prefix=args.prefix,
        image_manifest=args.image_manifest,
        remote_hf=bool(args.remote_hf),
        languages=languages,
        max_workers=int(args.max_workers),
        max_row_group_bytes=max_rg_bytes,
    )
    summary = {
        "bundle": bundle,
        "bundle_dir": str(Path(result["out_dir"]) / bundle),
        "out_dir": result["out_dir"],
        "sealed_bundles": result["sealed_bundles"],
        "hosted_backed_task_total": result["catalog"]["hosted_backed_task_total"],
        "catalog_manifest_path": result["catalog_manifest_path"],
        "gcs_upload_manifest_path": result["gcs_upload_manifest_path"],
        "gcs_object_count": result["gcs_upload_manifest"]["object_count"],
        "gcs_total_bytes": result["gcs_upload_manifest"]["total_bytes"],
        "one_command": result["gcs_upload_manifest"]["one_command"],
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


def _cmd_seal_all(args: argparse.Namespace) -> int:
    bundles = _parse_bundles_arg(args.bundles)
    raw_dirs = _parse_raw_dirs_arg(args.raw_dir)
    languages = _parse_languages_arg(args.languages)
    max_rg_bytes = (
        int(float(args.max_row_group_mb) * 1024 * 1024)
        if args.max_row_group_mb is not None
        else None
    )
    result = seal_all_bundles(
        args.out,
        bundles=bundles,
        manifest_only=bool(args.manifest_only),
        offline_fixtures=bool(args.offline_fixtures),
        raw_dirs=raw_dirs,
        hosted=not bool(args.byo),
        bucket=args.bucket,
        prefix=args.prefix,
        image_manifest=args.image_manifest,
        remote_hf=bool(args.remote_hf),
        languages=languages,
        max_workers=int(args.max_workers),
        max_row_group_bytes=max_rg_bytes,
    )
    summary = {
        "out_dir": result["out_dir"],
        "sealed_bundles": result["sealed_bundles"],
        "hosted_bundle_count": result["catalog"]["hosted_bundle_count"],
        "byo_only_bundle_count": result["catalog"]["byo_only_bundle_count"],
        "hosted_backed_task_total": result["catalog"]["hosted_backed_task_total"],
        "catalog_manifest_path": result["catalog_manifest_path"],
        "gcs_upload_manifest_path": result["gcs_upload_manifest_path"],
        "gcs_object_count": result["gcs_upload_manifest"]["object_count"],
        "gcs_total_bytes": result["gcs_upload_manifest"]["total_bytes"],
        "one_command": result["gcs_upload_manifest"]["one_command"],
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


def _cmd_verify_seal(args: argparse.Namespace) -> int:
    hosted = not bool(args.byo)
    allow_offline = bool(args.allow_offline_fixtures)
    if args.all:
        dist_path = Path(args.dist or ".").expanduser().resolve()
        report = verify_all_bundles(
            dist_path,
            hosted=hosted,
            write_report=True,
            allow_offline_fixtures=allow_offline,
        )
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["ok"] else 1

    if not args.bundle:
        raise BenchError("verify-seal requires either --bundle <dir> or --all --dist <dir>")

    bundle_path = Path(args.bundle).expanduser().resolve()
    catalog_entry: dict[str, Any] | None = None
    catalog_path: Path | None = None
    if args.catalog:
        catalog_path = Path(args.catalog).expanduser().resolve()
    elif (bundle_path.parent / "catalog_manifest.json").is_file():
        catalog_path = bundle_path.parent / "catalog_manifest.json"

    if catalog_path is not None and catalog_path.is_file():
        payload = json.loads(catalog_path.read_text(encoding="utf-8"))
        for entry in payload.get("bundles") or ():
            if isinstance(entry, dict) and entry.get("name") == bundle_path.name:
                catalog_entry = entry
                break

    res = verify_sealed_bundle(
        bundle_path,
        hosted=hosted,
        catalog_entry=catalog_entry,
        allow_offline_fixtures=allow_offline,
    )
    print(json.dumps(res.to_dict(), indent=2, sort_keys=True))
    return 0 if res.ok else 1


def _cmd_seal_retro(args: argparse.Namespace) -> int:
    result = seal_retro_snapshot(
        args.release,
        args.out,
        strict_counts=not bool(args.allow_subset),
        upstream_revision=args.upstream_revision,
        benchmark_id=args.benchmark_id,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fi.alk.bench.sealers",
        description="Unified ALK RL catalog sealing, manifest generation, and verification CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_one = sub.add_parser(
        "seal",
        help="Seal one named bundle (supports --remote-hf for zero-media-download HF indexing).",
    )
    p_one.add_argument("bundle", help="Bundle name to seal (e.g. fleurs_asr).")
    p_one.add_argument(
        "--out",
        default="dist",
        help="Output dist/ directory (bundle written to <out>/<bundle>; default: dist).",
    )
    p_one.add_argument(
        "--hosted",
        action="store_true",
        default=True,
        help="Enforce commercial hosted license allowlist (default: enabled).",
    )
    p_one.add_argument(
        "--byo",
        action="store_true",
        help="Customer BYO mode (disables --hosted gate; default enforces hosted compliance).",
    )
    p_one.add_argument(
        "--remote-hf",
        action="store_true",
        default=False,
        help="Index directly from remote Hugging Face HTTPS Parquet URLs via HTTP-206 Range requests.",
    )
    p_one.add_argument(
        "--raw-dir",
        default=None,
        help="Local raw data directory or remote HF URI (e.g. hf://google/fleurs).",
    )
    p_one.add_argument(
        "--languages",
        action="append",
        default=None,
        help="Optional comma-separated or repeatable language filter (e.g. kn_in,en_us; default: all).",
    )
    p_one.add_argument(
        "--max-workers",
        type=int,
        default=DEFAULT_REMOTE_MAX_WORKERS,
        help=f"Max concurrent workers for remote Parquet indexing (default: {DEFAULT_REMOTE_MAX_WORKERS}).",
    )
    p_one.add_argument(
        "--max-row-group-mb",
        type=float,
        default=None,
        help="Optional max row group size in MiB for remote Parquet indexing.",
    )
    p_one.add_argument(
        "--offline-fixtures",
        action="store_true",
        help="Allow deterministic offline synthetic fixtures for external-data bundles.",
    )
    p_one.add_argument(
        "--image-manifest",
        default=None,
        help="Path to a certified template release JSON or task-image-map.v1 file.",
    )
    p_one.add_argument(
        "--bucket",
        default=DEFAULT_GCS_BUCKET,
        help=f"Target GCS staging bucket URI for upload manifest (default: {DEFAULT_GCS_BUCKET}).",
    )
    p_one.add_argument(
        "--prefix",
        default=DEFAULT_GCS_PREFIX,
        help=f"Target GCS object prefix (default: {DEFAULT_GCS_PREFIX}).",
    )
    p_one.set_defaults(func=_cmd_seal_one)

    p_seal = sub.add_parser(
        "seal-all",
        help="Seal hosted bundles and emit catalog_manifest.json + gcs_upload_manifest.json.",
    )
    p_seal.add_argument("--out", required=True, help="Output dist/ directory.")
    p_seal.add_argument(
        "--bundles",
        default=None,
        help="Comma-separated list of bundle names to seal (default: all 15 hosted bundles).",
    )
    p_seal.add_argument(
        "--manifest-only",
        action="store_true",
        help="Write catalog_manifest.json and gcs_upload_manifest.json without sealing bundle payloads.",
    )
    p_seal.add_argument(
        "--offline-fixtures",
        action="store_true",
        help="Allow deterministic offline synthetic fixtures for external-data bundles.",
    )
    p_seal.add_argument(
        "--remote-hf",
        action="store_true",
        default=False,
        help="Use remote HF HTTP-206 lazy indexing for supported corpora (e.g. fleurs_asr).",
    )
    p_seal.add_argument(
        "--languages",
        action="append",
        default=None,
        help="Optional comma-separated or repeatable language filter for multilingual corpora.",
    )
    p_seal.add_argument(
        "--max-workers",
        type=int,
        default=DEFAULT_REMOTE_MAX_WORKERS,
        help=f"Max concurrent workers for remote Parquet indexing (default: {DEFAULT_REMOTE_MAX_WORKERS}).",
    )
    p_seal.add_argument(
        "--max-row-group-mb",
        type=float,
        default=None,
        help="Optional max row group size in MiB for remote Parquet indexing.",
    )
    p_seal.add_argument(
        "--raw-dir",
        action="append",
        default=[],
        help="Repeatable <bundle_name>=<path|hf://google/fleurs> mapping for external raw data.",
    )
    p_seal.add_argument(
        "--image-manifest",
        default=None,
        help=(
            "Path to a certified template release JSON or task-image-map.v1 file "
            "(required for image-backed bundles such as openai_math_lean unless --offline-fixtures)."
        ),
    )
    p_seal.add_argument(
        "--bucket",
        default=DEFAULT_GCS_BUCKET,
        help=f"Target GCS staging bucket URI for upload manifest (default: {DEFAULT_GCS_BUCKET}).",
    )
    p_seal.add_argument(
        "--prefix",
        default=DEFAULT_GCS_PREFIX,
        help=f"Target GCS object prefix (default: {DEFAULT_GCS_PREFIX}).",
    )
    p_seal.add_argument(
        "--byo",
        action="store_true",
        help="Customer BYO mode (disables --hosted gate; default enforces hosted compliance).",
    )
    p_seal.set_defaults(func=_cmd_seal_all)

    p_verify = sub.add_parser(
        "verify-seal",
        help="Cryptographically verify a sealed bundle or an entire dist/ directory.",
    )
    p_verify.add_argument("--bundle", default=None, help="Path to one sealed dist/<bundle> directory.")
    p_verify.add_argument("--all", action="store_true", help="Verify all sealed bundles under --dist.")
    p_verify.add_argument("--dist", default=None, help="Path to dist/ directory (for --all).")
    p_verify.add_argument("--catalog", default=None, help="Optional explicit path to catalog_manifest.json.")
    p_verify.add_argument(
        "--hosted",
        action="store_true",
        default=True,
        help="Enforce commercial hosted license allowlist (default: enabled).",
    )
    p_verify.add_argument(
        "--byo",
        action="store_true",
        help="Verify in BYO mode (allows non-commercial CC-BY-NC-4.0).",
    )
    p_verify.add_argument(
        "--allow-offline-fixtures",
        action="store_true",
        default=False,
        help="Allow offline synthetic fixture bundles during --hosted smoke verification ONLY (default: False).",
    )
    p_verify.set_defaults(func=_cmd_verify_seal)

    p_retro = sub.add_parser(
        "seal-retro",
        help="Import and seal a LiteFold/RetroEnv snapshot into an ALK release bundle.",
    )
    p_retro.add_argument("--release", required=True, help="Path to local LiteFold/RetroEnv snapshot dir.")
    p_retro.add_argument("--out", required=True, help="Output directory (e.g. dist/retro_env/).")
    p_retro.add_argument(
        "--allow-subset",
        action="store_true",
        help="Allow synthetic/subset fixtures (disables exact upstream count checks).",
    )
    p_retro.add_argument("--upstream-revision", default=None, help="Optional upstream revision override.")
    p_retro.add_argument("--benchmark-id", default="retro-env", help="Benchmark ID (default: retro-env).")
    p_retro.set_defaults(func=_cmd_seal_retro)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return int(args.func(args))
    except BenchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
