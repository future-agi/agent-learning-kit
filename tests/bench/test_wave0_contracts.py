"""Wave 0 contract & invariant tests for the FineEnvs port (Tracks A-D).

Verifies shared contracts introduced with zero behavior regression:
- A1: WorldObservation / world_state envelope, scrubbing, 64 KiB cap, byte-identical legacy verdicts
- A3: Harbor task-bundle pure parser (_harbor_task.py) fail-closed refusals + backwards compat
- C-A1: Media wire codec (image, 16-bit & 32-bit float RIFF WAV, CUA normalization, 6 MB cap),
        TerminalSpec answer-carrying terminal tool, ors_routes discovery endpoints + 10k handle cap
- X-6: Table-driven _rl_ineligible_reason classifier (bench, corpus, standard, CUA fail-closed)
"""

from __future__ import annotations

import base64
import hashlib
import json
import struct
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fi.alk.bench.runner_protocol import (
    RUNNER_KIND_DISCRETE_EVENT_OPS,
    RUNNER_KIND_HARBOR_BUNDLE,
    RUNNER_KIND_RETRO_SYNTHESIS,
    RUNNER_KIND_STATEFUL_GAME,
    WORLD_RUNTIME_DISCRETE_EVENT_OPS,
    WORLD_RUNTIME_HARBOR_BUNDLE,
    WORLD_RUNTIME_RETRO_SYNTHESIS,
    WORLD_RUNTIME_STATEFUL_GAME,
    build_trusted_verdict,
)
from fi.alk.bench.runners._harbor_task import (
    HARBOR_SCHEMA_VERSIONS,
    WITHHELD_DIRS,
    HarborTaskError,
    harbor_to_shell_definition,
    load_harbor_suite,
    load_harbor_task_dir,
)
from fi.alk.bench.runners.container_shell import (
    SHELL_BENCHMARK_CONFIGS,
    _load_harbor_upstream_tasks,
)
from fi.alk.bench.tau_world_sealing import (
    BENCHMARK_WORLD_RUNTIMES,
    RESERVED_BENCHMARK_WORLD_RUNTIMES,
)
from fi.alk.bench.world_observation import (
    MAX_WORLD_STATE_BYTES,
    WORLD_OBSERVATION_SCHEMA,
    WorldObservation,
    bound_world_state,
)
from fi.alk.harness import ors_adapter
from fi.alk.harness.episode_driver import (
    Episode,
    PublicTool,
    TerminalSpec,
)
from fi.alk.harness.ors_adapter import SessionStore, Split, SplitType
from fi.alk.harness.ors_routes import MAX_TASK_LIST_HANDLES, ors_router
from fi.alk.harness.sandbox_server import CorpusGrant, ServeRequest, _ServedReleases
from fi.alk.harness.terminal_verdict import Decision, Status
from fi.alk.harness.world_door import Outcome
from fi.alk.media import (
    AUDIO_DETAIL_KEY,
    MAX_MEDIA_BYTES,
    Media,
    MediaError,
    from_wire,
    parse_wav_mono_float32,
    to_wire,
    validate_wire_blocks,
)


