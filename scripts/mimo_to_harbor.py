#!/usr/bin/env python3
"""Seal-time converter from MiMo JSON/JSONL rows to digest-pinned Harbor task directories (C7-4).

Standalone utility (never imported by ``src/``; imports nothing from ``fineenvs-upstream/tooling/``).
Writes ``task.toml`` with ``[environment].docker_image`` pinned by immutable ``@sha256:<64hex>``
digest and refuses any row whose image reference is tag-only or missing.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

IMAGE_REF_RE = re.compile(
    r"^(?P<repo>(?:[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?(?::[0-9]+)?/)*"
    r"[a-z0-9._-]+(?:/[a-z0-9._-]+)*)@sha256:(?P<digest>[0-9a-f]{64})$"
)
_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def validate_pinned_image(image: str) -> str:
    """Require an immutable ``repo@sha256:<64hex>`` reference; refuse moving tags."""
    cleaned = str(image or "").strip()
    if not IMAGE_REF_RE.match(cleaned):
        raise ValueError(
            f"harbor_image_not_pinned: MiMo row image {cleaned!r} must be pinned "
            "by immutable @sha256:<64hex> digest (tag-only references are refused)"
        )
    return cleaned


def _slug(raw_id: str) -> str:
    cleaned = _SLUG_RE.sub("-", str(raw_id).strip()).strip("-.")
    if not cleaned:
        raise ValueError(f"invalid empty task id: {raw_id!r}")
    return cleaned


def _toml_str(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _extract_prompt(row: Mapping[str, Any]) -> str:
    raw = row.get("prompt")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if isinstance(raw, list) and raw:
        last = raw[-1]
        if isinstance(last, Mapping) and isinstance(last.get("content"), str):
            text = last["content"].strip()
            if text:
                return text
    inst = row.get("instruction")
    if isinstance(inst, str) and inst.strip():
        return inst.strip()
    raise ValueError("MiMo row is missing non-empty 'prompt' or 'instruction'")


def _extract_instance(row: Mapping[str, Any]) -> dict[str, Any]:
    inst = row.get("instance")
    if isinstance(inst, Mapping):
        return dict(inst)
    extra = row.get("extra_info")
    if isinstance(extra, Mapping) and isinstance(extra.get("instance_json"), str):
        parsed = json.loads(extra["instance_json"])
        if isinstance(parsed, Mapping):
            return dict(parsed)
    return {}


def convert_mimo_row(row: Mapping[str, Any], out_root: Path) -> Path:
    """Convert one MiMo JSON row into a Harbor task directory under ``out_root``."""
    inst = _extract_instance(row)
    raw_id = (
        row.get("instance_id")
        or row.get("task_id")
        or row.get("id")
        or inst.get("instance_id")
    )
    if not raw_id:
        raise ValueError("MiMo row must provide 'instance_id', 'task_id', or 'id'")
    task_id = _slug(str(raw_id))
    domain = str(row.get("domain") or inst.get("domain") or "general").strip() or "general"
    prompt = _extract_prompt(row)

    raw_image = row.get("docker_image") or inst.get("docker_image") or ""
    pinned_image = validate_pinned_image(str(raw_image))

    agent_timeout = float(row.get("agent_timeout_sec", 300.0))
    verifier_timeout = float(row.get("verifier_timeout_sec", 120.0))
    workdir = str(row.get("workdir") or inst.get("workdir") or "/workspace")

    tdir = Path(out_root) / task_id
    (tdir / "environment").mkdir(parents=True, exist_ok=True)
    (tdir / "tests").mkdir(parents=True, exist_ok=True)

    toml_lines = [
        'schema_version = "1.4"',
        "",
        "[task]",
        f"name = {_toml_str(f'mimo-v2.6-rl/{task_id}')}",
        f"description = {_toml_str(prompt[:200])}",
        "",
        "[metadata]",
        f"source_dataset = {_toml_str('XiaomiMiMo/MiMo-V2.6-RL-oss')}",
        f"source_id = {_toml_str(str(raw_id))}",
        f"domain = {_toml_str(domain)}",
        "",
        "[agent]",
        f"timeout_sec = {agent_timeout}",
        "",
        "[verifier]",
        f"timeout_sec = {verifier_timeout}",
        'user = "default"',
        "",
        "[environment]",
        f"docker_image = {_toml_str(pinned_image)}",
        f"workdir = {_toml_str(workdir)}",
        "",
    ]
    (tdir / "task.toml").write_text("\n".join(toml_lines), encoding="utf-8")
    (tdir / "instruction.md").write_text(prompt + "\n", encoding="utf-8")

    starter_files = row.get("starter_files")
    if isinstance(starter_files, Mapping):
        for rel_name, content in starter_files.items():
            rel = Path(str(rel_name))
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"unsafe starter file path: {rel_name!r}")
            dest = tdir / "environment" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(str(content), encoding="utf-8")

    test_script = str(
        row.get("test_script")
        or "#!/bin/sh\necho 0.0 > /logs/verifier/reward.txt\n"
    )
    test_path = tdir / "tests" / "test.sh"
    test_path.write_text(test_script, encoding="utf-8")
    test_path.chmod(0o755)
    return tdir


def convert_mimo_file(input_path: Path, out_root: Path) -> list[Path]:
    """Read a JSON object, JSON array, or JSONL file of MiMo rows and emit Harbor task dirs."""
    raw = Path(input_path).read_text(encoding="utf-8").strip()
    if not raw:
        raise ValueError(f"empty MiMo input file: {input_path}")

    rows: list[Mapping[str, Any]]
    if Path(input_path).suffix.lower() == ".jsonl":
        rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
    else:
        parsed = json.loads(raw)
        if isinstance(parsed, Mapping):
            rows = [parsed]
        elif isinstance(parsed, list):
            rows = parsed
        else:
            raise ValueError("MiMo JSON input must be an object or array of row objects")

    return [convert_mimo_row(row, out_root) for row in rows]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Convert digest-pinned MiMo JSON/JSONL rows to Harbor task directories."
    )
    parser.add_argument("--input", required=True, type=Path, help="Input JSON or JSONL file")
    parser.add_argument("--output", required=True, type=Path, help="Output suite root directory")
    args = parser.parse_args(argv)
    emitted = convert_mimo_file(args.input, args.output)
    print(f"wrote {len(emitted)} Harbor task(s) under {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
