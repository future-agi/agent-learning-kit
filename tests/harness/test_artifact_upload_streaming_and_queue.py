"""Tests for off-loop streaming artifact hashing/mirroring and path-backed retry queueing."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import hosted_entrypoint as he
from fi.alk.harness import outbound as ob
from fi.alk.harness.job import ArtifactLevel, HarnessArtifactPolicy


class _FakeTransport:
    def __init__(self) -> None:
        self.events: list[Any] = []
        self.artifacts: dict[str, bytes] = {}
        self.online = True

    def post_events(self, body: Any, **kwargs: Any) -> Any:
        self.events.append(body)
        return SimpleNamespace(error=None, status=200, body={})

    def put_artifact(self, digest: str, data: bytes, **kwargs: Any) -> Any:
        if not self.online:
            return SimpleNamespace(
                error=ob.ChannelError(
                    ob.ChannelOutcome.RETRYABLE,
                    None,
                    "unavailable",
                    "try later",
                )
            )
        self.artifacts[digest] = data
        return SimpleNamespace(error=None, status=200, body={"artifact_id": f"sha256:{digest}"})


class _FlakyArtifacts:
    def __init__(self, transport: _FakeTransport) -> None:
        self.transport = transport

    def upload(self, digest: str, data: bytes, **kwargs: Any) -> Any:
        return self.transport.put_artifact(digest, data, **kwargs)


def _make_adapter(tmp_path: Path, transport: _FakeTransport) -> he.OutboundAdapter:
    capabilities = SimpleNamespace(
        job_id="job-stream",
        run_id="run-stream",
        event_builder=lambda **_kw: SimpleNamespace(
            log=lambda **_lkw: {"kind": "log", **_lkw},
        ),
    )
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    events_client = SimpleNamespace(
        append=lambda *a, **kw: None,
        flush=lambda *a, **kw: SimpleNamespace(error=None, rejected=set(), accepted=0),
    )
    results_client = SimpleNamespace()
    adapter = he.OutboundAdapter(
        capabilities,
        events_spool=spool,
        events_client=events_client,
        results_client=results_client,
        artifacts_client=_FlakyArtifacts(transport),
        channel_state=ob.ChannelState(),
    )
    adapter.configure_artifacts(HarnessArtifactPolicy(level=ArtifactLevel.FULL))
    adapter._upload_retry_backoff = ()

    async def _noop_log(**_kw: Any) -> None:
        return None

    adapter.log = _noop_log  # type: ignore[method-assign]
    return adapter


def test_path_backed_upload_hashes_off_loop_and_queues_path_when_mirror_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = _FakeTransport()
    transport.online = False
    adapter = _make_adapter(tmp_path, transport)
    monkeypatch.setattr(adapter, "_persist_offline_artifact", lambda **_kw: False)

    recording = tmp_path / "recording.wav"
    payload = b"RIFF" + (b"0123456789abcdef" * 12_800)  # > 200 KiB (>3 chunks)
    recording.write_bytes(payload)
    expected_digest = hashlib.sha256(payload).hexdigest()

    offloaded: list[str] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        offloaded.append(getattr(func, "__name__", repr(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", spy_to_thread)

    async def exercise() -> None:
        art_id = await adapter.upload_artifact_file(
            recording,
            kind=ob.ArtifactKind.RECORDING_COMBINED,
            scenario_key="s1",
        )
        assert art_id == f"sha256:{expected_digest}"
        assert "_hash_file_sha256" in offloaded
        assert "read_bytes" in offloaded
        # Queued by Path, NOT raw bytes in memory!
        assert adapter._failed_uploads[expected_digest] == (
            recording,
            ob.ArtifactKind.RECORDING_COMBINED,
            "s1",
        )
        assert isinstance(adapter._failed_uploads[expected_digest][0], Path)

        transport.online = True
        await adapter.retry_failed_uploads()
        assert transport.artifacts[expected_digest] == payload
        assert adapter._failed_uploads == {}

    asyncio.run(exercise())


def test_path_backed_upload_mirrors_streaming_and_retries_from_spool(
    tmp_path: Path,
) -> None:
    transport = _FakeTransport()
    transport.online = False
    adapter = _make_adapter(tmp_path, transport)

    recording = tmp_path / "stereo.wav"
    payload = b"RIFF" + (b"xyz" * 40_000)
    recording.write_bytes(payload)
    expected_digest = hashlib.sha256(payload).hexdigest()

    async def exercise() -> None:
        art_id = await adapter.upload_artifact_file(
            recording,
            kind=ob.ArtifactKind.RECORDING_STEREO,
            scenario_key="s2",
        )
        assert art_id == f"sha256:{expected_digest}"
        assert adapter._failed_uploads[expected_digest] == (
            None,
            ob.ArtifactKind.RECORDING_STEREO,
            "s2",
        )
        # Original file can even be removed once mirrored; retry reads from spool .bin.
        recording.unlink()
        transport.online = True
        await adapter.retry_failed_uploads()
        assert transport.artifacts[expected_digest] == payload
        assert adapter._failed_uploads == {}

    asyncio.run(exercise())


def test_path_backed_upload_budget_refusal_never_reads_full_file_into_ram(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = _FakeTransport()
    adapter = _make_adapter(tmp_path, transport)
    monkeypatch.setattr(adapter._budget_tracker, "would_admit", lambda *a, **kw: False)

    recording = tmp_path / "large.wav"
    recording.write_bytes(b"A" * 131_072)

    def forbid_read_bytes(self: Path) -> bytes:
        raise AssertionError("read_bytes must not run when streaming budget rejects file")

    monkeypatch.setattr(Path, "read_bytes", forbid_read_bytes)

    async def exercise() -> None:
        art_id = await adapter.upload_artifact_file(
            recording,
            kind=ob.ArtifactKind.RECORDING_COMBINED,
            scenario_key="s3",
        )
        assert art_id is None
        assert transport.artifacts == {}

    asyncio.run(exercise())


def test_bytes_upload_offloads_hash_and_mirror_and_preserves_compat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = _FakeTransport()
    adapter = _make_adapter(tmp_path, transport)
    payload = b"legacy-bytes-payload"
    expected_digest = hashlib.sha256(payload).hexdigest()

    offloaded: list[str] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        offloaded.append(getattr(func, "__name__", repr(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", spy_to_thread)

    async def exercise() -> None:
        art_id = await adapter.upload_artifact(
            payload,
            kind=ob.ArtifactKind.RECORDING_COMBINED,
            scenario_key="s4",
        )
        assert art_id == f"sha256:{expected_digest}"
        assert "_hash_bytes_sha256" in offloaded
        assert "_persist_offline_artifact" in offloaded
        assert transport.artifacts[expected_digest] == payload

    asyncio.run(exercise())


def test_path_backed_masked_artifact_still_masks_declared_secrets(
    tmp_path: Path,
) -> None:
    transport = _FakeTransport()
    adapter = _make_adapter(tmp_path, transport)
    secret = "sk-test-secret-value-9876543210"
    adapter._extra_secret_values = (secret,)

    trace_file = tmp_path / "trace.jsonl"
    trace_file.write_text(f'{{"tool":"fetch","token":"{secret}"}}\n', encoding="utf-8")

    async def exercise() -> None:
        art_id = await adapter.upload_artifact_file(
            trace_file,
            kind=ob.ArtifactKind.TOOL_TRACE,
            scenario_key="s5",
        )
        assert art_id is not None
        digest = art_id.removeprefix("sha256:")
        uploaded = transport.artifacts[digest].decode("utf-8")
        assert secret not in uploaded

    asyncio.run(exercise())
