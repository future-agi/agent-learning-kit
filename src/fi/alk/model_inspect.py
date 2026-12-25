"""Static model-file inspection and supply-chain safety scanning.

Inspects model weight/checkpoint artifacts (GGUF, Safetensors, ONNX, and
PyTorch/pickle checkpoints) purely statically using Python standard library
parsers — never calls ``pickle.loads()`` or executes model code.

Note: This workflow inspects *model weight/checkpoint files* and is distinct
from ``fi.alk.harness.agent_scan`` (``agent-learn harness``), which discovers
runnable agent source code inside an application repository.
"""

from __future__ import annotations

import hashlib
import io
import json
import pickletools
import struct
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterable, List, Literal, Mapping, Optional, Sequence, Tuple

AGENT_LEARNING_MODEL_INSPECTION_KIND = "agent-learning.model-inspection.v1"

SUPPORTED_MODEL_FORMATS: Tuple[str, ...] = (
    "safetensors",
    "gguf",
    "onnx",
    "pytorch",
)

ModelFormat = Literal["safetensors", "gguf", "onnx", "pytorch"]
RiskLevel = Literal["none", "low", "medium", "high", "critical"]

_RISK_ORDER: Dict[str, int] = {
    "none": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}

_MAX_SAFETENSORS_HEADER_BYTES = 100 * 1024 * 1024  # 100 MiB guard
_MAX_GGUF_STRING_BYTES = 16 * 1024 * 1024
_MAX_GGUF_ARRAY_ITEMS_KEPT = 32
_MAX_PICKLE_BYTES = 64 * 1024 * 1024
_MAX_ONNX_BYTES = 512 * 1024 * 1024
_MAX_ZIP_META_BYTES = 1024 * 1024


def _read_zip_member_bounded(
    zf: "zipfile.ZipFile", info: "zipfile.ZipInfo", limit: int
) -> Optional[bytes]:
    """Read one archive member, or None when it is larger than ``limit``.

    The declared size is checked first and the read itself is capped, so a
    member that misreports its size cannot be inflated into memory.
    """
    if info.file_size > limit:
        return None
    with zf.open(info) as fh:
        data = fh.read(limit + 1)
    return None if len(data) > limit else data


def _read_file_bounded(path: Path, limit: int) -> Optional[bytes]:
    """Read a file, or None when it is larger than ``limit``."""
    if path.stat().st_size > limit:
        return None
    with path.open("rb") as fh:
        data = fh.read(limit + 1)
    return None if len(data) > limit else data

_DANGEROUS_PICKLE_MODULES = frozenset(
    {
        "os",
        "posix",
        "nt",
        "subprocess",
        "runpy",
        "ctypes",
        "socket",
        "http",
        "urllib",
        "requests",
        "httpx",
        "webbrowser",
        "pty",
        "shutil",
        "marshal",
        "dill",
        "cloudpickle",
        "importlib",
    }
)

_DANGEROUS_PICKLE_SYMBOLS = frozenset(
    {
        ("builtins", "eval"),
        ("builtins", "exec"),
        ("builtins", "compile"),
        ("builtins", "__import__"),
        ("builtins", "open"),
        ("builtins", "getattr"),
        ("__builtin__", "eval"),
        ("__builtin__", "exec"),
        ("__builtin__", "compile"),
        ("__builtin__", "__import__"),
        ("__builtin__", "open"),
        ("io", "open"),
        ("codecs", "open"),
        ("operator", "attrgetter"),
        ("operator", "methodcaller"),
        ("pickle", "loads"),
        ("_pickle", "loads"),
        ("types", "FunctionType"),
        ("types", "CodeType"),
        ("yaml", "load"),
        ("yaml", "unsafe_load"),
        ("torch.hub", "load"),
    }
)

_SAFE_PICKLE_PREFIXES = (
    "torch._utils._rebuild_tensor",
    "torch._utils._rebuild_parameter",
    "torch.storage._load_from_bytes",
    "torch.Size",
    "collections.OrderedDict",
    "collections.defaultdict",
    "builtins.slice",
    "builtins.set",
    "builtins.frozenset",
    "builtins.bytearray",
    "builtins.complex",
    "builtins.dict",
    "builtins.list",
    "builtins.tuple",
    "copyreg._reconstructor",
    "copy_reg._reconstructor",
    "numpy.core.multiarray._reconstruct",
    "numpy._core.multiarray._reconstruct",
    "numpy.ndarray",
    "numpy.dtype",
)

_SAFE_TORCH_STORAGE_SUFFIXES = (
    "FloatStorage",
    "DoubleStorage",
    "HalfStorage",
    "BFloat16Storage",
    "ByteStorage",
    "CharStorage",
    "ShortStorage",
    "IntStorage",
    "LongStorage",
    "BoolStorage",
    "QUInt8Storage",
    "QInt8Storage",
    "QInt32Storage",
    "TypedStorage",
    "UntypedStorage",
)

_GGML_TYPES: Dict[int, str] = {
    0: "F32",
    1: "F16",
    2: "Q4_0",
    3: "Q4_1",
    6: "Q5_0",
    7: "Q5_1",
    8: "Q8_0",
    9: "Q8_1",
    10: "Q2_K",
    11: "Q3_K",
    12: "Q4_K",
    13: "Q5_K",
    14: "Q6_K",
    15: "Q8_K",
    16: "IQ2_XXS",
    17: "IQ2_XS",
    18: "IQ3_XXS",
    19: "IQ1_S",
    20: "IQ4_NL",
    21: "IQ3_S",
    22: "IQ2_S",
    23: "IQ4_XS",
    24: "I8",
    25: "I16",
    26: "I32",
    27: "I64",
    28: "F64",
    29: "IQ1_M",
    30: "BF16",
}

_GGUF_FILE_TYPES: Dict[int, str] = {
    0: "ALL_F32",
    1: "MOSTLY_F16",
    2: "MOSTLY_Q4_0",
    3: "MOSTLY_Q4_1",
    7: "MOSTLY_Q8_0",
    8: "MOSTLY_Q5_0",
    9: "MOSTLY_Q5_1",
    10: "MOSTLY_Q2_K",
    11: "MOSTLY_Q3_K_S",
    12: "MOSTLY_Q3_K_M",
    13: "MOSTLY_Q3_K_L",
    14: "MOSTLY_Q4_K_S",
    15: "MOSTLY_Q4_K_M",
    16: "MOSTLY_Q5_K_S",
    17: "MOSTLY_Q5_K_M",
    18: "MOSTLY_Q6_K",
    19: "MOSTLY_IQ2_XXS",
    20: "MOSTLY_IQ2_XS",
    32: "MOSTLY_BF16",
}

