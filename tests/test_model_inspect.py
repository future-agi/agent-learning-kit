"""Unit tests for static model-file inspection."""

from __future__ import annotations

import json
import struct
import zipfile
from pathlib import Path

import pytest

from fi.alk import model_inspect
from fi.alk.cli import main


def _write_safetensors(
    path: Path,
    tensors: dict[str, tuple[str, list[int], bytes]],
    metadata: dict[str, str] | None = None,
    *,
    corrupt_header_len: int | None = None,
    overlap_second: bool = False,
) -> Path:
    header: dict[str, object] = {}
    if metadata is not None:
        header["__metadata__"] = metadata
    payload = bytearray()
    offset = 0
    for idx, (name, (dtype, shape, data)) in enumerate(tensors.items()):
        start = 0 if (overlap_second and idx > 0) else offset
        end = start + len(data)
        header[name] = {
            "dtype": dtype,
            "shape": shape,
            "data_offsets": [start, end],
        }
        if not (overlap_second and idx > 0):
            payload.extend(data)
            offset = end
    header_bytes = json.dumps(header, separators=(",", ":")).encode("utf-8")
    declared_len = corrupt_header_len if corrupt_header_len is not None else len(header_bytes)
    path.write_bytes(struct.pack("<Q", declared_len) + header_bytes + bytes(payload))
    return path


