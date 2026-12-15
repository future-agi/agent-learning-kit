"""Offline demo of static model-file inspection and unsafe pickle detection (PAR-AL47)."""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from fi.alk import model_inspect


def run(output_path: str | Path) -> dict[str, Any]:
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        # Clean safetensors fixture
        st_path = tmp / "weights.safetensors"
        header = json.dumps(
            {
                "__metadata__": {"architecture": "LlamaForCausalLM"},
                "model.layers.0.weight": {
                    "dtype": "BF16",
                    "shape": [2, 2],
                    "data_offsets": [0, 8],
                },
            }
        ).encode("utf-8")
        st_path.write_bytes(struct.pack("<Q", len(header)) + header + b"\x00" * 8)
        clean_report = model_inspect.inspect_model_file(st_path).to_dict()

        # Unsafe pickle fixture (never executed)
        pt_path = tmp / "unsafe.pt"
        with zipfile.ZipFile(pt_path, "w") as zf:
            zf.writestr("archive/version", "3\n")
            zf.writestr("archive/data.pkl", b"\x80\x02cos\nsystem\n(X\x02\x00\x00\x00id\x85R.")
        unsafe_report = model_inspect.inspect_model_file(pt_path).to_dict()

    payload = {
        "clean_format": clean_report["format"],
        "clean_safe": clean_report["safety"]["safe"],
        "unsafe_format": unsafe_report["format"],
        "unsafe_safe": unsafe_report["safety"]["safe"],
        "unsafe_risk_level": unsafe_report["safety"]["risk_level"],
        "unsafe_globals": unsafe_report["safety"]["unsafe_globals"],
    }
    out.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return payload


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "artifacts/model-inspection-demo.json"
    print(json.dumps(run(target), indent=2, sort_keys=True))
