"""Generate a 20-row Parquet dataset for the corpus template."""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
import zlib
from pathlib import Path


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    body = chunk_type + data
    return (
        struct.pack(">I", len(data))
        + body
        + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
    )


def _deterministic_png_bytes(seed_text: str, *, width: int = 96, height: int = 32) -> bytes:
    digest = hashlib.sha256(seed_text.encode("utf-8")).digest()
    stripe = digest[0] % 8 + 4
    rows = bytearray()
    for row_index in range(height):
        rows.append(0)
        for col_index in range(width):
            shaded = ((row_index // stripe) + (col_index // stripe)) % 2 == 0
            red = 240 if shaded else (40 + digest[1] % 60)
            green = 240 if shaded else (40 + digest[2] % 60)
            blue = 240 if shaded else (40 + digest[3] % 60)
            rows.extend((red, green, blue))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def generate_parquet(rows_path: Path, output_dir: Path) -> Path:
    import pyarrow as pa
    import pyarrow.parquet as pq

    records = []
    for raw_line in rows_path.read_text(encoding="utf-8").splitlines():
        if not raw_line.strip():
            continue
        row = json.loads(raw_line)
        records.append(
            {
                "row_key": str(row["row_key"]),
                "id": str(row["id"]),
                "split": str(row["split"]),
                "text": str(row["text"]),
                "image": _deterministic_png_bytes(str(row["row_key"])),
            }
        )

    output_dir.mkdir(parents=True, exist_ok=True)
    parquet_path = output_dir / "math_ocr.parquet"
    table = pa.Table.from_pylist(records)
    pq.write_table(table, parquet_path, row_group_size=10)
    return parquet_path


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate math_ocr.parquet from rows.jsonl for the corpus template."
    )
    parser.add_argument(
        "--rows",
        type=Path,
        default=Path(__file__).resolve().parent / "rows.jsonl",
        help="Path to the input JSONL rows file.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).resolve().parent,
        help="Output directory for math_ocr.parquet.",
    )
    args = parser.parse_args()
    written = generate_parquet(args.rows, args.out)
    print(json.dumps({"parquet": str(written)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
