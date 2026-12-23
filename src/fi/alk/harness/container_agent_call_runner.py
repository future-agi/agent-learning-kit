"""Controller-side HTTP CallRunner for customer container agents running in Sandbox B.

Architecture (two-sandbox isolation / INV-2 by construction):
- Sandbox B runs the customer's pinned OCI image behind E2B's authenticated ingress proxy
  (``allow_public_traffic: False`` + ``E2B-Traffic-Access-Token``) with no ALK bundle or
  ``private/ground_truth`` files.
- Sandbox A (the ALK controller) invokes Sandbox B over HTTPS through
  :class:`ContainerAgentCallRunner`, supporting ``http_alk_invoke``, ``http_multipart``,
  and ``http_json`` contracts while ensuring ``E2B-Traffic-Access-Token`` and sensitive
  custom headers never leak into transcripts, logs, metadata, or error messages.
"""

from __future__ import annotations

import base64
import json
import logging
import mimetypes
import os
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import httpx

from .call_runner import ArtifactUploader, CallRunnerContext
from .container_image.models import AgentContractCandidate, AgentStartupProbeResult
from .hosted_scheduler import CallAborted, CallOutcome, Scenario, World, call_sealed
from .materialized_runner import MediaInput, prepare_scenario_media_input
from .outbound import ArtifactKind, format_rfc3339_millis
from .process_runtime import EnvironmentRuntime
from .world.runtime import Call

logger = logging.getLogger(__name__)

# Alias kept for callers referencing the runner return type by its design-doc name.
CallResult = CallOutcome

CONTAINER_AGENT_URL_ENV = "ALK_CONTAINER_AGENT_URL"
CONTAINER_AGENT_TRAFFIC_TOKEN_ENV = "ALK_CONTAINER_AGENT_TRAFFIC_TOKEN"
CONTAINER_AGENT_CONTRACT_ENV = "ALK_CONTAINER_AGENT_CONTRACT_JSON"
CONTAINER_AGENT_TIMEOUT_ENV = "ALK_CONTAINER_AGENT_TIMEOUT_SECONDS"
TRAFFIC_ACCESS_TOKEN_HEADER = "E2B-Traffic-Access-Token"

DEFAULT_REQUEST_TIMEOUT_SECONDS = 120.0
DEFAULT_READINESS_TIMEOUT_SECONDS = 15.0
DEFAULT_READINESS_POLL_INTERVAL_SECONDS = 0.25

SUPPORTED_HTTP_PROTOCOLS = frozenset(
    {"http_alk_invoke", "http_multipart", "http_json"}
)

_SENSITIVE_HEADER_KEYS = frozenset(
    {
        "e2b-traffic-access-token",
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "api-key",
        "x-auth-token",
    }
)
_E2B_PORT_HOST_RE = re.compile(r"^(\d{1,5})-[a-z0-9][a-z0-9-]*\.e2b\.", re.IGNORECASE)
_DATA_URI_RE = re.compile(
    r"^data:([^;,]+)(?:;[^,]*)?;base64,(.+)$", re.IGNORECASE | re.DOTALL
)
_READINESS_HEALTH_PATHS = ("/health", "/healthz", "/ready")
_RESPONSE_EXCERPT_LIMIT = 400


def _normalize_base_url(raw: str) -> str:
    url = str(raw or "").strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"container agent base_url must be an http(s) URL, got {raw!r}"
        )
    return url


