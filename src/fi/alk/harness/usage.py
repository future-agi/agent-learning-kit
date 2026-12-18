"""Durable, replayable call-usage reporting for one hosted attempt."""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .job import FAILURE_CODE_DOMAIN, FailureDomain
from .outbound import HostedCapabilities, Transport, TransportError

logger = logging.getLogger(__name__)
USAGE_SCHEMA_VERSION = "futureagi.harness-usage.v1"
SIMULATOR_FUNDING_ALIAS = "ALK_SIMULATOR_FUNDING"
UsageAction = Literal["text_call", "voice_call"]
UsageOutcome = Literal["completed", "failed"]
Funding = Literal["platform", "customer"]
_DEFAULT_COMPACTION_INTERVAL = 250
_DEFAULT_REPORT_BATCH_SIZE = 20
_DEFAULT_REPORT_INTERVAL_SECONDS = 5.0


def failure_domain_for_code(code: str | None) -> FailureDomain:
    """Map the scheduler's closed failure codes to the usage-report domain."""

    return FAILURE_CODE_DOMAIN.get(
        str(code or ""),
        FailureDomain.INFRASTRUCTURE,
    )


class UsageUnavailable(RuntimeError):
    """A paid action could not be authorized because metering was unavailable."""


class UsageDenied(RuntimeError):
    """The platform rejected a paid action for insufficient usage allowance."""

    def __init__(self, detail: dict[str, Any] | None = None) -> None:
        self.detail = detail or {}
        nested = self.detail.get("result")
        effective = nested if isinstance(nested, dict) else self.detail
        super().__init__(
            str(
                effective.get("reason")
                or effective.get("message")
                or "usage limit reached"
            )
        )


class UsageRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: uuid.UUID
    action: UsageAction
    scenario_key: str = Field(min_length=1)
    amount: float = Field(ge=0, allow_inf_nan=False)
    occurred_at: datetime
    funding: Funding
    outcome: UsageOutcome = "completed"
    failure_domain: FailureDomain | None = None

    @model_validator(mode="after")
    def _validate_failure(self) -> UsageRecord:
        if self.outcome == "failed" and self.failure_domain is None:
            raise ValueError("failed usage records must include failure_domain")
        if self.outcome == "completed" and self.failure_domain is not None:
            raise ValueError("completed usage records cannot include failure_domain")
        return self