_ONNX_DTYPES: Dict[int, Tuple[str, int]] = {
    1: ("FLOAT", 4),
    2: ("UINT8", 1),
    3: ("INT8", 1),
    4: ("UINT16", 2),
    5: ("INT16", 2),
    6: ("INT32", 4),
    7: ("INT64", 8),
    8: ("STRING", 0),
    9: ("BOOL", 1),
    10: ("FLOAT16", 2),
    11: ("DOUBLE", 8),
    12: ("UINT32", 4),
    13: ("UINT64", 8),
    14: ("COMPLEX64", 8),
    15: ("COMPLEX128", 16),
    16: ("BFLOAT16", 2),
    17: ("FLOAT8E4M3FN", 1),
    18: ("FLOAT8E4M3FNUZ", 1),
    19: ("FLOAT8E5M2", 1),
    20: ("FLOAT8E5M2FNUZ", 1),
}

_STANDARD_ONNX_DOMAINS = frozenset(
    {"", "ai.onnx", "ai.onnx.ml", "ai.onnx.preview.training"}
)


@dataclass(frozen=True)
class TensorInfo:
    """Metadata for a single tensor inside a model artifact."""

    name: str
    dtype: str
    shape: Tuple[int, ...]
    numel: int
    byte_size: Optional[int] = None
    offset: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "dtype": self.dtype,
            "shape": list(self.shape),
            "numel": self.numel,
            "byte_size": self.byte_size,
            "offset": self.offset,
        }


@dataclass(frozen=True)
class SafetyFinding:
    """Supply-chain or structural integrity finding on a model file."""

    code: str
    severity: RiskLevel
    message: str
    location: Optional[str] = None
    detail: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "location": self.location,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ModelInspectionReport:
    """Structured inspection result for a model weight or checkpoint file."""

    path: str
    filename: str
    file_size_bytes: int
    sha256: str
    format: str
    format_version: Optional[str]
    architecture: Optional[str]
    quantization: Optional[str]
    metadata: Dict[str, Any]
    tensors: Tuple[TensorInfo, ...]
    total_tensors: int
    total_parameters: int
    total_tensor_bytes: Optional[int]
    dtypes: Dict[str, int]
    tensors_truncated: bool
    safety_findings: Tuple[SafetyFinding, ...]
    unsafe_globals: Tuple[str, ...]
    pickle_opcodes_scanned: int = 0
    risk_level: RiskLevel = "none"
    safe: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": "1.0",
            "kind": AGENT_LEARNING_MODEL_INSPECTION_KIND,
            "path": self.path,
            "filename": self.filename,
            "file_size_bytes": self.file_size_bytes,
            "sha256": self.sha256,
            "format": self.format,
            "format_version": self.format_version,
            "architecture": self.architecture,
            "quantization": self.quantization,
            "metadata": dict(self.metadata),
            "tensors": [t.to_dict() for t in self.tensors],
            "tensor_summary": {
                "total_tensors": self.total_tensors,
                "returned_tensors": len(self.tensors),
                "tensors_truncated": self.tensors_truncated,
                "total_parameters": self.total_parameters,
                "total_tensor_bytes": self.total_tensor_bytes,
                "dtypes": dict(self.dtypes),
            },
            "safety": {
                "safe": self.safe,
                "risk_level": self.risk_level,
                "findings": [f.to_dict() for f in self.safety_findings],
                "unsafe_globals": list(self.unsafe_globals),
                "pickle_opcodes_scanned": self.pickle_opcodes_scanned,
            },
            "scope_note": (
                "Static structural and supply-chain inspection of a model artifact "
                "(no weights or pickle opcodes executed). Distinct from agent source "
                "discovery in 'agent-learn harness'."
            ),
        }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def _max_risk(findings: Sequence[SafetyFinding]) -> RiskLevel:
    best: RiskLevel = "none"
    for f in findings:
        if _RISK_ORDER[f.severity] > _RISK_ORDER[best]:
            best = f.severity
    return best


def _prod(shape: Sequence[int]) -> int:
    if not shape:
        return 1
    out = 1
    for dim in shape:
        out *= max(0, int(dim))
    return out


def _infer_arch_from_tensor_names(names: Iterable[str]) -> Optional[str]:
    joined = " ".join(list(names)[:120])
    if "model.layers." in joined or "blk." in joined:
        return "transformer_decoder"
    if "transformer.h." in joined:
        return "gpt_transformer"
    if "encoder.layer." in joined and "decoder." in joined:
        return "encoder_decoder_transformer"
    if "encoder.layer." in joined:
        return "transformer_encoder"
    return None


def _infer_quant_from_dtypes(dtypes: Mapping[str, int], tensor_names: Iterable[str]) -> Optional[str]:
    names_set = {n.lower() for n in tensor_names}
    if any(n.endswith((".qweight", ".qzeros")) for n in names_set):
        return "group_quantized (GPTQ/AWQ)"
    quant_keys = [
        k for k in dtypes
        if k.upper().startswith(("Q", "IQ")) or k.upper() in {
            "I4", "I8", "U8", "INT8", "UINT8", "F8_E4M3", "F8_E5M2",
            "FLOAT8E4M3FN", "FLOAT8E5M2",
        }
    ]
    if quant_keys:
        return ", ".join(sorted(quant_keys))
    if dtypes:
        return sorted(dtypes, key=lambda k: (-dtypes[k], k))[0]
    return None


def _detect_model_format(path: Path) -> str:
    suffix = path.suffix.lower()
    with path.open("rb") as fh:
        head = fh.read(16)
    if head.startswith(b"GGUF"):
        return "gguf"
    if suffix == ".safetensors":
        return "safetensors"
    if suffix == ".onnx":
        return "onnx"
    if head.startswith(b"PK\x03\x04"):
        return "pytorch"
    if suffix in {".pt", ".pth", ".bin", ".ckpt", ".pkl", ".pickle"}:
        return "pytorch"
    if head.startswith((b"\x80\x02", b"\x80\x03", b"\x80\x04", b"\x80\x05")):
        return "pytorch"
    if len(head) >= 9:
        try:
            header_len = struct.unpack("<Q", head[:8])[0]
            if 2 <= header_len <= _MAX_SAFETENSORS_HEADER_BYTES and head[8:9] == b"{":
                return "safetensors"
        except struct.error:
            pass
    raise ValueError(
        f"cannot determine model format for {path.name!r}; pass --format explicitly "
        f"({', '.join(SUPPORTED_MODEL_FORMATS)})"
    )


