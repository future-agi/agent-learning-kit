"""CLI for offline corpus preparation: ``python -m fi.alk.harness.corpora prep|repack|index|seal|verify``."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from .adapters import ADAPTERS, get_adapter
from .index import (
    DEFAULT_REMOTE_MAX_WORKERS,
    count_corpus_document_overlap,
    discover_hf_fleurs_parquet_sources,
    fleurs_remote_row_transform,
    index_corpus,
    index_remote_corpus,
    repack_parquet,
)
from .prep import PREP_ADAPTERS, prepare_fleurs, prepare_nayana
from .manifest import (
    DEFAULT_MAX_ROW_GROUP_BYTES,
    DEFAULT_REMOTE_MAX_ROW_GROUP_BYTES,
    MAX_BLIND_TASKS,
    CorpusDocument,
    CorpusRoster,
    load_corpus_suite,
    seal_corpus_suite,
)
from .releases import select_blind_handles, verify_blind_handles_load
from .verdict import exact_match, verifier_id_of


def _write_minimal_corpus_environment(env_dir: Path, *, name: str, adapter_name: str) -> str:
    """Write minimal ``environment/`` manifest pair (``release.json``, ``tools.json``, ``policy.json``)."""
    adapter = get_adapter(adapter_name)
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
    (env_dir / "tools.json").write_text(json.dumps(tools_payload, indent=2) + "\n", encoding="utf-8")
    (env_dir / "policy.json").write_text(
        json.dumps({"rules": [], "parameters": []}, indent=2) + "\n", encoding="utf-8"
    )
    digest = "sha256:" + hashlib.sha256(
        json.dumps({"name": name, "adapter": adapter_name, "tools": tools_payload}, sort_keys=True).encode("utf-8")
    ).hexdigest()
    release_payload = {
        "schema_version": "futureagi.environment-release.v1",
        "digest": digest,
        "name": name,
        "source": "corpus",
        "adapter": adapter_name,
    }
    (env_dir / "release.json").write_text(
        json.dumps(release_payload, indent=2) + "\n", encoding="utf-8"
    )
    return digest


def _cmd_prep(args: argparse.Namespace) -> int:
    if args.adapter == "fleurs":
        summary = prepare_fleurs(
            args.raw,
            args.out,
            languages=args.languages,
            splits=args.splits,
            row_group_size=args.row_group_size,
        )
    elif args.adapter == "nayana_ocr":
        summary = prepare_nayana(
            args.raw,
            args.out,
            languages=args.languages,
            split_seed=args.seed,
            row_group_size=args.row_group_size,
        )
    else:
        raise ValueError(f"Unsupported prep adapter: {args.adapter!r}")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def _cmd_repack(args: argparse.Namespace) -> int:
    summary = repack_parquet(
        args.root,
        args.out,
        max_row_group_mb=args.max_row_group_mb,
        media_column=args.media_column,
    )
    print(json.dumps({"repacked": summary}, indent=2))
    return 0


def _cmd_index(args: argparse.Namespace) -> int:
    adapter = get_adapter(args.adapter)
    if args.remote_hf:
        if args.adapter != "fleurs":
            raise ValueError(f"--remote-hf is currently supported for adapter 'fleurs', not {args.adapter!r}")
        langs = (
            [p.strip() for item in args.languages for p in item.split(",") if p.strip()]
            if args.languages
            else None
        )
        remote_sources = discover_hf_fleurs_parquet_sources(languages=langs)
        max_rg = (
            int(args.max_row_group_mb * 1024 * 1024)
            if args.max_row_group_mb is not None
            else DEFAULT_REMOTE_MAX_ROW_GROUP_BYTES
        )
        report = index_remote_corpus(
            adapter,
            remote_sources,
            args.out,
            max_row_group_bytes=max_rg,
            seed=args.seed,
            max_workers=args.max_workers,
            row_transform=fleurs_remote_row_transform,
            dedupe_row_keys=True,
        )
    else:
        if not args.root:
            raise ValueError("index requires --root <dir> (or --remote-hf for remote HF indexing)")
        max_rg = (
            int(args.max_row_group_mb * 1024 * 1024)
            if args.max_row_group_mb is not None
            else DEFAULT_MAX_ROW_GROUP_BYTES
        )
        report = index_corpus(
            adapter,
            args.root,
            args.out,
            max_row_group_bytes=max_rg,
            seed=args.seed,
        )
    print(
        json.dumps(
            {
                "adapter": report.document.adapter,
                "snapshot": report.document.snapshot,
                "total_tasks": report.total_tasks,
                "groups": len(report.document.groups),
                "shards": len(report.document.shards),
                "sources": len(report.document.sources),
                "written_shards": report.written_shards,
                "reused_shards": report.reused_shards,
                "skipped_by_reason": report.skipped_by_reason,
                "media_bytes_read": report.media_bytes_read,
            },
            indent=2,
        )
    )
    return 0


def _cmd_seal(args: argparse.Namespace) -> int:
    index_dir = Path(args.index_dir).resolve()
    doc = CorpusDocument.model_validate(
        json.loads((index_dir / "corpus.json").read_text(encoding="utf-8"))
    )
    adapter = get_adapter(doc.adapter)
    out_dir = Path(args.out).resolve()
    env_digest = _write_minimal_corpus_environment(
        out_dir / "environment", name=args.name, adapter_name=doc.adapter
    )
    source_root = Path(args.root).resolve()
    blind_handles, replaced = select_blind_handles(
        doc,
        index_dir=index_dir,
        source_root=source_root,
        adapter=adapter,
        max_blind=args.max_blind,
    )
    doc_overlap = count_corpus_document_overlap(doc, index_dir)
    blind_load_failures = verify_blind_handles_load(
        doc,
        blind_handles,
        index_dir=index_dir,
        source_root=source_root,
        adapter=adapter,
        verify_render=True,
    )
    if doc_overlap != 0:
        raise ValueError(
            f"corpus_split_leak: indexed shards have {doc_overlap} overlapping document_id(s) across splits"
        )
    if blind_load_failures != 0:
        raise ValueError(
            f"corpus_blind_load_failed: {blind_load_failures} selected blind handle(s) failed load verification"
        )
    proofs = {
        "engine": "corpus_index",
        "snapshot": doc.snapshot,
        "document_overlap": doc_overlap,
        "blind_load_failures": blind_load_failures,
        "blind_replaced_candidates": replaced,
        "blind_count": len(blind_handles),
    }
    sealed = seal_corpus_suite(
        out_dir / "suite",
        name=args.name,
        environment_digest=env_digest,
        corpus_doc=doc,
        license_info=adapter.license(),
        verifier_id=args.verifier_id or verifier_id_of(exact_match),
        blind_handles=blind_handles,
        proofs=proofs,
        attribution_text=adapter.attribution_markdown(),
        hosted=not args.byo,
        evaluation_only=adapter.evaluation_only,
        cost_mode=adapter.cost_mode,
        hide_task_identity=adapter.hide_task_identity,
    )
    print(
        json.dumps(
            {
                "name": sealed.name,
                "digest": sealed.digest,
                "snapshot": sealed.corpus.snapshot,
                "blind_count": sealed.corpus.blind_count,
                "hosted": not args.byo,
            },
            indent=2,
        )
    )
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    suite_dir = Path(args.bundle).resolve()
    if (suite_dir / "suite" / "suite.json").is_file():
        suite_dir = suite_dir / "suite"
    suite, doc, blind = load_corpus_suite(suite_dir, verify_hosted_license=args.hosted)
    roster = CorpusRoster(doc.snapshot, doc.groups, blind_handles=blind)
    print(
        json.dumps(
            {
                "ok": True,
                "name": suite.name,
                "digest": suite.digest,
                "snapshot": doc.snapshot,
                "license": suite.corpus.license.spdx,
                "commercial_use": suite.corpus.license.commercial_use,
                "counts": roster.counts(),
                "blind_count": len(blind),
            },
            indent=2,
        )
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m fi.alk.harness.corpora",
        description="Offline Parquet repack, metadata-only SQLite indexing, sealing, and verification.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_prep = sub.add_parser(
        "prep",
        help="Convert raw FLEURS or Nayana (BYO) Parquet files into ALK adapter-schema Parquet files.",
    )
    p_prep.add_argument("--adapter", required=True, choices=sorted(PREP_ADAPTERS))
    p_prep.add_argument("--raw", required=True)
    p_prep.add_argument("--out", required=True)
    p_prep.add_argument("--languages", nargs="+", default=None)
    p_prep.add_argument("--splits", nargs="+", default=None)
    p_prep.add_argument("--seed", type=int, default=42)
    p_prep.add_argument("--row-group-size", type=int, default=64)
    p_prep.set_defaults(func=_cmd_prep)

    p_repack = sub.add_parser("repack", help="Rewrite Parquet sources into small row groups.")
    p_repack.add_argument("--root", required=True)
    p_repack.add_argument("--out", required=True)
    p_repack.add_argument("--max-row-group-mb", type=float, default=16.0)
    p_repack.add_argument("--media-column", default=None)
    p_repack.set_defaults(func=_cmd_repack)

    p_index = sub.add_parser("index", help="Build metadata-only 20k-task SQLite index shards.")
    p_index.add_argument("--adapter", required=True, choices=sorted(ADAPTERS))
    p_index.add_argument("--root", default=None)
    p_index.add_argument("--out", required=True)
    p_index.add_argument("--remote-hf", action="store_true", default=False)
    p_index.add_argument("--languages", nargs="+", default=None)
    p_index.add_argument("--max-workers", type=int, default=DEFAULT_REMOTE_MAX_WORKERS)
    p_index.add_argument("--seed", type=int, default=None)
    p_index.add_argument(
        "--max-row-group-mb",
        type=float,
        default=None,
    )
    p_index.set_defaults(func=_cmd_index)

    p_seal = sub.add_parser("seal", help="Seal an indexed corpus into environment/ + suite/.")
    p_seal.add_argument("--index-dir", required=True)
    p_seal.add_argument("--root", required=True)
    p_seal.add_argument("--out", required=True)
    p_seal.add_argument("--name", required=True)
    p_seal.add_argument("--byo", action="store_true", help="Seal as customer BYO (allows non-commercial).")
    p_seal.add_argument("--verifier-id", default=None)
    p_seal.add_argument("--max-blind", type=int, default=MAX_BLIND_TASKS)
    p_seal.set_defaults(func=_cmd_seal)

    p_verify = sub.add_parser("verify", help="Verify a sealed corpus bundle.")
    p_verify.add_argument("--bundle", required=True)
    p_verify.add_argument("--hosted", action="store_true", help="Enforce commercial hosted license rules.")
    p_verify.set_defaults(func=_cmd_verify)

    args = parser.parse_args(list(argv) if argv is not None else None)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
