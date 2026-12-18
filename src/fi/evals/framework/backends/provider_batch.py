"""Opt-in Provider Batch API evaluation backend (OpenAI & Anthropic compatible).

Distinguished from worker-pool backends (ThreadPoolBackend, KubernetesBackend,
RayBackend, CeleryBackend, TemporalBackend): this backend submits delayed JSONL
inference jobs directly to provider Batch APIs (e.g. OpenAI ``/v1/batches`` and
Anthropic ``/v1/messages/batches``) with resumable job tracking, per-row result
retrieval, token/cost/latency metadata, and strict fail-closed refusal for
unsupported providers (never silently switching to synchronous billing).
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import httpx

from .base import Backend, BackendConfig, TaskHandle, TaskStatus

SUPPORTED_BATCH_PROVIDERS: Tuple[str, ...] = (
    "openai",
    "anthropic",
    "openai_compatible",
)

# Batch API rates per 1M tokens (input_usd, output_usd) — already reflects
# standard 50% asynchronous Batch API discount relative to synchronous rates.
_DEFAULT_BATCH_PRICING_PER_MILLION: Dict[str, Tuple[float, float]] = {
    "gpt-4o": (1.25, 5.00),
    "gpt-4o-mini": (0.075, 0.30),
    "gpt-4.1": (1.00, 4.00),
    "gpt-4.1-mini": (0.20, 0.80),
    "gpt-4.1-nano": (0.05, 0.20),
    "o3-mini": (0.55, 2.20),
    "claude-sonnet-4-20250514": (1.50, 7.50),
    "claude-3-5-sonnet-20241022": (1.50, 7.50),
    "claude-3-5-haiku-20241022": (0.40, 2.00),
    "claude-haiku-4-5-20251001": (0.50, 2.50),
    "claude-opus-4-20250514": (7.50, 37.50),
}

_TERMINAL_JOB_STATUSES = frozenset(
    {"completed", "failed", "expired", "cancelled", "canceled"}
)


class ProviderBatchError(RuntimeError):
    """Base error raised by :class:`ProviderBatchBackend`."""


class UnsupportedBatchProviderError(ProviderBatchError):
    """Raised when a provider or mode does not support Batch API execution.

    Never falls back to synchronous completion billing.
    """


@dataclass
class ProviderBatchConfig(BackendConfig):
    """Configuration for :class:`ProviderBatchBackend`."""

    provider: str = "openai"
    model: str = "gpt-4o-mini"
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    completion_window: str = "24h"
    max_tokens: int = 1024
    poll_interval_seconds: float = 5.0
    timeout_seconds: float = 3600.0
    request_timeout_seconds: float = 60.0
    state_dir: Optional[str] = None
    anthropic_version: str = "2023-06-01"
    pricing_per_million: Optional[Dict[str, Tuple[float, float]]] = None
    extra_headers: Dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderBatchRowRequest:
    """Single row in a provider Batch API submission."""

    custom_id: str
    messages: List[Dict[str, Any]]
    model: Optional[str] = None
    max_tokens: Optional[int] = None
    temperature: Optional[float] = None
    response_format: Optional[Dict[str, Any]] = None
    system: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    extra_body: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def coerce(
        cls,
        item: Union["ProviderBatchRowRequest", Mapping[str, Any]],
        *,
        index: int,
    ) -> "ProviderBatchRowRequest":
        if isinstance(item, ProviderBatchRowRequest):
            return item
        if not isinstance(item, Mapping):
            raise ProviderBatchError(
                f"batch row #{index} must be ProviderBatchRowRequest or mapping, got {type(item).__name__!r}"
            )
        custom_id = str(item.get("custom_id") or item.get("id") or f"row-{index}")
        messages = item.get("messages")
        if messages is None:
            if "prompt" in item:
                messages = [{"role": "user", "content": str(item["prompt"])}]
            elif "input" in item:
                messages = [{"role": "user", "content": str(item["input"])}]
            else:
                raise ProviderBatchError(
                    f"batch row {custom_id!r} requires 'messages', 'prompt', or 'input'"
                )
        return cls(
            custom_id=custom_id,
            messages=[dict(m) for m in messages],
            model=str(item["model"]) if item.get("model") else None,
            max_tokens=int(item["max_tokens"]) if item.get("max_tokens") is not None else None,
            temperature=float(item["temperature"]) if item.get("temperature") is not None else None,
            response_format=dict(item["response_format"]) if isinstance(item.get("response_format"), Mapping) else None,
            system=str(item["system"]) if item.get("system") is not None else None,
            metadata=dict(item.get("metadata") or {}),
            extra_body=dict(item.get("extra_body") or {}),
        )


@dataclass
class ProviderBatchJob:
    """Resumable handle describing a submitted provider Batch API job."""

    job_id: str
    provider: str
    model: str
    status: str
    custom_ids: List[str] = field(default_factory=list)
    input_file_id: Optional[str] = None
    output_file_id: Optional[str] = None
    error_file_id: Optional[str] = None
    results_url: Optional[str] = None
    endpoint: str = "/v1/chat/completions"
    created_at: float = field(default_factory=time.time)
    completed_at: Optional[float] = None
    request_counts: Dict[str, int] = field(default_factory=dict)
    metadata: Dict[str, Any] = field(default_factory=dict)
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_terminal(self) -> bool:
        return self.status.lower() in _TERMINAL_JOB_STATUSES

    def to_task_status(self) -> TaskStatus:
        norm = self.status.lower()
        if norm == "completed":
            return TaskStatus.COMPLETED
        if norm in ("failed", "expired"):
            return TaskStatus.FAILED
        if norm in ("cancelled", "canceled", "cancelling"):
            return TaskStatus.CANCELLED
        if norm in ("in_progress", "finalizing"):
            return TaskStatus.RUNNING
        return TaskStatus.PENDING

    def to_dict(self) -> Dict[str, Any]:
        return {
            "job_id": self.job_id,
            "provider": self.provider,
            "model": self.model,
            "status": self.status,
            "custom_ids": list(self.custom_ids),
            "input_file_id": self.input_file_id,
            "output_file_id": self.output_file_id,
            "error_file_id": self.error_file_id,
            "results_url": self.results_url,
            "endpoint": self.endpoint,
            "created_at": self.created_at,
            "completed_at": self.completed_at,
            "request_counts": dict(self.request_counts),
            "metadata": dict(self.metadata),
            "raw": dict(self.raw),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ProviderBatchJob":
        return cls(
            job_id=str(data["job_id"]),
            provider=str(data["provider"]),
            model=str(data.get("model") or ""),
            status=str(data["status"]),
            custom_ids=[str(cid) for cid in (data.get("custom_ids") or [])],
            input_file_id=data.get("input_file_id"),
            output_file_id=data.get("output_file_id"),
            error_file_id=data.get("error_file_id"),
            results_url=data.get("results_url"),
            endpoint=str(data.get("endpoint") or "/v1/chat/completions"),
            created_at=float(data.get("created_at") or time.time()),
            completed_at=float(data["completed_at"]) if data.get("completed_at") is not None else None,
            request_counts={str(k): int(v) for k, v in (data.get("request_counts") or {}).items()},
            metadata=dict(data.get("metadata") or {}),
            raw=dict(data.get("raw") or {}),
        )

    def save(self, path: Union[str, Path]) -> Path:
        target = Path(path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
        return target

    @classmethod
    def load(cls, path: Union[str, Path]) -> "ProviderBatchJob":
        data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
        return cls.from_dict(data)


@dataclass
class ProviderBatchRowResult:
    """Parsed result and usage/cost/latency metadata for a single batch row."""

    custom_id: str
    row_index: int
    status: str
    content: Optional[str] = None
    parsed_json: Optional[Any] = None
    model: Optional[str] = None
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    cached_tokens: Optional[int] = None
    cost_usd: Optional[float] = None
    batch_discount_applied: bool = True
    latency_ms: Optional[float] = None
    error: Optional[Any] = None
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def succeeded(self) -> bool:
        return self.status == "succeeded"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "custom_id": self.custom_id,
            "row_index": self.row_index,
            "status": self.status,
            "content": self.content,
            "parsed_json": self.parsed_json,
            "model": self.model,
            "usage": {
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "total_tokens": self.total_tokens,
                "cached_tokens": self.cached_tokens,
            },
            "cost_usd": self.cost_usd,
            "batch_discount_applied": self.batch_discount_applied,
            "latency_ms": self.latency_ms,
            "error": self.error,
        }


@dataclass
class ProviderBatchResult:
    """Aggregated results and metering summary for a completed provider batch."""

    job: ProviderBatchJob
    rows: List[ProviderBatchRowResult]
    by_custom_id: Dict[str, ProviderBatchRowResult]
    total_input_tokens: int
    total_output_tokens: int
    total_tokens: int
    total_cost_usd: Optional[float]
    cost_known: bool
    elapsed_seconds: Optional[float]
    succeeded_count: int
    failed_count: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "job": self.job.to_dict(),
            "rows": [row.to_dict() for row in self.rows],
            "summary": {
                "total_rows": len(self.rows),
                "succeeded_count": self.succeeded_count,
                "failed_count": self.failed_count,
                "total_input_tokens": self.total_input_tokens,
                "total_output_tokens": self.total_output_tokens,
                "total_tokens": self.total_tokens,
                "total_cost_usd": self.total_cost_usd,
                "cost_known": self.cost_known,
                "elapsed_seconds": self.elapsed_seconds,
                "batch_discount_applied": True,
            },
        }


def _try_parse_json_content(content: Optional[str]) -> Optional[Any]:
    if not content:
        return None
    stripped = content.strip()
    if not (stripped.startswith("{") or stripped.startswith("[")):
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return None


class ProviderBatchBackend(Backend):
    """Evaluation backend executing delayed batches via OpenAI / Anthropic Batch APIs.

    Never silently switches to synchronous inference when a provider is
    unsupported or credentials are absent.
    """

    name: str = "provider_batch"

    def __init__(
        self,
        config: Optional[ProviderBatchConfig] = None,
        *,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self.config = config or ProviderBatchConfig()
        provider = str(self.config.provider or "").strip().lower()
        if provider not in SUPPORTED_BATCH_PROVIDERS:
            raise UnsupportedBatchProviderError(
                f"provider {self.config.provider!r} does not support Batch API mode "
                f"(supported: {', '.join(SUPPORTED_BATCH_PROVIDERS)}). "
                "Refusing to fall back to synchronous inference."
            )
        if provider == "openai_compatible" and not self.config.base_url:
            raise ProviderBatchError(
                "provider='openai_compatible' requires an explicit base_url"
            )
        self._provider = provider
        self._http_client = http_client
        self._owns_client = http_client is None
        self._lock = threading.Lock()
        self._jobs: Dict[str, ProviderBatchJob] = {}
        self._results_cache: Dict[str, ProviderBatchResult] = {}
        self._handle_post_processors: Dict[str, Callable[[ProviderBatchRowResult], Any]] = {}

    @property
    def provider(self) -> str:
        return self._provider

    def _base_url(self) -> str:
        if self.config.base_url:
            return self.config.base_url.rstrip("/")
        if self._provider == "anthropic":
            return "https://api.anthropic.com/v1"
        return "https://api.openai.com/v1"

    def _resolve_api_key(self) -> str:
        if self.config.api_key:
            return self.config.api_key
        env_names = (
            ("ANTHROPIC_API_KEY",)
            if self._provider == "anthropic"
            else ("OPENAI_API_KEY",)
        )
        for env_name in env_names:
            val = os.environ.get(env_name, "").strip()
            if val:
                return val
        raise ProviderBatchError(
            f"missing API key for batch provider {self._provider!r}; "
            f"set ProviderBatchConfig.api_key or {' / '.join(env_names)}. "
            "Refusing to fall back to synchronous inference."
        )

    def _headers(self) -> Dict[str, str]:
        api_key = self._resolve_api_key()
        if self._provider == "anthropic":
            headers = {
                "x-api-key": api_key,
                "anthropic-version": self.config.anthropic_version,
                "content-type": "application/json",
            }
        else:
            headers = {
                "authorization": f"Bearer {api_key}",
            }
        headers.update(self.config.extra_headers)
        return headers

    def _client(self) -> httpx.Client:
        if self._http_client is None:
            self._http_client = httpx.Client(timeout=self.config.request_timeout_seconds)
            self._owns_client = True
        return self._http_client

    def _persist_job(self, job: ProviderBatchJob) -> None:
        with self._lock:
            self._jobs[job.job_id] = job
        if self.config.state_dir:
            job.save(Path(self.config.state_dir) / f"{job.job_id}.json")

    def save_job(self, job: ProviderBatchJob, path: Union[str, Path]) -> Path:
        return job.save(path)

    def load_job(self, path: Union[str, Path]) -> ProviderBatchJob:
        job = ProviderBatchJob.load(path)
        if job.provider != self._provider:
            raise UnsupportedBatchProviderError(
                f"saved batch job {job.job_id!r} targets provider {job.provider!r}, "
                f"cannot resume with backend provider {self._provider!r}"
            )
        with self._lock:
            self._jobs[job.job_id] = job
        return job

    def build_jsonl_lines(
        self,
        requests: Sequence[Union[ProviderBatchRowRequest, Mapping[str, Any]]],
    ) -> List[str]:
        """Serialize requests into provider-specific JSONL request lines."""
        coerced = [ProviderBatchRowRequest.coerce(req, index=i) for i, req in enumerate(requests)]
        lines: List[str] = []
        for req in coerced:
            model = req.model or self.config.model
            if self._provider == "anthropic":
                params: Dict[str, Any] = {
                    "model": model,
                    "max_tokens": req.max_tokens or self.config.max_tokens,
                    "messages": [
                        m for m in req.messages if m.get("role") != "system"
                    ],
                }
                sys_msgs = [
                    str(m.get("content") or "")
                    for m in req.messages
                    if m.get("role") == "system"
                ]
                if req.system:
                    params["system"] = req.system
                elif sys_msgs:
                    params["system"] = "\n".join(sys_msgs)
                if req.temperature is not None:
                    params["temperature"] = req.temperature
                params.update(req.extra_body)
                lines.append(
                    json.dumps({"custom_id": req.custom_id, "params": params}, sort_keys=True)
                )
            else:
                body: Dict[str, Any] = {
                    "model": model,
                    "messages": req.messages,
                }
                if req.max_tokens is not None:
                    body["max_tokens"] = req.max_tokens
                if req.temperature is not None:
                    body["temperature"] = req.temperature
                if req.response_format is not None:
                    body["response_format"] = req.response_format
                body.update(req.extra_body)
                lines.append(
                    json.dumps(
                        {
                            "custom_id": req.custom_id,
                            "method": "POST",
                            "url": "/v1/chat/completions",
                            "body": body,
                        },
                        sort_keys=True,
                    )
                )
        return lines

    def build_jsonl(
        self,
        requests: Sequence[Union[ProviderBatchRowRequest, Mapping[str, Any]]],
    ) -> str:
        return "\n".join(self.build_jsonl_lines(requests)) + ("\n" if requests else "")

    def submit_batch_requests(
        self,
        requests: Sequence[Union[ProviderBatchRowRequest, Mapping[str, Any]]],
        *,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> ProviderBatchJob:
        """Upload/submit a batch of requests and return a resumable :class:`ProviderBatchJob`."""
        if not requests:
            raise ProviderBatchError("cannot submit an empty batch")
        coerced = [ProviderBatchRowRequest.coerce(req, index=i) for i, req in enumerate(requests)]
        custom_ids = [r.custom_id for r in coerced]
        if len(set(custom_ids)) != len(custom_ids):
            raise ProviderBatchError("batch custom_id values must be unique")

        headers = self._headers()
        client = self._client()
        base = self._base_url()

        if self._provider == "anthropic":
            payload_reqs = [json.loads(line) for line in self.build_jsonl_lines(coerced)]
            resp = client.post(
                f"{base}/messages/batches",
                headers=headers,
                json={"requests": payload_reqs},
            )
            self._raise_for_http(resp, "submit anthropic batch")
            job = self._parse_anthropic_job(resp.json(), custom_ids=custom_ids, metadata=metadata)
        else:
            jsonl_bytes = self.build_jsonl(coerced).encode("utf-8")
            upload_headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}
            file_resp = client.post(
                f"{base}/files",
                headers=upload_headers,
                data={"purpose": "batch"},
                files={"file": ("batch_input.jsonl", jsonl_bytes, "application/jsonl")},
            )
            self._raise_for_http(file_resp, "upload batch JSONL file")
            input_file_id = file_resp.json().get("id")
            if not input_file_id:
                raise ProviderBatchError("provider file upload response lacked 'id'")

            batch_body: Dict[str, Any] = {
                "input_file_id": input_file_id,
                "endpoint": "/v1/chat/completions",
                "completion_window": self.config.completion_window,
            }
            if metadata:
                batch_body["metadata"] = {str(k): str(v) for k, v in metadata.items()}
            batch_headers = {**upload_headers, "content-type": "application/json"}
            batch_resp = client.post(
                f"{base}/batches",
                headers=batch_headers,
                json=batch_body,
            )
            self._raise_for_http(batch_resp, "create openai batch")
            job = self._parse_openai_job(batch_resp.json(), custom_ids=custom_ids, metadata=metadata)

        self._persist_job(job)
        return job

    def resume_batch(self, job_or_path: Union[str, Path, ProviderBatchJob]) -> ProviderBatchJob:
        """Resume tracking an existing batch from job ID, saved JSON path, or job object."""
        if isinstance(job_or_path, ProviderBatchJob):
            return self.get_batch_status(job_or_path)
        candidate = Path(str(job_or_path)).expanduser()
        if candidate.is_file():
            loaded = self.load_job(candidate)
            return self.get_batch_status(loaded)
        if self.config.state_dir:
            state_file = Path(self.config.state_dir) / f"{job_or_path}.json"
            if state_file.is_file():
                loaded = self.load_job(state_file)
                return self.get_batch_status(loaded)
        return self.get_batch_status(str(job_or_path))

    def get_batch_status(self, job_or_id: Union[ProviderBatchJob, str]) -> ProviderBatchJob:
        """Poll provider for the latest batch status."""
        existing: Optional[ProviderBatchJob] = None
        if isinstance(job_or_id, ProviderBatchJob):
            existing = job_or_id
            job_id = job_or_id.job_id
        else:
            job_id = str(job_or_id)
            with self._lock:
                existing = self._jobs.get(job_id)

        headers = self._headers()
        client = self._client()
        base = self._base_url()
        custom_ids = list(existing.custom_ids) if existing else []
        metadata = dict(existing.metadata) if existing else {}

        if self._provider == "anthropic":
            resp = client.get(f"{base}/messages/batches/{job_id}", headers=headers)
            self._raise_for_http(resp, f"poll anthropic batch {job_id}")
            updated = self._parse_anthropic_job(
                resp.json(), custom_ids=custom_ids, metadata=metadata, prior=existing
            )
        else:
            resp = client.get(f"{base}/batches/{job_id}", headers=headers)
            self._raise_for_http(resp, f"poll openai batch {job_id}")
            updated = self._parse_openai_job(
                resp.json(), custom_ids=custom_ids, metadata=metadata, prior=existing
            )
        self._persist_job(updated)
        return updated

    def wait_for_batch(
        self,
        job_or_id: Union[ProviderBatchJob, str],
        *,
        poll_interval: Optional[float] = None,
        timeout: Optional[float] = None,
    ) -> ProviderBatchJob:
        """Poll until the batch reaches a terminal status or timeout expires."""
        interval = self.config.poll_interval_seconds if poll_interval is None else poll_interval
        max_wait = self.config.timeout_seconds if timeout is None else timeout
        deadline = None if max_wait is None else (time.monotonic() + max_wait)
        job = self.get_batch_status(job_or_id)
        while not job.is_terminal:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(
                    f"provider batch {job.job_id!r} did not finish within {max_wait}s "
                    f"(last status: {job.status!r})"
                )
            if interval > 0:
                time.sleep(interval)
            job = self.get_batch_status(job)
        return job

    def cancel_batch(self, job_or_id: Union[ProviderBatchJob, str]) -> ProviderBatchJob:
        """Request cancellation of a provider Batch API job."""
        existing = job_or_id if isinstance(job_or_id, ProviderBatchJob) else self._jobs.get(str(job_or_id))
        job_id = job_or_id.job_id if isinstance(job_or_id, ProviderBatchJob) else str(job_or_id)
        headers = self._headers()
        client = self._client()
        base = self._base_url()
        custom_ids = list(existing.custom_ids) if existing else []
        metadata = dict(existing.metadata) if existing else {}

        if self._provider == "anthropic":
            resp = client.post(f"{base}/messages/batches/{job_id}/cancel", headers=headers)
            self._raise_for_http(resp, f"cancel anthropic batch {job_id}")
            updated = self._parse_anthropic_job(
                resp.json(), custom_ids=custom_ids, metadata=metadata, prior=existing
            )
        else:
            resp = client.post(f"{base}/batches/{job_id}/cancel", headers=headers)
            self._raise_for_http(resp, f"cancel openai batch {job_id}")
            updated = self._parse_openai_job(
                resp.json(), custom_ids=custom_ids, metadata=metadata, prior=existing
            )
        self._persist_job(updated)
        return updated

    def fetch_batch_results(
        self,
        job_or_id: Union[ProviderBatchJob, str],
    ) -> ProviderBatchResult:
        """Retrieve and parse per-row JSONL output (and error) records."""
        job = (
            job_or_id
            if isinstance(job_or_id, ProviderBatchJob) and job_or_id.is_terminal
            else self.get_batch_status(job_or_id)
        )
        if not job.is_terminal:
            raise ProviderBatchError(
                f"batch job {job.job_id!r} is still in status {job.status!r}"
            )

        headers = self._headers()
        client = self._client()
        base = self._base_url()

        parsed_by_id: Dict[str, ProviderBatchRowResult] = {}
        latency_ms = (
            round((job.completed_at - job.created_at) * 1000.0, 3)
            if job.completed_at is not None and job.created_at is not None
            else None
        )

        if self._provider == "anthropic":
            results_url = job.results_url or f"{base}/messages/batches/{job.job_id}/results"
            resp = client.get(results_url, headers=headers)
            self._raise_for_http(resp, f"download anthropic batch results {job.job_id}")
            for line in resp.text.splitlines():
                if not line.strip():
                    continue
                record = json.loads(line)
                row = self._parse_anthropic_row(record, latency_ms=latency_ms)
                parsed_by_id[row.custom_id] = row
        else:
            file_headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}
            if job.output_file_id:
                out_resp = client.get(
                    f"{base}/files/{job.output_file_id}/content", headers=file_headers
                )
                self._raise_for_http(out_resp, f"download batch output file {job.output_file_id}")
                for line in out_resp.text.splitlines():
                    if not line.strip():
                        continue
                    record = json.loads(line)
                    row = self._parse_openai_row(record, latency_ms=latency_ms)
                    parsed_by_id[row.custom_id] = row
            if job.error_file_id:
                err_resp = client.get(
                    f"{base}/files/{job.error_file_id}/content", headers=file_headers
                )
                self._raise_for_http(err_resp, f"download batch error file {job.error_file_id}")
                for line in err_resp.text.splitlines():
                    if not line.strip():
                        continue
                    record = json.loads(line)
                    row = self._parse_openai_row(record, latency_ms=latency_ms)
                    parsed_by_id.setdefault(row.custom_id, row)

        ordered_ids = list(job.custom_ids) if job.custom_ids else list(parsed_by_id.keys())
        for cid in parsed_by_id:
            if cid not in ordered_ids:
                ordered_ids.append(cid)

        rows: List[ProviderBatchRowResult] = []
        for idx, cid in enumerate(ordered_ids):
            row = parsed_by_id.get(cid)
            if row is None:
                row = ProviderBatchRowResult(
                    custom_id=cid,
                    row_index=idx,
                    status="missing",
                    latency_ms=latency_ms,
                    error="row missing from provider batch output",
                )
            else:
                row.row_index = idx
            rows.append(row)

        total_in = sum(r.input_tokens or 0 for r in rows)
        total_out = sum(r.output_tokens or 0 for r in rows)
        total_tok = sum(r.total_tokens or ((r.input_tokens or 0) + (r.output_tokens or 0)) for r in rows)
        priced_rows = [r for r in rows if r.cost_usd is not None]
        cost_known = bool(rows) and len(priced_rows) == len([r for r in rows if r.succeeded]) and len(priced_rows) > 0
        total_cost = round(sum(r.cost_usd for r in priced_rows if r.cost_usd is not None), 8) if priced_rows else None
        elapsed_s = (
            round(job.completed_at - job.created_at, 6)
            if job.completed_at is not None and job.created_at is not None
            else None
        )
        succeeded = sum(1 for r in rows if r.succeeded)
        failed = len(rows) - succeeded

        result = ProviderBatchResult(
            job=job,
            rows=rows,
            by_custom_id={r.custom_id: r for r in rows},
            total_input_tokens=total_in,
            total_output_tokens=total_out,
            total_tokens=total_tok,
            total_cost_usd=total_cost,
            cost_known=cost_known,
            elapsed_seconds=elapsed_s,
            succeeded_count=succeeded,
            failed_count=failed,
        )
        with self._lock:
            self._results_cache[job.job_id] = result
        return result

    def run_batch(
        self,
        requests: Sequence[Union[ProviderBatchRowRequest, Mapping[str, Any]]],
        *,
        metadata: Optional[Mapping[str, Any]] = None,
        poll_interval: Optional[float] = None,
        timeout: Optional[float] = None,
    ) -> ProviderBatchResult:
        """Submit, poll to completion, and retrieve per-row results."""
        job = self.submit_batch_requests(requests, metadata=metadata)
        finished = self.wait_for_batch(job, poll_interval=poll_interval, timeout=timeout)
        return self.fetch_batch_results(finished)

    # ---- Backend ABC implementation ----

    def _task_to_row_request(
        self,
        fn: Callable[..., Any],
        args: tuple,
        kwargs: Optional[Dict[str, Any]],
        index: int,
    ) -> Tuple[ProviderBatchRowRequest, Optional[Callable[[ProviderBatchRowResult], Any]]]:
        kw = dict(kwargs or {})
        post_proc: Optional[Callable[[ProviderBatchRowResult], Any]] = None
        if hasattr(fn, "parse_batch_response") and callable(fn.parse_batch_response):
            post_proc = fn.parse_batch_response
        if hasattr(fn, "build_batch_request") and callable(fn.build_batch_request):
            built = fn.build_batch_request(*args, **kw)
            return ProviderBatchRowRequest.coerce(built, index=index), post_proc
        if "messages" in kw or "prompt" in kw or "input" in kw:
            return ProviderBatchRowRequest.coerce(kw, index=index), post_proc
        if args and isinstance(args[0], Mapping) and (
            "messages" in args[0] or "prompt" in args[0] or "input" in args[0]
        ):
            return ProviderBatchRowRequest.coerce(args[0], index=index), post_proc
        raise UnsupportedBatchProviderError(
            "ProviderBatchBackend requires tasks with batchable prompts/messages or "
            "a build_batch_request() method; refusing to run synchronously."
        )

    def submit(
        self,
        fn: Callable[..., Any],
        args: tuple = (),
        kwargs: Optional[Dict[str, Any]] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> TaskHandle[Any]:
        return self.submit_batch([(fn, args, kwargs or {}, context)])[0]

    def submit_batch(self, tasks: List[tuple]) -> List[TaskHandle]:
        if not tasks:
            return []
        requests: List[ProviderBatchRowRequest] = []
        post_procs: List[Optional[Callable[[ProviderBatchRowResult], Any]]] = []
        for idx, item in enumerate(tasks):
            fn, args, kwargs, _context = item
            req, proc = self._task_to_row_request(fn, args, kwargs, idx)
            requests.append(req)
            post_procs.append(proc)

        job = self.submit_batch_requests(requests)
        handles: List[TaskHandle] = []
        for req, proc in zip(requests, post_procs):
            handle_id = f"{job.job_id}:{req.custom_id}:{uuid.uuid4().hex[:8]}"
            if proc is not None:
                with self._lock:
                    self._handle_post_processors[handle_id] = proc
            handles.append(
                TaskHandle(
                    task_id=handle_id,
                    backend_name=self.name,
                    metadata={
                        "provider": self._provider,
                        "provider_job_id": job.job_id,
                        "custom_id": req.custom_id,
                    },
                )
            )
        return handles

    def get_status(self, handle: TaskHandle) -> TaskStatus:
        job_id = str(handle.metadata["provider_job_id"])
        job = self.get_batch_status(job_id)
        return job.to_task_status()

    def get_result(
        self,
        handle: TaskHandle[Any],
        timeout: Optional[float] = None,
    ) -> Any:
        job_id = str(handle.metadata["provider_job_id"])
        custom_id = str(handle.metadata["custom_id"])
        with self._lock:
            cached = self._results_cache.get(job_id)
        if cached is None:
            job = self.wait_for_batch(job_id, timeout=timeout)
            cached = self.fetch_batch_results(job)
        row = cached.by_custom_id[custom_id]
        if not row.succeeded:
            raise ProviderBatchError(
                f"batch row {custom_id!r} in job {job_id!r} failed ({row.status}): {row.error}"
            )
        with self._lock:
            proc = self._handle_post_processors.get(handle.task_id)
        return proc(row) if proc is not None else row

    def cancel(self, handle: TaskHandle) -> bool:
        job_id = str(handle.metadata["provider_job_id"])
        updated = self.cancel_batch(job_id)
        return updated.status.lower() in ("cancelling", "cancelled", "canceled")

    def shutdown(self, wait: bool = True) -> None:
        if self._http_client is not None and self._owns_client:
            self._http_client.close()
            self._http_client = None

    # ---- Provider payload parsers ----

    def _raise_for_http(self, resp: httpx.Response, action: str) -> None:
        if resp.status_code >= 400:
            raise ProviderBatchError(
                f"{action} failed with HTTP {resp.status_code}: {resp.text[:500]}"
            )

    def _estimate_cost(
        self,
        model: Optional[str],
        input_tokens: Optional[int],
        output_tokens: Optional[int],
    ) -> Optional[float]:
        if input_tokens is None or output_tokens is None:
            return None
        model_name = (model or self.config.model or "").strip()
        rates = (self.config.pricing_per_million or {}).get(model_name)
        if rates is None:
            rates = _DEFAULT_BATCH_PRICING_PER_MILLION.get(model_name)
        if rates is None:
            for prefix, candidate in _DEFAULT_BATCH_PRICING_PER_MILLION.items():
                if model_name.startswith(prefix):
                    rates = candidate
                    break
        if rates is None:
            return None
        in_rate, out_rate = rates
        return round(
            (input_tokens / 1_000_000.0) * in_rate
            + (output_tokens / 1_000_000.0) * out_rate,
            8,
        )

    def _parse_openai_job(
        self,
        payload: Mapping[str, Any],
        *,
        custom_ids: List[str],
        metadata: Optional[Mapping[str, Any]],
        prior: Optional[ProviderBatchJob] = None,
    ) -> ProviderBatchJob:
        counts_raw = payload.get("request_counts") or {}
        created_at = float(payload.get("created_at") or (prior.created_at if prior else time.time()))
        completed_at = (
            float(payload["completed_at"])
            if payload.get("completed_at") is not None
            else (time.time() if str(payload.get("status", "")).lower() in _TERMINAL_JOB_STATUSES else None)
        )
        return ProviderBatchJob(
            job_id=str(payload["id"]),
            provider=self._provider,
            model=self.config.model,
            status=str(payload.get("status") or "validating"),
            custom_ids=custom_ids,
            input_file_id=payload.get("input_file_id") or (prior.input_file_id if prior else None),
            output_file_id=payload.get("output_file_id"),
            error_file_id=payload.get("error_file_id"),
            endpoint=str(payload.get("endpoint") or "/v1/chat/completions"),
            created_at=created_at,
            completed_at=completed_at,
            request_counts={
                "total": int(counts_raw.get("total", len(custom_ids))),
                "completed": int(counts_raw.get("completed", 0)),
                "failed": int(counts_raw.get("failed", 0)),
            },
            metadata=dict(metadata or (prior.metadata if prior else {})),
            raw=dict(payload),
        )

    def _parse_anthropic_job(
        self,
        payload: Mapping[str, Any],
        *,
        custom_ids: List[str],
        metadata: Optional[Mapping[str, Any]],
        prior: Optional[ProviderBatchJob] = None,
    ) -> ProviderBatchJob:
        proc_status = str(payload.get("processing_status") or "in_progress").lower()
        status_map = {
            "in_progress": "in_progress",
            "canceling": "cancelling",
            "ended": "completed",
        }
        norm_status = status_map.get(proc_status, proc_status)
        counts_raw = payload.get("request_counts") or {}
        completed = int(counts_raw.get("succeeded", 0))
        failed = (
            int(counts_raw.get("errored", 0))
            + int(counts_raw.get("canceled", 0))
            + int(counts_raw.get("expired", 0))
        )
        total = completed + failed + int(counts_raw.get("processing", 0))
        created_at = prior.created_at if prior else time.time()
        completed_at = time.time() if norm_status in _TERMINAL_JOB_STATUSES else None
        return ProviderBatchJob(
            job_id=str(payload["id"]),
            provider=self._provider,
            model=self.config.model,
            status=norm_status,
            custom_ids=custom_ids,
            results_url=payload.get("results_url"),
            endpoint="/v1/messages/batches",
            created_at=created_at,
            completed_at=completed_at,
            request_counts={
                "total": total or len(custom_ids),
                "completed": completed,
                "failed": failed,
            },
            metadata=dict(metadata or (prior.metadata if prior else {})),
            raw=dict(payload),
        )

    def _parse_openai_row(
        self,
        record: Mapping[str, Any],
        *,
        latency_ms: Optional[float],
    ) -> ProviderBatchRowResult:
        custom_id = str(record.get("custom_id") or "")
        err = record.get("error")
        resp = record.get("response") or {}
        status_code = resp.get("status_code")
        body = resp.get("body") or {}
        if err is not None or (status_code is not None and int(status_code) >= 400):
            return ProviderBatchRowResult(
                custom_id=custom_id,
                row_index=0,
                status="errored",
                latency_ms=latency_ms,
                error=err or body.get("error") or f"HTTP {status_code}",
                raw=dict(record),
            )
        choices = body.get("choices") or []
        message = (choices[0].get("message") or {}) if choices and isinstance(choices[0], Mapping) else {}
        content = message.get("content")
        usage = body.get("usage") or {}
        in_tok = usage.get("prompt_tokens")
        out_tok = usage.get("completion_tokens")
        tot_tok = usage.get("total_tokens")
        if tot_tok is None and in_tok is not None and out_tok is not None:
            tot_tok = int(in_tok) + int(out_tok)
        cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        model = body.get("model") or self.config.model
        cost = self._estimate_cost(model, in_tok, out_tok)
        return ProviderBatchRowResult(
            custom_id=custom_id,
            row_index=0,
            status="succeeded",
            content=content,
            parsed_json=_try_parse_json_content(content),
            model=model,
            input_tokens=int(in_tok) if in_tok is not None else None,
            output_tokens=int(out_tok) if out_tok is not None else None,
            total_tokens=int(tot_tok) if tot_tok is not None else None,
            cached_tokens=int(cached) if cached is not None else None,
            cost_usd=cost,
            batch_discount_applied=True,
            latency_ms=latency_ms,
            raw=dict(record),
        )

    def _parse_anthropic_row(
        self,
        record: Mapping[str, Any],
        *,
        latency_ms: Optional[float],
    ) -> ProviderBatchRowResult:
        custom_id = str(record.get("custom_id") or "")
        result = record.get("result") or {}
        rtype = str(result.get("type") or "errored")
        if rtype != "succeeded":
            return ProviderBatchRowResult(
                custom_id=custom_id,
                row_index=0,
                status=rtype,
                latency_ms=latency_ms,
                error=result.get("error") or rtype,
                raw=dict(record),
            )
        message = result.get("message") or {}
        blocks = message.get("content") or []
        text_parts = [
            str(b.get("text") or "")
            for b in blocks
            if isinstance(b, Mapping) and b.get("type") == "text"
        ]
        content = "".join(text_parts)
        usage = message.get("usage") or {}
        in_tok = usage.get("input_tokens")
        out_tok = usage.get("output_tokens")
        tot_tok = (int(in_tok) + int(out_tok)) if (in_tok is not None and out_tok is not None) else None
        cached = usage.get("cache_read_input_tokens")
        model = message.get("model") or self.config.model
        cost = self._estimate_cost(model, in_tok, out_tok)
        return ProviderBatchRowResult(
            custom_id=custom_id,
            row_index=0,
            status="succeeded",
            content=content,
            parsed_json=_try_parse_json_content(content),
            model=model,
            input_tokens=int(in_tok) if in_tok is not None else None,
            output_tokens=int(out_tok) if out_tok is not None else None,
            total_tokens=tot_tok,
            cached_tokens=int(cached) if cached is not None else None,
            cost_usd=cost,
            batch_discount_applied=True,
            latency_ms=latency_ms,
            raw=dict(record),
        )


__all__ = [
    "SUPPORTED_BATCH_PROVIDERS",
    "ProviderBatchBackend",
    "ProviderBatchConfig",
    "ProviderBatchError",
    "ProviderBatchJob",
    "ProviderBatchResult",
    "ProviderBatchRowRequest",
    "ProviderBatchRowResult",
    "UnsupportedBatchProviderError",
]