# ---- Safetensors parser ----

def _inspect_safetensors(
    path: Path,
    *,
    file_size: int,
    sha256: str,
    max_tensors: int,
) -> ModelInspectionReport:
    findings: List[SafetyFinding] = []
    tensors: List[TensorInfo] = []
    dtypes: Dict[str, int] = {}
    meta: Dict[str, Any] = {}
    total_params = 0
    total_bytes = 0
    total_tensors = 0

    with path.open("rb") as fh:
        prefix = fh.read(8)
        if len(prefix) < 8:
            findings.append(
                SafetyFinding("truncated_header", "high", "File shorter than 8-byte safetensors header")
            )
            return ModelInspectionReport(
                path=str(path),
                filename=path.name,
                file_size_bytes=file_size,
                sha256=sha256,
                format="safetensors",
                format_version=None,
                architecture=None,
                quantization=None,
                metadata={},
                tensors=(),
                total_tensors=0,
                total_parameters=0,
                total_tensor_bytes=0,
                dtypes={},
                tensors_truncated=False,
                safety_findings=tuple(findings),
                unsafe_globals=(),
                risk_level=_max_risk(findings),
                safe=False,
            )
        header_len = struct.unpack("<Q", prefix)[0]
        if header_len > _MAX_SAFETENSORS_HEADER_BYTES or 8 + header_len > file_size:
            findings.append(
                SafetyFinding(
                    "header_out_of_bounds",
                    "critical",
                    f"Declared safetensors header length {header_len} exceeds safe bounds for file size {file_size}",
                )
            )
            return ModelInspectionReport(
                path=str(path),
                filename=path.name,
                file_size_bytes=file_size,
                sha256=sha256,
                format="safetensors",
                format_version=None,
                architecture=None,
                quantization=None,
                metadata={},
                tensors=(),
                total_tensors=0,
                total_parameters=0,
                total_tensor_bytes=0,
                dtypes={},
                tensors_truncated=False,
                safety_findings=tuple(findings),
                unsafe_globals=(),
                risk_level=_max_risk(findings),
                safe=False,
            )
        header_raw = fh.read(header_len)

    try:
        header = json.loads(header_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        findings.append(
            SafetyFinding("invalid_header_json", "high", f"Malformed safetensors JSON header: {exc}")
        )
        header = {}

    payload_size = file_size - (8 + header_len)
    spans: List[Tuple[int, int, str]] = []

    if isinstance(header, Mapping):
        raw_meta = header.get("__metadata__")
        if isinstance(raw_meta, Mapping):
            meta = {str(k): v for k, v in raw_meta.items()}
        for name, spec in header.items():
            if name == "__metadata__" or not isinstance(spec, Mapping):
                continue
            total_tensors += 1
            dtype = str(spec.get("dtype") or "UNKNOWN")
            shape = tuple(int(d) for d in (spec.get("shape") or ()))
            offsets = spec.get("data_offsets") or [0, 0]
            start = int(offsets[0]) if len(offsets) >= 1 else 0
            end = int(offsets[1]) if len(offsets) >= 2 else start
            byte_len = max(0, end - start)
            if start < 0 or end < start or end > payload_size:
                findings.append(
                    SafetyFinding(
                        "tensor_offset_out_of_bounds",
                        "high",
                        f"Tensor {name!r} data_offsets [{start}, {end}] exceed payload size {payload_size}",
                        location=name,
                    )
                )
            else:
                spans.append((start, end, name))
            numel = _prod(shape)
            total_params += numel
            total_bytes += byte_len
            dtypes[dtype] = dtypes.get(dtype, 0) + 1
            if len(tensors) < max_tensors:
                tensors.append(
                    TensorInfo(
                        name=str(name),
                        dtype=dtype,
                        shape=shape,
                        numel=numel,
                        byte_size=byte_len,
                        offset=start,
                    )
                )

    spans.sort()
    for i in range(1, len(spans)):
        prev_start, prev_end, prev_name = spans[i - 1]
        cur_start, _, cur_name = spans[i]
        if cur_start < prev_end:
            findings.append(
                SafetyFinding(
                    "overlapping_tensor_offsets",
                    "high",
                    f"Tensor {cur_name!r} offset {cur_start} overlaps {prev_name!r} [{prev_start}, {prev_end}]",
                    location=cur_name,
                )
            )
            break

    arch = meta.get("architecture") or _infer_arch_from_tensor_names(
        t.name for t in tensors
    )
    quant = meta.get("quantization") or _infer_quant_from_dtypes(
        dtypes, (t.name for t in tensors)
    )
    risk = _max_risk(findings)
    return ModelInspectionReport(
        path=str(path),
        filename=path.name,
        file_size_bytes=file_size,
        sha256=sha256,
        format="safetensors",
        format_version=str(meta.get("format") or "safetensors"),
        architecture=str(arch) if arch else None,
        quantization=str(quant) if quant else None,
        metadata=meta,
        tensors=tuple(tensors),
        total_tensors=total_tensors,
        total_parameters=total_params,
        total_tensor_bytes=total_bytes,
        dtypes=dtypes,
        tensors_truncated=total_tensors > len(tensors),
        safety_findings=tuple(findings),
        unsafe_globals=(),
        risk_level=risk,
        safe=_RISK_ORDER[risk] < _RISK_ORDER["high"],
    )


# ---- GGUF parser ----

def _read_exact(fh: BinaryIO, n: int) -> bytes:
    buf = fh.read(n)
    if len(buf) < n:
        raise EOFError(f"unexpected EOF reading {n} bytes (got {len(buf)})")
    return buf


def _read_gguf_string(fh: BinaryIO, version: int) -> str:
    slen = struct.unpack("<Q" if version >= 2 else "<I", _read_exact(fh, 8 if version >= 2 else 4))[0]
    if slen > _MAX_GGUF_STRING_BYTES:
        raise ValueError(f"GGUF string length {slen} exceeds safe bound")
    return _read_exact(fh, slen).decode("utf-8", errors="replace")


def _read_gguf_value(fh: BinaryIO, vtype: int, version: int) -> Any:
    if vtype == 0:
        return struct.unpack("<B", _read_exact(fh, 1))[0]
    if vtype == 1:
        return struct.unpack("<b", _read_exact(fh, 1))[0]
    if vtype == 2:
        return struct.unpack("<H", _read_exact(fh, 2))[0]
    if vtype == 3:
        return struct.unpack("<h", _read_exact(fh, 2))[0]
    if vtype == 4:
        return struct.unpack("<I", _read_exact(fh, 4))[0]
    if vtype == 5:
        return struct.unpack("<i", _read_exact(fh, 4))[0]
    if vtype == 6:
        return round(struct.unpack("<f", _read_exact(fh, 4))[0], 6)
    if vtype == 7:
        return bool(struct.unpack("<B", _read_exact(fh, 1))[0])
    if vtype == 8:
        return _read_gguf_string(fh, version)
    if vtype == 9:
        elem_type = struct.unpack("<I", _read_exact(fh, 4))[0]
        count = struct.unpack("<Q" if version >= 2 else "<I", _read_exact(fh, 8 if version >= 2 else 4))[0]
        if count > 2_000_000:
            raise ValueError(f"GGUF array count {count} exceeds safe bound")
        kept: List[Any] = []
        for idx in range(count):
            val = _read_gguf_value(fh, elem_type, version)
            if idx < _MAX_GGUF_ARRAY_ITEMS_KEPT:
                kept.append(val)
        if count > _MAX_GGUF_ARRAY_ITEMS_KEPT:
            return {"_truncated_array": True, "length": count, "sample": kept}
        return kept
    if vtype == 10:
        return struct.unpack("<Q", _read_exact(fh, 8))[0]
    if vtype == 11:
        return struct.unpack("<q", _read_exact(fh, 8))[0]
    if vtype == 12:
        return round(struct.unpack("<d", _read_exact(fh, 8))[0], 8)
    raise ValueError(f"unknown GGUF value type {vtype}")


def _inspect_gguf(
    path: Path,
    *,
    file_size: int,
    sha256: str,
    max_tensors: int,
) -> ModelInspectionReport:
    findings: List[SafetyFinding] = []
    meta: Dict[str, Any] = {}
    tensors: List[TensorInfo] = []
    dtypes: Dict[str, int] = {}
    total_params = 0
    tensor_count = 0
    version_str: Optional[str] = None

    try:
        with path.open("rb") as fh:
            magic = _read_exact(fh, 4)
            if magic != b"GGUF":
                raise ValueError(f"bad GGUF magic {magic!r}")
            version = struct.unpack("<I", _read_exact(fh, 4))[0]
            version_str = f"v{version}"
            if version not in (1, 2, 3):
                findings.append(
                    SafetyFinding("unsupported_gguf_version", "medium", f"Unexpected GGUF version {version}")
                )
            hdr_fmt = "<Q" if version >= 2 else "<I"
            hdr_sz = 8 if version >= 2 else 4
            tensor_count = struct.unpack(hdr_fmt, _read_exact(fh, hdr_sz))[0]
            kv_count = struct.unpack(hdr_fmt, _read_exact(fh, hdr_sz))[0]
            if kv_count > 100_000 or tensor_count > 1_000_000:
                raise ValueError(f"GGUF counts out of safe range (kv={kv_count}, tensors={tensor_count})")
            for _ in range(kv_count):
                key = _read_gguf_string(fh, version)
                vtype = struct.unpack("<I", _read_exact(fh, 4))[0]
                meta[key] = _read_gguf_value(fh, vtype, version)
            for _ in range(tensor_count):
                tname = _read_gguf_string(fh, version)
                n_dims = struct.unpack("<I", _read_exact(fh, 4))[0]
                if n_dims > 16:
                    raise ValueError(f"GGUF tensor {tname!r} n_dims={n_dims} exceeds bound")
                dims = tuple(
                    struct.unpack("<Q" if version >= 2 else "<I", _read_exact(fh, 8 if version >= 2 else 4))[0]
                    for _ in range(n_dims)
                )
                ggml_type = struct.unpack("<I", _read_exact(fh, 4))[0]
                offset = struct.unpack("<Q", _read_exact(fh, 8))[0]
                dtype = _GGML_TYPES.get(ggml_type, f"GGML_{ggml_type}")
                numel = _prod(dims)
                total_params += numel
                dtypes[dtype] = dtypes.get(dtype, 0) + 1
                if len(tensors) < max_tensors:
                    tensors.append(
                        TensorInfo(
                            name=tname,
                            dtype=dtype,
                            shape=dims,
                            numel=numel,
                            offset=offset,
                        )
                    )
    except (EOFError, struct.error, ValueError) as exc:
        findings.append(
            SafetyFinding("malformed_gguf", "high", f"Failed to parse GGUF structure: {exc}")
        )

    chat_tpl = meta.get("tokenizer.chat_template")
    if isinstance(chat_tpl, str) and ("__import__" in chat_tpl or "os.system" in chat_tpl):
        findings.append(
            SafetyFinding(
                "suspicious_chat_template",
                "high",
                "GGUF tokenizer.chat_template contains suspicious code-execution pattern",
                location="tokenizer.chat_template",
            )
        )

    arch = meta.get("general.architecture")
    ft = meta.get("general.file_type")
    quant = _GGUF_FILE_TYPES.get(int(ft)) if isinstance(ft, int) else None
    if quant is None:
        quant = _infer_quant_from_dtypes(dtypes, (t.name for t in tensors))

    risk = _max_risk(findings)
    return ModelInspectionReport(
        path=str(path),
        filename=path.name,
        file_size_bytes=file_size,
        sha256=sha256,
        format="gguf",
        format_version=version_str,
        architecture=str(arch) if arch else None,
        quantization=quant,
        metadata=meta,
        tensors=tuple(tensors),
        total_tensors=tensor_count,
        total_parameters=total_params,
        total_tensor_bytes=None,
        dtypes=dtypes,
        tensors_truncated=tensor_count > len(tensors),
        safety_findings=tuple(findings),
        unsafe_globals=(),
        risk_level=risk,
        safe=_RISK_ORDER[risk] < _RISK_ORDER["high"],
    )


# ---- ONNX minimal wire-format protobuf parser ----

def _read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    result = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("varint overflow")
    raise EOFError("truncated varint")


def _iter_proto_fields(buf: bytes) -> Iterable[Tuple[int, int, Any]]:
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        field_no = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = _read_varint(buf, pos)
            yield field_no, wire_type, val
        elif wire_type == 1:
            if pos + 8 > n:
                raise EOFError("truncated 64-bit wire value")
            yield field_no, wire_type, buf[pos : pos + 8]
            pos += 8
        elif wire_type == 2:
            length, pos = _read_varint(buf, pos)
            if pos + length > n:
                raise EOFError("truncated length-delimited wire field")
            yield field_no, wire_type, buf[pos : pos + length]
            pos += length
        elif wire_type == 5:
            if pos + 4 > n:
                raise EOFError("truncated 32-bit wire value")
            yield field_no, wire_type, buf[pos : pos + 4]
            pos += 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire_type}")