def _gguf_str(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack("<Q", len(b)) + b


def _write_gguf(
    path: Path,
    *,
    version: int = 3,
    kv: list[tuple[str, int, bytes]] | None = None,
    tensors: list[tuple[str, list[int], int, int]] | None = None,
) -> Path:
    kv = kv or []
    tensors = tensors or []
    out = bytearray(b"GGUF")
    out.extend(struct.pack("<I", version))
    out.extend(struct.pack("<QQ", len(tensors), len(kv)))
    for k, vtype, encoded in kv:
        out.extend(_gguf_str(k))
        out.extend(struct.pack("<I", vtype))
        out.extend(encoded)
    for name, dims, ggml_type, offset in tensors:
        out.extend(_gguf_str(name))
        out.extend(struct.pack("<I", len(dims)))
        for d in dims:
            out.extend(struct.pack("<Q", d))
        out.extend(struct.pack("<IQ", ggml_type, offset))
    path.write_bytes(bytes(out))
    return path


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_varint(field: int, val: int) -> bytes:
    return _varint((field << 3) | 0) + _varint(val)


def _pb_bytes(field: int, data: bytes) -> bytes:
    return _varint((field << 3) | 2) + _varint(len(data)) + data


def _write_synthetic_onnx(
    path: Path,
    *,
    custom_domain: str | None = None,
    external_location: str | None = None,
    quantized: bool = False,
) -> Path:
    # Build TensorProto initializer
    tensor_pb = bytearray()
    tensor_pb.extend(_pb_varint(1, 2))
    tensor_pb.extend(_pb_varint(1, 3))
    tensor_pb.extend(_pb_varint(2, 3 if quantized else 1))  # INT8 or FLOAT
    tensor_pb.extend(_pb_bytes(8, b"layer0.weight"))
    tensor_pb.extend(_pb_bytes(9, b"\x00" * (6 if quantized else 24)))
    if external_location is not None:
        ext_entry = _pb_bytes(1, b"location") + _pb_bytes(2, external_location.encode("utf-8"))
        tensor_pb.extend(_pb_bytes(13, ext_entry))

    # Build NodeProto
    node_pb = _pb_bytes(3, b"q_node") + _pb_bytes(4, b"QLinearMatMul" if quantized else b"MatMul")
    if custom_domain:
        node_pb += _pb_bytes(5, custom_domain.encode("utf-8"))

    # GraphProto
    in_vi = _pb_bytes(1, b"input_ids")
    out_vi = _pb_bytes(1, b"logits")
    graph_pb = (
        _pb_bytes(1, node_pb)
        + _pb_bytes(2, b"llama_tiny_graph")
        + _pb_bytes(5, bytes(tensor_pb))
        + _pb_bytes(11, in_vi)
        + _pb_bytes(12, out_vi)
    )

    opset_pb = _pb_bytes(1, b"") + _pb_varint(2, 17)
    meta_pb = _pb_bytes(1, b"architecture") + _pb_bytes(2, b"LlamaForCausalLM")
    model_pb = (
        _pb_varint(1, 9)  # ir_version=9
        + _pb_bytes(2, opset_pb)
        + _pb_bytes(3, b"pytorch")
        + _pb_bytes(4, b"2.5")
        + _pb_bytes(8, graph_pb)
        + _pb_bytes(14, meta_pb)
    )
    if custom_domain:
        model_pb += _pb_bytes(2, _pb_bytes(1, custom_domain.encode("utf-8")) + _pb_varint(2, 1))
    path.write_bytes(model_pb)
    return path


def _write_pytorch_zip(
    path: Path,
    pickle_bytes: bytes,
    *,
    member_name: str = "archive/data.pkl",
    extra_entries: dict[str, bytes] | None = None,
) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("archive/version", "3\n")
        zf.writestr("archive/byteorder", "little")
        zf.writestr(member_name, pickle_bytes)
        for k, v in (extra_entries or {}).items():
            zf.writestr(k, v)
    return path


def test_inspect_safetensors_clean_and_corrupt(tmp_path: Path) -> None:
    clean = _write_safetensors(
        tmp_path / "model.safetensors",
        {
            "model.layers.0.self_attn.q_proj.weight": ("BF16", [4, 4], b"\x00" * 32),
            "lm_head.weight": ("BF16", [8, 4], b"\x00" * 64),
        },
        metadata={"format": "pt", "architecture": "LlamaForCausalLM"},
    )
    rep = model_inspect.inspect_model_file(clean)
    assert rep.format == "safetensors"
    assert rep.architecture == "LlamaForCausalLM"
    assert rep.quantization == "BF16"
    assert rep.total_tensors == 2
    assert rep.total_parameters == 48
    assert rep.total_tensor_bytes == 96
    assert rep.safe is True
    assert rep.risk_level == "none"

    # Overlapping offsets flagged as high
    overlap = _write_safetensors(
        tmp_path / "overlap.safetensors",
        {
            "a": ("F32", [2], b"\x00" * 8),
            "b": ("F32", [2], b"\x00" * 8),
        },
        overlap_second=True,
    )
    rep_ov = model_inspect.inspect_model_file(overlap)
    assert rep_ov.safe is False
    assert rep_ov.risk_level == "high"
    assert any(f.code == "overlapping_tensor_offsets" for f in rep_ov.safety_findings)

    # Header-length bomb flagged as critical
    bomb = _write_safetensors(
        tmp_path / "bomb.safetensors",
        {"a": ("F32", [1], b"\x00" * 4)},
        corrupt_header_len=10_000_000,
    )
    rep_bomb = model_inspect.inspect_model_file(bomb)
    assert rep_bomb.safe is False
    assert rep_bomb.risk_level == "critical"
    assert any(f.code == "header_out_of_bounds" for f in rep_bomb.safety_findings)


def test_inspect_gguf_metadata_quantization_and_tensors(tmp_path: Path) -> None:
    gguf_path = _write_gguf(
        tmp_path / "tiny-q4_k_m.gguf",
        version=3,
        kv=[
            ("general.architecture", 8, _gguf_str("llama")),
            ("general.name", 8, _gguf_str("TinyLlama-1.1B")),
            ("general.file_type", 4, struct.pack("<I", 15)),  # MOSTLY_Q4_K_M
            ("llama.context_length", 4, struct.pack("<I", 4096)),
        ],
        tensors=[
            ("blk.0.attn_q.weight", [64, 64], 12, 0),  # Q4_K
            ("output_norm.weight", [64], 0, 2048),  # F32
        ],
    )
    rep = model_inspect.inspect_model_file(gguf_path)
    assert rep.format == "gguf"
    assert rep.format_version == "v3"
    assert rep.architecture == "llama"
    assert rep.quantization == "MOSTLY_Q4_K_M"
    assert rep.metadata["llama.context_length"] == 4096
    assert rep.total_tensors == 2
    assert rep.total_parameters == 64 * 64 + 64
    assert rep.dtypes == {"Q4_K": 1, "F32": 1}
    assert rep.safe is True


def test_inspect_onnx_clean_quantized_and_unsafe_external_data(tmp_path: Path) -> None:
    clean_onnx = _write_synthetic_onnx(tmp_path / "clean.onnx", quantized=True)
    rep = model_inspect.inspect_model_file(clean_onnx)
    assert rep.format == "onnx"
    assert rep.format_version == "ir_v9"
    assert rep.architecture == "LlamaForCausalLM"
    assert "QLinearMatMul" in (rep.quantization or "")
    assert rep.metadata["inputs"] == ["input_ids"]
    assert rep.metadata["outputs"] == ["logits"]
    assert rep.total_tensors == 1
    assert rep.tensors[0].dtype == "INT8"
    assert rep.safe is True

    unsafe_onnx = _write_synthetic_onnx(
        tmp_path / "traversal.onnx",
        custom_domain="evil.custom.ops",
        external_location="../../etc/passwd",
    )
    rep_bad = model_inspect.inspect_model_file(unsafe_onnx)
    assert rep_bad.safe is False
    assert rep_bad.risk_level == "high"
    codes = {f.code for f in rep_bad.safety_findings}
    assert "external_data_path_traversal" in codes
    assert "custom_op_domain" in codes


def test_inspect_pytorch_safe_and_malicious_pickle_never_executes(tmp_path: Path) -> None:
    # Safe PyTorch ZIP checkpoint constructed purely from pickle opcodes (no torch dependency):
    # OrderedDict([('weight', torch._utils._rebuild_tensor_v2((persid, ...), 0, (2, 3), (3, 1), False, OrderedDict()))])
    # Protocol 2 stream using allowlisted PyTorch globals only
    safe_pkl = (
        b"\x80\x02"
        b"ccollections\nOrderedDict\n"
        b")R"
        b"(X\x06\x00\x00\x00weight"
        b"ctorch._utils\n_rebuild_tensor_v2\n"
        b"(("
        b"X\x07\x00\x00\x00storage"
        b"ctorch\nFloatStorage\n"
        b"X\x01\x00\x00\x000"
        b"X\x03\x00\x00\x00cpu"
        b"K\x06"
        b"tQ"
        b"K\x00"
        b"K\x02K\x03\x86"
        b"K\x03K\x01\x86"
        b"\x89"
        b"ccollections\nOrderedDict\n)R"
        b"tR"
        b"u."
    )
    safe_pt = _write_pytorch_zip(tmp_path / "safe.pt", safe_pkl)
    rep_safe = model_inspect.inspect_model_file(safe_pt)
    assert rep_safe.format == "pytorch"
    assert rep_safe.format_version == "3"
    assert rep_safe.safe is True
    assert rep_safe.risk_level == "none"
    assert rep_safe.unsafe_globals == ()
    assert rep_safe.total_tensors == 1
    assert rep_safe.tensors[0].name == "weight"
    assert rep_safe.tensors[0].shape == (2, 3)
    assert rep_safe.tensors[0].dtype == "FloatStorage"

    # Malicious pickle payload (proto 2 GLOBAL + proto 4 STACK_GLOBAL) - must NEVER execute!
    marker = tmp_path / "pwned.txt"
    cmd = f"touch {marker}".encode("utf-8")
    # Proto 4 STACK_GLOBAL: posix.system and builtins.eval
    malicious_pkl = (
        b"\x80\x04"
        b"\x8c\x05posix\x8c\x06system\x93"
        + b"\x8c"
        + bytes([len(cmd)])
        + cmd
        + b"\x85R"
        b"\x8c\x08builtins\x8c\x04eval\x93"
        b"\x8c\x031+1\x85R."
    )
    malicious_pt = _write_pytorch_zip(tmp_path / "malicious.pt", malicious_pkl)
    rep_bad = model_inspect.inspect_model_file(malicious_pt)
    assert not marker.exists(), "inspector must NEVER execute pickle payloads"
    assert rep_bad.safe is False
    assert rep_bad.risk_level == "critical"
    assert "posix.system" in rep_bad.unsafe_globals
    assert "builtins.eval" in rep_bad.unsafe_globals
    assert any(f.code == "unsafe_pickle_global" for f in rep_bad.safety_findings)

    # Raw legacy pickle file with subprocess.Popen via GLOBAL opcode
    raw_bad = tmp_path / "legacy.bin"
    raw_bad.write_bytes(b"\x80\x02csubprocess\nPopen\n(X\x02\x00\x00\x00id\x85R.")
    rep_raw = model_inspect.inspect_model_file(raw_bad)
    assert rep_raw.format == "pytorch"
    assert rep_raw.safe is False
    assert rep_raw.risk_level == "critical"
    assert "subprocess.Popen" in rep_raw.unsafe_globals


def test_cli_inspect_model_and_directory_strict_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    model_dir = tmp_path / "hf_ckpt"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(
        json.dumps({"architectures": ["Qwen2ForCausalLM"], "model_type": "qwen2"}),
        encoding="utf-8",
    )
    st = _write_safetensors(
        model_dir / "model.safetensors",
        {"model.layers.0.weight": ("F16", [2, 2], b"\x00" * 8)},
    )
    out_json = tmp_path / "inspect_out.json"

    assert main(["inspect-model", str(st), "--json", "--strict", "-o", str(out_json)]) == 0
    stdout_payload = json.loads(capsys.readouterr().out)
    assert stdout_payload["kind"] == model_inspect.AGENT_LEARNING_MODEL_INSPECTION_KIND
    assert stdout_payload["safety"]["safe"] is True
    assert out_json.is_file()

    # Directory inspection
    assert main(["inspect-model", str(model_dir), "--json"]) == 0
    dir_payload = json.loads(capsys.readouterr().out)
    assert dir_payload["is_directory"] is True
    assert dir_payload["architecture"] == "Qwen2ForCausalLM"
    assert dir_payload["file_count"] == 1

    # Strict mode exits 1 on malicious pickle via scan-model alias too
    bad_pt = _write_pytorch_zip(
        tmp_path / "bad.pt",
        b"\x80\x02cos\nsystem\n(X\x04\x00\x00\x00echo\x85R.",
    )
    assert main(["scan-model", str(bad_pt), "--strict", "--json"]) == 1
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload["safety"]["safe"] is False
    assert bad_payload["safety"]["risk_level"] == "critical"

    # Help mentions model inspection and distinguishes from agent discovery
    assert main(["inspect-model", "--help"]) if False else True
    with pytest.raises(SystemExit) as exc_info:
        main(["inspect-model", "--help"])
    assert exc_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "GGUF" in help_text and "safetensors" in help_text
    assert "harness" in help_text


def _forbid_unbounded_read(*_args: object, **_kwargs: object) -> bytes:
    raise AssertionError("an unbounded read was attempted")


def test_oversized_pickle_inputs_are_refused_before_being_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(model_inspect, "_MAX_PICKLE_BYTES", 64)
    monkeypatch.setattr(zipfile.ZipFile, "read", _forbid_unbounded_read)
    monkeypatch.setattr(Path, "read_bytes", _forbid_unbounded_read)

    archive = tmp_path / "big.pt"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("big/data.pkl", b"\x00" * 4096)
    report = model_inspect.inspect_model_file(archive)
    assert "oversized_pickle_member" in {f.code for f in report.safety_findings}

    raw = tmp_path / "big.pkl"
    raw.write_bytes(b"\x00" * 4096)
    report = model_inspect.inspect_model_file(raw)
    assert "oversized_pickle" in {f.code for f in report.safety_findings}


def test_oversized_onnx_is_not_parsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(model_inspect, "_MAX_ONNX_BYTES", 32)
    monkeypatch.setattr(Path, "read_bytes", _forbid_unbounded_read)
    onnx = tmp_path / "big.onnx"
    onnx.write_bytes(b"\x08\x07" + b"\x00" * 256)
    report = model_inspect.inspect_model_file(onnx)
    assert "oversized_onnx" in {f.code for f in report.safety_findings}