def _normalize_path(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if not cleaned:
        return None
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    return cleaned


def _infer_bound_port(base_url: str, contract_port: int | None = None) -> int | None:
    if isinstance(contract_port, int) and 1 <= contract_port <= 65535:
        return contract_port
    parsed = urlparse(base_url)
    if parsed.port is not None and 1 <= parsed.port <= 65535:
        return parsed.port
    hostname = parsed.hostname or ""
    match = _E2B_PORT_HOST_RE.match(hostname)
    if match:
        port = int(match.group(1))
        if 1 <= port <= 65535:
            return port
    if parsed.scheme == "https":
        return 443
    if parsed.scheme == "http":
        return 80
    return None


def _collect_secrets(
    traffic_access_token: str | None,
    headers: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    secrets: list[str] = []

    def _add(val: str | None) -> None:
        if not val:
            return
        stripped = val.strip()
        if not stripped:
            return
        secrets.append(stripped)
        encoded = quote(stripped, safe="")
        if encoded and encoded != stripped:
            secrets.append(encoded)
        # Also redact bearer token body when an Authorization header uses a scheme prefix.
        parts = stripped.split(None, 1)
        if len(parts) == 2 and parts[0].lower() in ("bearer", "basic", "token"):
            token_part = parts[1].strip()
            if token_part:
                secrets.append(token_part)

    _add(traffic_access_token)
    for key, val in (headers or {}).items():
        lowered = str(key).strip().lower()
        if (
            lowered in _SENSITIVE_HEADER_KEYS
            or "token" in lowered
            or "secret" in lowered
            or "key" in lowered
            or "password" in lowered
        ):
            _add(str(val))

    # Longest-first avoids partial substitution when one secret is a substring of another.
    deduped = sorted(set(secrets), key=len, reverse=True)
    return tuple(deduped)


def _redact_text(text: str, secrets: Sequence[str]) -> str:
    if not text or not secrets:
        return text
    cleaned = text
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def _redact_obj(value: Any, secrets: Sequence[str]) -> Any:
    if not secrets:
        return value
    if isinstance(value, str):
        return _redact_text(value, secrets)
    if isinstance(value, dict):
        return {
            _redact_text(str(k), secrets): _redact_obj(v, secrets)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_obj(item, secrets) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_obj(item, secrets) for item in value)
    return value


@dataclass(frozen=True)
class ContainerAgentContract:
    """Validated HTTP invocation contract for a Sandbox B customer container agent."""

    protocol: str = "http_alk_invoke"
    method: str = "POST"
    path: str | None = None
    port: int | None = None
    field_name: str | None = None
    content_type: str | None = None
    headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        proto = str(self.protocol or "").strip().lower()
        if proto not in SUPPORTED_HTTP_PROTOCOLS:
            raise ValueError(
                f"unsupported container agent protocol {self.protocol!r}; "
                f"expected one of {sorted(SUPPORTED_HTTP_PROTOCOLS)}"
            )
        object.__setattr__(self, "protocol", proto)
        method = str(self.method or "POST").strip().upper() or "POST"
        object.__setattr__(self, "method", method)
        object.__setattr__(self, "path", _normalize_path(self.path))

    @property
    def effective_path(self) -> str:
        if self.path:
            return self.path
        if self.protocol == "http_alk_invoke":
            return "/invoke"
        return "/"

    @property
    def effective_field_name(self) -> str:
        if self.field_name and self.field_name.strip():
            return self.field_name.strip()
        if self.protocol == "http_multipart":
            return "file"
        if self.protocol == "http_json":
            return "media"
        return "messages"

    @property
    def headers_dict(self) -> dict[str, str]:
        return dict(self.headers)

    @classmethod
    def from_raw(
        cls,
        raw: ContainerAgentContract
        | AgentContractCandidate
        | Mapping[str, Any]
        | str
        | None,
    ) -> ContainerAgentContract:
        if raw is None:
            return cls()
        if isinstance(raw, cls):
            return raw
        if isinstance(raw, AgentContractCandidate):
            return cls(
                protocol=raw.protocol,
                method=raw.method or "POST",
                path=raw.path,
                port=raw.port,
                field_name=raw.field_name,
                content_type=raw.content_type,
            )
        if isinstance(raw, str):
            stripped = raw.strip()
            if not stripped:
                return cls()
            parsed = json.loads(stripped)
            if not isinstance(parsed, Mapping):
                raise ValueError("container agent contract JSON must be an object")
            raw = parsed
        if not isinstance(raw, Mapping):
            raise ValueError(
                f"invalid container agent contract type: {type(raw).__name__}"
            )
        raw_headers = raw.get("headers")
        header_pairs: list[tuple[str, str]] = []
        if isinstance(raw_headers, Mapping):
            for k, v in raw_headers.items():
                key = str(k).strip()
                if key and v is not None:
                    header_pairs.append((key, str(v)))
        raw_port = raw.get("port")
        port: int | None = None
        if isinstance(raw_port, int) and not isinstance(raw_port, bool):
            port = raw_port
        return cls(
            protocol=str(raw.get("protocol") or "http_alk_invoke"),
            method=str(raw.get("method") or "POST"),
            path=raw.get("path") if isinstance(raw.get("path"), str) else None,
            port=port,
            field_name=(
                raw.get("field_name") if isinstance(raw.get("field_name"), str) else None
            ),
            content_type=(
                raw.get("content_type")
                if isinstance(raw.get("content_type"), str)
                else None
            ),
            headers=tuple(header_pairs),
        )


@dataclass(frozen=True)
class _ResolvedMedia:
    filename: str
    data: bytes
    mime_type: str


def _guess_extension(mime_type: str) -> str:
    lowered = mime_type.lower().split(";", 1)[0].strip()
    overrides = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
        "application/pdf": ".pdf",
        "audio/wav": ".wav",
        "audio/x-wav": ".wav",
        "audio/mpeg": ".mp3",
        "audio/mp3": ".mp3",
        "audio/ogg": ".ogg",
        "audio/flac": ".flac",
    }
    if lowered in overrides:
        return overrides[lowered]
    guessed = mimetypes.guess_extension(lowered)
    return guessed or ".bin"


def _scenario_fallback_prompt(scenario: Any) -> str:
    presented = getattr(scenario, "presented", None)
    presented_fields = getattr(scenario, "presented_fields", None)
    for candidate in (
        getattr(scenario, "instruction", None),
        getattr(scenario, "prompt", None),
        presented_fields.get("instruction")
        if isinstance(presented_fields, Mapping)
        else None,
        presented.get("situation") if isinstance(presented, Mapping) else None,
        getattr(scenario, "brief", None),
        getattr(scenario, "description", None),
        getattr(scenario, "situation", None),
        getattr(scenario, "goal", None),
        getattr(scenario, "task", None),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return str(getattr(scenario, "scenario_key", "") or "")


def _extract_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, Sequence) and not isinstance(content, (bytes, bytearray)):
        parts: list[str] = []
        for item in content:
            if isinstance(item, Mapping):
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    text = item["text"].strip()
                    if text:
                        parts.append(text)
            elif isinstance(item, str) and item.strip():
                parts.append(item.strip())
        return "\n".join(parts).strip()
    return ""


def _resolve_media_from_entries(
    media_entries: Sequence[Mapping[str, Any]],
) -> _ResolvedMedia | None:
    for entry in media_entries:
        raw_path = entry.get("path")
        mime = str(entry.get("mime") or entry.get("mime_type") or "").strip()
        if isinstance(raw_path, (str, Path)) and str(raw_path).strip():
            p = Path(raw_path)
            if p.is_file():
                data = p.read_bytes()
                resolved_mime = (
                    mime
                    or mimetypes.guess_type(p.name)[0]
                    or "application/octet-stream"
                )
                return _ResolvedMedia(
                    filename=p.name,
                    data=data,
                    mime_type=resolved_mime,
                )
        raw_bytes = entry.get("data")
        if isinstance(raw_bytes, (bytes, bytearray)):
            resolved_mime = mime or "application/octet-stream"
            filename = str(
                entry.get("filename") or f"media{_guess_extension(resolved_mime)}"
            )
            return _ResolvedMedia(
                filename=filename,
                data=bytes(raw_bytes),
                mime_type=resolved_mime,
            )
    return None


def _resolve_media_from_content_parts(content: Any) -> _ResolvedMedia | None:
    if not isinstance(content, Sequence) or isinstance(content, (str, bytes, bytearray)):
        return None
    for part in content:
        if not isinstance(part, Mapping):
            continue
        part_type = str(part.get("type") or "").strip().lower()
        if part_type == "image_url":
            image_obj = part.get("image_url")
            url = (
                image_obj.get("url")
                if isinstance(image_obj, Mapping)
                else (image_obj if isinstance(image_obj, str) else None)
            )
            if isinstance(url, str):
                match = _DATA_URI_RE.match(url.strip())
                if match:
                    mime_type = match.group(1).strip().lower()
                    b64_data = match.group(2).strip()
                    try:
                        raw = base64.b64decode(b64_data)
                    except ValueError:
                        continue
                    return _ResolvedMedia(
                        filename=f"media{_guess_extension(mime_type)}",
                        data=raw,
                        mime_type=mime_type,
                    )
        elif part_type == "input_audio":
            audio_obj = part.get("input_audio")
            if isinstance(audio_obj, Mapping):
                b64_data = audio_obj.get("data")
                fmt = str(audio_obj.get("format") or "wav").strip().lower() or "wav"
                if isinstance(b64_data, str) and b64_data.strip():
                    try:
                        raw = base64.b64decode(b64_data.strip())
                    except ValueError:
                        continue
                    mime_type = f"audio/{fmt}"
                    return _ResolvedMedia(
                        filename=f"media.{fmt}",
                        data=raw,
                        mime_type=mime_type,
                    )
    return None


def _build_content_parts_from_media(
    prompt: str, media: _ResolvedMedia
) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    if prompt:
        parts.append({"type": "text", "text": prompt})
    encoded = base64.b64encode(media.data).decode("ascii")
    if media.mime_type.startswith("audio/"):
        fmt = media.mime_type.split("/", 1)[1].split(";", 1)[0].strip() or "wav"
        parts.append(
            {
                "type": "input_audio",
                "input_audio": {"data": encoded, "format": fmt},
            }
        )
    else:
        parts.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{media.mime_type};base64,{encoded}"},
            }
        )
    return parts