def _parse_onnx_tensor(buf: bytes) -> Tuple[TensorInfo, List[Tuple[str, str]]]:
    dims: List[int] = []
    data_type = 0
    name = ""
    raw_len = 0
    ext_entries: List[Tuple[str, str]] = []
    for fno, wtype, val in _iter_proto_fields(buf):
        if fno == 1:
            if wtype == 0:
                dims.append(int(val))
            elif wtype == 2:
                p = 0
                while p < len(val):
                    d, p = _read_varint(val, p)
                    dims.append(d)
        elif fno == 2 and wtype == 0:
            data_type = int(val)
        elif fno == 8 and wtype == 2:
            name = val.decode("utf-8", errors="replace")
        elif fno == 9 and wtype == 2:
            raw_len = len(val)
        elif fno == 13 and wtype == 2:
            k, v = "", ""
            for kf, kw, kv in _iter_proto_fields(val):
                if kf == 1 and kw == 2:
                    k = kv.decode("utf-8", errors="replace")
                elif kf == 2 and kw == 2:
                    v = kv.decode("utf-8", errors="replace")
            if k or v:
                ext_entries.append((k, v))
    dtype, item_bytes = _ONNX_DTYPES.get(data_type, (f"ONNX_{data_type}", 0))
    numel = _prod(dims)
    byte_size = raw_len if raw_len else (numel * item_bytes if item_bytes else None)
    return TensorInfo(name=name, dtype=dtype, shape=tuple(dims), numel=numel, byte_size=byte_size), ext_entries


