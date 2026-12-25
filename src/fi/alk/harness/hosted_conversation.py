from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import logging
import os
import random
import sqlite3
import tarfile
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..providers.agent import _redact, redact_strings
from ..providers.secret_shapes import credential_in_replayed_file
from .backends.files import PRIVATE_SOURCE_FILES
from .outbound import (
    RequestsTransport,
    Transport,
    TransportError,
    _parse_retry_after,
    compute_backoff_seconds,
)

CONVERSATION_SCHEMA_VERSION = "futureagi.harness-conversation.v1"
EVENT_SCHEMA_VERSION = "futureagi.harness-conversation-event.v1"
DEFAULT_CAPABILITIES_PATH = Path("/run/futureagi/conversation.json")
# Finish retries before the platform's 90-second heartbeat expiry can replace this process.
_UNAVAILABLE_BUDGET_SECONDS = 60.0
_INITIAL_BACKOFF_SECONDS = 0.25
_MAX_BACKOFF_SECONDS = 5.0
_CHECKPOINT_MAX_ATTEMPTS = 4
_CHECKPOINT_SPOOL_BYTES = 16 * 1024 * 1024
_MAX_CHECKPOINT_ARCHIVE_BYTES = 256 * 1024 * 1024
_MAX_EVENT_BATCH_SIZE = 100
logger = logging.getLogger(__name__)


def _display_payload(value: Any) -> Any:
    """Escape binary/invalid Unicode in event previews, without changing tool results.

    These copies are persisted as PostgreSQL JSONB. The model's actual tool
    response remains untouched; an escaped character stays visible to the reader.
    Apply this before computing the event digest so retries remain identical.
    """
    if isinstance(value, str):
        return (
            value.replace("\x00", "\\u0000")
            .encode("utf-8", "backslashreplace")
            .decode("utf-8")
        )
    if isinstance(value, list):
        return [_display_payload(item) for item in value]
    if isinstance(value, dict):
        return {key: _display_payload(item) for key, item in value.items()}
    return value