class UsageJournal:
    """An atomic cumulative snapshot with O(1) incremental delta appends."""

    def __init__(
        self,
        path: Path,
        *,
        attempt_id: str,
        compaction_interval: int = _DEFAULT_COMPACTION_INTERVAL,
    ) -> None:
        self.path = path
        self._delta_path = path.with_name(f"{path.name}.delta.jsonl")
        self.attempt_id = attempt_id
        self._compaction_interval = max(1, int(compaction_interval))
        self._lock = threading.RLock()
        self._records: list[UsageRecord] = []
        self._seen_ids: set[uuid.UUID] = set()
        self._pending_delta_count = 0
        self._load()
        if not self.path.exists():
            self._compact()

    def _load(self) -> None:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise UsageUnavailable(f"usage journal unreadable: {exc}") from exc
            if (
                not isinstance(raw, dict)
                or raw.get("schema_version") != USAGE_SCHEMA_VERSION
            ):
                raise UsageUnavailable("usage journal schema is unsupported")
            try:
                loaded = [
                    UsageRecord.model_validate(item) for item in raw.get("records", [])
                ]
            except (TypeError, ValueError) as exc:
                raise UsageUnavailable(f"usage journal record invalid: {exc}") from exc
            self._records = loaded
            self._seen_ids = {rec.id for rec in loaded}

        if self._delta_path.exists():
            try:
                delta_text = self._delta_path.read_text(encoding="utf-8")
            except OSError as exc:
                raise UsageUnavailable(
                    f"usage journal delta unreadable: {exc}"
                ) from exc
            for line in delta_text.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    rec = UsageRecord.model_validate(json.loads(stripped))
                except (TypeError, ValueError) as exc:
                    raise UsageUnavailable(
                        f"usage journal delta record invalid: {exc}"
                    ) from exc
                if rec.id not in self._seen_ids:
                    self._records.append(rec)
                    self._seen_ids.add(rec.id)
                self._pending_delta_count += 1

    @property
    def records(self) -> tuple[UsageRecord, ...]:
        with self._lock:
            return tuple(self._records)

    def append(
        self,
        *,
        action: UsageAction,
        scenario_key: str,
        amount: float,
        funding: Funding,
        occurred_at: datetime | None = None,
        outcome: UsageOutcome = "completed",
        failure_domain: FailureDomain | None = None,
        record_key: str | None = None,
    ) -> UsageRecord:
        if not math.isfinite(amount) or amount < 0:
            raise ValueError("usage amount must be nonnegative and finite")
        with self._lock:
            if record_key is None:
                ordinal = 1 + sum(
                    record.action == action and record.scenario_key == scenario_key
                    for record in self._records
                )
                record_key = str(ordinal)
            record_id = uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"futureagi:harness-usage:{self.attempt_id}:{action}:{scenario_key}:{record_key}",
            )
            if record_id in self._seen_ids:
                for existing in self._records:
                    if existing.id != record_id:
                        continue
                    if (
                        existing.action != action
                        or existing.scenario_key != scenario_key
                        or existing.amount != amount
                        or existing.funding != funding
                        or existing.outcome != outcome
                        or existing.failure_domain != failure_domain
                    ):
                        raise UsageUnavailable(
                            f"usage record {record_id} was replayed with different facts"
                        )
                    return existing
            record = UsageRecord(
                id=record_id,
                action=action,
                scenario_key=scenario_key,
                amount=amount,
                occurred_at=occurred_at or datetime.now(timezone.utc),
                funding=funding,
                outcome=outcome,
                failure_domain=failure_domain,
            )
            self._records.append(record)
            self._seen_ids.add(record.id)
            self._pending_delta_count += 1
            if (
                len(self._records) == 1
                or self._pending_delta_count >= self._compaction_interval
            ):
                self._compact()
            else:
                self._append_delta(record)
            return record

    def payload(self) -> dict[str, Any]:
        with self._lock:
            records = [record.model_dump(mode="json") for record in self._records]
        return {
            "schema_version": USAGE_SCHEMA_VERSION,
            "operation": "report",
            "records": records,
        }

    def _append_delta(self, record: UsageRecord) -> None:
        self._delta_path.parent.mkdir(parents=True, exist_ok=True)
        line = (
            json.dumps(
                record.model_dump(mode="json"),
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            + "\n"
        )
        with open(self._delta_path, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())

    def _compact(self) -> None:
        payload = self.payload()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(  # noqa: SIM115
            "w",
            dir=self.path.parent,
            prefix=".usage-",
            suffix=".json",
            delete=False,
            encoding="utf-8",
        )
        temporary = Path(handle.name)
        try:
            with handle:
                json.dump(
                    payload,
                    handle,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            self._delta_path.unlink(missing_ok=True)
            self._pending_delta_count = 0
            directory_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temporary.unlink(missing_ok=True)

    def _flush(self) -> None:
        with self._lock:
            self._compact()


def simulator_funding(environ: Mapping[str, str] | None = None) -> Funding:
    value = (environ or os.environ).get(SIMULATOR_FUNDING_ALIAS, "").strip().lower()
    return "customer" if value == "customer" else "platform"


def _usage_endpoint(scenarios_endpoint: str) -> str:
    parsed = urlsplit(scenarios_endpoint)
    parts = parsed.path.rstrip("/").split("/")
    if not parts or parts[-1] != "scenarios":
        raise UsageUnavailable("cannot derive usage endpoint from scenarios capability")
    parts[-1] = "usage"
    return urlunsplit(parsed._replace(path="/".join(parts) + "/"))


class UsageReporter:
    def __init__(
        self,
        capabilities: HostedCapabilities,
        transport: Transport,
        journal: UsageJournal,
        *,
        report_batch_size: int = _DEFAULT_REPORT_BATCH_SIZE,
        report_interval_seconds: float = _DEFAULT_REPORT_INTERVAL_SECONDS,
    ) -> None:
        self._capabilities = capabilities
        self._transport = transport
        self.journal = journal
        self._endpoint = _usage_endpoint(capabilities.endpoints.scenarios)
        self._network_lock = threading.RLock()
        self._report_batch_size = max(1, int(report_batch_size))
        self._report_interval_seconds = max(0.0, float(report_interval_seconds))
        self._unreported_count = 0
        self._last_report_at: float | None = None

    def check(self, action: UsageAction) -> None:
        last_transport_error: TransportError | None = None
        for attempt in range(6):
            try:
                with self._network_lock:
                    response = self._transport.request(
                        "POST",
                        self._endpoint,
                        headers=self._capabilities.auth_headers(),
                        json_body={"operation": "check", "action": action},
                    )
            except TransportError as exc:
                last_transport_error = exc
                if attempt < 5:
                    time.sleep(min(15.0, 2.0**attempt))
                    continue
                raise UsageUnavailable(f"usage check unavailable: {exc}") from exc
            body = response.body
            result = (
                body.get("result")
                if isinstance(body, dict) and isinstance(body.get("result"), dict)
                else body
            )
            if response.status_code == 402:
                raise UsageDenied(body)
            if 500 <= response.status_code < 600 and attempt < 5:
                time.sleep(min(15.0, 2.0**attempt))
                continue
            if response.status_code < 200 or response.status_code >= 300:
                raise UsageUnavailable(
                    f"usage check failed with HTTP {response.status_code}"
                )
            if not isinstance(result, dict) or result.get("allowed") is not True:
                raise UsageUnavailable("usage check response did not allow the action")
            return
        # The loop always returns or raises. Keep the invariant explicit for type checkers.
        raise UsageUnavailable(f"usage check unavailable: {last_transport_error}")

    def record(
        self,
        *,
        action: UsageAction,
        scenario_key: str,
        amount: float,
        funding: Funding,
        occurred_at: datetime | None = None,
        outcome: UsageOutcome = "completed",
        failure_domain: FailureDomain | None = None,
        record_key: str | None = None,
    ) -> UsageRecord:
        record = self.journal.append(
            record_key=record_key,
            action=action,
            scenario_key=scenario_key,
            amount=amount,
            funding=funding,
            occurred_at=occurred_at,
            outcome=outcome,
            failure_domain=failure_domain,
        )
        with self._network_lock:
            self._unreported_count += 1
            now = time.monotonic()
            should_report = (
                self._last_report_at is None
                or self._unreported_count >= self._report_batch_size
                or (now - self._last_report_at) >= self._report_interval_seconds
            )
        if should_report:
            delivered = self.report()
            if not delivered:
                logger.error(
                    "Hosted usage record journaled but not delivered for attempt %s: "
                    "action=%s scenario=%s record_id=%s",
                    self.journal.attempt_id,
                    action,
                    scenario_key,
                    record.id,
                )
        return record

    def flush(self) -> bool:
        return self.report()

    def report(self) -> bool:
        try:
            with self._network_lock:
                payload = self.journal.payload()
                sent_count = len(payload["records"])
                response = self._transport.request(
                    "POST",
                    self._endpoint,
                    headers=self._capabilities.auth_headers(),
                    json_body=payload,
                )
                if 200 <= response.status_code < 300:
                    self._last_report_at = time.monotonic()
                    self._unreported_count = max(
                        0, len(self.journal.records) - sent_count
                    )
        except TransportError as exc:
            logger.warning(
                "Hosted usage report transport failed for attempt %s: %s",
                self.journal.attempt_id,
                exc,
            )
            return False
        if not 200 <= response.status_code < 300:
            logger.warning(
                "Hosted usage report rejected for attempt %s with HTTP %s",
                self.journal.attempt_id,
                response.status_code,
            )
            return False
        return True