def _make_wav_bytes(*, sample_rate: int = 16000, fmt: int = 1, channels: int = 1, samples: int = 160) -> bytes:
    """Build a minimal valid RIFF WAV (fmt=1 PCM16 or fmt=3 IEEE float32)."""
    bits = 16 if fmt == 1 else 32
    block_align = channels * (bits // 8)
    byte_rate = sample_rate * block_align
    if fmt == 1:
        pcm = np.linspace(-0.5, 0.5, samples * channels, dtype=np.float32)
        data = np.clip(pcm * 32767.0, -32768, 32767).astype("<i2").tobytes()
    else:
        data = np.linspace(-0.5, 0.5, samples * channels, dtype="<f4").tobytes()
    fmt_chunk = struct.pack("<4sIHHIIHH", b"fmt ", 16, fmt, channels, sample_rate, byte_rate, block_align, bits)
    data_chunk = struct.pack("<4sI", b"data", len(data)) + data
    riff_size = 4 + len(fmt_chunk) + len(data_chunk)
    return struct.pack("<4sI4s", b"RIFF", riff_size, b"WAVE") + fmt_chunk + data_chunk


# --- A1: world_observation & build_trusted_verdict -----------------------------------


def test_verdict_without_world_state_is_byte_identical() -> None:
    kwargs = {
        "grader_kind": "terminal_bench_container_tests",
        "benchmark_id": "terminal-bench-2",
        "upstream_revision": "rev1",
        "task_id": "t1",
        "world_runtime": "container_shell_world",
        "verification_mode": "bundled_suite",
        "passed": True,
        "turns_used": 3,
        "max_turns": 25,
        "details": {"score": 1.0},
    }
    v_default = build_trusted_verdict(**kwargs)
    v_explicit_none = build_trusted_verdict(**kwargs, world_state=None)
    assert v_default == v_explicit_none
    assert "world_state" not in v_default
    assert json.dumps(v_default, sort_keys=True) == json.dumps(v_explicit_none, sort_keys=True)


def test_world_state_is_scrubbed_and_bounded() -> None:
    obs = WorldObservation(
        world_runtime=WORLD_RUNTIME_HARBOR_BUNDLE,
        grader_kind="harbor_reward_file",
        episode={
            "f2p": ["test_a"],
            "expected_flag": "should-be-scrubbed",
            "nested": {"verifier_script": "secret", "gold_solution": "secret2"},
        },
        raw_verifier={"verifier": "harbor_reward_file"},
    )
    verdict = build_trusted_verdict(
        grader_kind="harbor_reward_file",
        benchmark_id="smoldataenvs",
        upstream_revision="rev1",
        task_id="t1",
        world_runtime=WORLD_RUNTIME_HARBOR_BUNDLE,
        verification_mode="live_upstream",
        passed=True,
        turns_used=1,
        max_turns=1,
        world_state=obs.to_dict(),
    )
    ws = verdict["world_state"]
    assert ws["schema_version"] == WORLD_OBSERVATION_SCHEMA
    assert ws["episode"]["f2p"] == ["test_a"]
    assert "expected_flag" not in ws["episode"]
    assert "verifier_script" not in ws["episode"]["nested"]
    assert "gold_solution" not in ws["episode"]["nested"]

    # Over 64 KiB cap -> truncated sentinel
    huge = {"schema_version": WORLD_OBSERVATION_SCHEMA, "runtime": "x", "episode": {"blob": "A" * (MAX_WORLD_STATE_BYTES + 1024)}}
    bounded = bound_world_state(huge)
    assert bounded["truncated"] is True
    assert bounded["bytes"] > MAX_WORLD_STATE_BYTES


def test_new_runner_and_runtime_constants_registered() -> None:
    expected_reserved = {
        WORLD_RUNTIME_HARBOR_BUNDLE,
        WORLD_RUNTIME_RETRO_SYNTHESIS,
        WORLD_RUNTIME_DISCRETE_EVENT_OPS,
        WORLD_RUNTIME_STATEFUL_GAME,
    }
    assert expected_reserved == set(RESERVED_BENCHMARK_WORLD_RUNTIMES)
    assert expected_reserved.issubset(BENCHMARK_WORLD_RUNTIMES)
    assert {
        RUNNER_KIND_HARBOR_BUNDLE,
        RUNNER_KIND_RETRO_SYNTHESIS,
        RUNNER_KIND_DISCRETE_EVENT_OPS,
        RUNNER_KIND_STATEFUL_GAME,
    } == {"harbor_bundle", "retro_synthesis", "discrete_event_ops", "stateful_game"}


# --- A3: _harbor_task.py pure parser -------------------------------------------------


def _write_minimal_harbor_task(root: Path, name: str = "task-1", *, version: str = "1.0") -> Path:
    tdir = root / name
    (tdir / "environment").mkdir(parents=True)
    (tdir / "tests").mkdir(parents=True)
    (tdir / "solution").mkdir(parents=True)
    (tdir / "task.toml").write_text(
        f'version = "{version}"\n[task]\nname = "demo/{name}"\n[agent]\ntimeout_sec = 45\n[verifier]\ntimeout_sec = 20\n',
        encoding="utf-8",
    )
    (tdir / "instruction.md").write_text("Fix the bug in app.py.", encoding="utf-8")
    (tdir / "environment" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (tdir / "tests" / "test.sh").write_text("#!/bin/sh\necho 1 > /logs/verifier/reward.txt\n", encoding="utf-8")
    (tdir / "solution" / "patch.diff").write_text("--- a\n+++ b\n", encoding="utf-8")
    return tdir


def test_harbor_task_load_and_withheld_separation(tmp_path: Path) -> None:
    tdir = _write_minimal_harbor_task(tmp_path)
    # INV-2: Held-out verifier fields (f2p/p2p/solution digest) NEVER enter agent-visible metadata
    (tdir / "tests" / "f2p.json").write_text(
        json.dumps(["tests/test_secret.py::test_hidden_case"]), encoding="utf-8"
    )
    (tdir / "tests" / "p2p.json").write_text(
        json.dumps(["tests/test_smoke.py::test_ok"]), encoding="utf-8"
    )
    # Normal repo subdirectory named app/tests/ under environment/ is allowed
    (tdir / "environment" / "app" / "tests").mkdir(parents=True)
    (tdir / "environment" / "app" / "tests" / "test_app.py").write_text("assert True\n", encoding="utf-8")

    spec = load_harbor_task_dir(tdir, benchmark_id="smoldataenvs", domain="data_analysis")
    assert spec.task_id == "task-1"
    assert spec.qualified_name == "demo/task-1"
    assert spec.schema_version in HARBOR_SCHEMA_VERSIONS
    assert spec.starter_files["app.py"] == "print('hi')\n"
    assert spec.starter_files["app/tests/test_app.py"] == "assert True\n"
    assert spec.withheld_solution_sha256 is not None
    assert spec.fail_to_pass == ("tests/test_secret.py::test_hidden_case",)
    assert spec.pass_to_pass == ("tests/test_smoke.py::test_ok",)
    assert "patch.diff" not in spec.starter_files
    assert spec.test_script is not None
    assert spec.agent_timeout_seconds == 45.0
    assert spec.verifier_timeout_seconds == 20.0

    # Backwards-compatible _load_harbor_upstream_tasks via container_shell re-export
    cfg = SHELL_BENCHMARK_CONFIGS["terminal-bench-2"]
    defs = _load_harbor_upstream_tasks(tmp_path, cfg)
    assert len(defs) == 1
    assert defs[0].task_id == "task-1"
    shell_def = harbor_to_shell_definition(spec, cfg)
    assert shell_def.task_id == "task-1"
    agent_visible = shell_def.to_agent_visible_dict()
    assert agent_visible["metadata"] == {"source_format": "harbor_task_dir"}
    agent_blob = json.dumps(agent_visible)
    assert "test_hidden_case" not in agent_blob
    assert "fail_to_pass" not in agent_blob
    assert "withheld_solution_sha256" not in agent_blob
    assert len(load_harbor_suite(tmp_path, benchmark_id="smoldataenvs", domain="data_analysis")) == 1


def test_harbor_task_fail_closed_refusals(tmp_path: Path) -> None:
    # Unsupported schema version
    bad_ver = _write_minimal_harbor_task(tmp_path / "bad_ver", version="9.9")
    with pytest.raises(HarborTaskError) as exc_info:
        load_harbor_task_dir(bad_ver)
    assert exc_info.value.code == "harbor_schema_unsupported"

    # Missing instruction
    no_inst = _write_minimal_harbor_task(tmp_path / "no_inst")
    (no_inst / "instruction.md").unlink()
    with pytest.raises(HarborTaskError) as exc_info:
        load_harbor_task_dir(no_inst)
    assert exc_info.value.code == "harbor_instruction_missing"

    # Missing verifier
    no_ver = _write_minimal_harbor_task(tmp_path / "no_ver")
    (no_ver / "tests" / "test.sh").unlink()
    with pytest.raises(HarborTaskError) as exc_info:
        load_harbor_task_dir(no_ver)
    assert exc_info.value.code == "harbor_verifier_missing"

    # Withheld directory leak inside environment/
    leak = _write_minimal_harbor_task(tmp_path / "leak")
    (leak / "environment" / "solution").mkdir()
    (leak / "environment" / "solution" / "cheat.diff").write_text("x", encoding="utf-8")
    with pytest.raises(HarborTaskError) as exc_info:
        load_harbor_task_dir(leak)
    assert exc_info.value.code == "harbor_withheld_leak"
    assert "solution" in WITHHELD_DIRS

    # Symlink under environment/
    sym = _write_minimal_harbor_task(tmp_path / "sym")
    (sym / "environment" / "link.txt").symlink_to(sym / "instruction.md")
    with pytest.raises(HarborTaskError) as exc_info:
        load_harbor_task_dir(sym)
    assert exc_info.value.code == "harbor_symlink"

    # Symlink on instruction.md outside environment/ also refused
    sym_inst = _write_minimal_harbor_task(tmp_path / "sym_inst")
    secret = tmp_path / "host_secret.txt"
    secret.write_text("TOP_SECRET", encoding="utf-8")
    (sym_inst / "instruction.md").unlink()
    (sym_inst / "instruction.md").symlink_to(secret)
    with pytest.raises(HarborTaskError) as exc_info:
        load_harbor_task_dir(sym_inst)
    assert exc_info.value.code == "harbor_symlink"

    # Empty setup.sha256 -> coded HarborTaskError (never IndexError)
    bad_sha = _write_minimal_harbor_task(tmp_path / "bad_sha")
    (bad_sha / "environment" / "setup.tar.gz").write_bytes(b"abc")
    (bad_sha / "environment" / "setup.sha256").write_text("", encoding="utf-8")
    with pytest.raises(HarborTaskError) as exc_info:
        load_harbor_task_dir(bad_sha)
    assert exc_info.value.code == "harbor_path_unsafe"

    # Dockerfile required_image extraction
    df = _write_minimal_harbor_task(tmp_path / "df")
    (df / "environment" / "Dockerfile").write_text("FROM python:3.12-slim\nRUN echo hi\n", encoding="utf-8")
    spec = load_harbor_task_dir(df)
    assert spec.required_image == "python:3.12-slim"


# --- C-A1: Media codec, TerminalSpec, ors_adapter, ors_routes ------------------------


def test_media_roundtrip_image_audio_and_cua_normalization() -> None:
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    img = Media(kind="image", mime_type="image/png", data=png_bytes)
    wire_img = to_wire(img)
    assert wire_img["type"] == "image"
    assert wire_img["mimeType"] == "image/png"
    assert wire_img["detail"]["bytes"] == len(png_bytes)
    assert wire_img["detail"]["sha256"] == hashlib.sha256(png_bytes).hexdigest()

    # CUA legacy keys normalized into ImageBlock
    cua_legacy = {
        "type": "image",
        "mime_type": "image/png",
        "data": base64.b64encode(png_bytes).decode("ascii"),
        "frame_ref": "frame-001",
        "frame_sha256": "abc123",
    }
    norm_cua = to_wire(cua_legacy)
    assert "mime_type" not in norm_cua
    assert "frame_ref" not in norm_cua
    assert norm_cua["mimeType"] == "image/png"
    assert norm_cua["detail"]["frame_ref"] == "frame-001"
    assert norm_cua["detail"]["frame_sha256"] == "abc123"

    # Audio 16-bit PCM & 32-bit IEEE float WAV parsing + wire roundtrip
    wav16 = _make_wav_bytes(sample_rate=16000, fmt=1, channels=1, samples=320)
    wav32 = _make_wav_bytes(sample_rate=16000, fmt=3, channels=2, samples=320)
    wf16, sr16, frames16 = parse_wav_mono_float32(wav16)
    wf32, sr32, frames32 = parse_wav_mono_float32(wav32)
    assert sr16 == 16000 and frames16 == 320 and wf16.shape == (320,) and wf16.dtype == np.float32
    assert sr32 == 16000 and frames32 == 320 and wf32.shape == (320,) and wf32.dtype == np.float32

    aud = Media(kind="audio", mime_type="audio/wav", data=wav32, sample_rate=16000, num_frames=320)
    wire_aud = to_wire(aud)
    assert wire_aud["type"] == "text"
    assert AUDIO_DETAIL_KEY in wire_aud["detail"]

    parts = from_wire([wire_aud, {"type": "text", "text": "Transcribe."}, wire_img])
    assert isinstance(parts[0], Media) and parts[0].kind == "audio" and parts[0].data == wav32
    assert parts[1] == "Transcribe."
    assert isinstance(parts[2], Media) and parts[2].kind == "image" and parts[2].data == png_bytes

    # 6 MB cap enforced (including against lying detail.bytes=0 for BOTH image and audio!)
    with pytest.raises(MediaError):
        Media(kind="image", mime_type="image/png", data=b"x" * (MAX_MEDIA_BYTES + 1))
    half = Media(kind="image", mime_type="image/png", data=b"x" * (MAX_MEDIA_BYTES // 2 + 1))
    with pytest.raises(MediaError):
        validate_wire_blocks([half, half])

    big_b64 = base64.b64encode(b"x" * (4 * 1024 * 1024)).decode("ascii")
    lying_img = {"type": "image", "mimeType": "image/png", "data": big_b64, "detail": {"bytes": 0}}
    with pytest.raises(MediaError):
        validate_wire_blocks([lying_img, lying_img])

    huge_aud_b64 = base64.b64encode(b"y" * (MAX_MEDIA_BYTES + 1024)).decode("ascii")
    lying_aud = {
        "type": "text",
        "text": "[audio]",
        "detail": {
            "bytes": 0,
            AUDIO_DETAIL_KEY: {"mimeType": "audio/wav", "data": huge_aud_b64},
        },
    }
    with pytest.raises(MediaError):
        validate_wire_blocks([lying_aud])


class _DummyCatalogue:
    def __init__(self, tools: tuple[PublicTool, ...] = ()) -> None:
        self._tools = tools

    def published(self):
        return self._tools

    def world_action(self, tool: str) -> str:
        return f"dummy.{tool}"

    def effect(self, tool: str) -> str:
        return "read"


class _DummyDoor:
    def __init__(self, blocks: tuple[dict[str, Any], ...] = ()) -> None:
        self._blocks = blocks
        self.log = None

    def enter(self, call: Any) -> Outcome:
        return Outcome(
            action_id=call.key,
            action=call.action,
            outcome="committed",
            status=200,
            result={"ok": True},
            blocks=self._blocks,
        )


def test_terminal_spec_answer_carrying_and_legacy_unchanged() -> None:
    # Legacy (terminal=None) byte-identical
    legacy_tools = ors_adapter.ors_tools_response([])
    assert legacy_tools["terminal_tool"]["name"] == "end_conversation"
    assert legacy_tools["terminal_tool"]["arg"] is None

    # Answer-carrying terminal spec
    spec = TerminalSpec(name="submit_answer", arg="answer", description="Submit the final transcript.")
    ans_tools = ors_adapter.tools_response([], "openai", terminal=spec)
    assert ans_tools["terminal_tool"] == {
        "name": "submit_answer",
        "arg": "answer",
        "description": "Submit the final transcript.",
    }
    assert ans_tools["tools"][0]["function"]["parameters"]["required"] == ["answer"]

    # End-to-end call with answer validation
    ep = Episode(
        episode_id="ep-1",
        prompt="Transcribe.",
        blocks=({"type": "text", "text": "extra"},),
        door=_DummyDoor(),  # type: ignore[arg-type]
        catalogue=_DummyCatalogue(),
        terminal=spec,
    )
    assert ep.observe().blocks == ({"type": "text", "text": "extra"},)
    store = SessionStore()
    session = store.create()
    ors_adapter.create_episode(session, ep)

    # Missing answer -> input_validation
    err = ors_adapter._run_tool(session, "a1", "submit_answer", {}, lambda _ep: Decision(status=Status.PASSED))
    assert err["ok"] is False and err["reason"] == "input_validation"

    # Oversized answer -> input_validation
    err_big = ors_adapter._run_tool(
        session,
        "a2",
        "submit_answer",
        {"answer": "x" * (ors_adapter.MAX_TERMINAL_ANSWER_BYTES + 1)},
        lambda _ep: Decision(status=Status.PASSED),
    )
    assert err_big["ok"] is False and err_big["reason"] == "input_validation"

    # Valid answer recorded before grade
    seen_answers: list[str | None] = []

    def _grade(episode: Episode) -> Decision:
        seen_answers.append(episode.answer)
        return Decision(status=Status.PASSED if episode.answer == "hello world" else Status.FAILED)

    ok = ors_adapter._run_tool(session, "a3", "submit_answer", {"answer": "hello world"}, _grade)
    assert ok["ok"] is True
    assert ok["output"]["finished"] is True
    assert ok["output"]["reward"] == 1.0
    assert seen_answers == ["hello world"]


class _LazyHandles:
    def __init__(self, count: int) -> None:
        self._count = count

    def __len__(self) -> int:
        return self._count

    def __getitem__(self, idx: int) -> str:
        if idx < 0 or idx >= self._count:
            raise IndexError(idx)
        return f"snap.train.g0.{idx}"


class _MockLazyReleases:
    def environments(self) -> list[str]:
        return ["fleurs_asr"]

    def splits(self, environment: str) -> list[Split]:
        return [Split("train", SplitType.TRAIN), Split("test", SplitType.TEST)]

    def tools(self, environment: str):
        return ()

    def terminal(self, environment: str) -> TerminalSpec:
        return TerminalSpec(name="submit_answer", arg="answer", description="Submit answer.")

    def task_handles(self, environment: str, split: str):
        return _LazyHandles(25_000 if split == "train" else 5)

    def task_groups(self, environment: str, split: str) -> list[dict[str, Any]]:
        return [{"key": "en_us.transcription", "labels": {"language": "en_us"}, "start": 0, "count": 25_000}]

    def open_episode(self, environment: str, *, split, index, task):
        raise NotImplementedError

    def grade(self, episode: Episode):
        return None


def test_ors_routes_lazy_discovery_and_10k_cap() -> None:
    app = FastAPI()
    app.include_router(ors_router(_MockLazyReleases()))  # type: ignore[arg-type]
    client = TestClient(app)

    # /tasks over 10k refused with 400 split_too_large
    r_big = client.post("/fleurs_asr/tasks", json={"split": "train"})
    assert r_big.status_code == 400
    assert "split_too_large" in r_big.json()["detail"]

    # /tasks under 10k works
    r_small = client.post("/fleurs_asr/tasks", json={"split": "test"})
    assert r_small.status_code == 200
    assert len(r_small.json()["tasks"]) == 5

    # /num_tasks, /task, /task_range, /task_groups (and bare redirects)
    r_num = client.post("/num_tasks", json={"split": "train"})
    assert r_num.status_code == 200 and r_num.json()["num_tasks"] == 25_000

    r_one = client.post("/fleurs_asr/task", json={"split": "train", "index": 12345})
    assert r_one.status_code == 200 and r_one.json()["task"] == "snap.train.g0.12345"

    r_rng = client.post("/fleurs_asr/task_range", json={"split": "train", "start": 10, "end": 13})
    assert r_rng.status_code == 200 and r_rng.json()["tasks"] == [
        "snap.train.g0.10",
        "snap.train.g0.11",
        "snap.train.g0.12",
    ]

    r_rng_big = client.post(
        "/fleurs_asr/task_range",
        json={"split": "train", "start": 0, "end": MAX_TASK_LIST_HANDLES + 1},
    )
    assert r_rng_big.status_code == 400 and "split_too_large" in r_rng_big.json()["detail"]

    r_grp = client.post("/fleurs_asr/task_groups", json={"split": "train"})
    assert r_grp.status_code == 200 and r_grp.json()["groups"][0]["key"] == "en_us.transcription"

    # /tools reflects custom TerminalSpec
    r_tools = client.get("/fleurs_asr/tools")
    assert r_tools.status_code == 200
    assert r_tools.json()["terminal_tool"]["name"] == "submit_answer"
    assert r_tools.json()["terminal_tool"]["arg"] == "answer"


# --- X-6: Table-driven _rl_ineligible_reason & ServeRequest.corpus -------------------


def test_rl_ineligible_reason_table_and_serve_request_corpus(tmp_path: Path) -> None:
    # ServeRequest accepts https corpus grant and rejects non-https URLs (SSRF boundary)
    req = ServeRequest(
        environment="fleurs_asr",
        bundle_root="/work/bundle",
        roster={},
        corpus=CorpusGrant(base_url="https://example.invalid/fleurs"),
    )
    assert req.corpus is not None and req.corpus.base_url == "https://example.invalid/fleurs"
    with pytest.raises(ValueError, match="https://"):
        CorpusGrant(base_url="http://169.254.169.254/latest/meta-data")

    # Bench release admitted (registered runtime)
    bench = tmp_path / "bench"
    (bench / "environment").mkdir(parents=True)
    (bench / "environment" / "world_config.json").write_text(
        json.dumps({"world_runtime": "container_shell_world"}), encoding="utf-8"
    )
    assert _ServedReleases._classify_release_kind(bench) == "bench"
    assert _ServedReleases._rl_ineligible_reason(bench) is None

    # Site release declaring CUA environment_needs in environment/release.json is refused (tools bypass closed)
    site_cua = tmp_path / "site_cua"
    (site_cua / "environment").mkdir(parents=True)
    (site_cua / "environment" / "release.json").write_text(
        json.dumps({"environment_needs": ["browser"]}), encoding="utf-8"
    )
    assert _ServedReleases._rl_ineligible_reason(site_cua) == "cua_certification_missing"

    # Opus Wave 0 N1: a bench marker beside environment/release.json CUA needs can NEVER bypass CUA attestation!
    (site_cua / "environment" / "world_config.json").write_text(
        json.dumps({"world_runtime": "container_shell_world"}), encoding="utf-8"
    )
    assert _ServedReleases._rl_ineligible_reason(site_cua) == "cua_certification_missing"

    # Corpus release admitted
    corpus = tmp_path / "corpus"
    (corpus / "suite").mkdir(parents=True)
    (corpus / "suite" / "suite.json").write_text(
        json.dumps({"source": "corpus"}), encoding="utf-8"
    )
    assert _ServedReleases._classify_release_kind(corpus) == "corpus"
    assert _ServedReleases._rl_ineligible_reason(corpus) is None

    # CUA bundle fails closed without rl_eligible: True
    cua = tmp_path / "cua"
    (cua / "environment-bundle").mkdir(parents=True)
    (cua / "environment-bundle" / "manifest.json").write_text(
        json.dumps({"metadata": {"environment_needs": ["browser"]}}), encoding="utf-8"
    )
    assert _ServedReleases._rl_ineligible_reason(cua) == "cua_certification_missing"

    # CUA bundle admitted when rl_eligible: True
    (cua / "environment-bundle" / "manifest.json").write_text(
        json.dumps({"metadata": {"environment_needs": ["browser"], "rl_eligible": True}}),
        encoding="utf-8",
    )
    assert _ServedReleases._rl_ineligible_reason(cua) is None

    # Explicit rl_eligible: False always blocks
    (cua / "environment-bundle" / "manifest.json").write_text(
        json.dumps({"metadata": {"rl_eligible": False, "rl_blocked_reason": "verifier_missing"}}),
        encoding="utf-8",
    )
    assert _ServedReleases._rl_ineligible_reason(cua) == "verifier_missing"


# --- Cross-family INV gate tests (MASTER_PLAN §7.1 / P1-16) --------------------------------------


def test_ungraded_is_null_across_all_families(tmp_path: Path) -> None:
    """INV-1: Ungraded / errored / unmeasured outcomes yield reward=None (NEVER 0.0) across all families."""
    from fi.alk.harness.corpora.verdict import PredictionRecord, exact_match
    from fi.alk.harness.eval_card import summarize_episodes
    from fi.alk.harness.hosted_scheduler import SubGoalResult
    from fi.alk.harness.run.grade import grade_surface
    from fi.alk.harness.scenario import SurfaceTask
    from fi.alk.harness.surface_artifacts import DESIGN_DOCUMENT_SCHEMA, SurfaceArtifacts
    from fi.alk.harness.terminal_verdict import decide, reward_for

    # 1. Core terminal_verdict + rewards: every non-graded ERRORED verdict maps to reward=None.
    for code in ("evidence_unmeasured", "verifier_failed", "world_unavailable", "aborted"):
        dec = Decision(status=Status.ERRORED, failure_code=code, failure_detail="unmeasured")
        assert dec.graded is False
        assert reward_for(dec) is None

    # 2. Corpus family: malformed reference -> Status.ERRORED -> reward_for is None.
    for bad_rec in (
        PredictionRecord(
            task="t-ll", family="geo", language=None, script=None,
            answer="12.3, 45.6", kind="latlon", reference="invalid-coords",
        ),
        PredictionRecord(
            task="t-box", family="ocr", language="en", script=None,
            answer="[]", kind="boxes", reference="{not-json",
        ),
        PredictionRecord(
            task="t-txt", family="transcription", language="en", script=None,
            answer="", kind="text", reference=None,
        ),
    ):
        dec = exact_match(bad_rec)
        assert dec.status is Status.ERRORED
        assert dec.graded is False
        assert reward_for(dec) is None

    # 3. DesignWorld / CUA family: missing document verifier -> measured=False -> decide() -> reward=None.
    arts = SurfaceArtifacts(
        document={"schema_version": DESIGN_DOCUMENT_SCHEMA, "elements": []},
        files=(),
        root=tmp_path,
        problem="",
    )
    surface_task = SurfaceTask(
        category="core_workflow",
        document={"kind": "world_table"},
        verifiers=["document"],
        verifier_specs=[{"name": "design_doc", "kind": "document"}],
    )
    sg = grade_surface(surface_task, surface_artifacts=arts)
    assert sg.report["verifiers"][0]["measured"] is False
    cua_dec = decide(
        [SubGoalResult(name="design_doc", held=None, reason="document verifier not installed", judged=False)]
    )
    assert cua_dec.status is Status.ERRORED
    assert reward_for(cua_dec) is None

    # 4. Eval card reporting: {reward: None, passed: False} is ungraded; 0 graded -> mean is None.
    row_mixed, cov_mixed = summarize_episodes(
        [{"reward": 1.0}, {"reward": 0.0}, {"reward": None, "passed": False}]
    )
    assert row_mixed["runs"] == 2
    assert row_mixed["mean"] == 0.5
    assert cov_mixed["graded"] == 2

    row_empty, cov_empty = summarize_episodes([{"reward": None, "passed": False}])
    assert row_empty["runs"] == 0
    assert row_empty["mean"] is None
    assert cov_empty["graded"] == 0


def test_env_archive_has_no_verifier_state(tmp_path: Path) -> None:
    """INV-2: Agent-visible env specs, public records, and world_state never contain verifier/solution state."""
    from fi.alk.harness.corpora.verdict import PredictionRecord

    # 1. Harbor task directory: tests/ and solution/ never enter starter_files or agent-visible dict.
    tdir = _write_minimal_harbor_task(tmp_path / "inv2_harbor", name="inv2-task")
    (tdir / "tests" / "f2p.json").write_text(
        json.dumps(["tests/test_secret_inv2.py::test_hidden_gold"]), encoding="utf-8"
    )
    (tdir / "solution" / "gold.txt").write_text("SECRET_GOLD_PATCH_INV2", encoding="utf-8")
    spec = load_harbor_task_dir(tdir, benchmark_id="smoldataenvs", domain="data_analysis")
    assert not any(
        k.startswith(("tests/", "solution/")) or "gold.txt" in k or "test.sh" in k
        for k in spec.starter_files
    )
    cfg = SHELL_BENCHMARK_CONFIGS["terminal-bench-2"]
    agent_blob = json.dumps(harbor_to_shell_definition(spec, cfg).to_agent_visible_dict())
    for secret in ("SECRET_GOLD_PATCH_INV2", "test_hidden_gold", "fail_to_pass", "withheld_solution_sha256"):
        assert secret not in agent_blob

    # 2. Corpus PredictionRecord: reference is repr=False and absent from public episode & WorldObservation.
    rec = PredictionRecord(
        task="snap.test.g.0",
        family="transcription",
        language="en",
        script="Latn",
        answer="hello",
        kind="text",
        reference="SUPER_SECRET_CORPUS_REFERENCE_INV2",
    )
    pub_blob = json.dumps(
        {
            "repr": repr(rec),
            "episode": rec.to_public_episode_dict(),
            "world_obs": rec.to_world_observation().to_dict(),
        }
    )
    assert "SUPER_SECRET_CORPUS_REFERENCE_INV2" not in pub_blob

    # 3. WorldObservation / build_trusted_verdict scrubs verifier/solution keys from world_state.
    verdict = build_trusted_verdict(
        grader_kind="harbor_reward_file",
        benchmark_id="smoldataenvs",
        upstream_revision="rev1",
        task_id="inv2-task",
        world_runtime=WORLD_RUNTIME_HARBOR_BUNDLE,
        verification_mode="live_upstream",
        passed=True,
        turns_used=1,
        max_turns=1,
        world_state=WorldObservation(
            world_runtime=WORLD_RUNTIME_HARBOR_BUNDLE,
            grader_kind="harbor_reward_file",
            episode={
                "verifier_script": "SECRET_VERIFIER_SCRIPT",
                "gold_solution": "SECRET_GOLD_SOLUTION",
                "expected_flag": "SECRET_EXPECTED_FLAG",
            },
        ).to_dict(),
    )
    ws_blob = json.dumps(verdict["world_state"])
    for secret in ("SECRET_VERIFIER_SCRIPT", "SECRET_GOLD_SOLUTION", "SECRET_EXPECTED_FLAG"):
        assert secret not in ws_blob


def test_unavailable_is_unserved_not_failed(tmp_path: Path) -> None:
    """INV-5: Infrastructure/app unavailability is unserved/ungraded (HTTP 503 / ERRORED), NEVER FAILED (0.0)."""
    from fi.alk.harness.bundle_releases import TaskUnavailable
    from fi.alk.harness.corpora.storage import CorpusUnavailable
    from fi.alk.harness.eval_card import summarize_episodes
    from fi.alk.harness.surface_artifacts import capture_document
    from fi.alk.harness.terminal_verdict import reward_for
    from fi.alk.harness.world.errors import WorldUnavailable

    # 1. CorpusUnavailable is HTTP 503 (unserved), distinct from graded failure.
    err_c = CorpusUnavailable("corpus storage unavailable")
    assert err_c.status == 503
    assert isinstance(TaskUnavailable("task unavailable"), Exception)
    assert isinstance(WorldUnavailable("app unavailable"), Exception)

    # 2. Desktop app signal crash (-11) in capture_document sets problem (unmeasured), never FAILED 0.0.
    ws = tmp_path / "ws_inv5"
    ws.mkdir()
    (ws / "design.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8")

    class _CrashedDesktop:
        workspace_dir = ws

        def app_exit_status(self) -> int:
            return -11

    arts = capture_document(
        {"kind": "svg_file", "path": "design.svg"},
        world=None,
        browser=None,
        desktop=_CrashedDesktop(),
        output=tmp_path / "out_inv5",
    )
    assert arts.problem and arts.document is None

    # 3. Eval card tallies unavailable episodes under coverage.ungraded, never as 0.0.
    row, cov = summarize_episodes(
        [{"status": "unavailable", "reward": None, "passed": False, "ungraded_reason": "inkscape_missing"}]
    )
    assert row["runs"] == 0
    assert row["mean"] is None
    assert cov["ungraded"] == {"inkscape_missing": 1}

    # 4. Terminal verdict ERRORED (infra unavailability) yields reward=None.
    unavail_dec = Decision(
        status=Status.ERRORED, failure_code="world_unavailable", failure_detail="app failed to launch"
    )
    assert reward_for(unavail_dec) is None


def test_runners_never_invoke_docker() -> None:
    """INV-6: AST scan — no module under bench/runners/ or harness/corpora/ imports or invokes Docker."""
    import ast

    repo_root = Path(__file__).resolve().parents[2]
    scan_roots = (
        repo_root / "src" / "fi" / "alk" / "bench" / "runners",
        repo_root / "src" / "fi" / "alk" / "harness" / "corpora",
    )
    forbidden_binaries = {"docker", "docker-compose", "podman", "nerdctl"}
    forbidden_exec_names = {
        "Popen",
        "run",
        "call",
        "check_call",
        "check_output",
        "system",
        "popen",
        "which",
        "_run_subprocess_bounded",
    }

    scanned = 0
    violations: list[str] = []
    for root in scan_roots:
        assert root.is_dir(), f"missing scan root {root}"
        for py_path in sorted(root.rglob("*.py")):
            scanned += 1
            rel = py_path.relative_to(repo_root).as_posix()
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        parts = alias.name.split(".")
                        if any(p in ("docker", "_docker", "podman") for p in parts):
                            violations.append(f"{rel}:{node.lineno}: forbidden import {alias.name!r}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    parts = mod.split(".")
                    if any(p in ("docker", "_docker", "podman") for p in parts):
                        violations.append(f"{rel}:{node.lineno}: forbidden import from {mod!r}")
                    for alias in node.names:
                        if alias.name in ("docker", "_docker", "podman"):
                            violations.append(
                                f"{rel}:{node.lineno}: forbidden import {alias.name!r} from {mod!r}"
                            )
                elif isinstance(node, ast.Call):
                    func_name = ""
                    if isinstance(node.func, ast.Name):
                        func_name = node.func.id
                    elif isinstance(node.func, ast.Attribute):
                        func_name = node.func.attr
                    if func_name not in forbidden_exec_names or not node.args:
                        continue
                    first_arg = node.args[0]
                    cmd_str: str | None = None
                    if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                        cmd_str = first_arg.value.strip().split()[0] if first_arg.value.strip() else ""
                    elif isinstance(first_arg, (ast.List, ast.Tuple)) and first_arg.elts:
                        head = first_arg.elts[0]
                        if isinstance(head, ast.Constant) and isinstance(head.value, str):
                            cmd_str = head.value.strip()
                    if cmd_str and Path(cmd_str).name.lower() in forbidden_binaries:
                        violations.append(
                            f"{rel}:{node.lineno}: invokes forbidden container binary {cmd_str!r}"
                        )

    assert scanned >= 10, f"expected >= 10 scanned runner/corpus modules, got {scanned}"
    assert not violations, "INV-6 Docker invocation violations:\n" + "\n".join(violations)