def _inspect_onnx(
    path: Path,
    *,
    file_size: int,
    sha256: str,
    max_tensors: int,
) -> ModelInspectionReport:
    findings: List[SafetyFinding] = []
    meta: Dict[str, Any] = {"opset_imports": [], "inputs": [], "outputs": [], "op_types": []}
    tensors: List[TensorInfo] = []
    dtypes: Dict[str, int] = {}
    total_tensors = 0
    total_params = 0
    total_bytes = 0
    ir_version: Optional[str] = None
    op_types: set[str] = set()
    custom_domains: set[str] = set()

    try:
        raw = _read_file_bounded(path, _MAX_ONNX_BYTES)
        if raw is None:
            findings.append(
                SafetyFinding(
                    "oversized_onnx",
                    "high",
                    f"ONNX file exceeds {_MAX_ONNX_BYTES} bytes and was not parsed",
                )
            )
            raw = b""
        for fno, wtype, val in _iter_proto_fields(raw):
            if fno == 1 and wtype == 0:
                ir_version = f"ir_v{val}"
                meta["ir_version"] = int(val)
            elif fno == 2 and wtype == 2:
                dom, ver = "", 0
                for of, ow, ov in _iter_proto_fields(val):
                    if of == 1 and ow == 2:
                        dom = ov.decode("utf-8", errors="replace")
                    elif of == 2 and ow == 0:
                        ver = int(ov)
                meta["opset_imports"].append({"domain": dom or "ai.onnx", "version": ver})
                if dom and dom not in _STANDARD_ONNX_DOMAINS:
                    custom_domains.add(dom)
            elif fno == 3 and wtype == 2:
                meta["producer_name"] = val.decode("utf-8", errors="replace")
            elif fno == 4 and wtype == 2:
                meta["producer_version"] = val.decode("utf-8", errors="replace")
            elif fno == 5 and wtype == 2:
                meta["domain"] = val.decode("utf-8", errors="replace")
            elif fno == 6 and wtype == 0:
                meta["model_version"] = int(val)
            elif fno == 8 and wtype == 2:
                for gf, gw, gv in _iter_proto_fields(val):
                    if gf == 2 and gw == 2:
                        meta["graph_name"] = gv.decode("utf-8", errors="replace")
                    elif gf == 1 and gw == 2:
                        op_type, node_dom = "", ""
                        for nf, nw, nv in _iter_proto_fields(gv):
                            if nf == 4 and nw == 2:
                                op_type = nv.decode("utf-8", errors="replace")
                            elif nf == 5 and nw == 2:
                                node_dom = nv.decode("utf-8", errors="replace")
                        if op_type:
                            op_types.add(op_type)
                        if node_dom and node_dom not in _STANDARD_ONNX_DOMAINS:
                            custom_domains.add(node_dom)
                    elif gf == 5 and gw == 2:
                        tinfo, ext_entries = _parse_onnx_tensor(gv)
                        total_tensors += 1
                        total_params += tinfo.numel
                        if tinfo.byte_size is not None:
                            total_bytes += tinfo.byte_size
                        dtypes[tinfo.dtype] = dtypes.get(tinfo.dtype, 0) + 1
                        if len(tensors) < max_tensors:
                            tensors.append(tinfo)
                        for k, v in ext_entries:
                            if k == "location":
                                norm = v.replace("\\", "/")
                                if norm.startswith("/") or ".." in norm.split("/"):
                                    findings.append(
                                        SafetyFinding(
                                            "external_data_path_traversal",
                                            "high",
                                            f"ONNX initializer {tinfo.name!r} references unsafe external_data location {v!r}",
                                            location=tinfo.name,
                                            detail=v,
                                        )
                                    )
                    elif gf in (11, 12) and gw == 2:
                        io_name = ""
                        for vf, vw, vv in _iter_proto_fields(gv):
                            if vf == 1 and vw == 2:
                                io_name = vv.decode("utf-8", errors="replace")
                        if io_name:
                            key = "inputs" if gf == 11 else "outputs"
                            meta[key].append(io_name)
            elif fno == 14 and wtype == 2:
                mk, mv = "", ""
                for mf, mw, mv_raw in _iter_proto_fields(val):
                    if mf == 1 and mw == 2:
                        mk = mv_raw.decode("utf-8", errors="replace")
                    elif mf == 2 and mw == 2:
                        mv = mv_raw.decode("utf-8", errors="replace")
                if mk:
                    meta.setdefault("metadata_props", {})[mk] = mv
    except (EOFError, ValueError, OSError) as exc:
        findings.append(
            SafetyFinding("malformed_onnx", "high", f"Failed to parse ONNX protobuf: {exc}")
        )

    meta["op_types"] = sorted(op_types)
    for dom in sorted(custom_domains):
        findings.append(
            SafetyFinding(
                "custom_op_domain",
                "medium",
                f"ONNX graph references custom operator domain {dom!r}",
                location=dom,
            )
        )

    quant_ops = {"QuantizeLinear", "DequantizeLinear", "QLinearConv", "QLinearMatMul", "MatMulInteger"}
    if op_types & quant_ops:
        quant = f"onnx_quantized ({', '.join(sorted(op_types & quant_ops))})"
    else:
        quant = _infer_quant_from_dtypes(dtypes, (t.name for t in tensors))

    arch = (meta.get("metadata_props") or {}).get("architecture") or meta.get("graph_name")
    risk = _max_risk(findings)
    return ModelInspectionReport(
        path=str(path),
        filename=path.name,
        file_size_bytes=file_size,
        sha256=sha256,
        format="onnx",
        format_version=ir_version,
        architecture=str(arch) if arch else None,
        quantization=quant,
        metadata=meta,
        tensors=tuple(tensors),
        total_tensors=total_tensors,
        total_parameters=total_params,
        total_tensor_bytes=total_bytes,
        dtypes=dtypes,
        tensors_truncated=total_tensors > len(tensors),
        safety_findings=tuple(findings),
        unsafe_globals=(),
        risk_level=risk,
        safe=_RISK_ORDER[risk] < _RISK_ORDER["high"],
    )