class ConversationTransportError(RuntimeError):
    """`status` is the HTTP status the platform refused with; None when nothing answered."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class _RejectedRequest(ConversationTransportError):
    """The endpoint returned a definitive rejection."""


class ConversationLeaseEnded(_RejectedRequest):
    """The platform no longer accepts this conversation's lease (HTTP 401): expired, inactive or
    invalid. The token cannot be renewed from inside the sandbox, so every later call would be
    refused too; the client sends none and the conversation ends."""


class WorkspaceArchiveTooLarge(ConversationTransportError):
    """The packed workspace archive exceeded the configured byte cap."""


class ConversationEndpoints(BaseModel):
    # A newer platform may offer endpoints this harness does not use yet.
    model_config = ConfigDict(extra="ignore")

    commands: str
    events: str
    rerun: str
    adjust: str
    run_status: str
    workspace: str

    session_store: str
    session_store_append: str
    # Absent on platforms that predate the builder; its tools say so instead of failing.
    scenarios: str = ""
    publish: str = ""
    runs: str = ""
    run_start: str = ""
    overview: str = ""

    @field_validator(
        "commands",
        "events",
        "rerun",
        "adjust",
        "run_status",
        "workspace",
        "session_store",
        "session_store_append",
        "scenarios",
        "publish",
        "runs",
        "run_start",
        "overview",
    )
    @classmethod
    def _https_endpoint(cls, value: str) -> str:
        if not value:
            return value
        parsed = urlparse(value)
        if parsed.scheme != "https" or not parsed.netloc or not value.endswith("/"):
            raise ValueError(
                "conversation endpoints must be absolute HTTPS URLs ending in '/'"
            )
        return value


class ConversationIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    app_name: str = Field(min_length=1, max_length=128)
    user_id: str = Field(min_length=1, max_length=255)


class ConversationCapabilities(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str
    conversation_id: str = Field(min_length=1)
    job_id: str = Field(min_length=1)
    token: str = Field(min_length=1)
    fence: str = Field(min_length=1)
    expires_at: datetime
    identity: ConversationIdentity
    turn_context: dict[str, Any]
    endpoints: ConversationEndpoints

    @model_validator(mode="after")
    def _valid(self) -> ConversationCapabilities:
        if self.schema_version != CONVERSATION_SCHEMA_VERSION:
            raise ValueError(f"unsupported schema_version: {self.schema_version}")
        if self.expires_at <= datetime.now(timezone.utc):
            raise ValueError("conversation capability is expired")
        for endpoint in self.endpoints.model_dump().values():
            if endpoint and self.conversation_id not in urlparse(endpoint).path.split("/"):
                raise ValueError(
                    "conversation endpoint is bound to another conversation"
                )
        return self

    def auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "X-Harness-Conversation-Fence": self.fence,
        }


def load_conversation_capabilities(
    path: str | Path = DEFAULT_CAPABILITIES_PATH,
    *,
    unlink: bool = True,
) -> ConversationCapabilities:
    target = Path(path)
    try:
        body = json.loads(target.read_text(encoding="utf-8"))
        capabilities = ConversationCapabilities.model_validate(body)
    except (OSError, ValueError) as exc:
        raise ConversationTransportError(
            f"conversation capability could not be loaded: {type(exc).__name__}"
        ) from exc
    if unlink:
        try:
            target.unlink()
        except OSError:
            pass
    return capabilities


FAILED_SCENARIOS_LIMIT = 200


class ConversationClient:
    def __init__(
        self,
        capabilities: ConversationCapabilities,
        *,
        transport: Transport | None = None,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self.capabilities = capabilities
        self.transport = transport or RequestsTransport()
        self._rng = rng
        self.command_watermark = int(
            capabilities.turn_context.get("command_watermark") or 0
        )
        self.event_watermark = int(
            capabilities.turn_context.get("event_watermark") or 0
        )
        self.turn_context = dict(capabilities.turn_context)
        self._emit_lock = asyncio.Lock()
        self._pending_event: dict[str, Any] | None = None
        # Why the platform refused the lease; once set, no request leaves this client.
        self._lease_ended: str | None = None
        self._last_checkpoint_digest: str | None = None
        self._last_checkpoint_response: dict[str, Any] | None = None

    def _refuse_if_lease_ended(self) -> None:
        if self._lease_ended is not None:
            raise ConversationLeaseEnded(self._lease_ended, status=401)

    def _end_lease(self, message: str) -> ConversationLeaseEnded:
        if self._lease_ended is None:
            self._lease_ended = message
            logger.warning(
                "the platform refused this conversation's lease, sending no more requests: %s",
                message,
            )
        return ConversationLeaseEnded(message, status=401)

    async def commands(self) -> list[dict[str, Any]]:
        separator = "&" if "?" in self.capabilities.endpoints.commands else "?"
        url = (
            f"{self.capabilities.endpoints.commands}{separator}"
            f"after={self.command_watermark}"
        )
        body = await self._request("GET", url)
        if isinstance(body.get("turn_context"), dict):
            self.turn_context = body["turn_context"]
        return list(body.get("commands") or [])

    def _build_event(
        self,
        *,
        sequence: int,
        kind: str,
        payload: dict[str, Any] | None = None,
        message_id: str | None = None,
        stage: str = "",
        invocation_id: str | None = None,
        function_call_id: str | None = None,
    ) -> dict[str, Any]:
        # Provider IDs may include long signed metadata. Only the correlation key
        # crosses this channel; the SDK retains the original ID for tool replies.
        if function_call_id and len(function_call_id) > 255:
            function_call_id = "call-" + hashlib.sha256(
                function_call_id.encode("utf-8")
            ).hexdigest()
        event: dict[str, Any] = {
            "schema_version": EVENT_SCHEMA_VERSION,
            "event_id": f"ce-{uuid.uuid4().hex}",
            "conversation_id": self.capabilities.conversation_id,
            "sequence": sequence,
            "kind": kind,
            "message_id": message_id,
            "stage": stage,
            "invocation_id": invocation_id,
            "function_call_id": function_call_id,
            "emitted_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "payload": _display_payload(payload or {}),
        }
        event["digest"] = _canonical_digest(event)
        return event

    async def emit_batch(
        self,
        events: Sequence[Mapping[str, Any]],
        *,
        acknowledge_through: int | None = None,
    ) -> list[dict[str, Any]]:
        if not events:
            return []
        sent: list[dict[str, Any]] = []
        async with self._emit_lock:
            if self._pending_event is not None:
                # A lost acknowledgement can follow a committed write. Retry the
                # identical ID and digest before assigning another sequence.
                await self._send_pending_event()
            for start in range(0, len(events), _MAX_EVENT_BATCH_SIZE):
                chunk = events[start : start + _MAX_EVENT_BATCH_SIZE]
                base_seq = self.event_watermark + 1
                built = [
                    self._build_event(
                        sequence=base_seq + idx,
                        kind=str(spec["kind"]),
                        payload=spec.get("payload"),
                        message_id=spec.get("message_id"),
                        stage=str(spec.get("stage") or ""),
                        invocation_id=spec.get("invocation_id"),
                        function_call_id=spec.get("function_call_id"),
                    )
                    for idx, spec in enumerate(chunk)
                ]
                acknowledged = (
                    self.command_watermark
                    if acknowledge_through is None
                    else acknowledge_through
                )
                self._pending_event = {
                    "schema_version": EVENT_SCHEMA_VERSION,
                    "acknowledged_through": acknowledged,
                    "events": built,
                }
                try:
                    await self._send_pending_event()
                except _RejectedRequest:
                    if len(chunk) == 1:
                        raise
                    # A multi-event batch may be rejected because of one oversized or invalid
                    # event (e.g. a large tool_result bundled with a coalesced assistant_delta).
                    # Resend each event individually so valid events are not dropped.
                    first_rejection: _RejectedRequest | None = None
                    for spec in chunk:
                        single = self._build_event(
                            sequence=self.event_watermark + 1,
                            kind=str(spec["kind"]),
                            payload=spec.get("payload"),
                            message_id=spec.get("message_id"),
                            stage=str(spec.get("stage") or ""),
                            invocation_id=spec.get("invocation_id"),
                            function_call_id=spec.get("function_call_id"),
                        )
                        self._pending_event = {
                            "schema_version": EVENT_SCHEMA_VERSION,
                            "acknowledged_through": acknowledged,
                            "events": [single],
                        }
                        try:
                            await self._send_pending_event()
                        except _RejectedRequest as exc:
                            if first_rejection is None:
                                first_rejection = exc
                        else:
                            sent.append(single)
                    if first_rejection is not None:
                        raise first_rejection
                    continue
                sent.extend(built)
        return sent

    async def emit(
        self,
        kind: str,
        *,
        payload: dict[str, Any] | None = None,
        message_id: str | None = None,
        stage: str = "",
        invocation_id: str | None = None,
        function_call_id: str | None = None,
        acknowledge_through: int | None = None,
    ) -> dict[str, Any]:
        sent = await self.emit_batch(
            [
                {
                    "kind": kind,
                    "payload": payload,
                    "message_id": message_id,
                    "stage": stage,
                    "invocation_id": invocation_id,
                    "function_call_id": function_call_id,
                }
            ],
            acknowledge_through=acknowledge_through,
        )
        return sent[0]

    async def _send_pending_event(self) -> None:
        pending = self._pending_event
        assert pending is not None
        try:
            body = await self._request("POST", self.capabilities.endpoints.events, json_body=pending)
        except _RejectedRequest:
            self._pending_event = None
            raise
        self.event_watermark = int(body["acked_through_sequence"])
        self.command_watermark = max(self.command_watermark, pending["acknowledged_through"])
        self._pending_event = None

    async def checkpoint(
        self, workspace: Path, *, skip_if_unchanged: bool = False
    ) -> dict[str, Any]:
        self._refuse_if_lease_ended()
        spooled: tempfile.SpooledTemporaryFile[bytes] | None = None
        body_bytes: bytes | None = None
        try:
            if _workspace_archive is _default_workspace_archive:
                spooled, digest, size = await asyncio.to_thread(
                    _workspace_archive_file, workspace
                )
            else:
                body_bytes = await asyncio.to_thread(_workspace_archive, workspace)
                digest = "sha256:" + hashlib.sha256(body_bytes).hexdigest()
                size = len(body_bytes)
            # Packing can take a while; another call may have been refused meanwhile.
            self._refuse_if_lease_ended()
            if (
                skip_if_unchanged
                and digest == self._last_checkpoint_digest
                and self._last_checkpoint_response is not None
            ):
                return dict(self._last_checkpoint_response)
            stream_upload = (
                spooled is not None
                and size > 0
                and isinstance(self.transport, RequestsTransport)
            )
            if spooled is not None and not stream_upload:
                spooled.seek(0)
                body_bytes = spooled.read()
            headers = {
                **self.capabilities.auth_headers(),
                "Content-Type": "application/gzip",
                "X-Workspace-Digest": digest,
                "X-Workspace-Size": str(size),
            }
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _UNAVAILABLE_BUDGET_SECONDS
            attempt = 0
            last_error = "workspace checkpoint remained unavailable"
            while True:
                self._refuse_if_lease_ended()
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise ConversationTransportError(last_error)
                payload: bytes | _FixedLengthStream
                if stream_upload:
                    assert spooled is not None
                    # Wrap the seeked SpooledTemporaryFile with explicit __len__ and no fileno()
                    # so requests computes Content-Length without forcing an in-memory spool onto
                    # disk and without emitting Transfer-Encoding: chunked (RFC 9112 §6.1).
                    spooled.seek(0)
                    payload = _FixedLengthStream(spooled, size)
                else:
                    assert body_bytes is not None
                    payload = body_bytes
                try:
                    response = await asyncio.to_thread(
                        self.transport.request,
                        "PUT",
                        self.capabilities.endpoints.workspace,
                        headers=headers,
                        data=payload,
                        timeout=min(120.0, remaining),
                    )
                except TransportError as exc:
                    response = None
                    last_error = f"workspace checkpoint transport error: {exc}"
                if (
                    response is not None
                    and response.status_code == 200
                    and response.body is not None
                ):
                    self._last_checkpoint_digest = digest
                    self._last_checkpoint_response = response.body
                    return response.body
                if response is not None:
                    if response.status_code == 401:
                        raise self._end_lease("workspace checkpoint returned HTTP 401")
                    last_error = (
                        f"workspace checkpoint returned HTTP {response.status_code}"
                    )
                    if response.status_code in {400, 403, 404, 409, 413, 422}:
                        raise ConversationTransportError(last_error)
                attempt += 1
                if attempt >= _CHECKPOINT_MAX_ATTEMPTS:
                    raise ConversationTransportError(last_error)
                retry_after = (
                    _parse_retry_after(getattr(response, "headers", None))
                    if response is not None and response.status_code in {429, 503}
                    else None
                )
                if retry_after is not None:
                    delay = min(retry_after, _MAX_BACKOFF_SECONDS)
                else:
                    delay = compute_backoff_seconds(
                        attempt,
                        initial_backoff_seconds=_INITIAL_BACKOFF_SECONDS,
                        max_backoff_seconds=_MAX_BACKOFF_SECONDS,
                        rng=self._rng,
                    )
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise ConversationTransportError(last_error)
                await asyncio.sleep(min(delay, remaining))
        finally:
            if spooled is not None:
                spooled.close()

    async def rerun(self, workspace: Path) -> dict[str, Any]:
        await self.checkpoint(workspace)
        return await self._request(
            "POST",
            self.capabilities.endpoints.rerun,
            json_body={},
        )

    async def run_status(self) -> dict[str, Any]:
        return await self._request(
            "GET",
            self.capabilities.endpoints.run_status,
        )

    async def scenarios(self, query: dict[str, Any]) -> dict[str, Any]:
        return await self._platform("scenarios", query)

    async def publish(self, digest: str, *, failed_scenarios: list[dict[str, str]] | None = None) -> dict[str, Any]:
        """Publish a checkpoint. `failed_scenarios` ({scenario_key, reason}) names cases left out of the
        seal because a run could not load them; sent only when there are any, at most the platform's
        200 so a larger set never refuses the whole save."""
        body: dict[str, Any] = {"digest": digest}
        if failed_scenarios:
            body["failed_scenarios"] = list(failed_scenarios)[:FAILED_SCENARIOS_LIMIT]
        return await self._platform("publish", body)

    async def runs(self, run_id: str = "", limit: int = 10) -> dict[str, Any]:
        return await self._platform(
            "runs", {"run_id": run_id, "limit": limit} if run_id else {"limit": limit}
        )

    async def start_run(
        self, numbers: list[int], ranges: list[dict[str, int]], trials: int
    ) -> dict[str, Any]:
        # One id for every retry of this call, so a lost response never starts a second run.
        return await self._platform(
            "run_start",
            {"numbers": numbers, "ranges": ranges, "trials": trials, "operation_id": uuid.uuid4().hex},
        )

    async def overview(self) -> dict[str, Any]:
        return await self._platform("overview", {})

    async def _platform(self, endpoint: str, body: dict[str, Any]) -> dict[str, Any]:
        url = getattr(self.capabilities.endpoints, endpoint)
        if not url:
            raise ConversationTransportError(
                f"this platform does not offer the {endpoint} endpoint"
            )
        return await self._request("POST", url, json_body=body)

    async def adjust(
        self, instruction: str, target_stage: str = "", scenario_delta: int = 0
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            self.capabilities.endpoints.adjust,
            json_body={
                "instruction": instruction,
                "client_request_id": f"conversation-{uuid.uuid4().hex}",
                **({"target_stage": target_stage} if target_stage else {}),
                **({"scenario_delta": scenario_delta} if scenario_delta > 0 else {}),
            },
        )

    async def load_session(self, key: dict[str, Any]) -> dict[str, Any]:
        query = urlencode(
            {
                "project_key": str(key["project_key"]),
                "session_id": str(key["session_id"]),
                "subpath": str(key.get("subpath") or ""),
            }
        )
        return await self._request(
            "GET",
            f"{self.capabilities.endpoints.session_store}?{query}",
        )

    async def append_session(
        self,
        key: dict[str, Any],
        entries: list[dict[str, Any]],
    ) -> None:
        await self._request(
            "POST",
            self.capabilities.endpoints.session_store_append,
            json_body={
                "project_key": str(key["project_key"]),
                "session_id": str(key["session_id"]),
                "subpath": str(key.get("subpath") or ""),
                "entries": entries,
            },
        )

    async def _request(
        self,
        method: str,
        url: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _UNAVAILABLE_BUDGET_SECONDS
        attempt = 0
        while True:
            # Checked on every pass: another call may have been refused while this one waited.
            self._refuse_if_lease_ended()
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise ConversationTransportError("conversation endpoint remained unavailable")
            try:
                response = await asyncio.to_thread(
                    self.transport.request,
                    method,
                    url,
                    headers=self.capabilities.auth_headers(),
                    json_body=json_body,
                    timeout=min(35.0, remaining),
                )
            except TransportError:
                response = None
            if (
                response is not None
                and response.status_code == 200
                and response.body is not None
            ):
                return response.body
            if response is not None and response.status_code in {
                400,
                401,
                403,
                404,
                409,
                413,
                422,
            }:
                said = (
                    response.body.get("message") or response.body.get("detail") or ""
                    if isinstance(response.body, dict)
                    else ""
                )
                message = (
                    f"conversation endpoint returned HTTP {response.status_code}"
                    + (f": {said}" if said else "")
                )
                if response.status_code == 401:
                    raise self._end_lease(message)
                raise _RejectedRequest(message, status=response.status_code)
            attempt += 1
            retry_after = (
                _parse_retry_after(getattr(response, "headers", None))
                if response is not None and response.status_code in {429, 503}
                else None
            )
            if retry_after is not None:
                delay = min(retry_after, _MAX_BACKOFF_SECONDS)
            else:
                delay = compute_backoff_seconds(
                    attempt,
                    initial_backoff_seconds=_INITIAL_BACKOFF_SECONDS,
                    max_backoff_seconds=_MAX_BACKOFF_SECONDS,
                    rng=self._rng,
                )
            if loop.time() + delay > deadline:
                status = response.status_code if response is not None else "unreachable"
                raise ConversationTransportError(
                    f"conversation endpoint remained unavailable ({status})"
                )
            await asyncio.sleep(delay)


PENDING_QUESTION = ".futureagi-pending-question.json"


def cleaned_pending_question(body: dict[str, Any]) -> dict[str, Any]:
    """The pending question as it may leave the sandbox: its words cleaned, its id as it is."""
    return {
        **body,
        "question": redact_strings(body.get("question")),
        "options": redact_strings(body.get("options")),
    }


# The lines of a transcript that point at another line by its uuid.
_UUID_POINTERS = (
    "parentUuid",
    "logicalParentUuid",
    "leafUuid",
    "sourceToolAssistantUUID",
    "messageId",
    "afterUuid",
)
_THINKING = frozenset({"thinking", "redacted_thinking"})
# What a CLI from 2.1.316 on writes before each request. None has a uuid, and the blob is a
# second copy of an API message, thinking included.
_REQUEST_REPLAY = frozenset({"api-request", "api-request-shape", "api-request-blob"})


class PlatformSessionStore:
    """Claude Agent SDK transcript storage over the scoped outbound channel.

    What `append` stores is cleaned, and a resumed session reads it back: the SDK treats a line
    as an opaque blob, but the CLI it resumes with follows uuid pointers from line to line, so a
    line that is dropped leaves its pointers resolved to the nearest line that stays.
    """

    def __init__(self, client: ConversationClient) -> None:
        self._client = client
        # uuid of each dropped line -> its parent's uuid. Kept across calls: a later batch can point
        # at a line dropped in an earlier one.
        self._dropped: dict[str, str | None] = {}

    async def append(
        self,
        key: dict[str, Any],
        entries: list[dict[str, Any]],
    ) -> None:
        cleaned = self._clean(entries)
        if cleaned:
            await self._client.append_session(dict(key), cleaned)

    def _clean(self, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        kept: list[dict[str, Any]] = []
        for original in entries:
            entry = _copy_line(original)
            if not entry.get("uuid") and entry.get("type") in _REQUEST_REPLAY:
                continue
            if _strip_thinking(entry):
                if entry.get("uuid"):
                    self._dropped[entry["uuid"]] = entry.get("parentUuid")
                continue
            kept.append(entry)
        return [
            _clean_entry_or_payload(self._resolve_pointers(entry)) for entry in kept
        ]

    def _resolve(self, value: Any) -> Any:
        """The nearest line at or above `value` that was not dropped (None past the first line)."""
        seen: set[str] = set()
        while isinstance(value, str) and value in self._dropped and value not in seen:
            seen.add(value)
            value = self._dropped[value]
        return value

    def _resolve_pointers(self, entry: dict[str, Any]) -> dict[str, Any]:
        for field in _UUID_POINTERS:
            if entry.get(field) is not None:
                entry[field] = self._resolve(entry[field])
        metadata = entry.get("compactMetadata")
        if isinstance(metadata, dict):
            self._resolve_compaction(metadata)
        return entry

    def _resolve_compaction(self, metadata: dict[str, Any]) -> None:
        """A compaction names the lines it kept. A dropped one leaves that list rather than being
        replaced by its parent: its parent can be a line from before the boundary, which would pull
        it into the kept tail."""
        messages = metadata.get("preservedMessages")
        listed: list[str] = []
        if isinstance(messages, dict):
            for field in ("uuids", "allUuids"):
                if isinstance(messages.get(field), list):
                    messages[field] = [
                        one for one in messages[field] if one not in self._dropped
                    ]
            listed = messages.get("uuids") or []
        segment = metadata.get("preservedSegment")
        if isinstance(segment, dict):
            head = segment.get("headUuid")
            if head in self._dropped:
                segment["headUuid"] = listed[0] if listed else None
            if segment.get("tailUuid") is not None:
                segment["tailUuid"] = self._resolve(segment["tailUuid"])

    async def load(
        self,
        key: dict[str, Any],
    ) -> list[dict[str, Any]] | None:
        body = await self._client.load_session(dict(key))
        entries = body.get("entries")
        if not isinstance(entries, list):
            return None
        # What was stored before the mirror cleaned its lines is still raw. A resume reads the
        # store through here, so the same per-line cleaning (and the same pointer closing, over
        # the whole history in order) runs on the way out; a line already cleaned comes back as
        # it is.
        return self._clean(entries)

    async def list_subkeys(self, key: dict[str, Any]) -> list[str]:
        body = await self._client.load_session(dict(key))
        return [str(value) for value in body.get("subkeys") or []]


def _strip_thinking(entry: dict[str, Any]) -> bool:
    """Remove the line's thinking blocks. True when that leaves it with no blocks at all.

    Editing an earlier turn invalidates the thinking after it, and an enforced account then gets a
    400, so the documented recovery is to send none. A line with an empty content list can't stay:
    the CLI turns it into "[No message content]".
    """
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return False
    blocks = [
        one
        for one in content
        if not (isinstance(one, dict) and one.get("type") in _THINKING)
    ]
    if len(blocks) == len(content):
        return False
    message["content"] = blocks
    return not blocks


def _copy_line(original: dict[str, Any]) -> dict[str, Any]:
    """A copy of a line that nothing downstream shares. A JSON round trip rather than
    copy.deepcopy, which needs twice the stack and fails on a line the cleaner could still read.
    A line too deep even for that is copied field by field, its message key by key and its
    content block by block, so only the part too deep to copy (a tool's input, a result) is
    replaced and the line keeps its message, its other blocks and its uuid pointers."""
    try:
        return json.loads(json.dumps(original))
    except RecursionError:
        return {
            name: _copy_message(value) if name == "message" else _copy_or_gone(value)
            for name, value in original.items()
        }


_GONE = "[redacted]"


def _copy_or_gone(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value))
    except RecursionError:
        return _GONE


def _copy_message(message: Any) -> Any:
    copied = _copy_or_gone(message)
    if copied != _GONE or not isinstance(message, dict):
        return copied
    return {
        field: [_copy_block(block) for block in item]
        if field == "content" and isinstance(item, list)
        else _copy_or_gone(item)
        for field, item in message.items()
    }


def _copy_block(block: Any) -> Any:
    copied = _copy_or_gone(block)
    if copied != _GONE or not isinstance(block, dict):
        return copied
    return {name: _copy_or_gone(value) for name, value in block.items()}


def _clean_entry_or_payload(entry: dict[str, Any]) -> dict[str, Any]:
    """`_clean_entry`, except that a line nested too deep to clean keeps its place with the
    payloads replaced, rather than failing the whole batch: a line left out would leave the lines
    after it pointing at a uuid that was never stored."""
    try:
        return _clean_entry(entry)
    except RecursionError:
        pass
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict) and "input" in block:
            block["input"] = _GONE
    if "toolUseResult" in entry:
        entry["toolUseResult"] = _GONE
    try:
        return _clean_entry(entry)
    except RecursionError:
        # Deep somewhere else: keep the line's scalars, which carry its uuid and pointers, with
        # its text cleaned as on any other line.
        return {
            name: redact_strings(value)
            if isinstance(value, str)
            else value
            if value is None or isinstance(value, (int, float, bool))
            else _GONE
            for name, value in entry.items()
        }


def _clean_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """A tool's arguments and a tool result's fields are keyed by what the model or a tool chose,
    so they get the key mask (a result keeps its token counts). Every other string is text, cleaned
    by what it says; ids, hashes and numbers pass through."""
    cleaned: dict[str, Any] = {}
    for name, value in entry.items():
        if name == "toolUseResult":
            cleaned[name] = _redact(value, name, keep_scalars=True)
        elif name == "message" and isinstance(value, dict):
            cleaned[name] = {
                field: _clean_content(item)
                if field == "content"
                else redact_strings(item)
                for field, item in value.items()
            }
        else:
            cleaned[name] = redact_strings(value)
    return cleaned


def _clean_content(content: Any) -> Any:
    if not isinstance(content, list):
        return redact_strings(content)
    return [
        {
            field: _redact(item, field) if field == "input" else redact_strings(item)
            for field, item in block.items()
        }
        if isinstance(block, dict)
        else redact_strings(block)
        for block in content
    ]


class _CountingHashWriter:
    """Wraps a binary file, hashing every written chunk and enforcing a compressed byte cap."""

    def __init__(
        self, fileobj: tempfile.SpooledTemporaryFile[bytes], *, max_bytes: int
    ) -> None:
        self._fileobj = fileobj
        self._max_bytes = max_bytes
        self._hash = hashlib.sha256()
        self.size = 0

    def write(self, data: bytes | bytearray | memoryview) -> int:
        chunk = bytes(data)
        next_size = self.size + len(chunk)
        if next_size > self._max_bytes:
            logger.warning(
                "workspace checkpoint archive exceeded %d bytes; aborting pack",
                self._max_bytes,
            )
            raise WorkspaceArchiveTooLarge(
                f"workspace checkpoint archive exceeded {self._max_bytes} bytes"
            )
        written = self._fileobj.write(chunk)
        self._hash.update(chunk)
        self.size += len(chunk)
        return written

    def flush(self) -> None:
        self._fileobj.flush()

    def digest(self) -> str:
        return "sha256:" + self._hash.hexdigest()


class _FixedLengthStream:
    """Seekable fixed-length file wrapper without ``fileno()`` so ``requests.utils.super_len``
    reads ``__len__`` directly without triggering ``SpooledTemporaryFile.rollover()``."""

    def __init__(
        self, stream: tempfile.SpooledTemporaryFile[bytes], size: int
    ) -> None:
        self._stream = stream
        self._size = size

    def __len__(self) -> int:
        return self._size

    def read(self, n: int = -1) -> bytes:
        return self._stream.read(n)

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._stream.seek(offset, whence)

    def tell(self) -> int:
        return self._stream.tell()


def _workspace_archive_file(
    workspace: Path, *, max_bytes: int | None = None
) -> tuple[tempfile.SpooledTemporaryFile[bytes], str, int]:
    """The workspace as a spooled gzipped tar, packed again once if a file changed while packed."""
    limit = _MAX_CHECKPOINT_ARCHIVE_BYTES if max_bytes is None else max_bytes
    try:
        return _pack_to_file(workspace, max_bytes=limit)
    except OSError as exc:
        logger.warning(
            "the workspace changed while it was packed, packing it again: %s", exc
        )
        return _pack_to_file(workspace, max_bytes=limit)


def _default_workspace_archive(workspace: Path) -> bytes:
    """The workspace as a gzipped tar, packed again once if a file changed while it was packed.

    A file that shrinks after its size is read fails the pack after its header is written, so the
    file cannot be skipped: the archive would be corrupt. A second failure is left to the next
    checkpoint.
    """
    spooled, _, _ = _workspace_archive_file(workspace)
    try:
        spooled.seek(0)
        return spooled.read()
    finally:
        spooled.close()


_workspace_archive = _default_workspace_archive


# The CLI's own state under the workspace. It holds the transcripts the CLI wrote, raw, and
# the session store above already carries the cleaned ones.
_CLI_STATE = frozenset({".claude", ".claude-coordinator"})
# Transient and tooling directories excluded at any depth (pruned during walk).
_EXCLUDED_DIRS = frozenset(
    {
        *_CLI_STATE,
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
    }
)
_TOP_LEVEL_EXCLUDED_DIRS = frozenset({"outbound-spool", "telemetry"})
# What SQLite writes beside a database while a transaction is open: pages not yet cleaned.
_DATABASE_SIDECARS = ("-journal", "-wal", "-shm")
ADK_DATABASE = ".futureagi-adk.db"
_RAW_STAGING = frozenset(
    name + ".tmp" for name in (PENDING_QUESTION, ADK_DATABASE)
) | frozenset(
    str(Path(name).with_suffix(".tmp")) for name in (PENDING_QUESTION, ADK_DATABASE)
)
_SIGNATURES = frozenset({"thought_signature", "thoughtSignature"})
_STATE_FIELDS = frozenset({"state_delta", "stateDelta"})
_CALL_FIELDS = {
    "function_call": "args",
    "functionCall": "args",
    "function_response": "response",
    "functionResponse": "response",
}


def _clean_adk_event(value: Any, field: str = "") -> Any:
    """One stored ADK event, cleaned: a tool's arguments and a tool's result are keyed by what
    the model or the tool chose, so they get the key mask; every other string is text, cleaned by
    what it says (a compaction summary, an error, a state change). The model's reasoning
    signature is dropped wherever it sits, as the transcript's thinking is."""
    if isinstance(value, dict):
        masked = _CALL_FIELDS.get(field)
        return {
            # State is keyed by names a tool chose, so a state change gets the key mask too.
            name: _redact(item, name)
            if name == masked or name in _STATE_FIELDS
            else _clean_adk_event(item, name)
            for name, item in value.items()
            if name not in _SIGNATURES
        }
    if isinstance(value, list):
        return [_clean_adk_event(item, field) for item in value]
    if isinstance(value, str):
        return redact_strings(value)
    return value


_ADK_TABLES = frozenset(
    {"adk_internal_metadata", "app_states", "events", "sessions", "user_states"}
)


_CUT_OFF_CALL = (
    "cut off: the sandbox restarted before this call was answered; it may already have taken "
    "effect"
)


def _close_cut_off_calls(database: sqlite3.Connection) -> None:
    """Answer each tool call a session's history leaves open, in the copy that is checkpointed.
    A later turn sends the whole history, and a model refuses a call with no response. Calls made
    in one event are answered together, right after it and before the session's next event."""
    columns = [row[1] for row in database.execute("PRAGMA table_info(events)")]
    waiting: dict[
        tuple[str, ...], dict[str, tuple[dict[str, Any], dict[str, Any]]]
    ] = {}
    latest: dict[tuple[str, ...], str] = {}
    # (session, event id) -> when the session's next event was stored.
    followed: dict[tuple[str, ...], str] = {}
    for values in database.execute(
        "SELECT * FROM events ORDER BY timestamp, rowid"
    ).fetchall():
        row = dict(zip(columns, values))
        session = (row["app_name"], row["user_id"], row["session_id"])
        if session in latest:
            followed[(*session, latest[session])] = row["timestamp"]
        latest[session] = row["id"]
        if row["event_data"] is None:
            continue
        content = json.loads(row["event_data"]).get("content") or {}
        calls = waiting.setdefault(session, {})
        for part in content.get("parts") or []:
            if call := part.get("function_call"):
                calls[call.get("id") or ""] = (call, row)
            elif answer := part.get("function_response"):
                calls.pop(answer.get("id") or "", None)
    for session, calls in waiting.items():
        asking: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
        for call, row in calls.values():
            asking.setdefault(row["id"], (row, []))[1].append(call)
        for row, unanswered in asking.values():
            asked = json.loads(row["event_data"])
            event_id = uuid.uuid4().hex
            parts = [
                {
                    "function_response": {
                        **({"id": call["id"]} if call.get("id") else {}),
                        "name": call.get("name"),
                        "response": {"error": _CUT_OFF_CALL},
                    }
                }
                for call in unanswered
            ]
            # The column is how ADK orders what it reads back, in the form SQLAlchemy stores.
            asked_at = datetime.fromisoformat(row["timestamp"])
            gap = timedelta(milliseconds=1)
            if following := followed.get((*session, row["id"])):
                gap = min(gap, (datetime.fromisoformat(following) - asked_at) / 2)
            event = {
                **{key: asked[key] for key in ("author", "branch") if key in asked},
                "id": event_id,
                "invocation_id": row["invocation_id"],
                "timestamp": asked["timestamp"] + gap.total_seconds(),
                "content": {"role": "user", "parts": parts},
            }
            added = {
                **row,
                "id": event_id,
                "timestamp": (asked_at + gap).strftime("%Y-%m-%d %H:%M:%S.%f"),
                "event_data": json.dumps(event),
            }
            database.execute(
                f"INSERT INTO events ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' * len(columns))})",
                [added[column] for column in columns],
            )


def _cleaned_adk_database(path: Path) -> bytes | None:
    """The session database as it may leave the sandbox, or None when it can't be made clean.

    The live file is read through SQLite's backup into memory, so no raw copy touches the disk,
    and written out with VACUUM INTO, so no freed page carries text that was deleted. Its key
    columns are not touched: ADK finds a session by them.
    """
    try:
        source = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=10)
        memory = sqlite3.connect(":memory:")
        try:
            source.backup(memory)
        finally:
            source.close()
        try:
            # VACUUM INTO copies every table, so one the cleaner does not read would carry its
            # text out raw. ADK 2.7.1's schema is exactly these; anything else is left out.
            tables = {
                name
                for (name,) in memory.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            if tables - _ADK_TABLES:
                raise ValueError("a table the cleaner does not know")
            for rowid, data in memory.execute(
                "SELECT rowid, event_data FROM events"
            ).fetchall():
                if data is not None:
                    memory.execute(
                        "UPDATE events SET event_data = ? WHERE rowid = ?",
                        (json.dumps(_clean_adk_event(json.loads(data))), rowid),
                    )
            _close_cut_off_calls(memory)
            # Session state is built from the events' state changes, so a secret cleaned in an
            # event would otherwise sit raw here.
            for table in ("sessions", "app_states", "user_states"):
                for rowid, data in memory.execute(
                    f"SELECT rowid, state FROM {table}"
                ).fetchall():
                    if data is not None:
                        memory.execute(
                            f"UPDATE {table} SET state = ? WHERE rowid = ?",
                            (json.dumps(_redact(json.loads(data))), rowid),
                        )
            memory.commit()
            with tempfile.TemporaryDirectory() as folder:
                target = Path(folder) / "adk.db"
                memory.execute("VACUUM INTO ?", (str(target),))
                return target.read_bytes()
        finally:
            memory.close()
    except (sqlite3.Error, ValueError, OSError, RecursionError) as exc:
        # A damaged file or an unknown schema: left out. SQLite and JSON errors carry no row values.
        logger.warning(
            "the session database was left out of the workspace checkpoint, because it could not "
            "be cleaned (%s); a resumed session opens fresh",
            type(exc).__name__,
            exc_info=True,
        )
        return None
    except Exception:  # noqa: BLE001 - a bug in the cleaner also fails closed, but is not hidden.
        logger.exception(
            "the session database was left out of the workspace checkpoint, because cleaning it "
            "failed unexpectedly; a resumed session opens fresh"
        )
        return None


def _cleaned_pending_question_file(path: Path) -> bytes:
    raw = path.read_bytes()
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return redact_strings(raw.decode("utf-8", "replace")).encode("utf-8")
    return json.dumps(
        cleaned_pending_question(body), sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _add_bytes(archive: tarfile.TarFile, name: str, body: bytes, source: Path) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(body)
    info.mtime = source.stat().st_mtime
    info.mode = 0o644
    archive.addfile(info, io.BytesIO(body))


# Written as they are and replayed as they are, and refused at their writers. A workspace an older
# kit wrote can still hold a credential in one; that file is left out, not cleaned.
_REPLAYED_FILES = frozenset({"actors.json", "simulator_prompt.md"})


def _holds_a_credential(path: Path) -> bool:
    text = path.read_text(encoding="utf-8", errors="replace")
    return credential_in_replayed_file(path.name, text)


def _pack_to_file(
    workspace: Path, *, max_bytes: int | None = None
) -> tuple[tempfile.SpooledTemporaryFile[bytes], str, int]:
    root = workspace.resolve()
    limit = _MAX_CHECKPOINT_ARCHIVE_BYTES if max_bytes is None else max_bytes
    spooled: tempfile.SpooledTemporaryFile[bytes] = tempfile.SpooledTemporaryFile(
        max_size=_CHECKPOINT_SPOOL_BYTES
    )
    writer = _CountingHashWriter(spooled, max_bytes=limit)
    try:
        with (
            gzip.GzipFile(filename="", mode="wb", fileobj=writer, mtime=0) as gz,
            tarfile.open(fileobj=gz, mode="w") as archive,
        ):
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                current = Path(dirpath)
                is_root = current == root
                # Prune transient/tooling/private/symlinked directories before descending.
                kept_dirs: list[str] = []
                for name in sorted(dirnames):
                    if (
                        name in _EXCLUDED_DIRS
                        or name in PRIVATE_SOURCE_FILES
                        or (is_root and name in _TOP_LEVEL_EXCLUDED_DIRS)
                    ):
                        continue
                    candidate = current / name
                    if candidate.is_symlink():
                        continue
                    kept_dirs.append(name)
                dirnames[:] = kept_dirs

                entries = sorted(
                    [(name, True) for name in kept_dirs]
                    + [(name, False) for name in filenames],
                    key=lambda item: item[0],
                )
                for name, is_dir in entries:
                    path = current / name
                    relative = path.relative_to(root)
                    if (
                        not relative.parts
                        or (
                            not is_dir
                            and (
                                name in PRIVATE_SOURCE_FILES
                                or name in _EXCLUDED_DIRS
                                or (
                                    relative.parts[0] in _TOP_LEVEL_EXCLUDED_DIRS
                                )
                                or path.name.endswith(_DATABASE_SIDECARS)
                                or relative.as_posix() in _RAW_STAGING
                                or path.is_symlink()
                            )
                        )
                    ):
                        continue
                    # The model's CLI writes and removes its own files under the workspace while we pack.
                    try:
                        if relative.as_posix() == PENDING_QUESTION and path.is_file():
                            _add_bytes(
                                archive,
                                PENDING_QUESTION,
                                _cleaned_pending_question_file(path),
                                path,
                            )
                        elif (
                            relative.as_posix() in _REPLAYED_FILES
                            and path.is_file()
                            and _holds_a_credential(path)
                        ):
                            logger.warning(
                                "%s was left out of the workspace checkpoint, because it holds a "
                                "credential; rewrite it with a placeholder",
                                relative.as_posix(),
                            )
                        elif relative.as_posix() == ADK_DATABASE and path.is_file():
                            body = _cleaned_adk_database(path)
                            if body is not None:
                                _add_bytes(archive, ADK_DATABASE, body, path)
                        else:
                            archive.add(
                                path, arcname=relative.as_posix(), recursive=False
                            )
                    except FileNotFoundError:
                        continue
    except BaseException:
        spooled.close()
        raise
    spooled.seek(0)
    return spooled, writer.digest(), writer.size


def _pack(workspace: Path) -> bytes:
    spooled, _, _ = _pack_to_file(workspace)
    try:
        spooled.seek(0)
        return spooled.read()
    finally:
        spooled.close()


def _canonical_digest(value: object) -> str:
    body = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(body).hexdigest()
