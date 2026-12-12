from __future__ import annotations

import array
import asyncio
import logging
import os
import sys
import time

from livekit import rtc
from livekit.api import AccessToken, VideoGrants

from fi.simulate.simulation.bridge.audio import PCMResampler
from fi.simulate.simulation.bridge.connector import ProviderConnector

logger = logging.getLogger(__name__)
ROOM_SAMPLE_RATE = 48000
ROOM_CHANNELS = 1
TRACK_TIMEOUT_SECONDS = 30.0
TRACK_RELATCH_TIMEOUT_SECONDS = 5.0
WATCHDOG_TIMEOUT_SECONDS = 60.0
PROVIDER_READY_BUFFER_FRAMES = 3000
PROVIDER_AUDIO_TIMEOUT_SECONDS = 120.0
PROVIDER_PLAYOUT_TIMEOUT_SECONDS = 5.0
PROVIDER_QUEUE_MAX_CHUNKS = 200
SPEECH_PEAK_THRESHOLD = 328


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


PROVIDER_SPEECH_STALL_SECONDS = _env_float("PROVIDER_SPEECH_STALL_SECONDS", 35.0)


def _frame_has_speech(pcm: bytes) -> bool:
    """Fast amplitude check over s16le PCM to separate speech from silence/padding."""
    if len(pcm) < 2:
        return False
    usable = len(pcm) - (len(pcm) % 2)
    samples = array.array("h")
    samples.frombytes(pcm[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    if not samples:
        return False
    return max(abs(min(samples)), abs(max(samples))) > SPEECH_PEAK_THRESHOLD


def _is_target_held() -> bool:
    """Whether the engine hold context says the provider target is busy on a tool call."""
    from fi.simulate.simulation.engines.livekit import _target_held

    return _target_held()


class LiveKitAudioBridge:
    def __init__(
        self,
        *,
        url: str,
        api_key: str,
        api_secret: str,
        room_name: str,
        identity: str,
        connector: ProviderConnector,
        source_identity: str | None = None,
    ) -> None:
        self._url = url
        self._api_key = api_key
        self._api_secret = api_secret
        self._room_name = room_name
        self._identity = identity
        self._connector = connector
        self._source_identity = source_identity
        self._room = rtc.Room()
        self._track_future: asyncio.Future[rtc.RemoteAudioTrack] | None = None
        self._room_disconnected: asyncio.Future[None] | None = None
        self._audio_source: rtc.AudioSource | None = None
        self._closed = False
        self._close_lock = asyncio.Lock()
        self._last_audio_at = time.monotonic()
        self._last_provider_audio_at = time.monotonic()
        self._last_caller_speech_at: float | None = None
        self._last_provider_speech_at: float | None = None
        self._reply_owed_since: float | None = None
        self._active_track_sid: str | None = None
        self._republish_event: asyncio.Event | None = None
        self._pending_track: rtc.RemoteAudioTrack | None = None
        self._track_unpublished_flag = False

    @property
    def call_id(self) -> str | None:
        return self._connector.call_id

    def _matches_source_participant(self, participant: object) -> bool:
        if self._source_identity is not None:
            return str(getattr(participant, "identity", "")) == self._source_identity
        return (
            getattr(participant, "kind", None)
            != rtc.ParticipantKind.PARTICIPANT_KIND_SIP
        )

    def _accept_source_track(
        self, track: object, publication: object, participant: object
    ) -> bool:
        if not isinstance(track, rtc.RemoteAudioTrack):
            return False
        if getattr(publication, "source", None) != rtc.TrackSource.SOURCE_MICROPHONE:
            return False
        return self._matches_source_participant(participant)

    def _record_caller_speech(self, now: float) -> None:
        self._last_caller_speech_at = now
        if self._reply_owed_since is None:
            self._reply_owed_since = now

    async def connect(self) -> None:
        loop = asyncio.get_running_loop()
        self._track_future = loop.create_future()
        self._room_disconnected = loop.create_future()
        self._republish_event = asyncio.Event()
        self._pending_track = None
        self._active_track_sid = None
        self._track_unpublished_flag = False

        @self._room.on("track_subscribed")
        def _on_track(track, publication, participant) -> None:
            if not self._accept_source_track(track, publication, participant):
                return
            self._active_track_sid = getattr(publication, "sid", None)
            self._track_unpublished_flag = False
            if self._track_future is not None and not self._track_future.done():
                self._track_future.set_result(track)
                return
            self._pending_track = track
            if self._republish_event is not None:
                self._republish_event.set()

        @self._room.on("track_unpublished")
        def _on_track_unpublished(publication, participant) -> None:
            if not self._matches_source_participant(participant):
                return
            if (
                getattr(publication, "source", None)
                != rtc.TrackSource.SOURCE_MICROPHONE
            ):
                return
            pub_sid = getattr(publication, "sid", None)
            if (
                self._active_track_sid is not None
                and pub_sid is not None
                and pub_sid != self._active_track_sid
            ):
                return
            self._active_track_sid = None
            self._track_unpublished_flag = True
            if self._track_future is not None and self._track_future.done():
                self._track_future = asyncio.get_running_loop().create_future()
            if self._republish_event is not None:
                self._republish_event.set()

        @self._room.on("disconnected")
        def _on_disconnected(*_args) -> None:
            if self._room_disconnected and not self._room_disconnected.done():
                self._room_disconnected.set_result(None)

        token = (
            AccessToken(self._api_key, self._api_secret)
            .with_identity(self._identity)
            .with_name("FutureAGI Web Bridge")
            .with_kind("sip")
            .with_grants(
                VideoGrants(
                    room_join=True,
                    room=self._room_name,
                    can_publish=True,
                    can_subscribe=True,
                )
            )
            .to_jwt()
        )
        try:
            await self._room.connect(self._url, token)
            self._latch_preexisting_track()
            self._audio_source = rtc.AudioSource(ROOM_SAMPLE_RATE, ROOM_CHANNELS)
            track = rtc.LocalAudioTrack.create_audio_track(
                "bridge-audio", self._audio_source
            )
            await self._room.local_participant.publish_track(
                track,
                rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE),
            )
            await self._connector.connect()
        except Exception:
            await self.aclose()
            raise

    async def run(self) -> str | None:
        room_to_provider = asyncio.create_task(self._room_to_provider())
        provider_to_room = asyncio.create_task(self._provider_to_room())
        watchdog = asyncio.create_task(self._watchdog())
        room_disconnect = asyncio.create_task(self._wait_for_room_disconnect())
        tasks = {room_to_provider, provider_to_room, watchdog, room_disconnect}
        try:
            done, _pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                await task
            if room_disconnect in done:
                return "bridge_room_disconnected"
            if room_to_provider in done:
                return "simulator_track_ended"
            return getattr(self._connector, "end_cause", None)
        finally:
            logger.info("voice_bridge_draining media_tasks=%d", len(tasks))
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.aclose()
            logger.info("voice_bridge_closed")

    async def aclose(self) -> None:
        async with self._close_lock:
            if self._closed:
                return
            self._closed = True
            try:
                await self._connector.disconnect()
            finally:
                try:
                    await self._room.disconnect()
                finally:
                    if self._audio_source is not None:
                        await self._audio_source.aclose()
                        self._audio_source = None

    def _latch_preexisting_track(self) -> None:
        if self._track_future is None or self._track_future.done():
            return
        for participant in self._room.remote_participants.values():
            if not self._matches_source_participant(participant):
                continue
            for publication in participant.track_publications.values():
                if publication.track and self._accept_source_track(
                    publication.track, publication, participant
                ):
                    self._active_track_sid = getattr(publication, "sid", None)
                    self._track_future.set_result(publication.track)
                    return

    async def _wait_for_source_track(
        self, timeout: float
    ) -> rtc.RemoteAudioTrack:
        future = self._track_future
        if future is None:
            raise RuntimeError("bridge_not_connected")
        silence = asyncio.create_task(self._send_silence_until_track(future))
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            silence.cancel()
            await asyncio.gather(silence, return_exceptions=True)

    async def _forward_track(
        self,
        track: rtc.RemoteAudioTrack,
        buffered_frames: list[tuple[bytes, int]],
    ) -> bool:
        stream = rtc.AudioStream(track)
        stream_iter = stream.__aiter__()
        republish = self._republish_event
        republish_wait = (
            asyncio.create_task(republish.wait()) if republish is not None else None
        )
        next_event: asyncio.Task | None = None
        try:
            while True:
                if republish is not None and republish.is_set():
                    return True
                next_event = asyncio.create_task(stream_iter.__anext__())
                wait_set = (
                    {next_event, republish_wait}
                    if republish_wait is not None
                    else {next_event}
                )
                done, _ = await asyncio.wait(
                    wait_set,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if republish_wait is not None and republish_wait in done and next_event not in done:
                    return True
                try:
                    event = next_event.result()
                except StopAsyncIteration:
                    return False
                finally:
                    next_event = None
                frame = event.frame
                now = time.monotonic()
                self._last_audio_at = now
                frame_data = frame.data.tobytes()
                if not self._connector.is_agent_ready:
                    if len(buffered_frames) < PROVIDER_READY_BUFFER_FRAMES:
                        buffered_frames.append((frame_data, frame.sample_rate))
                    continue
                for buffered_data, buffered_rate in buffered_frames:
                    if _frame_has_speech(buffered_data):
                        self._record_caller_speech(now)
                    await self._connector.send_audio(buffered_data, buffered_rate)
                buffered_frames.clear()
                if _frame_has_speech(frame_data):
                    self._record_caller_speech(now)
                await self._connector.send_audio(frame_data, frame.sample_rate)
        finally:
            pending = [
                task
                for task in (next_event, republish_wait)
                if task is not None and not task.done()
            ]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            await stream.aclose()

    async def _room_to_provider(self) -> None:
        if self._track_future is None:
            raise RuntimeError("bridge_not_connected")
        if self._republish_event is None:
            self._republish_event = asyncio.Event()
        track = await self._wait_for_source_track(TRACK_TIMEOUT_SECONDS)
        buffered_frames: list[tuple[bytes, int]] = []
        while True:
            self._republish_event.clear()
            replaced = await self._forward_track(track, buffered_frames)
            if self._pending_track is not None:
                track = self._pending_track
                self._pending_track = None
                continue
            if replaced or self._track_unpublished_flag:
                if self._track_future is not None and self._track_future.done():
                    candidate = self._track_future.result()
                    if candidate is not track:
                        track = candidate
                        continue
                    self._track_future = asyncio.get_running_loop().create_future()
                try:
                    track = await self._wait_for_source_track(
                        TRACK_RELATCH_TIMEOUT_SECONDS
                    )
                    continue
                except asyncio.TimeoutError:
                    return
            return

    async def _provider_to_room(self) -> None:
        if self._audio_source is None:
            raise RuntimeError("bridge_not_connected")
        # The websocket reader must never block on room playback: a stalled
        # ``capture_frame`` would stop close/hangup frames from being seen and
        # keep a dead provider call alive. Live audio, so drop oldest when full.
        queue: asyncio.Queue[tuple[bytes, int] | None] = asyncio.Queue(
            maxsize=PROVIDER_QUEUE_MAX_CHUNKS
        )

        async def _pump() -> None:
            try:
                async for chunk in self._connector.recv_audio():
                    now = time.monotonic()
                    self._last_audio_at = now
                    self._last_provider_audio_at = now
                    if _frame_has_speech(chunk[0]):
                        self._last_provider_speech_at = now
                        self._reply_owed_since = None
                    if queue.full():
                        queue.get_nowait()
                    queue.put_nowait(chunk)
            finally:
                if queue.full():
                    queue.get_nowait()
                queue.put_nowait(None)

        pump = asyncio.create_task(_pump())
        resamplers: dict[int, PCMResampler] = {}
        try:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    # The pump has finished. Surface its error, such as a coded
                    # provider timeout, instead of treating it as a normal end.
                    await pump
                    break
                pcm, sample_rate = chunk
                if sample_rate != ROOM_SAMPLE_RATE:
                    resampler = resamplers.setdefault(
                        sample_rate,
                        PCMResampler(
                            from_rate=sample_rate,
                            to_rate=ROOM_SAMPLE_RATE,
                            channels=ROOM_CHANNELS,
                        ),
                    )
                    pcm = resampler.convert(pcm)
                await self._audio_source.capture_frame(
                    rtc.AudioFrame(
                        data=pcm,
                        sample_rate=ROOM_SAMPLE_RATE,
                        num_channels=ROOM_CHANNELS,
                        samples_per_channel=len(pcm) // 2,
                    )
                )
            await asyncio.wait_for(
                self._audio_source.wait_for_playout(),
                timeout=PROVIDER_PLAYOUT_TIMEOUT_SECONDS,
            )
        finally:
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)

    async def _send_silence_until_track(
        self, future: asyncio.Future[rtc.RemoteAudioTrack] | None = None
    ) -> None:
        target = future if future is not None else self._track_future
        frame = b"\x00" * int(16000 * 0.02 * 2)
        while target is not None and not target.done():
            await self._connector.send_audio(frame, 16000)
            await asyncio.sleep(0.02)

    async def _watchdog(self) -> None:
        # ``_last_audio_at`` refreshes on simulator silence frames too, so it is
        # blind to a dead provider; track provider-received audio and non-silent
        # speech separately.
        while True:
            poll = min(
                5.0,
                max(
                    0.02,
                    min(
                        WATCHDOG_TIMEOUT_SECONDS,
                        PROVIDER_AUDIO_TIMEOUT_SECONDS,
                        PROVIDER_SPEECH_STALL_SECONDS,
                    )
                    / 4.0,
                ),
            )
            await asyncio.sleep(poll)
            now = time.monotonic()
            if now - self._last_audio_at > WATCHDOG_TIMEOUT_SECONDS:
                raise RuntimeError("bridge_audio_watchdog_timeout")
            if (
                now - self._last_provider_audio_at
                > PROVIDER_AUDIO_TIMEOUT_SECONDS
            ):
                raise RuntimeError("provider_audio_timeout")
            reply_owed = self._last_caller_speech_at is not None and (
                self._last_provider_speech_at is None
                or self._last_caller_speech_at > self._last_provider_speech_at
            )
            if reply_owed:
                if _is_target_held():
                    self._reply_owed_since = now
                else:
                    owed_since = (
                        self._reply_owed_since
                        if self._reply_owed_since is not None
                        else self._last_caller_speech_at
                    )
                    if now - owed_since > PROVIDER_SPEECH_STALL_SECONDS:
                        raise RuntimeError("provider_speech_stall")
            else:
                self._reply_owed_since = None

    async def _wait_for_room_disconnect(self) -> None:
        if self._room_disconnected is None:
            raise RuntimeError("bridge_not_connected")
        await self._room_disconnected