# ---- PyTorch / Pickle static scanner (NEVER executes pickle.loads!) ----

def _classify_pickle_global(module: str, symbol: str) -> Tuple[str, str]:
    full = f"{module}.{symbol}"
    top_mod = module.split(".", 1)[0]
    if (module, symbol) in _DANGEROUS_PICKLE_SYMBOLS or top_mod in _DANGEROUS_PICKLE_MODULES:
        return "critical", full
    if any(full.startswith(pref) for pref in _SAFE_PICKLE_PREFIXES):
        return "safe", full
    if module == "torch" and any(symbol.endswith(sfx) for sfx in _SAFE_TORCH_STORAGE_SUFFIXES):
        return "safe", full
    if module.startswith("torch.storage") or module.startswith("torch.nn."):
        return "safe", full
    return "medium", full


def _scan_pickle_stream(
    raw_pickle: bytes,
    *,
    location: str,
    max_tensors: int,
) -> Tuple[List[SafetyFinding], List[str], List[TensorInfo], int, Dict[str, int]]:
    """Statically scan pickle opcodes via ``pickletools.genops`` without unpickling."""
    findings: List[SafetyFinding] = []
    unsafe_globals: List[str] = []
    seen_globals: set[str] = set()
    tensors: List[TensorInfo] = []
    dtypes: Dict[str, int] = {}
    op_count = 0

    stack: List[Any] = []
    memo: Dict[int, Any] = {}
    mark = object()

    try:
        for opcode, arg, _pos in pickletools.genops(io.BytesIO(raw_pickle)):
            op_count += 1
            name = opcode.name
            if name in ("MARK",):
                stack.append(mark)
            elif name in (
                "INT", "BININT", "BININT1", "BININT2", "LONG", "LONG1", "LONG4",
                "FLOAT", "BINFLOAT", "STRING", "BINSTRING", "SHORT_BINSTRING",
                "UNICODE", "BINUNICODE", "SHORT_BINUNICODE", "BINUNICODE8",
                "BYTES", "BINBYTES", "SHORT_BINBYTES", "BINBYTES8",
                "NONE", "NEWTRUE", "NEWFALSE",
            ):
                stack.append(arg)
            elif name == "EMPTY_TUPLE":
                stack.append(())
            elif name == "EMPTY_LIST":
                stack.append([])
            elif name == "EMPTY_DICT":
                stack.append({})
            elif name == "TUPLE1" and stack:
                stack[-1:] = [(stack[-1],)]
            elif name == "TUPLE2" and len(stack) >= 2:
                stack[-2:] = [(stack[-2], stack[-1])]
            elif name == "TUPLE3" and len(stack) >= 3:
                stack[-3:] = [(stack[-3], stack[-2], stack[-1])]
            elif name == "TUPLE":
                items: List[Any] = []
                while stack:
                    top = stack.pop()
                    if top is mark:
                        break
                    items.append(top)
                items.reverse()
                stack.append(tuple(items))
            elif name in ("PUT", "BINPUT", "LONG_BINPUT") and stack:
                try:
                    memo[int(arg)] = stack[-1]
                except (TypeError, ValueError):
                    pass
            elif name == "MEMOIZE" and stack:
                memo[len(memo)] = stack[-1]
            elif name in ("GET", "BINGET", "LONG_BINGET"):
                try:
                    stack.append(memo.get(int(arg), f"<memo:{arg}>"))
                except (TypeError, ValueError):
                    stack.append(None)
            elif name in ("GLOBAL", "INST"):
                if isinstance(arg, str) and " " in arg:
                    mod, sym = arg.split(" ", 1)
                elif isinstance(arg, str) and "\n" in arg:
                    mod, sym = arg.split("\n", 1)
                else:
                    mod, sym = str(arg), ""
                sev, full = _classify_pickle_global(mod, sym)
                if full not in seen_globals:
                    seen_globals.add(full)
                    if sev == "critical":
                        unsafe_globals.append(full)
                        findings.append(
                            SafetyFinding(
                                "unsafe_pickle_global",
                                "critical",
                                f"Dangerous pickle global reference {full!r} can execute arbitrary code",
                                location=location,
                                detail=full,
                            )
                        )
                    elif sev == "medium":
                        unsafe_globals.append(full)
                        findings.append(
                            SafetyFinding(
                                "unverified_pickle_global",
                                "medium",
                                f"Non-allowlisted pickle global {full!r}",
                                location=location,
                                detail=full,
                            )
                        )
                if name == "INST":
                    while stack:
                        if stack.pop() is mark:
                            break
                stack.append(f"<global:{full}>")
            elif name == "STACK_GLOBAL":
                sym = str(stack.pop()) if stack else ""
                mod = str(stack.pop()) if stack else ""
                sev, full = _classify_pickle_global(mod, sym)
                if full not in seen_globals:
                    seen_globals.add(full)
                    if sev == "critical":
                        unsafe_globals.append(full)
                        findings.append(
                            SafetyFinding(
                                "unsafe_pickle_global",
                                "critical",
                                f"Dangerous pickle STACK_GLOBAL reference {full!r} can execute arbitrary code",
                                location=location,
                                detail=full,
                            )
                        )
                    elif sev == "medium":
                        unsafe_globals.append(full)
                        findings.append(
                            SafetyFinding(
                                "unverified_pickle_global",
                                "medium",
                                f"Non-allowlisted pickle STACK_GLOBAL {full!r}",
                                location=location,
                                detail=full,
                            )
                        )
                stack.append(f"<global:{full}>")
            elif name == "BINPERSID" and stack:
                pid = stack.pop()
                stack.append(("<persid>", pid))
            elif name == "REDUCE" and len(stack) >= 2:
                args_val = stack.pop()
                fn_val = stack.pop()
                if (
                    isinstance(fn_val, str)
                    and fn_val.startswith("<global:torch._utils._rebuild_tensor")
                    and isinstance(args_val, tuple)
                    and len(args_val) >= 3
                ):
                    storage = args_val[0]
                    raw_shape = args_val[2] if isinstance(args_val[2], tuple) else ()
                    shape = tuple(int(d) for d in raw_shape if isinstance(d, int))
                    dtype = "TORCH_TENSOR"
                    if isinstance(storage, tuple) and len(storage) == 2 and isinstance(storage[1], tuple):
                        pers = storage[1]
                        if len(pers) >= 2 and isinstance(pers[1], str):
                            dtype = pers[1].split("<global:", 1)[-1].rstrip(">").split(".")[-1]
                    dtypes[dtype] = dtypes.get(dtype, 0) + 1
                    tensor_name = f"tensor_{len(tensors)}"
                    if len(tensors) < max_tensors:
                        tensors.append(
                            TensorInfo(
                                name=tensor_name,
                                dtype=dtype,
                                shape=shape,
                                numel=_prod(shape),
                            )
                        )
                stack.append("<reduced>")
            elif name in ("SETITEM", "SETITEMS"):
                if name == "SETITEM" and len(stack) >= 3:
                    val = stack.pop()
                    key = stack.pop()
                    if isinstance(key, str) and tensors and isinstance(val, str) and val == "<reduced>":
                        pass
                elif name == "SETITEMS":
                    items_kv: List[Any] = []
                    while stack:
                        top = stack.pop()
                        if top is mark:
                            break
                        items_kv.append(top)
                    items_kv.reverse()
                    # Associate string keys in OrderedDict/dict with parsed tensors if matching count
                    str_keys = [
                        items_kv[i]
                        for i in range(0, len(items_kv) - 1, 2)
                        if isinstance(items_kv[i], str) and items_kv[i + 1] == "<reduced>"
                    ]
                    if str_keys and len(str_keys) <= len(tensors):
                        offset = len(tensors) - len(str_keys)
                        for idx, tname in enumerate(str_keys):
                            old = tensors[offset + idx]
                            tensors[offset + idx] = TensorInfo(
                                name=tname,
                                dtype=old.dtype,
                                shape=old.shape,
                                numel=old.numel,
                                byte_size=old.byte_size,
                                offset=old.offset,
                            )
            elif name == "POP" and stack:
                stack.pop()
            elif name == "DUP" and stack:
                stack.append(stack[-1])
            elif name == "STOP":
                break
    except Exception as exc:
        findings.append(
            SafetyFinding(
                "malformed_pickle_stream",
                "high",
                f"Failed to scan pickle opcode stream safely: {exc}",
                location=location,
            )
        )

    return findings, unsafe_globals, tensors, op_count, dtypes