def _normalize_media_input(
    scenario: Any,
    runtime: EnvironmentRuntime | None,
    media_input: Any,
    context: CallRunnerContext | None,
) -> tuple[str, str | list[dict[str, Any]], str, list[dict[str, Any]], _ResolvedMedia | None]:
    raw_mi = media_input
    if raw_mi is None and runtime is not None and isinstance(runtime.metadata, Mapping):
        raw_mi = runtime.metadata.get("media_input")
    if raw_mi is None and context is not None and context.bundle_dir is not None:
        source_key = (
            getattr(scenario, "source_scenario_key", None)
            or getattr(scenario, "scenario_key", None)
        )
        if isinstance(source_key, str) and source_key.strip():
            try:
                raw_mi = prepare_scenario_media_input(
                    context.bundle_dir,
                    context.work_directory,
                    source_key,
                    world_index=getattr(runtime, "world_index", None),
                )
            except Exception:  # noqa: BLE001 - non-materialized scenarios have no media
                raw_mi = None

    content: Any = None
    transcript_text = ""
    media_entries: list[dict[str, Any]] = []

    if isinstance(raw_mi, MediaInput):
        content = raw_mi.content
        transcript_text = raw_mi.transcript_text
        media_entries = [dict(item) for item in raw_mi.media]
    elif isinstance(raw_mi, Mapping):
        content = raw_mi.get("content")
        transcript_text = str(raw_mi.get("transcript_text") or "")
        raw_media = raw_mi.get("media")
        if isinstance(raw_media, Mapping):
            media_entries = [dict(raw_media)]
        elif isinstance(raw_media, Sequence) and not isinstance(
            raw_media, (str, bytes, bytearray)
        ):
            media_entries = [dict(m) for m in raw_media if isinstance(m, Mapping)]

    prompt = _extract_text_from_content(content)
    if not prompt:
        prompt = _scenario_fallback_prompt(scenario)

    primary_media = _resolve_media_from_entries(media_entries)
    if primary_media is None:
        primary_media = _resolve_media_from_content_parts(content)

    if isinstance(content, list):
        user_content: str | list[dict[str, Any]] = content
    elif primary_media is not None:
        user_content = _build_content_parts_from_media(prompt, primary_media)
    else:
        user_content = prompt

    if not transcript_text:
        if primary_media is not None:
            transcript_text = (
                f"[Attached {primary_media.mime_type}: {primary_media.filename}]\n\n{prompt}"
                if prompt
                else f"[Attached {primary_media.mime_type}: {primary_media.filename}]"
            )
        else:
            transcript_text = prompt

    return prompt, user_content, transcript_text, media_entries, primary_media