def _inspect_pytorch(
    path: Path,
    *,
    file_size: int,
    sha256: str,
    max_tensors: int,
) -> ModelInspectionReport:
    findings: List[SafetyFinding] = []
    unsafe_globals: List[str] = []
    tensors: List[TensorInfo] = []
    dtypes: Dict[str, int] = {}
    meta: Dict[str, Any] = {}
    op_count = 0
    format_version: Optional[str] = None

    if zipfile.is_zipfile(path):
        meta["container"] = "pytorch_zip"
        try:
            with zipfile.ZipFile(path, "r") as zf:
                entries = zf.infolist()
                meta["archive_entries"] = len(entries)
                for info in entries:
                    norm = info.filename.replace("\\", "/")
                    if norm.startswith("/") or ".." in norm.split("/"):
                        findings.append(
                            SafetyFinding(
                                "zip_path_traversal",
                                "critical",
                                f"Archive member {info.filename!r} contains path traversal",
                                location=info.filename,
                            )
                        )
                for info in entries:
                    base = info.filename.rsplit("/", 1)[-1]
                    if base == "version":
                        blob = _read_zip_member_bounded(zf, info, _MAX_ZIP_META_BYTES)
                        if blob is not None:
                            format_version = blob.decode("utf-8", errors="replace").strip()
                    elif base == "byteorder":
                        blob = _read_zip_member_bounded(zf, info, _MAX_ZIP_META_BYTES)
                        if blob is not None:
                            meta["byteorder"] = blob.decode("utf-8", errors="replace").strip()
                    elif base == "config.json":
                        try:
                            blob = _read_zip_member_bounded(zf, info, _MAX_ZIP_META_BYTES)
                            if blob is not None:
                                meta["config"] = json.loads(blob.decode("utf-8"))
                        except Exception:
                            pass
                pkl_members = [i.filename for i in entries if i.filename.endswith(".pkl")]
                if not pkl_members:
                    findings.append(
                        SafetyFinding(
                            "missing_pickle_index",
                            "low",
                            "PyTorch ZIP archive contains no .pkl metadata file",
                        )
                    )
                for member in pkl_members:
                    data = _read_zip_member_bounded(
                        zf, zf.getinfo(member), _MAX_PICKLE_BYTES
                    )
                    if data is None:
                        findings.append(
                            SafetyFinding(
                                "oversized_pickle_member",
                                "high",
                                f"Pickle member {member!r} exceeds {_MAX_PICKLE_BYTES} bytes",
                                location=member,
                            )
                        )
                        continue
                    f_list, ug_list, t_list, ops, dt = _scan_pickle_stream(
                        data, location=member, max_tensors=max_tensors
                    )
                    findings.extend(f_list)
                    unsafe_globals.extend(g for g in ug_list if g not in unsafe_globals)
                    tensors.extend(t_list[: max(0, max_tensors - len(tensors))])
                    op_count += ops
                    for k, v in dt.items():
                        dtypes[k] = dtypes.get(k, 0) + v
        except zipfile.BadZipFile as exc:
            findings.append(
                SafetyFinding("corrupt_zip", "high", f"Corrupt PyTorch ZIP archive: {exc}")
            )
    else:
        meta["container"] = "raw_pickle"
        raw = _read_file_bounded(path, _MAX_PICKLE_BYTES)
        if raw is None:
            findings.append(
                SafetyFinding(
                    "oversized_pickle",
                    "high",
                    f"Raw pickle checkpoint exceeds {_MAX_PICKLE_BYTES} bytes",
                )
            )
        else:
            f_list, ug_list, t_list, ops, dt = _scan_pickle_stream(
                raw, location=path.name, max_tensors=max_tensors
            )
            findings.extend(f_list)
            unsafe_globals.extend(ug_list)
            tensors.extend(t_list)
            op_count += ops
            dtypes.update(dt)

    total_tensors = sum(dtypes.values()) if dtypes else len(tensors)
    total_params = sum(t.numel for t in tensors)
    arch = (meta.get("config") or {}).get("architectures")
    if isinstance(arch, list) and arch:
        arch_str = str(arch[0])
    else:
        arch_str = _infer_arch_from_tensor_names(t.name for t in tensors)
    quant = _infer_quant_from_dtypes(dtypes, (t.name for t in tensors))
    risk = _max_risk(findings)
    return ModelInspectionReport(
        path=str(path),
        filename=path.name,
        file_size_bytes=file_size,
        sha256=sha256,
        format="pytorch",
        format_version=format_version,
        architecture=arch_str,
        quantization=quant,
        metadata=meta,
        tensors=tuple(tensors),
        total_tensors=total_tensors,
        total_parameters=total_params,
        total_tensor_bytes=None,
        dtypes=dtypes,
        tensors_truncated=total_tensors > len(tensors),
        safety_findings=tuple(findings),
        unsafe_globals=tuple(unsafe_globals),
        pickle_opcodes_scanned=op_count,
        risk_level=risk,
        safe=_RISK_ORDER[risk] < _RISK_ORDER["high"],
    )


def inspect_model_file(
    path: str | Path,
    *,
    format: str = "auto",
    max_tensors: int = 200,
) -> ModelInspectionReport:
    """Inspect a single model weight or checkpoint file statically."""
    target = Path(path).expanduser().resolve()
    if not target.is_file():
        raise FileNotFoundError(f"model file not found: {target}")

    fmt = format.strip().lower()
    if fmt == "auto":
        fmt = _detect_model_format(target)
    if fmt not in SUPPORTED_MODEL_FORMATS:
        raise ValueError(
            f"unsupported model format {format!r}; expected one of {SUPPORTED_MODEL_FORMATS}"
        )

    file_size = target.stat().st_size
    sha256 = _sha256_file(target)
    cap = max(0, int(max_tensors))

    if fmt == "safetensors":
        return _inspect_safetensors(target, file_size=file_size, sha256=sha256, max_tensors=cap)
    if fmt == "gguf":
        return _inspect_gguf(target, file_size=file_size, sha256=sha256, max_tensors=cap)
    if fmt == "onnx":
        return _inspect_onnx(target, file_size=file_size, sha256=sha256, max_tensors=cap)
    return _inspect_pytorch(target, file_size=file_size, sha256=sha256, max_tensors=cap)


def inspect_model_path(
    path: str | Path,
    *,
    format: str = "auto",
    max_tensors: int = 200,
) -> Dict[str, Any]:
    """Inspect a model file or a model checkpoint directory and return JSON-serializable report."""
    target = Path(path).expanduser().resolve()
    if not target.exists():
        raise FileNotFoundError(f"model path not found: {target}")
    if target.is_file():
        return inspect_model_file(target, format=format, max_tensors=max_tensors).to_dict()

    model_suffixes = {".safetensors", ".gguf", ".onnx", ".pt", ".pth", ".bin", ".ckpt", ".pkl", ".pickle"}
    files = sorted(
        p for p in target.iterdir() if p.is_file() and p.suffix.lower() in model_suffixes
    )
    if not files:
        raise ValueError(f"no supported model artifact files found in directory: {target}")

    config_meta: Dict[str, Any] = {}
    config_file = target / "config.json"
    if config_file.is_file():
        try:
            config_meta = json.loads(config_file.read_text(encoding="utf-8"))
        except Exception:
            config_meta = {}

    reports = [
        inspect_model_file(f, format=format, max_tensors=max_tensors).to_dict()
        for f in files
    ]
    all_findings = [
        f for rep in reports for f in rep["safety"]["findings"]
    ]
    worst_risk: RiskLevel = "none"
    for rep in reports:
        r = rep["safety"]["risk_level"]
        if _RISK_ORDER[r] > _RISK_ORDER[worst_risk]:
            worst_risk = r

    return {
        "schema_version": "1.0",
        "kind": AGENT_LEARNING_MODEL_INSPECTION_KIND,
        "path": str(target),
        "is_directory": True,
        "file_count": len(reports),
        "architecture": (
            (config_meta.get("architectures") or [None])[0]
            if isinstance(config_meta.get("architectures"), list)
            else config_meta.get("model_type")
        ),
        "config": config_meta,
        "files": reports,
        "safety": {
            "safe": _RISK_ORDER[worst_risk] < _RISK_ORDER["high"],
            "risk_level": worst_risk,
            "findings": all_findings,
        },
        "scope_note": (
            "Static structural and supply-chain inspection of model artifacts "
            "(no weights or pickle opcodes executed). Distinct from agent source "
            "discovery in 'agent-learn harness'."
        ),
    }


__all__ = [
    "AGENT_LEARNING_MODEL_INSPECTION_KIND",
    "ModelFormat",
    "ModelInspectionReport",
    "RiskLevel",
    "SUPPORTED_MODEL_FORMATS",
    "SafetyFinding",
    "TensorInfo",
    "inspect_model_file",
    "inspect_model_path",
]