def _extract_text_from_message_obj(msg: Any) -> str:
    if isinstance(msg, str):
        return msg
    if not isinstance(msg, Mapping):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return _extract_text_from_content(content)
    if content is not None:
        return json.dumps(content, ensure_ascii=False, sort_keys=True)
    return ""


def extract_assistant_text(response: httpx.Response) -> tuple[str, dict[str, Any] | None]:
    """Extract clean assistant text and optional usage metadata from an HTTP response.

    Accepts ``{"reply": ...}``, ``{"text": ...}``, ``{"output": ...}``,
    ``{"answer": ...}``, ``{"messages": [...]}``, OpenAI ``{"choices": [...]}``,
    arbitrary JSON objects (serialized cleanly for structured verifiers like
    ``document_fields``/``spoken_entities``), or plain text.
    """
    raw_text = response.text or ""
    parsed: Any = None
    is_json = False
    stripped = raw_text.strip()
    content_type = (response.headers.get("content-type") or "").lower()
    if stripped and (
        "json" in content_type
        or stripped.startswith("{")
        or stripped.startswith("[")
        or stripped.startswith('"')
    ):
        try:
            parsed = response.json()
            is_json = True
        except ValueError:
            is_json = False

    if not is_json:
        return raw_text, None

    extra_metrics: dict[str, Any] | None = None
    if isinstance(parsed, Mapping):
        metrics: dict[str, Any] = {}
        if isinstance(parsed.get("usage"), Mapping):
            metrics["usage"] = dict(parsed["usage"])
        if isinstance(parsed.get("metrics"), Mapping):
            metrics["metrics"] = dict(parsed["metrics"])
        for num_key in ("latency_ms", "duration_ms", "tokens", "cost_cents"):
            val = parsed.get(num_key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                metrics[num_key] = val
        if isinstance(parsed.get("model"), str) and parsed["model"].strip():
            metrics["model"] = parsed["model"].strip()
        if metrics:
            extra_metrics = metrics

        for key in ("reply", "text", "output", "answer", "response"):
            if key in parsed and parsed[key] is not None:
                val = parsed[key]
                if isinstance(val, str):
                    return val, extra_metrics
                return json.dumps(val, ensure_ascii=False, sort_keys=True), extra_metrics

        raw_messages = parsed.get("messages")
        if isinstance(raw_messages, list) and raw_messages:
            assistant_msgs = [
                m
                for m in raw_messages
                if isinstance(m, Mapping)
                and str(m.get("role") or "").strip().lower() in ("assistant", "agent")
            ]
            chosen = assistant_msgs[-1] if assistant_msgs else raw_messages[-1]
            extracted = _extract_text_from_message_obj(chosen)
            if extracted:
                return extracted, extra_metrics

        raw_choices = parsed.get("choices")
        if isinstance(raw_choices, list) and raw_choices:
            last_choice = raw_choices[-1]
            if isinstance(last_choice, Mapping):
                if isinstance(last_choice.get("message"), Mapping):
                    extracted = _extract_text_from_message_obj(last_choice["message"])
                    if extracted:
                        return extracted, extra_metrics
                if isinstance(last_choice.get("text"), str):
                    return last_choice["text"], extra_metrics

        return json.dumps(parsed, ensure_ascii=False, sort_keys=True), extra_metrics

    if isinstance(parsed, str):
        return parsed, None
    return json.dumps(parsed, ensure_ascii=False), None


def _build_request_headers(
    contract: ContainerAgentContract,
    traffic_access_token: str | None,
    *,
    strip_content_type: bool = False,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, val in contract.headers:
        lowered = key.lower()
        if lowered == TRAFFIC_ACCESS_TOKEN_HEADER.lower():
            continue
        if strip_content_type and lowered == "content-type":
            continue
        headers[key] = val
    if traffic_access_token:
        headers[TRAFFIC_ACCESS_TOKEN_HEADER] = traffic_access_token
    return headers


class ContainerAgentCallRunner:
    """``CallRunner``-compatible runner invoking a customer container in Sandbox B over HTTPS."""

    sends_fixture = False
    stops_at_turn_boundary = True

    def __init__(
        self,
        base_url: str,
        *,
        traffic_access_token: str | None = None,
        contract: ContainerAgentContract
        | AgentContractCandidate
        | Mapping[str, Any]
        | str
        | None = None,
        adapter: ArtifactUploader | None = None,
        context: CallRunnerContext | None = None,
        timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = _normalize_base_url(base_url)
        self._traffic_access_token = (
            str(traffic_access_token).strip()
            if traffic_access_token is not None and str(traffic_access_token).strip()
            else None
        )
        self._contract = ContainerAgentContract.from_raw(contract)
        self._adapter = adapter
        self._context = context
        self._timeout_seconds = max(1.0, float(timeout_seconds))
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._secrets = _collect_secrets(
            self._traffic_access_token, self._contract.headers_dict
        )

    def __repr__(self) -> str:
        return (
            f"ContainerAgentCallRunner(base_url={self._base_url!r}, "
            f"protocol={self._contract.protocol!r}, "
            f"path={self._contract.effective_path!r}, "
            f"has_traffic_token={self._traffic_access_token is not None})"
        )

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def contract(self) -> ContainerAgentContract:
        return self._contract

    @classmethod
    def from_env(
        cls,
        *,
        adapter: ArtifactUploader | None = None,
        context: CallRunnerContext | None = None,
        environ: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> ContainerAgentCallRunner:
        env = environ if environ is not None else os.environ
        meta_container: Mapping[str, Any] = {}
        if context is not None:
            raw_meta = getattr(context.job, "metadata", None)
            if isinstance(raw_meta, Mapping) and isinstance(
                raw_meta.get("container_agent"), Mapping
            ):
                meta_container = raw_meta["container_agent"]

        base_url = (
            str(env.get(CONTAINER_AGENT_URL_ENV) or "").strip()
            or str(meta_container.get("base_url") or meta_container.get("url") or "").strip()
        )
        if not base_url:
            raise ValueError(
                f"{CONTAINER_AGENT_URL_ENV} is required for ContainerAgentCallRunner"
            )

        traffic_token = str(env.get(CONTAINER_AGENT_TRAFFIC_TOKEN_ENV) or "").strip() or None

        raw_contract: Any = env.get(CONTAINER_AGENT_CONTRACT_ENV)
        if not raw_contract:
            raw_contract = meta_container.get("contract")

        timeout_s = DEFAULT_REQUEST_TIMEOUT_SECONDS
        raw_timeout = str(env.get(CONTAINER_AGENT_TIMEOUT_ENV) or "").strip()
        if raw_timeout:
            try:
                parsed_timeout = float(raw_timeout)
                if parsed_timeout > 0:
                    timeout_s = parsed_timeout
            except ValueError:
                pass

        return cls(
            base_url=base_url,
            traffic_access_token=traffic_token,
            contract=raw_contract,
            adapter=adapter,
            context=context,
            timeout_seconds=timeout_s,
            transport=transport,
        )

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            kwargs: dict[str, Any] = {
                "timeout": httpx.Timeout(self._timeout_seconds),
                "follow_redirects": False,
            }
            if self._transport is not None:
                kwargs["transport"] = self._transport
            self._client = httpx.AsyncClient(**kwargs)
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    def _endpoint_url(self) -> str:
        return urljoin(self._base_url + "/", self._contract.effective_path.lstrip("/"))

    def _build_request(
        self,
        *,
        scenario_key: str,
        thread_id: str,
        prompt: str,
        user_content: str | list[dict[str, Any]],
        media_entries: list[dict[str, Any]],
        primary_media: _ResolvedMedia | None,
    ) -> tuple[str, str, dict[str, str], dict[str, Any]]:
        url = self._endpoint_url()
        method = self._contract.method
        protocol = self._contract.protocol
        request_kwargs: dict[str, Any] = {}

        if protocol == "http_alk_invoke":
            headers = _build_request_headers(
                self._contract, self._traffic_access_token
            )
            metadata: dict[str, Any] = {"scenario_key": scenario_key}
            if media_entries:
                metadata["media"] = media_entries
            request_kwargs["json"] = {
                "thread_id": thread_id,
                "messages": [{"role": "user", "content": user_content}],
                "metadata": metadata,
            }
        elif protocol == "http_multipart":
            headers = _build_request_headers(
                self._contract,
                self._traffic_access_token,
                strip_content_type=True,
            )
            field_name = self._contract.effective_field_name
            if primary_media is not None:
                request_kwargs["files"] = {
                    field_name: (
                        primary_media.filename,
                        primary_media.data,
                        primary_media.mime_type,
                    )
                }
            if prompt:
                request_kwargs["data"] = {"prompt": prompt}
            elif primary_media is None:
                request_kwargs["data"] = {"prompt": ""}
        else:  # http_json
            headers = _build_request_headers(
                self._contract, self._traffic_access_token
            )
            field_name = self._contract.effective_field_name
            body: dict[str, Any] = {}
            if primary_media is not None:
                encoded = base64.b64encode(primary_media.data).decode("ascii")
                if field_name == "image_url":
                    body[field_name] = f"data:{primary_media.mime_type};base64,{encoded}"
                else:
                    body[field_name] = encoded
                body["mime_type"] = primary_media.mime_type
            if prompt:
                body["prompt"] = prompt
            request_kwargs["json"] = body

        return method, url, headers, request_kwargs

    async def run(
        self,
        scenario: Scenario,
        runtime: EnvironmentRuntime,
        *,
        world: World | None = None,
        media_input: Any = None,
    ) -> CallOutcome:
        started = datetime.now(timezone.utc)
        t0 = time.monotonic()
        scenario_key = str(getattr(scenario, "scenario_key", "") or "scenario")
        thread_id = str(getattr(scenario, "scenario_id", "") or "") or (
            f"{scenario_key}-{uuid.uuid4().hex[:8]}"
        )

        prompt, user_content, user_transcript_text, media_entries, primary_media = (
            _normalize_media_input(scenario, runtime, media_input, self._context)
        )
        method, url, headers, request_kwargs = self._build_request(
            scenario_key=scenario_key,
            thread_id=thread_id,
            prompt=prompt,
            user_content=user_content,
            media_entries=media_entries,
            primary_media=primary_media,
        )

        client = self._get_client()
        try:
            response = await client.request(
                method,
                url,
                headers=headers,
                **request_kwargs,
            )
        except httpx.TimeoutException as exc:
            ended = datetime.now(timezone.utc)
            elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
            partial = CallOutcome(
                calls=(),
                turns=0,
                started_at=format_rfc3339_millis(started),
                ended_at=format_rfc3339_millis(ended),
                duration_ms=elapsed_ms,
                stop_reason="timeout",
                evidence_collected=True,
            )
            detail = _redact_text(
                f"container agent timed out calling {url}: {exc}", self._secrets
            )
            raise CallAborted(detail, partial=partial, code="target_timeout") from exc
        except httpx.HTTPError as exc:
            ended = datetime.now(timezone.utc)
            elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
            partial = CallOutcome(
                calls=(),
                turns=0,
                started_at=format_rfc3339_millis(started),
                ended_at=format_rfc3339_millis(ended),
                duration_ms=elapsed_ms,
                stop_reason="transport_error",
                evidence_collected=True,
            )
            detail = _redact_text(
                f"container agent HTTP request failed ({type(exc).__name__}): {exc}",
                self._secrets,
            )
            raise CallAborted(detail, partial=partial, code="call_failed") from exc

        ended = datetime.now(timezone.utc)
        elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))

        if response.status_code >= 400:
            excerpt = _redact_text(
                (response.text or "")[:_RESPONSE_EXCERPT_LIMIT].strip(),
                self._secrets,
            )
            partial = CallOutcome(
                calls=(),
                turns=0,
                started_at=format_rfc3339_millis(started),
                ended_at=format_rfc3339_millis(ended),
                duration_ms=elapsed_ms,
                stop_reason=f"http_{response.status_code}",
                evidence_collected=True,
                target_metrics={
                    "provider": "container_agent",
                    "protocol": self._contract.protocol,
                    "http_status": response.status_code,
                    "latency_ms": elapsed_ms,
                },
            )
            if response.status_code in (401, 403):
                code = "target_auth_failed"
            elif response.status_code in (502, 503, 504):
                code = "call_failed"
            else:
                code = "target_agent_failed"
            detail = _redact_text(
                f"container agent returned HTTP {response.status_code} from {url}"
                + (f": {excerpt}" if excerpt else ""),
                self._secrets,
            )
            raise CallAborted(detail, partial=partial, code=code)

        raw_assistant_text, extra_metrics = extract_assistant_text(response)
        safe_user_text = _redact_text(user_transcript_text, self._secrets)
        safe_assistant_text = _redact_text(raw_assistant_text, self._secrets)

        messages: tuple[dict[str, Any], ...] = (
            {"role": "user", "content": safe_user_text},
            {"role": "assistant", "content": safe_assistant_text},
        )

        target_metrics: dict[str, Any] = {
            "provider": "container_agent",
            "protocol": self._contract.protocol,
            "http_status": response.status_code,
            "latency_ms": elapsed_ms,
        }
        if extra_metrics:
            target_metrics.update(_redact_obj(extra_metrics, self._secrets))

        raw_world_calls = getattr(world, "calls", None) if world is not None else None
        calls = (
            tuple(c for c in raw_world_calls if isinstance(c, Call))
            if isinstance(raw_world_calls, Sequence)
            else ()
        )

        call_sealed()

        transcript_artifact_id: str | None = None
        if self._adapter is not None and hasattr(self._adapter, "upload_artifact"):
            transcript_payload = {
                "scenario_key": scenario_key,
                "protocol": self._contract.protocol,
                "messages": list(messages),
                "duration_ms": elapsed_ms,
                "http_status": response.status_code,
            }
            transcript_bytes = (
                json.dumps(transcript_payload, ensure_ascii=False, sort_keys=True) + "\n"
            ).encode("utf-8")
            transcript_artifact_id = await self._adapter.upload_artifact(
                transcript_bytes,
                kind=ArtifactKind.TRANSCRIPT,
                scenario_key=scenario_key,
            )

        return CallOutcome(
            calls=calls,
            turns=1,
            started_at=format_rfc3339_millis(started),
            ended_at=format_rfc3339_millis(ended),
            duration_ms=elapsed_ms,
            transcript_artifact=transcript_artifact_id,
            stop_reason="completed",
            messages=messages,
            target_metrics=target_metrics,
            evidence_collected=True,
        )


def probe_container_agent_readiness(
    base_url: str,
    *,
    traffic_access_token: str | None = None,
    contract: ContainerAgentContract
    | AgentContractCandidate
    | Mapping[str, Any]
    | str
    | None = None,
    verified_digest: str | None = None,
    timeout_s: float = DEFAULT_READINESS_TIMEOUT_SECONDS,
    poll_interval_s: float = DEFAULT_READINESS_POLL_INTERVAL_SECONDS,
    transport: httpx.BaseTransport | None = None,
) -> AgentStartupProbeResult:
    """Verify Sandbox B's container HTTP server booted and responds without 502/503/connect errors.

    Checks standard health endpoints (``/health``, ``/healthz``, ``/ready``) first, then falls
    back to the declared ``contract.path`` (where ``2xx`` or live router responses like
    ``400``/``405``/``415``/``422`` prove the server is listening and routing) and ``/``.
    ``E2B-Traffic-Access-Token`` is sent only as a request header and redacted from results.
    """
    normalized_url = _normalize_base_url(base_url)
    parsed_contract = ContainerAgentContract.from_raw(contract) if contract is not None else None
    token = (
        str(traffic_access_token).strip()
        if traffic_access_token is not None and str(traffic_access_token).strip()
        else None
    )
    bound_port = _infer_bound_port(
        normalized_url,
        parsed_contract.port if parsed_contract is not None else None,
    )
    custom_headers = parsed_contract.headers_dict if parsed_contract is not None else {}
    secrets = _collect_secrets(token, custom_headers)

    headers: dict[str, str] = {
        k: v
        for k, v in custom_headers.items()
        if k.lower() != TRAFFIC_ACCESS_TOKEN_HEADER.lower()
    }
    if token:
        headers[TRAFFIC_ACCESS_TOKEN_HEADER] = token

    contract_path = parsed_contract.effective_path if parsed_contract is not None else None
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    sleep_step = max(0.01, float(poll_interval_s))

    last_booted = False
    last_status: int | None = None
    last_url: str | None = None
    last_detail = "readiness probe did not receive a healthy response"

    client_kwargs: dict[str, Any] = {"follow_redirects": False}
    if transport is not None:
        client_kwargs["transport"] = transport

    with httpx.Client(**client_kwargs) as client:
        while True:
            remaining = deadline - time.monotonic()
            per_req_timeout = max(0.2, min(5.0, remaining if remaining > 0 else 0.5))
            round_unhealthy = False

            # 1. Probe standard health endpoints first.
            for path in _READINESS_HEALTH_PATHS:
                probe_url = urljoin(normalized_url + "/", path.lstrip("/"))
                last_url = probe_url
                try:
                    resp = client.get(probe_url, headers=headers, timeout=per_req_timeout)
                except httpx.HTTPError as exc:
                    last_booted = False
                    last_status = None
                    last_detail = _redact_text(
                        f"connection failed for {probe_url}: {type(exc).__name__}: {exc}",
                        secrets,
                    )
                    round_unhealthy = True
                    break

                status = resp.status_code
                last_status = status
                if 200 <= status < 300:
                    return AgentStartupProbeResult(
                        booted=True,
                        readiness_passed=True,
                        verified_digest=verified_digest,
                        bound_port=bound_port,
                        probe_url=probe_url,
                        http_status=status,
                        detail=f"health endpoint {path} returned HTTP {status}",
                    )
                if status in (502, 503, 504) or status >= 500:
                    # 503 from the app means the process bound/responded but is not ready;
                    # 502/504 typically means the ingress proxy could not reach a bound app.
                    last_booted = status == 503
                    last_detail = f"health endpoint {path} returned HTTP {status}"
                    round_unhealthy = True
                    break
                if status in (401, 403):
                    last_booted = False
                    last_detail = f"access rejected on {path} with HTTP {status}"
                    round_unhealthy = True
                    break
                # 404 / 405 -> health route not defined; try next path.

            # 2. If no health endpoint reported unhealthy/unreachable, check contract path / root.
            if not round_unhealthy:
                fallback_paths: list[tuple[str, bool]] = []
                if contract_path and contract_path not in _READINESS_HEALTH_PATHS:
                    fallback_paths.append((contract_path, True))
                if "/" not in _READINESS_HEALTH_PATHS and contract_path != "/":
                    fallback_paths.append(("/", False))

                for path, allow_method_mismatch in fallback_paths:
                    probe_url = urljoin(normalized_url + "/", path.lstrip("/"))
                    last_url = probe_url
                    try:
                        resp = client.get(
                            probe_url, headers=headers, timeout=per_req_timeout
                        )
                    except httpx.HTTPError as exc:
                        last_booted = False
                        last_status = None
                        last_detail = _redact_text(
                            f"connection failed for {probe_url}: {type(exc).__name__}: {exc}",
                            secrets,
                        )
                        break

                    status = resp.status_code
                    last_status = status
                    if 200 <= status < 300 or (
                        allow_method_mismatch and status in (400, 405, 415, 422)
                    ):
                        return AgentStartupProbeResult(
                            booted=True,
                            readiness_passed=True,
                            verified_digest=verified_digest,
                            bound_port=bound_port,
                            probe_url=probe_url,
                            http_status=status,
                            detail=f"endpoint {path} responded with HTTP {status}",
                        )
                    if status in (502, 503, 504) or status >= 500:
                        last_booted = status == 503
                        last_detail = f"endpoint {path} returned HTTP {status}"
                        break
                    if status in (401, 403):
                        last_booted = False
                        last_detail = f"access rejected on {path} with HTTP {status}"
                        break
                    last_booted = True
                    last_detail = f"endpoint {path} returned HTTP {status}"

            now_remaining = deadline - time.monotonic()
            if now_remaining <= 0:
                break
            time.sleep(min(sleep_step, now_remaining))

    return AgentStartupProbeResult(
        booted=last_booted,
        readiness_passed=False,
        verified_digest=verified_digest,
        bound_port=bound_port,
        probe_url=last_url,
        http_status=last_status,
        detail=_redact_text(last_detail, secrets),
    )


__all__ = [
    "CONTAINER_AGENT_CONTRACT_ENV",
    "CONTAINER_AGENT_TIMEOUT_ENV",
    "CONTAINER_AGENT_TRAFFIC_TOKEN_ENV",
    "CONTAINER_AGENT_URL_ENV",
    "CallResult",
    "ContainerAgentCallRunner",
    "ContainerAgentContract",
    "DEFAULT_READINESS_TIMEOUT_SECONDS",
    "DEFAULT_REQUEST_TIMEOUT_SECONDS",
    "SUPPORTED_HTTP_PROTOCOLS",
    "TRAFFIC_ACCESS_TOKEN_HEADER",
    "extract_assistant_text",
    "probe_container_agent_readiness",
]
